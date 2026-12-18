"""Adaptadores do frontend oficial do AzuraCast (Vue) sobre o motor Python.

O painel Vue chama /api/station/{id}/... (singular) no formato oficial do
AzuraCast. O motor Python já tinha quase tudo em /api/stations/{id}/...
(plural) ou em /api/<recurso>/{id} no formato próprio. Este módulo expõe
os caminhos oficiais, traduzindo os formatos na borda — o motor não muda.

Regras:
- Nunca inventar dados (senha, porta, ouvinte). Campo sem dado real fica
  vazio/nulo, como o painel oficial já sabe mostrar.
- Coisas proprietárias que o motor leve não tem (StereoTool, Shoutcast
  DNAS, RSAS) respondem "não instalado" em vez de 404, para a página
  renderizar o estado correto em vez de quebrar.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

from auth import get_current_user
from autodj import (UploadRejected, analyze_audio, check_audio_upload,
                    enqueue_media, finalize_audio_upload, get_current_next,
                    get_now_playing, import_media_file, max_upload_bytes,
                    media_dir, probe_media, upload_tmp_path)
from database import (get_conn, get_settings, listener_daily_stats,
                      listener_hourly_stats, resolve_base_url,
                      setting_bool)
from routes import (
    PODCAST_CATEGORIES,
    _check_image,
    _media_subdir,
    _normalize_reactivate_at,
    _stream_upload_to_tmp,
    dump_podcast_categories,
    move_waveform_sidecars,
    normalize_publish_at,
    parse_podcast_categories,
    _resolve_media_art_path,
    _row_or_404,
    _station_default_art,
    _station_or_404,
    require_admin,
    require_station_edit,
    require_station_view,
)

router = APIRouter()

BASE = Path(__file__).resolve().parent.parent


def station_quota_bytes() -> int:
    """Cota de armazenamento por rádio (plano Troço Rádios: 20 GB).

    Ajustável pela env TROCO_STATION_QUOTA_GB. Nunca usar o disco do
    servidor como total: na hospedagem compartilhada ele mostra o
    host inteiro (centenas de GB de outros clientes)."""
    try:
        gb = float(os.environ.get("TROCO_STATION_QUOTA_GB") or 20)
    except ValueError:
        gb = 20.0
    return int(gb * 1024 ** 3)

def _user_actions(user: dict, station_id: int) -> set:
    """Permissões oficiais (action_name) do usuário nesta estação.

    Vale papel principal + user_roles; permissão global (station_id
    NULL) vale para qualquer estação, como em routes.user_can."""
    if not user or user.get("is_admin"):
        return {"administer all"}
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT DISTINCT action_name FROM role_permissions"
            " WHERE (station_id=? OR (station_id IS NULL AND"
            " action_name IN ('administer all','administer stations',"
            "'view administration')))"
            " AND role_id IN (SELECT role_id FROM user_roles"
            "                  WHERE user_id=?"
            "                  UNION SELECT role_id FROM users"
            "                  WHERE id=?)",
            (station_id, user.get("id"), user.get("id"))).fetchall()
        return {r["action_name"] for r in rows if r["action_name"]}
    finally:
        conn.close()


def _can_manage(user: dict, station_id: int, *specific: str) -> bool:
    """Permissão granular oficial por recurso, sem fallback.

    Passa quem é admin, tem 'administer all' ou a permissão oficial
    exata do recurso (ex.: 'manage station mounts'). Qualquer outra
    'manage station *' NÃO libera — igual ao AzuraCast oficial."""
    if user and user.get("is_admin"):
        return True
    actions = _user_actions(user, station_id)
    if "administer all" in actions:
        return True
    return any(a in actions for a in specific)


def _require_manage(user: dict, station_id: int, *specific: str):
    if not _can_manage(user, station_id, *specific):
        raise HTTPException(
            403, "Sem permissão para gerenciar este recurso nesta estação")
    return user


def _can_see_secrets(user: dict, station_id: int, *specific: str) -> bool:
    """Senha só para quem gerencia o recurso específico — nunca
    para viewer/sem permissão."""
    return _can_manage(user, station_id, *specific)


def _row_in_station(table: str, row_id: int, station_id: int, label: str):
    """Recurso por id conferindo o dono (anti-IDOR): id de outra
    estação responde 404, como se não existisse nesta."""
    conn = get_conn()
    try:
        row = conn.execute(
            f"SELECT * FROM {table} WHERE id=? AND station_id=?",
            (row_id, station_id)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, f"{label} não encontrado")
    return dict(row)


AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".oga", ".flac", ".wav", ".aac", ".opus", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}

VALID_MIME_TYPES = [
    "audio/mpeg", "audio/mp4", "audio/ogg", "audio/flac", "audio/x-flac",
    "audio/wav", "audio/x-wav", "audio/aac", "audio/opus", "audio/x-ms-wma",
]


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8", errors="ignore")).hexdigest()


def _f(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _fmt_len(seconds) -> str:
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    return f"{total // 60}:{total % 60:02d}"


def _ts(value) -> int:
    """created_at 'YYYY-MM-DD HH:MM:SS' -> unix (UTC)."""
    if not value:
        return 0
    try:
        return int(datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=timezone.utc).timestamp())
    except (TypeError, ValueError):
        return 0


def _rel(station: dict, abs_path: str) -> str:
    """Caminho absoluto -> relativo à pasta media da estação."""
    base = media_dir(station["short_name"])
    try:
        return str(Path(abs_path).relative_to(base))
    except ValueError:
        return Path(abs_path).name


def _azura_media(station: dict, m: dict, conn) -> dict:
    """Linha da tabela media -> ApiStationMedia oficial."""
    sid = station["id"]
    mid = m["id"]
    playlists = conn.execute(
        "SELECT p.id, p.name FROM playlist_media pm"
        " JOIN playlists p ON p.id = pm.playlist_id WHERE pm.media_id=?",
        (mid,)).fetchall()
    # Arte da linha: capa da mídia > arte padrão do álbum da Marca >
    # logo da estação (foto da Marca) > genérica do Troço. Antes, sem
    # capa a linha caía direto na genérica (ícone laranja ((o))), mesmo
    # com a foto/Capa Padrão cadastrada na Marca — por isso a imagem
    # dele não aparecia na lista de Arquivos de música (nem em outras
    # abas que usam esta mesma função).
    art = (f"/api/media/{mid}/art"
           if _resolve_media_art_path(m) is not None
           else (_station_default_art(station)
                 or "/static/img/generic_song.webp"))
    dur = float(m.get("duration") or 0)
    try:
        mtime = int(Path(m["path"]).stat().st_mtime)
    except Exception:
        mtime = 0
    return {
        "id": mid,
        "unique_id": _md5(str(m["path"]))[:24],
        "song_id": _md5(f"{m.get('artist', '')}|{m.get('title', '')}|{m.get('album', '')}"),
        "text": (f"{m.get('artist')} - {m.get('title')}" if m.get("artist")
                 else (m.get("title") or m["filename"])),
        "title": m.get("title") or "",
        "artist": m.get("artist") or "",
        "album": m.get("album") or "",
        "genre": m.get("genre") or "",
        "lyrics": m.get("lyrics") or "",
        "isrc": m.get("isrc") or "",
        "art": art,
        "path": _rel(station, m["path"]),
        "size": int(m.get("size") or 0),
        "mtime": mtime,
        "uploaded_at": _ts(m.get("created_at")),
        "art_updated_at": 0,
        "length": dur,
        "length_text": _fmt_len(dur),
        # Valores reais dos campos personalizados (antes {} fixo: o
        # formulário abria vazio e salvar apagava o que estava lá).
        "custom_fields": {
            r["short_name"]: r["value"] for r in conn.execute(
                "SELECT cf.short_name, mcf.value FROM media_custom_fields mcf"
                " JOIN custom_fields cf ON cf.id=mcf.field_id"
                " WHERE mcf.media_id=?", (mid,))},
        "length_override": _f(m.get("length_override")),
        "extra_metadata": {
            "amplify": _f(m.get("amplify")),
            # cross_start_next (nome oficial) = length_override do motor.
            "cross_start_next": _f(m.get("length_override")),
            "length_override": _f(m.get("length_override")),
            "fade_in": _f(m.get("fade_in")),
            "fade_out": _f(m.get("fade_out")),
            "cue_in": _f(m.get("cue_in")),
            "cue_out": _f(m.get("cue_out")),
        },
        "playlists": [{"id": p["id"], "name": p["name"]} for p in playlists],
        "links": {
            "self": f"/api/station/{sid}/files/{mid}",
            "edit": f"/api/station/{sid}/files/{mid}",
            "play": f"/api/media/{mid}/download",
            "download": f"/api/media/{mid}/download",
            "art": f"/api/media/{mid}/art",
            "waveform": f"/api/station/{sid}/files/{mid}/waveform",
            "waveform_cache": f"/api/station/{sid}/files/{mid}/waveform-cache",
        },
    }


def _rel_after_media(stored):
    """Caminho relativo (depois de media/) do path gravado no banco.

    O path pode ser um caminho absoluto antigo de outra máquina (ex.:
    outro servidor) que
    não existe mais aqui — mas a parte relativa (pasta/arquivo) é a
    mesma. Comparar o path gravado com o prefixo do disco falhava para
    tudo que foi migrado (a pasta Músicas nunca mostrava a playlist).
    """
    p = str(stored or "").replace("\\", "/")
    idx = p.find("/media/")
    if idx >= 0:
        return p[idx + 7:]
    if p.startswith("media/"):
        return p[6:]
    return Path(p).name


def _file_row(station: dict, path: Path, conn):
    """Um arquivo/pasta do disco -> linha ApiFileList (ou None p/ ignorar)."""
    base = media_dir(station["short_name"])
    rel = str(path.relative_to(base)) if path != base else ""
    if path.is_dir():
        try:
            ts = int(path.stat().st_mtime)
        except Exception:
            ts = 0
        # A coluna "Listas de reprodução" do oficial lê dir.playlists.
        # Regra (projeto 2026-12-10): a playlist aparece ao lado da
        # pasta SOMENTE quando TODAS as músicas da pasta estão nela; se
        # só parte estiver, a playlist aparece só dentro da pasta, em
        # cada arquivo. Antes era união (qualquer música bastava) e
        # ainda comparava o path gravado (absoluto antigo, de outro servidor)
        # com o prefixo do disco — a pasta Músicas nunca mostrava nada
        # mesmo com a pasta toda na playlist Músicas.
        prefix = (rel + "/") if rel else ""
        all_media = conn.execute(
            "SELECT id, path FROM media WHERE station_id=?",
            (station["id"],)).fetchall()
        under = [mid for mid, mpath in all_media
                 if _rel_after_media(mpath).startswith(prefix)]
        if under:
            under_set = set(under)
            members = conn.execute(
                "SELECT m.id, p.id, p.name FROM playlist_media pm"
                " JOIN media m ON m.id = pm.media_id"
                " JOIN playlists p ON p.id = pm.playlist_id"
                " WHERE m.station_id=?", (station["id"],)).fetchall()
            by_playlist = {}
            for mid, pid, pname in members:
                if mid in under_set:
                    by_playlist.setdefault(pid, (pname, set()))[1].add(mid)
            dir_playlists = [{"id": pid, "name": pname}
                             for pid, (pname, have) in by_playlist.items()
                             if have == under_set]
            dir_playlists.sort(key=lambda d: d["name"].lower())
        else:
            dir_playlists = []
        return {"path": rel, "path_short": path.name, "text": path.name,
                "type": "directory", "timestamp": ts, "size": None,
                "media": None, "dir": {"playlists": dir_playlists},
                "links": {}}
    ext = path.suffix.lower()
    # Busca a mídia pelo caminho RELATIVO (depois de media/), não pelo
    # path absoluto gravado: mídias migradas guardam o path
    # antigo (/root/azuracast-python/...) e o `path=?` exato nunca
    # casava — o arquivo caía como "unprocessable_file" e não mostrava
    # nem as playlists dele (mesma causa da pasta Músicas sem indicação).
    row = None
    rel_after = _rel_after_media(str(path))
    for cand in conn.execute(
            "SELECT * FROM media WHERE station_id=?",
            (station["id"],)).fetchall():
        if _rel_after_media(cand["path"]) == rel_after:
            row = cand
            break
    try:
        ts = int(path.stat().st_mtime)
        size = int(path.stat().st_size)
    except Exception:
        ts, size = 0, 0
    if row:
        media = _azura_media(station, dict(row), conn)
        return {"path": rel, "path_short": path.name, "text": path.name,
                "type": "media", "timestamp": ts, "size": size,
                "media": media, "dir": None,
                "links": {"download": f"/api/media/{row['id']}/download"}}
    if ext in IMAGE_EXTS:
        ftype = "cover_art"
    elif ext in AUDIO_EXTS:
        ftype = "unprocessable_file"
    else:
        ftype = "other"
    return {"path": rel, "path_short": path.name, "text": path.name,
            "type": ftype, "timestamp": ts, "size": size,
            "media": None, "dir": None, "links": {}}


# ---------- Mídia (arquivos) ----------

@router.get("/api/station/{station_id}/vue/files")
def files_props(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    playlists = conn.execute(
        "SELECT id, name FROM playlists WHERE station_id=? ORDER BY name",
        (station_id,)).fetchall()
    fields = conn.execute(
        "SELECT id, name, short_name FROM custom_fields ORDER BY name").fetchall()
    conn.close()
    return {"initialPlaylists": [{"id": p["id"], "name": p["name"]} for p in playlists],
            "customFields": [dict(f) for f in fields],
            "validMimeTypes": VALID_MIME_TYPES,
            "supportsImmediateQueue": True}


def _special_file_rows(station: dict, kind: str, conn):
    """Listas especiais do menu Mídia (mesma página de Arquivos, com
    path special:*): duplicadas, não processáveis e não atribuídas.
    Antes o parâmetro era ignorado e as três abriam a pasta normal."""
    from pathlib import Path as _Path
    sid = station["id"]
    rows = []
    if kind == "unprocessable":
        for r in conn.execute(
                "SELECT path, filename, error FROM unprocessable_media"
                " WHERE station_id=? ORDER BY filename", (sid,)).fetchall():
            rows.append({"path": r["path"], "path_short": r["filename"],
                         "text": r["filename"], "type": "unprocessable_file",
                         "timestamp": 0, "size": None, "media": None,
                         "dir": None, "links": {}})
        return rows
    if kind == "duplicates":
        groups = conn.execute(
            "SELECT LOWER(title) t, LOWER(artist) a FROM media"
            " WHERE station_id=?"
            " AND NOT (TRIM(COALESCE(title,''))=''"
            " AND TRIM(COALESCE(artist,''))='')"
            " GROUP BY LOWER(title), LOWER(artist) HAVING COUNT(*) > 1",
            (sid,)).fetchall()
        wanted = {(g["t"], g["a"]) for g in groups}
        medias = [dict(m) for m in conn.execute(
            "SELECT * FROM media WHERE station_id=?", (sid,)).fetchall()]
        medias = [m for m in medias
                  if ((m.get("title") or "").lower(),
                      (m.get("artist") or "").lower()) in wanted
                  and ((m.get("title") or "").strip()
                       or (m.get("artist") or "").strip())]
    elif kind == "unassigned":
        medias = [dict(m) for m in conn.execute(
            "SELECT * FROM media WHERE station_id=? AND id NOT IN"
            " (SELECT media_id FROM playlist_media WHERE media_id IS NOT NULL)",
            (sid,)).fetchall()]
    else:
        return rows
    for m in medias:
        try:
            row = _file_row(station, _Path(m["path"]), conn)
        except Exception:
            row = None
        if row:
            rows.append(row)
        else:
            rows.append({"path": m["path"],
                         "path_short": _Path(m["path"]).name,
                         "text": _Path(m["path"]).name,
                         "type": "media", "timestamp": 0, "size": None,
                         "media": _azura_media(station, m, conn),
                         "dir": None, "links": {}})
    return rows


def _playlist_file_rows(station: dict, slug: str, conn):
    """Arquivos de uma playlist (filtro playlist:<short_name> da lista
    de Playlists e da coluna 'Listas de reprodução' dos Arquivos).
    Antes o prefixo playlist: caía no ramo de pasta: o backend criava
    uma pasta chamada 'playlist:hora-certa' e devolvia 'Sem registros.',
    mesmo com a playlist cheia — parecia que a ligação estava quebrada.
    O short_name é o nome slugificado (Hora Certa -> hora-certa)."""
    from pathlib import Path as _Path
    sid = station["id"]
    slug = (slug or "").strip().lower()
    target = None
    for p in conn.execute(
            "SELECT id, name FROM playlists WHERE station_id=?",
            (sid,)).fetchall():
        s = re.sub(r"[^a-z0-9]+", "-", (p["name"] or "").lower()).strip("-")
        if s == slug:
            target = p
            break
    if not target:
        return []
    rows = []
    for m in conn.execute(
            "SELECT m.* FROM media m JOIN playlist_media pm"
            " ON pm.media_id = m.id WHERE pm.playlist_id=?"
            " ORDER BY pm.position, m.id",
            (target["id"],)).fetchall():
        m = dict(m)
        try:
            row = _file_row(station, _Path(m["path"]), conn)
        except Exception:
            row = None
        if row:
            rows.append(row)
        else:
            rows.append({"path": m["path"],
                         "path_short": _Path(m["path"]).name,
                         "text": _Path(m["path"]).name,
                         "type": "media", "timestamp": 0, "size": None,
                         "media": _azura_media(station, m, conn),
                         "dir": None, "links": {}})
    return rows


@router.get("/api/station/{station_id}/files/list")
def files_list(station_id: int, request: Request,
               currentDirectory: str = "",
               rowCount: int = 25, current: int = 1,
               searchPhrase: str = "", sortField: str = "",
               sortOrder: str = "asc", sort: str = "",
               user: dict = Depends(require_station_view)):
    """Arquivos e pastas da pasta atual, no formato do DataTable oficial."""
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = []
    special = (currentDirectory or "").strip()
    phrase = (searchPhrase or "").strip()
    # O frontend oficial envia o filtro playlist:/special: como
    # searchPhrase (DataTable.setFilter), NÃO como currentDirectory —
    # por isso o filtro da playlist devolvia 'Sem registros.': o
    # searchPhrase 'playlist:hora-certa' não casava com nenhum texto
    # de arquivo. Quando a frase é um desses filtros, ela vira o
    # 'special' e não é usada como busca de texto.
    if not special and phrase.startswith(("playlist:", "special:")):
        special = phrase
        phrase = ""
    if special.startswith("special:"):
        rows = _special_file_rows(station, special.split(":", 1)[1], conn)
        conn.close()
    elif special.startswith("playlist:"):
        rows = _playlist_file_rows(station, special.split(":", 1)[1], conn)
        conn.close()
    else:
        target = _media_subdir(station["short_name"], currentDirectory)
        target.mkdir(parents=True, exist_ok=True)
        try:
            entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
        except FileNotFoundError:
            entries = []
        for path in entries:
            if path.name.startswith("."):
                continue
            if path.name.endswith((".waveform.png", ".waveform.json")):
                # Arquivos de apoio do motor (onda/capa gerada) não são mídia.
                continue
            row = _file_row(station, path, conn)
            if row:
                rows.append(row)
        conn.close()
    if phrase:
        needle = phrase.lower()
        rows = [r for r in rows
                if needle in (r.get("text") or "").lower()
                or needle in ((r.get("media") or {}).get("title") or "").lower()
                or needle in ((r.get("media") or {}).get("artist") or "").lower()
                or needle in ((r.get("media") or {}).get("album") or "").lower()]
    # O DataTable oficial envia "sort" (não "sortField") e "sortOrder"
    # em MAIÚSCULAS (ASC/DESC); sem o alias a seta mudava no cliente
    # mas as linhas nunca reordenavam.
    sortField = sortField or sort
    if sortField:
        def sort_key(r):
            media = r.get("media") or {}
            if sortField == "path":
                return (r.get("path") or "").lower()
            if sortField in ("size", "timestamp"):
                return r.get(sortField) or 0
            if sortField == "media.length":
                try:
                    return float(media.get("length") or 0)
                except (TypeError, ValueError):
                    return 0.0
            if sortField.startswith("media."):
                return str(media.get(sortField[6:], "") or "").lower()
            return str(r.get(sortField, "") or "").lower()
        rows.sort(key=sort_key, reverse=(sortOrder or "asc").lower() == "desc")
    else:
        rows.sort(key=lambda r: (r["type"] != "directory", (r.get("text") or "").lower()))
    total = len(rows)
    start = max((current - 1), 0) * max(rowCount, 1)
    return {"total": total, "rows": rows[start:start + max(rowCount, 1)]}


@router.get("/api/station/{station_id}/files/directories")
def files_directories(station_id: int, currentDirectory: str = "",
                      user: dict = Depends(require_station_view)):
    """Subpastas da pasta atual (seletor de destino do 'Mover')."""
    station = _station_or_404(station_id)
    target = _media_subdir(station["short_name"], currentDirectory)
    rows = []
    if target.exists():
        for d in sorted([p for p in target.iterdir() if p.is_dir()],
                        key=lambda p: p.name.lower()):
            if d.name.startswith("."):
                continue
            rel = str(d.relative_to(media_dir(station["short_name"])))
            rows.append({"path": rel, "name": d.name})
    return {"total": len(rows), "rows": rows}


@router.get("/api/station/{station_id}/quota/{kind}")
def station_quota(station_id: int, kind: str,
                  user: dict = Depends(require_station_view)):
    """Uso de disco da mídia/podcasts dentro da cota do local de
    armazenamento da rádio (definida no admin); sem cota definida,
    vale o padrão do plano (20 GB)."""
    station = _station_or_404(station_id)
    if kind == "station_podcasts":
        folder = Path(media_dir(station["short_name"])).parent / "podcasts"
        loc_col = "podcasts_storage_location_id"
    elif kind == "station_recordings":
        # Pasta real das gravações DESTA estação (antes apontava p/
        # data/recordings compartilhada: a cota mostrava 0/soma de
        # todas, nunca o uso da rádio).
        folder = (Path(media_dir(station["short_name"])).parent
                  / "recordings")
        loc_col = "recordings_storage_location_id"
    else:
        folder = media_dir(station["short_name"])
        loc_col = "media_storage_location_id"
    used = 0
    num_files = 0
    if folder.exists():
        for p in folder.rglob("*"):
            if p.is_file() and not p.name.startswith("."):
                try:
                    used += p.stat().st_size
                    num_files += 1
                except Exception:
                    pass
    total = station_quota_bytes()
    try:
        loc_id = station.get(loc_col)
        if loc_id:
            conn = get_conn()
            row = conn.execute(
                "SELECT quota_bytes FROM storage_locations WHERE id=?",
                (loc_id,)).fetchone()
            conn.close()
            if row and int(row[0] or 0) > 0:
                total = int(row[0])
    except Exception:
        pass
    # O painel mostra "usado de available": available é o TOTAL da
    # cota (como no AzuraCast oficial), não o espaço livre.
    return {"used": _human(used), "used_bytes": str(used),
            "used_percent": round(used / total * 100, 2) if total else 0,
            "available": _human(total), "available_bytes": str(total),
            "quota": _human(total), "quota_bytes": str(total),
            "is_full": used >= total,
            "num_files": num_files}


def _human(nbytes: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(nbytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


@router.post("/api/station/{station_id}/files/mkdir")
def files_mkdir(station_id: int, payload: dict,
                user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    name = Path(payload.get("name") or "").name
    if not name:
        raise HTTPException(400, "Nome da pasta é obrigatório")
    target = _media_subdir(station["short_name"], payload.get("currentDirectory", "")) / name
    if target.exists():
        raise HTTPException(409, "Já existe uma pasta com esse nome")
    target.mkdir(parents=True)
    return {"status": "created"}


@router.put("/api/station/{station_id}/files/rename")
def files_rename(station_id: int, payload: dict,
                 user: dict = Depends(require_station_edit)):
    """Renomeia um arquivo ou pasta (e atualiza o path no banco)."""
    station = _station_or_404(station_id)
    base = media_dir(station["short_name"])
    old_rel = (payload.get("file") or "").strip().strip("/")
    new_rel = (payload.get("newPath") or "").strip().strip("/")
    if not old_rel or not new_rel:
        raise HTTPException(400, "Arquivo e novo nome são obrigatórios")
    old = (base / old_rel).resolve()
    new = (base / new_rel).resolve()
    if base not in old.parents and old != base:
        raise HTTPException(400, "Caminho inválido")
    if base not in new.parents and new != base:
        raise HTTPException(400, "Caminho inválido")
    if not old.exists():
        raise HTTPException(404, "Arquivo não encontrado")
    if new.exists():
        raise HTTPException(409, "Já existe um arquivo com esse nome")
    new.parent.mkdir(parents=True, exist_ok=True)
    was_file = old.is_file()
    old.rename(new)
    if was_file:
        move_waveform_sidecars(old, new)
    conn = get_conn()
    if was_file:
        conn.execute("UPDATE media SET path=?, filename=? WHERE station_id=? AND path=?",
                     (str(new), new.name, station_id, str(old)))
    else:
        # Prefixo exato em Python: o LIKE antigo tratava '_' do nome
        # da pasta como curinga (minha_pasta casava minhaXpasta),
        # relative_to estourava 500 DEPOIS do rename no disco e o
        # banco ficava apontando p/ pasta que não existia mais.
        rows = conn.execute(
            "SELECT id, path FROM media WHERE station_id=?",
            (station_id,)).fetchall()
        for r in rows:
            if r["path"] == str(old) or r["path"].startswith(str(old) + "/"):
                conn.execute(
                    "UPDATE media SET path=? WHERE id=?",
                    (str(new / Path(r["path"]).relative_to(old)), r["id"]))
    conn.commit()
    conn.close()
    return {"status": "renamed"}


def _media_ids_from_paths(station_id: int, files, dirs, conn):
    """Caminhos selecionados no gerenciador -> ids da tabela media.

    Casamento EXATO pelo caminho relativo (depois de media/): o LIKE
    '%/nome' antigo casava arquivo homônimo dentro de subpasta ao
    selecionar o da raiz (batch podia apagar/mover o arquivo errado)
    e '_'/'%' no nome viravam curinga."""
    wanted_files = {str(rel).strip("/") for rel in (files or [])
                    if str(rel).strip("/")}
    wanted_dirs = [str(rel).strip("/") for rel in (dirs or [])
                   if str(rel).strip("/")]
    ids = []
    for row in conn.execute(
            "SELECT id, path FROM media WHERE station_id=?",
            (station_id,)).fetchall():
        rel = _rel_after_media(row["path"])
        if rel in wanted_files or any(
                rel.startswith(d + "/") for d in wanted_dirs):
            ids.append(row["id"])
    return sorted(set(ids))


@router.put("/api/station/{station_id}/files/batch")
def files_batch(station_id: int, payload: dict,
                user: dict = Depends(require_station_edit)):
    """Ações em massa do gerenciador: delete, move, playlist, queue,
    immediate, reprocess, clear-extra, clear-computed-autocue."""
    station = _station_or_404(station_id)
    do = (payload.get("do") or "").strip()
    if do == "delete":
        _require_manage(user, station_id, "delete station media")
    conn = get_conn()
    media_ids = _media_ids_from_paths(
        station_id, payload.get("files"), payload.get("dirs"), conn)
    done, errors = [], []
    # Resposta no formato ApiMediaBatchResult que o cliente oficial espera
    # (files/directories/responseRecord): sem eles o toast de sucesso do
    # Vue quebra ao ler data.directories.length e nada aparece na tela.
    files_out = []
    for _mid in media_ids:
        _r = conn.execute("SELECT title, filename FROM media WHERE id=?",
                          (_mid,)).fetchone()
        if _r:
            files_out.append(_r["title"] or _r["filename"])
    dirs_out = [Path(str(rel).strip("/")).name
                for rel in (payload.get("dirs") or []) if str(rel).strip("/")]
    new_record = None
    if do == "delete":
        for mid in media_ids:
            row = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
            if not row:
                continue
            # Apaga o arquivo real (path gravado pode ser de outra
            # máquina) e também pelo caminho relativo atual.
            try:
                from autodj import resolve_media_path
                _real = resolve_media_path(dict(row), conn)
                if _real:
                    Path(_real).unlink(missing_ok=True)
                Path(row["path"]).unlink(missing_ok=True)
                _rel = _rel_after_media(row["path"])
                (media_dir(station["short_name"]) / _rel).unlink(missing_ok=True)
            except Exception:
                pass
            conn.execute("DELETE FROM playlist_media WHERE media_id=?", (mid,))
            conn.execute("DELETE FROM media WHERE id=?", (mid,))
            done.append({"id": mid, "title": row["title"] or row["filename"]})
        # Pastas selecionadas (sem mídia no banco): apaga do disco.
        base = media_dir(station["short_name"])
        for rel in (payload.get("dirs") or []):
            target = (base / str(rel).strip("/")).resolve()
            if target.exists() and target.is_dir() and base in target.parents:
                shutil.rmtree(target, ignore_errors=True)
    elif do == "move":
        dest_dir = _media_subdir(station["short_name"], payload.get("directory", ""))
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Pastas primeiro, INTEIRAS (destino/pasta/arquivo): antes as
        # mídias da pasta eram movidas uma a uma p/ a raiz do destino
        # (achatava tudo) e a pasta vazia ia depois.
        base = media_dir(station["short_name"])
        moved_dir_ids = set()
        for rel in (payload.get("dirs") or []):
            target = (base / str(rel).strip("/")).resolve()
            new_dir = dest_dir / target.name
            if not (target.exists() and target.is_dir()
                    and base in target.parents):
                continue
            if new_dir == target:
                continue
            if str(dest_dir).startswith(str(target) + "/"):
                errors.append(f"Destino dentro da própria pasta: {target.name}")
                continue
            if new_dir.exists():
                errors.append(f"Já existe: {target.name}")
                continue
            under = [dict(r) for r in conn.execute(
                "SELECT id, path FROM media WHERE station_id=?",
                (station_id,)).fetchall()
                if r["path"].startswith(str(target) + "/")]
            shutil.move(str(target), str(new_dir))
            for r in under:
                conn.execute(
                    "UPDATE media SET path=? WHERE id=?",
                    (str(new_dir / Path(r["path"]).relative_to(target)),
                     r["id"]))
                moved_dir_ids.add(r["id"])
                done.append({"id": r["id"], "title": ""})
        media_ids = [m for m in media_ids if m not in moved_dir_ids]
        for mid in media_ids:
            row = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
            if not row:
                continue
            new_path = dest_dir / row["filename"]
            if new_path.exists() and str(new_path) != row["path"]:
                errors.append(f"Já existe: {row['filename']}")
                continue
            old = Path(row["path"])
            if old.exists() and str(old) != str(new_path):
                old.rename(new_path)
                move_waveform_sidecars(old, new_path)
            conn.execute("UPDATE media SET path=? WHERE id=?", (str(new_path), mid))
            done.append({"id": mid, "title": row["title"] or row["filename"]})
    elif do == "playlist":
        playlist_ids = [int(p) for p in (payload.get("playlists") or [])
                        if str(p).isdigit()]
        new_name = (payload.get("new_playlist_name") or "").strip()
        if new_name:
            cur = conn.execute(
                "INSERT INTO playlists (station_id, name, type, weight)"
                " VALUES (?,?, 'default', 3)", (station_id, new_name))
            playlist_ids.append(cur.lastrowid)
            _nr = conn.execute("SELECT * FROM playlists WHERE id=?",
                               (cur.lastrowid,)).fetchone()
            new_record = dict(_nr) if _nr else {"id": cur.lastrowid, "name": new_name}
        if not playlist_ids and not new_name:
            # Sem seleção = limpar as playlists dos arquivos.
            for mid in media_ids:
                conn.execute("DELETE FROM playlist_media WHERE media_id=?", (mid,))
                done.append({"id": mid, "title": ""})
        else:
            for pid in playlist_ids:
                # Playlist de OUTRA estação não entra (antes o batch
                # ligava a mídia na playlist alheia sem conferir dono).
                prow = conn.execute(
                    "SELECT id FROM playlists WHERE id=? AND station_id=?",
                    (pid, station_id)).fetchone()
                if not prow:
                    errors.append("Playlist de outra estação ignorada")
                    continue
                for mid in media_ids:
                    pos = conn.execute(
                        "SELECT COALESCE(MAX(position), -1) m FROM playlist_media"
                        " WHERE playlist_id=?", (pid,)).fetchone()["m"] + 1
                    conn.execute(
                        "INSERT OR IGNORE INTO playlist_media (playlist_id, media_id, position)"
                        " VALUES (?,?,?)", (pid, mid, pos))
                    done.append({"id": mid, "title": ""})
    elif do in ("queue", "immediate"):
        for mid in media_ids:
            row = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
            if row:
                enqueue_media(station_id, dict(row))
                done.append({"id": mid, "title": row["title"] or row["filename"]})
        if do == "immediate":
            from broadcast import restart_broadcaster
            restart_broadcaster(station_id, station["short_name"])
    elif do == "reprocess":
        for mid in media_ids:
            row = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
            if not row:
                continue
            path = Path(row["path"])
            if not path.exists():
                errors.append(f"Arquivo sumiu do disco: {row['filename']}")
                continue
            meta = probe_media(path)
            if meta.get("ok"):
                conn.execute(
                    "UPDATE media SET title=?, artist=?, album=?, genre=?, duration=?"
                    " WHERE id=?",
                    (meta["title"], meta["artist"], meta["album"],
                     meta.get("genre", ""), meta["duration"], mid))
                done.append({"id": mid, "title": meta["title"]})
            else:
                conn.execute("DELETE FROM playlist_media WHERE media_id=?", (mid,))
                conn.execute("DELETE FROM media WHERE id=?", (mid,))
                conn.execute(
                    "INSERT INTO unprocessable_media (station_id, path, filename, error)"
                    " VALUES (?,?,?,?)",
                    (station_id, str(path), row["filename"],
                     "Não foi possível processar o arquivo"))
                done.append({"id": mid, "title": row["title"] or row["filename"]})
    elif do == "clear-extra":
        for mid in media_ids:
            conn.execute(
                "UPDATE media SET amplify=NULL, fade_in=NULL, fade_out=NULL,"
                " cue_in=NULL, cue_out=NULL, length_override=NULL WHERE id=?", (mid,))
            done.append({"id": mid, "title": ""})
    elif do == "clear-computed-autocue":
        for mid in media_ids:
            conn.execute("UPDATE media SET auto_cue='', cue_in=0, cue_out=0 WHERE id=?",
                         (mid,))
            done.append({"id": mid, "title": ""})
    else:
        conn.close()
        raise HTTPException(400, f"Ação em massa desconhecida: {do}")
    conn.commit()
    conn.close()
    return {"success": not errors, "errors": errors, "records": done,
            "files": files_out, "directories": dirs_out,
            "record": new_record, "responseRecord": new_record}


@router.get("/api/station/{station_id}/files/{media_id}")
def file_self(station_id: int, media_id: int,
              user: dict = Depends(require_station_view)):
    """Registro da mídia no formato do modal Editar (links.self)."""
    station = _station_or_404(station_id)
    media = _row_or_404("media", media_id, "Mídia")
    if media["station_id"] != station_id:
        raise HTTPException(404, "Mídia não encontrada")
    conn = get_conn()
    out = _azura_media(station, media, conn)
    conn.close()
    return out


@router.put("/api/station/{station_id}/files/{media_id}")
def file_update(station_id: int, media_id: int, payload: dict,
                user: dict = Depends(require_station_edit)):
    """Salva o modal Editar (campos + extra_metadata achatado)."""
    station = _station_or_404(station_id)
    media = _row_or_404("media", media_id, "Mídia")
    if media["station_id"] != station_id:
        raise HTTPException(404, "Mídia não encontrada")
    flat = dict(payload)
    extra = payload.get("extra_metadata") or {}
    if isinstance(extra, dict):
        flat.update(extra)
    fields = {}
    for key in ("title", "artist", "album", "genre", "lyrics", "isrc"):
        if key in flat:
            fields[key] = str(flat[key] or "")
    for key in ("amplify", "fade_in", "fade_out", "cue_in", "cue_out",
                "length_override", "cross_start_next"):
        if key in flat:
            # null/"" LIMPA (NULL no banco): antes null era ignorado e
            # o valor antigo voltava ao recarregar.
            col = "length_override" if key == "cross_start_next" else key
            if flat[key] is None or flat[key] == "":
                fields[col] = None
            else:
                try:
                    fields[col] = float(flat[key])
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key} inválido")
    # O campo "Nome Arquivo" do diálogo Editar é o "path" (caminho
    # relativo, ex. "Músicas/musica1.mp3") — não "filename". Antes só
    # líamos "filename" e o renomear era ignorado em silêncio.
    new_rel = (flat.get("path") or "").strip().strip("/")
    if new_rel:
        base = media_dir(station["short_name"])
        try:
            cur_rel = str(Path(media["path"]).relative_to(base))
        except ValueError:
            cur_rel = media["filename"]
        if new_rel != cur_rel:
            new_path = base / new_rel
            try:
                new_path.resolve().relative_to(base.resolve())
            except ValueError:
                raise HTTPException(400, "Caminho fora da pasta de mídia")
            new_path.parent.mkdir(parents=True, exist_ok=True)
            if new_path.exists() and str(new_path) != media["path"]:
                raise HTTPException(409, "Já existe um arquivo com esse nome")
            old_path = Path(media["path"])
            if not old_path.exists():
                raise HTTPException(404, "Arquivo não encontrado no disco")
            old_path.rename(new_path)
            move_waveform_sidecars(old_path, new_path)
            fields["filename"] = new_path.name
            fields["path"] = str(new_path)
    else:
        new_name = (flat.get("filename") or "").strip()
        if new_name and new_name != media["filename"]:
            new_name = Path(new_name).name
            old_path = Path(media["path"])
            new_path = old_path.parent / new_name
            if new_path.exists():
                raise HTTPException(409, "Já existe um arquivo com esse nome")
            if not old_path.exists():
                raise HTTPException(404, "Arquivo não encontrado no disco")
            old_path.rename(new_path)
            move_waveform_sidecars(old_path, new_path)
            fields["filename"] = new_name
            fields["path"] = str(new_path)
    if fields:
        conn = get_conn()
        conn.execute("UPDATE media SET " + ", ".join(f"{k}=?" for k in fields)
                     + " WHERE id=?", (*fields.values(), media_id))
        conn.commit()
        conn.close()
    # Campos personalizados do diálogo Editar ({short_name: valor}):
    # antes ignorados — salvar não persistia nada.
    if isinstance(payload.get("custom_fields"), dict):
        import routes as _routes_cf
        _routes_cf.set_media_custom_fields(
            station_id, media_id,
            {"custom_fields": payload["custom_fields"]}, user)
    # Aba "Listas de reprodução" do diálogo Editar: o formulário envia
    # os ids das playlists; antes ignorávamos e a associação não persistia.
    if "playlists" in payload:
        pids = [int(p) for p in (payload.get("playlists") or [])
                if str(p).isdigit()]
        conn = get_conn()
        conn.execute("DELETE FROM playlist_media WHERE media_id=?", (media_id,))
        for pid in pids:
            prow = conn.execute(
                "SELECT id FROM playlists WHERE id=? AND station_id=?",
                (pid, station_id)).fetchone()
            if not prow:
                continue
            pos = conn.execute(
                "SELECT COALESCE(MAX(position), -1) m FROM playlist_media"
                " WHERE playlist_id=?", (pid,)).fetchone()["m"] + 1
            conn.execute(
                "INSERT INTO playlist_media (playlist_id, media_id, position)"
                " VALUES (?,?,?)", (pid, media_id, pos))
        conn.commit()
        conn.close()
    return file_self(station_id, media_id, user)


@router.get("/api/station/{station_id}/files/{media_id}/waveform")
def file_waveform(station_id: int, media_id: int,
                  user: dict = Depends(require_station_view)):
    """Picos da onda (JSON) para o editor do WaveSurfer; null = o navegador
    calcula sozinho a partir do áudio."""
    station = _station_or_404(station_id)
    media = _row_or_404("media", media_id, "Mídia")
    if media["station_id"] != station_id:
        raise HTTPException(404, "Mídia não encontrada")
    cache = Path(media["path"]).parent / (Path(media["path"]).stem + ".waveform.json")
    if cache.exists():
        try:
            data = json.loads(cache.read_text())
            return {"data": data.get("data")}
        except Exception:
            pass
    return {"data": None}


@router.post("/api/station/{station_id}/files/{media_id}/waveform-cache")
def file_waveform_cache(station_id: int, media_id: int, payload: dict,
                        user: dict = Depends(require_station_edit)):
    """Salva os picos calculados no navegador (cache da onda)."""
    station = _station_or_404(station_id)
    media = _row_or_404("media", media_id, "Mídia")
    if media["station_id"] != station_id:
        raise HTTPException(404, "Mídia não encontrada")
    cache = Path(media["path"]).parent / (Path(media["path"]).stem + ".waveform.json")
    try:
        cache.write_text(json.dumps(payload))
    except Exception:
        pass
    return {"status": "saved"}


@router.get("/api/media/{media_id}/download")
def media_download(media_id: int, user: dict = Depends(get_current_user)):
    """Áudio da mídia (prévia do player e botão Baixar do gerenciador)."""
    from autodj import resolve_media_path
    import routes as _routes
    media = _row_or_404("media", media_id, "Mídia")
    if not _routes._can_view_station(user, media["station_id"]):
        raise HTTPException(404, "Mídia não encontrada")
    path = resolve_media_path(media)
    if path is None:
        raise HTTPException(404, "Arquivo não encontrado no disco")
    return FileResponse(path, filename=media["filename"])


# ---------- Upload em partes (Flow.js, igual ao AzuraCast) ----------

def _flow_tmp(station: dict, identifier: str) -> Path:
    folder = media_dir(station["short_name"]).parent / ".flow_tmp" / re.sub(r"[^A-Za-z0-9_-]", "_", identifier)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


async def _flow_upload_bytes(station: dict, request: Request,
                             max_bytes: int = 100 * 1024 * 1024):
    """Upload do FlowUpload do Vue (fallback, intro do mount, Stereo
    Tool): campo `file_data` + parâmetros flow* (chunks de 1 MB).
    Devolve (filename, bytes) no último chunk, ou None nos chunks
    intermediários. Também aceita upload simples (`file`/`art`).
    Antes esses endpoints esperavam só `file`, então o Vue (file_data)
    recebia 422 e o upload nunca acontecia."""
    form = await request.form()
    upload = (form.get("file_data") or form.get("file")
              or form.get("art"))
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "Nenhum arquivo recebido")
    filename = Path(str(form.get("flowFilename")
                        or getattr(upload, "filename", "")
                        or "arquivo")).name
    try:
        chunk_number = int(form.get("flowChunkNumber", 1) or 1)
        total_chunks = int(form.get("flowTotalChunks", 1) or 1)
    except (TypeError, ValueError):
        raise HTTPException(400, "Parâmetros do upload inválidos")
    data = await upload.read()
    if total_chunks <= 1:
        if len(data) > max_bytes:
            raise HTTPException(413, "Arquivo acima do limite de upload")
        return filename, data
    if chunk_number < 1 or chunk_number > total_chunks \
            or total_chunks > 10000:
        raise HTTPException(400, "Parâmetros do upload inválidos")
    tmp = _flow_tmp(station, str(form.get("flowIdentifier", "")))
    received = sum(p.stat().st_size for p in tmp.glob("*")
                   if p.is_file() and p.name != str(chunk_number))
    if received + len(data) > max_bytes:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(413, "Arquivo acima do limite de upload")
    (tmp / str(chunk_number)).write_bytes(data)
    if chunk_number < total_chunks:
        return None
    try:
        parts = []
        for i in range(1, total_chunks + 1):
            part = tmp / str(i)
            if not part.exists():
                raise HTTPException(400, f"Falta o pedaço {i} do upload")
            parts.append(part.read_bytes())
        return filename, b"".join(parts)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@router.get("/api/station/{station_id}/files/upload")
def flow_test_chunk(station_id: int,
                    flowChunkNumber: int = 1,
                    flowIdentifier: str = "",
                    user: dict = Depends(require_station_view)):
    """O Flow.js pergunta antes se o pedaço já existe (retoma upload)."""
    station = _station_or_404(station_id)
    chunk = _flow_tmp(station, flowIdentifier) / str(flowChunkNumber)
    if chunk.exists():
        return JSONResponse({"status": "exists"})
    raise HTTPException(404, "chunk não existe")


@router.post("/api/station/{station_id}/files/upload")
async def flow_upload_chunk(station_id: int, request: Request,
                            user: dict = Depends(require_station_edit)):
    """Recebe um pedaço do Flow.js; no último, monta, VALIDA (extensão,
    tamanho, cota e áudio) num temporário e só então substitui o
    destino — mesmo nome inválido não destrói o arquivo existente."""
    station = _station_or_404(station_id)
    form = await request.form()
    try:
        chunk_number = int(form.get("flowChunkNumber", 1))
        total_chunks = int(form.get("flowTotalChunks", 1))
        total_size = int(form.get("flowTotalSize", 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Parâmetros do upload inválidos")
    if chunk_number < 1 or total_chunks < 1 or chunk_number > total_chunks \
            or total_chunks > 10000:
        raise HTTPException(400, "Parâmetros do upload inválidos")
    identifier = str(form.get("flowIdentifier", ""))
    filename = Path(str(form.get("flowFilename", "arquivo"))).name
    current_dir = str(request.query_params.get("currentDirectory")
                      or form.get("currentDirectory", "") or "")
    upload = form.get("file_data") or form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "Nenhum arquivo recebido")
    dest = _media_subdir(station["short_name"], current_dir) / filename
    # Extensão/tamanho/cota já no 1º pedaço (não recebe GB p/ recusar).
    if total_size > 0:
        try:
            check_audio_upload(station, filename, total_size,
                               media_dir(station["short_name"]),
                               replacing=dest)
        except UploadRejected as exc:
            raise HTTPException(exc.status, exc.message)
    elif Path(filename).suffix.lower() not in {
            ".mp3", ".m4a", ".ogg", ".oga", ".flac", ".wav", ".aac",
            ".opus", ".wma"}:
        raise HTTPException(400, "Formato não aceito (envie áudio)")
    tmp = _flow_tmp(station, identifier)
    chunk_path = tmp / str(chunk_number)
    data = await upload.read()
    # Soma dos pedaços já recebidos + este não passa do limite/cota.
    received = sum(p.stat().st_size for p in tmp.glob("*")
                   if p.is_file() and p.name != str(chunk_number))
    if received + len(data) > max_upload_bytes():
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(413, "Arquivo acima do limite de upload")
    chunk_path.write_bytes(data)
    if chunk_number < total_chunks:
        return {"status": "chunk recebido"}
    assembled = upload_tmp_path(dest)
    try:
        with open(assembled, "wb") as out:
            for i in range(1, total_chunks + 1):
                part = tmp / str(i)
                if not part.exists():
                    raise HTTPException(400, f"Falta o pedaço {i} do upload")
                out.write(part.read_bytes())
        finalize_audio_upload(station, dest, assembled,
                              media_dir(station["short_name"]))
    except UploadRejected as exc:
        raise HTTPException(exc.status, exc.message)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        assembled.unlink(missing_ok=True)
    try:
        row = import_media_file(station, dest)
    except ValueError:
        raise HTTPException(422, "Arquivo não processável — veja em Mídia não processável")
    rel = str(dest.relative_to(media_dir(station["short_name"])))
    return {"status": "ok", "id": row["id"],
            "originalFilename": filename, "uploadedPath": rel}


# ---------------------------------------------------------------------------
# Adaptadores oficiais — recursos da estação (listas, mounts, remotes,
# streamers, webhooks, fila, histórico, ouvintes, relatórios, podcasts,
# SFTP, perfil, marca, logs, controle). Camada 2, após a varredura de todas
# as páginas do painel em 2026-12-09 (decisão do projeto: testar tudo e
# corrigir os erros de solicitação).
# ---------------------------------------------------------------------------

def _dt_params(request: Request, default_row_count: int = 10):
    """Parâmetros de paginação do DataTable oficial."""
    qp = request.query_params
    try:
        row_count = int(qp.get("rowCount", default_row_count) or default_row_count)
    except ValueError:
        row_count = default_row_count
    try:
        current = int(qp.get("current", 1) or 1)
    except ValueError:
        current = 1
    return row_count, max(current, 1), qp.get("searchPhrase") or ""


def _dt_page(rows, row_count: int, current: int, search: str = "",
             keys=()):
    """Pagina + busca simples, no formato {total, rows} do Vue.
    A busca também olha dentro de row["song"] (histórico/fila guardam
    título e artista aninhados; sem isso a pesquisa voltava sempre
    vazia)."""
    if search:
        import unicodedata

        def _norm(v) -> str:
            # Pesquisa sem acento: "Músicas" acha "Musicas" e vice-versa.
            s = unicodedata.normalize("NFKD", str(v or ""))
            return "".join(c for c in s if not unicodedata.combining(c)).lower()

        needle = _norm(search)

        def _match(r):
            for k in keys:
                v = r.get(k)
                if v is None and isinstance(r.get("song"), dict):
                    v = r["song"].get(k)
                if needle in _norm(v):
                    return True
            return False

        rows = [r for r in rows if _match(r)]
    total = len(rows)
    if row_count <= 0:
        return {"total": total, "rows": rows}
    start = (current - 1) * row_count
    return {"total": total, "rows": rows[start:start + row_count]}


def _json_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return [v for v in value.split(",") if v.strip()] if value else []
    return []


def _json_obj(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _to_ts(value):
    """Converte int, 'YYYY-MM-DD HH:MM:SS' ou ISO em timestamp Unix.

    Horas sem fuso no banco são UTC (datetime('now') do SQLite) — antes
    o fromisoformat().timestamp() as lia como hora LOCAL, então numa
    máquina em UTC-3 o connected_on ficava 3 h no futuro e o tempo
    conectado (now - connected_on) dava negativo -> max(0, ...) = 0,
    e a página de Ouvintes mostrava 00:00 para todo mundo conectado
    há menos de 3 h."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _bool(value) -> bool:
    return bool(value)


def _station_tz(station):
    """Fuso da estação (relatórios/CSV agrupam e exibem nele)."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo((station or {}).get("timezone")
                        or "America/Sao_Paulo")
    except Exception:
        return timezone.utc


def _utc_text(ts) -> str:
    return datetime.fromtimestamp(
        int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --- Listas de reprodução -----------------------------------------------

def _azura_playlist(station: dict, row: dict, conn) -> dict:
    pid = row["id"]
    sched = conn.execute(
        "SELECT * FROM schedule WHERE playlist_id=? ORDER BY id",
        (pid,)).fetchall()
    schedule_items = [{
        "id": s["id"],
        "start_time": _text_to_hhmm(s["start_time"]),
        "end_time": _text_to_hhmm(s["end_time"]),
        "start_date": (s["start_date"] or None) if "start_date" in s.keys() else None,
        "end_date": (s["end_date"] or None) if "end_date" in s.keys() else None,
        "days": _dows_to_vue_days(
            [int(d) for d in str(s["days"] or "").split(",") if d.strip()]),
        "loop_once": bool(s["loop_once"]),
        "prevent_requests": bool(s["block_requests"]),
        "reset_queue_at_start": bool(s["reset_queue"]),
        "reset_queue_recursive": bool(s["reset_nested"]),
    } for s in sched]
    n_songs = conn.execute(
        "SELECT COUNT(*) FROM playlist_media WHERE playlist_id=?",
        (pid,)).fetchone()[0]
    total_len = conn.execute(
        "SELECT COALESCE(SUM(m.duration), 0) FROM playlist_media pm"
        " JOIN media m ON m.id=pm.media_id WHERE pm.playlist_id=?",
        (pid,)).fetchone()[0]
    groups = conn.execute(
        "SELECT g.id, g.name FROM playlist_group_members gm"
        " JOIN playlist_groups g ON g.id=gm.group_id"
        " WHERE gm.playlist_id=?", (pid,)).fetchall()
    podcasts = conn.execute(
        "SELECT id, title FROM podcasts WHERE playlist_id=?", (pid,)).fetchall()
    ptype = row.get("type") or "default"
    trigger = int(row.get("trigger_value") or 0)
    backend_opts = _json_list(row.get("backend_options"))
    return {
        "id": pid, "name": row.get("name"), "description": row.get("description"),
        "type": ptype, "source": row.get("source") or "songs",
        "order": row.get("play_order") or "random",
        "remote_url": row.get("remote_url") or None,
        "remote_type": row.get("remote_type") or "stream",
        "remote_buffer": int(row.get("remote_buffer") or 10),
        "is_enabled": _bool(row.get("is_enabled")),
        "is_jingle": _bool(row.get("is_jingle")),
        # trigger_value cru também no GET: sem ele o formulário que lê
        # esse nome abria zerado e salvar apagava o valor guardado.
        "trigger_value": trigger,
        "play_per_songs": trigger if ptype == "once_per_x_songs" else 0,
        "play_per_minutes": (int(row.get("play_per_minutes") or 0)
                             or (trigger if ptype == "once_per_x_minutes" else 0)),
        "play_per_hour_minute": int(row.get("play_per_hour_minute") or 0),
        "weight": int(row.get("weight") or 3),
        "include_in_requests": _bool(row.get("include_in_requests")),
        "include_in_on_demand": _bool(row.get("include_in_on_demand")),
        "backend_options": backend_opts,
        "avoid_duplicates": _bool(row.get("avoid_duplicates")),
        "preserve_queue_on_restart": _bool(row.get("keep_queue")),
        "schedule_items": schedule_items,
        "podcasts": [{"id": p["id"], "title": p["title"]} for p in podcasts],
        "playlists": _playlist_members(conn, pid),
        "num_songs": n_songs,
        "total_length": int(total_len or 0),
        "short_name": re.sub(r"[^a-z0-9]+", "-",
                             (row.get("name") or "").lower()).strip("-"),
        "playlist_groups": [{"id": g["id"], "name": g["name"]} for g in groups],
        "links": {
            "self": f"/api/station/{station['id']}/playlist/{pid}",
            "members": f"/api/station/{station['id']}/playlist/{pid}/members",
            "order": f"/api/station/{station['id']}/playlist/{pid}/order",
            "toggle": f"/api/station/{station['id']}/playlist/{pid}/toggle",
            "empty": f"/api/station/{station['id']}/playlist/{pid}/empty",
            "reshuffle": f"/api/station/{station['id']}/playlist/{pid}/reshuffle",
            "import": f"/api/station/{station['id']}/playlist/{pid}/import",
            "queue": f"/api/station/{station['id']}/playlist/{pid}/queue",
            "applyto": f"/api/station/{station['id']}/playlist/{pid}/applyto",
            "clone": f"/api/station/{station['id']}/playlists/{pid}/clone",
            "export": {
                "pls": f"/api/station/{station['id']}/playlist/{pid}/export/pls",
                "m3u": f"/api/station/{station['id']}/playlist/{pid}/export/m3u",
            },
            "export_config": f"/api/station/{station['id']}/playlist/{pid}/export-config",
        },
    }


def _playlist_members(conn, pid):
    try:
        rows = conn.execute(
            "SELECT pm.member_playlist_id AS id, p.name, pm.weight,"
            " COALESCE(pm.preserve_queue_on_recursive_reset,0) AS keep"
            " FROM playlist_members pm JOIN playlists p"
            " ON p.id=pm.member_playlist_id WHERE pm.playlist_id=?"
            " ORDER BY pm.weight, p.name", (pid,)).fetchall()
    except Exception:
        return []
    return [{"id": r["id"], "name": r["name"], "weight": r["weight"],
             "consecutive_plays": 1, "play_full_cycle": False,
             "preserve_queue_on_recursive_reset": bool(r["keep"]),
             "allowed_requests": "any"} for r in rows]


@router.put("/api/station/{station_id}/playlist/{pid}/members")
def oficial_put_playlist_members(station_id: int, pid: int, payload: dict,
                                 user: dict = Depends(require_station_edit)):
    """Membros da fonte playlists (agrupamento): Vue faz PUT aqui;
    antes 404 e a playlist de grupo nascia vazia pela tela."""
    _station_or_404(station_id)
    conn = get_conn()
    pl = conn.execute("SELECT * FROM playlists WHERE id=? AND station_id=?",
                      (pid, station_id)).fetchone()
    if not pl:
        conn.close()
        raise HTTPException(404, "Playlist não encontrada")
    items = payload.get("playlists") or payload.get("members") or []
    if isinstance(items, dict):
        items = list(items.values())
    conn.execute("DELETE FROM playlist_members WHERE playlist_id=?", (pid,))
    for i, it in enumerate(items):
        keep = 0
        if isinstance(it, (int, str)):
            mid, weight = int(it), i + 1
        elif isinstance(it, dict):
            mid = it.get("id") or it.get("member_playlist_id")
            weight = it.get("weight") or (i + 1)
            keep = 1 if it.get("preserve_queue_on_recursive_reset") else 0
        else:
            continue
        if not mid or int(mid) == pid:
            continue
        m = conn.execute(
            "SELECT id FROM playlists WHERE id=? AND station_id=?",
            (int(mid), station_id)).fetchone()
        if m:
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO playlist_members"
                    " (playlist_id, member_playlist_id, weight,"
                    "  preserve_queue_on_recursive_reset) VALUES (?,?,?,?)",
                    (pid, int(mid), int(weight), keep))
            except Exception:
                conn.execute(
                    "INSERT OR REPLACE INTO playlist_members"
                    " (playlist_id, member_playlist_id, weight) VALUES (?,?,?)",
                    (pid, int(mid), int(weight)))
    conn.commit()
    out = _playlist_members(conn, pid)
    conn.close()
    return {"playlists": out}


def _playlist_payload(payload: dict) -> dict:
    ptype = payload.get("type") or "default"
    out = dict(payload)
    out["play_order"] = payload.get("order") or payload.get("play_order") or "random"
    # Aceita trigger_value direto quando play_per_* não veio (ou veio
    # zerado): é o mesmo valor, só muda o nome no formulário.
    if ptype == "once_per_x_songs":
        out["trigger_value"] = int(payload.get("play_per_songs")
                                   or payload.get("trigger_value") or 0)
    elif ptype == "once_per_x_minutes":
        out["trigger_value"] = int(payload.get("play_per_minutes")
                                   or payload.get("trigger_value") or 0)
        if not out.get("play_per_minutes"):
            out["play_per_minutes"] = out["trigger_value"]
    # Resíduo ao trocar de tipo: play_per_* do tipo antigo segurava a
    # playlist no motor mesmo virando default.
    if ptype != "once_per_x_songs":
        out["play_per_songs"] = 0
    if ptype != "once_per_x_minutes":
        out["play_per_minutes"] = 0
    if ptype not in ("once_per_x_songs", "once_per_x_minutes"):
        out["trigger_value"] = 0
    if "backend_options" in payload and isinstance(payload["backend_options"], list):
        out["backend_options"] = payload["backend_options"]
    # preserve_queue_on_restart (oficial) = keep_queue (motor): sem
    # traduzir, o interruptor nunca salvava.
    if "preserve_queue_on_restart" in payload:
        out["keep_queue"] = 1 if payload["preserve_queue_on_restart"] else 0
    elif "keep_queue" in payload:
        out["keep_queue"] = 1 if payload["keep_queue"] else 0
    return out


@router.get("/api/station/{station_id}/playlists")
def oficial_list_playlists(station_id: int, request: Request,
                           user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM playlists WHERE station_id=? ORDER BY name",
        (station_id,)).fetchall()
    mapped = [_azura_playlist(station, dict(r), conn) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("name", "type"))


@router.post("/api/station/{station_id}/playlists")
def oficial_create_playlist(station_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    created = _routes.create_playlist(station_id, _playlist_payload(payload), user)
    if isinstance(payload.get("schedule_items"), list):
        _save_playlist_schedule(station_id, created["id"],
                                payload["schedule_items"])
    conn = get_conn()
    out = _azura_playlist(station, created, conn)
    conn.close()
    return out


@router.get("/api/station/{station_id}/playlist/{playlist_id}")
def oficial_get_playlist(station_id: int, playlist_id: int,
                         user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM playlists WHERE id=? AND station_id=?",
        (playlist_id, station_id)).fetchone()
    if row is None:
        conn.close()
        raise HTTPException(404, "Lista não encontrada")
    out = _azura_playlist(station, dict(row), conn)
    conn.close()
    return out


@router.put("/api/station/{station_id}/playlist/{playlist_id}")
def oficial_update_playlist(station_id: int, playlist_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    _routes.update_playlist(playlist_id, _playlist_payload(payload), user)
    if isinstance(payload.get("schedule_items"), list):
        _save_playlist_schedule(station_id, playlist_id,
                                payload["schedule_items"])
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM playlists WHERE id=? AND station_id=?",
        (playlist_id, station_id)).fetchone()
    out = _azura_playlist(station, dict(row), conn)
    conn.close()
    return out


@router.delete("/api/station/{station_id}/playlist/{playlist_id}")
def oficial_delete_playlist(station_id: int, playlist_id: int,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    return _routes.delete_playlist(playlist_id, user)


@router.post("/api/station/{station_id}/playlist/{playlist_id}/clone")
@router.post("/api/station/{station_id}/playlists/{playlist_id}/clone")
def oficial_clone_playlist(station_id: int, playlist_id: int,
                           payload: dict | None = None,
                           user: dict = Depends(require_station_edit)):
    """Clona a lista (config, músicas, grupos e agendamento).

    O clone do routes.py (/api/playlists/{id}/clone) inseria em
    schedule SEM station_id (coluna NOT NULL) e devolvia 500 quando a
    lista tinha agendamento; aqui a cópia grava station_id e todas as
    colunas da janela (datas, loop_once, bloqueios)."""
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    src = _row_in_station("playlists", playlist_id, station_id, "Lista")
    payload = payload or {}
    conn = get_conn()
    try:
        cols = [r["name"] for r in conn.execute(
            "PRAGMA table_info(playlists)").fetchall()
            if r["name"] != "id"]
        values = {c: src.get(c) for c in cols}
        values["station_id"] = station_id
        values["name"] = (str(payload.get("name") or "").strip()
                          or f"{src.get('name') or 'Lista'} (cópia)")
        cur = conn.execute(
            f"INSERT INTO playlists ({', '.join(cols)})"
            f" VALUES ({', '.join('?' for _ in cols)})",
            tuple(values[c] for c in cols))
        new_id = cur.lastrowid
        conn.execute(
            "INSERT INTO playlist_media (playlist_id, media_id, position)"
            " SELECT ?, media_id, position FROM playlist_media"
            " WHERE playlist_id=?", (new_id, playlist_id))
        sched_cols = [r["name"] for r in conn.execute(
            "PRAGMA table_info(schedule)").fetchall()
            if r["name"] not in ("id", "playlist_id", "station_id")]
        conn.execute(
            "INSERT INTO schedule (playlist_id, station_id, "
            + ", ".join(sched_cols) + ") SELECT ?, ?, "
            + ", ".join(sched_cols)
            + " FROM schedule WHERE playlist_id=?",
            (new_id, station_id, playlist_id))
        if _table_exists(conn, "playlist_group_members"):
            conn.execute(
                "INSERT OR IGNORE INTO playlist_group_members"
                " (group_id, playlist_id, weight)"
                " SELECT group_id, ?, weight FROM playlist_group_members"
                " WHERE playlist_id=?", (new_id, playlist_id))
        conn.commit()
        row = conn.execute("SELECT * FROM playlists WHERE id=?",
                           (new_id,)).fetchone()
        return _azura_playlist(station, dict(row), conn)
    finally:
        conn.close()


@router.put("/api/station/{station_id}/playlist/{playlist_id}/toggle")
@router.post("/api/station/{station_id}/playlist/{playlist_id}/toggle")
def oficial_toggle_playlist(station_id: int, playlist_id: int,
                            user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    conn.execute("UPDATE playlists SET is_enabled=1-COALESCE(is_enabled,1) WHERE id=?", (playlist_id,))
    conn.commit(); conn.close()
    return {"success": True}


@router.post("/api/station/{station_id}/playlist/{playlist_id}/empty")
def oficial_empty_playlist(station_id: int, playlist_id: int,
                           user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    conn.execute("DELETE FROM playlist_media WHERE playlist_id=?", (playlist_id,))
    conn.commit(); conn.close()
    return {"success": True}


@router.put("/api/station/{station_id}/playlist/{playlist_id}/reshuffle")
@router.post("/api/station/{station_id}/playlist/{playlist_id}/reshuffle")
def oficial_reshuffle_playlist(station_id: int, playlist_id: int,
                               user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    conn.execute("DELETE FROM station_queue WHERE playlist_id=? AND is_played=0", (playlist_id,))
    conn.commit(); conn.close()
    return {"success": True}


@router.get("/api/station/{station_id}/playlist/{playlist_id}/export/{fmt}")
def oficial_export_playlist(station_id: int, playlist_id: int, fmt: str,
                            user: dict = Depends(require_station_view)):
    from fastapi.responses import PlainTextResponse
    _station_or_404(station_id)
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.path, m.title, m.artist, m.duration FROM playlist_media pm"
        " JOIN media m ON m.id=pm.media_id WHERE pm.playlist_id=?"
        " ORDER BY pm.position", (playlist_id,)).fetchall()
    conn.close()
    if fmt == "pls":
        lines = ["[playlist]", f"NumberOfEntries={len(rows)}"]
        for i, r in enumerate(rows, 1):
            lines += [f"File{i}={r['path']}", f"Title{i}={r['artist']} - {r['title']}", f"Length{i}={int(r['duration'] or 0)}"]
        lines.append("Version=2")
        return PlainTextResponse("\n".join(lines), media_type="audio/x-scpls",
                                 headers={"Content-Disposition": "attachment; filename=playlist.pls"})
    lines = ["#EXTM3U"]
    for r in rows:
        lines += [f"#EXTINF:{int(r['duration'] or 0)},{r['artist']} - {r['title']}", str(r["path"])]
    return PlainTextResponse("\n".join(lines), media_type="audio/x-mpegurl",
                             headers={"Content-Disposition": "attachment; filename=playlist.m3u"})


@router.get("/api/station/{station_id}/playlist/{playlist_id}/order")
def oficial_playlist_order(station_id: int, playlist_id: int,
                           user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.id, m.title, m.artist, m.album, m.path"
        " FROM playlist_media pm JOIN media m ON m.id=pm.media_id"
        " WHERE pm.playlist_id=? ORDER BY pm.position", (playlist_id,)).fetchall()
    conn.close()
    return [{"id": r["id"], "media": {
        "id": r["id"], "title": r["title"], "artist": r["artist"],
        "album": r["album"] or "", "path": r["path"],
        "links": {"play": f"/api/media/{r['id']}/play"},
    }} for r in rows]


@router.put("/api/station/{station_id}/playlist/{playlist_id}/order")
def oficial_put_playlist_order(station_id: int, playlist_id: int, payload: dict,
                               user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    order = payload.get("order") or {}
    conn = get_conn()
    for mid, pos in order.items():
        conn.execute("UPDATE playlist_media SET position=? WHERE playlist_id=? AND media_id=?",
                     (int(pos), playlist_id, int(mid)))
    conn.commit(); conn.close()
    return {"success": True, "message": "Ordem da playlist definida."}


@router.get("/api/station/{station_id}/playlist/{playlist_id}/queue")
def oficial_playlist_queue(station_id: int, playlist_id: int,
                           user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    rows = conn.execute(
        "SELECT q.media_id AS id, q.title, q.artist, q.album"
        " FROM station_queue q"
        " WHERE q.playlist_id=? AND q.is_played=0 ORDER BY q.position",
        (playlist_id,)).fetchall()
    conn.close()
    return [{"id": r["id"], "media": {
        "id": r["id"], "title": r["title"], "artist": r["artist"],
        "album": r["album"] or "",
        "links": {"play": f"/api/media/{r['id']}/play"},
    }, "title": r["title"], "artist": r["artist"]} for r in rows]


@router.delete("/api/station/{station_id}/playlist/{playlist_id}/queue")
def oficial_clear_playlist_queue(station_id: int, playlist_id: int,
                                 user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    conn = get_conn()
    conn.execute("DELETE FROM station_queue WHERE playlist_id=? AND is_played=0", (playlist_id,))
    conn.commit(); conn.close()
    return {"success": True, "message": "Fila da playlist limpa."}


@router.get("/api/station/{station_id}/playlist/{playlist_id}/applyto")
def oficial_playlist_applyto(station_id: int, playlist_id: int,
                             user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    return {"directories": []}


@router.put("/api/station/{station_id}/playlist/{playlist_id}/applyto")
def oficial_put_playlist_applyto(station_id: int, playlist_id: int, payload: dict,
                                 user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("playlists", playlist_id, station_id, "Lista")
    dirs = payload.get("directories") or []
    conn = get_conn()
    added = 0
    for d in dirs:
        rows = conn.execute(
            "SELECT id FROM media WHERE station_id=? AND path LIKE ?",
            (station_id, str(d).rstrip("/") + "/%")).fetchall()
        for r in rows:
            cur = conn.execute(
                "INSERT OR IGNORE INTO playlist_media (playlist_id, media_id, position)"
                " VALUES (?,?, (SELECT COALESCE(MAX(position),0)+1 FROM playlist_media WHERE playlist_id=?))",
                (playlist_id, r["id"], playlist_id))
            added += cur.rowcount
    conn.commit(); conn.close()
    return {"success": True, "message": "Playlist aplicada às pastas.", "added": added}


@router.get("/api/station/{station_id}/playlist/{playlist_id}/export-config")
def oficial_export_playlist_config(station_id: int, playlist_id: int,
                                   user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    row = _row_in_station("playlists", playlist_id, station_id, "Lista")
    conn = get_conn()
    out = _azura_playlist(station, row, conn)
    conn.close()
    return out


@router.get("/api/station/{station_id}/playlists/schedule")
def oficial_playlists_schedule(station_id: int, request: Request,
                               user: dict = Depends(require_station_view)):
    """Aba "Visualizar agendamento" das Listas: eventos do FullCalendar
    com as agendas das listas (?start=&end= em ISO).

    Antes devolvia uma DataTable de listas — o FullCalendar esperava um
    array de eventos e a aba ficava vazia.
    """
    from schedule import calendar_events
    station = _station_or_404(station_id)
    conn = get_conn()
    cache = {}
    events = []
    for row, item, start_dt, end_dt in calendar_events(
            station_id, "playlist",
            request.query_params.get("start"),
            request.query_params.get("end")):
        pid = row["id"]
        if pid not in cache:
            cache[pid] = _azura_playlist(station, dict(row), conn)
        pl = cache[pid]
        events.append({
            "id": pid, "title": pl.get("name"), "type": "playlist",
            "start": start_dt.isoformat(), "end": end_dt.isoformat(),
            "edit_url": f"/api/station/{station_id}/playlist/{pid}",
            "source": pl.get("source") or "songs",
            "order": pl.get("order") or "random",
            "playlist_type": pl.get("type") or "default",
            "play_per_songs": pl.get("play_per_songs") or 0,
            "play_per_minutes": pl.get("play_per_minutes") or 0,
            "play_per_hour_minute": pl.get("play_per_hour_minute") or 0,
            "weight": pl.get("weight") or 3,
            "is_jingle": bool(pl.get("is_jingle")),
            "include_in_on_demand": bool(pl.get("include_in_on_demand")),
            "avoid_duplicates": bool(pl.get("avoid_duplicates")),
            # Grupos de listas: nosso motor não cobre agenda de grupo —
            # o evento aparece como agenda própria da lista.
            "plays_via_group_schedule": False,
            "members": [],
            "num_songs": pl.get("num_songs"),
            "total_length": pl.get("total_length"),
            "remote_url": pl.get("remote_url"),
            "remote_type": pl.get("remote_type"),
        })
    conn.close()
    return events


@router.get("/api/station/{station_id}/streamers/schedule")
def oficial_streamers_schedule(station_id: int, request: Request,
                               user: dict = Depends(require_station_view)):
    """Aba "Visualizar agendamento" dos DJs: eventos do FullCalendar com
    as agendas dos DJs (?start=&end= em ISO). Antes o endpoint nem
    existia — a aba ficava vazia.
    """
    from schedule import calendar_events
    station = _station_or_404(station_id)
    conn = get_conn()
    cache = {}
    events = []
    for row, item, start_dt, end_dt in calendar_events(
            station_id, "streamer",
            request.query_params.get("start"),
            request.query_params.get("end")):
        sid = row["id"]
        if sid not in cache:
            cache[sid] = _azura_streamer(station, dict(row), conn)
        dj = cache[sid]
        events.append({
            "id": sid, "title": dj.get("display_name"), "type": "streamer",
            "start": start_dt.isoformat(), "end": end_dt.isoformat(),
            "edit_url": f"/api/station/{station_id}/streamer/{sid}",
            "streamer_username": dj.get("streamer_username"),
            "comments": dj.get("comments"),
            "has_custom_art": bool(dj.get("has_custom_art")),
            "art": dj.get("art"),
        })
    conn.close()
    return events


@router.get("/api/station/{station_id}/playlists/export-config")
def oficial_playlists_export(station_id: int,
                             user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM playlists WHERE station_id=? ORDER BY id",
        (station_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["schedule_items"] = [dict(s) for s in conn.execute(
            "SELECT * FROM schedule WHERE playlist_id=?", (d["id"],)).fetchall()]
        out.append(d)
    conn.close()
    return {"playlists": out}


@router.post("/api/station/{station_id}/playlists/import-config")
def oficial_playlists_import(station_id: int, payload: dict,
                             user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    items = payload.get("playlists") or []
    created = 0
    for item in items:
        if not item.get("name"):
            continue
        row = _routes.create_playlist(station_id, _playlist_payload(item), user)
        if isinstance(item.get("schedule_items"), list):
            _save_playlist_schedule(station_id, row["id"],
                                    item["schedule_items"])
        created += 1
    return {"success": True, "message": f"{created} lista(s) importada(s)."}


# --- Mounts (pontos de montagem) ------------------------------------------

def _azura_mount(station: dict, row: dict) -> dict:
    # Ouvintes reais deste mount (sessões abertas registradas com
    # stream=/listen/<apelido><mount>): antes era sempre 0.
    listeners_total = listeners_unique = 0
    try:
        import routes as _routes
        mount_name = _routes._normalize_mount_name(row.get("name"))
        conn = get_conn()
        r = conn.execute(
            "SELECT COUNT(*) AS total,"
            " COUNT(DISTINCT ip_hash) AS uniq FROM listeners"
            " WHERE station_id=? AND disconnected_at IS NULL"
            " AND stream=?",
            (station["id"],
             f"/listen/{station['short_name']}{mount_name}")).fetchone()
        conn.close()
        if r:
            listeners_total = int(r["total"] or 0)
            listeners_unique = int(r["uniq"] or 0)
    except Exception:
        pass
    intro_path = row.get("intro_path") or None
    return {
        "id": row["id"], "name": row.get("name"),
        "display_name": row.get("display_name") or row.get("name"),
        "is_visible_on_public_pages": _bool(
            row.get("is_visible_on_public_pages")
            if row.get("is_visible_on_public_pages") is not None
            else row.get("is_public")),
        "is_default": _bool(row.get("is_default")),
        "is_public": _bool(row.get("is_public")),
        "fallback_mount": row.get("fallback_mount") or None,
        "relay_url": row.get("relay_url") or None,
        "authhash": row.get("authhash") or None,
        "max_listener_duration": int(row.get("max_listener_duration") or 0),
        "enable_autodj": _bool(row.get("enable_autodj")
                               if row.get("enable_autodj") is not None
                               else 1),
        "autodj_format": row.get("format") or "mp3",
        "autodj_bitrate": int(row.get("bitrate") or 128),
        "custom_listen_url": row.get("custom_listen_url") or None,
        "frontend_config": row.get("frontend_config") or None,
        # Sem intro_path/links.intro o formulário mostrava "tem intro"
        # sempre (undefined !== null) e o upload/download/clear do
        # intro não tinha URL para chamar.
        "intro_path": intro_path,
        "listeners_unique": listeners_unique,
        "listeners_total": listeners_total,
        "links": {
            "self": f"/api/station/{station['id']}/mount/{row['id']}",
            "intro": f"/api/station/{station['id']}/mount/{row['id']}/intro",
            "listen": (row.get("custom_listen_url")
                       or f"/listen/{station['short_name']}"
                          f"{row.get('name') or ''}"),
        },
    }


def _mount_payload(payload: dict) -> dict:
    out = dict(payload)
    if "autodj_format" in payload:
        out["format"] = payload["autodj_format"]
    if "autodj_bitrate" in payload:
        out["bitrate"] = payload["autodj_bitrate"]
    # is_visible_on_public_pages é campo próprio (o formulário manda
    # os dois; antes, com is_public presente, o visível era ignorado).
    for key in ("is_public", "is_visible_on_public_pages", "is_default",
                "enable_autodj"):
        if key in out:
            out[key] = 1 if out[key] else 0
    if out.get("bitrate") is not None:
        try:
            out["bitrate"] = int(out["bitrate"])
        except (TypeError, ValueError):
            pass
    # Campos de texto que o formulário limpa com null: grava "".
    for key in ("authhash", "frontend_config", "custom_listen_url",
                "relay_url", "fallback_mount", "display_name"):
        if key in out and out[key] is None:
            out[key] = ""
    out.pop("intro_file", None)
    return out


def _attach_mount_intro(station: dict, mount_id: int, intro_file) -> bool:
    """Intro enviado antes de criar o mount (POST mounts/intro): move
    o temporário para mount_intros/<id>.<ext> e grava intro_path
    relativo à pasta da estação (formato que o motor lê)."""
    from routes import DATA_DIR
    uploaded = ""
    if isinstance(intro_file, dict):
        uploaded = intro_file.get("uploadedPath") or ""
    elif isinstance(intro_file, str):
        uploaded = intro_file
    if not uploaded:
        return False
    src = (DATA_DIR / uploaded).resolve()
    if DATA_DIR.resolve() not in src.parents or not src.exists():
        return False
    ext = src.suffix.lower() or ".mp3"
    dest_dir = DATA_DIR / "stations" / station["short_name"] / "mount_intros"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{mount_id}{ext}"
    for old in dest_dir.glob(f"{mount_id}.*"):
        if old != dest:
            old.unlink(missing_ok=True)
    if src != dest:
        shutil.move(str(src), str(dest))
    conn = get_conn()
    conn.execute("UPDATE mount_points SET intro_path=? WHERE id=?",
                 (f"mount_intros/{dest.name}", mount_id))
    conn.commit()
    conn.close()
    return True


@router.get("/api/station/{station_id}/mounts")
def oficial_list_mounts(station_id: int, request: Request,
                        user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM mount_points WHERE station_id=? ORDER BY is_default DESC, name",
        (station_id,)).fetchall()
    mapped = [_azura_mount(station, dict(r)) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("name", "display_name"))


@router.post("/api/station/{station_id}/mounts")
def oficial_create_mount(station_id: int, payload: dict,
                         user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station mounts")
    created = _routes.create_mount(station_id, _mount_payload(payload), user)
    if payload.get("intro_file"):
        _attach_mount_intro(station, created["id"], payload["intro_file"])
        created = _row_in_station("mount_points", created["id"],
                                  station_id, "Mount")
    return _azura_mount(station, created)


@router.get("/api/station/{station_id}/mount/{mount_id}")
def oficial_get_mount(station_id: int, mount_id: int,
                      user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    row = _row_in_station("mount_points", mount_id, station_id, "Mount")
    return _azura_mount(station, row)


@router.put("/api/station/{station_id}/mount/{mount_id}")
def oficial_update_mount(station_id: int, mount_id: int, payload: dict,
                         user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station mounts")
    _row_in_station("mount_points", mount_id, station_id, "Mount")
    updated = _routes.update_mount(mount_id, _mount_payload(payload), user)
    if payload.get("intro_file"):
        _attach_mount_intro(station, mount_id, payload["intro_file"])
        updated = _row_in_station("mount_points", mount_id,
                                  station_id, "Mount")
    return _azura_mount(station, updated)


@router.delete("/api/station/{station_id}/mount/{mount_id}")
def oficial_delete_mount(station_id: int, mount_id: int,
                         user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station mounts")
    _row_in_station("mount_points", mount_id, station_id, "Mount")
    return _routes.delete_mount(mount_id, user)


@router.get("/api/station/{station_id}/mounts/intro")
def oficial_mount_intro(station_id: int,
                        user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    return {"intro": None}


@router.post("/api/station/{station_id}/mounts/intro")
async def oficial_upload_mount_intro_new(
        station_id: int, request: Request,
        user: dict = Depends(require_station_edit)):
    """Intro antes de criar o mount: guarda temporário e devolve o
    caminho, que o formulário reenvia como intro_file na criação.
    Antes só existia o GET e o upload do Vue recebia 405."""
    from routes import DATA_DIR
    import uuid
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station mounts")
    got = await _flow_upload_bytes(station, request)
    if got is None:
        return {"status": "chunk recebido"}
    filename, data = got
    ext = Path(filename).suffix.lower()
    if ext not in {".mp3", ".m4a", ".ogg", ".flac", ".wav", ".aac",
                   ".opus"}:
        raise HTTPException(400, "Envie um arquivo de áudio para o intro")
    dest_dir = DATA_DIR / "stations" / station["short_name"] / "mount_intros"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"_tmp_{uuid.uuid4().hex[:12]}{ext}"
    (dest_dir / name).write_bytes(data)
    return {"originalFilename": filename,
            "uploadedPath": f"stations/{station['short_name']}"
                            f"/mount_intros/{name}"}


def _mount_intro_file(station: dict, row: dict):
    from routes import DATA_DIR
    intro = (row.get("intro_path") or "").strip()
    if not intro:
        return None
    candidate = Path(intro)
    if not candidate.is_absolute():
        candidate = DATA_DIR / "stations" / station["short_name"] / candidate
    candidate = candidate.resolve()
    if DATA_DIR.resolve() not in candidate.parents:
        return None
    return candidate if candidate.is_file() else None


@router.post("/api/station/{station_id}/mount/{mount_id}/intro")
async def oficial_upload_mount_intro(
        station_id: int, mount_id: int, request: Request,
        user: dict = Depends(require_station_edit)):
    """Intro de mount existente (links.intro): sobe e já anexa."""
    from routes import DATA_DIR
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station mounts")
    _row_in_station("mount_points", mount_id, station_id, "Mount")
    got = await _flow_upload_bytes(station, request)
    if got is None:
        return {"status": "chunk recebido"}
    filename, data = got
    ext = Path(filename).suffix.lower()
    if ext not in {".mp3", ".m4a", ".ogg", ".flac", ".wav", ".aac",
                   ".opus"}:
        raise HTTPException(400, "Envie um arquivo de áudio para o intro")
    dest_dir = DATA_DIR / "stations" / station["short_name"] / "mount_intros"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{mount_id}{ext}"
    dest.write_bytes(data)
    for old in dest_dir.glob(f"{mount_id}.*"):
        if old != dest:
            old.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE mount_points SET intro_path=? WHERE id=?",
                 (f"mount_intros/{dest.name}", mount_id))
    conn.commit()
    conn.close()
    return {"originalFilename": filename,
            "uploadedPath": f"stations/{station['short_name']}"
                            f"/mount_intros/{dest.name}"}


@router.get("/api/station/{station_id}/mount/{mount_id}/intro")
def oficial_download_mount_intro(station_id: int, mount_id: int,
                                 user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    row = _row_in_station("mount_points", mount_id, station_id, "Mount")
    path = _mount_intro_file(station, row)
    if path is None:
        raise HTTPException(404, "Sem arquivo de intro")
    return FileResponse(path, filename=path.name)


@router.delete("/api/station/{station_id}/mount/{mount_id}/intro")
def oficial_delete_mount_intro(station_id: int, mount_id: int,
                               user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station mounts")
    row = _row_in_station("mount_points", mount_id, station_id, "Mount")
    path = _mount_intro_file(station, row)
    if path is not None:
        path.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE mount_points SET intro_path='' WHERE id=?",
                 (mount_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


# --- Relays (remotes) -------------------------------------------------------

def _azura_remote(station: dict, row: dict, show_secrets: bool = False) -> dict:
    # Senhas do relay só para quem gerencia remotes (show_secrets);
    # viewer/sem permissão recebe None — antes a lista e o GET
    # devolviam admin_password/source_password reais para qualquer
    # usuário com view na estação.
    return {
        "id": row["id"], "display_name": row.get("display_name"),
        # Aliases name/bitrate: formulário que lê esses nomes abria
        # vazio e salvar não gravava nome/bitrate do remoto.
        "name": row.get("display_name"),
        "is_visible_on_public_pages": _bool(row.get("is_visible_on_public_pages")),
        "type": row.get("type") or "icecast",
        "is_editable": _bool(row.get("is_editable")),
        "enable_autodj": _bool(row.get("enable_autodj")),
        "autodj_format": row.get("autodj_format") or "mp3",
        "autodj_bitrate": int(row.get("autodj_bitrate") or 128),
        "bitrate": int(row.get("autodj_bitrate") or 128),
        "custom_listen_url": row.get("custom_listen_url") or None,
        "url": row.get("url"), "mount": row.get("mount") or None,
        "admin_password": (row.get("admin_password") or None)
        if show_secrets else None,
        "source_port": row.get("source_port"),
        "source_mount": row.get("source_mount") or None,
        "source_username": row.get("source_username") or None,
        "source_password": (row.get("source_password") or None)
        if show_secrets else None,
        "is_public": _bool(row.get("is_public")),
        "listeners_unique": int(row.get("listeners_unique") or 0),
        "listeners_total": int(row.get("listeners_total") or 0),
        "links": {"self": f"/api/station/{station['id']}/remote/{row['id']}"},
    }


def _remote_payload(payload: dict) -> dict:
    """Traduz aliases do formulário (name/bitrate/format) para as
    colunas do remoto e normaliza tipos — sem isso editar nome ou
    bitrate do remoto não salvava (routes só conhece display_name/
    autodj_bitrate)."""
    out = dict(payload or {})
    if out.get("name") is not None and not out.get("display_name"):
        out["display_name"] = out["name"]
    if out.get("bitrate") is not None and out.get("autodj_bitrate") is None:
        out["autodj_bitrate"] = out["bitrate"]
    if out.get("format") is not None and not out.get("autodj_format"):
        out["autodj_format"] = out["format"]
    if out.get("autodj_bitrate") is not None:
        try:
            out["autodj_bitrate"] = int(out["autodj_bitrate"])
        except (TypeError, ValueError):
            out.pop("autodj_bitrate", None)
    for key in ("is_visible_on_public_pages", "enable_autodj", "is_public"):
        if key in out:
            out[key] = 1 if out[key] else 0
    return out


@router.get("/api/station/{station_id}/remotes")
def oficial_list_remotes(station_id: int, request: Request,
                         user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM station_remotes WHERE station_id=? ORDER BY display_name",
        (station_id,)).fetchall()
    show = _can_see_secrets(user, station_id, "manage station remotes")
    mapped = [_azura_remote(station, dict(r), show_secrets=show)
              for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("display_name", "url"))


@router.post("/api/station/{station_id}/remotes")
def oficial_create_remote(station_id: int, payload: dict,
                          user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station remotes")
    created = _routes.create_remote(station_id, _remote_payload(payload), user)
    # routes devolve sem senhas (_public_remote); relê a linha para o
    # formulário de quem gerencia mostrar o que acabou de salvar.
    row = _row_in_station("station_remotes", created["id"], station_id,
                          "Relay")
    return _azura_remote(station, row, show_secrets=True)


@router.get("/api/station/{station_id}/remote/{remote_id}")
def oficial_get_remote(station_id: int, remote_id: int,
                       user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    row = _row_in_station("station_remotes", remote_id, station_id, "Relay")
    show = _can_see_secrets(user, station_id, "manage station remotes")
    return _azura_remote(station, row, show_secrets=show)


@router.put("/api/station/{station_id}/remote/{remote_id}")
def oficial_update_remote(station_id: int, remote_id: int, payload: dict,
                          user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station remotes")
    _row_in_station("station_remotes", remote_id, station_id, "Relay")
    _routes.update_remote(remote_id, _remote_payload(payload), user)
    row = _row_in_station("station_remotes", remote_id, station_id, "Relay")
    return _azura_remote(station, row, show_secrets=True)


@router.delete("/api/station/{station_id}/remote/{remote_id}")
def oficial_delete_remote(station_id: int, remote_id: int,
                          user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station remotes")
    _row_in_station("station_remotes", remote_id, station_id, "Relay")
    return _routes.delete_remote(remote_id, user)


# --- Streamers (DJs) ---------------------------------------------------------

def _azura_streamer(station: dict, row: dict, conn) -> dict:
    sched = conn.execute(
        "SELECT * FROM streamer_schedule WHERE streamer_id=? ORDER BY id",
        (row["id"],)).fetchall() if _table_exists(conn, "streamer_schedule") else []
    return {
        "id": row["id"], "streamer_username": row.get("username"),
        # Alias username: sem ele o formulário que lê esse nome abria
        # com o usuário do DJ vazio.
        "username": row.get("username"),
        "streamer_password": None,
        "display_name": row.get("display_name") or row.get("username"),
        "comments": row.get("comments") or None,
        "is_active": _bool(row.get("is_enabled")),
        "enforce_schedule": _bool(row.get("enforce_schedule")),
        "reactivate_at": (row.get("reactivate_at") or None),
        "schedule_items": _streamer_schedule_items(sched),
        "art": (f"/api/station/{station['id']}/streamers/art/{row['id']}"
                if row.get("art_path") else None),
        "has_custom_art": bool(row.get("art_path")),
        "links": {
            "self": f"/api/station/{station['id']}/streamer/{row['id']}",
            "art": (f"/api/station/{station['id']}/streamers/art/{row['id']}"
                    if row.get("art_path") else None),
            "broadcasts": f"/api/station/{station['id']}/streamer/{row['id']}/broadcasts",
            "broadcasts_batch": f"/api/station/{station['id']}/streamer/{row['id']}/broadcasts/batch",
        },
    }


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _hhmm_to_text(value):
    """1000 / '10:00' / '10:00:00' -> '10:00' (formato do banco)."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        v = int(value)
        return f"{v // 100:02d}:{v % 100:02d}"
    s = str(value).strip()
    if ":" in s:
        h, m = s.split(":")[:2]
        try:
            return f"{int(h):02d}:{int(m):02d}"
        except ValueError:
            return ""
    if s.isdigit():
        v = int(s)
        return f"{v // 100:02d}:{v % 100:02d}"
    return ""


def _text_to_hhmm(value):
    """'10:00' -> 1000 (formato que o painel oficial usa)."""
    if value is None:
        return None
    s = str(value).strip()
    if ":" in s:
        try:
            h, m = s.split(":")[:2]
            return int(h) * 100 + int(m)
        except ValueError:
            return None
    if s.isdigit():
        return int(s)
    return None


def _vue_day_to_dow(d):
    """Dia da PLAYLIST: identidade.

    O Vue oficial usa ISO 1=seg .. 7=dom e o motor lê schedule.days
    com isoweekday() (autodj: 1=seg .. 7=dom) — gravar convertido
    (dom=0) fazia o domingo nunca tocar. Único desvio da identidade:
    0 legado (gravado pela conversão antiga) normaliza para 7, senão
    agendas antigas de domingo sumiriam na leitura/ao ressalvar."""
    try:
        d = int(d)
    except (TypeError, ValueError):
        return None
    if d == 0:
        return 7
    if 1 <= d <= 7:
        return d
    return None


def _dow_to_vue_day(dow):
    """Dia da PLAYLIST no banco (ISO 1=seg .. 7=dom) -> painel:
    identidade (0 legado = domingo = 7, ver _vue_day_to_dow)."""
    try:
        dow = int(dow)
    except (TypeError, ValueError):
        return None
    if dow == 0:
        return 7
    if 1 <= dow <= 7:
        return dow
    return None


def _vue_day_to_streamer_dow(d):
    """Dia do DJ: painel (1=seg .. 7=dom) -> banco streamer_schedule
    (0=dom .. 6=sab). NÃO é identidade de propósito: o motor
    (autodj.streamer_schedule_ok) lê day_of_week como 0=dom..6=sab;
    mudar aqui sem mudar o motor (outra frente) quebraria a agenda
    do DJ. Manter como está."""
    try:
        d = int(d)
    except (TypeError, ValueError):
        return None
    if 1 <= d <= 7:
        return d % 7
    if d == 0:
        return 0
    return None


def _streamer_dow_to_vue_day(dow):
    """Banco do DJ (0=dom .. 6=sab) -> painel (1=seg .. 7=dom)."""
    try:
        dow = int(dow)
    except (TypeError, ValueError):
        return None
    if dow == 0:
        return 7
    if 1 <= dow <= 7:
        return dow
    return None


def _streamer_schedule_items(rows):
    """Linhas do banco -> itens no formato do painel oficial, agrupando
    por janela (mesmo horário e mesmas datas). Sem dias = todos os dias."""
    groups = {}
    for s in rows:
        d = dict(s)
        key = (d.get("start_time"), d.get("end_time"),
               d.get("start_date"), d.get("end_date"))
        groups.setdefault(key, []).append(d.get("day_of_week"))
    items = []
    for (start, end, sd, ed), dows in groups.items():
        # DJ: banco 0=dom..6=sab (motor), painel 1=seg..7=dom.
        vue_days = sorted({d for d in
                           (_streamer_dow_to_vue_day(x) for x in dows)
                           if d is not None})
        if len(vue_days) == 7:
            vue_days = []
        items.append({
            "start_time": _text_to_hhmm(start),
            "end_time": _text_to_hhmm(end),
            "start_date": sd or None,
            "end_date": ed or None,
            "days": vue_days,
        })
    return items


def _dows_to_vue_days(dows):
    """Dias da playlist no banco (ISO 1=seg .. 7=dom) -> painel:
    identidade. Todos os 7 dias = lista vazia (em branco = todos)."""
    vue_days = sorted({d for d in (_dow_to_vue_day(x) for x in dows)
                       if d is not None})
    if len(vue_days) == 7:
        return []
    return vue_days


def _save_playlist_schedule(station_id: int, playlist_id: int, items):
    """Agenda da lista: substitui as janelas antigas. Aceita o formato do
    painel oficial: {start_time: 1000, end_time: 1200, start_date, end_date,
    days: [1..7], loop_once, prevent_requests, reset_queue_at_start,
    reset_queue_recursive} — dias vazios = todos os dias."""
    conn = get_conn()
    conn.execute("DELETE FROM schedule WHERE playlist_id=?", (playlist_id,))
    for it in items or []:
        if not isinstance(it, dict):
            continue
        start = _hhmm_to_text(it.get("start_time"))
        end = _hhmm_to_text(it.get("end_time"))
        if not start or not end:
            continue
        days = it.get("days") or []
        if isinstance(days, (str, int)):
            days = [days]
        # Playlist: identidade ISO (1=seg..7=dom), igual ao motor.
        dows = sorted({d for d in (_vue_day_to_dow(x) for x in days)
                       if d is not None})
        if not dows:
            dows = list(range(1, 8))
        sd = it.get("start_date") or ""
        ed = it.get("end_date") or ""
        conn.execute(
            "INSERT INTO schedule (playlist_id, station_id, start_time,"
            " end_time, days, start_date, end_date, loop_once,"
            " block_requests, reset_queue, reset_nested)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (playlist_id, station_id, start, end,
             ",".join(str(d) for d in dows),
             str(sd)[:10] if sd else "", str(ed)[:10] if ed else "",
             1 if it.get("loop_once") else 0,
             1 if it.get("prevent_requests") else 0,
             1 if it.get("reset_queue_at_start") else 0,
             1 if it.get("reset_queue_recursive") else 0))
    conn.commit()
    conn.close()


def _save_streamer_schedule(streamer_id: int, items):
    """Agenda do DJ (janelas dia/hora): substitui as janelas antigas.
    Aceita o formato do painel oficial: {start_time: 1000, end_time: 1200,
    start_date, end_date, days: [1..7]} — dias vazios = todos os dias."""
    conn = get_conn()
    conn.execute("DELETE FROM streamer_schedule WHERE streamer_id=?",
                 (streamer_id,))
    for it in items or []:
        if not isinstance(it, dict):
            continue
        start = _hhmm_to_text(it.get("start_time"))
        end = _hhmm_to_text(it.get("end_time"))
        if not start or not end:
            continue
        days = it.get("days") or []
        if isinstance(days, (str, int)):
            days = [days]
        # DJ: banco 0=dom..6=sab, como streamer_schedule_ok lê.
        dows = sorted({d for d in
                       (_vue_day_to_streamer_dow(x) for x in days)
                       if d is not None})
        if not dows:
            dows = list(range(7))
        sd = it.get("start_date") or None
        ed = it.get("end_date") or None
        sd = str(sd)[:10] if sd else None
        ed = str(ed)[:10] if ed else None
        for dow in dows:
            conn.execute(
                "INSERT INTO streamer_schedule (streamer_id, day_of_week,"
                " start_time, end_time, start_date, end_date)"
                " VALUES (?,?,?,?,?,?)",
                (streamer_id, dow, start, end, sd, ed))
    conn.commit()
    conn.close()


def _streamer_payload(payload: dict) -> dict:
    out = dict(payload)
    if "streamer_username" in payload:
        out["username"] = payload["streamer_username"]
    if "streamer_password" in payload:
        out["password"] = payload["streamer_password"]
    if "is_active" in payload:
        out["is_enabled"] = payload["is_active"]
    return out


def _source_port():
    """Porta do encoder/DJ (ouvinte TCP cru, 8001 por padrão)."""
    try:
        from source import SOURCE_PORT
        return int(SOURCE_PORT)
    except Exception:
        return 8001


def _public_ip(fresh: bool = False):
    """IP para conectar direto, igual nas duas páginas de conexão.

    fresh=True (cartão de conexão): confere o IP na hora, sempre, sem
    usar cache — é o que foi pedido. Se a consulta falhar, cai
    para o IP em cache ou para o IP da máquina sem ser loopback.
    fresh=False (info do servidor): usa o cache e só dispara uma
    conferência em segundo plano quando ele está velho.
    Sem ele o cartão do SFTP ficava com `connectionIp: None` e não
    mostrava IP nenhum.
    """
    ip = None
    try:
        import routes as _routes
        cache = _routes._server_info_cache
        if fresh:
            ip = _routes._refresh_public_ip(timeout=2)
        else:
            if (not cache.get("public_ip")
                    and time.time() - cache.get("at", 0) > 600):
                threading.Thread(target=_routes._refresh_public_ip,
                                 daemon=True).start()
            ip = cache.get("public_ip")
        if not ip:
            for cand in _routes._machine_ips():
                if cand and not cand.startswith("127.") and cand != "::1":
                    ip = cand
                    break
    except Exception:
        ip = None
    return ip


def _forwarded_host_port(request):
    """Host/porta como o usuário vê por fora do proxy/túnel.

    O proxy reescreve o Host para localhost:8000 e o uvicorn não usa
    X-Forwarded-Host, então request.base_url vira https://localhost:8000
    — foi isso que fez o BUTT tentar a porta errada. Quando o proxy
    manda X-Forwarded-Host (ou Forwarded: host=...), ele é o endereço
    certo. Devolve (host, port, scheme)."""
    headers = request.headers
    scheme = (headers.get("x-forwarded-proto") or request.url.scheme
              or "http").split(",")[0].strip().lower()
    if scheme not in ("http", "https"):
        scheme = request.url.scheme or "http"
    fwd = (headers.get("x-forwarded-host")
           or headers.get("x-original-host") or "")
    if not fwd:
        m = re.search(r'host="?([^";,\s]+)"?',
                      headers.get("forwarded") or "", re.I)
        if m:
            fwd = m.group(1)
    if fwd:
        host = fwd.split(",")[0].strip()
    else:
        # Acesso direto, sem proxy: a porta é a da URL (ex.: 8000 local).
        return (request.url.hostname or "localhost",
                request.url.port or (443 if scheme == "https" else 80),
                scheme)
    port = None
    if host.startswith("["):
        end = host.find("]")
        if end != -1 and host[end + 1:].startswith(":"):
            try:
                port = int(host[end + 2:])
            except ValueError:
                pass
            host = host[:end + 1]
    elif ":" in host:
        h, _, p = host.rpartition(":")
        try:
            port = int(p)
            host = h
        except ValueError:
            pass
    if port is None:
        port = 443 if scheme == "https" else 80
    return host, port, scheme


def _connection_server_url(request):
    """URL do painel respeitando base_url/prefer_browser_url/
    always_use_ssl (Configurações gerais)."""
    return resolve_base_url(request)


def _connection_host(request):
    """IP público para conectar (SFTP e encoder).

    Foi pedido o IP de volta (não o nome do host) e quer que ele
    seja verificado sempre, a cada abertura da página — sem cache
    longo. Por isso aqui a consulta é síncrona e fresca; se falhar,
    cai para o host do proxy.
    """
    return _public_ip(fresh=True) or _forwarded_host_port(request)[0]



def _dj_mount_point(station):
    """Ponto de montagem do DJ: "/" como no AzuraCast oficial (a porta
    e o usuário identificam a rádio), salvo se o dono definiu outro."""
    return station.get("dj_mount_point") or "/"


@router.get("/api/station/{station_id}/vue/streamers")
def oficial_vue_streamers(station_id: int, request: Request,
                          user: dict = Depends(require_station_view)):
    from source import SOURCE_PORT
    station = _station_or_404(station_id)
    # Porta do encoder de verdade (socket TCP cru, 8001): o BUTT manda o
    # áudio sem framing HTTP e o uvicorn (8000) fecha essa conexão — por
    # isso a porta do cartão era a do painel, não a do encoder.
    return {
        "recordStreams": _bool(station.get("record_live")),
        "connectionServerUrl": _connection_server_url(request),
        "connectionStreamPort": int(station.get("dj_port") or SOURCE_PORT),
        "connectionIp": _connection_host(request),
        "connectionDjMountPoint": _dj_mount_point(station),
    }


@router.get("/api/station/{station_id}/streamers")
def oficial_list_streamers(station_id: int, request: Request,
                           user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM streamers WHERE station_id=? ORDER BY display_name",
        (station_id,)).fetchall()
    mapped = [_azura_streamer(station, dict(r), conn) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search,
                    keys=("streamer_username", "display_name"))


@router.post("/api/station/{station_id}/streamers")
def oficial_create_streamer(station_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station streamers")
    created = _routes.create_streamer(station_id, _streamer_payload(payload), user)
    if isinstance(created, dict):
        created.pop("password_hash", None)
    # Foto enviada antes de criar (aba Arte): move o arquivo temporário
    # para a foto definitiva do DJ.
    art = payload.get("artwork_file") or {}
    if isinstance(art, dict) and art.get("uploadedPath"):
        _attach_streamer_art_file(station, created["id"],
                                  art["uploadedPath"])
    _save_streamer_schedule(created["id"], payload.get("schedule_items"))
    conn = get_conn()
    out = _azura_streamer(station, _row_or_404("streamers", created["id"],
                                               "DJ"), conn)
    conn.close()
    if isinstance(created, dict) and created.get("password"):
        # Senha mostrada uma única vez na criação, como no painel oficial.
        out["streamer_password"] = created["password"]
    return out


@router.get("/api/station/{station_id}/streamer/{streamer_id}")
def oficial_get_streamer(station_id: int, streamer_id: int,
                         user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM streamers WHERE id=? AND station_id=?",
        (streamer_id, station_id)).fetchone()
    if row is None:
        conn.close()
        raise HTTPException(404, "DJ não encontrado")
    out = _azura_streamer(station, dict(row), conn)
    conn.close()
    return out


@router.put("/api/station/{station_id}/streamer/{streamer_id}")
def oficial_update_streamer(station_id: int, streamer_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    from auth import hash_password
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station streamers")
    _row_in_station("streamers", streamer_id, station_id, "DJ")
    updated = _routes.update_streamer(streamer_id, _streamer_payload(payload), user)
    # routes.update_streamer devolve a linha crua (com password_hash):
    # nunca repassar isso — a resposta sai só pelo _azura_streamer.
    if isinstance(updated, dict):
        updated.pop("password_hash", None)
    # update_streamer só trata nome/comentários/ativo: usuário, senha,
    # agenda e "só dentro da agenda" ficam aqui.
    extra = {}
    new_username = str(payload.get("streamer_username")
                       or payload.get("username") or "").strip()
    if new_username:
        conn = get_conn()
        dup = conn.execute(
            "SELECT id FROM streamers WHERE station_id=? AND username=?"
            " AND id<>?", (station_id, new_username, streamer_id)).fetchone()
        conn.close()
        if dup:
            raise HTTPException(400, "Já existe um DJ com esse usuário")
        extra["username"] = new_username
    pw = (payload.get("streamer_password") or payload.get("password")
          or "").strip()
    if pw:
        extra["password_hash"] = hash_password(pw)
    if payload.get("enforce_schedule") is not None:
        extra["enforce_schedule"] = 1 if payload["enforce_schedule"] else 0
    if "reactivate_at" in payload:
        extra["reactivate_at"] = _normalize_reactivate_at(
            payload.get("reactivate_at"))
    art = payload.get("artwork_file") or {}
    if isinstance(art, dict) and art.get("uploadedPath"):
        _attach_streamer_art_file(station, streamer_id, art["uploadedPath"])
    if extra:
        conn = get_conn()
        conn.execute(
            f"UPDATE streamers SET {', '.join(f'{k}=?' for k in extra)}"
            " WHERE id=? AND station_id=?",
            (*extra.values(), streamer_id, station_id))
        conn.commit()
        conn.close()
    if isinstance(payload.get("schedule_items"), list):
        _save_streamer_schedule(streamer_id, payload["schedule_items"])
    conn = get_conn()
    out = _azura_streamer(
        station, _row_in_station("streamers", streamer_id, station_id, "DJ"),
        conn)
    conn.close()
    out.pop("password_hash", None)
    return out


@router.delete("/api/station/{station_id}/streamer/{streamer_id}")
def oficial_delete_streamer(station_id: int, streamer_id: int,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station streamers")
    _row_in_station("streamers", streamer_id, station_id, "DJ")
    return _routes.delete_streamer(streamer_id, user)


# --- Arte do DJ e transmissões (histórico ao vivo) --------------------------

def _attach_streamer_art_file(station: dict, streamer_id: int,
                              uploaded_path: str):
    """Move a foto enviada (temporária ou não) para a foto definitiva do
    DJ: data/stations/<short>/streamer_art/<id>.<ext>."""
    from routes import DATA_DIR
    src = (DATA_DIR / uploaded_path).resolve()
    base = DATA_DIR.resolve()
    if base not in src.parents:
        return
    if not src.exists():
        return
    ext = src.suffix.lower() or ".png"
    art_dir = DATA_DIR / "stations" / station["short_name"] / "streamer_art"
    art_dir.mkdir(parents=True, exist_ok=True)
    dest = art_dir / f"{streamer_id}{ext}"
    for old in art_dir.glob(f"{streamer_id}.*"):
        if old != dest:
            old.unlink(missing_ok=True)
    if src != dest:
        shutil.move(str(src), str(dest))
    conn = get_conn()
    conn.execute("UPDATE streamers SET art_path=? WHERE id=?",
                 (str(dest.relative_to(DATA_DIR)), streamer_id))
    conn.commit()
    conn.close()


@router.post("/api/station/{station_id}/streamers/art")
async def oficial_upload_streamer_art_new(
        station_id: int, request: Request,
        user: dict = Depends(require_station_edit)):
    """Foto do DJ antes de criar: o formulário guarda o caminho devolvido
    e envia como artwork_file na criação."""
    from routes import DATA_DIR
    import uuid
    station = _station_or_404(station_id)
    got = await _flow_upload_bytes(station, request,
                                   max_bytes=5 * 1024 * 1024)
    if got is None:
        return {"status": "chunk recebido"}
    filename, data = got
    ext = (Path(filename or "").suffix or "").lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(400, "Envie uma imagem PNG, JPG, WEBP ou GIF")
    _check_image(data, limit=5 * 1024 * 1024)
    art_dir = DATA_DIR / "stations" / station["short_name"] / "streamer_art"
    art_dir.mkdir(parents=True, exist_ok=True)
    name = f"_tmp_{uuid.uuid4().hex[:12]}{ext}"
    dest = art_dir / name
    dest.write_bytes(data)
    return {"originalFilename": filename or name,
            "uploadedPath": f"stations/{station['short_name']}/streamer_art/{name}"}


@router.post("/api/station/{station_id}/streamers/art/{streamer_id}")
async def oficial_upload_streamer_art(
        station_id: int, streamer_id: int, request: Request,
        user: dict = Depends(require_station_edit)):
    from routes import DATA_DIR
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station streamers")
    _row_in_station("streamers", streamer_id, station_id, "DJ")
    got = await _flow_upload_bytes(station, request,
                                   max_bytes=5 * 1024 * 1024)
    if got is None:
        return {"status": "chunk recebido"}
    filename, data = got
    ext = (Path(filename or "").suffix or "").lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(400, "Envie uma imagem PNG, JPG, WEBP ou GIF")
    _check_image(data, limit=5 * 1024 * 1024)
    art_dir = DATA_DIR / "stations" / station["short_name"] / "streamer_art"
    art_dir.mkdir(parents=True, exist_ok=True)
    dest = art_dir / f"{streamer_id}{ext}"
    tmp = upload_tmp_path(dest)
    tmp.write_bytes(data)
    tmp.replace(dest)
    for old in art_dir.glob(f"{streamer_id}.*"):
        if old != dest:
            old.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE streamers SET art_path=? WHERE id=?"
                 " AND station_id=?",
                 (str(dest.relative_to(DATA_DIR)), streamer_id, station_id))
    conn.commit()
    conn.close()
    return {"originalFilename": filename or dest.name,
            "uploadedPath": f"stations/{station['short_name']}/streamer_art/{dest.name}"}


@router.get("/api/station/{station_id}/streamers/art/{streamer_id}")
def oficial_get_streamer_art(station_id: int, streamer_id: int):
    from routes import DATA_DIR
    _station_or_404(station_id)
    row = _row_in_station("streamers", streamer_id, station_id, "DJ")
    if not row.get("art_path"):
        raise HTTPException(404, "Sem foto")
    path = (DATA_DIR / row["art_path"]).resolve()
    if DATA_DIR.resolve() not in path.parents or not path.exists():
        raise HTTPException(404, "Arquivo não encontrado")
    return FileResponse(path)


@router.delete("/api/station/{station_id}/streamers/art/{streamer_id}")
def oficial_delete_streamer_art(station_id: int, streamer_id: int,
                                user: dict = Depends(require_station_edit)):
    from routes import DATA_DIR
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station streamers")
    row = _row_in_station("streamers", streamer_id, station_id, "DJ")
    if row.get("art_path"):
        path = (DATA_DIR / row["art_path"]).resolve()
        if DATA_DIR.resolve() in path.parents and path.exists():
            path.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE streamers SET art_path='' WHERE id=?"
                 " AND station_id=?", (streamer_id, station_id))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


def _azura_broadcast(station: dict, row: dict, streamer: dict | None,
                     conn) -> dict:
    rec = None
    if row.get("recording_path"):
        from routes import DATA_DIR
        p = DATA_DIR / "stations" / station["short_name"] / row["recording_path"]
        if p.exists():
            rec = {"path": row["recording_path"], "size": p.stat().st_size,
                   "downloadUrl": f"/api/station/{station['id']}/streamer/"
                   f"{row['streamer_id']}/broadcast/{row['id']}/download"}
    return {
        "id": row["id"],
        "timestampStart": row["started_at"],
        "timestampEnd": row.get("ended_at"),
        "streamer": (_azura_streamer(station, streamer, conn)
                     if streamer else None),
        "recording": rec,
        "links": {"delete": f"/api/station/{station['id']}/streamer/"
                  f"{row['streamer_id']}/broadcast/{row['id']}"},
    }


@router.get("/api/station/{station_id}/streamer/{streamer_id}/broadcasts")
def oficial_list_broadcasts(station_id: int, streamer_id: int,
                            request: Request,
                            user: dict = Depends(require_station_view)):
    """Transmissões do DJ: sessões ao vivo registradas (com gravação
    quando record_live estava ligado)."""
    station = _station_or_404(station_id)
    streamer = _row_in_station("streamers", streamer_id, station_id, "DJ")
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM streamer_broadcasts WHERE station_id=? AND "
        "streamer_id=? ORDER BY started_at DESC",
        (station_id, streamer_id)).fetchall()
    mapped = [_azura_broadcast(station, dict(r), streamer, conn)
              for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search,
                    keys=("timestampStart",))


@router.delete("/api/station/{station_id}/streamer/{streamer_id}/broadcast/{broadcast_id}")
def oficial_delete_broadcast(station_id: int, streamer_id: int,
                             broadcast_id: int,
                             user: dict = Depends(require_station_edit)):
    from routes import DATA_DIR
    station = _station_or_404(station_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM streamer_broadcasts WHERE id=? AND station_id=? "
        "AND (streamer_id=? OR streamer_id IS NULL)",
        (broadcast_id, station_id, streamer_id)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Transmissão não encontrada")
    if row["recording_path"]:
        p = (DATA_DIR / "stations" / station["short_name"]
             / row["recording_path"]).resolve()
        if DATA_DIR.resolve() in p.parents and p.exists():
            p.unlink(missing_ok=True)
    conn.execute("DELETE FROM streamer_broadcasts WHERE id=?",
                 (broadcast_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/station/{station_id}/streamer/{streamer_id}/broadcasts/batch")
def oficial_broadcasts_batch(station_id: int, streamer_id: int,
                             payload: dict,
                             user: dict = Depends(require_station_edit)):
    from routes import DATA_DIR
    station = _station_or_404(station_id)
    ids = payload.get("ids") or payload.get("items") or []
    deleted = 0
    conn = get_conn()
    for bid in ids:
        try:
            row = conn.execute(
                "SELECT * FROM streamer_broadcasts WHERE id=? AND "
                "station_id=? AND streamer_id=?",
                (int(bid), station_id, streamer_id)).fetchone()
        except (TypeError, ValueError):
            continue
        if not row:
            continue
        if row["recording_path"]:
            p = (DATA_DIR / "stations" / station["short_name"]
                 / row["recording_path"]).resolve()
            if DATA_DIR.resolve() in p.parents and p.exists():
                p.unlink(missing_ok=True)
        conn.execute("DELETE FROM streamer_broadcasts WHERE id=?", (bid,))
        deleted += 1
    conn.commit()
    conn.close()
    return {"status": "deleted", "deleted": deleted}


@router.get("/api/station/{station_id}/streamer/{streamer_id}/broadcast/{broadcast_id}/download")
def oficial_download_broadcast(station_id: int, streamer_id: int,
                               broadcast_id: int,
                               user: dict = Depends(require_station_view)):
    # Gravação do DJ não é pública: exige login com view na estação
    # (antes qualquer um com a URL baixava).
    from routes import DATA_DIR
    station = _station_or_404(station_id)
    _row_in_station("streamers", streamer_id, station_id, "DJ")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM streamer_broadcasts WHERE id=? AND station_id=? "
        "AND (streamer_id=? OR streamer_id IS NULL)",
        (broadcast_id, station_id, streamer_id)).fetchone()
    conn.close()
    if not row or not row["recording_path"]:
        raise HTTPException(404, "Gravação não encontrada")
    p = (DATA_DIR / "stations" / station["short_name"]
         / row["recording_path"]).resolve()
    if DATA_DIR.resolve() not in p.parents or not p.exists():
        raise HTTPException(404, "Arquivo não encontrado")
    # Tipo real do arquivo (gravação pode ser AAC/OGG/Opus conforme
    # a tela; antes ia sempre audio/mpeg).
    media_type = {".mp3": "audio/mpeg", ".aac": "audio/aac",
                  ".ogg": "audio/ogg", ".opus": "audio/opus"}.get(
                      p.suffix.lower(), "application/octet-stream")
    return FileResponse(p, media_type=media_type, filename=p.name)


# --- Webhooks ---------------------------------------------------------------

def _azura_webhook(station: dict, row: dict, show_secrets: bool = False) -> dict:
    # URL/config do webhook costumam carregar segredo (token do
    # Discord etc.): viewer vê nome/tipo, não o destino.
    return {
        "id": row["id"], "name": row.get("name"), "type": row.get("type"),
        "is_enabled": _bool(row.get("is_enabled")),
        "triggers": _json_list(row.get("triggers")),
        "config": _json_obj(row.get("config")) if show_secrets else {},
        "metadata": {},
        "url": row.get("url") if show_secrets else None,
        "links": {"self": f"/api/station/{station['id']}/webhook/{row['id']}"},
    }


def _webhook_payload(payload: dict) -> dict:
    out = dict(payload)
    if isinstance(out.get("triggers"), list):
        out["triggers"] = json.dumps(out["triggers"])
    return out


@router.get("/api/station/{station_id}/webhooks")
def oficial_list_webhooks(station_id: int, request: Request,
                          user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM webhooks WHERE station_id=? ORDER BY name",
        (station_id,)).fetchall()
    show = _can_see_secrets(user, station_id, "manage station web hooks")
    mapped = [_azura_webhook(station, dict(r), show_secrets=show)
              for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("name", "type"))


@router.post("/api/station/{station_id}/webhooks")
def oficial_create_webhook(station_id: int, payload: dict,
                           user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station web hooks")
    created = _routes.create_webhook(station_id, _webhook_payload(payload), user)
    return _azura_webhook(station, created, show_secrets=True)


@router.get("/api/station/{station_id}/webhook/{webhook_id}")
def oficial_get_webhook(station_id: int, webhook_id: int,
                        user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    row = _row_in_station("webhooks", webhook_id, station_id, "Webhook")
    show = _can_see_secrets(user, station_id, "manage station web hooks")
    return _azura_webhook(station, row, show_secrets=show)


@router.put("/api/station/{station_id}/webhook/{webhook_id}")
def oficial_update_webhook(station_id: int, webhook_id: int, payload: dict,
                           user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station web hooks")
    _row_in_station("webhooks", webhook_id, station_id, "Webhook")
    updated = _routes.update_webhook(webhook_id, _webhook_payload(payload), user)
    return _azura_webhook(station, updated, show_secrets=True)


@router.delete("/api/station/{station_id}/webhook/{webhook_id}")
def oficial_delete_webhook(station_id: int, webhook_id: int,
                           user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station web hooks")
    _row_in_station("webhooks", webhook_id, station_id, "Webhook")
    return _routes.delete_webhook(webhook_id, user)


@router.post("/api/station/{station_id}/webhook/{webhook_id}/test")
def oficial_test_webhook(station_id: int, webhook_id: int,
                         user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station web hooks")
    _row_in_station("webhooks", webhook_id, station_id, "Webhook")
    return _routes.test_webhook(webhook_id, user)


# --- Fila (queue) -------------------------------------------------------------

def _azura_queue_row(station: dict, row: dict, expected_at=None,
                     playlist_name=None) -> dict:
    # "Esperado tocar em" é o played_at (timestamp UNIX de quando a
    # música deve começar); "Fonte" usa playlist/is_request. Sem eles o
    # Vue deixa as duas colunas vazias (visto 2026-12-09 20:21 -03).
    is_request = bool(row.get("request_id"))
    if is_request:
        source = "requests"
    elif row.get("playlist_id"):
        source = "playlists"
    elif row.get("custom_uri"):
        source = "remote_url"
    else:
        source = "songs"
    return {
        "id": row["id"], "spm_id": row.get("playlist_id") or 0,
        "media_id": row.get("media_id"),
        "song_id": _md5(f"{row.get('title') or ''}{row.get('artist') or ''}"),
        "artist": row.get("artist") or "", "title": row.get("title") or "",
        "album": row.get("album") or "",
        "duration": int(row.get("duration") or 0),
        "playlist_id": row.get("playlist_id"),
        "playlist": playlist_name,
        "playlist_chain": ([playlist_name] if playlist_name else None),
        "playlist_source": source,
        "is_request": is_request,
        "is_played": _bool(row.get("is_played")),
        "timestamp_cued": row.get("timestamp_cued"),
        "played_at": expected_at if expected_at is not None
        else row.get("timestamp_played"),
        "sent_to_autodj": _bool(row.get("sent_to_autodj")),
        "autodj_custom_uri": row.get("custom_uri") or None,
        "log": None,
        "song": {
            "title": row.get("title") or "", "artist": row.get("artist") or "",
            "album": row.get("album") or "",
            "text": f"{row.get('artist') or ''} - {row.get('title') or ''}",
        },
        "links": {"self": f"/api/station/{station['id']}/queue/{row['id']}"},
    }


@router.get("/api/station/{station_id}/queue")
def oficial_list_queue(station_id: int, request: Request,
                       user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM station_queue WHERE station_id=? AND is_played=0"
        " ORDER BY position, id", (station_id,)).fetchall()
    names = {r["id"]: r["name"] for r in conn.execute(
        "SELECT id, name FROM playlists WHERE station_id=?",
        (station_id,)).fetchall()}
    conn.close()
    # "Esperado tocar em": a 1ª música da fila só começa depois da atual
    # E da próxima do loop (2ª entrada do par, já consumida da fila);
    # as demais somam as durações das anteriores.
    base = time.time()
    try:
        now = get_now_playing(station_id)
        if now and now.get("started_at") and now.get("duration"):
            started = datetime.fromisoformat(
                str(now["started_at"]).replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            base = started.timestamp() + float(now["duration"])
    except Exception:
        pass
    try:
        nxt = get_current_next(station_id)
        if nxt:
            base += float(nxt.get("duration") or 0)
    except Exception:
        pass
    mapped = []
    cursor = base
    for r in rows:
        d = dict(r)
        pname = names.get(d.get("playlist_id")) if d.get("playlist_id") else None
        mapped.append(_azura_queue_row(station, d, expected_at=int(cursor),
                                       playlist_name=pname))
        cursor += float(d.get("duration") or 0)
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("title", "artist"))


@router.post("/api/station/{station_id}/queue/clear")
def oficial_clear_queue(station_id: int,
                        user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    return _routes.clear_queue(station_id, user)


@router.delete("/api/station/{station_id}/queue/{queue_id}")
def oficial_delete_queue_item(station_id: int, queue_id: int,
                              user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    _row_in_station("station_queue", queue_id, station_id, "Item da fila")
    return _routes.delete_queue_item(queue_id, user)


# --- Histórico (timeline) ------------------------------------------------------

def _listeners_at(sessions, ts: int) -> int:
    """Ouvintes distintos conectados no instante ts (sessão aberta conta).
    Aceita intervalos já calculados (start, end, ip) para não reparsear
    as sessões a cada linha do histórico."""
    seen = set()
    for s in sessions:
        if isinstance(s, tuple):
            start, end, ip = s
        else:
            start = _to_ts(s.get("connected_at"))
            end = _to_ts(s.get("disconnected_at"))
            ip = s.get("ip_hash") or ""
        if start <= ts and (not end or ts <= end):
            seen.add(ip)
    return len(seen)


def _azura_history_row(station: dict, row: dict, conn, next_played_at=None,
                       sessions=None, media_map=None, playlist_map=None,
                       request_times=None) -> dict:
    media = None
    if row.get("media_id"):
        if media_map is not None:
            media = media_map.get(row["media_id"])
        else:
            m = conn.execute("SELECT * FROM media WHERE id=?",
                             (row["media_id"],)).fetchone()
            media = dict(m) if m else None
    playlist_name = ""
    if row.get("playlist_id"):
        if playlist_map is not None:
            playlist_name = playlist_map.get(row["playlist_id"], "")
        else:
            p = conn.execute("SELECT name FROM playlists WHERE id=?",
                             (row["playlist_id"],)).fetchone()
            playlist_name = p["name"] if p else ""
    # played_at no banco é texto 'YYYY-MM-DD HH:MM:SS' (UTC) — int() direto
    # quebrava (500) e a comparação com timestamp inteiro no SQL zerava
    # a lista. Tudo passa por _to_ts, que aceita texto e número.
    played = _to_ts(row.get("played_at"))
    duration = 0
    if media and media.get("duration"):
        duration = int(media["duration"])
    elif next_played_at and played:
        duration = max(0, int(next_played_at) - played)
    end_ts = played + duration if duration else (
        int(next_played_at) if next_played_at else played)
    listeners_start = listeners_end = delta_total = None
    if sessions is not None:
        listeners_start = _listeners_at(sessions, played)
        listeners_end = _listeners_at(sessions, end_ts)
        delta_total = listeners_end - listeners_start
    is_request = False
    if row.get("played_at"):
        if request_times is not None:
            is_request = row["played_at"] in request_times
        else:
            is_request = conn.execute(
                "SELECT 1 FROM station_requests WHERE station_id=? AND played_at=?"
                " LIMIT 1", (station["id"], row["played_at"])).fetchone() is not None
    art = None
    if media:
        art = (f"/api/media/{media['id']}/art" if media.get("art_path")
               else "/static/img/generic_song.webp")
    return {
        "sh_id": row["id"], "played_at": played,
        "duration": duration, "playlist": playlist_name or None,
        "playlist_chain": [playlist_name] if playlist_name else None,
        "playlist_source": None,
        "streamer": None, "is_request": is_request,
        "song": {
            "id": _md5(f"{row.get('title') or ''}{row.get('artist') or ''}"),
            "title": row.get("title") or "", "artist": row.get("artist") or "",
            "album": media.get("album") if media else "",
            "genre": media.get("genre") if media else "",
            "art": art, "text": f"{row.get('artist') or ''} - {row.get('title') or ''}",
            "lyrics": media.get("lyrics") if media else "",
        },
        "listeners_start": listeners_start, "listeners_end": listeners_end,
        "delta_total": delta_total,
        "is_visible": True,
    }


@router.get("/api/station/{station_id}/history")
def oficial_history(station_id: int, request: Request,
                    user: dict = Depends(require_station_view)):
    # Período filtrado no SQL (played_at é texto UTC 'YYYY-MM-DD
    # HH:MM:SS', comparável como texto): antes pegava só as 500
    # execuções mais recentes e filtrava depois — período antigo
    # voltava vazio mesmo com dados no banco. A página é fatiada
    # ANTES de montar as linhas (montar tudo p/ mostrar 10 era lento)
    # e format=csv baixa o período inteiro (botão "Download CSV" da
    # linha do tempo; antes devolvia JSON).
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    row_count, current, search = _dt_params(request)
    want_csv = (request.query_params.get("format") or "").lower() == "csv"
    conn = get_conn()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM play_history WHERE station_id=?"
        " AND played_at>=? AND played_at<=?"
        " ORDER BY played_at DESC, id DESC",
        (station_id, _utc_text(start), _utc_text(end))).fetchall()]
    if search:
        needle = search.lower()
        rows = [r for r in rows
                if needle in str(r.get("title") or "").lower()
                or needle in str(r.get("artist") or "").lower()]
    total = len(rows)
    if want_csv or row_count <= 0:
        page = rows
    else:
        page = rows[(current - 1) * row_count: current * row_count]
    # Sessões que cruzam o período (sem LIMIT arbitrário, que cortava
    # a contagem de ouvintes em estações movimentadas).
    sessions = [dict(r) for r in conn.execute(
        "SELECT ip_hash, connected_at, disconnected_at FROM listeners"
        " WHERE station_id=? AND connected_at<=?"
        " AND (disconnected_at IS NULL OR disconnected_at>=?)",
        (station_id, _utc_text(end), _utc_text(start))).fetchall()]
    intervals = [(_to_ts(s.get("connected_at")),
                  _to_ts(s.get("disconnected_at")),
                  s.get("ip_hash") or "")
                 for s in sessions]
    media_ids = sorted({r["media_id"] for r in page if r.get("media_id")})
    media_map = {}
    if media_ids:
        marks = ",".join("?" * len(media_ids))
        media_map = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT * FROM media WHERE id IN ({marks})",
            media_ids).fetchall()}
    playlist_map = {r["id"]: r["name"] for r in conn.execute(
        "SELECT id, name FROM playlists WHERE station_id=?",
        (station_id,)).fetchall()}
    request_times = {r[0] for r in conn.execute(
        "SELECT played_at FROM station_requests WHERE station_id=?"
        " AND played_at>=? AND played_at<=?",
        (station_id, _utc_text(start), _utc_text(end))).fetchall()}
    # Fim da música = início da próxima execução (lista decrescente:
    # a próxima é a linha anterior na lista COMPLETA do período).
    index_of = {id(r): i for i, r in enumerate(rows)}
    mapped = []
    for r in page:
        i = index_of[id(r)]
        nxt = _to_ts(rows[i - 1]["played_at"]) if i > 0 else None
        mapped.append(_azura_history_row(
            station, r, conn, next_played_at=nxt, sessions=intervals,
            media_map=media_map, playlist_map=playlist_map,
            request_times=request_times))
    conn.close()
    if want_csv:
        import csv as _csv
        import io as _io
        tz = _station_tz(station)
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["Data/Hora (estação)", "Título", "Artista",
                    "Playlist", "Ouvintes (início)", "Variação",
                    "Pedido de ouvinte"])
        for m in mapped:
            w.writerow([
                datetime.fromtimestamp(m["played_at"], tz=tz).strftime(
                    "%Y-%m-%d %H:%M:%S") if m["played_at"] else "",
                m["song"].get("title") or "",
                m["song"].get("artist") or "",
                m.get("playlist") or "",
                m.get("listeners_start"), m.get("delta_total"),
                "sim" if m.get("is_request") else ""])
        return Response(content=buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition":
                                 "attachment; filename=\"history.csv\""})
    return {"total": total, "rows": mapped}


# --- Ouvintes ------------------------------------------------------------------

def _azura_listener(row: dict, live: bool = False) -> dict:
    connected_on = _to_ts(row.get("connected_at"))
    # Ao vivo a sessão ainda está aberta: o tempo conectado é até agora
    # (antes ficava 0, porque disconnected_at NULL virava connected_on).
    if live or not row.get("disconnected_at"):
        connected_until = int(time.time())
    else:
        connected_until = _to_ts(row.get("disconnected_at")) or connected_on
    ua = (row.get("user_agent") or "").lower()
    is_bot = any(tok in ua for tok in ("bot", "crawler", "spider", "curl", "wget"))
    is_mobile = any(tok in ua for tok in ("android", "iphone", "ipad", "mobile"))
    is_browser = any(tok in ua for tok in ("chrome", "firefox", "safari", "edge", "opera"))
    country = row.get("country_name") or ""
    city = row.get("city") or ""
    region = row.get("region") or ""
    # Descrição como no AzuraCast real: "Cidade, Estado, País".
    description = ", ".join(p for p in (city, region, country) if p)
    return {
        "ip": row.get("ip_hash") or "",
        "user_agent": row.get("user_agent") or "",
        "hash": row.get("ip_hash") or "",
        "mount_is_local": True,
        "mount_name": row.get("stream") or "/radio.mp3",
        "connected_on": connected_on,
        "connected_until": connected_until,
        "connected_time": max(0, connected_until - connected_on),
        "device": {
            "client": _browser_name(row.get("user_agent")),
            "is_browser": is_browser,
            "is_mobile": is_mobile,
            "is_bot": is_bot,
            "browser_family": _browser_name(row.get("user_agent")),
            "os_family": _client_name(row.get("user_agent")),
        },
        "location": {
            "description": description or None,
            "region": region or None, "city": city or None,
            "country": country or None,
            "lat": row.get("lat"), "lon": row.get("lon"),
        },
    }


@router.get("/api/station/{station_id}/listeners")
def oficial_listeners(station_id: int, request: Request,
                      user: dict = Depends(require_station_view)):
    # A página de ouvintes usa o array direto (sem paginação {total, rows}).
    # O painel oficial tem DUAS abas no mesmo endpoint, e elas pedem
    # coisas diferentes — antes ignorávamos os parâmetros e a aba "Ao vivo"
    # mostrava o histórico inteiro (56 ouvintes, 174 h) como se fosse ao
    # vivo:
    # - Ao vivo (sem start/end): só sessões abertas agora (HLS parado há
    #   mais de 90 s é fechado aqui, igual à contagem de ouvintes).
    # - Histórico (com start/end ISO): só sessões do período.
    station = _station_or_404(station_id)
    qp = request.query_params
    start_ts = _to_ts(qp.get("start")) if qp.get("start") else 0
    end_ts = _to_ts(qp.get("end")) if qp.get("end") else 0
    history = bool(start_ts or end_ts)
    conn = get_conn()
    try:
        if history:
            from datetime import datetime as _dt, timezone as _tz
            start_txt = _dt.fromtimestamp(
                start_ts, _tz.utc).strftime("%Y-%m-%d %H:%M:%S") if start_ts else "0000-01-01 00:00:00"
            end_txt = _dt.fromtimestamp(
                end_ts, _tz.utc).strftime("%Y-%m-%d %H:%M:%S") if end_ts else "9999-12-31 23:59:59"
            rows = conn.execute(
                "SELECT * FROM listeners WHERE station_id=? AND "
                "connected_at <= ? AND "
                "(disconnected_at IS NULL OR disconnected_at >= ?) "
                "ORDER BY connected_at DESC",
                (station_id, end_txt, start_txt)).fetchall()
            mapped = [_azura_listener(dict(r)) for r in rows]
        else:
            conn.execute(
                "UPDATE listeners SET disconnected_at=last_seen WHERE "
                "disconnected_at IS NULL AND stream LIKE '/hls/%' AND "
                "last_seen IS NOT NULL AND "
                "last_seen < datetime('now', '-90 seconds')")
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM listeners WHERE station_id=? AND "
                "disconnected_at IS NULL AND (stream NOT LIKE '/hls/%' "
                "OR last_seen >= datetime('now', '-90 seconds')) "
                "ORDER BY connected_at DESC",
                (station_id,)).fetchall()
            mapped = [_azura_listener(dict(r), live=True) for r in rows]
    finally:
        conn.close()
    if qp.get("format") == "csv":
        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        # Horários no fuso da estação (antes UTC: 3 h a mais no CSV
        # do que a tela mostrava).
        tz = _station_tz(station)
        w.writerow(["IP", "Tempo (s)", "Início (estação)",
                    "Fim (estação)", "User Agent", "Navegador",
                    "Stream", "Localização", "País"])
        for r in mapped:
            def _fmt(ts):
                return datetime.fromtimestamp(ts, tz=tz).strftime(
                    "%Y-%m-%d %H:%M:%S") if ts else ""
            w.writerow([r["ip"], r["connected_time"], _fmt(r["connected_on"]),
                        _fmt(r["connected_until"]), r["user_agent"],
                        r["device"].get("browser_family") or "",
                        r["mount_name"],
                        r["location"].get("description") or "",
                        r["location"].get("country") or ""])
        return Response(content=buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition":
                                 "attachment; filename=\"listeners.csv\""})
    return mapped


# --- Relatórios ---------------------------------------------------------------

def _report_range(request: Request, station=None):
    """Período do relatório como (start_ts, end_ts).

    ISO com fuso vale como está; data/hora sem fuso é hora da
    ESTAÇÃO (o seletor do Vue trabalha no fuso dela); data pura em
    end/end_date é o dia inteiro (SoundExchange manda só a data:
    antes end_date virava meia-noite e o último dia sumia)."""
    qp = request.query_params
    tz = _station_tz(station)
    end = int(time.time())
    start = end - 14 * 86400
    for key, attr in (("start", "start"), ("end", "end"),
                      ("start_date", "start"), ("end_date", "end")):
        raw = (qp.get(key) or "").strip()
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        date_only = len(raw) == 10 and "T" not in raw and " " not in raw
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        ts = int(dt.timestamp())
        if attr == "end" and date_only:
            ts += 86400 - 1
        if attr == "start":
            start = ts
        else:
            end = ts
    if end < start:
        start, end = end, start
    return start, end


def _fmt_hms(seconds: int) -> str:
    seconds = int(seconds or 0)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _browser_name(ua: str) -> str:
    ua = (ua or "").lower()
    if "firefox" in ua:
        return "Firefox"
    if "edg" in ua or "edge" in ua:
        return "Edge"
    if "opr" in ua or "opera" in ua:
        return "Opera"
    if "chrome" in ua:
        return "Chrome"
    if "safari" in ua:
        return "Safari"
    if "vlc" in ua:
        return "VLC"
    if "butt" in ua:
        return "BUTT"
    if "curl" in ua:
        return "curl"
    return "Outro"


def _client_name(ua: str) -> str:
    ua = (ua or "").lower()
    if "android" in ua:
        return "Android"
    if "iphone" in ua or "ipad" in ua or "ios" in ua:
        return "iOS"
    if "windows" in ua:
        return "Windows"
    if "mac" in ua:
        return "macOS"
    if "linux" in ua:
        return "Linux"
    return _browser_name(ua)


def _common_metrics(rows, field_key: str, end_ts=None):
    """Agrega sessões de ouvintes por campo -> formato CommonMetricsView.

    Sessão ainda aberta conta até agora (antes disconnected_at NULL
    virava 0 e o tempo conectado do navegador/país/cliente/stream
    zerava p/ quem estava ouvindo); o fim é aparado ao fim do
    período pedido."""
    now = int(time.time())
    agg = {}
    for r in rows:
        key = r.get(field_key) or "Desconhecido"
        a = agg.setdefault(key, {"listeners": 0, "seconds": 0, "unique": set()})
        a["listeners"] += 1
        disc = _to_ts(r.get("disconnected_at")) or now
        if end_ts:
            disc = min(disc, int(end_ts))
        a["seconds"] += max(0, disc - _to_ts(r.get("connected_at")))
        a["unique"].add(r.get("ip_hash") or "")
    all_rows = []
    for key, a in sorted(agg.items(), key=lambda kv: -kv[1]["listeners"]):
        all_rows.append({
            field_key: key, "listeners": a["listeners"],
            "connected_seconds": a["seconds"],
            "connected_seconds_calc": _fmt_hms(a["seconds"]),
        })
    top = all_rows[:10]
    labels = [r[field_key] for r in top]
    return {
        "all": all_rows,
        "top_listeners": {
            "labels": labels,
            "datasets": [{"label": "Ouvintes",
                          "data": [r["listeners"] for r in top]}],
            "alt": [{"label": r[field_key], "value": r["listeners"]} for r in top],
        },
        "top_connected_time": {
            "labels": labels,
            "datasets": [{"label": "Tempo (s)",
                          "data": [r["connected_seconds"] for r in top]}],
            "alt": [{"label": r[field_key],
                     "value": _fmt_hms(r["connected_seconds"])} for r in top],
        },
    }


@router.get("/api/station/{station_id}/reports/overview/charts")
def oficial_report_charts(station_id: int, request: Request,
                          user: dict = Depends(require_station_view)):
    # Gráfico "Ouvintes por Período" da estação, igual ao ChartsAction
    # oficial: lê o analytics diário/horário (histórico importado do
    # oficial + dias atuais calculados das sessões, sem dupla
    # contagem — ver database.listener_daily_stats). Antes calculava
    # só das sessões do painel (quase zerado, sem o histórico) e com
    # rótulos/alt fora do formato do Vue.
    # type=average -> média de ouvintes; qualquer outro -> únicos
    # (o ListenersByTimePeriodTab.vue sempre manda average|unique).
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    index = 0 if (request.query_params.get("type") or "").lower() == "average" else 1
    # Agrupamentos (dia da semana, hora) no fuso da estação, como o
    # oficial (shiftTimezone); os instantes x continuam os mesmos.
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(station.get("timezone") or "America/Sao_Paulo")
    except Exception:
        tz = timezone.utc
    conn = get_conn()
    try:
        daily_stats = listener_daily_stats(
            conn, [station_id], start, end,
            tz_by_station={station_id: station.get("timezone")})[station_id]
        hourly_stats = listener_hourly_stats(conn, station_id, start, end)
    finally:
        conn.close()

    def _value(pair):
        value = pair[index]
        return None if value is None else round(float(value), 2)

    # --- Por dia: série temporal {x: ms, y} + alt oficial. ---
    daily_label = "Ouvintes por Dia"
    points, daily_values, dow_totals = [], [], [[] for _ in range(7)]
    for bucket in sorted(daily_stats):
        value = _value(daily_stats[bucket])
        if value is None:
            continue
        local = datetime.fromtimestamp(bucket, tz=tz)
        points.append({"x": bucket * 1000, "y": value})
        daily_values.append({"label": local.strftime("%Y-%m-%d"),
                             "type": "time", "original": bucket * 1000,
                             "value": f"{value} Ouvintes"})
        dow_totals[local.weekday()].append(value)
    daily = {"metrics": [{"label": daily_label, "type": "line",
                          "fill": False, "data": points}],
             "alt": [{"label": daily_label, "values": daily_values}]}

    def _aggregate(values):
        # Oficial: únicos somam no período; média é a média das médias.
        if not values:
            return 0
        if index == 1:
            return round(sum(values), 2)
        return round(sum(values) / len(values), 2)

    # --- Por dia da semana (segunda a domingo, como o oficial). ---
    dow_names = ["Segunda-feira", "Terça-feira", "Quarta-feira",
                 "Quinta-feira", "Sexta-feira", "Sábado", "Domingo"]
    dow_label = "Ouvintes por Dia da Semana"
    dow_values = [_aggregate(dow_totals[i]) for i in range(7)]
    dow = {"labels": dow_names,
           "metrics": [{"label": dow_label, "data": dow_values}],
           "alt": [{"label": dow_label, "values": [
               {"label": dow_names[i], "type": "string",
                "value": f"{dow_values[i]} Ouvintes"}
               for i in range(7)]}]}

    # --- Por hora: "all" + day0..day6 (day0 = segunda). ---
    hour_label = "Ouvintes por Hora"
    hour_labels = [f"{h}:00" for h in range(24)]
    by_hour = {key: [[] for _ in range(24)]
               for key in ["all"] + [f"day{i}" for i in range(7)]}
    for bucket in sorted(hourly_stats):
        value = _value(hourly_stats[bucket])
        if value is None:
            continue
        local = datetime.fromtimestamp(bucket, tz=tz)
        by_hour["all"][local.hour].append(value)
        by_hour[f"day{local.weekday()}"][local.hour].append(value)
    hourly = {}
    for key, per_hour in by_hour.items():
        values = [_aggregate(per_hour[h]) for h in range(24)]
        hourly[key] = {"labels": hour_labels,
                       "metrics": [{"label": hour_label, "data": values}],
                       "alt": [{"label": hour_label, "values": [
                           {"label": hour_labels[h], "type": "string",
                            "value": f"{values[h]} Ouvintes"}
                           for h in range(24)]}]}
    return {"daily": daily, "day_of_week": dow, "hourly": hourly}


@router.get("/api/station/{station_id}/reports/overview/best-and-worst")
def oficial_report_best_worst(station_id: int, request: Request,
                              user: dict = Depends(require_station_view)):
    # Melhor/pior/m mais tocadas com dados reais: o SQL antigo comparava
    # played_at (texto) com timestamp inteiro e sempre voltava vazio, e
    # os campos vinham com nomes errados (delta_total em vez de
    # stat_delta). O ganho/perda é a variação de ouvintes durante cada
    # execução, contada das sessões de ouvintes do período.
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    conn = get_conn()
    # Período no SQL, sem LIMIT antes do filtro (período antigo
    # sumia) e sessões só as que cruzam o período.
    plays = [dict(r) for r in conn.execute(
        "SELECT * FROM play_history WHERE station_id=?"
        " AND played_at>=? AND played_at<=?"
        " ORDER BY played_at ASC, id ASC",
        (station_id, _utc_text(start), _utc_text(end))).fetchall()]
    sessions = [dict(r) for r in conn.execute(
        "SELECT ip_hash, connected_at, disconnected_at FROM listeners"
        " WHERE station_id=? AND connected_at<=?"
        " AND (disconnected_at IS NULL OR disconnected_at>=?)",
        (station_id, _utc_text(end), _utc_text(start))).fetchall()]
    # Intervalos pré-calculados + busca binária: contar ouvintes por
    # execução varrendo todas as sessões estourava o tempo do túnel.
    import bisect as _bisect
    _now = int(time.time())
    _starts = sorted(_to_ts(s.get("connected_at")) for s in sessions)
    _ends = sorted((_to_ts(s.get("disconnected_at")) or _now)
                   for s in sessions)

    def _count_at(t):
        return (_bisect.bisect_right(_starts, t)
                - _bisect.bisect_right(_ends, t))
    media_dur = {}
    for m in conn.execute(
            "SELECT id, duration FROM media WHERE station_id=?",
            (station_id,)).fetchall():
        media_dur[m["id"]] = int(m["duration"] or 0)
    conn.close()
    per_song = {}
    for i, p in enumerate(plays):
        played = _to_ts(p.get("played_at"))
        dur = media_dur.get(p.get("media_id") or 0) or 0
        if not dur and i + 1 < len(plays):
            dur = max(0, _to_ts(plays[i + 1].get("played_at")) - played)
        ls = _count_at(played)
        le = _count_at(played + dur) if dur else ls
        delta = le - ls
        title = (p.get("title") or "").strip()
        artist = (p.get("artist") or "").strip()
        song = {"id": _md5(f"{title}{artist}"), "title": title,
                "artist": artist,
                "text": f"{artist} - {title}".strip(" -")}
        agg = per_song.setdefault((title, artist),
                                  {"plays": 0, "best": None, "worst": None})
        agg["plays"] += 1
        cand = {"song": song, "stat_delta": delta,
                "stat_start": ls, "stat_end": le}
        if agg["best"] is None or delta > agg["best"]["stat_delta"]:
            agg["best"] = cand
        if agg["worst"] is None or delta < agg["worst"]["stat_delta"]:
            agg["worst"] = cand
    songs = list(per_song.values())
    best = sorted((s["best"] for s in songs),
                  key=lambda r: -r["stat_delta"])[:5]
    worst = sorted((s["worst"] for s in songs),
                   key=lambda r: r["stat_delta"])[:5]
    most = sorted(songs, key=lambda s: -s["plays"])[:10]
    most_played = [{"song": (s["best"] or s["worst"])["song"],
                    "num_plays": s["plays"]} for s in most]
    return {"bestAndWorst": {"best": best, "worst": worst},
            "mostPlayed": most_played}


def _listener_rows_in_range(station_id, start, end):
    """Sessões que COMEÇARAM no período, filtradas no SQL (antes:
    últimas 5000 e filtro depois — período antigo voltava vazio)."""
    conn = get_conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM listeners WHERE station_id=?"
            " AND connected_at>=? AND connected_at<=?"
            " ORDER BY connected_at DESC",
            (station_id, _utc_text(start), _utc_text(end))).fetchall()]
    finally:
        conn.close()


@router.get("/api/station/{station_id}/reports/overview/by-listening-time")
def oficial_report_by_listening_time(station_id: int, request: Request,
                                     user: dict = Depends(require_station_view)):
    # Tempo de escuta por faixa de duração da sessão (o que a aba "Tempo
    # de Escuta" espera: {all: [{label, value}], chart}). A rota antiga
    # /listening-time devolvia totais por dia e o Vue nunca a chamava.
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    rows = _listener_rows_in_range(station_id, start, end)
    buckets = [("Menos de 1 minuto", 0, 60),
               ("1 a 5 minutos", 60, 300),
               ("5 a 15 minutos", 300, 900),
               ("15 a 30 minutos", 900, 1800),
               ("30 a 60 minutos", 1800, 3600),
               ("1 a 2 horas", 3600, 7200),
               ("Mais de 2 horas", 7200, None)]
    counts = [0] * len(buckets)
    now = int(time.time())
    for r in rows:
        secs = max(0, (_to_ts(r.get("disconnected_at")) or now)
                   - _to_ts(r.get("connected_at")))
        for i, (_label, lo, hi) in enumerate(buckets):
            if secs >= lo and (hi is None or secs < hi):
                counts[i] += 1
                break
    labels = [b[0] for b in buckets]
    return {
        "all": [{"label": labels[i], "value": counts[i]}
                for i in range(len(labels))],
        "chart": {
            "labels": labels,
            "datasets": [{"label": "Ouvintes", "data": counts}],
            "alt": [{"label": labels[i], "value": counts[i]}
                    for i in range(len(labels))],
        },
    }


@router.get("/api/station/{station_id}/reports/overview/by-stream")
def oficial_report_by_stream(station_id: int, request: Request,
                             user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    rows = _listener_rows_in_range(station_id, start, end)
    for r in rows:
        r["stream"] = r.get("stream") or "/radio.mp3"
    return _common_metrics(rows, "stream", end)


@router.get("/api/station/{station_id}/reports/overview/by-browser")
def oficial_report_by_browser(station_id: int, request: Request,
                              user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    rows = _listener_rows_in_range(station_id, start, end)
    for r in rows:
        r["browser"] = _browser_name(r.get("user_agent"))
    return _common_metrics(rows, "browser", end)


@router.get("/api/station/{station_id}/reports/overview/by-client")
def oficial_report_by_client(station_id: int, request: Request,
                             user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    rows = _listener_rows_in_range(station_id, start, end)
    for r in rows:
        r["client"] = _client_name(r.get("user_agent"))
    return _common_metrics(rows, "client", end)


@router.get("/api/station/{station_id}/reports/overview/by-country")
def oficial_report_by_country(station_id: int, request: Request,
                              user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    rows = _listener_rows_in_range(station_id, start, end)
    for r in rows:
        r["country"] = r.get("country_name") or "Desconhecido"
    return _common_metrics(rows, "country", end)


@router.get("/api/station/{station_id}/reports/overview/listening-time")
def oficial_report_listening_time(station_id: int, request: Request,
                                 user: dict = Depends(require_station_view)):
    # Tempo ouvido por dia NO FUSO DA ESTAÇÃO (antes dia UTC: sessão
    # das 22h30 caía no dia seguinte), sessão aberta conta até agora
    # e sessão que atravessa a meia-noite local é repartida.
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    rows = _listener_rows_in_range(station_id, start, end)
    tz = _station_tz(station)
    now = int(time.time())
    per_day = {}
    for r in rows:
        c = max(_to_ts(r.get("connected_at")), start)
        d = min(_to_ts(r.get("disconnected_at")) or now, end)
        while c < d:
            local = datetime.fromtimestamp(c, tz=tz)
            next_midnight = int((local.replace(
                hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=1)).timestamp())
            seg_end = min(d, next_midnight)
            day = local.date().isoformat()
            per_day[day] = per_day.get(day, 0) + (seg_end - c)
            c = seg_end
    labels = sorted(per_day)
    return {
        "all": [{"date": d, "connected_seconds": per_day[d],
                 "connected_seconds_calc": _fmt_hms(per_day[d])} for d in labels],
        "chart": {"labels": labels,
                  "datasets": [{"label": "Tempo ouvido (s)",
                                "data": [per_day[d] for d in labels]}],
                  "alt": [{"label": d, "value": _fmt_hms(per_day[d])} for d in labels]},
    }


@router.get("/api/station/{station_id}/reports/requests")
def oficial_report_requests(station_id: int, request: Request,
                            user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    rtype = request.query_params.get("type") or "pending"
    conn = get_conn()
    if rtype == "played":
        where = "played_at IS NOT NULL"
    else:
        where = "played_at IS NULL"
    rows = conn.execute(
        f"SELECT * FROM station_requests WHERE station_id=? AND {where}"
        " ORDER BY timestamp DESC LIMIT 500", (station_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        media = None
        if d.get("track_id"):
            m = conn.execute("SELECT * FROM media WHERE id=?",
                             (d["track_id"],)).fetchone()
            media = dict(m) if m else None
        out.append({
            "id": d["id"], "track_id": d.get("track_id"),
            "timestamp": d.get("timestamp"), "skip_delay": d.get("skip_delay"),
            "ip": d.get("ip"), "played_at": d.get("played_at"),
            "song": ({"title": media.get("title") if media else "",
                      "artist": media.get("artist") if media else "",
                      "text": ((media.get("artist") or "") + " - "
                               + (media.get("title") or "")) if media else ""}
                     if media else {"title": "", "artist": "", "text": ""}),
        })
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(out, row_count, current, search, keys=("ip",))


@router.post("/api/station/{station_id}/reports/requests/clear")
def oficial_clear_requests(station_id: int,
                           user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    conn = get_conn()
    conn.execute("DELETE FROM station_requests WHERE station_id=? AND played_at IS NULL",
                 (station_id,))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Pedidos pendentes limpos."}


@router.get("/api/station/{station_id}/reports/soundexchange")
def oficial_report_soundexchange(station_id: int, request: Request,
                                 user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    start, end = _report_range(request, station)
    conn = get_conn()
    # Período no SQL (texto UTC comparável); start_date/end_date são
    # datas no fuso da estação e o dia final entra inteiro.
    raw = [dict(r) for r in conn.execute(
        "SELECT h.title, h.artist, h.played_at, m.album AS album,"
        " m.isrc AS isrc FROM play_history h"
        " LEFT JOIN media m ON m.id=h.media_id"
        " WHERE h.station_id=? AND h.played_at>=? AND h.played_at<=?"
        " ORDER BY h.played_at DESC, h.id DESC",
        (station_id, _utc_text(start), _utc_text(end))).fetchall()]
    conn.close()
    counts = {}
    for r in raw:
        key = (r.get("title") or "", r.get("artist") or "",
               r.get("album") or "", r.get("isrc") or "")
        counts[key] = counts.get(key, 0) + 1
    rows = sorted(counts.items(), key=lambda kv: -kv[1])
    if request.query_params.get("start_date"):
        # O formulário oficial baixa um CSV do período.
        import csv
        import io
        from fastapi.responses import PlainTextResponse
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["title", "artist", "album", "isrc", "plays"])
        for (t, a, album, isrc), n in rows:
            w.writerow([t, a, album, isrc, n])
        return PlainTextResponse(
            buf.getvalue(), media_type="text/csv",
            headers={"Content-Disposition":
                     "attachment; filename=soundexchange.csv"})
    return {"total": len(rows),
            "rows": [{"title": t, "artist": a, "album": album,
                      "isrc": isrc, "plays": n}
                     for (t, a, album, isrc), n in rows]}


# --- Podcasts ------------------------------------------------------------------

_PODCAST_LANGUAGES = {"pt_BR": "Português (Brasil)", "pt-BR": "Português (Brasil)",
                      "en_US": "English", "en": "English",
                      "es_ES": "Español", "es": "Español"}


def _azura_podcast(station: dict, row: dict, conn) -> dict:
    n_eps = conn.execute("SELECT COUNT(*) FROM podcast_episodes WHERE podcast_id=?",
                         (row["id"],)).fetchone()[0]
    cats = parse_podcast_categories(row.get("category"))
    try:
        branding = json.loads(row.get("branding_config") or "{}")
        if not isinstance(branding, dict):
            branding = {}
    except ValueError:
        branding = {}
    lang = row.get("language") or "pt_BR"
    return {
        "id": row["id"],
        "storage_location_id": station.get("podcasts_storage_location_id"),
        "source": row.get("source") or "manual",
        "playlist_id": row.get("playlist_id"),
        "playlist_auto_publish": _bool(row.get("playlist_auto_publish")),
        "title": row.get("title"), "link": row.get("link") or None,
        "description": row.get("description") or "",
        "description_short": (row.get("description") or "")[:200],
        "explicit": _bool(row.get("explicit")),
        "is_enabled": _bool(row.get("is_enabled")),
        "branding_config": {
            "public_custom_html": branding.get("public_custom_html") or "",
            "enable_op3_prefix": _bool(branding.get("enable_op3_prefix")),
        },
        "language": lang,
        "language_name": _PODCAST_LANGUAGES.get(lang, lang),
        "author": row.get("author") or "", "email": row.get("email") or "",
        "has_custom_art": bool(row.get("art_path")),
        "art": (f"/api/station/{station['id']}/podcasts/art/{row['id']}"
                if row.get("art_path") else None),
        "art_updated_at": None,
        "guid": _md5(f"podcast-{station['id']}-{row['id']}"),
        "is_published": _bool(row.get("is_enabled")),
        "episodes": n_eps,
        # Formato que o Vue lê: [{category, text}] com TODAS as categorias.
        "categories": [{"category": c, "text": c, "name": c} for c in cats],
        "links": {
            "self": f"/api/station/{station['id']}/podcast/{row['id']}",
            "episodes": f"/api/station/{station['id']}/podcast/{row['id']}/episodes",
            "art": f"/api/station/{station['id']}/podcasts/art/{row['id']}",
            "episode_new_art": (
                f"/api/station/{station['id']}/podcast/{row['id']}/episodes/art"),
            "episode_new_media": (
                f"/api/station/{station['id']}/podcast/{row['id']}/episodes/media"),
            "public": f"/public/{station['short_name']}/podcasts/{row['id']}",
        },
    }


@router.get("/api/station/{station_id}/vue/podcasts")
def oficial_vue_podcasts(station_id: int,
                         user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    return {
        "languageOptions": {"pt_BR": "Português (Brasil)", "en_US": "English",
                            "es_ES": "Español"},
        # Antes [] fixo: o seletor de categorias abria vazio.
        "categoriesOptions": [{"value": c, "text": c}
                              for c in PODCAST_CATEGORIES],
    }


@router.get("/api/station/{station_id}/podcasts/playlists")
def oficial_podcast_playlists(station_id: int,
                              user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, name FROM playlists WHERE station_id=? ORDER BY name",
        (station_id,)).fetchall()
    conn.close()
    return {str(r["id"]): r["name"] for r in rows}


def _podcast_fields(payload: dict) -> dict:
    fields = {k: payload[k] for k in
              ("title", "description", "link", "language", "author", "email",
               "source", "playlist_id") if k in payload}
    for b in ("explicit", "is_enabled", "playlist_auto_publish"):
        if b in payload:
            fields[b] = int(bool(payload[b]))
    if "categories" in payload:
        fields["category"] = dump_podcast_categories(payload.get("categories"))
    elif "category" in payload:
        fields["category"] = dump_podcast_categories(payload.get("category"))
    if "branding_config" in payload:
        fields["branding_config"] = json.dumps(
            payload.get("branding_config") or {})
    return fields


def _attach_uploaded_file(station: dict, uploaded, dest_dir: Path,
                          dest_name: str | None = None):
    """Move o arquivo temporário (artwork_file/media_file do Vue, com
    uploadedPath) p/ o destino definitivo dentro de data/. Devolve o
    Path final ou None."""
    if not isinstance(uploaded, dict):
        return None
    rel = uploaded.get("uploadedPath") or uploaded.get("uploaded_path") or ""
    if not rel:
        return None
    src = (BASE / "data" / rel).resolve()
    # Só arquivo temporário da PRÓPRIA estação: antes qualquer caminho
    # dentro de data/ era movido (roubava/apagava arte/mídia de outra
    # estação adivinhando o uploadedPath dela).
    own = (BASE / "data" / "stations" / station["short_name"]).resolve()
    if own not in src.parents or not src.exists():
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (dest_name or src.name)
    if src != dest:
        shutil.move(str(src), str(dest))
    return dest


@router.get("/api/station/{station_id}/podcasts")
def oficial_list_podcasts(station_id: int, request: Request,
                          user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM podcasts WHERE station_id=? ORDER BY title",
        (station_id,)).fetchall()
    mapped = [_azura_podcast(station, dict(r), conn) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("title", "author"))


@router.post("/api/station/{station_id}/podcasts")
def oficial_create_podcast(station_id: int, payload: dict,
                           user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    if payload.get("playlist_id"):
        _row_in_station("playlists", int(payload["playlist_id"]),
                        station_id, "Lista")
    fields = _podcast_fields(payload)
    fields.setdefault("title", "Podcast")
    conn = get_conn()
    cols = ["station_id", *fields.keys()]
    cur = conn.execute(
        f"INSERT INTO podcasts ({', '.join(cols)})"
        f" VALUES ({','.join('?' * len(cols))})",
        (station_id, *fields.values()))
    podcast_id = cur.lastrowid
    conn.commit()
    conn.close()
    _attach_podcast_art(station, podcast_id, payload.get("artwork_file"))
    conn = get_conn()
    row = conn.execute("SELECT * FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    out = _azura_podcast(station, dict(row), conn)
    conn.close()
    return out


def _attach_podcast_art(station: dict, podcast_id: int, uploaded):
    if not isinstance(uploaded, dict) or not uploaded.get("uploadedPath"):
        return
    ext = Path(uploaded["uploadedPath"]).suffix.lower() or ".png"
    dest_dir = BASE / "data" / "stations" / station["short_name"] / "podcasts"
    dest = _attach_uploaded_file(station, uploaded, dest_dir,
                                 f"{podcast_id}{ext}")
    if dest is None:
        return
    for old in dest_dir.glob(f"{podcast_id}.*"):
        if old.is_file() and old != dest:
            old.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE podcasts SET art_path=? WHERE id=?",
                 (str(dest), podcast_id))
    conn.commit()
    conn.close()


@router.get("/api/station/{station_id}/podcast/{podcast_id}")
def oficial_get_podcast(station_id: int, podcast_id: int,
                        user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcasts WHERE id=? AND station_id=?",
        (podcast_id, station_id)).fetchone()
    if row is None:
        conn.close()
        raise HTTPException(404, "Podcast não encontrado")
    out = _azura_podcast(station, dict(row), conn)
    conn.close()
    return out


@router.put("/api/station/{station_id}/podcast/{podcast_id}")
def oficial_update_podcast(station_id: int, podcast_id: int, payload: dict,
                           user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    if payload.get("playlist_id"):
        _row_in_station("playlists", int(payload["playlist_id"]),
                        station_id, "Lista")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    fields = _podcast_fields(payload)
    if fields:
        conn = get_conn()
        conn.execute(
            f"UPDATE podcasts SET {', '.join(f'{k}=?' for k in fields)}"
            " WHERE id=? AND station_id=?",
            (*fields.values(), podcast_id, station_id))
        conn.commit()
        conn.close()
    _attach_podcast_art(station, podcast_id, payload.get("artwork_file"))
    conn = get_conn()
    row = conn.execute("SELECT * FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    out = _azura_podcast(station, dict(row), conn)
    conn.close()
    return out


@router.delete("/api/station/{station_id}/podcast/{podcast_id}")
def oficial_delete_podcast(station_id: int, podcast_id: int,
                           user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    import routes as _routes
    return _routes.delete_podcast(podcast_id, user)


# --- Arte do podcast (upload antes/depois de criar, como o Vue pede) ---

async def _save_tmp_image(station: dict, file: UploadFile, subdir: str):
    import uuid as _uuid
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, WEBP ou GIF)")
    data = await file.read()
    _check_image(data, limit=5 * 1024 * 1024)
    dest_dir = (BASE / "data" / "stations" / station["short_name"]
                / subdir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"_tmp_{_uuid.uuid4().hex[:12]}{ext}"
    (dest_dir / name).write_bytes(data)
    return {"originalFilename": file.filename or name,
            "uploadedPath": f"stations/{station['short_name']}/{subdir}/{name}"}


@router.post("/api/station/{station_id}/podcasts/art")
async def oficial_upload_podcast_art_new(
        station_id: int, art: UploadFile = File(...),
        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    return await _save_tmp_image(station, art, "podcasts")


@router.post("/api/station/{station_id}/podcasts/art/{podcast_id}")
async def oficial_upload_podcast_art(
        station_id: int, podcast_id: int, art: UploadFile = File(...),
        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    uploaded = await _save_tmp_image(station, art, "podcasts")
    _attach_podcast_art(station, podcast_id, uploaded)
    return uploaded


@router.get("/api/station/{station_id}/podcasts/art/{podcast_id}")
def oficial_get_podcast_art(station_id: int, podcast_id: int):
    _station_or_404(station_id)
    row = _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    if not row.get("art_path") or not Path(row["art_path"]).exists():
        raise HTTPException(404, "Podcast sem arte")
    return FileResponse(row["art_path"],
                        headers={"Cache-Control": "no-cache"})


@router.delete("/api/station/{station_id}/podcasts/art/{podcast_id}")
def oficial_delete_podcast_art(station_id: int, podcast_id: int,
                               user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    row = _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    if row.get("art_path"):
        Path(row["art_path"]).unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE podcasts SET art_path='' WHERE id=?", (podcast_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


# --- Episódios ---

def _episode_mapped(station_id: int, podcast_id: int, r: dict) -> dict:
    has_media = bool(r.get("media_path"))
    return {
        "id": r["id"], "title": r["title"],
        "description": r.get("description") or "",
        "link": r.get("link") or None,
        "publish_at": r.get("publish_at"),
        "explicit": _bool(r.get("explicit")),
        "season_number": r.get("season_number"),
        "episode_number": r.get("episode_number"),
        "duration": r.get("duration") or 0,
        "media_filename": r.get("media_filename") or "",
        "has_media": has_media,
        "media": ({"filename": r.get("media_filename") or "",
                   "duration": r.get("duration") or 0} if has_media else None),
        "has_custom_art": bool(r.get("art_path")),
        "art": (f"/api/station/{station_id}/podcast/{podcast_id}"
                f"/episode/{r['id']}/art" if r.get("art_path") else None),
        "links": {
            "self": f"/api/station/{station_id}/podcast/{podcast_id}"
                    f"/episode/{r['id']}",
            "media": f"/api/station/{station_id}/podcast/{podcast_id}"
                     f"/episode/{r['id']}/media",
            "art": f"/api/station/{station_id}/podcast/{podcast_id}"
                   f"/episode/{r['id']}/art",
            "download": f"/api/station/{station_id}/podcast/{podcast_id}"
                        f"/episode/{r['id']}/media",
        },
    }


@router.get("/api/station/{station_id}/podcast/{podcast_id}/episodes")
def oficial_list_episodes(station_id: int, podcast_id: int, request: Request,
                          user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM podcast_episodes WHERE podcast_id=? ORDER BY publish_at DESC",
        (podcast_id,)).fetchall()
    mapped = [_episode_mapped(station_id, podcast_id, dict(r)) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("title",))


def _attach_episode_media(station: dict, podcast_id: int, episode_id: int,
                          payload: dict):
    """Anexa mídia ao episódio: media_file (upload temporário do Vue)
    ou media_id (música já na estação — copia p/ a pasta do podcast,
    arquivo próprio do episódio). Validado/cota antes de substituir."""
    podcasts_dir = (BASE / "data" / "stations" / station["short_name"]
                    / "podcasts")
    dest_dir = podcasts_dir / str(podcast_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    src = None
    filename = ""
    uploaded = payload.get("media_file")
    if isinstance(uploaded, dict) and uploaded.get("uploadedPath"):
        rel = uploaded["uploadedPath"]
        cand = (BASE / "data" / rel).resolve()
        own = (BASE / "data" / "stations" / station["short_name"]).resolve()
        if own in cand.parents and cand.exists():
            src = cand
            filename = Path(uploaded.get("originalFilename")
                            or cand.name).name
    elif payload.get("media_id"):
        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM media WHERE id=? AND station_id=?",
            (int(payload["media_id"]), station["id"])).fetchone()
        conn.close()
        if row is None:
            raise HTTPException(404, "Mídia não encontrada nesta estação")
        from autodj import resolve_media_path
        src = resolve_media_path(dict(row))
        if src is None:
            raise HTTPException(404, "Arquivo da mídia não encontrado")
        filename = Path(row["filename"]).name
    if src is None:
        return
    dest = dest_dir / filename
    # Nome já usado por OUTRO episódio: ganha sufixo (antes os dois
    # episódios apontavam p/ o mesmo arquivo — o 2º sobrescrevia o
    # áudio do 1º e apagar um apagava a mídia do outro).
    conn = get_conn()
    current = conn.execute(
        "SELECT media_path FROM podcast_episodes WHERE id=?",
        (episode_id,)).fetchone()
    conn.close()
    if dest.exists() and not (current and current[0] == str(dest)):
        stem, suffix = dest.stem, dest.suffix
        n = 2
        while dest.exists():
            dest = dest_dir / f"{stem}-{n}{suffix}"
            n += 1
        filename = dest.name
    # Cópia p/ temporário + validação: inválido não apaga a mídia atual.
    tmp = upload_tmp_path(dest)
    shutil.copy2(src, tmp)
    try:
        meta = finalize_audio_upload(
            station, dest, tmp, podcasts_dir, kind="station_podcasts",
            keep_unprocessable=False)
    except UploadRejected as exc:
        raise HTTPException(exc.status, exc.message)
    if isinstance(uploaded, dict) and src.exists() and src != dest:
        src.unlink(missing_ok=True)
    conn = get_conn()
    old = conn.execute(
        "SELECT media_path FROM podcast_episodes WHERE id=?",
        (episode_id,)).fetchone()
    conn.execute(
        "UPDATE podcast_episodes SET media_path=?, media_filename=?,"
        " duration=? WHERE id=?",
        (str(dest), filename, meta.get("duration", 0) or 0, episode_id))
    conn.commit()
    conn.close()
    if old and old[0] and old[0] != str(dest):
        Path(old[0]).unlink(missing_ok=True)


def _attach_episode_art(station: dict, podcast_id: int, episode_id: int,
                        uploaded):
    if not isinstance(uploaded, dict) or not uploaded.get("uploadedPath"):
        return
    ext = Path(uploaded["uploadedPath"]).suffix.lower() or ".png"
    dest_dir = (BASE / "data" / "stations" / station["short_name"]
                / "podcasts" / str(podcast_id))
    dest = _attach_uploaded_file(station, uploaded, dest_dir,
                                 f"episode-{episode_id}{ext}")
    if dest is None:
        return
    for old in dest_dir.glob(f"episode-{episode_id}.*"):
        if old.is_file() and old != dest:
            old.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE podcast_episodes SET art_path=? WHERE id=?",
                 (str(dest), episode_id))
    conn.commit()
    conn.close()


@router.post("/api/station/{station_id}/podcast/{podcast_id}/episodes")
def oficial_create_episode(station_id: int, podcast_id: int, payload: dict,
                           user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO podcast_episodes (podcast_id, title, description, link,"
        " publish_at, explicit, season_number, episode_number)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (podcast_id, payload.get("title") or "Episódio",
         payload.get("description") or "", payload.get("link") or "",
         normalize_publish_at(payload.get("publish_at"))
         or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         int(bool(payload.get("explicit"))),
         payload.get("season_number"), payload.get("episode_number")))
    episode_id = cur.lastrowid
    conn.commit()
    conn.close()
    try:
        _attach_episode_media(station, podcast_id, episode_id, payload)
        _attach_episode_art(station, podcast_id, episode_id,
                            payload.get("artwork_file"))
    except HTTPException:
        # Mídia inválida não deixa episódio órfão recém-criado.
        conn = get_conn()
        conn.execute("DELETE FROM podcast_episodes WHERE id=?", (episode_id,))
        conn.commit()
        conn.close()
        raise
    conn = get_conn()
    row = dict(conn.execute("SELECT * FROM podcast_episodes WHERE id=?",
                            (episode_id,)).fetchone())
    conn.close()
    return _episode_mapped(station_id, podcast_id, row)


@router.get("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}")
def oficial_get_episode(station_id: int, podcast_id: int, episode_id: int,
                        user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcast_episodes WHERE id=? AND podcast_id=?",
        (episode_id, podcast_id)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Episódio não encontrado")
    return _episode_mapped(station_id, podcast_id, dict(row))


@router.put("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}")
def oficial_update_episode(station_id: int, podcast_id: int, episode_id: int,
                           payload: dict,
                           user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    fields = {k: payload[k] for k in
              ("title", "description", "link", "publish_at",
               "season_number", "episode_number") if k in payload}
    if fields.get("publish_at"):
        fields["publish_at"] = normalize_publish_at(fields["publish_at"])
    if "explicit" in payload:
        fields["explicit"] = int(bool(payload["explicit"]))
    conn = get_conn()
    exists = conn.execute(
        "SELECT id FROM podcast_episodes WHERE id=? AND podcast_id=?",
        (episode_id, podcast_id)).fetchone()
    if not exists:
        conn.close()
        raise HTTPException(404, "Episódio não encontrado")
    if fields:
        conn.execute(
            f"UPDATE podcast_episodes SET {', '.join(k + '=?' for k in fields)}"
            " WHERE id=? AND podcast_id=?",
            (*fields.values(), episode_id, podcast_id))
        conn.commit()
    conn.close()
    _attach_episode_media(station, podcast_id, episode_id, payload)
    _attach_episode_art(station, podcast_id, episode_id,
                        payload.get("artwork_file"))
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcast_episodes WHERE id=? AND podcast_id=?",
        (episode_id, podcast_id)).fetchone()
    conn.close()
    return _episode_mapped(station_id, podcast_id, dict(row))


@router.delete("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}")
def oficial_delete_episode(station_id: int, podcast_id: int, episode_id: int,
                           user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcast_episodes WHERE id=? AND podcast_id=?",
        (episode_id, podcast_id)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Episódio não encontrado")
    conn.execute("DELETE FROM podcast_episodes WHERE id=?", (episode_id,))
    conn.commit()
    conn.close()
    for raw in (row["media_path"], row["art_path"] if "art_path" in row.keys() else ""):
        if raw:
            Path(raw).unlink(missing_ok=True)
    return {"status": "deleted"}


# Upload temporário de mídia/arte do episódio (links.episode_new_*)
# e mídia/arte definitiva do episódio (links.media / links.art).

@router.post("/api/station/{station_id}/podcast/{podcast_id}/episodes/media")
async def oficial_upload_episode_media_new(
        station_id: int, podcast_id: int, file: UploadFile = File(...),
        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    import uuid as _uuid
    filename = Path(file.filename or "episodio.mp3").name
    podcasts_dir = (BASE / "data" / "stations" / station["short_name"]
                    / "podcasts")
    dest_dir = podcasts_dir / str(podcast_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_name = f"_tmp_{_uuid.uuid4().hex[:12]}{Path(filename).suffix.lower()}"
    tmp = dest_dir / tmp_name
    # Valida já no upload temporário (extensão/tamanho/cota/áudio):
    # o arquivo que o formulário guarda já é válido.
    staging = upload_tmp_path(tmp)
    try:
        await _stream_upload_to_tmp(file, staging, max_upload_bytes())
        finalize_audio_upload(station, tmp, staging, podcasts_dir,
                              kind="station_podcasts",
                              keep_unprocessable=False)
    except UploadRejected as exc:
        raise HTTPException(exc.status, exc.message)
    return {"originalFilename": filename,
            "uploadedPath": f"stations/{station['short_name']}/podcasts/"
                            f"{podcast_id}/{tmp_name}"}


@router.post("/api/station/{station_id}/podcast/{podcast_id}/episodes/art")
async def oficial_upload_episode_art_new(
        station_id: int, podcast_id: int, art: UploadFile = File(...),
        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    return await _save_tmp_image(station, art, f"podcasts/{podcast_id}")


def _episode_row_or_404(podcast_id: int, episode_id: int):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcast_episodes WHERE id=? AND podcast_id=?",
        (episode_id, podcast_id)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Episódio não encontrado")
    return dict(row)


@router.post("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}/media")
async def oficial_upload_episode_media(
        station_id: int, podcast_id: int, episode_id: int,
        file: UploadFile = File(...),
        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    _episode_row_or_404(podcast_id, episode_id)
    uploaded = await oficial_upload_episode_media_new(
        station_id, podcast_id, file, user)
    _attach_episode_media(station, podcast_id, episode_id,
                          {"media_file": uploaded})
    return uploaded


@router.get("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}/media")
def oficial_get_episode_media(station_id: int, podcast_id: int,
                              episode_id: int,
                              user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    row = _episode_row_or_404(podcast_id, episode_id)
    if not row.get("media_path") or not Path(row["media_path"]).exists():
        raise HTTPException(404, "Episódio sem mídia")
    return FileResponse(row["media_path"],
                        filename=row.get("media_filename") or "episodio.mp3")


@router.delete("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}/media")
def oficial_delete_episode_media(station_id: int, podcast_id: int,
                                 episode_id: int,
                                 user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    row = _episode_row_or_404(podcast_id, episode_id)
    if row.get("media_path"):
        Path(row["media_path"]).unlink(missing_ok=True)
    conn = get_conn()
    conn.execute(
        "UPDATE podcast_episodes SET media_path='', media_filename='',"
        " duration=0 WHERE id=?", (episode_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}/art")
async def oficial_upload_episode_art(
        station_id: int, podcast_id: int, episode_id: int,
        art: UploadFile = File(...),
        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    _episode_row_or_404(podcast_id, episode_id)
    uploaded = await _save_tmp_image(station, art, f"podcasts/{podcast_id}")
    _attach_episode_art(station, podcast_id, episode_id, uploaded)
    return uploaded


@router.get("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}/art")
def oficial_get_episode_art(station_id: int, podcast_id: int, episode_id: int):
    _station_or_404(station_id)
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    row = _episode_row_or_404(podcast_id, episode_id)
    if not row.get("art_path") or not Path(row["art_path"]).exists():
        raise HTTPException(404, "Episódio sem arte")
    return FileResponse(row["art_path"],
                        headers={"Cache-Control": "no-cache"})


@router.delete("/api/station/{station_id}/podcast/{podcast_id}/episode/{episode_id}/art")
def oficial_delete_episode_art(station_id: int, podcast_id: int,
                               episode_id: int,
                               user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station podcasts")
    _row_in_station("podcasts", podcast_id, station_id, "Podcast")
    row = _episode_row_or_404(podcast_id, episode_id)
    if row.get("art_path"):
        Path(row["art_path"]).unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE podcast_episodes SET art_path='' WHERE id=?",
                 (episode_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


# --- Usuários SFTP --------------------------------------------------------------

def _azura_sftp_user(station: dict, row: dict) -> dict:
    return {
        "id": row["id"], "username": row.get("username"), "password": None,
        "publicKeys": row.get("public_keys") or None,
        "created_at": row.get("created_at"),
        "links": {"self": f"/api/station/{station['id']}/sftp-user/{row['id']}"},
    }


@router.get("/api/station/{station_id}/vue/sftp_users")
def oficial_vue_sftp_users(station_id: int, request: Request,
                           user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    # Mesmo IP da página de transmissão ao vivo: antes era sempre None
    # e o cartão não mostrava o IP. O servidor também usa o host que o
    # usuário vê por fora do proxy, não o localhost:8000 interno.
    return {
        "connectionUrl": _connection_server_url(request),
        "connectionIp": _connection_host(request),
        "connectionPort": 2022,
    }


@router.get("/api/station/{station_id}/sftp-users")
def oficial_list_sftp_users(station_id: int, request: Request,
                            user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM sftp_users WHERE station_id=? ORDER BY username",
        (station_id,)).fetchall()
    mapped = [_azura_sftp_user(station, dict(r)) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("username",))


@router.post("/api/station/{station_id}/sftp-users")
def oficial_create_sftp_user(station_id: int, payload: dict,
                             user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station media")
    created = _routes.create_sftp_user(station_id, payload, user)
    out = _azura_sftp_user(station, created)
    if isinstance(created, dict) and created.get("password"):
        out["password"] = created["password"]
    return out


@router.get("/api/station/{station_id}/sftp-user/{sftp_id}")
def oficial_get_sftp_user(station_id: int, sftp_id: int,
                          user: dict = Depends(require_station_view)):
    # O modal de edição busca o usuário pelo links.self (antes 405:
    # não dava para trocar senha/chaves de um usuário SFTP).
    station = _station_or_404(station_id)
    row = _row_in_station("sftp_users", sftp_id, station_id,
                          "Usuário SFTP")
    return _azura_sftp_user(station, row)


@router.put("/api/station/{station_id}/sftp-user/{sftp_id}")
def oficial_update_sftp_user(station_id: int, sftp_id: int,
                             payload: dict,
                             user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station media")
    _row_in_station("sftp_users", sftp_id, station_id, "Usuário SFTP")
    updated = _routes.update_sftp_user(sftp_id, payload, user)
    return _azura_sftp_user(station, updated)


@router.delete("/api/station/{station_id}/sftp-user/{sftp_id}")
def oficial_delete_sftp_user(station_id: int, sftp_id: int,
                             user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station media")
    _row_in_station("sftp_users", sftp_id, station_id, "Usuário SFTP")
    return _routes.delete_sftp_user(sftp_id, user)


# --- Perfil da estação (configurações) + marca -----------------------------------

@router.get("/api/station/{station_id}/vue/profile/edit")
def oficial_vue_profile_edit(station_id: int,
                             user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    import zoneinfo
    from datetime import datetime as _dt, timezone as _tz
    # Lista de fusos igual à do AzuraCast oficial (Time::getTimezones),
    # com os nomes das regiões em português (o oficial traz em inglês):
    # - UTC primeiro, sozinho; Antártida fora da lista.
    # - Agrupado por região (optgroup): UTC, África, América, Ásia...
    # - Rótulo = sub-região (tudo depois da 1ª barra, "_" vira espaço)
    #   + fuso atual, ex.: "Fortaleza (UTC-3)", "Argentina/Buenos Aires
    #   (UTC-3)", "Kolkata (UTC+5:30)", "Reykjavik (UTC)".
    # - Fusos sem barra (EST, CET...) ficam só com o nome, sem fuso.
    # - Fuso 0 mostra só "UTC" (sem "+0").
    # A chave continua o nome IANA, então salvar não muda nada.
    # Igual ao oficial (Time::getTimezones): regioes em ingles, na
    # ordem do listIdentifiers do PHP, rotulo "Cidade (UTC-3)".
    _region_order = ["Africa", "America", "Arctic", "Asia", "Atlantic",
                     "Australia", "Europe", "Indian", "Pacific"]
    tz_select: dict = {"UTC": {"UTC": "UTC"}}
    _groups: dict = {}
    for name in sorted(zoneinfo.available_timezones()):
        if (name == "UTC" or name.startswith("Antarctica/")
                or name in ("Factory", "localtime")):
            continue
        try:
            tz = zoneinfo.ZoneInfo(name)
            off = _dt.now(tz).utcoffset()
        except Exception:
            continue
        if off is None:
            continue
        if "/" in name:
            region, sub = name.split("/", 1)
            subregion = sub.replace("_", " ")
        else:
            region = name
            subregion = name
        total_s = int(off.total_seconds())
        if total_s == 0:
            pretty = "UTC"
        else:
            prefix = "-" if total_s < 0 else "+"
            a = abs(total_s)
            h, rem = divmod(a, 3600)
            m = rem // 60
            pretty = f"UTC{prefix}{h}" if m == 0 else f"UTC{prefix}{h}:{m:02d}"
        if subregion != region:
            subregion = f"{subregion} ({pretty})"
        _groups.setdefault(region, {})[name] = subregion
    for region in _region_order:
        if region in _groups:
            tz_select[region] = _groups.pop(region)
    # DateTimeZone::ALL do PHP: so Africa, America, Arctic, Asia,
    # Atlantic, Australia, Europe, Indian, Pacific (sem Brazil, US,
    # Canada, Etc e outros apelidos antigos).
    if "Arctic" in _groups:
        tz_select["Arctic"] = _groups["Arctic"]
    return {
        "timezones": tz_select,
        "countries": {},
        "isRsasInstalled": False,
        "isShoutcastInstalled": False,
        "isStereoToolInstalled": True,
    }


def _default_storage_id(stype):
    """Id do local de armazenamento local padrão de um tipo."""
    from database import default_storage_location_id
    conn = get_conn()
    try:
        return default_storage_location_id(conn, stype)
    finally:
        conn.close()


@router.get("/api/station/{station_id}/profile/edit")
def oficial_get_profile_edit(station_id: int, request: Request,
                             user: dict = Depends(require_station_view)):
    import routes as _routes
    station = _station_or_404(station_id)
    base = request.base_url
    port = base.port or (443 if base.scheme == "https" else 80)
    banned_countries = [c.strip() for c in
                        (station.get("banned_countries") or "").replace(
                            ",", "\n").split("\n") if c.strip()]
    out = {
        "id": station["id"], "name": station.get("name"),
        "short_name": station.get("short_name"),
        "description": station.get("description") or "",
        "genre": station.get("genre") or "",
        "site_url": station.get("site_url") or "",
        "url": station.get("site_url") or "",
        "timezone": station.get("timezone") or "America/Sao_Paulo",
        "is_enabled": _bool(station.get("is_enabled")),
        "enable_requests": _bool(station.get("enable_requests")),
        "request_delay": station.get("request_delay"),
        "request_threshold": station.get("request_threshold"),
        "requests_only_via_playlists": _bool(
            station.get("requests_only_via_playlists")),
        "enable_public_pages": _bool(station.get("enable_public_pages")),
        "enable_public_page": _bool(station.get("enable_public_pages")),
        "enable_public_api": _bool(station.get("enable_public_api")),
        "enable_on_demand": _bool(station.get("enable_on_demand")),
        "enable_on_demand_download": _bool(
            station.get("enable_on_demand_download")),
        "api_history_items": (station.get("recent_songs_count")
                              if station.get("recent_songs_count")
                              is not None else 5),
        "max_listeners": station.get("max_listeners"),
        "enable_streamers": _bool(station.get("enable_streamers")),
        "disconnect_deactivate_streamer": station.get(
            "disconnect_deactivate_streamer") or 0,
        "fallback_path": station.get("fallback_path") or "",
        "hls_enabled": _bool(station.get("hls_enabled")),
        "enable_hls": _bool(station.get("hls_enabled")),
        "max_bitrate": station.get("max_bitrate") or 0,
        "max_mounts": station.get("max_mounts") or 0,
        "max_hls_streams": station.get("max_hls_streams") or 0,
        # Diretório base e locais de armazenamento: valores reais da
        # estação (0 em bitrate/mounts/HLS é o padrão oficial =
        # ilimitado, não campo vazio). Sem valor guardado, cai no local
        # padrão do tipo e no diretório real da estação no disco.
        "radio_base_dir": station.get("radio_base_dir") or str(
            _routes.DATA_DIR / "stations" / station["short_name"]),
        "media_storage_location": (
            station.get("media_storage_location_id")
            or _default_storage_id("station_media")),
        "recordings_storage_location": (
            station.get("recordings_storage_location_id")
            or _default_storage_id("station_recordings")),
        "podcasts_storage_location": (
            station.get("podcasts_storage_location_id")
            or _default_storage_id("station_podcasts")),
        # Transmissão (frontend): o motor leve serve tudo na porta do
        # painel (8000 local / 443 no túnel). Senhas reais da estação.
        "frontend_type": station.get("frontend_type") or "icecast",
        "frontend_config": {
            "port": port,
            "source_pw": station.get("source_password") or "",
            "admin_pw": station.get("admin_password") or "",
            "relay_pw": station.get("relay_password") or "",
            "streamer_pw": station.get("streamer_password") or "",
            "max_listeners": station.get("max_listeners") or None,
            "banned_ips": station.get("banned_ips") or "",
            "banned_user_agents": station.get("banned_user_agents") or "",
            "banned_countries": banned_countries,
            "allowed_ips": station.get("allowed_ips") or "",
            "custom_config": "",
            "sc_license_id": "",
            "sc_user_id": "",
        },
        # AutoDJ (backend): motor leve em Python — os valores são os
        # reais da estação; Liquidsoap não roda aqui.
        "backend_type": station.get("backend_type") or "liquidsoap",
        "backend_config": {
            "crossfade_type": station.get("autodj_crossfade_method")
                              or "normal",
            # 0 é um valor válido (crossfade desligado): usar `or 2`
            # transformava 0 em 2 e o formulário mostrava 2 s mesmo
            # com o crossfade desligado no banco.
            "crossfade": (station.get("crossfade")
                          if station.get("crossfade") is not None else 2),
            "crossfade_smart_high": station.get("crossfade_smart_high")
                                    if station.get("crossfade_smart_high")
                                    is not None else -15,
            "crossfade_smart_medium": station.get("crossfade_smart_medium")
                                      if station.get("crossfade_smart_medium")
                                      is not None else -32,
            "crossfade_smart_margin": station.get("crossfade_smart_margin")
                                     if station.get("crossfade_smart_margin")
                                     is not None else 8,
            "write_playlists_to_liquidsoap": False,
            "share_encoders": False,
            "audio_processing_method": station.get(
                "audio_processing_method") or "none",
            "post_processing_include_live": True,
            "master_me_preset": "music_general",
            "master_me_loudness_target": -16,
            "stereo_tool_license_key": "",
            "enable_auto_cue": _bool(station.get("enable_auto_cue")),
            "enable_replaygain_metadata": _bool(
                station.get("enable_replaygain_metadata")),
            "telnet_port": None,
            "autodj_queue_length": (station.get("autodj_queue_size")
                                    if station.get("autodj_queue_size")
                                    is not None else 5),
            "use_manual_autodj": _bool(station.get("autodj_manual")),
            "reset_sequential_queues_on_restart": False,
            "charset": "UTF-8",
            "performance_mode": "disabled",
            # 0 = desligado: `or 120` devolvia 120 e ressalvar
            # religava a anti-duplicata sem o dono perceber.
            "duplicate_prevention_time_range": (
                station.get("autodj_duplicate_window")
                if station.get("autodj_duplicate_window") is not None
                else 120),
            "duplicate_prevention_artist_time_range": station.get(
                "autodj_artist_duplicate_window") or 0,
            "hls_enable_on_public_player": _bool(
                station.get("hls_show_in_player")),
            "hls_is_default": _bool(station.get("hls_is_default")),
            "hls_segment_length": (
                station.get("hls_segment_duration")
                if station.get("hls_segment_duration") is not None else 2),
            "hls_segments_in_playlist": (
                station.get("hls_segments")
                if station.get("hls_segments") is not None else 6),
            "hls_segments_overhead": station.get(
                "hls_segments_overhead")
                if station.get("hls_segments_overhead") is not None else 2,
            "record_streams": _bool(station.get("record_live")),
            "record_streams_format": station.get("record_format") or "mp3",
            "record_streams_bitrate": station.get("record_bitrate") or 128,
            "dj_buffer": (station.get("dj_buffer")
                          if station.get("dj_buffer") is not None else 5),
            # Texto ao vivo padrão e porta do DJ: antes o GET devolvia
            # fixo ("Transmissão ao vivo" / porta do encoder) e o PUT
            # não salvava — o valor sumia ao recarregar (auditoria
            # 2026-12-10). Agora lê/grava a coluna da estação.
            "live_broadcast_text": station.get("live_broadcast_text")
                                   or "Transmissão ao vivo",
            # Porta do DJ = o ouvinte TCP cru do encoder (8001), NÃO a
            # porta do painel (8000). Antes devolvia a porta do painel e
            # o formulário mostrava 8000 — quem configurava o BUTT com
            # 8000 caía no uvicorn, que fecha o corpo sem framing do
            # BUTT na hora, e o ao vivo não entrava. É a mesma porta do
            # cartão de conexão da aba Transmissão ao vivo.
            "dj_port": station.get("dj_port")
                       if station.get("dj_port") is not None
                       else _source_port(),
            "dj_mount_point": _dj_mount_point(station),
        },
        "branding_offline_text": station.get("branding_offline_text") or "",
        "branding_default_album_art_url":
            station.get("branding_default_album_art_url") or "",
        "branding_public_custom_css": station.get("branding_public_custom_css") or "",
        "branding_public_custom_js": station.get("branding_public_custom_js") or "",
        "branding_config": {
            "default_album_art_url":
                station.get("branding_default_album_art_url") or "",
            "public_custom_css": station.get("branding_public_custom_css") or "",
            "public_custom_js": station.get("branding_public_custom_js") or "",
            "offline_text": station.get("branding_offline_text") or "",
        },
        "links": {"self": f"/api/station/{station_id}/profile/edit"},
    }
    # Campos extras dos formularios (share_encoders, custom_config,
    # charset etc.) guardados em JSON: devolve por cima dos padroes.
    try:
        _extra = json.loads(station.get("station_config") or "{}")
    except Exception:
        _extra = {}
    for _sec in ("frontend_config", "backend_config"):
        if isinstance(_extra.get(_sec), dict):
            out[_sec].update(_extra[_sec])
    if not _can_see_secrets(user, station_id, "manage station profile",
                            "manage station broadcasting"):
        # Viewer/sem permissão não recebe senha de transmissão
        # (source/admin/relay/streamer), nem via station_config.
        for _pw in ("source_pw", "admin_pw", "relay_pw", "streamer_pw"):
            out["frontend_config"][_pw] = ""
    return out


@router.delete("/api/station/{station_id}/profile/edit")
def oficial_delete_profile_edit(station_id: int,
                                user: dict = Depends(require_admin)):
    # A lista de estações do admin usa links.self para editar (PUT) e
    # excluir (DELETE). Só existia GET/PUT, então excluir devolvia 405.
    import routes as _routes
    return _routes.delete_station(station_id, user)


@router.put("/api/station/{station_id}/profile/edit")
def oficial_put_profile_edit(station_id: int, payload: dict,
                             request: Request,
                             user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_before = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station profile")
    # Aceita os dois formatos: o formulario de Marca envia
    # offline_text/public_custom_css; o GET devolve branding_offline_text
    # etc. e a aba Editar reenvia com esse nome — sem isto, salvar a aba
    # Editar nao gravava texto offline/CSS/JS (voltava o valor antigo).
    # Campo PRESENTE (mesmo "" ou null) é o valor novo — limpar texto/
    # CSS/JS funciona; ausente não mexe. branding_config (formulário
    # Marca) presente vence o campo de topo reenviado velho.
    branding = {}
    for top_key, bc_key, col in (
            ("default_album_art_url", "default_album_art_url",
             "branding_default_album_art_url"),
            ("offline_text", "offline_text", "branding_offline_text"),
            ("public_custom_css", "public_custom_css",
             "branding_public_custom_css"),
            ("public_custom_js", "public_custom_js",
             "branding_public_custom_js")):
        if top_key in payload:
            branding[col] = payload[top_key] or ""
        elif f"branding_{bc_key}" in payload or col in payload:
            branding[col] = payload.get(col) or ""
    if "branding_background_url" in payload:
        branding["branding_background_url"] = \
            payload.get("branding_background_url") or ""
    bc = payload.get("branding_config")
    if isinstance(bc, dict):
        for key, col in (("default_album_art_url", "branding_default_album_art_url"),
                         ("offline_text", "branding_offline_text"),
                         ("public_custom_css", "branding_public_custom_css"),
                         ("public_custom_js", "branding_public_custom_js")):
            if key in bc:
                branding[col] = bc[key] or ""
    # A Capa Padrão tem DOIS controles no mesmo campo do banco: o upload
    # de arquivo (custom_assets/album_art) e o campo de texto "Default
    # Album Art URL" do formulário. O formulário carrega vazio quando a
    # página abre e não se atualiza quando o upload acontece — se o dono
    # sobe a foto e depois salva o formulário, o campo vazio apagava a
    # URL do arquivo que acabou de subir ("não tá salvando"). Por isso:
    # URL vazia no PUT NÃO apaga uma capa que é arquivo enviado (URL
    # /api/station/...); quem quiser remover a capa usa o excluir do
    # próprio upload, que grava NULL. URL de texto nova continua valendo.
    if branding.get("branding_default_album_art_url") == "":
        conn0 = get_conn()
        cur = conn0.execute(
            "SELECT branding_default_album_art_url FROM stations WHERE id=?",
            (station_id,)).fetchone()
        conn0.close()
        cur_val = cur[0] if cur else None
        if cur_val and str(cur_val).startswith("/api/station/"):
            branding.pop("branding_default_album_art_url", None)
    # Transmissão (frontend_config) e AutoDJ (backend_config): salva os
    # campos que o motor leve usa; porta do painel não muda por aqui.
    fc = payload.get("frontend_config") or {}
    cfg = {}
    if isinstance(fc, dict):
        if fc.get("source_pw"):
            cfg["source_password"] = fc["source_pw"]
        if fc.get("admin_pw"):
            cfg["admin_password"] = fc["admin_pw"]
        if "max_listeners" in fc:
            # null = limpar o limite (0 = sem limite); antes ignorado.
            cfg["max_listeners"] = fc["max_listeners"] or 0
        # relay/streamer: grava inclusive "" (limpar); antes o PUT
        # descartava e o GET devolvia ""/senha de source.
        if "relay_pw" in fc:
            cfg["relay_password"] = fc["relay_pw"] or ""
        if "streamer_pw" in fc:
            cfg["streamer_password"] = fc["streamer_pw"] or ""
        if fc.get("banned_ips") is not None:
            cfg["banned_ips"] = fc["banned_ips"]
        if fc.get("banned_user_agents") is not None:
            cfg["banned_user_agents"] = fc["banned_user_agents"]
        if fc.get("allowed_ips") is not None:
            cfg["allowed_ips"] = fc["allowed_ips"]
        if isinstance(fc.get("banned_countries"), list):
            cfg["banned_countries"] = ",".join(fc["banned_countries"])
    bk = payload.get("backend_config") or {}
    if isinstance(bk, dict):
        if bk.get("crossfade_type"):
            cfg["autodj_crossfade_method"] = bk["crossfade_type"]
        if bk.get("crossfade") is not None:
            cfg["crossfade"] = bk["crossfade"]
        if bk.get("crossfade_smart_high") is not None:
            cfg["crossfade_smart_high"] = bk["crossfade_smart_high"]
        if bk.get("crossfade_smart_medium") is not None:
            cfg["crossfade_smart_medium"] = bk["crossfade_smart_medium"]
        if bk.get("crossfade_smart_margin") is not None:
            cfg["crossfade_smart_margin"] = bk["crossfade_smart_margin"]
        if bk.get("autodj_queue_length") is not None:
            cfg["autodj_queue_size"] = bk["autodj_queue_length"]
        if bk.get("use_manual_autodj") is not None:
            cfg["autodj_manual"] = 1 if bk["use_manual_autodj"] else 0
        if bk.get("enable_auto_cue") is not None:
            cfg["enable_auto_cue"] = 1 if bk["enable_auto_cue"] else 0
        if bk.get("enable_replaygain_metadata") is not None:
            cfg["enable_replaygain_metadata"] = (
                1 if bk["enable_replaygain_metadata"] else 0)
        if bk.get("duplicate_prevention_time_range") is not None:
            cfg["autodj_duplicate_window"] = (
                bk["duplicate_prevention_time_range"])
        # Campos que o PUT não salvava (auditoria 2026-12-10): o valor
        # sumia ao recarregar porque nunca chegava ao banco.
        if "duplicate_prevention_artist_time_range" in bk:
            # null do formulário = limpar a janela do artista.
            cfg["autodj_artist_duplicate_window"] = (
                bk["duplicate_prevention_artist_time_range"] or 0)
        if bk.get("hls_segments_overhead") is not None:
            cfg["hls_segments_overhead"] = bk["hls_segments_overhead"]
        if bk.get("live_broadcast_text") is not None:
            cfg["live_broadcast_text"] = bk["live_broadcast_text"]
        if bk.get("dj_port") is not None:
            cfg["dj_port"] = bk["dj_port"]
        if bk.get("hls_enable_on_public_player") is not None:
            cfg["hls_show_in_player"] = (
                1 if bk["hls_enable_on_public_player"] else 0)
        if bk.get("hls_is_default") is not None:
            cfg["hls_is_default"] = 1 if bk["hls_is_default"] else 0
        if bk.get("hls_segment_length") is not None:
            cfg["hls_segment_duration"] = bk["hls_segment_length"]
        if bk.get("hls_segments_in_playlist") is not None:
            cfg["hls_segments"] = bk["hls_segments_in_playlist"]
        if bk.get("record_streams") is not None:
            cfg["record_live"] = 1 if bk["record_streams"] else 0
        if bk.get("record_streams_format"):
            cfg["record_format"] = bk["record_streams_format"]
        if bk.get("record_streams_bitrate") is not None:
            cfg["record_bitrate"] = bk["record_streams_bitrate"]
        if bk.get("dj_buffer") is not None:
            cfg["dj_buffer"] = bk["dj_buffer"]
        if "dj_mount_point" in bk:
            # Limpar volta ao padrão "/" (antes o antigo ficava).
            cfg["dj_mount_point"] = bk["dj_mount_point"] or "/"
        if bk.get("audio_processing_method"):
            cfg["audio_processing_method"] = bk["audio_processing_method"]
    # url é o campo do formulário; site_url vazio acompanhando não
    # pode apagar o valor (antes perdia a URL do site ao salvar).
    if payload.get("url"):
        cfg["site_url"] = payload["url"]
    elif payload.get("site_url") is not None:
        cfg["site_url"] = payload["site_url"]
    if payload.get("api_history_items") is not None:
        cfg["recent_songs_count"] = payload["api_history_items"]
    if payload.get("enable_public_page") is not None:
        cfg["enable_public_pages"] = payload["enable_public_page"]
    if payload.get("enable_on_demand") is not None:
        cfg["enable_on_demand"] = payload["enable_on_demand"]
    if payload.get("enable_on_demand_download") is not None:
        cfg["enable_on_demand_download"] = payload[
            "enable_on_demand_download"]
    if payload.get("enable_hls") is not None:
        cfg["hls_enabled"] = payload["enable_hls"]
    if payload.get("disconnect_deactivate_streamer") is not None:
        cfg["disconnect_deactivate_streamer"] = (
            payload["disconnect_deactivate_streamer"])
    if payload.get("max_bitrate") is not None:
        cfg["max_bitrate"] = payload["max_bitrate"]
    if payload.get("max_mounts") is not None:
        cfg["max_mounts"] = payload["max_mounts"]
    if payload.get("max_hls_streams") is not None:
        cfg["max_hls_streams"] = payload["max_hls_streams"]
    if payload.get("fallback_path") is not None:
        cfg["fallback_path"] = payload["fallback_path"]
    if payload.get("frontend_type"):
        cfg["frontend_type"] = payload["frontend_type"]
    if payload.get("backend_type"):
        cfg["backend_type"] = payload["backend_type"]
    # Campos dos formularios sem coluna propria (share_encoders,
    # custom_config, charset, performance_mode...): guarda em JSON
    # para o GET devolver igual — senao salvar nao persistia.
    _known_fc = {"port", "source_pw", "admin_pw", "max_listeners",
                 "banned_ips", "banned_user_agents", "banned_countries",
                 "allowed_ips"}
    _known_bk = {"crossfade_type", "crossfade", "crossfade_smart_high",
                 "crossfade_smart_medium", "crossfade_smart_margin",
                 "audio_processing_method", "enable_auto_cue",
                 "enable_replaygain_metadata", "autodj_queue_length",
                 "use_manual_autodj", "duplicate_prevention_time_range",
                 "duplicate_prevention_artist_time_range",
                 "hls_enable_on_public_player", "hls_is_default",
                 "hls_segment_length", "hls_segments_in_playlist",
                 "hls_segments_overhead", "record_streams",
                 "record_streams_format", "record_streams_bitrate",
                 "dj_buffer", "live_broadcast_text", "dj_port",
                 "dj_mount_point"}
    # Mescla com o já guardado: salvar só frontend_config não apaga os
    # extras de backend_config (e vice-versa); chave presente com
    # ""/null limpa só ela.
    _station_now = _station_or_404(station_id)
    try:
        _extra = json.loads(_station_now.get("station_config") or "{}")
        if not isinstance(_extra, dict):
            _extra = {}
    except ValueError:
        _extra = {}
    _extra_touched = False
    if isinstance(fc, dict) and fc:
        _extra.setdefault("frontend_config", {}).update({
            k: v for k, v in fc.items()
            if k not in _known_fc
            and not k.endswith("_pw") and "password" not in k})
        _extra_touched = True
    if isinstance(bk, dict) and bk:
        _extra.setdefault("backend_config", {}).update(
            {k: v for k, v in bk.items() if k not in _known_bk})
        _extra_touched = True
    if _extra_touched:
        cfg["station_config"] = json.dumps(_extra)
    updates = {**branding, **cfg}
    if updates:
        conn = get_conn()
        conn.execute(
            f"UPDATE stations SET {', '.join(f'{k}=?' for k in updates)}"
            " WHERE id=?", (*updates.values(), station_id))
        conn.commit()
        conn.close()
    # Aliases de topo não sobrescrevem os aninhados já gravados
    # (max_listeners/site_url de topo antigos apagavam os novos).
    _payload2 = dict(payload)
    if "max_listeners" in (payload.get("frontend_config") or {}):
        _payload2.pop("max_listeners", None)
    if payload.get("url"):
        _payload2["site_url"] = payload["url"]
    # enable_hls/enable_public_page (nomes do formulário) vencem os
    # aliases velhos hls_enabled/enable_public_pages reenviados no
    # mesmo payload (ligar HLS na aba não ligava).
    if payload.get("enable_hls") is not None:
        _payload2["hls_enabled"] = payload["enable_hls"]
    if payload.get("enable_public_page") is not None:
        _payload2["enable_public_pages"] = payload["enable_public_page"]
    _routes.update_station(station_id, _payload2, user)
    # Pós-processamento mudou (método/preset/alvo)? Reinicia só o
    # broadcaster desta estação p/ o encoder único subir com a nova
    # cadeia — sem isso, ligar o Stereo Tool só valia no próximo
    # restart do painel. Estação parada não é iniciada à toa.
    try:
        _bk_new = (payload.get("backend_config") or {})
        _proc_keys = ("audio_processing_method", "master_me_preset",
                      "master_me_loudness_target")
        if any(k in _bk_new for k in _proc_keys):
            from broadcast import _broadcasters, restart_broadcaster
            _b = _broadcasters.get(station_id)
            if _b is not None and _b.running:
                from broadcast import station_processing_filter
                if station_processing_filter(station_id) != \
                        getattr(_b, "processing_filter", ""):
                    restart_broadcaster(
                        station_id, _station_before["short_name"])
    except Exception:
        pass
    out = oficial_get_profile_edit(station_id, request, user)
    # O botão Ativar/Desativar do painel oficial mostra data.message num
    # aviso — sem ela o aviso vinha vazio. O formulário ignora a chave.
    if isinstance(out, dict):
        out["message"] = "Configurações guardadas."
    return out


def _custom_asset_path(station: dict, kind: str):
    dest_dir = BASE / "data" / "stations" / station["short_name"] / "branding"
    candidates = [dest_dir / f"{kind}{ext}"
                  for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp")]
    existing = [c for c in candidates if c.exists()]
    if not existing:
        return None
    # O mais NOVO vence (antes a ordem fixa de extensões servia a capa
    # antiga .png depois de subir uma nova .jpg).
    return max(existing, key=lambda c: c.stat().st_mtime)


@router.get("/api/station/{station_id}/custom_assets/{kind}")
def oficial_get_custom_asset(station_id: int, kind: str,
                             user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    key = {"background": "branding_background_url",
           "album_art": "branding_default_album_art_url"}.get(kind)
    if key is None:
        raise HTTPException(404, "Tipo de asset desconhecido")
    path = _custom_asset_path(station, kind)
    if path is not None:
        url = (f"/api/station/{station_id}/custom_assets/{kind}/file"
               f"?v={int(path.stat().st_mtime)}")
        return {"hasRecord": True, "url": url}
    url = station.get(key)
    return {"hasRecord": bool(url), "url": url or None}


@router.post("/api/station/{station_id}/custom_assets/{kind}")
async def oficial_post_custom_asset(station_id: int, kind: str,
                                    file: UploadFile = File(...),
                                    user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station profile")
    key = {"background": "branding_background_url",
           "album_art": "branding_default_album_art_url"}.get(kind)
    if key is None:
        raise HTTPException(404, "Tipo de asset desconhecido")
    ext = Path(file.filename or "asset.png").suffix.lower() or ".png"
    if ext not in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, GIF ou WebP)")
    data = await file.read()
    _check_image(data, limit=5 * 1024 * 1024)
    dest_dir = BASE / "data" / "stations" / station["short_name"] / "branding"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{kind}{ext}"
    tmp = upload_tmp_path(dest)
    tmp.write_bytes(data)
    tmp.replace(dest)
    # Extensões antigas saem: senão o GET podia servir a imagem velha.
    for old in dest_dir.glob(f"{kind}.*"):
        if old.is_file() and old != dest:
            old.unlink(missing_ok=True)
    url = f"/api/station/{station_id}/custom_assets/{kind}/file"
    conn = get_conn()
    conn.execute(f"UPDATE stations SET {key}=? WHERE id=?", (url, station_id))
    conn.commit()
    conn.close()
    return {"hasRecord": True,
            "url": f"{url}?v={int(dest.stat().st_mtime)}"}


@router.get("/api/station/{station_id}/custom_assets/{kind}/file")
def oficial_get_custom_asset_file(station_id: int, kind: str):
    station = _station_or_404(station_id)
    if kind not in ("background", "album_art"):
        raise HTTPException(404, "Tipo de asset desconhecido")
    path = _custom_asset_path(station, kind)
    if path is None:
        raise HTTPException(404, "Asset não encontrado")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@router.delete("/api/station/{station_id}/custom_assets/{kind}")
def oficial_delete_custom_asset(station_id: int, kind: str,
                                user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station profile")
    key = {"background": "branding_background_url",
           "album_art": "branding_default_album_art_url"}.get(kind)
    if key is None:
        raise HTTPException(404, "Tipo de asset desconhecido")
    dest_dir = BASE / "data" / "stations" / station["short_name"] / "branding"
    for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        path = dest_dir / f"{kind}{ext}"
        if path.exists():
            path.unlink()
    conn = get_conn()
    conn.execute(f"UPDATE stations SET {key}=NULL WHERE id=?", (station_id,))
    conn.commit()
    conn.close()
    return {"hasRecord": False, "url": None}


# --- Arquivo de fallback -------------------------------------------------------


# --- Logs da estação --------------------------------------------------------------

@router.get("/api/station/{station_id}/logs")
def oficial_station_logs(station_id: int,
                         user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    return [{
        "key": "server", "name": "Log do servidor",
        "path": "server.log", "tail": True,
        "links": {"self": f"/api/station/{station_id}/logs/raw"},
    }, {
        "key": "events", "name": "Eventos da estação",
        "path": "station_events", "tail": False,
        "links": {"self": f"/api/station/{station_id}/logs/events"},
    }]


@router.get("/api/station/{station_id}/logs/raw")
def oficial_station_logs_raw(station_id: int, request: Request,
                             user: dict = Depends(require_station_view)):
    """Log do servidor no formato oficial ApiLogContents ({contents,
    eof, position}). Antes devolvia um array de linhas e o visualizador
    lia data.contents — sempre undefined — mostrando "undefined" na tela.
    O StreamingLogView do Vue pede ?position=<bytes> a cada 2,5 s e
    espera só o conteúdo novo a partir dali.
    """
    _station_or_404(station_id)
    try:
        pos = int(request.query_params.get("position") or 0)
    except ValueError:
        pos = 0
    log_path = Path(__file__).resolve().parent.parent / "server.log"
    if log_path.exists() and log_path.stat().st_size > 0:
        data = log_path.read_bytes()
        size = len(data)
        if pos <= 0:
            # Primeira carga: últimas 200 linhas, posição no fim do arquivo.
            lines = data.splitlines()[-200:]
            contents = b"\n".join(lines).decode("utf-8", "replace")
            return {"contents": contents, "eof": False, "position": size}
        if pos >= size:
            return {"contents": "", "eof": False, "position": size}
        return {"contents": data[pos:].decode("utf-8", "replace"),
                "eof": False, "position": size}
    # Sem server.log no disco (systemd/journal): o log vivo é o
    # buffer em memória, igual ao /api/admin/logs/server — antes
    # voltava vazio e a aba de logs da estação parecia morta.
    from logbuffer import log_lines_since
    contents, new_pos, eof = log_lines_since(pos, 200)
    return {"contents": contents, "eof": eof, "position": new_pos}


@router.get("/api/station/{station_id}/logs/events")
def oficial_station_logs_events(station_id: int,
                               user: dict = Depends(require_station_view)):
    """Eventos da estação como texto (o FixedLogView espera contents)."""
    _station_or_404(station_id)
    conn = get_conn()
    rows = [dict(r) for r in conn.execute(
        "SELECT created_at, kind, message FROM station_events"
        " WHERE station_id=? ORDER BY id DESC LIMIT 200",
        (station_id,)).fetchall()]
    conn.close()
    lines = [f"{r.get('created_at') or ''} [{r.get('kind') or ''}]"
             f" {r.get('message') or ''}" for r in reversed(rows)]
    contents = "\n".join(lines)
    return {"contents": contents, "eof": True, "position": len(contents)}


# --- Controle do backend/frontend ---------------------------------------------------

def _api_status(message: str, success: bool = True, **extra) -> dict:
    """Resposta ApiStatus oficial ({success, formatted_message}).

    Os botões de ação do painel (Pular música, Desconectar, Iniciar,
    Parar, Reiniciar — useMakeApiCall e Restart.vue) leem
    data.formatted_message e data.success para montar o pop-up no canto
    superior direito. Nossos endpoints devolviam só {"status": ...}, sem
    esses dois campos — o toast vinha vazio, só a barra laranja com o X.
    """
    out = {"success": success, "formatted_message": message}
    out.update(extra)
    return out


@router.post("/api/station/{station_id}/restart")
def oficial_restart(station_id: int,
                    user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.restart_station(station_id, user)
    return _api_status("Transmissão reiniciada.", **result)


@router.post("/api/station/{station_id}/reload")
def oficial_reload(station_id: int,
                   user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.restart_station(station_id, user)
    return _api_status("Transmissão recarregada.", **result)


@router.post("/api/station/{station_id}/backend/start")
def oficial_backend_start(station_id: int,
                          user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.start_station(station_id, user)
    return _api_status("Transmissão iniciada.", **result)


def _stop_station(station_id: int):
    """Para a estação: desliga no banco e para o broadcaster."""
    station = _station_or_404(station_id)
    conn = get_conn()
    conn.execute("UPDATE stations SET is_enabled=0 WHERE id=?", (station_id,))
    conn.execute("DELETE FROM now_playing WHERE station_id=?", (station_id,))
    conn.commit()
    conn.close()
    try:
        from broadcast import get_broadcaster
        get_broadcaster(station_id, station["short_name"]).stop()
    except Exception:
        pass
    return _api_status("Transmissão parada.", status="stopped")


@router.post("/api/station/{station_id}/backend/stop")
def oficial_backend_stop(station_id: int,
                         user: dict = Depends(require_station_edit)):
    _require_manage(user, station_id, "manage station broadcasting")
    return _stop_station(station_id)


@router.post("/api/station/{station_id}/backend/restart")
def oficial_backend_restart(station_id: int,
                            user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.restart_station(station_id, user)
    return _api_status("Transmissão reiniciada.", **result)


@router.post("/api/station/{station_id}/backend/disconnect")
def oficial_backend_disconnect(station_id: int,
                               user: dict = Depends(require_station_edit)):
    from autodj import disconnect_live
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    was_live = disconnect_live(station_id)
    return _api_status("DJ ao vivo desconectado." if was_live
                       else "Nenhum DJ ao vivo conectado.",
                       status="disconnected")


@router.post("/api/station/{station_id}/backend/skip")
def oficial_backend_skip(station_id: int,
                         user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.skip_now_playing(station_id, user)
    return _api_status("Música pulada.", **result)


@router.post("/api/station/{station_id}/frontend/start")
def oficial_frontend_start(station_id: int,
                           user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.start_station(station_id, user)
    return _api_status("Transmissão iniciada.", **result)


@router.post("/api/station/{station_id}/frontend/stop")
def oficial_frontend_stop(station_id: int,
                          user: dict = Depends(require_station_edit)):
    _require_manage(user, station_id, "manage station broadcasting")
    return _stop_station(station_id)


@router.post("/api/station/{station_id}/frontend/restart")
def oficial_frontend_restart(station_id: int,
                             user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    result = _routes.restart_station(station_id, user)
    return _api_status("Transmissão reiniciada.", **result)


@router.post("/api/station/{station_id}/frontend/disconnect")
def oficial_frontend_disconnect(station_id: int,
                                user: dict = Depends(require_station_edit)):
    from autodj import disconnect_live
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    was_live = disconnect_live(station_id)
    return _api_status("DJ ao vivo desconectado." if was_live
                       else "Nenhum DJ ao vivo conectado.",
                       status="disconnected")


# --- Páginas proprietárias / não instaladas -----------------------------------------

def _stereo_tool_file(station: dict):
    from routes import DATA_DIR
    path = (DATA_DIR / "stations" / station["short_name"]
            / "stereo_tool.sts")
    return path if path.is_file() else None


@router.get("/api/station/{station_id}/stereo_tool_config")
def oficial_stereo_tool(station_id: int,
                        user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    # A tela lê data.url (download do .sts atual ou null). O arquivo
    # é guardado, mas o Stereo Tool não está instalado/executado
    # nesta versão leve.
    path = _stereo_tool_file(station)
    # Processamento REAL via cadeia FFmpeg equivalente no encoder
    # único da estação (broadcast.station_processing_filter) quando
    # Editar > AutoDJ > Pós-processamento = Stereo Tool. O binário
    # proprietário, a licença e os parâmetros internos do .sts NÃO
    # são executados — o arquivo é guardado/baixável e vale a cadeia
    # padrão (EQ + imagem estéreo + compressor + normalização +
    # limiter). Dito aqui p/ a tela/API não prometer o que não faz.
    from broadcast import station_processing_filter
    method = (station.get("audio_processing_method") or "none").lower()
    return {"is_installed": True,
            "engine": "ffmpeg-equivalent",
            "sts_executed": False,
            "processing_method": method,
            "processing_active": bool(
                station_processing_filter(station_id)),
            "url": (f"/api/station/{station_id}/stereo_tool_config/file"
                    if path else None),
            "message": ("Pós-processamento ativo via FFmpeg "
                        "(equivalente ao Stereo Tool) no encoder da "
                        "estação. O .sts é guardado, mas seus "
                        "parâmetros internos não são executados."
                        if method == "stereo_tool" else
                        "Equivalente FFmpeg disponível: ative em "
                        "Editar > AutoDJ > Pós-processamento > "
                        "Stereo Tool. O .sts é guardado, mas seus "
                        "parâmetros internos não são executados.")}


@router.post("/api/station/{station_id}/stereo_tool_config")
async def oficial_upload_stereo_tool(station_id: int, request: Request,
                                     user: dict = Depends(require_station_edit)):
    from routes import DATA_DIR
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    got = await _flow_upload_bytes(station, request,
                                   max_bytes=5 * 1024 * 1024)
    if got is None:
        return {"status": "chunk recebido"}
    filename, data = got
    if not filename.lower().endswith(".sts"):
        raise HTTPException(400, "Envie um arquivo .sts do Stereo Tool")
    dest_dir = DATA_DIR / "stations" / station["short_name"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "stereo_tool.sts").write_bytes(data)
    return {"success": True,
            "url": f"/api/station/{station_id}/stereo_tool_config/file"}


@router.get("/api/station/{station_id}/stereo_tool_config/file")
def oficial_download_stereo_tool(station_id: int,
                                 user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    path = _stereo_tool_file(station)
    if path is None:
        raise HTTPException(404, "Sem arquivo do Stereo Tool")
    return FileResponse(path, filename="stereo_tool.sts")


@router.delete("/api/station/{station_id}/stereo_tool_config")
def oficial_delete_stereo_tool(station_id: int,
                               user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    path = _stereo_tool_file(station)
    if path is not None:
        path.unlink(missing_ok=True)
    return {"success": True, "url": None}


@router.get("/api/station/{station_id}/liquidsoap-config")
def oficial_liquidsoap_config(station_id: int,
                              user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    # O motor leve não executa Liquidsoap: o editor mostra os trechos
    # personalizados salvos (se houver) e avisa que não são executados.
    contents = _json_obj(station.get("autodj_config"))
    sections = ["custom_config_top", "custom_config_pre_playlists",
                "custom_config_pre_live", "custom_config_pre_fade",
                "custom_config", "custom_config_bottom"]
    config_rows = [
        {"is_field": False,
         "markup": ("<p>O motor leve desta instalação não executa Liquidsoap:"
                    " as músicas são tocadas diretamente pelo motor Python."
                    " Os trechos abaixo são guardados, mas não afetam a"
                    " transmissão.</p>")},
    ]
    for name in sections:
        config_rows.append({"is_field": True, "field_name": name})
    return {
        "config": config_rows,
        "sections": sections,
        "contents": {name: contents.get(name) for name in sections},
    }


@router.put("/api/station/{station_id}/liquidsoap-config")
def oficial_put_liquidsoap_config(station_id: int, payload: dict,
                                  user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    # enable_liquidsoap_editing desligado: só admin edita o cru.
    if (not user.get("is_admin") and not setting_bool(
            get_settings(), "enable_liquidsoap_editing", True)):
        raise HTTPException(
            403, "Edição da configuração Liquidsoap desativada pelo "
                 "administrador.")
    # autodj_config também guarda chaves do motor (jingle_every_songs,
    # max_songs_per_artist_per_hour, crossfade_seconds...): mescla só
    # as seções do Liquidsoap, sem apagar o resto (antes salvar aqui
    # zerava a vinheta a cada X músicas configurada).
    contents = _json_obj(station.get("autodj_config"))
    for key, value in (payload or {}).items():
        if key.startswith("custom_config"):
            contents[key] = value
    conn = get_conn()
    conn.execute("UPDATE stations SET autodj_config=? WHERE id=?",
                 (json.dumps(contents), station_id))
    conn.commit()
    conn.close()
    return {"success": True,
            "message": "Configuração guardada (o motor leve não executa Liquidsoap)."}


@router.get("/api/station/{station_id}/liquidsoap-config/export")
def oficial_export_liquidsoap_config(station_id: int,
                                     user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    contents = _json_obj(station.get("autodj_config"))
    text = "\n".join(f"# {k}\n{v or ''}" for k, v in contents.items()
                      if k.startswith("custom_config"))
    return JSONResponse(
        content={"config": text},
        headers={"Content-Disposition":
                 f"attachment; filename=liquidsoap-{station['short_name']}.liq"})


@router.post("/api/station/{station_id}/liquidsoap-config/import")
def oficial_import_liquidsoap_config(station_id: int, payload: dict,
                                     user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    raise HTTPException(
        400, "Importar Liquidsoap não é suportado: o motor leve não executa"
        " scripts Liquidsoap.")


@router.get("/api/station/{station_id}/export")
def oficial_station_export(station_id: int,
                           user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    return {"success": True, "message": "Exportação disponível no painel antigo."}


# --- HLS streams ---------------------------------------------------------------------

def _azura_hls_stream(station: dict, row: dict) -> dict:
    return {
        "id": row["id"], "name": row.get("name"),
        "format": row.get("format") or "aac",
        "bitrate": int(row.get("bitrate") or 128),
        # Sem links.self o formulário não tinha URL para editar/excluir.
        "links": {"self": f"/api/station/{station['id']}"
                          f"/hls_stream/{row['id']}"},
    }


@router.get("/api/station/{station_id}/hls_streams")
def oficial_hls_streams(station_id: int, request: Request,
                        user: dict = Depends(require_station_view)):
    import routes as _routes
    station = _station_or_404(station_id)
    rows = [_azura_hls_stream(station, r)
            for r in _routes.list_hls_streams(station_id, user)]
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(rows, row_count, current, search, keys=("name",))


@router.post("/api/station/{station_id}/hls_streams")
def oficial_create_hls_stream(station_id: int, payload: dict,
                              user: dict = Depends(require_station_edit)):
    # Criar pela tela oficial era 405 (só existia o GET).
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    created = _routes.create_hls_stream(station_id, payload, user)
    return _azura_hls_stream(station, created)


@router.get("/api/station/{station_id}/hls_stream/{stream_id}")
def oficial_get_hls_stream(station_id: int, stream_id: int,
                           user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    row = _row_in_station("station_hls_streams", stream_id, station_id,
                          "Stream HLS")
    return _azura_hls_stream(station, row)


@router.put("/api/station/{station_id}/hls_stream/{stream_id}")
def oficial_update_hls_stream(station_id: int, stream_id: int,
                              payload: dict,
                              user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    _row_in_station("station_hls_streams", stream_id, station_id,
                    "Stream HLS")
    updated = _routes.update_hls_stream(stream_id, payload, user)
    return _azura_hls_stream(station, updated)


@router.delete("/api/station/{station_id}/hls_stream/{stream_id}")
def oficial_delete_hls_stream(station_id: int, stream_id: int,
                              user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    _row_in_station("station_hls_streams", stream_id, station_id,
                    "Stream HLS")
    return _routes.delete_hls_stream(stream_id, user)


# --- Arquivo de fallback (caminhos oficiais) ----------------------------------

@router.get("/api/station/{station_id}/fallback")
def oficial_get_fallback(station_id: int,
                         user: dict = Depends(require_station_view)):
    import routes as _routes
    station = _station_or_404(station_id)
    current = _routes.get_fallback(station_id, user)
    return {"hasRecord": bool(current.get("url")),
            "url": current.get("url")}


@router.post("/api/station/{station_id}/fallback")
async def oficial_upload_fallback(station_id: int, request: Request,
                                  user: dict = Depends(require_station_edit)):
    import routes as _routes
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    # O Vue manda via FlowUpload (file_data + flow*): antes o endpoint
    # esperava só `file` e o upload do fallback recebia 422 na tela.
    got = await _flow_upload_bytes(station, request)
    if got is None:
        return {"status": "chunk recebido"}
    filename, data = got

    class _Upload:
        def __init__(self):
            self.filename = filename
        async def read(self, size=-1):
            if getattr(self, '_sent', False):
                return b''
            self._sent = True
            return data
    uploaded = await _routes.upload_fallback(station_id, _Upload(), user)
    return {"hasRecord": True, "url": uploaded.get("url")}


@router.delete("/api/station/{station_id}/fallback")
def oficial_delete_fallback(station_id: int,
                            user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _require_manage(user, station_id, "manage station automation")
    from routes import _fallback_file
    path = _fallback_file(station)
    if path and path.exists():
        path.unlink()
    conn = get_conn()
    conn.execute("UPDATE stations SET fallback_path=NULL WHERE id=?", (station_id,))
    conn.commit()
    conn.close()
    return {"hasRecord": False, "url": None}


@router.get("/api/station/{station_id}/fallback/file")
def oficial_download_fallback(station_id: int):
    import routes as _routes
    return _routes.download_fallback(station_id)


# --- Atualizar metadados (modal do Perfil) --------------------------------------

@router.post("/api/station/{station_id}/nowplaying/update")
def oficial_nowplaying_update_station(station_id: int, payload: dict,
                                     user: dict = Depends(require_station_edit)):
    import routes as _routes
    _station_or_404(station_id)
    _require_manage(user, station_id, "manage station broadcasting")
    return _routes.update_now_playing_metadata(station_id, payload, user)
