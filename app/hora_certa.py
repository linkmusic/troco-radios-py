"""Hora certa falada no áudio (estilo ZaraRadio).

Uma playlist marcada como "hora certa" (``is_time_announcement=1``)
anuncia a hora falada entre as músicas. Os arquivos de voz ficam na
mídia da estação, na pasta "Hora Certa", para a pessoa escolher os
arquivos ou subir a voz dela. O formato da frase é escolhido no painel
(Completo, Curto, ZaraRadio ou Personalizado):

- Completo: "Agora são 14 horas e 30 minutos" — números ``0`` a ``59``
  e as palavras ``agora-sao``, ``hora``, ``horas``, ``minuto``,
  ``minutos`` e ``e`` (``agora-sao`` e ``e`` são opcionais);
- Curto: "14 e 30" — só os números e o "e";
- ZaraRadio: arquivos ``HRSxx``/``MINxx`` como no ZaraRadio — a hora
  em ponto usa ``HRSxx_O`` ("São 14 horas em ponto"), senão ``HRSxx``
  + ``MINxx`` ("São 14 horas" + "e 30 minutos"). Quem já tem os
  arquivos do ZaraRadio é só subir na playlist com esses nomes;
- Personalizado: a pessoa escreve o modelo, ex.: "Agora são {H} {hora}
  e {M} {minuto}" ({H} hora, {M} minuto, {hora}, {minuto}, {e}).

O AutoDJ monta o anúncio na hora de tocar (a hora é sempre a atual,
não a da hora em que a fila foi montada) e grava um único arquivo
``hora-certa.mp3`` na mídia, com a linha "Hora certa" no histórico.
O tipo da playlist define quando anuncia: ``once_per_hour`` (minuto
0 = no começo de cada hora) ou ``once_per_x_minutes`` (a cada 30 ou
15 minutos, por exemplo).

A voz padrão é gerada no servidor com o espeak-ng (``apt install
espeak-ng``); sem ele, o botão "Gerar voz padrão" avisa e a pessoa
envia os próprios arquivos pela Mídia.
"""

import re
import shutil
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from database import get_conn
from timeutil import now_local

# Títulos (normalizados) das partes de voz.
WORD_TITLES = ("agora-sao", "hora", "horas", "minuto", "minutos", "e")
NUMBER_TITLES = tuple(str(n) for n in range(60))
# Texto falado de cada parte de palavra (números falam o próprio dígito).
WORD_SPEECH = {
    "agora-sao": "Agora são",
    # Palavras literais comuns do modelo personalizado: a normalização
    # tira o acento da chave ("são" -> "sao"), mas o texto falado e a
    # frase do histórico precisam do acento de volta.
    "agora": "Agora",
    "sao": "são",
    "hora": "hora",
    "horas": "horas",
    "minuto": "minuto",
    "minutos": "minutos",
    "e": "e",
}

# Formatos prontos da hora falada. Um formato é uma lista de fichas:
# "{H}" número da hora, "{M}" número do minuto, "{hora}"/"{minuto}" a
# palavra no singular/plural certo, "{e}" a palavra "e", e qualquer
# palavra vira uma parte de voz com esse título.
TIME_FORMATS = {
    "completo": {
        "label": "Completo",
        "example": "Agora são 14 horas e 30 minutos",
        "tokens": ["agora-sao", "{H}", "{hora}", "{e}", "{M}", "{minuto}"],
    },
    "curto": {
        "label": "Curto",
        "example": "14 e 30",
        "tokens": ["{H}", "{e}", "{M}"],
    },
    "zararadio": {
        "label": "ZaraRadio (arquivos HRSxx/MINxx)",
        "example": "HRS14 + MIN30 — São 14 horas e 30 minutos",
        "tokens": None,
    },
    "custom": {
        "label": "Personalizado",
        "example": "O seu formato",
        "tokens": None,
    },
}
_PLACEHOLDERS = ("{H}", "{M}", "{hora}", "{minuto}", "{e}")


def _zara_speech(title: str) -> str:
    """Texto falado de uma parte HRSxx/MINxx do ZaraRadio: HRS18 diz
    "são dezoito horas", MIN53 diz "e 53 minutos", HRS18_O diz "são
    dezoito horas em ponto"."""
    if title.startswith("hrs") and title.endswith("-o"):
        h = int(title[3:-2])
        return "É 1 hora em ponto" if h == 1 else "São %d horas em ponto" % h
    if title.startswith("hrs"):
        h = int(title[3:])
        return "É 1 hora" if h == 1 else "São %d horas" % h
    if title.startswith("min"):
        m = int(title[3:])
        return "e 1 minuto" if m == 1 else "e %d minutos" % m
    return title


def _part_speech(title: str) -> str:
    """Texto falado de uma parte de voz (para gerar a voz padrão)."""
    if title.isdigit():
        return title
    if title in WORD_SPEECH:
        return WORD_SPEECH[title]
    if title.startswith("hrs") or title.startswith("min"):
        return _zara_speech(title)
    return title.replace("-", " ")


def parse_custom_template(template: str) -> list:
    """Modelo personalizado -> fichas. Ex.: "Agora são {H} horas e {M}
    minutos". Fichas válidas: {H}, {M}, {hora}, {minuto}, {e} e palavras
    (viram partes de voz com esse título)."""
    tokens = []
    for raw in (template or "").split():
        if raw.startswith("{") and raw.endswith("}"):
            if raw not in _PLACEHOLDERS:
                raise ValueError(
                    "Ficha desconhecida: %s (use {H}, {M}, {hora}, {minuto} ou {e})" % raw)
            tokens.append(raw)
        else:
            tokens.append(normalize_part_title(raw))
    if not tokens:
        raise ValueError(
            "Escreva o formato (ex.: Agora são {H} {hora} e {M} {minuto})")
    return tokens


def format_needed(fmt: str, custom: str = "") -> list:
    """Todas as partes de voz do formato (para o status e a geração)."""
    if fmt == "zararadio":
        return (["hrs%02d" % h for h in range(24)]
                + ["hrs%02d-o" % h for h in range(24)]
                + ["min%02d" % m for m in range(60)])
    if fmt == "curto":
        return list(NUMBER_TITLES) + ["e"]
    if fmt == "custom":
        tokens = parse_custom_template(custom)
        needed = []
        if "{H}" in tokens or "{M}" in tokens:
            needed += list(NUMBER_TITLES)
        if "{hora}" in tokens:
            needed += ["hora", "horas"]
        if "{minuto}" in tokens:
            needed += ["minuto", "minutos"]
        for t in tokens:
            if t not in _PLACEHOLDERS:
                needed.append(t)
        return needed
    return list(NUMBER_TITLES) + list(WORD_TITLES)


def format_order(fmt: str, custom: str, hour: int, minute: int, parts: dict):
    """Fichas do anúncio para esta hora. Devolve (ordem, frase, faltando):
    ordem = títulos das partes na sequência; frase = o que vai para o
    histórico; faltando = partes obrigatórias ausentes."""
    if fmt == "zararadio":
        if minute == 0:
            point = "É 1 hora em ponto" if hour == 1 else "São %d horas em ponto" % hour
            if "hrs%02d-o" % hour in parts:
                return (["hrs%02d-o" % hour], point, [])
            if "hrs%02d" % hour in parts:
                return (["hrs%02d" % hour], point, [])
            return ([], "", ["hrs%02d-o" % hour])
        missing = [t for t in ("hrs%02d" % hour, "min%02d" % minute)
                   if t not in parts]
        if missing:
            return ([], "", missing)
        phrase = ("É 1 hora e %d minutos" % minute if hour == 1
                  else "São %d horas e %d minutos" % (hour, minute))
        return (["hrs%02d" % hour, "min%02d" % minute], phrase, [])
    if fmt == "custom":
        tokens = parse_custom_template(custom)
        order, phrase_bits, missing = [], [], []
        for t in tokens:
            if t == "{H}":
                key = str(hour)
            elif t == "{M}":
                key = str(minute)
            elif t == "{hora}":
                key = "hora" if hour == 1 else "horas"
            elif t == "{minuto}":
                key = "minuto" if minute == 1 else "minutos"
            elif t == "{e}":
                # O "e" é opcional, como no formato completo.
                if "e" in parts:
                    order.append("e")
                    phrase_bits.append("e")
                continue
            else:
                key = t
            if key not in parts:
                missing.append(key)
                continue
            order.append(key)
            phrase_bits.append(key if key.isdigit() else _part_speech(key))
        if missing:
            return ([], "", missing)
        phrase = " ".join(phrase_bits)
        # Frase com letra maiúscula no começo ("agora são..." -> "Agora são...").
        if phrase:
            phrase = phrase[0].upper() + phrase[1:]
        return (order, phrase, [])
    # Completo e curto. O curto é só números + "e" ("14 e 30"): não leva
    # "horas"/"minutos", que nem existem no conjunto de partes do curto.
    order = []
    if fmt == "completo" and "agora-sao" in parts:
        order.append("agora-sao")
    order.append(str(hour))
    if fmt == "completo":
        order.append("hora" if hour == 1 else "horas")
    if minute > 0:
        if "e" in parts:
            order.append("e")
        order.append(str(minute))
        if fmt == "completo":
            order.append("minuto" if minute == 1 else "minutos")
    missing = [t for t in order if t not in parts]
    if missing:
        return ([], "", missing)
    if fmt == "completo":
        phrase = "Agora são %d %s" % (hour, "hora" if hour == 1 else "horas")
        if minute > 0:
            phrase += " e %d %s" % (minute, "minuto" if minute == 1 else "minutos")
    else:
        phrase = "%d" % hour
        if minute > 0:
            phrase += " e %d" % minute
    return (order, phrase, [])

# Aviso de parte faltando, no máximo 1x por hora por estação.
_LAST_WARN = {}


def normalize_part_title(title: str) -> str:
    """Título da mídia -> chave de parte ("14", "agora-sao", ...)."""
    text = unicodedata.normalize("NFKD", str(title or ""))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = text.lower().strip().replace("_", "-").replace(" ", "-")
    return re.sub(r"-+", "-", text)


def hora_certa_folder(short_name: str) -> Path:
    from autodj import media_dir

    folder = media_dir(short_name) / "Hora Certa"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def find_hora_certa_playlist(conn, station_id: int):
    """Playlist de hora certa ativa da estação, ou None."""
    row = conn.execute(
        "SELECT * FROM playlists WHERE station_id=? AND is_enabled=1"
        " AND is_time_announcement=1 ORDER BY id LIMIT 1",
        (station_id,),
    ).fetchone()
    return dict(row) if row else None


def ensure_hora_certa_playlist(station_id: int) -> dict:
    """Cria a playlist "Hora Certa" (1x por hora, minuto 0) se não existir."""
    conn = get_conn()
    try:
        # Vale qualquer playlist de hora certa (mesmo desativada): sem
        # isso, criar de novo duplicava a playlist quando ela estava off.
        row = conn.execute(
            "SELECT * FROM playlists WHERE station_id=?"
            " AND is_time_announcement=1 ORDER BY id LIMIT 1",
            (station_id,),
        ).fetchone()
        if row:
            return dict(row)
        cur = conn.execute(
            "INSERT INTO playlists (station_id, name, type, weight,"
            " trigger_value, is_enabled, include_in_requests,"
            " avoid_duplicates, play_order, is_time_announcement,"
            " play_per_hour_minute, source)"
            " VALUES (?,?, 'once_per_hour', 3, 0, 1, 0, 1, 'random', 1,"
            " 0, 'songs')",
            (station_id, "Hora Certa"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM playlists WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def get_parts(conn, playlist_id: int) -> dict:
    """Mídias da playlist por título normalizado (só com arquivo).

    Vale o título da mídia OU o nome do arquivo: quem sobe a própria
    voz no formato ZaraRadio (HRS14.mp3, MIN30.mp3, HRS14_O.mp3) não
    precisa acertar a tag de título — o nome do arquivo já casa.
    """
    rows = conn.execute(
        "SELECT m.* FROM media m JOIN playlist_media pm ON pm.media_id = m.id"
        " WHERE pm.playlist_id=? ORDER BY pm.position, m.id",
        (playlist_id,),
    ).fetchall()
    parts = {}
    for row in rows:
        media = dict(row)
        from autodj import resolve_media_path
        if resolve_media_path(media, conn) is None:
            continue
        keys = []
        for raw in (media.get("title") or "", media.get("filename") or ""):
            key = normalize_part_title(raw)
            key = re.sub(r"\.(mp3|wav|ogg|m4a|flac|aac)$", "", key)
            if key and key not in keys:
                keys.append(key)
        for key in keys:
            if key not in parts:
                parts[key] = media
    return parts


def _warn_missing(station_id: int, missing):
    key = (station_id, tuple(sorted(missing)))
    now = datetime.now().timestamp()
    if now - _LAST_WARN.get(key, 0) < 3600:
        return
    _LAST_WARN[key] = now
    try:
        from database import log_station_event

        log_station_event(
            station_id, "warning",
            "Hora certa sem voz: faltam " + ", ".join(missing) +
            " na playlist Hora Certa (Mídia > pasta Hora Certa).",
        )
    except Exception:
        pass


def _announcement_media_row(conn, station_id: int, short_name: str):
    """Linha de mídia do anúncio ("Hora certa"), criada se não existir."""
    from autodj import media_dir

    row = conn.execute(
        "SELECT * FROM media WHERE station_id=? AND filename=?",
        (station_id, "hora-certa.mp3"),
    ).fetchone()
    if row:
        return dict(row)
    path = str(media_dir(short_name) / "hora-certa.mp3")
    cur = conn.execute(
        "INSERT INTO media (station_id, path, filename, title, artist,"
        " album, duration, size) VALUES (?,?,?, 'Hora certa', '', '', 0, 0)",
        (station_id, path, "hora-certa.mp3"),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM media WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def compose_hora_certa(station_id: int, now: datetime = None):
    """Monta o anúncio da hora atual. Retorna a música ou None.

    None = sem playlist de hora certa, fora do horário, modo manual ou
    faltando parte de voz. O arquivo é renderizado na hora (ffmpeg
    concat) para a hora falada ser a exata do momento em que toca.
    """
    from autodj import _ffmpeg_bin, _playlist_due, _playlist_has_music, media_dir

    conn = get_conn()
    try:
        station = conn.execute(
            "SELECT * FROM stations WHERE id=?", (station_id,)
        ).fetchone()
        if not station:
            return None
        station = dict(station)
        if station.get("autodj_manual"):
            return None
        playlist = find_hora_certa_playlist(conn, station_id)
        if not playlist:
            return None
        moment = now or now_local(station_id)
        if not _playlist_due(conn, playlist, station_id, moment, None, immediate=True):
            return None
        if not _playlist_has_music(conn, playlist):
            return None
        parts = get_parts(conn, playlist["id"])
        hour, minute = moment.hour, moment.minute
        fmt = (playlist.get("time_format") or "completo")
        if fmt not in TIME_FORMATS:
            fmt = "completo"
        try:
            order, phrase, missing = format_order(
                fmt, playlist.get("time_custom") or "", hour, minute, parts)
        except ValueError:
            return None
        if missing:
            _warn_missing(station_id, missing)
            return None
        # Renderiza o anúncio (concatena as partes) num arquivo só.
        folder = media_dir(station["short_name"])
        out_path = folder / "hora-certa.mp3"
        list_path = folder / "hora-certa.txt"
        lines = []
        for title in order:
            path = str(parts[title]["path"]).replace("'", "'\\''")
            lines.append("file '%s'" % path)
        list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp_path = folder / "hora-certa.tmp.mp3"
        cmd = [_ffmpeg_bin(), "-v", "error", "-threads", "1", "-f", "concat", "-safe", "0",
               "-i", str(list_path), "-c:a", "libmp3lame", "-b:a", "128k",
               "-y", str(tmp_path)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0 or not tmp_path.exists():
            return None
        tmp_path.replace(out_path)
        try:
            list_path.unlink()
        except OSError:
            pass
        # Duração real do arquivo gerado: a soma das partes no banco
        # pode estar errada (ex.: 10s gravado, 16s real) e o AutoDJ
        # cortava o anúncio no meio.
        from autodj import probe_media

        meta = probe_media(out_path)
        duration = float(meta.get("duration") or 0)
        if duration <= 0:
            duration = sum(float(parts[t].get("duration") or 0) for t in order)
        row = _announcement_media_row(conn, station_id, station["short_name"])
        conn.execute(
            "UPDATE media SET path=?, duration=?, size=?, artist=? WHERE id=?",
            (str(out_path), duration, out_path.stat().st_size, phrase, row["id"]),
        )
        conn.commit()
        song = dict(conn.execute(
            "SELECT * FROM media WHERE id=?", (row["id"],)).fetchone())
        song["title"] = "Hora certa"
        song["artist"] = phrase
        song["duration"] = duration
        song["playlist_id"] = playlist["id"]
        song["playlist_name"] = playlist["name"]
        song["is_time_announcement"] = True
        return song
    except Exception:
        # Sem traceback, uma falha aqui some em silêncio (o AutoDJ só
        # segue para a próxima música). Loga no servidor p/ depurar.
        import traceback

        traceback.print_exc()
        return None
    finally:
        conn.close()


def _formats_info() -> list:
    """Formatos prontos para o painel (chave, nome e exemplo)."""
    return [{"key": k, "label": v["label"], "example": v["example"]}
            for k, v in TIME_FORMATS.items()]


def hora_certa_status(station_id: int) -> dict:
    """Estado da hora certa para o painel: playlist, formato, partes, voz."""
    conn = get_conn()
    try:
        playlist = find_hora_certa_playlist(conn, station_id)
        if not playlist:
            return {"has_playlist": False,
                    "engine": bool(shutil.which("espeak-ng")),
                    "central_voices": list_central_voices(),
                    "formats": _formats_info()}
        fmt = playlist.get("time_format") or "completo"
        if fmt not in TIME_FORMATS:
            fmt = "completo"
        try:
            needed = format_needed(fmt, playlist.get("time_custom") or "")
        except ValueError:
            needed = format_needed("completo")
        parts = get_parts(conn, playlist["id"])
        found = sorted(set(parts) & set(needed))
        missing = [t for t in needed if t not in parts]
        return {
            "has_playlist": True,
            "playlist": playlist,
            "engine": bool(shutil.which("espeak-ng")),
            "time_format": fmt,
            "time_custom": playlist.get("time_custom") or "",
            "formats": _formats_info(),
            "central_voices": list_central_voices(),
            "parts_found": len(found),
            "parts_total": len(needed),
            "missing": missing,
        }
    finally:
        conn.close()


def _render_one(args):
    """Gera um arquivo de voz (espeak-ng -> wav -> mp3). Roda em thread."""
    from autodj import _ffmpeg_bin, probe_media

    title, text, out_path = args
    tmp_wav = str(out_path) + ".wav"
    try:
        r1 = subprocess.run(
            ["espeak-ng", "-v", "pt-br", "-s", "150", "-w", tmp_wav, text],
            capture_output=True, text=True, timeout=30)
        if r1.returncode != 0:
            return (title, None, "espeak-ng falhou")
        r2 = subprocess.run(
            [_ffmpeg_bin(), "-v", "error", "-threads", "1", "-i", tmp_wav,
             "-c:a", "libmp3lame", "-b:a", "128k", "-y", str(out_path)],
            capture_output=True, text=True, timeout=30)
        if r2.returncode != 0 or not out_path.exists():
            return (title, None, "ffmpeg falhou")
        meta = probe_media(out_path)
        return (title, float(meta.get("duration") or 0), "")
    except Exception as exc:  # noqa: BLE001 - devolve o erro por arquivo
        return (title, None, str(exc))
    finally:
        try:
            Path(tmp_wav).unlink()
        except OSError:
            pass


def generate_voice(station_id: int) -> dict:
    """Gera a voz padrão do formato atual na pasta Hora Certa.

    Só gera o que falta: arquivos que a pessoa já subiu (ou escolheu)
    não são tocados. Retorna o que foi criado e o que já existia.
    """
    if not shutil.which("espeak-ng"):
        raise RuntimeError(
            "espeak-ng não instalado neste servidor (sudo apt install"
            " espeak-ng). Enquanto isso, envie os arquivos de voz pela"
            " Mídia, na pasta Hora Certa.")
    conn = get_conn()
    try:
        station = conn.execute(
            "SELECT * FROM stations WHERE id=?", (station_id,)
        ).fetchone()
        if not station:
            raise ValueError("Estação não encontrada")
        station = dict(station)
        playlist = ensure_hora_certa_playlist(station_id)
        fmt = playlist.get("time_format") or "completo"
        if fmt not in TIME_FORMATS:
            fmt = "completo"
        try:
            needed = format_needed(fmt, playlist.get("time_custom") or "")
        except ValueError:
            needed = format_needed("completo")
        parts = get_parts(conn, playlist["id"])
        folder = hora_certa_folder(station["short_name"])
        jobs = []
        for title in needed:
            if title not in parts:
                jobs.append((title, _part_speech(title),
                             folder / ("hora-certa-%02d.mp3" % int(title))
                             if title.isdigit()
                             else folder / ("hora-certa-%s.mp3" % title)))
        created, failed = [], []
        if jobs:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(_render_one, jobs))
            max_pos = conn.execute(
                "SELECT COALESCE(MAX(position), -1) m FROM playlist_media"
                " WHERE playlist_id=?", (playlist["id"],)).fetchone()["m"]
            pos = max_pos + 1
            for title, duration, error in results:
                if duration is None:
                    failed.append({"title": title, "error": error})
                    continue
                out_path = folder / (
                    ("hora-certa-%02d.mp3" % int(title))
                    if title.isdigit() else ("hora-certa-%s.mp3" % title))
                cur = conn.execute(
                    "INSERT INTO media (station_id, path, filename, title,"
                    " artist, album, duration, size) VALUES (?,?,?,?, '', '', ?, ?)",
                    (station_id, str(out_path), out_path.name, title,
                     duration, out_path.stat().st_size),
                )
                conn.execute(
                    "INSERT INTO playlist_media (playlist_id, media_id,"
                    " position) VALUES (?,?,?)",
                    (playlist["id"], cur.lastrowid, pos),
                )
                pos += 1
                created.append(title)
            conn.commit()
        return {"created": created,
                "skipped": sorted(set(parts) & set(needed)),
                "failed": failed}
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Hora certa AUTOMÁTICA (central, por minuto, a cada 2 músicas)
# ---------------------------------------------------------------------
# Sistema do projeto (2026-12-10): diferente do anúncio sob demanda
# acima (is_time_announcement, once_per_hour, montado na hora de
# tocar), este gera os MP3s da hora ANTES, a cada minuto, a partir de
# vozes centrais, e usa uma playlist normal de gatilho.
#
# - Vozes centrais: o operador coloca as pastas de voz em
#   `data/hora_certa/<nome_da_voz>/` (o nome da pasta é o nome da
#   voz), cada uma com HRS00..HRS23.mp3, HRS00_O..HRS23_O.mp3 (hora
#   cheia) e MIN00..MIN59.mp3. A pasta data/ precisa persistir entre reinícios.
# - A cada minuto, para cada estação ativa, gera um MP3 por voz com a
#   hora NO FUSO DAQUELA ESTAÇÃO (cada rádio tem o seu fuso) e salva
#   (sobrescrevendo) em `media/Hora Certa/hora_certa_<voz>.mp3`.
#   O arquivo é sempre o mesmo caminho — só o conteúdo muda — então a
#   playlist que aponta para ele toca sempre a hora certa do momento.
# - Os arquivos são registrados na tabela media da estação.
# - Cria automaticamente, em cada estação, uma playlist normal
#   "Hora Certa" (once_per_x_songs, a cada 2 músicas). Ela nasce
#   VAZIA: o dono da rádio escolhe qual voz usar adicionando o
#   arquivo à playlist no painel. Se a playlist já existe (de
#   qualquer tipo), não apaga nem recria — a escolha do dono é
#   preservada. Se o dono excluir a playlist, o sistema a recria
#   (vazia) no próximo ciclo.
# - O loop roda numa thread em segundo plano, a cada minuto.

CENTRAL_VOICES_DIR = Path(__file__).resolve().parent.parent / "data" / "hora_certa"
AUTO_PLAYLIST_NAME = "Hora Certa"
AUTO_EVERY_N_SONGS = 2


def list_central_voices():
    """Nomes das vozes centrais (subpastas de data/hora_certa/ com ao
    menos um arquivo HRS). Devolve [] se não há vozes."""
    if not CENTRAL_VOICES_DIR.is_dir():
        return []
    voices = []
    for d in sorted(CENTRAL_VOICES_DIR.iterdir()):
        if not d.is_dir():
            continue
        if any(p.name.startswith("HRS") and p.suffix == ".mp3"
               for p in d.iterdir()):
            voices.append(d.name)
    return voices


def _central_voice_file(voice_dir: Path, name: str):
    for cand in (voice_dir / f"{name}.mp3", voice_dir / name):
        if cand.is_file():
            return cand
    return None


def _concat_mp3(parts, out_path: Path) -> bool:
    """Concatena MP3s com ffmpeg (concat demuxer, sem re-encode)."""
    from autodj import _ffmpeg_bin

    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        return False
    tmp_list = out_path.with_suffix(".txt")
    tmp_out = out_path.with_suffix(".tmp.mp3")
    try:
        tmp_list.write_text(
            "".join(f"file '{p.resolve()}'\n" for p in parts),
            encoding="utf-8")
        r = subprocess.run(
            [ffmpeg, "-v", "error", "-threads", "1", "-y", "-f", "concat", "-safe", "0",
             "-i", str(tmp_list), "-c", "copy", str(tmp_out)],
            capture_output=True, text=True, timeout=30)
        if r.returncode != 0 or not tmp_out.is_file():
            return False
        shutil.move(str(tmp_out), str(out_path))
        return True
    except Exception:
        return False
    finally:
        for tmp in (tmp_list, tmp_out):
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def generate_central_voice_mp3(voice: str, hour: int, minute: int,
                               out_path: Path) -> bool:
    """Gera o MP3 da hora certa de uma voz central para uma hora/minuto.
    Minuto 00: copia HRS<HH>_O.mp3 (ou HRS<HH> se não houver _O).
    Senão: concatena HRS<HH>.mp3 + MIN<MM>.mp3."""
    voice_dir = CENTRAL_VOICES_DIR / voice
    if minute == 0:
        src = _central_voice_file(voice_dir, f"HRS{hour:02d}_O")
        if src is None:
            src = _central_voice_file(voice_dir, f"HRS{hour:02d}")
        if src is None:
            return False
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out_path)
            return True
        except Exception:
            return False
    hrs = _central_voice_file(voice_dir, f"HRS{hour:02d}")
    mins = _central_voice_file(voice_dir, f"MIN{minute:02d}")
    if hrs is None or mins is None:
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    return _concat_mp3([hrs, mins], out_path)


def _register_auto_media(conn, station_id: int, path: Path, voice: str,
                         info: dict = None):
    """Registra (ou atualiza) o MP3 gerado na media da estação."""
    if info is None:
        from autodj import probe_media
        try:
            info = probe_media(path)
        except Exception:
            info = {"title": path.stem, "artist": "", "album": "",
                    "duration": 0, "ok": True}
    title = f"Hora Certa {voice}"
    # Duração sempre do arquivo real: info em cache pode vir de
    # outro caminho/host e cortar o anúncio no meio.
    try:
        from autodj import probe_media as _pm
        _real = _pm(path)
        if float(_real.get("duration") or 0) > 0:
            info = {**info, "duration": float(_real["duration"])}
    except Exception:
        pass
    # Casa por nome do arquivo, não só pelo caminho absoluto:
    # estação migrada guarda path relativo ("Hora Certa/...") e a
    # playlist aponta para ESSA linha — atualizar só a absoluta
    # deixava a duração velha na linha que toca e o anúncio era
    # cortado no meio (Troço FM 2026-12-20: só "12 horas").
    rows = conn.execute(
        "SELECT id FROM media WHERE station_id=? AND filename=?",
        (station_id, path.name)).fetchall()
    if rows:
        for row in rows:
            conn.execute(
                "UPDATE media SET filename=?, title=?, artist=?, album=?,"
                " duration=?, size=? WHERE id=?",
                (path.name, title, info.get("artist", ""),
                 info.get("album", ""), float(info.get("duration") or 0),
                 path.stat().st_size, row["id"]))
            conn.execute(
                "UPDATE station_queue SET duration=? WHERE media_id=?"
                " AND is_played=0",
                (float(info.get("duration") or 0), row["id"]))
        conn.commit()
        return int(rows[0]["id"])
    cur = conn.execute(
        "INSERT INTO media (station_id, path, filename, title, artist,"
        " album, duration, size) VALUES (?,?,?,?,?,?,?,?)",
        (station_id, str(path), path.name, title, info.get("artist", ""),
         info.get("album", ""), float(info.get("duration") or 0),
         path.stat().st_size))
    conn.commit()
    return int(cur.lastrowid)


def ensure_auto_playlist(conn, station_id: int):
    """Cria a playlist 'Hora Certa' (a cada 2 músicas) se NENHUMA
    playlist com esse nome existir na estação. Nasce vazia: o dono
    escolhe a voz adicionando o arquivo no painel. Se já existe,
    não mexe (a escolha do dono é preservada)."""
    row = conn.execute(
        "SELECT id FROM playlists WHERE station_id=? AND LOWER(name)=LOWER(?)",
        (station_id, AUTO_PLAYLIST_NAME)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO playlists (station_id, name, type, weight,"
        " trigger_value, is_enabled, include_in_requests,"
        " avoid_duplicates, is_jingle)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (station_id, AUTO_PLAYLIST_NAME, "once_per_x_songs", 3,
         AUTO_EVERY_N_SONGS, 1, 0, 1, 1))
    conn.commit()
    return int(cur.lastrowid)


_CENTRAL_CACHE = {}  # (voice, hour, minute) -> (path, info)


def _central_voice_cached(voice: str, hour: int, minute: int):
    """MP3 da voz para esta hora/minuto, gerado UMA vez por ciclo.

    Antes cada estação gerava o mesmo arquivo de novo: 7 vozes x
    15 estações = 105 ffmpeg concat + 105 ffprobe a cada minuto,
    um dos maiores consumidores de CPU da VM. Agora gera 7 (um por
    voz; estações em outro fuso geram o seu horário à parte),
    sonda 1 vez e distribui o mesmo arquivo para as estações.
    Devolve (path, info) ou (None, None)."""
    key = (voice, hour, minute)
    hit = _CENTRAL_CACHE.get(key)
    if hit and hit[0].is_file():
        return hit
    cache_dir = CENTRAL_VOICES_DIR / "_gerados"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / f"{voice}_{hour:02d}{minute:02d}.mp3"
    if not generate_central_voice_mp3(voice, hour, minute, out_path):
        return None, None
    from autodj import probe_media
    try:
        info = probe_media(out_path)
    except Exception:
        info = {"title": out_path.stem, "artist": "", "album": "",
                "duration": 0, "ok": True}
    # Limpa gerados de minutos passados (só o atual interessa).
    for old in cache_dir.glob("*.mp3"):
        if old != out_path and old.name.rsplit("_", 1)[-1] != \
                f"{hour:02d}{minute:02d}.mp3":
            try:
                old.unlink(missing_ok=True)
            except Exception:
                pass
    for _k in [k for k in _CENTRAL_CACHE if k[1:] != (hour, minute)]:
        _CENTRAL_CACHE.pop(_k, None)
    _CENTRAL_CACHE[key] = (out_path, info)
    return out_path, info


def _distribute_voice_file(src: Path, out_path: Path) -> bool:
    """Coloca o MP3 gerado na pasta da estação sem re-encodar:
    hardlink (mesmo disco, custo zero) com fallback para cópia.
    Troca atômica via arquivo temporário + rename, para quem
    estiver tocando o arquivo antigo não ver arquivo pela metade."""
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".tmp.mp3")
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            import os as _os
            _os.link(src, tmp)
        except Exception:
            shutil.copyfile(src, tmp)
        shutil.move(str(tmp), str(out_path))
        return True
    except Exception:
        return False


def generate_auto_for_station(station: dict):
    """Gera os MP3s da hora certa de todas as vozes centrais para uma
    estação, na hora do FUSO DAQUELA estação. Devolve os ids de mídia.
    O arquivo de cada voz é gerado 1x por minuto (cache central) e
    distribuído para as estações — sem ffmpeg/ffprobe por estação."""
    from timeutil import station_tz

    station_id = int(station["id"])
    short = station["short_name"]
    voices = list_central_voices()
    if not voices:
        return []
    tz = station_tz(station_id)
    now = datetime.now(timezone.utc).astimezone(tz)
    hour, minute = now.hour, now.minute
    out_dir = hora_certa_folder(short)
    conn = get_conn()
    try:
        media_ids = []
        for voice in voices:
            src, info = _central_voice_cached(voice, hour, minute)
            if src is None:
                continue
            out_path = out_dir / f"hora_certa_{voice}.mp3"
            if _distribute_voice_file(src, out_path):
                mid = _register_auto_media(conn, station_id, out_path,
                                           voice, info=info)
                if mid:
                    media_ids.append(mid)
        ensure_auto_playlist(conn, station_id)
        return media_ids
    finally:
        conn.close()


def run_auto_cycle():
    """Um ciclo: gera a hora certa de todas as vozes centrais para
    todas as estações ativas, no fuso de cada uma."""
    if not list_central_voices():
        return 0
    conn = get_conn()
    try:
        stations = conn.execute(
            "SELECT id, short_name FROM stations WHERE is_enabled=1"
        ).fetchall()
    finally:
        conn.close()
    total = 0
    for st in stations:
        try:
            total += len(generate_auto_for_station(dict(st)))
        except Exception as e:
            print(f"AVISO: hora certa automática falhou na estação "
                  f"{st['short_name']}: {e}")
    return total


def _auto_loop():
    """Thread em segundo plano: um ciclo a cada minuto, alinhado na
    virada do minuto. Nunca morre por erro."""
    import time as _time

    while True:
        try:
            run_auto_cycle()
        except Exception as e:
            print(f"AVISO: hora certa automática: {e}")
        now = _time.time()
        _time.sleep(60 - (now % 60))


def start_auto_hora_certa():
    """Inicia a thread da hora certa automática (startup do painel).
    Cria a pasta data/hora_certa/ (onde o operador coloca as vozes)
    para ela já existir e aparecer no SFTP/console."""
    import threading as _threading

    try:
        CENTRAL_VOICES_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    _threading.Thread(target=_auto_loop, daemon=True,
                      name="hora-certa-auto").start()
