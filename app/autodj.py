"""AutoDJ e transmissão.

Escolhe a próxima música respeitando agendamento, tipo e peso da playlist,
evita repetições e transmite o áudio com FFmpeg (sem Liquidsoap).

Tipos de playlist (iguais aos do AzuraCast):
- default/general: rotação geral, por peso
- once_per_x_songs: toca 1 vez a cada X músicas (trigger_value = X)
- once_per_x_minutes: 1 vez a cada X minutos (trigger_value = X)
- once_per_hour: 1 vez por hora
- scheduled: só toca no horário agendado
- advanced: rotação geral (o código Liquidsoap personalizado não se aplica)

Fontes de playlist (iguais às do AzuraCast):
- songs: músicas da mídia (padrão)
- remote_url: stream de outra rádio (remote_url + remote_type stream/playlist)
- requests: só toca via pedidos (fora da rotação normal do AutoDJ)
"""

import json
import os
import random
import re
import subprocess
import threading
import time
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from database import get_conn
from ffmpeg import (get_ffmpeg, get_ffprobe, register_process,
                    terminate_and_reap)
from timeutil import now_local, now_utc, parse_utc, station_tz

BASE = Path(__file__).resolve().parent.parent
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".oga", ".flac", ".wav", ".aac",
              ".opus", ".wma"}


class UploadRejected(Exception):
    """Upload recusado ANTES de tocar no arquivo existente."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def max_upload_bytes() -> int:
    try:
        mb = float(os.environ.get("TROCO_MAX_UPLOAD_MB") or 512)
    except ValueError:
        mb = 512.0
    return int(mb * 1024 * 1024)


def folder_used_bytes(folder) -> int:
    folder = Path(folder)
    total = 0
    if folder.exists():
        for p in folder.rglob("*"):
            try:
                if p.is_file() and not p.name.startswith(".upload-") \
                        and not p.name.startswith(".sftp-upload-"):
                    total += p.stat().st_size
            except OSError:
                pass
    return total


def quota_for_station(station: dict, kind: str = "station_media") -> int:
    """Cota real da estação p/ o tipo (local de armazenamento dela;
    sem cota no local, o padrão do plano: TROCO_STATION_QUOTA_GB/20 GB,
    o mesmo total que a tela de cota mostra)."""
    col = {"station_media": "media_storage_location_id",
           "station_podcasts": "podcasts_storage_location_id",
           "station_recordings": "recordings_storage_location_id"}.get(kind)
    loc_id = (station or {}).get(col) if col else None
    if loc_id:
        try:
            conn = get_conn()
            try:
                row = conn.execute(
                    "SELECT quota_bytes FROM storage_locations WHERE id=?",
                    (loc_id,)).fetchone()
            finally:
                conn.close()
            if row and int(row[0] or 0) > 0:
                return int(row[0])
        except Exception:
            pass
    try:
        gb = float(os.environ.get("TROCO_STATION_QUOTA_GB") or 20)
    except ValueError:
        gb = 20.0
    return int(gb * 1024 ** 3)


def check_audio_upload(station: dict, filename: str, size: int, folder,
                       kind: str = "station_media", replacing=None,
                       max_bytes: int | None = None):
    """Extensão, tamanho e cota — sem escrever nada no destino."""
    ext = Path(filename or "").suffix.lower()
    if ext not in AUDIO_EXTS:
        raise UploadRejected(
            400, "Formato não aceito (envie MP3, M4A, OGG, FLAC, WAV, "
                 "AAC, OPUS ou WMA)")
    if size <= 0:
        raise UploadRejected(400, "Arquivo vazio")
    limit = max_bytes if max_bytes is not None else max_upload_bytes()
    if size > limit:
        raise UploadRejected(
            413, f"Arquivo acima do limite de {limit // (1024 * 1024)} MB")
    quota = quota_for_station(station, kind)
    used = folder_used_bytes(folder)
    old_size = 0
    if replacing is not None:
        try:
            if Path(replacing).exists():
                old_size = Path(replacing).stat().st_size
        except OSError:
            pass
    if used - old_size + size > quota:
        raise UploadRejected(
            413, "Cota de armazenamento da estação atingida "
                 f"({used - old_size + size} de {quota} bytes)")


def _audio_magic_ok(path: Path) -> bool:
    """Assinatura mínima do formato (só quando não há ffprobe p/ validar;
    com ffprobe, quem valida é ele)."""
    try:
        head = Path(path).open("rb").read(16)
    except OSError:
        return False
    if head.startswith(b"ID3") or head.startswith(b"fLaC") \
            or head.startswith(b"OggS") or head.startswith(b"RIFF") \
            or head[4:8] == b"ftyp" or head.startswith(b"\x30\x26\xb2\x75"):
        return True
    # MP3/AAC crus: sincronismo de frame 0xFFEx/0xFFFx.
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0


def finalize_audio_upload(station: dict, dest: Path, tmp: Path, folder,
                          kind: str = "station_media",
                          max_bytes: int | None = None,
                          keep_unprocessable: bool = True) -> dict:
    """Valida o temporário e só então troca o destino (os.replace).

    Inválido/cota/extensão: o arquivo existente fica intacto. Arquivo
    novo inválido vira mídia não processável (como no oficial), salvo
    keep_unprocessable=False (fallback/episódio: nada fica)."""
    dest, tmp = Path(dest), Path(tmp)
    try:
        size = tmp.stat().st_size
        check_audio_upload(station, dest.name, size, folder, kind=kind,
                           replacing=dest, max_bytes=max_bytes)
        meta = probe_media(tmp)
        if meta.get("ok") and not get_ffprobe() \
                and not _audio_magic_ok(tmp):
            meta = {**meta, "ok": False}
        if not meta.get("ok"):
            if dest.exists() or not keep_unprocessable:
                tmp.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, dest)
                conn = get_conn()
                try:
                    conn.execute(
                        "INSERT INTO unprocessable_media"
                        " (station_id, path, filename, error)"
                        " VALUES (?,?,?,?)",
                        (station["id"], str(dest), dest.name,
                         "Não foi possível processar o arquivo "
                         "(formato inválido ou corrompido)"))
                    conn.commit()
                finally:
                    conn.close()
            raise UploadRejected(
                422, "Arquivo não processável — veja em Mídia não processável")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, dest)
        return meta
    except UploadRejected:
        tmp.unlink(missing_ok=True)
        raise
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def upload_tmp_path(dest: Path) -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest.parent / f".upload-{uuid.uuid4().hex}{dest.suffix.lower()}"


def _ffmpeg_bin():
    """Caminho do ffmpeg, ou FileNotFoundError se não houver nenhum."""
    path = get_ffmpeg()
    if not path:
        raise FileNotFoundError("ffmpeg não encontrado")
    return path


def media_dir(short_name: str) -> Path:
    path = BASE / "data" / "stations" / short_name / "media"
    path.mkdir(parents=True, exist_ok=True)
    return path


def resolve_media_path(media, conn=None):
    """Resolve o arquivo de uma mídia.

    O `path` gravado no banco pode ser um caminho absoluto de outra
    máquina (ex.: outro servidor). Nesse caso o arquivo existe no disco, mas em outro
    lugar — o AutoDJ pulava a música como se não existisse. Resolve
    tentando, nesta ordem: o caminho gravado; o arquivo de mesmo nome
    (busca recursiva) na pasta media/ da estação nesta máquina.
    Devolve o Path ou None. `conn` é opcional; sem ela, o short_name é
    lido do banco quando preciso.
    """
    stored = (media.get("path") or "").strip()
    if stored:
        p = Path(stored)
        if p.exists():
            return p
    name = Path(stored).name if stored else (media.get("filename") or "")
    if not name:
        return None
    short = media.get("short_name") or ""
    if not short:
        c = conn
        own = False
        if c is None:
            from database import get_conn
            c = get_conn()
            own = True
        try:
            row = c.execute(
                "SELECT short_name FROM stations WHERE id=?",
                (media.get("station_id"),)).fetchone()
            short = (row["short_name"] if row else "") or ""
        finally:
            if own:
                c.close()
    if not short:
        return None
    base = BASE / "data" / "stations" / short / "media"
    if not base.exists():
        return None
    # Arquivo direto ou em subpasta (ex.: Músicas/, Vinhetas/).
    for cand in (base / name, *base.rglob(name)):
        if cand.is_file():
            return cand
    return None


def probe_media(path: Path, low_priority: bool = False):
    """Lê título, artista, álbum e duração com ffprobe.

    Retorna também "ok": False quando o arquivo não pôde ser processado
    (vai para a lista de mídia não processável, como no AzuraCast).
    """
    ffprobe = get_ffprobe()
    if not ffprobe:
        # Sem ffprobe (nem do sistema, nem estático): aceita o arquivo com
        # os metadados do nome, em vez de rejeitar o upload.
        return {"title": path.stem, "artist": "", "album": "", "genre": "",
                "duration": 0, "ok": True}
    try:
        # low_priority (backfill): ffprobe com nice alto — só usa CPU
        # que sobra das rádios no ar, nunca compete com o áudio.
        _preexec = None
        if low_priority:
            def _preexec():
                try:
                    os.nice(15)
                except Exception:
                    pass
        out = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json",
             "-show_format", str(path)],
            capture_output=True, text=True, timeout=15,
            preexec_fn=_preexec,
        )
    except FileNotFoundError:
        # ffprobe não instalado (ex.: servidor sem ffmpeg): aceita o
        # arquivo com os metadados do nome, em vez de rejeitar o upload.
        # A duração fica 0 até o ffprobe existir; o áudio toca normalmente
        # quando o ffmpeg estiver instalado.
        return {"title": path.stem, "artist": "", "album": "", "genre": "",
                "duration": 0, "ok": True}
    except Exception:
        return {"title": path.stem, "artist": "", "album": "", "genre": "",
                "duration": 0, "ok": False}
    try:
        data = json.loads(out.stdout or "{}")
        fmt = data.get("format", {})
        if not fmt:
            return {"title": path.stem, "artist": "", "album": "",
                    "duration": 0, "ok": False}
        tags = fmt.get("tags", {})
        lower = {k.lower(): v for k, v in tags.items()}
        return {
            "title": lower.get("title", path.stem),
            "artist": lower.get("artist", ""),
            "album": lower.get("album", ""),
            "genre": lower.get("genre", ""),
            "duration": float(fmt.get("duration", 0) or 0),
            "ok": True,
        }
    except Exception:
        return {"title": path.stem, "artist": "", "album": "", "genre": "",
                "duration": 0, "ok": False}


def analyze_audio(path: Path) -> dict:
    """Análise de áudio da música (AutoCue + ReplayGain + volume médio).

    Igual ao AutoCue do AzuraCast: detecta o silêncio do começo e do fim
    para cortar a música (cue_in/cue_out) e mede o ganho ReplayGain e o
    volume médio/máximo. Usa o FFmpeg; sem ele, devolve {} e nada muda.
    """
    from ffmpeg import get_ffmpeg
    ff = get_ffmpeg()
    if not ff:
        return {}
    out = {"cue_in": 0.0, "cue_out": 0.0, "track_gain": None,
           "track_peak": None, "mean_volume": None, "max_volume": None}
    dur = 0.0
    try:
        meta = probe_media(path)
        dur = float(meta.get("duration") or 0)
    except Exception:
        pass
    try:
        r = subprocess.run(
            [ff, "-v", "info", "-i", str(path), "-af",
             "silencedetect=noise=-50dB:d=0.5,volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120,
        )
        err = r.stderr or ""
        silences = []
        for m in re.finditer(r"silence_start: ([0-9.]+).*?silence_end: ([0-9.]+)",
                             err, re.S):
            silences.append((float(m.group(1)), float(m.group(2))))
        if silences:
            # Silêncio no começo (começa em ~0) = cue_in.
            if silences[0][0] <= 0.6:
                out["cue_in"] = round(silences[0][1], 2)
            # Silêncio no fim (termina perto da duração) = cue_out.
            if dur > 0 and silences[-1][1] >= dur - 0.6:
                out["cue_out"] = round(silences[-1][0], 2)
        mv = re.search(r"mean_volume: (-?[0-9.]+) dB", err)
        if mv:
            out["mean_volume"] = float(mv.group(1))
        mx = re.search(r"max_volume: (-?[0-9.]+) dB", err)
        if mx:
            out["max_volume"] = float(mx.group(1))
    except Exception:
        pass
    try:
        r = subprocess.run(
            [ff, "-v", "info", "-i", str(path), "-af", "replaygain",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=120,
        )
        err = r.stderr or ""
        tg = re.search(r"track_gain = ([+-]?[0-9.]+) dB", err)
        if tg:
            out["track_gain"] = float(tg.group(1))
        tp = re.search(r"track_peak = ([0-9.]+)", err)
        if tp:
            out["track_peak"] = float(tp.group(1))
    except Exception:
        pass
    return out


def extract_cover_art(path: Path, out: Path) -> bool:
    """Extrai a capa embutida no áudio (ID3 APIC, FLAC etc.) com o ffmpeg.

    Sem ela, a música upada com capa mostrava só a arte genérica laranja,
    porque a importação lia título/artista/duração mas ignorava a imagem.
    """
    ff = get_ffmpeg()
    if not ff:
        return False
    try:
        r = subprocess.run(
            [ff, "-y", "-v", "error", "-threads", "1", "-i", str(path),
             "-map", "0:v:0", "-frames:v", "1", "-q:v", "2", str(out)],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0 and out.exists() and out.stat().st_size > 0
    except Exception:
        return False


def fetch_external_album_art_url(artist, title, album="", timeout=5):
    """Capa em serviço externo (Configurações > Serviços > Album Art).

    Com chave Last.fm configurada, consulta o Last.fm (track.getInfo);
    sem chave ou sem resultado, cai na busca pública do iTunes.
    Devolve a URL da imagem ou None. Nunca levanta: capa é enfeite e
    não pode travar upload nem nowplaying.
    """
    artist = (artist or "").strip()
    title = (title or "").strip()
    if not artist or not title:
        return None
    import urllib.parse
    try:
        from database import get_settings
        api_key = str(get_settings().get("last_fm_api_key") or "").strip()
    except Exception:
        api_key = ""
    if api_key:
        try:
            params = urllib.parse.urlencode({
                "method": "track.getInfo", "api_key": api_key,
                "artist": artist, "track": title, "format": "json",
                "autocorrect": "1"})
            req = urllib.request.Request(
                "https://ws.audioscrobbler.com/2.0/?" + params,
                headers={"User-Agent": "TrocoRadios/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read(262144).decode("utf-8", "ignore"))
            images = ((data.get("track") or {}).get("album") or {}).get("image") or []
            for img in reversed(images):
                url = str(img.get("#text") or "").strip()
                # O Last.fm devolve uma imagem placeholder conhecida
                # quando não tem capa; ela não vale como capa.
                if url and "2a96cbd8b46e442fc41c2b86b821562f" not in url:
                    return url
        except Exception:
            pass
    try:
        term = " ".join(x for x in (artist, album or title) if x)
        params = urllib.parse.urlencode({
            "term": term, "media": "music", "entity": "song", "limit": "1"})
        req = urllib.request.Request(
            "https://itunes.apple.com/search?" + params,
            headers={"User-Agent": "TrocoRadios/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(262144).decode("utf-8", "ignore"))
        results = data.get("results") or []
        if results:
            url = str(results[0].get("artworkUrl100") or "").strip()
            if url:
                return url.replace("100x100", "600x600")
    except Exception:
        pass
    return None


def download_album_art(url, out: Path) -> bool:
    """Baixa a capa externa validando tipo/tamanho antes de gravar."""
    try:
        from database import url_blocked_as_local
        if url_blocked_as_local(url):
            return False
        req = urllib.request.Request(
            url, headers={"User-Agent": "TrocoRadios/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read(5 * 1024 * 1024 + 1)
        if not data or len(data) > 5 * 1024 * 1024:
            return False
        if not (data.startswith(b"\xff\xd8\xff")
                or data.startswith(b"\x89PNG")
                or data[:4] == b"RIFF" and data[8:12] == b"WEBP"
                or data.startswith((b"GIF87a", b"GIF89a"))):
            return False
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return True
    except Exception:
        return False


def auto_assign_folder_playlist(station_id, media_id, dest):
    """Pasta com nome de playlist marca a música nela sozinha (como no
    oficial, ao atribuir a pasta): ex. pasta "Músicas" -> playlist
    "Músicas". Vale pra upload, SFTP e importação."""
    try:
        folder = Path(dest).parent.name
        if not folder:
            return
        conn = get_conn()
        pl = conn.execute(
            "SELECT id FROM playlists WHERE station_id=? AND "
            "lower(name)=lower(?)", (station_id, folder)).fetchone()
        if pl:
            exists = conn.execute(
                "SELECT 1 FROM playlist_media WHERE playlist_id=? "
                "AND media_id=?", (pl["id"], media_id)).fetchone()
            if not exists:
                pos = conn.execute(
                    "SELECT COALESCE(MAX(position),-1)+1 p FROM "
                    "playlist_media WHERE playlist_id=?",
                    (pl["id"],)).fetchone()["p"]
                conn.execute(
                    "INSERT INTO playlist_media (playlist_id, media_id, "
                    "position) VALUES (?,?,?)", (pl["id"], media_id, pos))
                conn.commit()
        conn.close()
    except Exception:
        pass


def import_media_file(station: dict, dest: Path) -> dict:
    """Importa um arquivo já salvo no disco para a tabela media.

    Mesma lógica do upload do painel antigo (probe + AutoCue/ReplayGain
    quando ligados na estação + INSERT). Levanta ValueError quando o
    arquivo não pôde ser processado (vai para mídia não processável).
    Retorna a linha inserida como dict.
    """
    meta = probe_media(dest)
    if not meta.get("ok"):
        conn = get_conn()
        conn.execute(
            "INSERT INTO unprocessable_media (station_id, path, filename, error)"
            " VALUES (?,?,?,?)",
            (station["id"], str(dest), dest.name,
             "Não foi possível processar o arquivo (formato inválido ou corrompido)"),
        )
        conn.commit()
        conn.close()
        raise ValueError("Não foi possível processar o arquivo")
    # AutoCue e ReplayGain removidos por decisão do projeto (economia de
    # CPU): a análise pesada (silencedetect/replaygain) não roda mais
    # ao importar música, e nenhum ponto de cue é gravado — a música
    # toca inteira, sem cortar o silêncio.
    analysis = {}
    # Sem cue = NULL (campo vazio no formulário), não 0 gravado.
    cue_in = None
    cue_out = None
    rg = {"track_gain": analysis.get("track_gain"),
          "track_peak": analysis.get("track_peak")} if analysis.get("track_gain") is not None else ""
    conn = get_conn()
    # Mesmo caminho já cadastrado (re-upload validado por cima): atualiza
    # a MESMA linha — id, playlists, cue/fade e campos personalizados
    # ficam; antes inseria duplicata apontando p/ o mesmo arquivo.
    existing = None
    for cand in conn.execute(
            "SELECT * FROM media WHERE station_id=? AND filename=?",
            (station["id"], dest.name)).fetchall():
        if str(cand["path"]) == str(dest) or \
                str(cand["path"] or "").endswith("/" + dest.name) and \
                Path(cand["path"]).parent.name == dest.parent.name:
            existing = cand
            break
    if existing is not None:
        conn.execute(
            "UPDATE media SET path=?, filename=?, title=?, artist=?,"
            " album=?, genre=?, duration=?, size=? WHERE id=?",
            (str(dest), dest.name, meta["title"], meta["artist"],
             meta["album"], meta.get("genre", ""), meta["duration"],
             dest.stat().st_size, existing["id"]))
        media_id = existing["id"]
    else:
        cur = conn.execute(
            "INSERT INTO media (station_id, path, filename, title, artist, album,"
            " genre, duration, size, cue_in, cue_out, auto_cue, replaygain,"
            " mean_volume, max_volume) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (station["id"], str(dest), dest.name, meta["title"], meta["artist"],
             meta["album"], meta.get("genre", ""), meta["duration"],
             dest.stat().st_size, cue_in, cue_out,
             json.dumps({"cue_in": cue_in, "cue_out": cue_out,
                         "computed_at": datetime.now(timezone.utc).isoformat()})
             if analysis else "",
             json.dumps(rg) if rg else "",
             analysis.get("mean_volume"), analysis.get("max_volume")),
        )
        media_id = cur.lastrowid
    conn.execute(
        "DELETE FROM unprocessable_media WHERE station_id=? AND path=?",
        (station["id"], str(dest)))
    conn.commit()
    row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    conn.close()
    # Capa embutida no arquivo: extrai para a pasta de arte da estação e
    # liga na mídia, para aparecer no "Tocando agora" e na página pública.
    try:
        art_dir = BASE / "data" / "stations" / station["short_name"] / "art"
        art_dir.mkdir(parents=True, exist_ok=True)
        out = art_dir / f"{row['id']}.jpg"
        got_art = extract_cover_art(dest, out)
        if not got_art:
            # use_external_album_art_when_processing_media: sem capa
            # embutida, busca fora e guarda como capa da mídia.
            try:
                from database import get_settings, setting_bool
                if setting_bool(
                        get_settings(),
                        "use_external_album_art_when_processing_media",
                        False):
                    art_url = fetch_external_album_art_url(
                        row["artist"], row["title"], row["album"])
                    got_art = bool(art_url
                                   and download_album_art(art_url, out))
            except Exception:
                got_art = False
        if got_art:
            conn = get_conn()
            conn.execute("UPDATE media SET art_path=? WHERE id=?",
                         (str(out), row["id"]))
            conn.commit()
            conn.close()
            row = dict(row)
            row["art_path"] = str(out)
    except Exception:
        pass
    auto_assign_folder_playlist(station["id"], row["id"], dest)
    return dict(row)


_AUDIO_SETTINGS_CACHE = {}
_AUDIO_SETTINGS_AT = {}


def _station_audio_settings(station_id: int) -> dict:
    """Config de áudio da estação (ReplayGain, loudnorm).

    Cache de 60 s para não bater no banco a cada música.
    """
    now = time.time()
    if station_id in _AUDIO_SETTINGS_CACHE and \
            now - _AUDIO_SETTINGS_AT.get(station_id, 0) < 60:
        return _AUDIO_SETTINGS_CACHE[station_id]
    cfg = {"replaygain": False, "loudnorm": False}
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT enable_replaygain_metadata, audio_processing_method"
            " FROM stations WHERE id=?",
            (station_id,)).fetchone()
        conn.close()
        if row:
            # ReplayGain e pós-processamento (loudnorm) removidos a
            # decisão do projeto: ficam sempre desligados, independente
            # do que estiver salvo na estação.
            cfg["replaygain"] = False
            cfg["loudnorm"] = False
    except Exception:
        pass
    _AUDIO_SETTINGS_CACHE[station_id] = cfg
    _AUDIO_SETTINGS_AT[station_id] = now
    return cfg


def _effective_amp(media: dict) -> float:
    """Volume final da música em dB: o manual (amplify) + o ganho
    ReplayGain medido, quando a estação tem ReplayGain ligado."""
    amp = float(media.get("amplify") or 0)
    sid = media.get("station_id")
    if sid:
        cfg = _station_audio_settings(int(sid))
        if cfg["replaygain"] and media.get("replaygain"):
            try:
                rg = json.loads(media["replaygain"])
                if rg.get("track_gain") is not None:
                    amp += float(rg["track_gain"])
            except Exception:
                pass
    return max(-12.0, min(12.0, amp))



def _hhmm_min(text) -> int:
    h, m = str(text)[:5].split(":")
    return int(h) * 60 + int(m)


def _time_in_range(now: str, start: str, end: str) -> bool:
    """HH:MM dentro da janela? Igual ao oficial: end<start atravessa a
    meia-noite; end==start NÃO é 24 h — é janela de 15 minutos a partir
    do início (Scheduler cria [start, start+15min); a tela promete o
    mesmo). Antes end==start valia o dia todo no motor."""
    now_m, start_m, end_m = _hhmm_min(now), _hhmm_min(start), _hhmm_min(end)
    if end_m == start_m:
        return (now_m - start_m) % 1440 < 15
    if end_m < start_m:  # atravessa a meia-noite
        return now_m >= start_m or now_m < end_m
    return start_m <= now_m < end_m


def _iso_days(days) -> set:
    """CSV/lista de dias -> conjunto ISO 1=seg..7=dom (0 legado = 7).
    Vazio = todos os dias."""
    if isinstance(days, (list, tuple, set)):
        raw = list(days)
    else:
        raw = str(days or "").split(",")
    out = set()
    for part in raw:
        try:
            d = int(str(part).strip())
        except (TypeError, ValueError):
            continue
        if d == 0:
            d = 7
        if 1 <= d <= 7:
            out.add(d)
    return out or {1, 2, 3, 4, 5, 6, 7}


def _window_start_date(now: datetime, start: str, end: str, days,
                       start_date="", end_date=""):
    """Data em que a janela ativa comecou, ou None se nao esta ativa.

    O ponto do overnight: sabado 01:00 numa janela sex 22:00-02:00
    pertence a SEXTA (dia de inicio), nao ao sabado. Comparar so o
    dia de hoje (antes) fazia a janela sumir depois da meia-noite
    (ou entrar no dia errado). Datas de inicio/fim tambem valem
    para o dia de inicio da janela.
    """
    hhmm = now.strftime("%H:%M")
    start, end = str(start)[:5], str(end)[:5]
    if not _time_in_range(hhmm, start, end):
        return None
    win_day = now.date()
    if (end < start and hhmm < end) or \
            (end == start and _hhmm_min(hhmm) < _hhmm_min(start)):
        win_day -= timedelta(days=1)  # comecou ontem (incl. 23:50+15min)
    if win_day.isoweekday() not in _iso_days(days):
        return None
    sd = str(start_date or "")[:10]
    ed = str(end_date or "")[:10]
    if sd and win_day.isoformat() < sd:
        return None
    if ed and win_day.isoformat() > ed:
        return None
    return win_day


def _playlist_schedule_active(conn, playlist_id, now) -> bool:
    """Playlist sem agendamento = sempre ativa; com agendamento, so
    dentro de uma janela ativa (dia ISO/overnight via _window_start_date).
    Acionada agendada (VHT Bom Dia 00:01-11:59) tocava a tarde/noite
    porque _due_jingle ignorava a janela."""
    rows = conn.execute(
        "SELECT start_time, end_time, days, start_date, end_date"
        " FROM schedule WHERE playlist_id=?", (playlist_id,)).fetchall()
    if not rows:
        return True
    for r in rows:
        if _window_start_date(now, r["start_time"], r["end_time"],
                              r["days"], r["start_date"], r["end_date"]):
            return True
    return False


def _active_remote_schedule(conn, station_id, now) -> bool:
    """Ha playlist remota agendada ativa agora? Relay agendado nao e
    interrompido por vinheta/hora certa/comercial: antes a fila inseria
    acionada na frente e o relay era cortado a cada poucos minutos."""
    rows = conn.execute(
        "SELECT p.id FROM playlists p JOIN schedule s"
        " ON s.playlist_id=p.id WHERE p.station_id=? AND p.is_enabled=1"
        " AND p.source='remote_url'", (station_id,)).fetchall()
    return any(_playlist_schedule_active(conn, r["id"], now) for r in rows)


def _remote_duration(conn, playlist, now: datetime) -> int:
    """Duração do trecho de URL remota, em segundos.

    Igual ao AzuraCast: se a playlist tem uma janela de agendamento ativa,
    toca até o fim da janela; sem agendamento, toca 30 minutos e o AutoDJ
    sorteia de novo.
    """
    rows = conn.execute(
        "SELECT start_time, end_time, days, start_date, end_date"
        " FROM schedule WHERE playlist_id=?",
        (playlist["id"],),
    ).fetchall()
    for r in rows:
        win_day = _window_start_date(
            now, r["start_time"], r["end_time"], r["days"],
            r["start_date"] if "start_date" in r.keys() else "",
            r["end_date"] if "end_date" in r.keys() else "")
        if win_day is None:
            continue
        end_h, end_m = map(int, str(r["end_time"])[:5].split(":"))
        end_dt = now.replace(hour=end_h, minute=end_m, second=0,
                             microsecond=0)
        # start=end: janela oficial de 15 min a partir do inicio.
        if str(r["end_time"])[:5] == str(r["start_time"])[:5]:
            sh, sm = map(int, str(r["start_time"])[:5].split(":"))
            start_dt = datetime.combine(
                win_day, datetime.min.time().replace(hour=sh, minute=sm))
            if now.tzinfo:
                start_dt = start_dt.replace(tzinfo=now.tzinfo)
            end_dt = start_dt + timedelta(minutes=15)
            return max(60, min(86400, int((end_dt - now).total_seconds())))
        # Overnight: o fim e no dia seguinte ao inicio da janela
        # (sex 22-02 tocando sab 01:00 acaba sab 02:00, nao dom).
        if str(r["end_time"])[:5] < str(r["start_time"])[:5]:
            end_dt = datetime.combine(
                win_day + timedelta(days=1),
                end_dt.timetz() if end_dt.tzinfo else end_dt.time())
            if now.tzinfo and end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=now.tzinfo)
        elif end_dt <= now:
            end_dt += timedelta(days=1)
        return max(60, min(86400, int((end_dt - now).total_seconds())))
    return 1800


# Estado em memória dos agendamentos (por estação): janelas já iniciadas
# (reset de fila), playlists single_track já tocadas e último interrupt.
_SCHEDULE_STARTED = {}
_SINGLE_TRACK_DONE = {}
# Reset da fila INTERNA da playlist (ordem shuffle/sequencial), igual ao
# queue_reset_at oficial: playlist_id -> instante UTC do reset. O
# sequencial ignora histórico anterior ao reset (volta ao começo).
_QUEUE_RESET_AT = {}
# Limpar fila: depois de um "limpar" manual ou de um reset de agendamento,
# a fila fica vazia por um tempo (não é reenchida na hora). Sem isso o botão
# "Limpar fila" do painel parecia não funcionar: o GET da fila (e o poll de
# now-playing) reenchia tudo imediatamente e a fila voltava cheia.
_QUEUE_CLEAR_UNTIL = {}
QUEUE_CLEAR_GRACE_SECONDS = 90


def mark_queue_cleared(station_id: int):
    """Marca a fila como limpa agora: ensure_queue não reenche por um tempo.

    Grava no banco (stations.queue_cleared_until) e em memória: o teste
    chama o AutoDJ direto no processo dele, mas quem reenche a fila é o
    broadcaster/servidor — só o marcador no banco é visto pelos dois.
    """
    _QUEUE_CLEAR_UNTIL[station_id] = time.monotonic() + QUEUE_CLEAR_GRACE_SECONDS
    try:
        until = (datetime.now(timezone.utc)
                 + timedelta(seconds=QUEUE_CLEAR_GRACE_SECONDS)).isoformat()
        conn = get_conn()
        conn.execute("UPDATE stations SET queue_cleared_until=? WHERE id=?",
                     (until, station_id))
        conn.commit()
        conn.close()
    except Exception:
        pass
_LAST_INTERRUPT = {}
_SHUFFLE_CYCLE = {}
# Mídia que não tocou (arquivo sumiu/corrompido, ffmpeg sem saída):
# fora da rotação por 10 min. Sem isto, uma peça quebrada no início
# de um bloco sequencial era escolhida de novo para sempre — e, com
# o histórico registrado antes de tocar, o bloco inteiro era varrido
# em segundos sem soar (Troço Night 2026-12-18 23h).
_FAILED_UNTIL = {}


def _mark_failed(station_id: int, media_id):
    if media_id:
        _FAILED_UNTIL[(station_id, media_id)] = time.monotonic() + 600


def _is_failed(station_id: int, media_id) -> bool:
    exp = _FAILED_UNTIL.get((station_id, media_id))
    return bool(exp and exp > time.monotonic())


def _backend_options(raw) -> dict:
    """backend_options: Vue manda lista ["interrupt"], backup oficial
    manda dict {"interrupt":1}. Normaliza p/ dict — antes lista virava
    {} no motor e Avançado inteiro (interrupt/single_track/merge)
    não funcionava vindo da tela."""
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(v, str):
            v = json.loads(v)
    except Exception:
        # Texto puro legado ("merge", "interrupt,merge"): vale como
        # lista de opções ligadas — antes era ignorado pelo motor e
        # o bloco merge nunca ligava vindo da API/backup antigo.
        if isinstance(raw, str) and raw.strip():
            return {k.strip(): 1 for k in raw.split(",") if k.strip()}
        return {}
    if isinstance(v, list):
        return {str(k): 1 for k in v}
    return v if isinstance(v, dict) else {}


def _nested_member_ids(conn, playlist_id: int, include_preserved=False):
    """Membros (recursivos) de uma playlist de playlists.

    Igual ao PlaylistQueueResetter oficial: membro com
    preserve_queue_on_recursive_reset em qualquer associação fica de
    fora do reset recursivo (e os aninhados dele também)."""
    seen = {playlist_id}
    out = []
    pending = [playlist_id]
    preserved = set()
    while pending:
        cur = pending.pop()
        try:
            rows = conn.execute(
                "SELECT pm.member_playlist_id AS mid,"
                " COALESCE(pm.preserve_queue_on_recursive_reset,0) AS keep,"
                " p.source FROM playlist_members pm"
                " JOIN playlists p ON p.id=pm.member_playlist_id"
                " WHERE pm.playlist_id=?", (cur,)).fetchall()
        except Exception:
            rows = conn.execute(
                "SELECT pm.member_playlist_id AS mid, 0 AS keep, p.source"
                " FROM playlist_members pm"
                " JOIN playlists p ON p.id=pm.member_playlist_id"
                " WHERE pm.playlist_id=?", (cur,)).fetchall()
        for r in rows:
            mid = r["mid"]
            if r["keep"] and not include_preserved:
                preserved.add(mid)
            if mid in seen:
                continue
            seen.add(mid)
            out.append(mid)
            if (r["source"] or "songs") == "playlists":
                pending.append(mid)
    if preserved and not include_preserved:
        # Aninhados de membro preservado também preservam (oficial).
        extra = set()
        for mid in preserved:
            extra.update(_nested_member_ids(conn, mid,
                                            include_preserved=True))
        out = [m for m in out if m not in preserved and m not in extra]
    return out


def _reset_internal_queue(conn, playlist_id: int, recursive=False):
    """Reseta a fila interna (ordem) da playlist, como o oficial.

    Sem recursivo: só a própria playlist (grupo: só a ordem dos
    membros; a ordem interna de cada membro fica). Com recursivo
    (reset_queue_recursive, só p/ playlist de playlists): também os
    membros aninhados, menos os preserve_queue_on_recursive_reset."""
    ids = [playlist_id]
    if recursive:
        row = conn.execute("SELECT source FROM playlists WHERE id=?",
                           (playlist_id,)).fetchone()
        if row and (row["source"] or "songs") == "playlists":
            ids += _nested_member_ids(conn, playlist_id)
    now = datetime.now(timezone.utc)
    for pid in ids:
        _QUEUE_RESET_AT[pid] = now
        _SHUFFLE_CYCLE.pop(pid, None)
    return ids


def apply_restart_queue_policy(station_id: int) -> int:
    """preserve_queue_on_restart em restart do serviço/broadcaster.

    Oficial (PlaylistQueueResetter::resetAllQueues, na reescrita de
    config/restart da estação): a fila de toda playlist é resetada,
    MENOS preserve_queue_on_restart e sequenciais (quando
    reset_sequential_queues_on_restart desligado, o padrão). Antes só
    o botão manual de restart aplicava — no restart do serviço a fila
    pré-preenchida inteira sobrevivia e o interruptor não valia nada.
    Pedidos do ouvinte e itens manuais (sem playlist) NÃO são
    apagados: são compromisso com o ouvinte, não ordem da playlist.
    Retorna quantos itens saíram da fila."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, keep_queue, play_order FROM playlists"
            " WHERE station_id=?", (station_id,)).fetchall()
        keep = {r["id"] for r in rows
                if r["keep_queue"] or (r["play_order"] or "") == "sequential"}
        # Regra do Antônio (2026-12-19): "redefinir fila" do
        # agendamento só ao REINICIAR a transmissão, nunca a cada
        # janela/programa. É aqui, no restart, que reset_queue /
        # reset_nested valem — inclusive p/ sequencial.
        sched_reset = {}
        for r in conn.execute(
                "SELECT playlist_id, MAX(reset_queue) rq,"
                " MAX(reset_nested) rn FROM schedule WHERE station_id=?"
                " GROUP BY playlist_id", (station_id,)).fetchall():
            if r["rq"] or r["rn"]:
                sched_reset[r["playlist_id"]] = bool(r["rn"])
        reset_ids = [r["id"] for r in rows if r["id"] not in keep]
        for pid in sched_reset:
            if pid not in reset_ids:
                reset_ids.append(pid)
        removed = 0
        if reset_ids:
            ph = ",".join("?" * len(reset_ids))
            cur = conn.execute(
                "DELETE FROM station_queue WHERE station_id=?"
                " AND is_played=0 AND request_id IS NULL"
                f" AND playlist_id IN ({ph})",
                (station_id, *reset_ids))
            removed = cur.rowcount or 0
            conn.commit()
            now = datetime.now(timezone.utc)
            for pid in reset_ids:
                _QUEUE_RESET_AT[pid] = now
                _SHUFFLE_CYCLE.pop(pid, None)
                if sched_reset.get(pid):
                    _reset_internal_queue(conn, pid, recursive=True)
        return removed
    finally:
        conn.close()


def _loop_once_remaining(conn, playlist, win_day, now) -> bool:
    """loop_once: ainda há o que tocar nesta janela?

    Oficial (Scheduler::shouldPlaylistLoopNow): a playlist toca a fila
    inteira UMA vez dentro da janela; esgotou (tudo já tocou desde o
    início da janela ou já está na fila), sai da rotação até a próxima
    janela — não repete dentro da mesma. Antes o painel só gravava
    end_date=hoje depois que a janela passava (matava os dias
    seguintes) e dentro da janela repetia sem limite."""
    sh, sm = map(int, str(playlist["start_time"])[:5].split(":"))
    start_dt = datetime.combine(
        win_day, datetime.min.time().replace(hour=sh, minute=sm))
    if now.tzinfo:
        start_dt = start_dt.replace(tzinfo=now.tzinfo)
    since_utc = start_dt.astimezone(timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S")
    playlist["_loop_once_since"] = since_utc
    if (playlist.get("source") or "songs") == "remote_url":
        played = conn.execute(
            "SELECT 1 FROM play_history WHERE playlist_id=?"
            " AND played_at>=? LIMIT 1",
            (playlist["id"], since_utc)).fetchone()
        return played is None
    total = conn.execute(
        "SELECT COUNT(DISTINCT media_id) c FROM playlist_media"
        " WHERE playlist_id=?", (playlist["id"],)).fetchone()["c"]
    if not total:
        return True  # vazia: quem decide é o _playlist_has_music
    done = conn.execute(
        "SELECT COUNT(DISTINCT media_id) c FROM ("
        " SELECT media_id FROM play_history WHERE playlist_id=?"
        "  AND played_at>=? AND media_id IS NOT NULL"
        " UNION SELECT media_id FROM station_queue WHERE playlist_id=?"
        "  AND is_played=0 AND media_id IS NOT NULL)",
        (playlist["id"], since_utc, playlist["id"])).fetchone()["c"]
    # Só conta o que ainda é da playlist.
    done_in = conn.execute(
        "SELECT COUNT(*) c FROM playlist_media WHERE playlist_id=?"
        " AND media_id IN ("
        "  SELECT media_id FROM play_history WHERE playlist_id=?"
        "   AND played_at>=? AND media_id IS NOT NULL"
        "  UNION SELECT media_id FROM station_queue WHERE playlist_id=?"
        "   AND is_played=0 AND media_id IS NOT NULL)",
        (playlist["id"], playlist["id"], since_utc,
         playlist["id"])).fetchone()["c"]
    return done_in < total



_INTERRUPT_CACHE = {}  # (station_id, playlist_id) -> (monotonic, False)
_INTERRUPT_CACHE_LOCK = threading.Lock()


def _interrupt_due(station_id: int, current_playlist_id, now=None) -> bool:
    """Interromper o item atual agora?

    Casos: (1) playlist agendada com backend_options.interrupt=1 ficou
    ativa; (2) janela com reset_queue_at_start (reset_queue) acabou de
    começar — entra URGENTE no horário: limpa a fila pré-preenchida e
    interrompe o item atual, sem esperar a próxima troca (antes a fila
    segurava a entrada por 10-13 min); (3) o item atual é relay
    (remote_url) agendado e a janela dele acabou — relay só no horário
    agendado, corta no fim da janela (Boa Esperança 22:22-00:00 tocava
    o dia todo porque o trecho nunca era interrompido).
    Só interrompe 1 vez por janela. `now` é no fuso da estação.

    Cache de 5 s do resultado negativo: o loop de áudio chama isto a
    cada ~0,74 s por estação (15 estações = ~20 conexões SQLite/s só
    pra reler o mesmo agendamento, que tem granularidade de minuto).
    Com o cache são ~3 consultas/s no total e a interrupção atrasa no
    máximo 5 s — a janela urgente vale por 3 min, então não se perde.
    Resultado positivo nunca é cacheado (tem que agir na hora)."""
    _ckey = (station_id, current_playlist_id)
    _now_mono = time.monotonic()
    with _INTERRUPT_CACHE_LOCK:
        _hit = _INTERRUPT_CACHE.get(_ckey)
    if _hit and _now_mono - _hit[0] < 5.0:
        return False
    result = _interrupt_due_uncached(station_id, current_playlist_id, now)
    if not result:
        with _INTERRUPT_CACHE_LOCK:
            _INTERRUPT_CACHE[_ckey] = (_now_mono, False)
    return result


def _interrupt_due_uncached(station_id: int, current_playlist_id,
                            now=None) -> bool:
    now = now or now_local(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT p.id, p.source, p.backend_options, p.play_order,"
        " s.id AS sid,"
        " s.start_time, s.end_time, s.days, s.start_date, s.end_date,"
        " s.reset_queue, s.reset_nested FROM playlists p JOIN schedule s"
        " ON s.playlist_id = p.id WHERE p.station_id=? AND p.is_enabled=1",
        (station_id,)).fetchall()
    # (3) Relay agendado fora da janela: corta já.
    cur_rows = [r for r in rows if r["id"] == current_playlist_id]
    if cur_rows and (cur_rows[0]["source"] or "") == "remote_url":
        if not any(_window_start_date(
                now, r["start_time"], r["end_time"], r["days"],
                r["start_date"], r["end_date"]) for r in cur_rows):
            conn.close()
            return True
    for r in rows:
        if r["id"] == current_playlist_id:
            continue
        # Overnight: vale o dia de INICIO da janela (sex 22-02 ainda
        # interrompe sab 01:00; nao interrompe sab 23:00 se sab nao
        # esta nos dias).
        win_day = _window_start_date(
            now, r["start_time"], r["end_time"], r["days"],
            r["start_date"], r["end_date"])
        if win_day is None:
            continue
        today = win_day.isoformat()
        bo = _backend_options(r["backend_options"])
        # Bloco merge sequencial (intervalo comercial) NUNCA interrompe
        # a música que está tocando: ele entra inteiro, na ordem, na
        # próxima troca natural de faixa.
        if bo.get("merge") and (r["play_order"] or "") == "sequential":
            continue
        key = (r["id"], r["sid"], today, r["start_time"])
        # Conjunto, não um valor só: com um valor só, duas playlists
        # com interrupt/reset ativas ao mesmo tempo se alternavam —
        # cada uma "esquecia" a outra e interrompia de novo a cada
        # poucos chunks, varrendo a programação inteira em segundos
        # (Troço Night 2026-12-18 23h: 1.521 peças em ~1 min no
        # histórico e o programa não tocou).
        if key in _LAST_INTERRUPT.get(station_id, set()):
            continue
        # reset_queue NÃO interrompe nem limpa fila na virada da
        # janela: redefinir fila só ao reiniciar a transmissão
        # (apply_restart_queue_policy). Era essa briga na virada que
        # varria a programação (Troço Night 2026-12-18 23h).
        if not bo.get("interrupt"):
            continue
        _LAST_INTERRUPT.setdefault(station_id, set()).add(key)
        conn.close()
        return True
    conn.close()
    return False


def _autodj_cfg(station_id: int) -> dict:
    """Chaves da config em texto livre (editor de Configuração do AutoDJ),
    com os valores da estação como padrão. Chaves reconhecidas:
    crossfade_seconds, duplicate_window_minutes, jingle_every_songs,
    max_songs_per_artist_per_hour."""
    conn = get_conn()
    row = conn.execute(
        "SELECT crossfade, autodj_duplicate_window, autodj_config"
        " FROM stations WHERE id=?", (station_id,)).fetchone()
    conn.close()
    _dup = row["autodj_duplicate_window"] if row else None
    cfg = {"crossfade_seconds": float(row["crossfade"] or 0) if row else 0.0,
           # 0 = anti-duplicata desligado (antes `or 15` impedia desligar)
           "duplicate_window_minutes":
               int(_dup) if _dup is not None else 15,
           "jingle_every_songs": 10,
           "max_songs_per_artist_per_hour": 0}
    raw = (row["autodj_config"] or "") if row else ""
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for k in cfg:
                    if k in data:
                        cfg[k] = data[k]
        except Exception:
            pass
    return cfg


def _queued_seconds(conn, station_id: int) -> float:
    """Segundos de audio ja na fila (tempo ate uma nova escolha tocar)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(duration),0) s FROM station_queue"
        " WHERE station_id=? AND is_played=0", (station_id,)).fetchone()
    return float(row["s"] or 0)


def _playlist_queued(conn, station_id: int, playlist_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM station_queue WHERE station_id=? AND is_played=0"
        " AND playlist_id=? LIMIT 1",
        (station_id, playlist_id)).fetchone() is not None


def _playlist_last_played(conn, playlist_id: int):
    """played_at (datetime UTC) da ultima vez DESTA playlist, ou None."""
    row = conn.execute(
        "SELECT played_at FROM play_history WHERE playlist_id=?"
        " ORDER BY played_at DESC, id DESC LIMIT 1",
        (playlist_id,)).fetchone()
    return parse_utc(row["played_at"]) if row else None

_TRIGGERED_TYPES = ("once_per_x_songs", "once_per_x_minutes",
                    "once_per_hour")


def _np_remaining_secs(conn, station_id: int, now_utc_dt: datetime) -> float:
    """Segundos restantes do item no ar (0 se desconhecido)."""
    try:
        row = conn.execute(
            "SELECT started_at, duration FROM now_playing"
            " WHERE station_id=?", (station_id,)).fetchone()
    except Exception:
        return 0.0
    if not row:
        return 0.0
    dur = float(row["duration"] or 0)
    start = parse_utc(row["started_at"]) if row["started_at"] else None
    if dur <= 0 or start is None:
        return 0.0
    elapsed = (now_utc_dt - start).total_seconds()
    return max(0.0, min(dur, dur - elapsed))


def _queue_est(conn, station_id: int, items, now_utc_dt: datetime):
    """Início estimado (UTC) de cada item da fila e do próximo item
    acrescentado no fim: agora + restante do no-ar + durações
    acumuladas da fila. Duração desconhecida de música = 180 s
    (estimativa; sem isso os gatilhos de tempo colapsavam)."""
    cursor = now_utc_dt + timedelta(
        seconds=_np_remaining_secs(conn, station_id, now_utc_dt))
    starts = []
    for item in items:
        starts.append(cursor)
        dur = float(item.get("duration") or 0)
        cursor += timedelta(seconds=dur if dur > 0 else 180.0)
    return starts, cursor


def _last_occurrence_utc(conn, station_id: int, playlist_id: int,
                         items=None, est_starts=None):
    """Última vez que a playlist tocou ou vai tocar: histórico,
    no-ar e itens já na fila (pelo início estimado). É o que impede
    duplicar a acionada que já está tocando/enfileirada sem bloquear
    a PRÓXIMA ocorrência devida depois das músicas seguintes."""
    cands = []
    last = _playlist_last_played(conn, playlist_id)
    if last is not None:
        cands.append(last)
    try:
        np_row = conn.execute(
            "SELECT started_at FROM now_playing WHERE station_id=?"
            " AND playlist_id=?", (station_id, playlist_id)).fetchone()
    except Exception:
        np_row = None
    if np_row and np_row["started_at"]:
        dt = parse_utc(np_row["started_at"])
        if dt is not None:
            cands.append(dt)
    if items:
        for item, est in zip(items, est_starts or []):
            if item.get("playlist_id") == playlist_id:
                cands.append(est)
    return max(cands) if cands else None



def _is_hour_block(playlist) -> bool:
    """Intervalo comercial por minuto: once_per_hour + sequencial +
    merge = bloco inteiro na ordem no minuto configurado, sem
    agendamento/janela. Sem merge, once_per_hour segue sorteando
    1 peca (comercial solto), como antes."""
    if not isinstance(playlist, dict):
        playlist = dict(playlist)
    return (playlist.get("type") == "once_per_hour"
            and (playlist.get("play_order") or "") == "sequential"
            and bool(_backend_options(
                playlist.get("backend_options")).get("merge")))


def _hour_block_progress(conn, station_id: int, playlist,
                         est_start_utc: datetime):
    """Progresso do bloco por minuto: peca enfileirada ou tocada
    ha pouco manda a proxima da ordem. Devolve dict com next_idx
    (None = bloco completo) ou None se nao comecou/esta velho."""
    if not isinstance(playlist, dict):
        playlist = dict(playlist)
    rows = conn.execute(
        "SELECT m.id FROM media m JOIN playlist_media pm"
        " ON pm.media_id=m.id WHERE pm.playlist_id=?"
        " ORDER BY pm.position, m.id", (playlist["id"],)).fetchall()
    ids = [r["id"] for r in rows]
    if not ids:
        return None
    queued = [r["media_id"] for r in conn.execute(
        "SELECT media_id FROM station_queue WHERE station_id=?"
        " AND is_played=0 AND playlist_id=? ORDER BY position",
        (station_id, playlist["id"])).fetchall()
        if r["media_id"] in ids]
    if queued:
        idx = ids.index(queued[-1])
        return {"next_idx": idx + 1 if idx + 1 < len(ids) else None,
                "ids": ids}
    last = conn.execute(
        "SELECT media_id, played_at FROM play_history"
        " WHERE station_id=? AND playlist_id=?"
        " ORDER BY id DESC LIMIT 1",
        (station_id, playlist["id"])).fetchone()
    if last and last["media_id"] in ids and last["played_at"]:
        played = parse_utc(last["played_at"])
        if played is not None:
            age = (est_start_utc - played).total_seconds()
            if -60 <= age <= 900:
                idx = ids.index(last["media_id"])
                return {"next_idx": idx + 1 if idx + 1 < len(ids)
                        else None, "ids": ids}
    return None


def _hour_block_due_score(conn, station_id: int, playlist,
                          est_start_utc: datetime):
    """Bloco por minuto devido? Em andamento: continua ate acabar
    (prioridade maxima, sem vinheta/Hora Certa no meio). Inicio:
    so na janela do minuto (minuto ate minuto+9, na troca natural
    de faixa), 1x por ciclo e nunca dentro de programa agendado
    ativo no horario estimado -- intervalo das :18 nao entra
    atrasado depois que o programa das 15h acaba."""
    prog = _hour_block_progress(conn, station_id, playlist,
                                est_start_utc)
    if prog is not None:
        return 100.0 if prog["next_idx"] is not None else None
    minute = int(playlist.get("play_per_hour_minute") or 0)
    est_local = est_start_utc.astimezone(station_tz(station_id))
    cycle = est_local.replace(minute=minute, second=0,
                              microsecond=0)
    if est_local < cycle:
        cycle -= timedelta(hours=1)
    if (est_local - cycle).total_seconds() > 9 * 60:
        return None
    last_occ = _last_occurrence_utc(conn, station_id, playlist["id"])
    if last_occ is not None and \
            last_occ >= cycle.astimezone(timezone.utc):
        return None
    try:
        # Virada de programa (Troço FM 2026-12-22): bloco das :58
        # dentro do programa ficava "devido" e soltava inteiro
        # quando o programa acabava (06:59), e bloco das 05:58 era
        # cortado pelo programa das 06:00. Regras: se havia
        # programa agendado ativo no minuto do disparo, o ciclo
        # conta como consumido pelo programa (ele ja tem intervalo
        # final proprio); e nao comeca se um programa comeca em
        # ate 3 minutos.
        # Nao usa _active_schedules: programa que ja tocou todas
        # as pecas some de la (loop_once esgotado) mesmo com a
        # janela ainda aberta -- foi o vazamento pos-Esportes
        # 2026-12-22 12:58. Olha a janela agendada direto, do
        # minuto do disparo (e 2 min antes, programa terminando
        # no minuto) ate 3 min depois do inicio estimado.
        _whens = (cycle - timedelta(minutes=2), cycle, est_local,
                  est_local + timedelta(minutes=3))
        for _r in conn.execute(
                "SELECT p.*, s.start_time, s.end_time, s.days,"
                " s.start_date, s.end_date, s.loop_once"
                " FROM playlists p JOIN schedule s"
                " ON s.playlist_id=p.id"
                " WHERE p.station_id=? AND p.is_enabled=1"
                " AND s.station_id=?", (station_id, station_id)):
            _p = dict(_r)
            if not _is_block_playlist(_p):
                continue
            for _when in _whens:
                if _window_start_date(
                        _when, _p["start_time"], _p["end_time"],
                        _p.get("days"), _p.get("start_date") or "",
                        _p.get("end_date") or "") is not None:
                    return None
    except Exception:
        pass
    return 50.0 + est_local.minute / 60.0


def _hour_block_active(conn, station_id: int) -> bool:
    """Algum bloco por minuto em andamento agora?"""
    now_utc = datetime.now(timezone.utc)
    for r in conn.execute(
            "SELECT * FROM playlists WHERE station_id=?"
            " AND is_enabled=1 AND type='once_per_hour'",
            (station_id,)).fetchall():
        p = dict(r)
        if not _is_hour_block(p):
            continue
        prog = _hour_block_progress(conn, station_id, p, now_utc)
        if prog is not None and prog["next_idx"] is not None:
            return True
    return False


def _triggered_choice(conn, station_id: int, playlist, songs,
                      exclude_ids=None):
    """Peca da acionada: bloco por minuto vai na ordem (primeira
    ou proxima do progresso), nunca sorteada/rotacionada."""
    if _is_hour_block(playlist):
        prog = _hour_block_progress(
            conn, station_id, playlist, datetime.now(timezone.utc))
        if prog is not None:
            if prog["next_idx"] is None:
                return None
            want = prog["ids"][prog["next_idx"]]
        else:
            want = songs[0]["id"] if songs else None
        for song in songs:
            if song["id"] == want:
                if exclude_ids and song["id"] in exclude_ids:
                    return None
                return song
        return None
    pool = songs
    if exclude_ids:
        fresh = [x for x in songs if x["id"] not in exclude_ids]
        if fresh:
            pool = fresh
    return random.choice(pool) if pool else None

def _triggered_due_score(conn, station_id: int, playlist,
                         est_start_utc: datetime, since_songs=None,
                         items=None, est_starts=None,
                         last_occ_utc="__unset__"):
    """Acionada devida no instante estimado em que ela tocaria?

    Devolve um escore > 0 (quanto maior, mais vencida) ou None.
    - once_per_x_songs: músicas regulares desde a última dela
      (histórico + fila, na ordem de execução) >= X (X mínimo 1:
      0 = a cada música, nunca duas seguidas sem música no meio).
    - once_per_x_minutes: início estimado - última ocorrência
      (tocada, no ar ou enfileirada) >= X minutos acumulados.
    - once_per_hour: minuto estimado >= minuto configurado e ela
      ainda não tocou/vai tocar nesta hora (pelo relógio estimado).
    Acionada agendada só dentro da janela (no horário estimado) e
    relay agendado ativo no horário estimado não é interrompido.
    NÃO bloqueia por "já está na fila": uma vinheta enfileirada na
    frente não impede a próxima devida depois da música seguinte —
    era esse bloqueio que montava HC/Vinheta/música/música/música.
    """
    if not isinstance(playlist, dict):
        playlist = dict(playlist)
    est_local = est_start_utc.astimezone(station_tz(station_id))
    if not _playlist_schedule_active(conn, playlist["id"], est_local):
        return None
    if _active_remote_schedule(conn, station_id, est_local):
        return None
    ptype = playlist.get("type")
    if ptype == "once_per_x_songs":
        trig = max(1, int(playlist.get("trigger_value") or 0))
        if since_songs is None:
            since_songs, _ = _songs_since_playlist(
                conn, station_id, playlist["id"])
        if since_songs < trig:
            return None
        # Anti-loop (Troço FM 2026-12-19 12:02): a música da fila
        # contava no contador mesmo sem tocar (falha/arquivo
        # ausente na cabeça da fila, espreitada sem consumir) e a
        # vinheta ficava devida para sempre, repetindo a cada ~5 s
        # sem a música nunca entrar. Se a última execução desta
        # acionada foi ela mesma, nenhuma música regular TOCOU
        # desde então e não há ocorrência dela na fila, ela não
        # está devida de novo: primeiro uma música de verdade.
        last = conn.execute(
            "SELECT playlist_id FROM play_history WHERE station_id=?"
            " ORDER BY id DESC LIMIT 1", (station_id,)).fetchone()
        if last and last["playlist_id"] == playlist["id"]:
            queued = conn.execute(
                "SELECT 1 FROM station_queue WHERE station_id=?"
                " AND is_played=0 AND playlist_id=? LIMIT 1",
                (station_id, playlist["id"])).fetchone()
            if not queued:
                return None
        return since_songs / trig
    if last_occ_utc == "__unset__":
        last_occ_utc = _last_occurrence_utc(
            conn, station_id, playlist["id"], items, est_starts)
    if ptype == "once_per_x_minutes":
        minutes = playlist.get("play_per_minutes")
        if minutes is None:
            minutes = playlist.get("trigger_value") or 0
        interval = max(60.0, float(minutes or 0) * 60.0)
        if last_occ_utc is None:
            return 1.0
        elapsed = (est_start_utc - last_occ_utc).total_seconds()
        if elapsed >= interval:
            return elapsed / interval
        return None
    if ptype == "once_per_hour" and _is_hour_block(playlist):
        return _hour_block_due_score(conn, station_id, playlist,
                                     est_start_utc)
    if ptype == "once_per_hour":
        minute = int(playlist.get("play_per_hour_minute") or 0)
        if est_local.minute < minute:
            return None
        if last_occ_utc is not None:
            last_local = last_occ_utc.astimezone(
                station_tz(station_id))
            if (last_local.date() == est_local.date()
                    and last_local.hour == est_local.hour):
                return None
        return 1.0 + est_local.minute / 60.0
    return None


def _playlist_due(conn, playlist, station_id: int, now: datetime,
                  now_utc_dt: datetime = None,
                  immediate: bool = False) -> bool:
    # (a playlist pode vir como sqlite3.Row — sem .get — ou como dict)
    # `now` é "agora no fuso da estação"; `now_utc_dt` é "agora em
    # UTC". O devido é avaliado no início ESTIMADO do item (fim da
    # fila atual), com contadores por playlist sobre histórico+fila.
    if not isinstance(playlist, dict):
        playlist = dict(playlist)
    if now_utc_dt is None:
        now_utc_dt = (now.astimezone(timezone.utc) if now.tzinfo
                      else now.replace(tzinfo=timezone.utc))
    if playlist.get("type") not in _TRIGGERED_TYPES and \
            not int(playlist.get("play_per_minutes") or 0):
        return True  # playlist comum sem espaçamento: sem custo
    items = _queue_items(conn, station_id)
    if immediate:
        # Devida AGORA, antes da fila (anúncio de hora certa fora da
        # fila): se uma ocorrência já está enfileirada, ela toca da
        # fila — anunciar agora duplicaria. Contador só do histórico
        # (inclui a música no ar), sem as músicas ainda na fila.
        if playlist.get("type") in _TRIGGERED_TYPES:
            if _playlist_queued(conn, station_id, playlist["id"]):
                return False
            trig_ids = _triggered_playlist_ids(conn, station_id)
            last = conn.execute(
                "SELECT id FROM play_history WHERE station_id=?"
                " AND playlist_id=? ORDER BY id DESC LIMIT 1",
                (station_id, playlist["id"])).fetchone()
            if last:
                ph = ",".join("?" * len(trig_ids)) if trig_ids else "NULL"
                since = conn.execute(
                    "SELECT COUNT(*) c FROM play_history"
                    " WHERE station_id=? AND id>?"
                    f" AND (playlist_id IS NULL"
                    f" OR playlist_id NOT IN ({ph}))",
                    (station_id, last["id"], *trig_ids)).fetchone()["c"]
            else:
                since = 999
            return _triggered_due_score(
                conn, station_id, playlist, now_utc_dt,
                since_songs=since,
                last_occ_utc=_last_occurrence_utc(
                    conn, station_id, playlist["id"])) is not None
        return True
    est_starts, est_next = _queue_est(conn, station_id, items,
                                      now_utc_dt)
    if playlist.get("type") in _TRIGGERED_TYPES:
        return _triggered_due_score(
            conn, station_id, playlist, est_next,
            items=items, est_starts=est_starts) is not None
    # play_per_minutes em playlist comum: espaçamento desde a última
    # ocorrência (tocada/no ar/enfileirada) até o início estimado.
    ppm = int(playlist.get("play_per_minutes") or 0)
    if ppm > 0:
        last_occ = _last_occurrence_utc(
            conn, station_id, playlist["id"], items, est_starts)
        if last_occ is not None and \
                (est_next - last_occ).total_seconds() < ppm * 60:
            return False
    return True

def enqueue_media(station_id: int, media: dict, request_id: int = None,
                  playlist_id: int = None, front: bool = False):
    """Adiciona uma música à fila da estação. Retorna o id do item na fila."""
    conn = get_conn()
    try:
        if front:
            pos = conn.execute(
                "SELECT COALESCE(MIN(position), 0) m FROM station_queue"
                " WHERE station_id=? AND is_played=0",
                (station_id,),
            ).fetchone()["m"] - 1
        else:
            pos = conn.execute(
                "SELECT COALESCE(MAX(position), -1) m FROM station_queue"
                " WHERE station_id=? AND is_played=0",
                (station_id,),
            ).fetchone()["m"] + 1
        cur = conn.execute(
            "INSERT INTO station_queue (station_id, media_id, request_id,"
            " playlist_id, title, artist, album, duration, position)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (station_id, media.get("id"), request_id, playlist_id,
             media.get("title", ""), media.get("artist", ""),
             media.get("album", ""), media.get("duration", 0), pos),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def promote_due_requests(station_id: int, now: datetime = None):
    """Promove pedidos prontos para tocar para a fila (como o AutoDJ original).

    Um pedido está pronto quando passou o atraso mínimo (request_delay,
    aleatório até o dobro, igual ao StationRequest::shouldPlayNow) ou quando
    skip_delay está marcado. Com requests_only_via_playlists, os pedidos não
    entram na rotação automática — só via aprovação manual.
    """
    now = now or datetime.utcnow()
    conn = get_conn()
    try:
        station = conn.execute(
            "SELECT * FROM stations WHERE id=?", (station_id,)
        ).fetchone()
        if not station or not station["enable_requests"]:
            return 0
        if station["requests_only_via_playlists"]:
            return 0
        # prevent_requests de agendamento ativo: pedido não promove
        # nem toca durante a janela (antes só bloqueava o envio).
        _now_local = now_local(station_id)
        for _r in conn.execute(
                "SELECT s.start_time,s.end_time,s.days,s.start_date,"
                "s.end_date FROM schedule s JOIN playlists p"
                " ON p.id=s.playlist_id WHERE s.station_id=?"
                " AND s.block_requests=1 AND p.is_enabled=1",
                (station_id,)).fetchall():
            if _window_start_date(_now_local, _r["start_time"],
                                  _r["end_time"], _r["days"],
                                  _r["start_date"], _r["end_date"]):
                return 0
        delay = station["request_delay"]
        delay = delay if delay is not None else 5
        pending = conn.execute(
            "SELECT * FROM station_requests WHERE station_id=? AND played_at IS NULL"
            " ORDER BY timestamp, id",
            (station_id,),
        ).fetchall()
        promoted = 0
        for req in pending:
            req = dict(req)
            if not req["skip_delay"]:
                ts = datetime.fromisoformat(req["timestamp"])
                wait = delay + random.randint(0, delay)
                if (now - ts).total_seconds() < wait * 60:
                    continue
            media = conn.execute(
                "SELECT * FROM media WHERE id=? AND station_id=?",
                (req["track_id"], station_id),
            ).fetchone()
            if not media:
                conn.execute(
                    "UPDATE station_requests SET played_at=datetime('now') WHERE id=?",
                    (req["id"],),
                )
                continue
            enqueue_media(station_id, dict(media), request_id=req["id"])
            conn.execute(
                "UPDATE station_requests SET played_at=datetime('now') WHERE id=?",
                (req["id"],),
            )
            promoted += 1
        conn.commit()
        return promoted
    finally:
        conn.close()


def _queue_items(conn, station_id: int):
    try:
        conn.execute("DELETE FROM station_queue WHERE station_id=? AND is_played=0 AND timestamp_cued < datetime('now','-30 minutes')",(station_id,))
        conn.commit()
    except Exception:
        pass
    rows = conn.execute(
        "SELECT q.*, p.name AS playlist_name FROM station_queue q"
        " LEFT JOIN playlists p ON p.id = q.playlist_id"
        " WHERE q.station_id=? AND q.is_played=0"
        " ORDER BY q.position, q.timestamp_cued, q.id",
        (station_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _mark_queue_played(conn, queue_id: int, now: datetime):
    conn.execute(
        "UPDATE station_queue SET sent_to_autodj=1, is_played=1,"
        " timestamp_played=? WHERE id=?",
        (now.strftime("%Y-%m-%d %H:%M:%S"), queue_id),
    )
    conn.commit()


def _consume_queue_item(station_id: int, song: dict | None):
    """Marca o item da fila da música como tocado.

    A próxima música (nxt) é só espreitada (consume=False) para continuar
    na fila — é ela que o painel mostra em "A Seguir" e é ela que a fila
    mostra em 1º lugar. Só quando ela vira a atual (começa a tocar) é
    que sai da fila. Antes, o nxt era consumido na hora de escolher e a
    fila começava na música DEPOIS da "A Seguir" (não batia).
    """
    qid = (song or {}).get("queue_id")
    if not qid:
        return
    try:
        conn = get_conn()
        _mark_queue_played(conn, qid, now_utc())
        conn.close()
    except Exception:
        pass


def _effective_duration(media: dict) -> float:
    """Duração real de execução da música: length_override vence;
    senão a duração cheia do arquivo. Sem cortar o silêncio: os
    pontos de cue do AutoCue (cue_in/cue_out) não são mais aplicados,
    a música toca inteira, do começo ao fim."""
    dur = float(media.get("duration") or 0)
    if media.get("length_override"):
        return float(media["length_override"])
    return dur


def _audio_filter(media: dict, dur: float) -> str:
    """Filtros de áudio por música: volume (dB, com ReplayGain) e fades
    de entrada/saída, como o AdvancedSettings do AzuraCast. Com
    normalização ligada, aplica loudnorm no fim da cadeia."""
    parts = []
    amp = _effective_amp(media)
    if amp:
        parts.append(f"volume={amp}dB")
    fi = float(media.get("fade_in") or 0)
    if fi > 0:
        parts.append(f"afade=t=in:st=0:d={fi}")
    fo = float(media.get("fade_out") or 0)
    if fo > 0 and dur > fo:
        parts.append(f"afade=t=out:st={dur - fo}:d={fo}")
    sid = media.get("station_id")
    if sid and _station_audio_settings(int(sid))["loudnorm"]:
        parts.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    return ",".join(parts)


def _normalize_song(song):
    """Ajusta a duração da música escolhida para a duração efetiva
    (cues / duração personalizada) antes de tocar."""
    if not song or song.get("is_remote") or not song.get("path"):
        return song
    song["full_duration"] = song.get("duration") or 0
    song["duration"] = _effective_duration(song)
    # Caminho gravado pode ser de outra máquina (migração de VPS):
    # resolve pelo nome na pasta da estação, igual à fila. Sem isto
    # o radio_stream via path inexistente e pulava a peça sem tocar
    # — varrendo o programa inteiro em segundos.
    _resolved = resolve_media_path(song)
    if _resolved is not None:
        song["path"] = str(_resolved)
    # Hora Certa regerada a cada minuto: a duração do banco/fila
    # pode ser de outro minuto e cortar o anúncio. Sonda o
    # arquivo real na hora de tocar.
    _p = str(song.get("path") or "")
    if "hora_certa_" in _p and _resolved is not None:
        try:
            _real = float(probe_media(Path(_p)).get("duration") or 0)
            if _real > 0:
                song["duration"] = _real
                song["full_duration"] = _real
        except Exception:
            pass
    # Capa: o dict da mídia traz art_path (coluna do banco), não art_url.
    # Sem isso, o "A Seguir" (que lê art_url) caía sempre na arte genérica.
    if song.get("art_path") and not song.get("art_url"):
        song["art_url"] = f"/api/media/{song.get('id')}/art"
    return song


def _playlist_has_music(conn, playlist) -> bool:
    """A playlist tem algo para tocar? URL remota não depende de músicas
    locais; fonte "playlists" depende dos membros terem música."""
    if not isinstance(playlist, dict):
        playlist = dict(playlist)
    source = playlist.get("source") or "songs"
    if source == "remote_url" and (playlist.get("remote_url") or "").strip():
        return True
    if source == "playlists":
        members = conn.execute(
            "SELECT p.* FROM playlist_members pm JOIN playlists p"
            " ON p.id = pm.member_playlist_id"
            " WHERE pm.playlist_id=? AND p.is_enabled=1",
            (playlist["id"],)).fetchall()
        return any(_playlist_has_music(conn, dict(m)) for m in members)
    n = conn.execute(
        "SELECT COUNT(*) c FROM playlist_media WHERE playlist_id=?",
        (playlist["id"],)).fetchone()["c"]
    return n > 0


_NO_MUSIC_WARNED = {}  # station_id -> timestamp do último aviso (1/hora)


def _warn_no_music(station_id: int):
    """Avisa 1 vez por hora (nos logs) quando nenhuma playlist
    habilitada tem música para tocar (estação fica em silêncio)."""
    now = time.time()
    if now - _NO_MUSIC_WARNED.get(station_id, 0) < 3600:
        return
    _NO_MUSIC_WARNED[station_id] = now
    try:
        from database import log_station_event
        log_station_event(
            station_id, "warning",
            "AutoDJ sem música: nenhuma playlist habilitada tem músicas. "
            "Adicione músicas a uma playlist ou desabilite as playlists "
            "vazias.")
    except Exception:
        pass


def _triggered_playlist_ids(conn, station_id: int):
    """IDs das playlists 'acionadas' (tipo once_per_*): são as que
    interrompem a rotação quando devidas, em vez de competir por peso
    com as playlists normais. is_jingle NÃO aciona: no oficial ele só
    esconde o metadado (drop_metadata) e tira do histórico visível —
    quem aciona é o tipo. (Vinheta a cada 1 / Hora Certa a cada 2 das
    rádios reais são once_per_x_songs, seguem acionadas.)"""
    rows = conn.execute(
        "SELECT id FROM playlists WHERE station_id=? AND is_enabled=1"
        " AND type IN ('once_per_x_songs',"
        " 'once_per_x_minutes','once_per_hour')",
        (station_id,)).fetchall()
    return {r["id"] for r in rows}


def _songs_since_trigger(conn, station_id: int, trig_ids):
    """Músicas regulares desde a última acionada (tocada ou na fila).

    Conta na ordem de execução, para o gatilho 'a cada X músicas'
    funcionar ao pré-preencher a fila:
    - Se há uma acionada NA FILA: só contam as regulares DEPOIS dela
      (as de antes tocam antes dela, não depois).
    - Se não há: contam as tocadas desde a última acionada tocada +
      todas as regulares na fila.
    Devolve (since_songs, queued_secs_after)."""
    if not trig_ids:
        return 0, 0.0
    ph = ",".join("?" * len(trig_ids))
    last_queued = conn.execute(
        "SELECT MAX(position) mp FROM station_queue WHERE station_id=?"
        f" AND is_played=0 AND playlist_id IN ({ph})",
        (station_id, *trig_ids)).fetchone()
    last_pos = last_queued["mp"] if last_queued else None
    if last_pos is not None:
        row = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(duration),0) s FROM station_queue"
            " WHERE station_id=? AND is_played=0 AND position > ?"
            f" AND (playlist_id IS NULL OR playlist_id NOT IN ({ph}))",
            (station_id, last_pos, *trig_ids)).fetchone()
        return row["c"], float(row["s"] or 0)
    last_played = conn.execute(
        "SELECT id FROM play_history WHERE station_id=?"
        f" AND playlist_id IN ({ph}) ORDER BY id DESC LIMIT 1",
        (station_id, *trig_ids)).fetchone()
    if last_played:
        played = conn.execute(
            "SELECT COUNT(*) c FROM play_history WHERE station_id=? AND id>?",
            (station_id, last_played["id"])).fetchone()["c"]
    else:
        played = conn.execute(
            "SELECT COUNT(*) c FROM play_history WHERE station_id=?",
            (station_id,)).fetchone()["c"]
    row = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(duration),0) s FROM station_queue"
        " WHERE station_id=? AND is_played=0"
        f" AND (playlist_id IS NULL OR playlist_id NOT IN ({ph}))",
        (station_id, *trig_ids)).fetchone()
    return played + row["c"], float(row["s"] or 0)


def _songs_since_playlist(conn, station_id: int, playlist_id: int):
    """Músicas desde a última vez que ESTA playlist tocou (ou está na fila).

    Igual a _songs_since_trigger, mas por playlist: o contador
    compartilhado fazia uma vinheta frequente (ex.: Vinhetas a cada
    1 música) zerar o contador de TODAS as acionadas, e uma menos
    frequente (ex.: Hora Certa a cada 2 músicas) nunca ficava devida —
    morria de fome. Cada acionada tem seu próprio contador: contam as
    músicas que não são desta playlist.
    Devolve (since_songs, queued_secs_after)."""
    last_queued = conn.execute(
        "SELECT MAX(position) mp FROM station_queue WHERE station_id=?"
        " AND is_played=0 AND playlist_id=?",
        (station_id, playlist_id)).fetchone()
    last_pos = last_queued["mp"] if last_queued else None
    if last_pos is not None:
        trig = _triggered_playlist_ids(conn, station_id)
        ph = ",".join("?" * len(trig)) if trig else "NULL"
        row = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(duration),0) s FROM station_queue"
            " WHERE station_id=? AND is_played=0 AND position > ?"
            f" AND (playlist_id IS NULL OR playlist_id NOT IN ({ph}))",
            (station_id, last_pos, *trig)).fetchone()
        return row["c"], float(row["s"] or 0)
    last_played = conn.execute(
        "SELECT id FROM play_history WHERE station_id=?"
        " AND playlist_id=? ORDER BY id DESC LIMIT 1",
        (station_id, playlist_id)).fetchone()
    # Jingle/acionada não conta como música no contador (oficial:
    # is_visible=0 fora da contagem de recentes).
    _not_song = ("(playlist_id IS NULL OR playlist_id NOT IN"
                 " (SELECT id FROM playlists WHERE station_id=?"
                 "  AND (is_jingle=1 OR type IN ('once_per_x_songs',"
                 "  'once_per_x_minutes','once_per_hour'))))")
    if last_played:
        played = conn.execute(
            "SELECT COUNT(*) c FROM play_history WHERE station_id=?"
            f" AND id>? AND {_not_song}",
            (station_id, last_played["id"], station_id)).fetchone()["c"]
    else:
        played = conn.execute(
            "SELECT COUNT(*) c FROM play_history WHERE station_id=?"
            f" AND {_not_song}",
            (station_id, station_id)).fetchone()["c"]
    trig = _triggered_playlist_ids(conn, station_id)
    ph = ",".join("?" * len(trig)) if trig else "NULL"
    row = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(duration),0) s FROM station_queue"
        " WHERE station_id=? AND is_played=0"
        f" AND (playlist_id IS NULL OR playlist_id NOT IN ({ph}))",
        (station_id, *trig)).fetchone()
    return played + row["c"], float(row["s"] or 0)


def _due_jingle(conn, station_id: int, exclude_ids=None):
    """Playlist acionada devida para entrar no FIM da fila atual?

    Avalia cada acionada no início estimado do próximo item (agora +
    restante do no-ar + durações acumuladas da fila), com contador
    próprio por playlist sobre histórico+fila na ordem de execução.
    Assim o preenchimento intercala de verdade: música, vinheta,
    música, vinheta/hora certa — uma acionada já enfileirada na
    frente não bloqueia a próxima devida (era o bug da fila
    HC/Vinheta/música/música/música). Quando duas estão devidas,
    entram as duas em sequência antes da próxima música (a chamada
    seguinte do preenchimento pega a outra). Retorna a música ou
    None. `exclude_ids` evita repetir mídia já na fila quando há
    alternativa; playlist de 1 só arquivo (Hora Certa) pode repetir
    o arquivo em ocorrências separadas por músicas."""
    jingles = conn.execute(
        "SELECT * FROM playlists WHERE station_id=? AND is_enabled=1"
        " AND type IN ('once_per_x_songs',"
        " 'once_per_x_minutes','once_per_hour')",
        (station_id,)).fetchall()
    jingles = [dict(j) for j in jingles]
    if not jingles:
        return None
    now_utc = datetime.now(timezone.utc)
    items = _queue_items(conn, station_id)
    est_starts, est_next = _queue_est(conn, station_id, items, now_utc)
    due = []
    for j in jingles:
        score = _triggered_due_score(
            conn, station_id, j, est_next,
            items=items, est_starts=est_starts)
        if score is not None:
            due.append((score, j))
    if not due:
        return None
    # Mais vencida primeiro; empate pelo id (determinístico).
    due.sort(key=lambda t: (-t[0], t[1]["id"]))
    # Playlist acionada vazia nao bloqueia as outras devidas.
    for _score, chosen in due:
        if (chosen.get("source") or "songs") == "remote_url" and \
                (chosen.get("remote_url") or "").strip():
            return {
                "id": None, "is_remote": True,
                "remote_url": chosen["remote_url"].strip(),
                "remote_type": chosen.get("remote_type") or "stream",
                "title": chosen["name"], "artist": "Transmissão remota",
                "duration": _remote_duration(
                    conn, chosen, now_local(station_id)),
                "remote_buffer": chosen.get("remote_buffer", 10),
                "playlist_id": chosen["id"],
                "playlist_name": chosen["name"],
            }
        songs = conn.execute(
            "SELECT m.* FROM media m JOIN playlist_media pm"
            " ON pm.media_id = m.id WHERE pm.playlist_id=?"
            " ORDER BY pm.position, m.id",
            (chosen["id"],),
        ).fetchall()
        songs = [dict(x) for x in songs
                 if not _is_failed(station_id, x["id"])]
        if not songs:
            continue
        song = _triggered_choice(conn, station_id, chosen, songs,
                                 exclude_ids=exclude_ids)
        if song is None:
            continue
        song["playlist_id"] = chosen["id"]
        song["playlist_name"] = chosen["name"]
        return song
    return None

def _is_block_playlist(p) -> bool:
    """Bloco sequencial de mídia: playlist sequencial agendada com
    merge ou loop_once. Toca o bloco INTEIRO, na ordem, a partir do
    início (voltamos primeiro), sem intercalar vinheta/Hora Certa e
    sem interromper a música que está tocando — entra na próxima
    troca natural e só sai quando o bloco acaba (ou a janela fecha).
    É o formato do intervalo comercial e do programa numerado."""
    if (p.get("source") or "songs") != "songs":
        return False
    if (p.get("play_order") or "") != "sequential":
        return False
    if p.get("type") in ("once_per_x_songs", "once_per_x_minutes",
                         "once_per_hour"):
        return False  # acionada entra pelo gatilho, não é bloco
    bo = p.get("_backend_options")
    if bo is None:
        bo = _backend_options(p.get("backend_options"))
    return bool(p.get("loop_once") or bo.get("merge"))


def _active_block(active):
    """O bloco sequencial ativo agora (ou None). Se dois blocos se
    sobrepõem, o que já começou manda; depois o de janela mais cedo
    — um intervalo não quebra o programa que já está no ar."""
    blocks = [p for p in (active or []) if _is_block_playlist(p)]
    if not blocks:
        return None
    blocks.sort(key=lambda p: (str(p.get("start_time") or ""), p["id"]))
    return blocks[0]


def _active_schedules(conn, station_id: int, now: datetime, consume: bool):
    """Janelas de agendamento ativas agora (com os extras aplicados).

    Roda no COMEÇO de pick_next_song, antes da fila: quando uma janela
    começa, o reset_queue/reset_nested limpa a fila ANTES que os itens
    sejam tocados — se ficasse depois da fila, o reset nunca alcançaria
    os itens pendentes (a fila tem prioridade e o código retornava antes).
    Também marca o loop_once (janela passada não repete) e o single_track.
    """
    # Dias ISO 1=seg..7=dom (0 legado = 7). Sem filtro de dia no SQL:
    # janela overnight pertence ao dia de inicio, entao filtrar pelo
    # dia de hoje matava a janela depois da meia-noite.
    time_str = now.strftime("%H:%M")
    today = now.date().isoformat()
    sched = conn.execute(
        "SELECT p.*, s.id AS schedule_id, s.start_time, s.end_time,"
        " s.days, s.start_date, s.end_date, s.loop_once, s.reset_queue,"
        " s.reset_nested, s.block_requests FROM playlists p"
        " JOIN schedule s ON s.playlist_id = p.id "
        "WHERE p.station_id=? AND p.is_enabled=1 AND s.station_id=?",
        (station_id, station_id),
    ).fetchall()
    active = []
    for row in sched:
        p = dict(row)
        start_d = (p.get("start_date") or "")
        win_day = _window_start_date(
            now, p["start_time"], p["end_time"], p.get("days"),
            start_d, p.get("end_date") or "")
        if win_day is None:
            continue
        # single_track/reset: 1x por janela, chaveada pelo dia de
        # inicio (a mesma janela overnight nao reseta a meia-noite).
        key = (p["schedule_id"], win_day.isoformat(), p["start_time"])
        _bo = _backend_options(p.get("backend_options"))
        if _bo.get("single_track") and \
                _SINGLE_TRACK_DONE.get(station_id) == (p["id"],) + key:
            continue
        # Início da janela em UTC (p/ bloco sequencial saber o que já
        # tocou NESTA janela e recomeçar do início na próxima).
        _sh, _sm = map(int, str(p["start_time"])[:5].split(":"))
        _start_dt = datetime.combine(
            win_day, datetime.min.time().replace(hour=_sh, minute=_sm))
        if now.tzinfo:
            _start_dt = _start_dt.replace(tzinfo=now.tzinfo)
        p["_window_since_utc"] = _start_dt.astimezone(
            timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if (p.get("loop_once") or _is_block_playlist(p)) and \
                not _loop_once_remaining(conn, p, win_day, now):
            continue  # já tocou o bloco inteiro nesta janela: sai dela
        p["_schedule_key"] = key
        p["_backend_options"] = _bo
        active.append(p)
        # reset_queue / reset_nested NÃO agem na virada da janela:
        # redefinir fila só ao reiniciar a transmissão (regra do
        # Antônio, 2026-12-19; apply_restart_queue_policy).
        started = _SCHEDULE_STARTED.setdefault(station_id, set())
        if consume and key not in started:
            started.add(key)
            if _is_block_playlist(p):
                # Bloco entrando: tira da fila pré-preenchida o que
                # tocaria antes/dentro dele (rotação geral e acionadas
                # vinheta/Hora Certa), preservando pedidos, itens
                # manuais e peças de outro bloco/programa sequencial.
                # A música NO AR não é interrompida: o bloco entra na
                # próxima troca natural, inteiro e do início.
                conn.execute(
                    "DELETE FROM station_queue WHERE station_id=?"
                    " AND is_played=0 AND request_id IS NULL"
                    " AND playlist_id IS NOT NULL AND playlist_id<>?"
                    " AND playlist_id NOT IN (SELECT id FROM playlists"
                    "  WHERE station_id=? AND play_order='sequential'"
                    "  AND id IN (SELECT playlist_id FROM schedule"
                    "             WHERE station_id=?))",
                    (station_id, p["id"], station_id, station_id))
                conn.commit()
    return active


def _maybe_time_announcement(station_id: int):
    """Anúncio da hora certa, se estiver na hora (None caso contrário).

    A hora certa fala entre as músicas, sem entrar na fila: o anúncio é
    montado na hora de tocar, com a hora exata do momento.
    """
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT backend_type FROM stations WHERE id=?",
            (station_id,)).fetchone()
        # Bloco sequencial ativo (intervalo/programa): Hora Certa não
        # intercala dentro do bloco nem atrasa a entrada dele.
        _block = _active_block(_active_schedules(
            conn, station_id, now_local(station_id), consume=False))
        _hour_block = False
        try:
            _hour_block = _hour_block_active(conn, station_id)
        except Exception:
            pass
        conn.close()
        if _block or _hour_block:
            return None
        if row and (row["backend_type"] or "") == "none":
            return None
        from hora_certa import compose_hora_certa
        return compose_hora_certa(station_id)
    except Exception:
        return None


def pick_next_song(station_id: int, now: datetime = None, consume: bool = False,
                   ignore_queue: bool = False, exclude_ids=None):
    """Escolhe a próxima música da estação. Retorna dict ou None.

    Ordem (igual ao AutoDJ original): 1) fila (pedidos e itens manuais),
    2) playlists por agendamento/peso.
    Com consume=True, o item da fila é marcado como tocado e os pedidos
    prontos são promovidos para a fila. Sem consume, só espreita.
    `ignore_queue`: sorteia uma música NOVA das playlists, sem devolver
    o primeiro item da fila (usado pelo ensure_queue para pré-preencher
    a fila). `exclude_ids`: ids de mídia que não podem ser sorteados
    (já na fila ou já sorteados nesta rodada de preenchimento).

    Horários: o banco é UTC. `now_utc_dt` é "agora em UTC" (para carimbar
    e comparar com `played_at`); `now_local_dt` é "agora no fuso da
    estação" (para agendamentos: dia da semana, hora, janelas). Um `now`
    ingênuo passado pelo chamador é tratado como UTC.
    """
    now = now or now_utc()
    now_utc_dt = (now.astimezone(timezone.utc) if now.tzinfo
                  else now.replace(tzinfo=timezone.utc))
    now_local_dt = now_utc_dt.astimezone(station_tz(station_id))
    conn = get_conn()
    try:
        # Backend "Não utilizar": sem AutoDJ (só DJ ao vivo/relay de
        # mount). Antes o campo salvava mas o AutoDJ tocava igual.
        _bt = conn.execute(
            "SELECT backend_type FROM stations WHERE id=?",
            (station_id,)).fetchone()
        if _bt and (_bt["backend_type"] or "") == "none":
            return None
        # Janelas ativas primeiro: o reset de uma janela nova limpa a fila
        # antes que os itens sejam tocados.
        active = _active_schedules(conn, station_id, now_local_dt, consume)
        if consume:
            promote_due_requests(station_id)
        # 1) Fila (pedidos aprovados/promovidos e itens adicionados à mão).
        # ignore_queue: o ensure_queue precisa sortear músicas novas, sem
        # devolver o primeiro item da fila de novo.
        queue_items = [] if ignore_queue else _queue_items(conn, station_id)
        for item in queue_items:
            if item.get("custom_uri") and not item.get("media_id"):
                if consume:
                    _mark_queue_played(conn, item["id"], now_utc_dt)
                continue
            if item.get("media_id") and _is_failed(station_id,
                                                   item["media_id"]):
                # Marca mesmo na espreitada (consume=False): item
                # morto na cabeça da fila nunca vai tocar; pulá-lo
                # sem marcar fazia a próxima ser sempre vinheta
                # devida pelo contador da fila (loop de vinheta).
                _mark_queue_played(conn, item["id"], now_utc_dt)
                continue
            media = None
            if item.get("media_id"):
                media = conn.execute(
                    "SELECT * FROM media WHERE id=?", (item["media_id"],)
                ).fetchone()
            resolved = resolve_media_path(dict(media), conn) if media else None
            if not media or resolved is None:
                _mark_queue_played(conn, item["id"], now_utc_dt)
                continue
            if consume:
                _mark_queue_played(conn, item["id"], now_utc_dt)
            song = dict(media)
            song["path"] = str(resolved)
            song["playlist_id"] = item.get("playlist_id")
            song["playlist_name"] = item.get("playlist_name")
            song["queue_id"] = item["id"]
            song["is_request"] = bool(item.get("request_id"))
            return _normalize_song(song)
        # Modo manual: só toca o que está na fila; fila vazia = silêncio
        # (o radio_stream espera e tenta de novo), nada automático.
        manual = conn.execute(
            "SELECT autodj_manual FROM stations WHERE id=?",
            (station_id,)).fetchone()
        if manual and manual["autodj_manual"]:
            return None
        # 2) Jingles (playlists marcadas como jingle tocam 1 vez a cada X músicas).
        # Relay agendado ativo nao e interrompido por acionada.
        block = _active_block(active)
        jingle = None
        if not block and not _active_remote_schedule(conn, station_id, now_local_dt):
            jingle = _due_jingle(conn, station_id, exclude_ids=exclude_ids)
        if jingle:
            return _normalize_song(jingle)
        # 3) Playlists (agendamento, tipo e peso). As janelas ativas já
        # foram calculadas no começo (com reset/loop_once/single_track).
        candidates = []
        if active:
            # Acionada (once_per_*) só entra pelo _due_jingle, na
            # posição devida — nunca no sorteio por peso (senão ela
            # interrompia até relay agendado e furava o espaçamento).
            candidates = [p for p in active
                          if p.get("type") not in _TRIGGERED_TYPES
                          and _playlist_due(conn, p, station_id, now_local_dt, now_utc_dt)]
            # Playlists "só pedidos" não entram na rotação (só via pedidos).
            candidates = [p for p in candidates if (p.get("source") or "songs") != "requests"]
            # Playlists vazias não entram na rotação: uma playlist vazia
            # sorteada devolvia o fallback em vez de outra música.
            candidates = [p for p in candidates if _playlist_has_music(conn, p)]
            if block:
                # Bloco inteiro antes de qualquer rotação: só ele é
                # candidato até acabar (vinheta/Hora Certa já ficaram
                # fora acima; a fila pré-preenchida foi limpa na
                # entrada da janela sem interromper a música no ar).
                candidates = [p for p in candidates
                              if p["id"] == block["id"]]
        if block and not candidates:
            # Bloco ativo mas todas as peças restantes já estão na
            # fila (exclude_ids do preenchimento) ou tocadas: nada
            # novo a enfileirar agora — não sorteia rotação por cima.
            return None
        if not candidates:
            # Sem janela ativa OU janela ativa so com playlist vazia/
            # nao devida: a vazia nao bloqueia a rotacao geral (antes
            # caia no fallback/silencio com a radio cheia de musica).
            # Playlist com agendamento so toca na janela dela (oficial):
            # fora do horario nao entra na rotacao geral.
            rows = conn.execute(
                "SELECT * FROM playlists WHERE station_id=? AND is_enabled=1 "
                "AND type IN ('default','general','advanced','custom')"
                " AND (source IS NULL OR source != 'requests')"
                " AND id NOT IN (SELECT playlist_id FROM schedule"
                "                WHERE station_id=?)",
                (station_id, station_id),
            ).fetchall()
            candidates = [dict(p) for p in rows
                          if _playlist_due(conn, p, station_id, now_local_dt, now_utc_dt)
                          and _playlist_has_music(conn, p)]
        # Grupos de playlists: participam da rotação com o peso do grupo;
        # ao serem sorteados, sorteiam uma playlist membro pelo peso dela.
        # Vale com OU sem janela de agendamento ativa (antes só entravam
        # sem janela — com janela ativa o grupo sumia da rotação).
        groups = [] if block else conn.execute(
            "SELECT * FROM playlist_groups WHERE station_id=? AND is_enabled=1",
            (station_id,),
        ).fetchall()
        for g in groups:
            members = conn.execute(
                "SELECT p.*, gm.weight AS member_weight"
                " FROM playlist_group_members gm JOIN playlists p"
                " ON p.id = gm.playlist_id WHERE gm.group_id=? AND p.is_enabled=1"
                " AND (p.source IS NULL OR p.source != 'requests')",
                (g["id"],),
            ).fetchall()
            members = [dict(m) for m in members
                       if m.get("type") not in _TRIGGERED_TYPES
                       and _playlist_due(conn, m, station_id, now_local_dt, now_utc_dt)
                       and _playlist_has_music(conn, m)]
            if members:
                candidates.append({"is_group": True, "id": g["id"],
                                   "name": g["name"], "weight": g["weight"],
                                   "members": members})
        if not candidates:
            _warn_no_music(station_id)
            return None
        # Sorteio com retry: uma playlist sorteada sem música sai da
        # rotação e o sorteio recomeça; sem candidata com música,
        # a estação fica em silêncio (sem arquivo fallback).
        while candidates:
            total_weight = sum(max(1, p["weight"]) for p in candidates)
            pick = random.uniform(0, total_weight)
            picked = chosen = candidates[0]
            for playlist in candidates:
                pick -= max(1, playlist["weight"])
                if pick <= 0:
                    picked = chosen = playlist
                    break
            if chosen.get("is_group"):
                members = chosen["members"]
                total_m = sum(max(1, m.get("member_weight") or 3) for m in members)
                pick_m = random.uniform(0, total_m)
                chosen = members[0]
                for m in members:
                    pick_m -= max(1, m.get("member_weight") or 3)
                    if pick_m <= 0:
                        chosen = m
                        break
            # Playlist de playlists (fonte "playlists"): sorteia uma membro.
            if (chosen.get("source") or "songs") == "playlists":
                members = conn.execute(
                    "SELECT p.*, pm.weight AS member_weight"
                    " FROM playlist_members pm JOIN playlists p"
                    " ON p.id = pm.member_playlist_id"
                    " WHERE pm.playlist_id=? AND p.is_enabled=1"
                    " AND (p.source IS NULL OR p.source != 'requests')",
                    (chosen["id"],)).fetchall()
                members = [dict(m) for m in members
                           if m.get("type") not in _TRIGGERED_TYPES
                           and _playlist_due(conn, m, station_id, now_local_dt, now_utc_dt)
                           and _playlist_schedule_active(conn, m["id"], now_local_dt)
                           and _playlist_has_music(conn, m)]
                if not members:
                    candidates = [c for c in candidates if c is not picked]
                    continue
                _parent_avoid = bool(chosen.get("avoid_duplicates"))
                if _backend_options(chosen.get("backend_options")).get("merge"):
                    # Merge: membros viram uma playlist só — sorteia a
                    # música do conjunto, sem peso por membro.
                    chosen = dict(chosen)
                    chosen["_merge_member_ids"] = [m["id"] for m in members]
                    chosen["_ancestor_avoid_duplicates"] = _parent_avoid
                else:
                    total_m = sum(max(1, m.get("member_weight") or 3) for m in members)
                    pick_m = random.uniform(0, total_m)
                    chosen = members[0]
                    for m in members:
                        pick_m -= max(1, m.get("member_weight") or 3)
                        if pick_m <= 0:
                            chosen = m
                            break
                    chosen = dict(chosen)
                    chosen["_ancestor_avoid_duplicates"] = _parent_avoid
            # Playlist de URL remota (stream de outra rádio): não tem músicas
            # locais — devolve um item remoto e o radio_stream toca a URL.
            if (chosen.get("source") or "songs") == "remote_url" and \
                    (chosen.get("remote_url") or "").strip():
                return {
                    "id": None, "is_remote": True,
                    "remote_url": chosen["remote_url"].strip(),
                    "remote_type": chosen.get("remote_type") or "stream",
                    "title": chosen["name"],
                    "artist": "Transmissão remota",
                    "duration": _remote_duration(conn, chosen, now_local_dt),
                    "remote_buffer": chosen.get("remote_buffer", 10),
                    "playlist_id": chosen["id"],
                    "playlist_name": chosen["name"],
                }
            station_row = conn.execute(
                "SELECT autodj_duplicate_window, autodj_avoid_artist_duplicates,"
                " autodj_artist_duplicate_window"
                " FROM stations WHERE id=?", (station_id,)
            ).fetchone()
            cfg = _autodj_cfg(station_id)
            # Janela anti-duplicata e em MINUTOS de verdade: antes era
            # LIMIT window (15 = ultimas 15 MUSICAS, ~45 min) e uma
            # musica de 20 min atras continuava bloqueada com janela
            # de 15. Inclui a fila pendente (vai tocar em seguida).
            window = int(cfg.get("duplicate_window_minutes") or 0)
            avoid_dup = bool(chosen.get("avoid_duplicates")
                             or chosen.get("_ancestor_avoid_duplicates"))
            recent_ids = set()
            recent = []
            if window > 0 and avoid_dup:
                cutoff = (now_utc_dt - timedelta(minutes=window)).strftime(
                    "%Y-%m-%d %H:%M:%S")
                recent = conn.execute(
                    "SELECT media_id FROM play_history WHERE station_id=?"
                    " AND played_at >= ?"
                    " ORDER BY played_at DESC, id DESC",
                    (station_id, cutoff),
                ).fetchall()
                recent_ids = {r["media_id"] for r in recent}
                recent_ids |= {r["media_id"] for r in conn.execute(
                    "SELECT media_id FROM station_queue WHERE station_id=?"
                    " AND is_played=0 AND media_id IS NOT NULL",
                    (station_id,)).fetchall()}
            _merge_ids = chosen.get("_merge_member_ids")
            if _merge_ids:
                songs = conn.execute(
                    "SELECT DISTINCT m.* FROM media m JOIN playlist_media pm"
                    " ON pm.media_id = m.id WHERE pm.playlist_id IN (%s)"
                    " ORDER BY m.id" % ",".join("?" * len(_merge_ids)),
                    tuple(_merge_ids)).fetchall()
            else:
                songs = conn.execute(
                    "SELECT m.* FROM media m JOIN playlist_media pm ON pm.media_id = m.id "
                    "WHERE pm.playlist_id=? ORDER BY pm.position, m.id",
                    (chosen["id"],),
                ).fetchall()
            songs = [dict(s) for s in songs
                     if not _is_failed(station_id, s["id"])]
            _since = chosen.get("_loop_once_since") or (
                chosen.get("_window_since_utc")
                if _is_block_playlist(chosen) else None)
            if _since:
                _done_ids = {r[0] for r in conn.execute(
                    "SELECT media_id FROM play_history WHERE playlist_id=?"
                    " AND played_at>=? AND media_id IS NOT NULL",
                    (chosen["id"], _since)).fetchall()}
                songs = [s for s in songs if s["id"] not in _done_ids]
            if exclude_ids:
                songs = [s for s in songs if s["id"] not in exclude_ids]
            if not songs:
                candidates = [c for c in candidates if c is not picked]
                continue
            break
        else:
            if exclude_ids:
                # Só o ensure_queue passa exclude_ids: todas as músicas
                # das playlists já estão na fila — não há nada novo para
                # enfileirar agora (e NÃO é falta de música: sem aviso
                # no log).
                return None
            _warn_no_music(station_id)
            return None
        if chosen.get("play_order") == "sequential" and \
                _is_block_playlist(chosen) and \
                chosen.get("_window_since_utc"):
            # Bloco: primeira peça que ainda não tocou NESTA janela,
            # na ordem da playlist (songs já vem por position e sem
            # as tocadas/enfileiradas). Cada janela recomeça do
            # início — pelo voltamos — mesmo se o bloco anterior
            # parou no meio; nada de começar rotacionado pela
            # última peça do histórico.
            song = songs[0]
        elif chosen.get("play_order") == "sequential":
            _reset_at = _QUEUE_RESET_AT.get(chosen["id"])
            if _reset_at is not None:
                last_played = conn.execute(
                    "SELECT media_id FROM play_history WHERE station_id=?"
                    " AND playlist_id=? AND played_at>=?"
                    " ORDER BY played_at DESC, id DESC LIMIT 1",
                    (station_id, chosen["id"],
                     _reset_at.strftime("%Y-%m-%d %H:%M:%S")),
                ).fetchone()
            else:
                last_played = conn.execute(
                    "SELECT media_id FROM play_history WHERE station_id=? AND playlist_id=?"
                    " ORDER BY played_at DESC, id DESC LIMIT 1",
                    (station_id, chosen["id"]),
                ).fetchone()
            idx = -1
            if last_played:
                ids = [s["id"] for s in songs]
                if last_played["media_id"] in ids:
                    idx = ids.index(last_played["media_id"])
            song = songs[(idx + 1) % len(songs)]
            if avoid_dup and recent_ids and len(songs) > 1:
                # Oficial sequencial com avoid_duplicates: pula a
                # duplicata recente, mantendo a ordem das demais.
                for _step in range(1, len(songs)):
                    _cand = songs[(idx + 1 + _step) % len(songs)]
                    if song["id"] not in recent_ids:
                        break
                    song = _cand
        else:
            fresh = [s for s in songs if s["id"] not in recent_ids]
            if fresh:
                pool = fresh
            elif avoid_dup:
                # Playlist pequena (ex.: 3 músicas) com anti-duplicata
                # ligado (o padrão da playlist): todas já tocaram na
                # janela — evita ao menos a última tocada, para nunca
                # repetir a mesma música 2 vezes seguidas. Com o
                # anti-duplicata DESLIGADO na playlist, o sorteio pode
                # repetir: é escolha de quem configurou a playlist.
                # (O modo aleatório/em sequência da playlist não muda.)
                last_id = recent[0]["media_id"] if recent else None
                pool = [s for s in songs if s["id"] != last_id] or songs
            else:
                pool = songs
            max_per_artist = int(cfg.get("max_songs_per_artist_per_hour") or 0)
            artist_window = 0
            if station_row:
                try:
                    artist_window = int(
                        station_row["autodj_artist_duplicate_window"] or 0)
                except Exception:
                    artist_window = 0
            # Janela do artista da aba Editar vale sozinha: antes
            # exigia também a flag autodj_avoid_artist_duplicates
            # (que a aba Editar nunca liga) e o campo era enfeite.
            if avoid_dup and station_row and (
                    station_row["autodj_avoid_artist_duplicates"]
                    or artist_window > 0):
                # Janela do artista em minutos (propria, se definida;
                # senao a janela geral). 0/0 = sem bloqueio de artista.
                aw = artist_window or window
                if aw > 0:
                    cutoff_a = (now_utc_dt
                                - timedelta(minutes=aw)).strftime(
                                    "%Y-%m-%d %H:%M:%S")
                    recent_artists = {r["artist"] for r in conn.execute(
                        "SELECT m.artist FROM play_history h JOIN media m"
                        " ON m.id = h.media_id WHERE h.station_id=?"
                        " AND h.played_at >= ?",
                        (station_id, cutoff_a)).fetchall()} - {None, ""}
                else:
                    recent_artists = set()
                no_art = [s for s in pool if (s.get("artist") or "") not in recent_artists]
                if no_art:
                    pool = no_art
            if max_per_artist > 0:
                counts = {}
                for r in conn.execute(
                        "SELECT m.artist AS a FROM play_history h JOIN media m"
                        " ON m.id = h.media_id WHERE h.station_id=?"
                        " AND h.played_at >= datetime('now', '-1 hour')",
                        (station_id,)).fetchall():
                    counts[r["a"]] = counts.get(r["a"], 0) + 1
                under = [s for s in pool
                         if counts.get(s.get("artist") or "", 0) < max_per_artist]
                if under:
                    pool = under
            if avoid_dup:
                last = conn.execute(
                    "SELECT artist FROM now_playing WHERE station_id=?",
                    (station_id,),
                ).fetchone()
                if last and last["artist"]:
                    no_repeat = [s for s in pool if s["artist"] != last["artist"]]
                    if no_repeat:
                        pool = no_repeat
            if chosen.get("play_order") == "shuffle":
                # Shuffle de verdade: ciclo embaralhado, cada música uma
                # vez antes de repetir (antes era igual a random).
                cycle = _SHUFFLE_CYCLE.setdefault(chosen["id"], [])
                pool_ids = {x["id"] for x in pool}
                cycle[:] = [i for i in cycle if i in pool_ids]
                if not cycle:
                    cycle[:] = [x["id"] for x in pool]
                    random.shuffle(cycle)
                pick_id = cycle.pop(0)
                song = next(x for x in pool if x["id"] == pick_id)
            else:
                song = random.choice(pool)
        song["playlist_id"] = chosen["id"]
        song["playlist_name"] = chosen["name"]
        if consume and chosen.get("_backend_options", {}).get("single_track") \
                and chosen.get("_schedule_key"):
            _SINGLE_TRACK_DONE[station_id] = (chosen["id"],) + chosen["_schedule_key"]
        return _normalize_song(song)
    finally:
        conn.close()



def _repair_counters(conn, station_id, playlists, trig_ids, np_row):
    """Contadores iniciais da simulação da fila: músicas regulares
    desde a última ocorrência de cada acionada no histórico (a
    música no ar já está no histórico) e instante dessa ocorrência."""
    since = {}
    last_occ = {}
    for pid in playlists:
        last = conn.execute(
            "SELECT id, played_at FROM play_history"
            " WHERE station_id=? AND playlist_id=?"
            " ORDER BY id DESC LIMIT 1",
            (station_id, pid)).fetchone()
        if last:
            ph = ",".join("?" * len(trig_ids))
            since[pid] = conn.execute(
                "SELECT COUNT(*) c FROM play_history WHERE station_id=?"
                f" AND id>? AND (playlist_id IS NULL"
                f" OR playlist_id NOT IN ({ph}))",
                (station_id, last["id"], *trig_ids)).fetchone()["c"]
            last_occ[pid] = parse_utc(last["played_at"])
        else:
            since[pid] = 999
            last_occ[pid] = None
        if np_row and np_row["playlist_id"] == pid:
            occ = _last_occurrence_utc(conn, station_id, pid)
            if occ is not None:
                last_occ[pid] = occ
    return since, last_occ


def _repair_queue_order(conn, station_id: int, target: int = None) -> int:
    """Recalcula a fila pré-preenchida respeitando TODAS as acionadas.

    Simula a execução (histórico + no-ar + fila, com início estimado
    de cada item pela duração acumulada) e insere a acionada devida
    ANTES da música regular que passaria do limite:
    - once_per_x_songs: vinheta a cada 1, hora certa a cada 2 etc.,
      contador próprio por playlist (uma frequente não zera a outra);
    - once_per_x_minutes / once_per_hour (comerciais): pelo relógio
      estimado do item, desde a última ocorrência tocada/enfileirada;
    - acionada agendada só dentro da janela no horário estimado;
    - relay agendado ativo no horário estimado não é interrompido;
    - sem duplicar: acionada já tocando/enfileirada zera o contador
      dela na simulação, e duplicatas consecutivas herdadas da fila
      antiga são removidas.
    Itens manuais/pedidos não recebem inserção antes (prioridade) e
    nunca são removidos. Depois das inserções, o excedente de itens
    do AutoDJ além do tamanho configurado sai pelo fim (será
    sorteado de novo quando a fila andar) — a fila não cresce sem
    limite a cada reparo. Retorna quantas acionadas foram inseridas.
    """
    # Bloco sequencial ativo: nenhuma acionada (vinheta/Hora Certa)
    # é inserida antes/dentro dele pelo reparo da fila; as que já
    # estavam enfileiradas saem e voltam a ser devidas depois do
    # bloco, pelo contador normal.
    try:
        _blk = _active_block(_active_schedules(
            conn, station_id, now_local(station_id), consume=False))
    except Exception:
        _blk = None
    if _blk:
        conn.execute(
            "DELETE FROM station_queue WHERE station_id=?"
            " AND is_played=0 AND request_id IS NULL"
            " AND playlist_id IS NOT NULL AND playlist_id<>?"
            " AND playlist_id NOT IN (SELECT id FROM playlists"
            "  WHERE station_id=? AND play_order='sequential'"
            "  AND id IN (SELECT playlist_id FROM schedule"
            "             WHERE station_id=?))",
            (station_id, _blk["id"], station_id, station_id))
        conn.commit()
        return 0
    playlists = {}
    for j in conn.execute(
            "SELECT * FROM playlists WHERE station_id=? AND is_enabled=1"
            " AND type IN ('once_per_x_songs','once_per_x_minutes',"
            " 'once_per_hour')",
            (station_id,)).fetchall():
        j = dict(j)
        playlists[j["id"]] = j
    if not playlists:
        return 0
    trig_ids = set(playlists)
    # Limpeza de duplicatas consecutivas herdadas (ex.: Hora Certa
    # dobrada): mesma acionada duas vezes seguidas, ou acionada na
    # frente igual à que está tocando agora.
    items = _queue_items(conn, station_id)
    np_row = conn.execute(
        "SELECT playlist_id FROM now_playing WHERE station_id=?",
        (station_id,)).fetchone()
    prev_pid = np_row["playlist_id"] if np_row else None
    removed = 0
    for item in items:
        pid = item.get("playlist_id")
        if pid in trig_ids and pid == prev_pid \
                and not item.get("request_id"):
            conn.execute("DELETE FROM station_queue WHERE id=?",
                         (item["id"],))
            removed += 1
            continue
        prev_pid = pid
    if removed:
        conn.commit()
    def _remove_early():
        # Remove acionada ADIANTADA herdada da fila antiga: item cuja
        # ocorrência viola o espaçamento no ponto em que tocaria
        # (vinheta sem música desde a última, hora certa antes de 2
        # músicas, comercial antes do intervalo/na mesma hora, fora da
        # janela agendada ou durante relay). Ela volta na posição
        # devida pelo reparo/preenchimento abaixo. Sem isto, duas
        # ocorrências enfileiradas perto demais (ex.: Reggae Novo de
        # 120 min duas vezes seguidas) nunca se corrigiam.
        for _ in range(16):
            since, last_occ = _repair_counters(conn, station_id, playlists,
                                               trig_ids, np_row)
            items = _queue_items(conn, station_id)
            if target:
                items = items[:int(target)]
            est_starts, _end = _queue_est(
                conn, station_id, items, datetime.now(timezone.utc))
            early = None
            for item, est in zip(items, est_starts):
                pid = item.get("playlist_id")
                if pid in playlists:
                    if not item.get("request_id"):
                        score = _triggered_due_score(
                            conn, station_id, playlists[pid], est,
                            since_songs=since[pid],
                            last_occ_utc=last_occ[pid])
                        if score is None:
                            early = item
                            break
                    since[pid] = 0
                    last_occ[pid] = est
                    continue
                if pid in trig_ids:
                    continue
                for pid2 in since:
                    since[pid2] += 1
            if early is None:
                break
            conn.execute("DELETE FROM station_queue WHERE id=?",
                         (early["id"],))
            conn.commit()
    _remove_early()
    inserted = 0
    for _ in range(16):
        # Contadores a partir do histórico (a atual já está no
        # histórico quando começa a tocar).
        since, last_occ = _repair_counters(
            conn, station_id, playlists, trig_ids, np_row)
        items = _queue_items(conn, station_id)
        # Só o horizonte visível (tamanho configurado): inserir além
        # dele só inchava a fila de acionadas e o corte pelo fim
        # apagava as músicas. O que está além é recalculado quando
        # a fila andar e ele entrar no horizonte.
        if target:
            items = items[:int(target)]
        est_starts, _end = _queue_est(
            conn, station_id, items, datetime.now(timezone.utc))
        queued_ids = {i["media_id"] for i in _queue_items(conn, station_id)
                      if i.get("media_id")}
        action = None
        for item, est in zip(items, est_starts):
            pid = item.get("playlist_id")
            # Alguma acionada já devida antes deste item? Vale antes
            # de música regular E antes de outra acionada (ex.:
            # vinheta devida antes da Hora Certa enfileirada: padrão
            # música -> vinheta -> hora certa, sem furar o contador).
            # Manual/pedido tem prioridade: nada entra na frente dele
            # (a devida entra antes do próximo item do AutoDJ).
            if not item.get("request_id") and pid is not None:
                due = []
                for p in playlists.values():
                    if p["id"] == pid:
                        continue
                    score = _triggered_due_score(
                        conn, station_id, p, est,
                        since_songs=since[p["id"]],
                        last_occ_utc=last_occ[p["id"]])
                    if score is not None:
                        due.append((score, p))
                if due:
                    due.sort(key=lambda t: (-t[0], t[1]["id"]))
                    action = (due, item)
                    break
            if pid in playlists:
                since[pid] = 0
                last_occ[pid] = est
                continue
            if pid in trig_ids:
                continue
            for pid2 in since:
                since[pid2] += 1
        if not action:
            break
        due_list, before = action
        playlist = None
        songs = []
        # Acionada devida vazia/remota nao bloqueia as outras devidas.
        for _score, _cand in due_list:
            if (_cand.get("source") or "songs") == "remote_url":
                continue
            rows = conn.execute(
                "SELECT m.* FROM media m JOIN playlist_media pm"
                " ON pm.media_id = m.id WHERE pm.playlist_id=?"
                " ORDER BY pm.position, m.id", (_cand["id"],)).fetchall()
            rows = [dict(x) for x in rows]
            if not rows:
                continue
            fresh = [x for x in rows if x["id"] not in queued_ids]
            # Playlist de 1 arquivo (Hora Certa) repete o arquivo em
            # ocorrências separadas por músicas — sem isso a segunda
            # ocorrência devida nunca entrava na fila.
            songs = fresh or rows
            playlist = _cand
            break
        if not songs or playlist is None:
            break
        song = _triggered_choice(conn, station_id, playlist, songs,
                                 exclude_ids=queued_ids)
        if song is None:
            break
        conn.execute(
            "UPDATE station_queue SET position = position + 1"
            " WHERE station_id=? AND is_played=0 AND position >= ?",
            (station_id, before["position"]))
        conn.execute(
            "INSERT INTO station_queue (station_id, media_id, playlist_id,"
            " title, artist, album, duration, position)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (station_id, song["id"], playlist["id"], song.get("title", ""),
             song.get("artist", ""), song.get("album", ""),
             song.get("duration", 0), before["position"]))
        conn.commit()
        inserted += 1
    # Inserir uma ocorrência devida pode tornar adiantada outra
    # ocorrência da mesma acionada que já estava enfileirada depois
    # (ex.: Hora Certa inserida antes da vinheta + Hora Certa antiga
    # logo depois dela): limpa de novo antes de cortar/preencher.
    _remove_early()
    if target:
        items = _queue_items(conn, station_id)
        excess = len(items) - int(target)
        if excess > 0:
            for item in reversed(items):
                if excess <= 0:
                    break
                if item.get("playlist_id") is not None \
                        and not item.get("request_id"):
                    conn.execute(
                        "DELETE FROM station_queue WHERE id=?",
                        (item["id"],))
                    excess -= 1
            conn.commit()
    return inserted

# ---------- Manutencao periodica (baixo impacto) ----------
_MAINT_LOCK = threading.Lock()
_MAINT_LAST = {"cleanup": 0.0, "durations": 0.0}
_DURATION_ATTEMPTED = {}  # media_id -> timestamp da ultima tentativa


_MAINT_RUNNING = threading.Lock()  # single-flight: nunca 2 lotes juntos


def backfill_media_durations(limit=30, station_id=None, force=False):
    """Preenche duration=0 via ffprobe, em lote pequeno e sequencial.

    Midia importada sem ffprobe (ou de backup oficial sem length)
    ficava com duracao 0 para sempre: fila/previsao/crossfade
    errados. Baixo impacto de verdade:
    - single-flight (lock nao-bloqueante): se um lote ainda esta
      rodando, a chamada nova desiste — antes, lote que passava de
      60 s sob CPU saturada ganhava um segundo lote em paralelo, e
      os ffprobes se acumulavam competindo com as radios;
    - ffprobe com nice 15 (probe_media low_priority): so usa CPU
      que sobra do audio;
    - pausa adaptativa entre arquivos conforme o load da maquina;
    - um unico commit por lote (antes: conexao+commit por arquivo,
      30 transacoes de escrita/min no SQLite das radios);
    - SELECT so das colunas usadas (antes m.* com letra/art etc.).
    Arquivo que falhou so e tentado de novo depois de 24 h.
    Atualiza tambem a duracao dos itens pendentes da fila.
    Retorna quantas preencheu.
    """
    if not get_ffprobe():
        return 0
    if not _MAINT_RUNNING.acquire(blocking=False):
        return 0
    try:
        return _backfill_media_durations_locked(limit, station_id, force)
    finally:
        _MAINT_RUNNING.release()


def _backfill_media_durations_locked(limit, station_id, force):
    limit = max(1, min(int(limit or 20), 100))
    conn = get_conn()
    try:
        sql = ("SELECT m.id, m.station_id, m.path, m.filename,"
               " s.short_name FROM media m"
               " JOIN stations s ON s.id=m.station_id"
               " WHERE (m.duration IS NULL OR m.duration<=0)")
        params = []
        if station_id:
            sql += " AND m.station_id=?"
            params.append(station_id)
        sql += " ORDER BY m.id LIMIT ?"
        params.append(limit * 10)
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
    now = time.time()
    if not force:
        rows = [r for r in rows
                if now - _DURATION_ATTEMPTED.get(r["id"], 0) > 86400]
    found = []  # (duracao, media_id) — grava tudo num commit so
    for row in rows[:limit]:
        _DURATION_ATTEMPTED[row["id"]] = now
        path = resolve_media_path(row)
        if path is None:
            continue
        try:
            meta = probe_media(path, low_priority=True)
            dur = float(meta.get("duration") or 0)
        except Exception:
            dur = 0
        if dur > 0:
            found.append((dur, row["id"]))
        # Respira entre ffprobes; com a maquina saturada, respira
        # mais (o lote demora mais, mas nao empurra o load).
        try:
            load1 = os.getloadavg()[0]
        except Exception:
            load1 = 0.0
        time.sleep(0.05 if load1 < 4 else 0.3 if load1 < 8 else 1.0)
    if found:
        conn = get_conn()
        try:
            for dur, media_id in found:
                conn.execute(
                    "UPDATE media SET duration=? WHERE id=?"
                    " AND (duration IS NULL OR duration<=0)",
                    (dur, media_id))
                conn.execute(
                    "UPDATE station_queue SET duration=? WHERE media_id=?"
                    " AND is_played=0 AND (duration IS NULL OR duration<=0)",
                    (dur, media_id))
                conn.execute(
                    "UPDATE now_playing SET duration=? WHERE media_id=?"
                    " AND (duration IS NULL OR duration<=0)",
                    (dur, media_id))
            conn.commit()
        except Exception:
            pass
        finally:
            conn.close()
    return len(found)


def _periodic_maintenance():
    """Limpeza fila/historico (6/6 h) + duracoes zeradas (30/60 s),
    em thread separada e com throttle global: ensure_queue chama a
    cada musica/consulta, mas o trabalho pesado quase nunca roda e
    nunca no caminho do audio. O backfill e single-flight: lote
    lento nao ganha lote paralelo (era uma fonte do load alto).
    sync_disabled (Configurações gerais) pausa esta manutenção."""
    try:
        from database import get_settings, setting_bool
        if setting_bool(get_settings(), "sync_disabled", False):
            return
    except Exception:
        pass
    now = time.monotonic()
    with _MAINT_LOCK:
        do_cleanup = now - _MAINT_LAST["cleanup"] > 6 * 3600
        # 30/60s: ffprobe sequencial com nice+pausa e leve; o lote
        # termina sozinho quando nao sobra duration=0.
        do_durations = now - _MAINT_LAST["durations"] > 60
        if do_cleanup:
            _MAINT_LAST["cleanup"] = now
        if do_durations:
            _MAINT_LAST["durations"] = now
    if not (do_cleanup or do_durations):
        return
    def _work():
        if do_cleanup:
            try:
                from database import cleanup_queue_history
                cleanup_queue_history()
            except Exception:
                pass
        if do_durations:
            try:
                backfill_media_durations(limit=60)
            except Exception:
                pass
    threading.Thread(target=_work, daemon=True,
                     name="autodj-maintenance").start()

def ensure_queue(station_id: int) -> int:
    """Mantém a fila da estação pré-preenchida com as próximas músicas
    do AutoDJ (tamanho em `autodj_queue_size`, padrão 5).

    Por que existe: antes, a fila só tinha pedidos/itens manuais e o
    AutoDJ sorteava a próxima música na hora em que a atual terminava —
    então "Tocando a seguir" era um sorteio novo a cada consulta (quase
    nunca batia com a música que realmente tocava depois) e a Fila de
    Músicas ficava vazia. Agora as próximas músicas já estão na fila,
    na ordem: o que o painel mostra é o que vai tocar, e o "Previsto
    para" de cada item é real.

    Não preenche em modo manual (a fila é só manual) nem com a estação
    parada. Jingles devidos entram na frente (sem passar na frente de
    pedidos manuais). Não enfileira fallback nem URL remota — esses o
    radio_stream resolve ao vivo. Retorna quantos itens foram
    adicionados."""
    try:
        _periodic_maintenance()
    except Exception:
        pass
    conn = get_conn()
    try:
        station = conn.execute(
            "SELECT is_enabled, autodj_manual, autodj_queue_size,"
            " queue_cleared_until FROM stations WHERE id=?",
            (station_id,)).fetchone()
        if not station or not station["is_enabled"]:
            return 0
        if station["autodj_manual"]:
            return 0
        # Fila limpa há pouco (manual ou reset de agendamento): não reenche
        # na hora, para o "limpar" ser visível no painel. Vale o marcador
        # em memória (mesmo processo) e o do banco (outro processo).
        if time.monotonic() < _QUEUE_CLEAR_UNTIL.get(station_id, 0):
            return 0
        try:
            _until = station["queue_cleared_until"]
            if _until:
                _dt = datetime.fromisoformat(str(_until).replace("Z", "+00:00"))
                if _dt.tzinfo is None:
                    _dt = _dt.replace(tzinfo=timezone.utc)
                if _dt > datetime.now(timezone.utc):
                    return 0
        except Exception:
            pass
        try:
            target = int(station["autodj_queue_size"] or 5)
        except (TypeError, ValueError):
            target = 5
        target = max(1, min(20, target))
        # Antes de preencher: corrige a ordem (vinheta devida na frente
        # da música que passaria do limite), mesmo com a fila cheia.
        try:
            _repair_queue_order(conn, station_id, target=target)
        except Exception:
            pass
        items = _queue_items(conn, station_id)
        if len(items) >= target:
            return 0
        queued_ids = {i["media_id"] for i in items if i.get("media_id")}
        added = 0
        # Preenche intercalando: cada pick_next_song avalia as
        # acionadas devidas no fim estimado da fila (contador
        # histórico+fila) ANTES de sortear música regular. Era aqui
        # que a fila nascia HC/Vinheta/música/música/música: a
        # vinheta já enfileirada bloqueava a próxima devida.
        trig_ids = _triggered_playlist_ids(conn, station_id)
        consecutive_trig = 0
        guard = 0
        while len(items) + added < target and guard < target * 4:
            guard += 1
            song = pick_next_song(station_id, ignore_queue=True,
                                  exclude_ids=queued_ids)
            if not song or song.get("is_remote") or not song.get("id"):
                break
            is_trig = song.get("playlist_id") in trig_ids
            if is_trig:
                consecutive_trig += 1
                # Todas as acionadas devidas já entraram em sequência
                # e mesmo assim outra veio: configuração degenerada
                # (ex.: trigger 0 em várias) — para de encher a fila
                # só de acionada e deixa a próxima música entrar no
                # próximo ciclo.
                if consecutive_trig > len(trig_ids) + 1:
                    break
            else:
                consecutive_trig = 0
            enqueue_media(station_id, song,
                          playlist_id=song.get("playlist_id"))
            queued_ids.add(song["id"])
            added += 1
        return added
    finally:
        conn.close()


def _probe_duration_async(media: dict):
    """duration=0 na mídia que vai tocar: sonda em thread e grava
    (media + fila + now_playing). Sem isto o No Ar mostrava 0:00
    (Adoraí e outras 2.201 mídias importadas sem duração)."""
    mid, path = media.get("id"), media.get("path")
    if not mid or not path:
        return

    def _work():
        try:
            dur = float(probe_media(Path(path)).get("duration") or 0)
            if dur <= 0:
                return
            c = get_conn()
            c.execute("UPDATE media SET duration=? WHERE id=?"
                      " AND (duration IS NULL OR duration<=0)", (dur, mid))
            c.execute("UPDATE station_queue SET duration=? WHERE media_id=?"
                      " AND is_played=0 AND (duration IS NULL OR duration<=0)",
                      (dur, mid))
            c.execute("UPDATE now_playing SET duration=? WHERE media_id=?"
                      " AND (duration IS NULL OR duration<=0)", (dur, mid))
            c.commit()
            c.close()
        except Exception:
            pass

    threading.Thread(target=_work, daemon=True,
                     name="probe-duration").start()


def set_now_playing(station_id: int, media: dict):
    if not float(media.get("duration") or 0) and media.get("id") \
            and not media.get("is_remote"):
        _probe_duration_async(media)
    conn = get_conn()
    prev = conn.execute(
        "SELECT media_id, title, started_at FROM now_playing WHERE station_id=?",
        (station_id,)).fetchone()
    # Mesma música reiniciada em poucos segundos: não é uma execução nova,
    # é o AutoDJ girando (ex.: relay com a origem fora do ar — o trecho
    # falha na hora e o loop pega o mesmo relay de novo). Sem isso o relógio
    # do No Ar zerava sem parar, o histórico explodia de linhas vazias e o
    # contador "Músicas hoje" subia milhares de vezes. Uma repetição legítima
    # só acontece depois da duração da música, então o limite é metade da
    # duração (no máximo 10 s).
    if prev and prev["media_id"] == media["id"] and prev["title"] == media.get("title", ""):
        try:
            start = parse_utc(prev["started_at"])
            dur = float(media.get("duration") or 0)
            if media.get("is_remote") and dur > 0:
                # Trecho de relay vale pela duração toda: uma origem fora do
                # ar faz o trecho falhar e recomeçar várias vezes, mas é a
                # mesma execução — só registra de novo quando o trecho acaba.
                limit = dur
            else:
                limit = min(10.0, 0.5 * dur) if dur > 0 else 10.0
            if start and (datetime.now(timezone.utc) - start).total_seconds() < limit:
                conn.close()
                return
        except Exception:
            pass
    # is_jingle: esconde o metadado (oficial drop_metadata) — o No Ar
    # continua mostrando a música anterior; o histórico registra (os
    # contadores contam a execução) mas não vira "música" visível.
    _is_jingle = False
    if media.get("playlist_id"):
        _jr = conn.execute(
            "SELECT is_jingle FROM playlists WHERE id=?",
            (media["playlist_id"],)).fetchone()
        _is_jingle = bool(_jr and _jr["is_jingle"])
    if not _is_jingle:
        conn.execute(
            "INSERT INTO now_playing (station_id, media_id, title, artist, duration, started_at, playlist_id)"
            " VALUES (?,?,?,?,?,datetime('now'),?)"
            " ON CONFLICT(station_id) DO UPDATE SET media_id=excluded.media_id,"
            " title=excluded.title, artist=excluded.artist, duration=excluded.duration,"
            " started_at=excluded.started_at, playlist_id=excluded.playlist_id",
            (station_id, media["id"], media.get("title", ""),
             media.get("artist", ""), media.get("duration", 0),
             media.get("playlist_id")),
        )
    # Título/artista vão junto no histórico: sem eles, um trecho de relay
    # (media_id NULL) virava linha vazia na Linha do Tempo ("—", 0:00).
    conn.execute(
        "INSERT INTO play_history (station_id, media_id, playlist_id, title, artist)"
        " VALUES (?,?,?,?,?)",
        (station_id, media["id"], media.get("playlist_id"),
         media.get("title", ""), media.get("artist", "")),
    )
    conn.commit()
    conn.close()
    # Registro da troca de música. Se a mesma música for
    # registrada duas vezes seguidas (ex.: retomada após o ao vivo), o
    # histórico atualiza mas o evento não repete.
    if _is_jingle:
        return  # sem evento de música p/ jingle (oficial)
    if prev and prev["media_id"] == media["id"] and prev["title"] == media.get("title", ""):
        return
    from database import log_station_event
    if media.get("is_live"):
        log_station_event(station_id, "live",
                          "Ao vivo: " + (media.get("artist") or "DJ"))
    else:
        log_station_event(station_id, "song",
                          "Tocando: " + (media.get("title") or "?") +
                          " — " + (media.get("artist") or ""))


def set_live_metadata(station_id: int, artist: str = "", title: str = ""):
    """Artista/título que o DJ manda pelo WebDJ (metadata do webcast):
    o "Tocando agora" do ao vivo mostra a música que ele está tocando,
    em vez de só "Ao vivo". Some junto com o ao vivo (live_ended)."""
    with _LIVE_LOCK:
        entry = _LIVE.get(station_id)
        if entry is not None:
            entry["live_artist"] = artist
            entry["live_title"] = title
        else:
            # Nome enviado antes do primeiro áudio: guarda e aplica
            # quando o ao vivo começar (live_push).
            _LIVE_PENDING_META[station_id] = (artist, title)


def get_now_playing(station_id: int):
    # Ao vivo vale na hora que o DJ conecta, com ou sem ouvinte: no
    # AzuraCast o No Ar mostra o DJ assim que ele entra, e volta para a
    # música do AutoDJ sozinho quando ele sai. (Antes só aparecia "Ao
    # vivo" quando alguém estava ouvindo, porque quem escrevia isso na
    # tabela era o stream do ouvinte.)
    if live_is_fresh(station_id):
        since = (_LIVE.get(station_id) or {}).get("since") or time.time()
        entry = _LIVE.get(station_id) or {}
        return {"id": None, "station_id": station_id, "media_id": None,
                "title": entry.get("live_title") or "Ao vivo",
                "artist": entry.get("live_artist")
                or live_dj_name(station_id) or "DJ", "duration": 0,
                "started_at": datetime.fromtimestamp(
                    since, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "is_live": True, "art_url": None}
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM now_playing WHERE station_id=?", (station_id,)
    ).fetchone()
    out = dict(row) if row else None
    if out and out.get("media_id"):
        m = conn.execute("SELECT art_path FROM media WHERE id=?",
                         (out["media_id"],)).fetchone()
        out["art_url"] = (f"/api/media/{out['media_id']}/art"
                          if m and m["art_path"] else None)
    conn.close()
    return out


def _resolve_remote_url(item: dict):
    """Resolve a URL remota da playlist.

    remote_type 'playlist': a URL é um arquivo M3U/PLS — baixa e usa o
    primeiro stream da lista. Qualquer outro tipo: a URL é o stream.
    """
    url = (item.get("remote_url") or "").strip()
    if not url:
        return None
    try:
        from database import url_blocked_as_local
        if url_blocked_as_local(url):
            return None
    except Exception:
        pass
    if (item.get("remote_type") or "stream") != "playlist":
        return url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TrocoRadios/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None
    for line in raw.splitlines():
        line = line.strip()
        if line.lower().startswith("file"):
            _, _, value = line.partition("=")
            value = value.strip()
            if value:
                from database import url_blocked_as_local
                return None if url_blocked_as_local(value) else value
        elif line and not line.startswith("#"):
            from database import url_blocked_as_local
            return None if url_blocked_as_local(line.strip()) else line
    return None


# Parar a transmissão: o Broadcaster.stop() marca aqui; o radio_stream
# verifica no começo de cada volta e no interrupt de cada trecho. Sem
# isso, um trecho de relay (30 min por padrão) ignorava o stop e ficava
# tocando — e com o poller ligado — até o fim do trecho, mesmo com a
# estação parada/excluída.
_STOP_REQUESTED = set()

# A próxima música de verdade: o radio_stream já sorteou (e consumiu da
# fila) a próxima música quando começa o par com crossfade — ela é a
# segunda entrada do par e é ela que vai tocar depois da atual. O painel
# ("A Seguir") espiava a fila, mas a fila já não tem mais essa música:
# a cabeça da fila é a música DEPOIS da próxima, então com 2 músicas o
# painel mostrava a mesma música tocando agora e a seguir, enquanto o
# áudio alternava certo (reclamação de usuário 2026-12-09 20:19 -03).
# O loop publica aqui a próxima dele; os endpoints preferem ela.
_NEXT_SONG = {}


def get_current_next(station_id: int):
    """A próxima música do loop (a 2ª entrada do par atual), ou None."""
    nxt = _NEXT_SONG.get(station_id)
    return dict(nxt) if nxt else None

# Último registro de "relay fora do ar" por (estação, url), p/ não encher o log.
_RELAY_ERR_LOGGED = {}


def request_stop(station_id: int):
    _STOP_REQUESTED.add(station_id)
    _NEXT_SONG.pop(station_id, None)


def clear_stop(station_id: int):
    _STOP_REQUESTED.discard(station_id)


def stop_requested(station_id: int) -> bool:
    return station_id in _STOP_REQUESTED


# Pedido de "pular música" (botão Pular do painel, como no AzuraCast):
# igual ao stop, mas só interrompe a música atual — o loop segue para a
# próxima. O flag é consumido no topo do loop (só limpar, sem pular de
# novo: o interrupt já avançou a música).
_SKIP_REQUESTED = set()


def request_skip(station_id: int):
    _SKIP_REQUESTED.add(station_id)


def skip_requested(station_id: int) -> bool:
    return station_id in _SKIP_REQUESTED


def clear_skip(station_id: int):
    _SKIP_REQUESTED.discard(station_id)


# Saída interna do AutoDJ: PCM cru (s16le 44,1 kHz estéreo). A fonte só
# DECODIFICA (barato); quem codifica é um único encoder por estação no
# broadcast.py, direto no formato/bitrate do mount padrão. Antes a fonte
# codificava MP3 128k e o normalizador re-codificava pro mount (AAC 64,
# MP3 192...) — dupla codificação em 15 rádios saturava a VM.
_PCM_OUT = ["-vn", "-ac", "2", "-ar", "44100",
            "-threads", "1", "-filter_threads", "1", "-f", "s16le", "-"]
_PCM_BPS = 44100 * 2 * 2  # bytes/s do PCM interno


def _ffmpeg_remote(url: str, seconds: float, interrupt=None, buffer=10):
    """Toca um stream remoto (outra rádio) por `seconds` segundos.

    `buffer` (remote_buffer da playlist, regra do projeto: 10 s) é
    buffer DE VERDADE, como o buffer(buffer=Ns) do Liquidsoap oficial:
    acumula N segundos antes de soltar o primeiro pedaço e, se a
    origem engasgar (underrun), re-acumula antes de retomar.

    Correções 2.0.122 (silêncio dobrado na troca de janela):
    - Sem `-re` em HTTP(S): o `-re` estrangulava o burst inicial que
      Icecast/Shoutcast mandam ao conectar, então encher 10 s levava
      10 s de relógio = 10 s de silêncio pro ouvinte a cada entrada de
      relay. Sem ele, o burst enche o buffer em ~1 s; quem paceia a
      entrega é este gerador (bytes/tempo), e a fila limitada segura
      o FFmpeg/TCP quando a origem manda rápido demais.
    - Silêncio só é emitido enquanto ESPERA dado (proporcional ao
      relógio), não um pedaço por chunk recebido — antes, mesmo com
      burst, o silêncio era paced chunk a chunk e durava o buffer
      inteiro.
    - Origem morta: devolve -1 (já emitiu o silêncio da espera); o
      chamador registra o erro mas NÃO soma os ~16 s de silêncio
      extras (antes: 25 s de espera + 16 s = ~41 s mudos).
    - Origem que trava no meio: sem dado novo por max(10, buffer) s
      no rebuffer, encerra e o AutoDJ reconecta/re-sorteia, em vez de
      segurar silêncio até o deadline da janela.
    0/negativo = padrão oficial (20); teto de 60 s."""
    import queue as _queue

    buf_secs = float(buffer or 0)
    if buf_secs < 1:
        buf_secs = 20.0  # DEFAULT_REMOTE_BUFFER oficial
    buf_secs = min(buf_secs, 60.0)
    is_http = str(url).startswith(("http://", "https://"))
    _reconnect = (["-reconnect", "1", "-reconnect_streamed", "1",
                   "-reconnect_delay_max", str(max(1, int(buf_secs)))]
                  if is_http else [])
    # -re só p/ fonte local/arquivo (senão despeja tudo de uma vez);
    # stream HTTP já vem em tempo real da origem (+ burst inicial).
    cmd = [_ffmpeg_bin(), "-v", "error", "-threads", "1",
           *([] if is_http else ["-re"]),
           *_reconnect,
           "-i", url,
           "-t", str(max(1, int(seconds)))] + _PCM_OUT
    proc = register_process(
        subprocess.Popen(cmd, stdout=subprocess.PIPE))
    # Fila dimensionada pelo buffer (+15 s de folga): PCM 32 KB =
    # 0,186 s; 512 fixo guardava ~95 s/16 MB por relay à toa.
    q_max = max(64, int((buf_secs + 15) * _PCM_BPS / 32768))
    chunks_q: "_queue.Queue" = _queue.Queue(maxsize=q_max)
    state = {"eof": False, "bytes": 0}

    def _reader():
        try:
            while True:
                data = proc.stdout.read(32768)
                if not data:
                    break
                state["bytes"] += len(data)
                while True:
                    try:
                        chunks_q.put(data, timeout=1)
                        break
                    except _queue.Full:
                        if proc.poll() is not None:
                            return
        except Exception:
            pass
        finally:
            state["eof"] = True
            try:
                chunks_q.put_nowait(None)
            except _queue.Full:
                pass

    threading.Thread(target=_reader, daemon=True,
                     name="remote-buffer").start()
    silence = b"\x00" * 32768
    n = 0                  # chunks de áudio real entregues
    silence_chunks = 0
    buffered = deque()     # pedaços acumulados (pré/re-buffer)
    buffered_bytes = 0
    playing = False
    ever_played = False
    pace_start = None
    played_bytes = 0
    deadline = time.monotonic() + max(1, int(seconds)) + buf_secs + 30
    last_data = time.monotonic()
    # Ritmo do silêncio: reinicia a cada entrada na fase de enchimento
    # (antes era desde o início do relay e o rebuffer emitia silêncio
    # sem ritmo nenhum).
    silence_start = time.monotonic()
    silence_bytes = 0

    def _yield_silence():
        # Silêncio proporcional ao relógio da fase de enchimento:
        # pedaço fixo por timeout entregava ~0,75x tempo real (os
        # chunks da origem consomem voltas do loop sem silêncio) e o
        # encoder do ouvinte secava durante o buffer.
        nonlocal silence_bytes, silence_chunks
        owed = int((time.monotonic() - silence_start) * _PCM_BPS) \
            - silence_bytes
        size = max(4096, min(65536, owed))
        size -= size % 4
        silence_bytes += size
        silence_chunks += 1
        ahead = silence_bytes / _PCM_BPS - (time.monotonic()
                                            - silence_start)
        if ahead > 0.2:
            time.sleep(min(ahead - 0.2, 0.6))
        return b"\x00" * size

    try:
        while time.monotonic() < deadline:
            if interrupt and interrupt():
                break
            if not playing:
                # Enchendo o buffer: só emite silêncio enquanto espera
                # dado novo (timeout), nunca por chunk recebido.
                try:
                    data = chunks_q.get(timeout=0.19)
                except _queue.Empty:
                    if state["eof"] and not buffered:
                        break
                    stall = time.monotonic() - last_data
                    # Origem morta/travada (mesmo com buffer parcial:
                    # antes só quebrava com buffer vazio e um relay
                    # que mandava 2 s e travava segurava silêncio até
                    # o deadline da janela). Encerra p/ reconectar;
                    # -1 = silêncio já emitido (não dobrar).
                    stall_limit = (buf_secs + 15 if not ever_played
                                   else max(10.0, buf_secs))
                    if stall > stall_limit:
                        return -1 if silence_chunks and not ever_played \
                            else n
                    yield _yield_silence()
                    continue
                if data is None:
                    if not buffered:
                        break
                    playing = True  # EOF: solta o que tem
                else:
                    last_data = time.monotonic()
                    buffered.append(data)
                    buffered_bytes += len(data)
                    # 1º enchimento: buffer cheio (10 s). Rebuffer após
                    # underrun: metade basta p/ retomar sem picotar e
                    # corta o silêncio da retomada pela metade.
                    need = buf_secs if not ever_played else \
                        max(2.0, buf_secs / 2)
                    if buffered_bytes >= need * _PCM_BPS:
                        playing = True
                    else:
                        continue
                pace_start = time.monotonic()
                played_bytes = 0
                ever_played = True
                continue
            # Tocando: drena o buffer no ritmo de tempo real.
            if buffered:
                data = buffered.popleft()
                buffered_bytes -= len(data)
            else:
                try:
                    data = chunks_q.get(timeout=0.5)
                except _queue.Empty:
                    if state["eof"]:
                        break
                    # Underrun: volta a encher (rebuffer), com o
                    # relógio de silêncio zerado p/ esta fase.
                    playing = False
                    silence_start = time.monotonic()
                    silence_bytes = 0
                    continue
                if data is None:
                    break
                last_data = time.monotonic()
            yield data
            n += 1
            played_bytes += len(data)
            ahead = played_bytes / _PCM_BPS - (time.monotonic()
                                               - pace_start)
            if ahead > 1.0:
                time.sleep(min(ahead - 1.0, 0.6))
        return n
    finally:
        terminate_and_reap(proc)  # kill+wait: sem zumbi

def _ffmpeg_stream(path: Path, offset: float = 0.0, interrupt=None, media=None):
    # Ritmo de tempo real no loop de leitura (bytes PCM, folga de
    # ~1 s), sem -re: o -re acordava o ffmpeg a cada frame só para
    # dormir de novo (ver _ffmpeg_pair). Sem ele, o ffmpeg enche o
    # pipe e bloqueia; a leitura paced dita o ritmo.
    # interrupt: função chamada a cada ~2 s; se devolver True, para no meio
    # (usado para o DJ ao vivo assumir no meio de uma música).
    # media: ajustes de áudio da música (cue_in/out, duração, volume, fades).
    media = media or {}
    # Sem cortar o silêncio: o cue_in do AutoCue não é mais aplicado;
    # a música começa do início do arquivo (offset só serve para
    # retomar no meio após o DJ ao vivo).
    cue_in = 0.0
    offset = max(offset, cue_in)
    dur = _effective_duration(media) if media else 0
    cmd = [_ffmpeg_bin(), "-v", "error", "-threads", "1"]
    if offset > 0:
        cmd += ["-ss", str(offset)]
    cmd += ["-i", str(path)]
    if dur > 0:
        # -t é o tempo de áudio a partir do ponto de entrada: a duração
        # efetiva já é o tamanho da janela (length_override, ou
        # cue_out-cue_in, ou o resto da música); só desconta o que já
        # passou do cue_in quando a música retoma no meio (offset > cue_in).
        cmd += ["-t", str(max(0.1, dur - max(0.0, offset - cue_in)))]
    af = _audio_filter(media, dur) if media else ""
    if af:
        cmd += ["-af", af]
    cmd += _PCM_OUT
    proc = register_process(
        subprocess.Popen(cmd, stdout=subprocess.PIPE))
    n = 0
    out_bytes = 0
    pace_start = time.monotonic()
    try:
        while True:
            chunk = proc.stdout.read(32768)
            if not chunk:
                break
            out_bytes += len(chunk)
            ahead = out_bytes / _PCM_BPS - (time.monotonic() - pace_start)
            if ahead > 1.0:
                time.sleep(min(ahead - 1.0, 0.6))
            yield chunk
            n += 1
            if interrupt and n % 4 == 0 and interrupt():
                return True
    finally:
        terminate_and_reap(proc)  # kill+wait: sem zumbi
    return False


def _ffmpeg_pair(cur_path: Path, cur_offset: float, nxt_path: Path,
                 crossfade: float, cur_dur: float, on_transition, interrupt=None,
                 cur=None, nxt=None):
    """Toca o fim de uma música com o começo da próxima sobrepostos
    (acrossfade, como o crossfade do Liquidsoap no AzuraCast).

    on_transition é chamado quando a próxima música começa a soar
    (dur_cur - crossfade segundos depois do início do par).
    cur/nxt: ajustes de áudio de cada música (cue_in, duração, volume).
    """
    cur = cur or {}
    nxt = nxt or {}

    def _in_args(path, offset, media):
        args = []
        # Sem cortar o silêncio: cue_in do AutoCue não é aplicado.
        cue_in = 0.0
        off = max(offset, cue_in)
        dur = _effective_duration(media) if media else 0
        if off > 0:
            args += ["-ss", str(off)]
        if dur > 0:
            args += ["-t", str(max(0.1, dur - max(0.0, off - cue_in)))]
        args += ["-i", str(path)]
        return args

    def _vol(media):
        amp = _effective_amp(media)
        return f"volume={amp}dB" if amp else ""

    fc_parts = []
    cur_vol, nxt_vol = _vol(cur), _vol(nxt)
    a0, a1 = "[0:a]", "[1:a]"
    if cur_vol:
        fc_parts.append(f"[0:a]{cur_vol}[a0]")
        a0 = "[a0]"
    if nxt_vol:
        fc_parts.append(f"[1:a]{nxt_vol}[a1]")
        a1 = "[a1]"
    # Crossfade com afade+adelay+amix, NÃO com acrossfade: o acrossfade
    # trava a saída por ~1,6-1,8 s no ponto da transição (o filtro segura
    # o áudio enquanto o 1º input termina) e o ouvinte sente uma pausa —
    # no celular o player da notificação fecha e abre de novo, como se a
    # rádio tivesse parado. Medido localmente: acrossfade 10s->4s xf=2s
    # tinha um vão de 1634 ms no chunk da transição; com afade+amix o
    # maior vão é o intervalo normal entre chunks (~520 ms) e o fade
    # soa igual (triangular: um some enquanto o outro entra).
    # amix normalize=0: a soma dos dois fades triangulares é ~constante,
    # sem dividir por 2 (senão o meio do crossfade ficava 6 dB baixo).
    fade_start = max(0.0, cur_dur - crossfade)
    delay_ms = int(fade_start * 1000)
    fc_parts.append(f"{a0}afade=t=out:st={fade_start}:d={crossfade}[a0f]")
    fc_parts.append(
        f"{a1}adelay={delay_ms}:all=1,afade=t=in:st=0:d={crossfade}[a1f]")
    fc_parts.append("[a0f][a1f]amix=inputs=2:duration=first:"
                    "dropout_transition=0:normalize=0[a]")
    # O par SÓ deve entregar o resto da música atual com o começo da
    # próxima misturado no fim (o crossfade): sem o -t na saída o
    # acrossfade entregava a música atual inteira + a próxima inteira,
    # e o loop depois tocava a próxima DE NOVO do começo — cada música
    # soava duas vezes seguidas e o No Ar ficava com o dobro da duração.
    # (Bug visto ao vivo 2026-12-09: par com as duas entradas iguais a
    # "Música Oficial - Troço Digital" e o painel dizendo Flamengo
    # enquanto o áudio ainda era a Troço Digital.)
    out_args = ["-filter_complex", ";".join(fc_parts)]
    if cur_dur > 0:
        out_args += ["-t", str(cur_dur)]
    # Sem -re: o ritmo de tempo real é do loop abaixo (bytes PCM),
    # igual ao relay. O -re fazia o ffmpeg acordar a cada frame
    # (~40x/s por estação) só para dormir de novo — com 15 rádios
    # isso enchia a fila de runnable e o load passava de 15 mesmo
    # com CPU ociosa. Sem -re ele enche o pipe e bloqueia na
    # escrita; quem dita o ritmo é a leitura paced do Python.
    cmd = ([_ffmpeg_bin(), "-v", "error", "-threads", "1"]
           + _in_args(cur_path, cur_offset, cur)
           + _in_args(nxt_path, 0.0, nxt)
           + out_args
           + ["-map", "[a]"] + _PCM_OUT)
    proc = register_process(
        subprocess.Popen(cmd, stdout=subprocess.PIPE))
    fired = False
    n = 0
    interrupted = False
    # A transição é marcada pelos BYTES de áudio entregues (PCM interno
    # = _PCM_BPS bytes/s), não pelo relógio: se quem consome o stream travar, o
    # gerador trava junto e o relógio continuaria andando — o No Ar
    # pulava para a próxima música enquanto o ouvinte ainda ouvia a
    # atual. Com bytes, o painel só avança quando o áudio chega lá.
    out_bytes = 0
    pace_start = time.monotonic()
    try:
        while True:
            chunk = proc.stdout.read(32768)
            if not chunk:
                break
            out_bytes += len(chunk)
            # Ritmo de tempo real (PCM = _PCM_BPS bytes/s), com uma
            # folga inicial de ~1 s para o encoder nunca secar
            # na troca de processo entre músicas.
            ahead = out_bytes / _PCM_BPS - (time.monotonic() - pace_start)
            if ahead > 1.0:
                time.sleep(min(ahead - 1.0, 0.6))
            if not fired and cur_dur > crossfade and \
                    out_bytes >= (cur_dur - crossfade) * _PCM_BPS:
                fired = True
                on_transition()
            yield chunk
            n += 1
            if interrupt and n % 4 == 0 and interrupt():
                interrupted = True
                break
    finally:
        terminate_and_reap(proc)  # kill+wait: sem zumbi
        # Só marca a próxima como tocando se saiu áudio de verdade:
        # par que falha sem emitir nada (arquivo ruim/ffmpeg) não
        # pode registrar a próxima no histórico e varrer a fila.
        if not fired and not interrupted and out_bytes > 0:
            on_transition()
    return interrupted


def _crossfade_ok(cur: dict, nxt: dict, crossfade: float, method: str = "smart") -> bool:
    # Método "Desativar Crossfading": sem sobreposição, corte seco entre
    # as músicas (decisão do projeto; antes o método era ignorado e o
    # crossfade continuava ligado mesmo desativado no painel).
    if (method or "").lower() in ("disabled", "disable", "none", "off"):
        return False
    if crossfade <= 0 or not cur.get("duration") or not nxt.get("duration"):
        return False
    if method == "normal":
        # Normal: cruza sempre o tempo configurado (só exige um mínimo
        # para haver o que cruzar); smart exige as duas músicas longas.
        return cur["duration"] > 2 and nxt["duration"] > 2
    return (cur["duration"] > crossfade + 1
            and nxt["duration"] > crossfade + 1)


# ---------- DJ ao vivo (WebDJ) ----------
# Cada estação tem um buffer de áudio ao vivo: o WebDJ envia o áudio
# transcoded para MP3 pelo WebSocket e cada ouvinte lê o buffer a partir
# da sua posição. Sem áudio novo por 5 s, o AutoDJ volta a tocar.
_LIVE = {}
_LIVE_PENDING_META = {}
_LIVE_LOCK = threading.Lock()
_LIVE_BLOCKED_UNTIL = {}  # station_id -> timestamp até quando recusar chunks ao vivo
_LIVE_STALE_SECONDS = 5.0
# Conexões do encoder ao vivo por estação: funções que cortam a conexão
# (fechar o socket cru, ou acordar o loop ASGI). O Desconectar do painel
# chama todas — sem isso o encoder ficava conectado e o ao vivo voltava
# sozinho ~10 s depois, quando acabava o bloqueio de chunks.
_LIVE_CONNS = {}
_LIVE_CONNS_LOCK = threading.Lock()


def register_live_connection(station_id: int, close_fn):
    """Registra como cortar a conexão do encoder ao vivo da estação."""
    with _LIVE_CONNS_LOCK:
        _LIVE_CONNS.setdefault(station_id, set()).add(close_fn)


def unregister_live_connection(station_id: int, close_fn):
    with _LIVE_CONNS_LOCK:
        conns = _LIVE_CONNS.get(station_id)
        if conns is not None:
            conns.discard(close_fn)
            if not conns:
                _LIVE_CONNS.pop(station_id, None)
_DJ_BUFFER_CACHE = {}  # station_id -> (timestamp, segundos)


def _dj_buffer_seconds(station_id: int) -> float:
    """Buffer do ao vivo da estação (dj_buffer, padrão 5 s)."""
    now = time.time()
    hit = _DJ_BUFFER_CACHE.get(station_id)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        conn = get_conn()
        row = conn.execute("SELECT dj_buffer FROM stations WHERE id=?",
                           (station_id,)).fetchone()
        conn.close()
        secs = float(row["dj_buffer"] or 5) if row else 5.0
    except Exception:
        secs = 5.0
    secs = max(2.0, min(30.0, secs))
    _DJ_BUFFER_CACHE[station_id] = (now, secs)
    return secs


def streamer_schedule_ok(streamer_id: int, enforce: bool = False) -> bool:
    """True se o streamer pode transmitir agora.

    Com enforce desligado (ou sem nenhuma janela cadastrada), sempre pode.
    Com enforce ligado, só pode dentro de uma janela da agenda do DJ
    (day_of_week gravado 0=domingo..6=sabado pelas rotas; 7=domingo
    ISO tambem aceito). Janela overnight (22:00-02:00) vale depois
    da meia-noite pelo dia de inicio.
    """
    if not enforce:
        return True
    conn = get_conn()
    rows = conn.execute(
        "SELECT day_of_week, start_time, end_time, start_date, end_date"
        " FROM streamer_schedule WHERE streamer_id=?",
        (streamer_id,)).fetchall()
    station_id = conn.execute(
        "SELECT station_id FROM streamers WHERE id=?", (streamer_id,)
    ).fetchone()
    conn.close()
    if not rows:
        return True
    # A agenda do DJ é no fuso da estação, não no do servidor.
    now = (now_local(station_id["station_id"]) if station_id
           else datetime.now())
    for r in rows:
        sd = r["start_date"] if "start_date" in r.keys() else None
        ed = r["end_date"] if "end_date" in r.keys() else None
        if _window_start_date(now, r["start_time"], r["end_time"],
                              [r["day_of_week"]], sd or "", ed or ""):
            return True
    return False


def _broadcast_start(station_id: int, dj_name: str) -> int | None:
    """Abre o registro da transmissão ao vivo do DJ (tabela
    streamer_broadcasts): início, DJ e gravação (se record_live)."""
    try:
        from database import get_conn
        from datetime import datetime, timezone
        conn = get_conn()
        streamer_id = None
        if dj_name:
            row = conn.execute(
                "SELECT id FROM streamers WHERE station_id=? AND "
                "(username=? OR display_name=?)",
                (station_id, dj_name, dj_name)).fetchone()
            streamer_id = row["id"] if row else None
        cur = conn.execute(
            "INSERT INTO streamer_broadcasts (station_id, streamer_id,"
            " started_at) VALUES (?,?,?)",
            (station_id, streamer_id,
             datetime.now(timezone.utc).isoformat()))
        conn.commit()
        bid = cur.lastrowid
        conn.close()
        return bid
    except Exception:
        return None


def _broadcast_end(station_id: int, broadcast_id: int | None,
                   recording: str | None = None):
    """Fecha o registro da transmissão: fim + arquivo gravado."""
    if not broadcast_id:
        return
    try:
        from database import get_conn
        from datetime import datetime, timezone
        conn = get_conn()
        conn.execute(
            "UPDATE streamer_broadcasts SET ended_at=?, recording_path=? "
            "WHERE id=? AND ended_at IS NULL",
            (datetime.now(timezone.utc).isoformat(), recording or "",
             broadcast_id))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _live_sweeper():
    """Fecha transmissões cujo DJ sumiu (sem chunks por mais de 10 s):
    sem isso o fim da transmissão ficava em branco para sempre."""
    import time as _time
    while True:
        _time.sleep(5)
        now = _time.time()
        with _LIVE_LOCK:
            stale = [(sid, e.pop("broadcast_id", None),
                      e.pop("recording", None))
                     for sid, e in _LIVE.items()
                     if e.get("broadcast_id") and
                     now - e.get("last_seen", 0) > 10]
        for sid, bid, rec in stale:
            # Fecha a gravação já (não espera o sweeper de 15 s):
            # o download fica íntegro assim que a sessão fecha.
            # Fora do _LIVE_LOCK: finalizar o encoder pode levar
            # segundos e não pode travar o live_push.
            rec = _record_close(sid) or rec
            _broadcast_end(sid, bid, rec)


_LIVE_SWEEPER_STARTED = False


def _ensure_live_sweeper():
    global _LIVE_SWEEPER_STARTED
    if not _LIVE_SWEEPER_STARTED:
        with _LIVE_LOCK:
            if not _LIVE_SWEEPER_STARTED:
                threading.Thread(target=_live_sweeper, daemon=True).start()
                _LIVE_SWEEPER_STARTED = True


def disconnect_live(station_id: int) -> bool:
    """Desconecta o DJ ao vivo: limpa o buffer, recusa chunks por 10 s e
    CORTA a conexão do encoder — igual ao disconnect do Icecast, que
    derruba a fonte (o programa tem que conectar de novo para voltar).

    Antes só limpava o buffer: o encoder ficava com o socket aberto e,
    quando o bloqueio de 10 s acabava, os chunks dele registravam um
    novo ao vivo sozinho. Devolve True se havia DJ ao vivo."""
    with _LIVE_LOCK:
        was_live = station_id in _LIVE
        entry = _LIVE.pop(station_id, None)
        _LIVE_BLOCKED_UNTIL[station_id] = time.time() + 10
    if entry:
        _broadcast_end(station_id, entry.get("broadcast_id"),
                       _record_close(station_id)
                       or entry.get("recording"))
    with _LIVE_CONNS_LOCK:
        closers = list(_LIVE_CONNS.pop(station_id, ()))
    for close_fn in closers:
        try:
            close_fn()
        except Exception:
            pass
    return was_live


def live_ended(station_id: int) -> bool:
    """O encoder fechou a conexão (BUTT, WebDJ ou /source): encerra o ao
    vivo NA HORA, sem esperar o prazo do buffer.

    Antes, a entrada _LIVE ficava até o buffer expirar (dj_buffer, 5 s)
    e o _live_stream não devolvia nada nesse tempo: o ouvinte recebia
    6 s de silêncio e o player travava mudo para sempre, só voltando ao
    pausar e despausar (visto 2026-12-09 com BUTT e com WebDJ). Diferente
    do disconnect_live (botão Desconectar), não bloqueia reconexão por
    10 s: o bloqueio aqui é só de 2 s, para os últimos pedaços do encoder
    não ressuscitarem o ao vivo depois de encerrado.
    """
    with _LIVE_LOCK:
        entry = _LIVE.pop(station_id, None)
        _LIVE_BLOCKED_UNTIL[station_id] = time.time() + 2
    if entry:
        _broadcast_end(station_id, entry.get("broadcast_id"),
                       _record_close(station_id)
                       or entry.get("recording"))
    return entry is not None


def live_push(station_id: int, data: bytes, dj_name: str = ""):
    _ensure_live_sweeper()
    with _LIVE_LOCK:
        blocked_until = _LIVE_BLOCKED_UNTIL.get(station_id, 0)
        if time.time() < blocked_until:
            return
        entry = _LIVE.setdefault(
            station_id, {"seq": 0, "chunks": deque(maxlen=400),
                         "last_seen": 0.0, "dj": "", "since": 0.0})
        if time.time() - entry["last_seen"] > _LIVE_STALE_SECONDS:
            entry["since"] = time.time()
            entry["broadcast_id"] = _broadcast_start(station_id, dj_name)
            entry["recording"] = None
            with _REC_LOCK:
                _r = _REC.get(station_id)
                if _r is not None:
                    _r["full"] = False
                    _r["raw_only"] = False
                    _r["checked_at"] = 0.0  # relê record_live já
        entry["seq"] += 1
        entry["chunks"].append((entry["seq"], data))
        entry["last_seen"] = time.time()
        if dj_name:
            entry["dj"] = dj_name
        pend = _LIVE_PENDING_META.pop(station_id, None)
        if pend:
            entry["live_artist"], entry["live_title"] = pend
    with _LIVE_LOCK:
        _bid = (_LIVE.get(station_id) or {}).get("broadcast_id")
    rec_name = _record_live_chunk(station_id, data, session=_bid)
    if rec_name:
        with _LIVE_LOCK:
            entry = _LIVE.get(station_id)
            if entry is not None:
                entry["recording"] = rec_name


# ---------- Gravação do ao vivo ----------
# Quando a estação tem record_live=1, o áudio do DJ é gravado em
# data/stations/<short>/recordings/live-AAAAMMDD-HHMMSS-<rand>.<ext>,
# no formato/bitrate da tela (record_format/record_bitrate), via um
# FFmpeg só da gravação (só existe com DJ ao vivo + gravação ligada;
# alimentado por fila+thread p/ nunca travar o encoder do DJ).
# Antes gravava o stream cru do DJ sempre como ".mp3" (AAC do BUTT
# virava .mp3 que não tocava), ignorava formato/bitrate, nunca
# apagava nada (disco enchia) e o nome com resolução de 1 s colidia
# em sessões seguidas (append no arquivo anterior).
# Cota/rotação: cota do local station_recordings da estação (regra
# do projeto: 1 GB; sem local, 1 GB). Ao abrir e a cada ~5 MB
# gravados, apaga as gravações mais antigas (nunca a atual) até
# caber; se a sessão sozinha atingir a cota, a gravação para (o DJ
# segue no ar) em vez de encher o disco. Guarda extra: disco com
# menos de 512 MB livres para a gravação.
_REC = {}
_REC_LOCK = threading.Lock()
_REC_SWEEPER_STARTED = False
_REC_FORMATS = {  # formato da tela -> (extensão, args do encoder)
    "mp3": (".mp3", ["-compression_level", "2", "-f", "mp3"]),
    "aac": (".aac", ["-aac_coder", "twoloop", "-f", "adts"]),
    "ogg": (".ogg", ["-c:a", "libvorbis", "-f", "ogg"]),
    "opus": (".opus", ["-c:a", "libopus", "-application", "audio", "-vbr", "on", "-f", "opus"]),
}


def _rec_dir(short: str) -> Path:
    return (Path(__file__).resolve().parent.parent / "data" /
            "stations" / short / "recordings")


def _rec_enforce_quota(rec_dir: Path, quota: int, keep: str = ""):
    """Apaga gravações antigas (live-*) até o uso caber na cota.
    Devolve os bytes restantes. Nunca apaga `keep` (a atual)."""
    try:
        files = sorted(
            (f for f in rec_dir.glob("live-*") if f.is_file()),
            key=lambda f: f.stat().st_mtime)
    except Exception:
        return 0
    used = 0
    sizes = {}
    for f in files:
        try:
            sizes[f.name] = f.stat().st_size
            used += sizes[f.name]
        except Exception:
            pass
    for f in files:  # mais antigas primeiro
        if used < quota:
            break
        if f.name == keep:
            continue
        try:
            f.unlink()
            used -= sizes.get(f.name, 0)
        except Exception:
            pass
    return used


def _rec_finalize(rec: dict):
    """Fecha a gravação aberta do rec (FFmpeg ou arquivo cru).
    Chamado FORA do _REC_LOCK (espera o encoder terminar)."""
    q = rec.pop("q", None)
    proc = rec.pop("proc", None)
    raw = rec.pop("f", None)
    name = rec.get("name")
    if q is not None:
        try:
            q.put_nowait(None)
        except Exception:
            pass
    if proc is not None:
        # EOF no stdin e ESPERA o FFmpeg despejar o resto e sair
        # sozinho: matar direto (terminate_and_reap) truncava a
        # gravação em 0 bytes. Só mata se travar >5 s.
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            terminate_and_reap(proc, timeout=2)
    if raw is not None:
        try:
            raw.close()
        except Exception:
            pass
    thread = rec.pop("thread", None)
    if thread is not None:
        thread.join(timeout=2)
    rec["name"] = None
    rec["bytes"] = 0
    return name


def _record_close(station_id: int):
    """Encerra a gravação da estação agora (fim do ao vivo) e
    devolve o nome dela (recordings/live-...), ou None."""
    with _REC_LOCK:
        rec = _REC.get(station_id)
        if not rec or (rec.get("proc") is None and rec.get("f") is None):
            return rec.get("name") if rec else None
        snapshot = dict(rec)
        rec["proc"] = None
        rec["f"] = None
        rec["q"] = None
        rec["thread"] = None
        name = rec.get("name")
        rec["name"] = None
        rec["bytes"] = 0
    _rec_finalize(snapshot)
    return name


def _record_live_chunk(station_id: int, data: bytes, session=None):
    """Grava o chunk do DJ ao vivo. Devolve o nome do arquivo de
    gravação da sessão (ex.: recordings/live-20261209-090000-a1b2.mp3)
    ou None quando a gravação está desligada/cheia."""
    global _REC_SWEEPER_STARTED
    if not _REC_SWEEPER_STARTED:
        with _REC_LOCK:
            if not _REC_SWEEPER_STARTED:
                threading.Thread(target=_record_sweeper,
                                 daemon=True).start()
                _REC_SWEEPER_STARTED = True
    now = time.time()
    to_finalize = None
    with _REC_LOCK:
        rec = _REC.get(station_id)
        if rec is None or now - rec.get("checked_at", 0) > 30:
            row = None
            quota = 1024 ** 3  # 1 GB (regra do projeto)
            try:
                from database import get_conn
                conn = get_conn()
                row = conn.execute(
                    "SELECT short_name, record_live, record_format,"
                    " record_bitrate, recordings_storage_location_id"
                    " FROM stations WHERE id=?",
                    (station_id,)).fetchone()
                if row and row["recordings_storage_location_id"]:
                    loc = conn.execute(
                        "SELECT quota_bytes FROM storage_locations"
                        " WHERE id=?",
                        (row["recordings_storage_location_id"],)
                    ).fetchone()
                    if loc and int(loc[0] or 0) > 0:
                        quota = int(loc[0])
                conn.close()
            except Exception:
                row = None
            if rec is None:
                rec = {"f": None, "proc": None, "q": None,
                       "thread": None, "name": None, "last_write": 0.0,
                       "checked_at": 0.0, "enabled": False, "short": "",
                       "format": "mp3", "bitrate": 128,
                       "quota": quota, "bytes": 0, "dead": False,
                       "full": False}
                _REC[station_id] = rec
            rec["checked_at"] = now
            rec["enabled"] = bool(row and row["record_live"])
            rec["short"] = (row["short_name"] if row else "") or ""
            rec["format"] = ((row["record_format"] if row else "")
                             or "mp3").lower()
            try:
                rec["bitrate"] = min(320, max(
                    16, int(row["record_bitrate"] or 128))) if row else 128
            except Exception:
                rec["bitrate"] = 128
            rec["quota"] = quota
            if not rec["enabled"] and (rec["f"] is not None
                                       or rec["proc"] is not None):
                to_finalize = dict(rec)
                rec["f"] = rec["proc"] = rec["q"] = rec["thread"] = None
                rec["name"] = None
                rec["bytes"] = 0
        if (session is not None and rec.get("session") is not None
                and rec["session"] != session
                and (rec["proc"] is not None or rec["f"] is not None)):
            # DJ reconectou: não emenda a sessão nova no arquivo da
            # anterior (duas transmissões dividiam a mesma gravação).
            to_finalize = dict(rec)
            rec["f"] = rec["proc"] = rec["q"] = rec["thread"] = None
            rec["name"] = None
            rec["bytes"] = 0
            rec["full"] = False
            rec["raw_only"] = False
        if session is not None:
            rec["session"] = session
        if to_finalize is not None:
            pass  # finaliza fora do lock, abaixo
        elif not rec["enabled"] or not rec["short"] or rec["full"]:
            return None
        elif rec["dead"] and (rec["proc"] is not None
                              or rec["f"] is not None):
            # Encoder da gravação morreu: fecha e reabre cru na
            # próxima chamada (não perde a sessão inteira).
            to_finalize = dict(rec)
            rec["f"] = rec["proc"] = rec["q"] = rec["thread"] = None
            rec["name"] = None
            rec["bytes"] = 0
            rec["dead"] = False
            rec["raw_only"] = True
        elif rec["proc"] is None and rec["f"] is None:
            # Abrir sessão nova: cota/rotação antes de escrever.
            rec_dir = _rec_dir(rec["short"])
            try:
                rec_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                return None
            used = _rec_enforce_quota(rec_dir, rec["quota"])
            if used >= rec["quota"]:
                return None  # cheia e nada apagável: não grava
            fmt = rec["format"] if rec["format"] in _REC_FORMATS \
                else "mp3"
            ext, enc_args = _REC_FORMATS[fmt]
            if rec.get("raw_only"):
                ext = ".mp3"
            name = ("live-" + time.strftime("%Y%m%d-%H%M%S") + "-"
                    + uuid.uuid4().hex[:4] + ext)
            dest = rec_dir / name
            opened = False
            if not rec.get("raw_only"):
                try:
                    import queue as _queue
                    proc = register_process(subprocess.Popen(
                        [_ffmpeg_bin(), "-v", "error", "-threads", "1",
                         "-probesize", "32768", "-analyzeduration", "0",
                         "-i", "pipe:0", "-vn",
                         "-threads", "1", "-filter_threads", "1",
                         *enc_args, "-b:a", f"{rec['bitrate']}k",
                         "-y", str(dest)],
                        stdin=subprocess.PIPE))
                    q: "_queue.Queue" = _queue.Queue(maxsize=256)

                    def _writer(q=q, proc=proc, rec=rec):
                        try:
                            while True:
                                chunk = q.get()
                                if chunk is None:
                                    break
                                proc.stdin.write(chunk)
                                proc.stdin.flush()
                        except Exception:
                            rec["dead"] = True
                        finally:
                            try:
                                proc.stdin.close()
                            except Exception:
                                pass

                    thread = threading.Thread(target=_writer,
                                              daemon=True)
                    thread.start()
                    rec["proc"], rec["q"], rec["thread"] = proc, q, thread
                    opened = True
                except Exception:
                    opened = False
            if not opened:
                # Sem FFmpeg: grava o cru do DJ como .mp3 (formato
                # que o WebDJ/BUTT normalmente manda).
                try:
                    if dest.suffix != ".mp3":
                        name = name.rsplit(".", 1)[0] + ".mp3"
                        dest = rec_dir / name
                    rec["f"] = open(dest, "ab")
                    opened = True
                except Exception:
                    return None
            rec["name"] = "recordings/" + name
            rec["bytes"] = 0
            rec["last_check_bytes"] = 0
        if to_finalize is None:
            # Escrever o chunk (nunca bloqueia o DJ: fila cheia =
            # descarta pedaço da gravação, não o ao vivo).
            try:
                if rec["q"] is not None:
                    rec["q"].put_nowait(data)
                elif rec["f"] is not None:
                    rec["f"].write(data)
                    rec["f"].flush()
                rec["bytes"] += len(data)
                rec["last_write"] = now
            except Exception:
                rec["dead"] = True
                return rec["name"]
            # Cota durante a sessão: a cada ~5 MB, roda a rotação;
            # sessão sozinha na cota ou disco quase cheio = para de
            # gravar (DJ segue no ar).
            if rec["bytes"] - rec.get("last_check_bytes", 0) >= 5_000_000:
                rec["last_check_bytes"] = rec["bytes"]
                rec_dir = _rec_dir(rec["short"])
                keep = (rec["name"] or "").split("/")[-1]
                used = _rec_enforce_quota(rec_dir, rec["quota"],
                                          keep=keep)
                free = 1 << 62
                try:
                    import shutil
                    free = shutil.disk_usage(rec_dir).free
                except Exception:
                    pass
                if used >= rec["quota"] or free < 512 * 1024 ** 2:
                    rec["full"] = True
                    to_finalize = dict(rec)
                    name = rec["name"]
                    rec["f"] = rec["proc"] = rec["q"] = None
                    rec["thread"] = None
                    rec["name"] = None
                    rec["bytes"] = 0
                    _REC_LOCK.release()
                    try:
                        _rec_finalize(to_finalize)
                    finally:
                        _REC_LOCK.acquire()
                    return name
            return rec["name"]
    if to_finalize is not None:
        _rec_finalize(to_finalize)
    return None


def _record_sweeper():
    """Fecha arquivos de gravação sem áudio novo por mais de 15 s
    (rede de segurança; o fim normal fecha na hora via
    _record_close no disconnect/live_ended)."""
    while True:
        time.sleep(5)
        now = time.time()
        stale = []
        with _REC_LOCK:
            for sid, rec in list(_REC.items()):
                if (rec.get("f") is not None
                        or rec.get("proc") is not None) and \
                        now - rec.get("last_write", 0) > 15:
                    stale.append(sid)
        for sid in stale:
            _record_close(sid)

def live_is_fresh(station_id: int) -> bool:
    entry = _LIVE.get(station_id)
    return bool(entry and time.time() - entry["last_seen"]
                < _dj_buffer_seconds(station_id))


def live_dj_name(station_id: int) -> str:
    entry = _LIVE.get(station_id)
    return (entry or {}).get("dj", "")


def _live_chunks_since(station_id: int, last_seq: int):
    entry = _LIVE.get(station_id)
    if not entry:
        return [], last_seq
    out = [c for (s, c) in entry["chunks"] if s > last_seq]
    return out, entry["seq"]


def _live_stream(station_id: int):
    """Transmite o áudio ao vivo do DJ até ele parar (5 s sem áudio novo).

    O No Ar já vem do get_now_playing (que mostra "Ao vivo" enquanto o
    DJ está conectado): escrever "Ao vivo" na tabela aqui deixava o
    painel preso no ao vivo depois do DJ sair, até a próxima música.
    """
    # O DJ envia MP3; decodifica pra PCM interno (o encoder único da
    # estação codifica pro mount). Processo só existe durante o ao vivo.
    proc = register_process(subprocess.Popen(
        [_ffmpeg_bin(), "-v", "error", "-threads", "1",
         "-f", "mp3", "-i", "pipe:0"] + _PCM_OUT,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE))
    stop = threading.Event()

    def _feed():
        last_seq = 0
        try:
            while not stop.is_set():
                chunks, last_seq = _live_chunks_since(station_id, last_seq)
                for c in chunks:
                    proc.stdin.write(c)
                if chunks:
                    proc.stdin.flush()
                if not live_is_fresh(station_id) and not chunks:
                    break
                if not chunks:
                    time.sleep(0.2)
        except Exception:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    threading.Thread(target=_feed, daemon=True).start()
    try:
        while True:
            chunk = proc.stdout.read(32768)
            if not chunk:
                break
            yield chunk
    finally:
        stop.set()
        terminate_and_reap(proc)


def _silence_stream(seconds: int = 10):
    # Silêncio em PCM é só zero: nenhum ffmpeg pra isso, ritmo manual.
    total = int(seconds * _PCM_BPS)
    sent = 0
    start = time.monotonic()
    zeros = b"\x00" * 32768
    while sent < total:
        chunk = zeros[:min(len(zeros), total - sent)]
        yield chunk
        sent += len(chunk)
        ahead = sent / _PCM_BPS - (time.monotonic() - start)
        if ahead > 0.2:
            time.sleep(min(ahead - 0.2, 0.5))


def _radio_stream_raw(station_id: int):
    """Gerador infinito do áudio da rádio (PCM interno s16le 44,1k).

    Com crossfade configurado (> 0 s), o fim de cada música é sobreposto
    ao começo da próxima (acrossfade do FFmpeg, como o Liquidsoap do
    AzuraCast); a próxima música entra no now playing no instante em
    que começa a soar. Sem crossfade, toca uma música atrás da outra.
    Quando um DJ está ao vivo (WebDJ), o áudio dele assume no lugar do
    AutoDJ — até no meio de uma música — e o AutoDJ volta quando ele sai.
    """
    conn = get_conn()
    row = conn.execute(
        "SELECT crossfade, autodj_crossfade_method, autodj_manual"
        " FROM stations WHERE id=?", (station_id,)
    ).fetchone()
    conn.close()
    cfg = _autodj_cfg(station_id)
    crossfade = float(cfg.get("crossfade_seconds") or 0)
    xf_method = (row["autodj_crossfade_method"] or "smart") if row else "smart"
    manual_mode = bool(row and row["autodj_manual"])
    cur = _maybe_time_announcement(station_id) or pick_next_song(station_id, consume=True)
    cur_offset = 0.0
    np_set = False
    was_live = False
    fail_streak = 0

    def _counted(gen, state, on_first=None):
        # Conta os bytes de áudio entregues e avisa no 1º chunk: o
        # histórico/No Ar só registra quando o áudio sai de verdade.
        while True:
            try:
                chunk = next(gen)
            except StopIteration as e:
                return e.value
            if state["bytes"] == 0 and on_first:
                on_first()
            state["bytes"] += len(chunk)
            yield chunk

    while True:
        # A próxima publicada vale só durante o par atual: limpa no
        # começo de cada volta e o loop publica a nova ao sortear.
        _NEXT_SONG.pop(station_id, None)
        # Estação parada/excluída no meio da transmissão: o gerador
        # termina aqui (o Broadcaster limpa os processos no finally).
        if stop_requested(station_id):
            return
        # Pular música: o interrupt lá embaixo já interrompeu a música
        # atual e o loop avançou para a próxima — aqui só consome o
        # pedido, sem pular de novo.
        if skip_requested(station_id):
            clear_skip(station_id)
        # Mantém a fila pré-preenchida: o que o painel mostra em
        # "Tocando a seguir" / "Fila de Músicas" é o que vai tocar.
        try:
            ensure_queue(station_id)
        except Exception:
            pass
        is_live = live_is_fresh(station_id)
        was_live = is_live
        if is_live:
            yield from _live_stream(station_id)
            continue
        if not cur:
            # Sem nada pra tocar (ex.: relay agendado fora da janela e
            # nenhum conteúdo local): silêncio, e o No Ar não fica com
            # o título velho do relay como se ainda estivesse tocando.
            try:
                _c = get_conn()
                _c.execute(
                    "UPDATE now_playing SET media_id=NULL, title='',"
                    " artist='', duration=0, playlist_id=NULL"
                    " WHERE station_id=? AND title<>''", (station_id,))
                _c.commit()
                _c.close()
            except Exception:
                pass
            for _ in range(5):
                if live_is_fresh(station_id):
                    break
                try:
                    yield from _silence_stream(2)
                except (FileNotFoundError, OSError):
                    # ffmpeg não instalado: espera e tenta de novo, sem
                    # matar a transmissão (o now playing segue atualizado).
                    time.sleep(5)
            cur = _maybe_time_announcement(station_id) or pick_next_song(station_id, consume=True)
            cur_offset = 0.0
            np_set = False
            continue
        if cur.get("is_remote"):
            # Playlist de URL remota: toca o stream de outra rádio.
            url = _resolve_remote_url(cur)
            if not url:
                fail_streak += 1
                if fail_streak >= 3:
                    yield from _silence_stream(5)
                cur = _maybe_time_announcement(station_id) or pick_next_song(station_id, consume=True)
                cur_offset = 0.0
                np_set = False
                continue
            if not np_set:
                set_now_playing(station_id, cur)
                np_set = True
            # Relay: enquanto este trecho toca, um poller em segundo plano
            # busca o "tocando agora" da rádio de origem (API/Icecast/
            # Shoutcast/metadados ICY do próprio stream) e atualiza o
            # No Ar com a música de lá — antes ficava só o nome da
            # playlist ("Transmissão remota").
            from remote_meta import start_remote_poller
            stop_relay = start_remote_poller(
                station_id, url, playlist_id=cur.get("playlist_id"),
                label=cur.get("playlist_name") or "")
            n_chunks = 0
            try:
                n_chunks = yield from _ffmpeg_remote(url, float(cur.get("duration") or 1800),
                                        buffer=cur.get("remote_buffer", 10),
                                          interrupt=lambda: (
                                              stop_requested(station_id)
                                              or skip_requested(station_id)
                                              or live_is_fresh(station_id)
                                              or _interrupt_due(
                                                  station_id, cur.get("playlist_id"),
                                                  now_local(station_id))))
            except (FileNotFoundError, OSError):
                time.sleep(5)
            finally:
                try:
                    stop_relay()
                except Exception:
                    pass
            if n_chunks < 0:
                # Origem morta, mas o _ffmpeg_remote já emitiu o
                # silêncio da espera: só registra, sem somar os ~16 s
                # extras (silêncio dobrado na troca de janela).
                from database import log_station_event
                key = (station_id, url)
                if time.time() - _RELAY_ERR_LOGGED.get(key, 0.0) > 300:
                    _RELAY_ERR_LOGGED[key] = time.time()
                    try:
                        log_station_event(station_id, "error",
                                          "Relay fora do ar: " + url)
                    except Exception:
                        pass
            elif not n_chunks:
                # Relay fora do ar (origem não responde / URL errada): sem
                # isso o trecho falhava na hora e o AutoDJ girava pegando o
                # mesmo relay de novo, várias vezes por segundo. Agora toca
                # silêncio por ~16 s antes de tentar de novo (o stream segue
                # vivo p/ quem está ouvindo) e registra o erro no log — no
                # máximo 1 vez a cada 5 min p/ não encher o log.
                from database import log_station_event
                key = (station_id, url)
                last = _RELAY_ERR_LOGGED.get(key, 0.0)
                if time.time() - last > 300:
                    _RELAY_ERR_LOGGED[key] = time.time()
                    try:
                        log_station_event(station_id, "error",
                                          "Relay fora do ar: " + url)
                    except Exception:
                        pass
                for _ in range(8):
                    if stop_requested(station_id) or live_is_fresh(station_id):
                        break
                    try:
                        yield from _silence_stream(2)
                    except (FileNotFoundError, OSError):
                        time.sleep(2)
            cur = _maybe_time_announcement(station_id) or pick_next_song(station_id, consume=True)
            cur_offset = 0.0
            np_set = False
            continue
        path = Path(cur["path"])
        if not path.exists():
            # Sem histórico e sem varredura: a peça sai da rotação
            # por 10 min e falhas seguidas ganham ritmo de silêncio.
            _mark_failed(station_id, cur.get("id"))
            fail_streak += 1
            if fail_streak >= 3:
                yield from _silence_stream(5)
            cur = _maybe_time_announcement(station_id) or pick_next_song(station_id, consume=True)
            cur_offset = 0.0
            np_set = False
            continue
        # A próxima é só espreitada (consume=False): ela continua na fila
        # até começar a tocar, para a fila e o "A Seguir" baterem.
        nxt = pick_next_song(station_id, consume=False)
        # Publica a próxima de verdade para o "A Seguir" do painel.
        _NEXT_SONG[station_id] = nxt
        # Transição seca, sem crossfade (decisão do projeto), mas SEM
        # cortar o fluxo: usa o par contínuo com um fade mínimo de
        # 0,1 s, inaudível como sobreposição. Tocar uma música por
        # processo (corte entre processos a cada música/vinheta)
        # engasgava o normalizador e a entrega ao ouvinte travava
        # depois da rajada inicial; o fluxo contínuo entrega sem parar.
        _XF = 0.1
        if nxt and not nxt.get("is_remote") and Path(nxt["path"]).exists() \
                and float(cur.get("duration") or 0) > 1 \
                and float(nxt.get("duration") or 0) > 1:
            # Duração restante da música atual: a duração efetiva é o
            # tamanho da janela a partir do cue_in; só desconta o que já
            # passou do cue_in quando a música retoma no meio.
            cur_dur = float(cur["duration"] or 0) - max(
                0.0, cur_offset - float(cur.get("cue_in") or 0))
            state = {"fired": False}

            def _fire(nxt=nxt, state=state):
                if not state["fired"]:
                    state["fired"] = True
                    set_now_playing(station_id, nxt)

            audio_state = {"bytes": 0}

            def _np_first(cur=cur):
                if not np_set:
                    set_now_playing(station_id, cur)

            try:
                xf = _XF
                interrupted = yield from _counted(_ffmpeg_pair(path, cur_offset, Path(nxt["path"]),
                                        xf, cur_dur, _fire,
                                        interrupt=lambda: (
                                            stop_requested(station_id)
                                            or skip_requested(station_id)
                                            or live_is_fresh(station_id)
                                            or _interrupt_due(
                                                station_id, cur.get("playlist_id"),
                                                now_local(station_id))),
                                        cur=cur, nxt=nxt),
                                        audio_state, _np_first)
            except (FileNotFoundError, OSError):
                time.sleep(5)
                continue
            if audio_state["bytes"] > 0:
                fail_streak = 0
                np_set = True
            elif not interrupted:
                _mark_failed(station_id, cur.get("id"))
                fail_streak += 1
                if fail_streak >= 3:
                    yield from _silence_stream(5)
            if interrupted and not state["fired"]:
                # Interrompido (reset urgente/skip/DJ): NÃO avança pra
                # próxima pré-preenchida — sorteia de novo já, pra
                # playlist agendada entrar na hora.
                cur = _maybe_time_announcement(station_id) or \
                    pick_next_song(station_id, consume=True)
                cur_offset, np_set = 0.0, False
                continue
            # A próxima virou a atual: agora sim sai da fila.
            _consume_queue_item(station_id, nxt)
            cur, cur_offset = nxt, (_XF if state["fired"] else 0.0)
            np_set = state["fired"]
        else:
            audio_state = {"bytes": 0}

            def _np_first(cur=cur):
                if not np_set:
                    set_now_playing(station_id, cur)

            try:
                interrupted = yield from _counted(_ffmpeg_stream(path, offset=cur_offset,
                                          interrupt=lambda: (
                                              stop_requested(station_id)
                                              or skip_requested(station_id)
                                              or live_is_fresh(station_id)
                                              or _interrupt_due(
                                                  station_id, cur.get("playlist_id"),
                                                  now_local(station_id))),
                                          media=cur),
                                          audio_state, _np_first)
            except (FileNotFoundError, OSError):
                time.sleep(5)
                continue
            if audio_state["bytes"] > 0:
                fail_streak = 0
                np_set = True
            elif not interrupted:
                _mark_failed(station_id, cur.get("id"))
                fail_streak += 1
                if fail_streak >= 3:
                    yield from _silence_stream(5)
            if interrupted:
                cur = _maybe_time_announcement(station_id) or \
                    pick_next_song(station_id, consume=True)
                cur_offset, np_set = 0.0, False
                continue
            # A próxima virou a atual: agora sim sai da fila.
            _consume_queue_item(station_id, nxt)
            cur, cur_offset = nxt, 0.0
            np_set = False


def radio_stream(station_id: int):
    """Ritmo global de tempo real sobre o gerador bruto.

    Cada par/música tinha folga própria de ~1 s e o relógio
    reiniciava a cada peça: a entrega ficava 1 s mais rápida por
    música, as filas internas enchiam e pedaços eram descartados
    — vinheta/Hora Certa curta saía cortada no ouvinte (Troço FM
    2026-12-20). Aqui o total de bytes PCM é paced contra um
    relógio único, com folga máxima de 0,5 s."""
    start = time.monotonic()
    sent = 0
    for chunk in _radio_stream_raw(station_id):
        sent += len(chunk)
        ahead = sent / _PCM_BPS - (time.monotonic() - start)
        if ahead > 0.5:
            time.sleep(min(ahead - 0.5, 0.6))
        elif ahead < -5.0:
            # Atraso grande (ao vivo, restart): reancora o relógio.
            start = time.monotonic()
            sent = 0
        yield chunk
