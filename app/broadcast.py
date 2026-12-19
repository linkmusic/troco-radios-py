"""Transmissão compartilhada (um AutoDJ por estação) + HLS.

Antes, cada ouvinte do /stream ganhava o seu próprio gerador radio_stream
(cada um ouvia uma sequência diferente). Agora um único "broadcaster" por
estação roda o radio_stream uma vez e distribui o áudio para todos os
ouvintes — igual ao Icecast do AzuraCast — e alimenta também o segmentador
HLS (ffmpeg -> .m3u8 + .ts).

O AutoDJ entrega PCM cru (só decodifica) e um único encoder por estação
codifica o stream CONTÍNUO direto no formato/bitrate do mount padrão,
sem emendas entre as músicas — igual ao Liquidsoap do AzuraCast oficial.
Antes a fonte codificava MP3 128k e o normalizador re-codificava pro
mount: dupla codificação que saturava a VM com 15 rádios. Os ouvintes MP3 recebem a saída do
normalizador (não o bruto): o bruto é a junção de um MP3 por faixa, e a
emenda a cada troca faz o decodificador do celular perder o sincronismo
— o player da notificação fechava e abria a cada transição ("vácuo").
O navegador de desktop ressincroniza sozinho, por isso o problema só
aparecia no celular. O HLS também usa a saída do normalizador.
O normalizador é alimentado por fila+thread própria (_feed_norm) para
nunca bloquear o loop principal.

O broadcaster começa no primeiro ouvinte e para 60 s depois do último.
"""

import json
import queue
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from autodj import radio_stream
from ffmpeg import get_ffmpeg, register_process, terminate_and_reap

BASE = Path(__file__).resolve().parent.parent

_broadcasters = {}
_lock = threading.Lock()


def media_type_for_format(fmt: str) -> str:
    """Content-Type do stream para um formato de ponto de montagem."""
    fmt = (fmt or "mp3").lower()
    if fmt == "aac":
        return "audio/aac"
    if fmt in ("ogg", "opus"):
        return "audio/ogg"
    return "audio/mpeg"


def get_default_mount(station_id: int):
    """Ponto de montagem padrão da estação: (formato, bitrate, nome).

    É o que o usuário edita no painel (Mount Points) — formato (mp3,
    aac, ogg, opus) e bitrate. Antes esses campos eram só enfeite: o
    normalizador era fixo em MP3 128k e o /stream servia audio/mpeg
    sempre. Agora o broadcaster lê o mount padrão e o stream de
    verdade sai nesse formato/bitrate. Sem mount, usa autodj_format/
    autodj_bitrate da estação; sem isso, MP3 128k.
    """
    fmt, bitrate, name = "mp3", 128, "/radio.mp3"
    try:
        from database import get_conn
        conn = get_conn()
        row = conn.execute(
            "SELECT name, format, bitrate FROM mount_points "
            "WHERE station_id=? AND is_enabled=1 "
            "ORDER BY is_default DESC, id ASC LIMIT 1",
            (station_id,)).fetchone()
        if row:
            fmt = (row["format"] or "mp3").lower()
            bitrate = int(row["bitrate"] or 128)
            name = row["name"] or "/radio.mp3"
        else:
            try:
                srow = conn.execute(
                    "SELECT autodj_format, autodj_bitrate FROM stations "
                    "WHERE id=?", (station_id,)).fetchone()
                if srow:
                    fmt = (srow["autodj_format"] or "mp3").lower()
                    bitrate = int(srow["autodj_bitrate"] or 128)
            except Exception:
                pass
        conn.close()
    except Exception:
        pass
    if fmt not in ("mp3", "aac", "ogg", "opus"):
        fmt = "mp3"
    bitrate = min(max(bitrate, 8), 512)
    return fmt, bitrate, name


# ---------- Pós-processamento de áudio (Master_me / normalização) ----------
# Quando a estação escolhe um método na tela (Editar > AutoDJ >
# Pós-processamento), o ENCODER ÚNICO da estação ganha uma cadeia FFmpeg
# equivalente (EQ + compressor + normalização dinâmica + limiter) no
# mesmo processo que já codifica o mount — nenhum processo novo, nenhum
# re-encode extra; HLS e mounts secundários derivam dessa saída, então
# ouvem o mesmo processamento. Medido local (60 s de ruído rosa, MP3
# 128k, 1 thread): encode puro 0,61 s de CPU; cadeia completa 0,87 s
# (+0,4 ponto de um núcleo em tempo real). O loudnorm EBU R128 custaria
# 3,07 s (+4,1 pontos/estação) — inviável com 15 rádios em 2 vCPU — por
# isso a normalização é o dynaudnorm (barato, sem upsample p/ 192 kHz).
# Limite honesto: o encoder recebe o PCM já misturado (AutoDJ + DJ +
# relay), então "incluir transmissão ao vivo" desligado não exclui o DJ
# do processamento. Método salvo desconhecido (ex.: "stereo_tool" de
# versões antigas) = sem processamento.
def station_processing_filter(station_id: int) -> str:
    """Cadeia -af do pós-processamento da estação ('' = desligado)."""
    try:
        from database import get_conn
        conn = get_conn()
        row = conn.execute(
            "SELECT audio_processing_method, station_config"
            " FROM stations WHERE id=?", (station_id,)).fetchone()
        conn.close()
    except Exception:
        return ""
    if not row:
        return ""
    method = (row["audio_processing_method"] or "").strip().lower()
    if method in ("", "none"):
        return ""
    bk = {}
    try:
        bk = (json.loads(row["station_config"] or "{}")
              .get("backend_config") or {})
    except Exception:
        bk = {}
    if method == "liquidsoap":
        # "Normalização e compressão básica" oficial.
        return ("dynaudnorm=f=250:g=15:p=0.90:m=10,"
                "acompressor=threshold=-18dB:ratio=3:attack=20:"
                "release=250,alimiter=limit=0.89:level=false")
    if method == "master_me":
        preset = (bk.get("master_me_preset") or "music_general").lower()
        try:
            target = float(bk.get("master_me_loudness_target", -16))
        except (TypeError, ValueError):
            target = -16.0
        # Alvo de loudness da tela (-23 EBU .. -14 YouTube) vira o teto
        # do normalizador dinâmico: alvo mais alto = pico-alvo maior.
        peak = min(0.98, max(0.50, 0.90 + (target + 16) * 0.02))
        if preset == "speech_general":
            eq = "highpass=f=80,equalizer=f=3000:t=q:w=1:g=2,"
            comp = ("acompressor=threshold=-20dB:ratio=4:attack=10:"
                    "release=200:makeup=2,")
        elif preset == "ebu_r128":
            eq = "highpass=f=30,"
            comp = ("acompressor=threshold=-16dB:ratio=2:attack=30:"
                    "release=300,")
        else:  # music_general / apple_podcasts / youtube
            eq = "highpass=f=30,bass=g=1.5:f=100,treble=g=1:f=8000,"
            comp = ("acompressor=threshold=-18dB:ratio=3:attack=20:"
                    "release=250:makeup=1.5,")
        return (eq + comp
                + f"dynaudnorm=f=250:g=15:p={peak:.2f}:m=10,"
                + "alimiter=limit=0.89:level=false")
    return ""


class Broadcaster:
    def __init__(self, station_id: int, short_name: str):
        # Transmissão nova: limpa um pedido de parada antigo (ex.: o
        # broadcaster anterior foi parado e este nasce no lugar dele).
        from autodj import clear_skip, clear_stop
        clear_stop(station_id)
        clear_skip(station_id)
        # Restart do serviço/broadcaster também respeita
        # preserve_queue_on_restart (oficial: reset de filas no
        # restart, menos preserve/sequencial). Antes só o botão
        # manual aplicava e a fila inteira sobrevivia ao deploy.
        try:
            from autodj import apply_restart_queue_policy
            apply_restart_queue_policy(station_id)
        except Exception:
            pass
        self.station_id = station_id
        self.short_name = short_name
        # Formato/bitrate do ponto de montagem padrão da estação: o
        # stream de verdade sai nesse formato (mp3, aac, ogg, opus).
        self.format, self.bitrate, self.mount_name = get_default_mount(
            station_id)
        self.seq = 0
        self.chunks = deque(maxlen=240)  # ~2 min de áudio (8192 bytes ≈ 0,5 s)
        self.listeners = 0
        self.last_activity = time.time()
        self.running = True
        self.subscribers = set()
        self._emit_lock = threading.Lock()
        self.hls_dir = BASE / "data" / "stations" / short_name / "hls"
        self.hls_dir.mkdir(parents=True, exist_ok=True)
        self._hls_proc = None
        self._hls_q: "queue.Queue[bytes]" = queue.Queue(maxsize=120)
        self._hls_writer_started = False
        # Fila do normalizador (MP3 contínuo + HLS): o _run NUNCA escreve
        # direto no stdin dele — ver _feed_norm. Antes o write era
        # bloqueante no loop principal: quando o normalizador (re-encode
        # MP3 em tempo real) atrasava em CPU compartilhada,
        # o pipe enchía, o write travava e o _emit dos ouvintes MP3
        # parava junto — vão de ~1,3-1,5 s no stream e o player da
        # notificação do celular fechava/abria a cada transição. Agora o
        # normalizador é alimentado por thread própria e, se a fila
        # encher, o pedaço é descartado.
        self._norm_q: "queue.Queue[bytes]" = queue.Queue(maxsize=120)
        self._norm_proc = None
        self._norm_writer_started = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _emit(self, chunk: bytes):
        """Ouvintes MP3: recebem o áudio CONTÍNUO do normalizador (um só
        MP3, sem emenda entre as faixas), igual ao Liquidsoap do
        AzuraCast oficial. Antes recebiam o bruto direto do AutoDJ — a
        junção de um MP3 por faixa — e a emenda a cada troca fazia o
        decodificador do celular perder o sincronismo: o player da
        notificação fechava e abria a cada transição ("vácuo"). O
        navegador de desktop ressincroniza sozinho, por isso o problema
        só aparecia no celular. Custo: ~1-2 s a mais de latência no
        primeiro som (o normalizador precisa encher o buffer dele).
        """
        with self._emit_lock:
            self.seq += 1
            self.chunks.append((self.seq, chunk))
            for q in list(self.subscribers):
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    # Ouvinte lento: descarta o pedaço mais velho e
                    # fica na borda ao vivo, em vez de acumular
                    # minutos de atraso atrás do metadado.
                    try:
                        q.get_nowait()
                        q.put_nowait(chunk)
                    except Exception:
                        pass

    def _emit_hls(self, chunk: bytes):
        """Saída do normalizador: alimenta SÓ o HLS, fora do lock e via
        fila própria — se o processo HLS travar, a escrita no stdin dele
        NÃO pode parar a entrega aos ouvintes."""
        self._feed_hls(chunk)

    def _start_normalizer(self):
        ffmpeg = get_ffmpeg()
        if not ffmpeg:
            return None
        # Saída no formato/bitrate do ponto de montagem padrão da
        # estação (o usuário muda no painel e o stream muda de
        # verdade): mp3 -> MP3, aac -> ADTS, ogg -> Vorbis, opus -> Opus.
        fmt = (self.format or "mp3").lower()
        br = int(self.bitrate or 128)
        if fmt == "aac":
            out_args = ["-threads", "1", "-filter_threads", "1", "-aac_coder", "twoloop", "-f", "adts", "-b:a", f"{br}k"]
        elif fmt == "ogg":
            # libvorbis de verdade (o vorbis nativo do ffmpeg é fraco)
            out_args = ["-threads", "1", "-filter_threads", "1", "-c:a", "libvorbis", "-f", "ogg", "-b:a", f"{br}k"]
        elif fmt == "opus":
            out_args = ["-threads", "1", "-filter_threads", "1", "-c:a", "libopus", "-application", "audio", "-vbr", "on", "-f", "opus", "-b:a", f"{br}k"]
        else:
            out_args = ["-threads", "1", "-filter_threads", "1", "-compression_level", "2", "-f", "mp3", "-b:a", f"{br}k"]
        # Pós-processamento da estação (Master_me/
        # normalização) dentro do próprio encoder único: sem processo
        # novo e sem re-encode; desligado = comando idêntico ao de antes.
        self.processing_filter = station_processing_filter(self.station_id)
        af_args = (["-af", self.processing_filter]
                   if self.processing_filter else [])
        try:
            proc = register_process(subprocess.Popen(
                [ffmpeg, "-v", "error", "-threads", "1",
                 "-fflags", "nobuffer", "-flush_packets", "1",
                 "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0",
                 "-vn", *af_args, *out_args, "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        except Exception:
            return None

        def _reader():
            try:
                while True:
                    data = proc.stdout.read1(8192)
                    if not data:
                        break
                    # Saída contínua do normalizador: alimenta os
                    # ouvintes MP3 (sem emenda) E o HLS.
                    self._emit(data)
                    self._emit_hls(data)
            except Exception:
                pass
            finally:
                # EOF no stdout = processo acabou: colhe, sem zumbi.
                terminate_and_reap(proc, timeout=2)

        threading.Thread(target=_reader, daemon=True).start()
        return proc

    def _feed_norm(self, chunk: bytes):
        """Alimenta o normalizador (MP3 contínuo + HLS) sem bloquear o
        loop principal: põe na fila e a thread _norm_writer escreve no
        stdin dele. Se a fila estiver cheia (normalizador lento),
        descarta o pedaço — o HLS pode pular e o MP3 contínuo perde um
        pedaço, mas o loop principal (e o AutoDJ) nunca trava por causa
        dele."""
        if not self._norm_proc:
            return
        try:
            self._norm_q.put_nowait(chunk)
        except queue.Full:
            pass

    def _norm_writer(self):
        """Consome a fila do normalizador e escreve no stdin dele. Se o
        processo morrer, reinicia; se a fila encher, descarta (o HLS
        pode pular). Roda em thread própria para o _run nunca travar."""
        while self.running:
            try:
                chunk = self._norm_q.get(timeout=1)
            except queue.Empty:
                continue
            proc = self._norm_proc
            if not proc:
                continue
            try:
                proc.stdin.write(chunk)
                proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                terminate_and_reap(proc, timeout=2)
                self._norm_proc = self._start_normalizer()

    def _run(self):
        self._start_hls()
        self._norm_proc = self._start_normalizer()
        if self._norm_proc and not self._norm_writer_started:
            self._norm_writer_started = True
            threading.Thread(target=self._norm_writer, daemon=True).start()
        try:
            for chunk in radio_stream(self.station_id):
                if not self.running:
                    break
                # Os ouvintes MP3 recebem o stream CONTÍNUO do
                # normalizador (via a thread _reader dele) — nunca o
                # bruto com emenda. Se o normalizador não estiver
                # rodando (ex.: sem FFmpeg), emite o bruto direto
                # (degradado, com emenda, mas melhor que silêncio).
                if self._norm_proc is None:
                    self._emit(chunk)
                self._feed_norm(chunk)
        except Exception as e:
            # Antes a thread morria em silêncio e ninguém recriava a
            # transmissão até o próximo ouvinte ou restart do servidor.
            print(f"ERRO: transmissão da estação {self.station_id} "
                  f"({self.short_name}) parou: {e!r} — o vigia vai reiniciar")
        finally:
            self.running = False
            norm = self._norm_proc
            self._norm_proc = None
            if norm is not None:
                terminate_and_reap(norm, timeout=2)
            self._stop_hls()

    def stop(self):
        """Para a transmissão (o loop _run sai e limpa os processos).

        Marca também o pedido de parada no AutoDJ: sem ele, um trecho
        longo (ex.: relay de 30 min) continuava tocando até o fim mesmo
        com a estação parada."""
        self.running = False
        try:
            from autodj import request_stop
            request_stop(self.station_id)
        except Exception:
            pass

    def _start_hls(self):
        # HLS desligado na estação? Não inicia o processo de HLS.
        # Duração e quantidade de segmentos vêm das configurações da estação.
        seg_dur, seg_count = 2, 6
        hls_profile, hls_bitrate, seg_overhead = "aac_low", 128, 0
        try:
            from database import get_conn
            conn = get_conn()
            row = conn.execute(
                "SELECT hls_enabled, hls_segment_duration, hls_segments,"
                " hls_segments_overhead FROM stations WHERE id=?",
                (self.station_id,)).fetchone()
            # Primeiro stream HLS cadastrado define formato/bitrate
            # (antes era sempre AAC 128k fixo, cadastro era enfeite).
            stream = conn.execute(
                "SELECT format, bitrate FROM station_hls_streams"
                " WHERE station_id=? ORDER BY id LIMIT 1",
                (self.station_id,)).fetchone()
            conn.close()
            if row is not None and not row["hls_enabled"]:
                self._hls_proc = None
                return
            if row is not None:
                seg_dur = int(row["hls_segment_duration"] or 2)
                seg_count = int(row["hls_segments"] or 6)
                seg_dur = min(max(seg_dur, 2), 30)
                seg_count = min(max(seg_count, 3), 30)
                seg_overhead = int(row["hls_segments_overhead"] or 0)
            if stream is not None:
                # Encoder AAC nativo do ffmpeg não suporta perfis
                # HE/HEv2 (sem libfdk-aac): cai para aac_low no
                # bitrate cadastrado em vez de o HLS não gerar nada.
                hls_profile = "aac_low"
                hls_bitrate = min(max(int(stream["bitrate"] or 128), 16), 320)
        except Exception:
            pass
        ffmpeg = get_ffmpeg()
        if not ffmpeg:
            self._hls_proc = None
            return
        try:
            self._hls_proc = register_process(subprocess.Popen(
                [ffmpeg, "-v", "error", "-threads", "1", "-i", "pipe:0",
                 "-c:a", "aac", "-aac_coder", "twoloop",
                 "-profile:a", hls_profile,
                 "-b:a", f"{hls_bitrate}k",
                 "-f", "hls", "-hls_time", str(seg_dur),
                 "-hls_list_size", str(seg_count),
                 "-hls_delete_threshold", str(max(seg_overhead, 0)),
                 "-hls_flags", "delete_segments+append_list",
                 str(self.hls_dir / "stream.m3u8")],
                stdin=subprocess.PIPE))
        except Exception:
            self._hls_proc = None
        if self._hls_proc and not self._hls_writer_started:
            self._hls_writer_started = True
            threading.Thread(target=self._hls_writer, daemon=True).start()

    def _hls_writer(self):
        """Consome a fila HLS e escreve no stdin do ffmpeg. Se o processo
        morrer, reinicia; se a fila encher, descarta (o HLS pode pular)."""
        while self.running:
            try:
                chunk = self._hls_q.get(timeout=1)
            except queue.Empty:
                continue
            proc = self._hls_proc
            if not proc:
                continue
            try:
                proc.stdin.write(chunk)
                proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                self._stop_hls()
                self._start_hls()

    def _feed_hls(self, chunk: bytes):
        if not self._hls_proc:
            return
        try:
            self._hls_q.put_nowait(chunk)
        except queue.Full:
            pass

    def _stop_hls(self):
        if self._hls_proc:
            proc, self._hls_proc = self._hls_proc, None
            terminate_and_reap(proc, timeout=2)
        # Remove a playlist e os segmentos: HLS desligado não deixa arquivo
        # velho respondendo 200.
        try:
            for f in self.hls_dir.glob("stream*.m3u8"):
                f.unlink(missing_ok=True)
            for f in self.hls_dir.glob("*.ts"):
                f.unlink(missing_ok=True)
        except Exception:
            pass

    def subscribe(self) -> "queue.Queue[bytes]":
        q: queue.Queue[bytes] = queue.Queue(maxsize=240)
        with self._emit_lock:
            self.subscribers.add(q)
            # Começa do pedaço mais recente (borda ao vivo), alinhado no
            # próximo frame: o ouvinte novo recebe o stream já num
            # limite de frame, então o player sincroniza e começa mais
            # rápido (sem alinhar, os primeiros ~300 bytes são resto de
            # frame e o navegador demora vários segundos para tocar).
            # MP3 e AAC (ADTS) usam sync 0xFF; OGG/Opus usam "OggS".
            # Rajada inicial de ~2 s de áudio, proporcional ao
            # bitrate do mount, por BYTES (não por nº de pedaços).
            # Com 8 s o player ficava ~10 s atrás do painel/metadado
            # (Antônio, 2026-12-19: "no Azura normal não tem esse
            # delay"); 2 s enche o buffer do navegador e o ouvinte
            # entra praticamente na borda ao vivo.
            burst_bytes = int(2 * (self.bitrate or 128) * 1000 / 8)
            tail = b"".join(c for _, c in list(self.chunks))[-burst_bytes:]
            start = 0
            if self.format in ("ogg", "opus"):
                idx = tail.find(b"OggS")
                start = idx if idx >= 0 else 0
            else:
                for i in range(len(tail) - 1):
                    if tail[i] == 0xFF and (tail[i + 1] & 0xE0) == 0xE0:
                        start = i
                        break
            tail = tail[start:]
            for i in range(0, len(tail), 8192):
                try:
                    q.put_nowait(tail[i:i + 8192])
                except queue.Full:
                    break
        self.listeners += 1
        self.last_activity = time.time()
        return q

    def unsubscribe(self, q: "queue.Queue[bytes]"):
        with self._emit_lock:
            self.subscribers.discard(q)
        self.listeners -= 1
        self.last_activity = time.time()

    def stream_from(self, start_seq: int):
        """Gerador para um ouvinte (compatibilidade): lê do deque."""
        self.listeners += 1
        self.last_activity = time.time()
        last = start_seq
        try:
            while self.running or self.chunks:
                new = [(s, c) for (s, c) in self.chunks if s > last]
                if new:
                    for s, c in new:
                        last = s
                        yield c
                    self.last_activity = time.time()
                else:
                    if not self.running:
                        return
                    time.sleep(0.15)
        finally:
            self.listeners -= 1
            self.last_activity = time.time()


# ---------- Transcoder compartilhado de mount secundário ----------
# Antes cada ouvinte de mount secundário ganhava um ffmpeg próprio.
# Agora um transcoder por (estação, mount) serve todos os ouvintes,
# nasce no primeiro ouvinte e para após 45 s sem ninguém — mount
# secundário sem ouvinte custa zero CPU.
_DEMUXER = {"mp3": "mp3", "aac": "adts", "ogg": "ogg", "opus": "ogg"}
_MUXER = {"mp3": "mp3", "aac": "adts", "ogg": "ogg", "opus": "opus"}
_transcoders = {}
_transcoders_lock = threading.Lock()


class MountTranscoder:
    def __init__(self, broadcaster, mount_name, fmt, bitrate):
        self.broadcaster = broadcaster
        self.mount_name = mount_name
        self.format = fmt
        self.bitrate = bitrate
        self.chunks = deque(maxlen=240)
        self.subscribers = set()
        self.listeners = 0
        self.last_activity = time.time()
        self.running = True
        self._lock = threading.Lock()
        self._proc = None
        self._src_q = broadcaster.subscribe()
        threading.Thread(target=self._run, daemon=True).start()

    def _start_proc(self):
        ffmpeg = get_ffmpeg()
        if not ffmpeg:
            return None
        try:
            return register_process(subprocess.Popen(
                [ffmpeg, "-v", "error", "-threads", "1",
                 # Start frio rápido: sem probesize/analyzeduration
                 # padrão o ffmpeg esperava segundos de stream em
                 # tempo real p/ sondar a entrada (mount secundário
                 # demorava ~5 s p/ o 1º áudio). Formato já é
                 # conhecido; sonda mínima + flush imediato.
                 "-probesize", "32768", "-analyzeduration", "0",
                 "-fflags", "nobuffer",
                 "-f", _DEMUXER.get(self.broadcaster.format, "mp3"),
                 "-i", "pipe:0", "-vn", "-flush_packets", "1",
                 "-threads", "1", "-filter_threads", "1",
                 *(["-aac_coder", "twoloop"] if self.format == "aac"
                   else ["-compression_level", "2"] if self.format == "mp3"
                   else ["-c:a", "libvorbis"] if self.format == "ogg"
                   else ["-c:a", "libopus", "-application", "audio",
                         "-vbr", "on"] if self.format == "opus"
                   else []),
                 "-b:a", f"{self.bitrate}k", "-f", _MUXER[self.format], "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        except Exception:
            return None

    def _run(self):
        self._proc = self._start_proc()
        if self._proc is None:
            self.running = False
            return

        def _feed():
            try:
                while self.running:
                    try:
                        chunk = self._src_q.get(timeout=1)
                    except queue.Empty:
                        if not self.broadcaster.running:
                            break
                        if self.listeners == 0 and \
                                time.time() - self.last_activity > 45:
                            break
                        continue
                    self._proc.stdin.write(chunk)
                    self._proc.stdin.flush()
            except Exception:
                pass
            finally:
                self.running = False
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass

        threading.Thread(target=_feed, daemon=True).start()
        try:
            while True:
                data = self._proc.stdout.read1(8192)
                if not data:
                    break
                with self._lock:
                    self.chunks.append(data)
                    for q in list(self.subscribers):
                        try:
                            q.put_nowait(data)
                        except queue.Full:
                            try:
                                q.get_nowait()
                                q.put_nowait(data)
                            except Exception:
                                pass
        except Exception:
            pass
        finally:
            self.running = False
            terminate_and_reap(self._proc, timeout=2)
            try:
                self.broadcaster.unsubscribe(self._src_q)
            except Exception:
                pass
            with _transcoders_lock:
                key = (self.broadcaster.station_id, self.mount_name)
                if _transcoders.get(key) is self:
                    _transcoders.pop(key, None)

    def subscribe(self):
        q: "queue.Queue[bytes]" = queue.Queue(maxsize=240)
        with self._lock:
            self.subscribers.add(q)
            burst_bytes = int(2 * (self.bitrate or 128) * 1000 / 8)
            tail = b"".join(list(self.chunks))[-burst_bytes:]
            start = 0
            if self.format in ("ogg", "opus"):
                idx = tail.find(b"OggS")
                start = idx if idx >= 0 else 0
            else:
                for i in range(len(tail) - 1):
                    if tail[i] == 0xFF and (tail[i + 1] & 0xE0) == 0xE0:
                        start = i
                        break
            tail = tail[start:]
            for i in range(0, len(tail), 8192):
                try:
                    q.put_nowait(tail[i:i + 8192])
                except queue.Full:
                    break
        self.listeners += 1
        self.last_activity = time.time()
        return q

    def unsubscribe(self, q):
        with self._lock:
            self.subscribers.discard(q)
        self.listeners = max(0, self.listeners - 1)
        self.last_activity = time.time()


def get_mount_transcoder(broadcaster, mount_name, fmt, bitrate):
    """Transcoder compartilhado do mount secundário (sob demanda)."""
    key = (broadcaster.station_id, mount_name)
    with _transcoders_lock:
        t = _transcoders.get(key)
        if t is None or not t.running or t.broadcaster is not broadcaster \
                or t.format != fmt or t.bitrate != bitrate:
            t = MountTranscoder(broadcaster, mount_name, fmt, bitrate)
            _transcoders[key] = t
        return t


def get_broadcaster(station_id: int, short_name: str) -> Broadcaster:
    with _lock:
        b = _broadcasters.get(station_id)
        if b is None or not b.running:
            b = Broadcaster(station_id, short_name)
            _broadcasters[station_id] = b
        return b


def restart_broadcaster(station_id: int, short_name: str) -> Broadcaster:
    """Para e recria o broadcaster da estação (aplica mudanças de HLS)."""
    with _lock:
        old = _broadcasters.get(station_id)
        if old is not None:
            old.stop()
        b = Broadcaster(station_id, short_name)
        _broadcasters[station_id] = b
        return b
