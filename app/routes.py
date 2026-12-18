"""Rotas da API — toda ação do painel passa por aqui, como no AzuraCast."""

import asyncio
import base64
import json
import os
import queue
import random
import re
import secrets
import subprocess
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from fastapi import (
    APIRouter, Cookie, Depends, File, Form, Header, HTTPException, Request,
    UploadFile, WebSocket, WebSocketDisconnect,
)
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse

from auth import (
    SESSION_KEY_NAMES,
    create_api_token,
    create_api_token_record,
    get_current_user,
    hash_password,
    require_admin,
    revoke_api_token,
    totp_new_secret,
    totp_verify,
    verify_password,
)
from autodj import (
    UploadRejected,
    _resolve_remote_url,
    analyze_audio,
    check_audio_upload,
    finalize_audio_upload,
    folder_used_bytes,
    max_upload_bytes,
    quota_for_station,
    upload_tmp_path,
    enqueue_media,
    ensure_queue,
    get_current_next,
    get_now_playing,
    import_media_file,
    live_dj_name,
    live_is_fresh,
    live_push,
    mark_queue_cleared,
    media_dir,
    pick_next_song,
    probe_media,
    radio_stream,
    streamer_schedule_ok,
    _window_start_date,
)
from backup import export_backup, import_backup, list_backups
from broadcast import (get_broadcaster, get_mount_transcoder,
                       media_type_for_format)
from database import (analytics_level, client_ip_from_request,
                      get_conn, get_settings, listener_daily_stats,
                      resolve_base_url, setting_bool,
                      url_blocked_as_local)
from version import get_version
from siteapp import (
    APK_MAX_BYTES,
    apk_dir,
    apk_download_url,
    apk_exists,
    apk_file_path,
    build_preview,
    clear_apk_meta,
    get_station_site,
    github_status,
    list_templates,
    list_working_files,
    presence_rows,
    publish_station,
    read_working_file,
    record_site_presence,
    record_site_visit,
    revert_working_file,
    set_apk_meta,
    site_settings_overlay,
    upsert_station_site,
    visitors_stats,
    working_model,
    write_working_file,
)
from timeutil import now_local, parse_utc, to_station_tz, valid_timezone
from ffmpeg import get_ffmpeg, get_ffprobe
from geo import ip_hash, parse_user_agent, resolve_country, resolve_location_async
from passkey import (
    _b64url_decode,
    new_challenge,
    rp_from_request,
    store_challenge,
    take_challenge,
)

BASE = Path(__file__).resolve().parent.parent
DATA_DIR = BASE / "data"

router = APIRouter()


def _can_view_station(user, station_id):
    """Ver a estação: admin ou 'view station management' nela (oficial)."""
    if user.get("is_admin"):
        return True
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM role_permissions WHERE station_id=? "
            "AND action_name='view station management' AND role_id IN "
            "(SELECT role_id FROM user_roles WHERE user_id=? UNION "
            "SELECT role_id FROM users WHERE id=?) LIMIT 1",
            (station_id, user["id"], user["id"])).fetchone()
        if row:
            return True
        row = conn.execute(
            "SELECT 1 FROM role_permissions WHERE station_id IS NULL "
            "AND action_name='administer all' AND role_id IN "
            "(SELECT role_id FROM user_roles WHERE user_id=? UNION "
            "SELECT role_id FROM users WHERE id=?) LIMIT 1",
            (user["id"], user["id"])).fetchone()
        return bool(row)
    finally:
        conn.close()


def _station_id_for_request(request: Request):
    """Resolve o station_id da rota a partir dos parâmetros do caminho
    (station_id direto, ou o dono do objeto: playlist, mídia, streamer,
    mount, webhook, remote, fila, agenda, podcast, episódio, SFTP, HLS,
    grupo, pasta, ouvinte, item não processável). None se não achar."""
    p = request.path_params
    path = request.url.path
    if "station_id" in p:
        return int(p["station_id"])
    if "group_id" in p:
        tbl = "playlist_groups"
        row = _lookup_station(tbl, p["group_id"])
        if row is not None:
            return row
    if "folder_id" in p:
        row = _lookup_station("playlist_folders", p["folder_id"])
        if row is not None:
            return row
    conn = get_conn()
    try:
        lookups = [
            ("playlist_id", "SELECT station_id FROM playlists WHERE id=?"),
            ("media_id", "SELECT station_id FROM media WHERE id=?"),
            ("streamer_id", "SELECT station_id FROM streamers WHERE id=?"),
            ("mount_id", "SELECT station_id FROM mount_points WHERE id=?"),
            ("webhook_id", "SELECT station_id FROM webhooks WHERE id=?"),
            ("remote_id", "SELECT station_id FROM station_remotes WHERE id=?"),
            ("queue_id", "SELECT station_id FROM station_queue WHERE id=?"),
            ("podcast_id", "SELECT station_id FROM podcasts WHERE id=?"),
            ("sftp_id", "SELECT station_id FROM sftp_users WHERE id=?"),
            ("stream_id", "SELECT station_id FROM station_hls_streams WHERE id=?"),
            ("listener_id", "SELECT station_id FROM listeners WHERE id=?"),
            ("item_id", "SELECT station_id FROM unprocessable_media WHERE id=?"),
            ("episode_id", "SELECT podcast_id FROM podcast_episodes WHERE id=?"),
        ]
        for key, sql in lookups:
            if key in p:
                row = conn.execute(sql, (p[key],)).fetchone()
                if not row:
                    return None
                if key == "episode_id":
                    row2 = conn.execute(
                        "SELECT station_id FROM podcasts WHERE id=?",
                        (row[0],)).fetchone()
                    return row2[0] if row2 else None
                return row[0]
        if "schedule_id" in p:
            if "/streamers/schedule/" in path:
                row = conn.execute(
                    "SELECT streamer_id FROM streamer_schedule WHERE id=?",
                    (p["schedule_id"],)).fetchone()
                if not row:
                    return None
                row = conn.execute(
                    "SELECT station_id FROM streamers WHERE id=?",
                    (row[0],)).fetchone()
                return row[0] if row else None
            row = conn.execute(
                "SELECT playlist_id FROM schedule WHERE id=?",
                (p["schedule_id"],)).fetchone()
            if not row:
                return None
            row = conn.execute(
                "SELECT station_id FROM playlists WHERE id=?",
                (row[0],)).fetchone()
            return row[0] if row else None
        if "request_id" in p:
            row = conn.execute(
                "SELECT station_id FROM station_requests WHERE id=?",
                (p["request_id"],)).fetchone()
            return row[0] if row else None
    finally:
        conn.close()
    return None


def _lookup_station(table, obj_id):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT station_id FROM %s WHERE id=?" % table,
            (obj_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def require_station_view(request: Request,
                         user: dict = Depends(get_current_user)):
    """Login + pode VER a estação (qualquer papel nela, ou admin)."""
    sid = _station_id_for_request(request)
    if sid is None:
        raise HTTPException(404, "Estação não encontrada")
    if not _can_view_station(user, sid):
        raise HTTPException(403, "Sem permissão para ver esta estação")
    # Logs/relatórios exigem a permissão de visualização própria.
    path = request.url.path
    if "/logs" in path and not user_can(user, sid, "view station logs"):
        raise HTTPException(403, "Sem permissão para ver os logs")
    if "/reports/" in path and not user_can(
            user, sid, "view station reports"):
        raise HTTPException(403, "Sem permissão para ver os relatórios")
    return user


# Recurso da rota -> permissão oficial exigida para escrever nele.
# Igual ao AzuraCast oficial: sem fallback "qualquer manage station *".
_ROUTE_PERMISSIONS = (
    (("streamers", "streamer"), "manage station streamers"),
    (("remotes", "remote"), "manage station remotes"),
    (("mounts", "mount"), "manage station mounts"),
    (("webhooks", "webhook"), "manage station web hooks"),
    (("podcasts", "podcast", "podcast-episodes"), "manage station podcasts"),
    (("playlists", "playlist", "playlist-groups", "playlist-folders",
      "schedule", "autodj", "autodj-config", "hora-certa", "queue",
      "requests", "stereo_tool_config"), "manage station automation"),
    (("media", "files", "unprocessable", "sftp", "sftp-users",
      "sftp-user"), "manage station media"),
    (("hls", "hls-streams", "hls_streams", "hls_stream", "fallback",
      "liquidsoap-config", "backend",
      "frontend", "restart", "reload", "start", "skip", "recordings",
      "listeners"), "manage station broadcasting"),
    (("branding", "custom_assets", "profile", "site"),
     "manage station profile"),
)


def _permission_for_request(request: Request) -> str:
    parts = [p for p in request.url.path.split("/") if p]
    # Apagar arquivo de mídia exige 'delete station media' (oficial);
    # apagar capa/custom-fields continua 'manage station media'.
    if request.method == "DELETE" and "media" in parts and \
            "art" not in parts and "custom-fields" not in parts and \
            "playlists" not in parts:
        return "delete station media"
    for names, permission in _ROUTE_PERMISSIONS:
        if any(p in names for p in parts):
            return permission
    # PUT da estação e demais ações de estação: perfil.
    return "manage station profile"


def require_station_edit(request: Request,
                         user: dict = Depends(get_current_user)):
    """Login + permissão oficial do recurso da rota nesta estação."""
    sid = _station_id_for_request(request)
    if sid is None:
        raise HTTPException(404, "Estação não encontrada")
    permission = _permission_for_request(request)
    if not user_can(user, sid, permission):
        raise HTTPException(
            403, "Sem permissão para gerenciar este recurso nesta estação")
    return user


def require_station_live(request: Request,
                         user: dict = Depends(get_current_user)):
    """Login + operar AO VIVO: transmissão ou DJs (oficial)."""
    sid = _station_id_for_request(request)
    if sid is None:
        raise HTTPException(404, "Estação não encontrada")
    if not (user_can(user, sid, "manage station broadcasting")
            or user_can(user, sid, "manage station streamers")):
        raise HTTPException(403, "Sem permissão para operar esta estação")
    return user


@router.get("/api/health")
def health():
    return {"status": "ok"}


@router.get("/favicon.ico")
def favicon():
    """Ícone Troço Rádios (laranja) na aba do navegador."""
    path = (Path(__file__).resolve().parent.parent / "frontend" / "img"
            / "favicon-troco-radios.png")
    if path.exists():
        return FileResponse(path, media_type="image/png")
    raise HTTPException(404, "Favicon não encontrado")


def _station_or_404(station_id: int):
    conn = get_conn()
    row = conn.execute("SELECT * FROM stations WHERE id=?", (station_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Estação não encontrada")
    station = dict(row)
    station["logo_url"] = _station_logo_url(station)
    return station


def _station_logo_path(station: dict):
    """Arquivo do logo da estação (data/stations/<short>/logo.<ext>)."""
    folder = BASE / "data" / "stations" / station["short_name"]
    for ext in ("png", "jpg", "jpeg", "webp", "gif"):
        path = folder / f"logo.{ext}"
        if path.exists():
            return path
    return None


def _station_logo_url(station: dict):
    path = _station_logo_path(station)
    if not path:
        return None
    # ?v=mtime: logo novo com a mesma URL servia o antigo do cache.
    return f"/api/stations/{station['id']}/logo?v={int(path.stat().st_mtime)}"


def _row_or_404(table: str, row_id: int, label: str):
    conn = get_conn()
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, f"{label} não encontrado")
    return dict(row)


# ---------- Autenticação ----------

# Freio de força bruta do login JSON (o form oficial já tinha o seu):
# 10 falhas em 10 min por (IP, e-mail) -> 429; sucesso limpa.
_API_LOGIN_FAILURES: dict = {}
_API_LOGIN_LOCK = threading.Lock()


def _api_login_key(request, email):
    ip = client_ip_from_request(request) if request is not None else ""
    return (ip.strip(), (email or "").strip().lower())


def _api_login_blocked(key) -> bool:
    import time as _t
    now = _t.time()
    with _API_LOGIN_LOCK:
        hits = [t for t in _API_LOGIN_FAILURES.get(key, [])
                if now - t < 600]
        _API_LOGIN_FAILURES[key] = hits
        return len(hits) >= 10


def _api_login_failed(key) -> None:
    import time as _t
    with _API_LOGIN_LOCK:
        _API_LOGIN_FAILURES.setdefault(key, []).append(_t.time())
        if len(_API_LOGIN_FAILURES) > 5000:
            now = _t.time()
            for k in [k for k, v in _API_LOGIN_FAILURES.items()
                      if not v or now - v[-1] >= 600]:
                _API_LOGIN_FAILURES.pop(k, None)


@router.post("/api/login")
def login(payload: dict, request: Request = None):
    key = _api_login_key(request, payload.get("email", ""))
    if _api_login_blocked(key):
        raise HTTPException(429, "Muitas tentativas de login. Aguarde "
                                 "alguns minutos e tente novamente.")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM users WHERE email=?", (payload.get("email", ""),)
    ).fetchone()
    conn.close()
    if not row or not verify_password(payload.get("password", ""), row["password_hash"]):
        _api_login_failed(key)
        raise HTTPException(401, "E-mail ou senha inválidos")
    with _API_LOGIN_LOCK:
        _API_LOGIN_FAILURES.pop(key, None)
    if row["totp_enabled"]:
        temp = secrets.token_hex(24)
        conn = get_conn()
        conn.execute("DELETE FROM twofa_pending WHERE user_id=?", (row["id"],))
        conn.execute(
            "INSERT INTO twofa_pending (token, user_id) VALUES (?,?)", (temp, row["id"]))
        conn.commit()
        conn.close()
        return {"needs_2fa": True, "temp_token": temp}
    token = create_api_token(row["id"])
    return {"token": token, "user": {"id": row["id"], "email": row["email"],
                                     "name": row["name"], "is_admin": row["is_admin"]}}


@router.post("/api/logout")
def logout(authorization: str = Header(default=""),
           azura_token: str = Cookie(default="")):
    # Revoga só a sessão desta requisição (Bearer ou cookie), nunca
    # as outras sessões do usuário.
    if authorization.startswith("Bearer "):
        revoke_api_token(authorization[7:])
    elif azura_token:
        revoke_api_token(azura_token)
    return {"status": "ok"}


@router.post("/api/account/password")
def change_password(payload: dict, user: dict = Depends(get_current_user)):
    current = payload.get("current_password") or ""
    new = payload.get("new_password") or ""
    confirm = payload.get("new_password2")
    if confirm is not None and confirm != new:
        raise HTTPException(400, "A confirmação não bate com a nova senha")
    if len(new) < 6:
        raise HTTPException(400, "A nova senha precisa de ao menos 6 caracteres")
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    if not row or not verify_password(current, row["password_hash"]):
        conn.close()
        raise HTTPException(400, "Senha atual incorreta")
    conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                 (hash_password(new), user["id"]))
    conn.commit()
    conn.close()
    log_audit(user, "update", "User", user["email"],
              {"password": "alterada"})
    return {"status": "saved"}


@router.get("/api/me")
def me(user: dict = Depends(get_current_user)):
    return {"id": user["id"], "email": user["email"], "name": user["name"],
            "is_admin": user["is_admin"]}


# ---------- Estações ----------

# Campos da estação que nunca vão para viewer/público/lista: senhas de
# transmissão/admin, bloqueios, porta do DJ, config interna e caminhos
# do servidor. Quem gerencia perfil/transmissão vê pelo formulário de
# edição (get_station/update_station tratam esse caso à parte).
_STATION_SENSITIVE_FIELDS = (
    "source_password", "admin_password", "relay_password",
    "streamer_password", "banned_ips",
    "banned_user_agents", "banned_countries", "allowed_ips", "dj_port",
    "station_config", "autodj_config", "radio_base_dir", "fallback_path",
    "media_storage_location_id", "recordings_storage_location_id",
    "podcasts_storage_location_id",
)


def _public_station_row(station):
    """Cópia da estação sem senhas nem config interna/caminhos (nunca
    vazar senha de transmissão, banned_ips, dj_port, station_config ou
    caminho do servidor numa resposta pública, de lista ou de viewer)."""
    s = dict(station)
    for key in _STATION_SENSITIVE_FIELDS:
        s.pop(key, None)
    return s


def _bool_value(value, default=False):
    """Bool de payload JSON/formulário: False/0/"0"/"false" é desligado
    (o `or` comum transformava is_enabled=false em ligado)."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on", "yes", "sim")
    return bool(value)


def _can_see_station_passwords(user, station_id):
    """Senha de transmissão/admin só para admin ou quem gerencia o
    perfil/transmissão da estação — viewer e quem só gerencia mídia
    (qualquer "manage station *" conta como edit) não veem."""
    if not user:
        return False
    if user.get("is_admin"):
        return True
    return (user_can(user, station_id, "manage station profile")
            or user_can(user, station_id, "manage station broadcasting"))


def _next_dj_port(conn, requested=None, exclude_station_id=None):
    """Porta do DJ única por estação: a pedida se estiver livre, senão
    a próxima livre a partir de 8001 (nunca duplica a de outra rádio,
    senão o transmissor entra na estação errada)."""
    used = set()
    for row in conn.execute(
            "SELECT id, dj_port FROM stations WHERE dj_port IS NOT NULL"):
        if exclude_station_id is not None and row[0] == exclude_station_id:
            continue
        try:
            used.add(int(row[1]))
        except (TypeError, ValueError):
            pass
    try:
        want = int(requested) if requested not in (None, "") else None
    except (TypeError, ValueError):
        want = None
    if want and 1024 <= want <= 65535 and want not in used:
        return want
    port = 8001
    while port in used:
        port += 1
    return port


def _normalize_mount_name(name):
    """Nome de mount sempre com / na frente ("/radio.aac"), sem espaços
    nem query — é assim que ele é gravado e procurado no /listen."""
    name = str(name or "").strip().split("?")[0].split("#")[0].strip()
    if not name:
        return ""
    return name if name.startswith("/") else "/" + name


def _normalize_days(value):
    """Dias da semana no padrão oficial (ISO): 1=segunda .. 7=domingo.
    Sem valor, todos os dias. Aceita CSV ou lista; descarta 0/8+ (o
    padrão antigo "0,1,2,3,4,5,6" nunca casava no domingo no motor,
    que usa isoweekday)."""
    if value is None or value == "":
        return "1,2,3,4,5,6,7"
    if isinstance(value, (list, tuple, set)):
        parts = list(value)
    else:
        parts = str(value).split(",")
    days = []
    for part in parts:
        try:
            day = int(str(part).strip())
        except (TypeError, ValueError):
            continue
        if 1 <= day <= 7 and day not in days:
            days.append(day)
    return ",".join(str(d) for d in sorted(days)) or "1,2,3,4,5,6,7"


def _row_in_station_or_404(table, row_id, station_id, label):
    """IDOR: o recurso do id precisa pertencer à estação da rota —
    conferir só a permissão na estação do caminho deixava editar
    mídia/playlist/podcast de outra rádio trocando o id."""
    row = _row_or_404(table, row_id, label)
    if row.get("station_id") != station_id:
        raise HTTPException(404, f"{label} não encontrado")
    return row


@router.get("/api/stations")
def list_stations(user: dict = Depends(get_current_user)):
    conn = get_conn()
    rows = conn.execute("SELECT * FROM stations ORDER BY name").fetchall()
    conn.close()
    if not user.get("is_admin"):
        rows = [r for r in rows if _can_view_station(user, r["id"])]
    return [_public_station_row(r) for r in rows]


def _slug_short_name(name: str) -> str:
    # Gera o apelido (URL stub) a partir do nome, como o AzuraCast
    # oficial faz quando o campo vem vazio: minúsculas, sem acento e
    # só letras e números (ex.: "Rádio Teste" -> "radioteste").
    import re
    import unicodedata
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", text.lower())



def _needs_setup() -> bool:
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) c FROM users").fetchone()["c"] == 0
    finally:
        conn.close()


@router.get("/api/setup/status")
def setup_status():
    """Instalação nova (sem nenhum usuário) pede a tela de setup,
    igual ao AzuraCast oficial."""
    return {"needs_setup": _needs_setup()}


@router.post("/api/setup")
def setup_first_run(payload: dict):
    """Primeiro acesso: cria a conta de administrador (e-mail e senha
    escolhidos pela pessoa) e a primeira rádio, como no oficial.
    Só funciona enquanto não existe nenhum usuário."""
    if not _needs_setup():
        raise HTTPException(409, "A instalação já foi concluída")
    email = (payload.get("email") or "").strip()
    password = payload.get("password") or ""
    name = (payload.get("name") or "").strip() or "Administrador"
    station_name = (payload.get("station_name") or "").strip()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(400, "E-mail inválido")
    if len(password) < 8:
        raise HTTPException(400, "A senha precisa ter ao menos 8 caracteres")
    if not station_name:
        raise HTTPException(400, "Informe o nome da rádio")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO users (email, password_hash, name, is_admin)"
        " VALUES (?,?,?,1)",
        (email, hash_password(password), name))
    user_id = cur.lastrowid
    conn.execute(
        "INSERT OR IGNORE INTO roles (name, permissions)"
        " VALUES ('Administrador', '[]')")
    conn.commit()
    conn.close()
    admin = {"id": user_id, "email": email, "name": name, "is_admin": 1}
    station = create_station({
        "name": station_name,
        "description": (payload.get("station_description") or "").strip(),
        "timezone": payload.get("timezone") or "America/Sao_Paulo",
    }, admin)
    return {"status": "ok", "email": email,
            "station": {"id": station["id"], "name": station["name"],
                        "short_name": station["short_name"]}}


@router.post("/api/stations")
def create_station(payload: dict, user: dict = Depends(require_admin)):
    name = (payload.get("name") or "").strip()
    short = (payload.get("short_name") or "").strip().lower()
    # Igual ao AzuraCast oficial: o apelido é opcional no formulário
    # (a validação do Vue só exige o nome). Vazio, ele é gerado do nome.
    auto_short = not short
    if not short:
        short = _slug_short_name(name)
    if not name or not short:
        raise HTTPException(400, "name e short_name são obrigatórios")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]*", short):
        raise HTTPException(
            400, "link curto inválido (só letras, números, _ e -)")
    tz = payload.get("timezone", "America/Sao_Paulo") or "America/Sao_Paulo"
    if not valid_timezone(tz):
        raise HTTPException(400, "timezone inválido")
    # Respeita o formulário: is_enabled=false nasce DESLIGADA (antes o
    # campo era ignorado e a estação nascia tocando). HLS nasce
    # DESLIGADO por padrão (o default da coluna é 1) — só liga se o
    # pedido trouxer enable_hls/hls_enabled verdadeiro.
    is_enabled = _bool_value(payload.get("is_enabled"), True)
    hls_raw = payload.get("enable_hls", payload.get("hls_enabled"))
    hls_enabled = _bool_value(hls_raw, False)
    backend_cfg = payload.get("backend_config") or {}
    dj_port_req = payload.get("dj_port")
    if dj_port_req is None and isinstance(backend_cfg, dict):
        dj_port_req = backend_cfg.get("dj_port")
    conn = get_conn()
    station_id = None
    attempt = short
    for i in range(10):
        try:
            cur = conn.execute(
                "INSERT INTO stations (name, short_name, description, genre,"
                " site_url, timezone, is_enabled, hls_enabled, dj_port)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (name, attempt, payload.get("description", ""),
                 payload.get("genre", ""), payload.get("site_url", ""), tz,
                 1 if is_enabled else 0, 1 if hls_enabled else 0,
                 _next_dj_port(conn, dj_port_req)),
            )
            conn.commit()
            station_id = cur.lastrowid
            short = attempt
            break
        except Exception:
            conn.rollback()
            if not auto_short:
                conn.close()
                raise HTTPException(400, "short_name já existe")
            # Apelido gerado já existe: tenta com sufixo (radioteste2...).
            attempt = f"{short}{i + 2}"
    if station_id is None:
        conn.close()
        raise HTTPException(400, "short_name já existe")
    conn.execute(
        "INSERT INTO mount_points (station_id, name, format, bitrate, is_default)"
        " VALUES (?,?,?,?,1)",
        (station_id, "/radio.aac", "aac", 64),  # padrão do projeto: so AAC 64
    )
    # Estação nova já nasce com os três locais de armazenamento e o
    # diretório base preenchidos (senão o formulário de edição abre
    # com esses campos vazios).
    from database import station_storage_location_id as _own_loc
    _vals = {
        "media_storage_location_id": _own_loc(conn, "station_media", short),
        "recordings_storage_location_id": _own_loc(conn, "station_recordings", short),
        "podcasts_storage_location_id": _own_loc(conn, "station_podcasts", short),
        "radio_base_dir": str(DATA_DIR / "stations" / short),
    }
    conn.execute(
        "UPDATE stations SET media_storage_location_id=?,"
        " recordings_storage_location_id=?, podcasts_storage_location_id=?,"
        " radio_base_dir=? WHERE id=?",
        (*_vals.values(), station_id))
    conn.commit()
    row = conn.execute("SELECT * FROM stations WHERE id=?", (station_id,)).fetchone()
    conn.close()
    log_audit(user, "create", "Station", name, {"short_name": short})
    # Estação nova já nasce tocando (antes o broadcaster só nascia no
    # startup do servidor ou no primeiro ouvinte).
    if row["is_enabled"]:
        try:
            get_broadcaster(station_id, short)
        except Exception:
            pass
    return dict(row)


@router.get("/api/stations/{station_id}")
def get_station(station_id: int, user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    d = dict(station)
    # URLs publicadas do site/app (station_site) — chaves separadas para
    # não confundir com stations.site_url (o site da rádio no cadastro).
    site = get_station_site(station_id)
    d["site_pub_url"] = site.get("site_url") or ""
    d["app_pub_url"] = site.get("app_url") or ""
    # APK enviado no painel tem prioridade sobre a URL do GitHub Releases.
    d["apk_pub_url"] = (apk_download_url(station["short_name"])
                        if apk_exists(station["short_name"])
                        else site.get("apk_url") or "")
    if not _can_see_station_passwords(user, station_id):
        return _public_station_row(d)
    return d


@router.put("/api/stations/{station_id}")
def update_station(station_id: int, payload: dict, user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    if not user_can(user, station_id, "manage station profile"):
        raise HTTPException(403, "Sem permissão para editar esta estação")
    fields = {k: payload[k] for k in
              ("name", "description", "genre", "site_url", "timezone", "is_enabled",
               "enable_requests", "request_delay", "request_threshold",
               "requests_only_via_playlists", "enable_public_pages",
               "enable_on_demand", "enable_on_demand_download",
               "max_listeners", "source_password", "admin_password",
               "relay_password", "streamer_password",
               "banned_ips", "banned_user_agents", "banned_countries",
               "hls_segment_duration", "hls_segments", "hls_show_in_player",
               "record_live", "record_format", "record_bitrate",
               "enable_public_api", "recent_songs_count",
               "max_bitrate", "max_mounts", "max_hls_streams",
               "enable_streamers", "disconnect_deactivate_streamer",
               "dj_mount_point", "dj_buffer", "hls_is_default", "allowed_ips",
               "hls_enabled", "dj_port",
               "enable_auto_cue", "enable_replaygain_metadata",
               "audio_processing_method", "crossfade_smart_high",
               "crossfade_smart_medium", "crossfade_smart_margin",
               "radio_base_dir")
              if k in payload}
    # Locais de armazenamento: o formulário envia o id em
    # media_storage_location (etc.); a coluna é *_storage_location_id.
    for _key, _col in (
            ("media_storage_location", "media_storage_location_id"),
            ("recordings_storage_location", "recordings_storage_location_id"),
            ("podcasts_storage_location", "podcasts_storage_location_id")):
        if _key in payload:
            _v = payload[_key]
            try:
                fields[_col] = (int(_v) if str(_v).strip() not in ("", "None")
                                else None)
            except (TypeError, ValueError):
                pass
    # Troca do link curto (short_name): o oficial permite editar; a pasta de
    # dados da estação (mídia, HLS, gravações) é renomeada junto.
    new_short = (payload.get("short_name") or "").strip().lower()
    if new_short and new_short != station["short_name"]:
        import re as _re
        if not _re.fullmatch(r"[a-z0-9][a-z0-9_\-]*", new_short):
            raise HTTPException(400, "link curto inválido (só letras, números, _ e -)")
        conn0 = get_conn()
        clash = conn0.execute(
            "SELECT id FROM stations WHERE short_name=? AND id!=?",
            (new_short, station_id)).fetchone()
        conn0.close()
        if clash:
            raise HTTPException(400, "já existe uma estação com esse link curto")
        from broadcast import _broadcasters, restart_broadcaster
        _old_b = _broadcasters.get(station_id)
        if _old_b is not None:
            _old_b.stop()  # para o broadcaster antes de renomear a pasta
        old_dir = DATA_DIR / "stations" / station["short_name"]
        new_dir = DATA_DIR / "stations" / new_short
        try:
            if old_dir.exists() and not new_dir.exists():
                old_dir.rename(new_dir)
        except OSError as e:
            raise HTTPException(500, f"não foi possível renomear a pasta: {e}")
        fields["short_name"] = new_short
        if station.get("is_enabled"):
            restart_broadcaster(station_id, new_short)  # sobe com o novo apelido
    if "timezone" in fields and not valid_timezone(fields["timezone"]):
        raise HTTPException(400, "timezone inválido")
    # Campos sensíveis (senhas, bloqueios, porta do DJ, caminhos,
    # limites) só quem gerencia perfil/transmissão altera: "edit" aqui
    # é qualquer "manage station *", inclusive só mídia. Sem a
    # permissão, o campo é ignorado (o resto do salvar continua).
    if not _can_see_station_passwords(user, station_id):
        for _key in ("source_password", "admin_password",
                     "relay_password", "streamer_password", "banned_ips",
                     "banned_user_agents", "banned_countries",
                     "allowed_ips", "dj_port", "radio_base_dir",
                     "media_storage_location_id",
                     "recordings_storage_location_id",
                     "podcasts_storage_location_id", "max_bitrate",
                     "max_mounts", "max_hls_streams", "max_listeners"):
            fields.pop(_key, None)
    if "dj_port" in fields:
        # Porta do DJ única: pedida ocupada/inválida vira a próxima
        # livre, nunca duplica a de outra estação.
        _conn_port = get_conn()
        try:
            fields["dj_port"] = _next_dj_port(
                _conn_port, fields["dj_port"],
                exclude_station_id=station_id)
        finally:
            _conn_port.close()
    for _key in ("is_enabled", "hls_enabled"):
        if _key in fields:
            fields[_key] = 1 if _bool_value(fields[_key]) else 0
    if not fields:
        if not _can_see_station_passwords(user, station_id):
            return _public_station_row(station)
        return station
    conn = get_conn()
    conn.execute(
        f"UPDATE stations SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), station_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM stations WHERE id=?", (station_id,)).fetchone()
    conn.close()
    if "is_enabled" in fields and bool(fields["is_enabled"]) != bool(station["is_enabled"]):
        from webhooks import fire
        fire(station_id, "station_online" if fields["is_enabled"]
             else "station_offline", {})
        # Reativou: a transmissão nasce agora (antes só no restart do
        # servidor ou no primeiro ouvinte). Desativou: para a transmissão.
        if fields["is_enabled"]:
            try:
                get_broadcaster(station_id, row["short_name"])
            except Exception:
                pass
        else:
            from broadcast import _broadcasters
            b = _broadcasters.get(station_id)
            if b is not None:
                b.stop()
    if not _can_see_station_passwords(user, station_id):
        return _public_station_row(dict(row))
    return dict(row)


@router.delete("/api/stations/{station_id}")
def delete_station(station_id: int, user: dict = Depends(require_admin)):
    station = _station_or_404(station_id)
    # Para a transmissão antes de apagar (senão um trecho longo de relay
    # continuaria tocando em segundo plano sem estação no banco).
    try:
        from broadcast import _broadcasters
        _b = _broadcasters.get(station_id)
        if _b is not None:
            _b.stop()
    except Exception:
        pass
    conn = get_conn()
    try:
        media_ids = [r[0] for r in conn.execute(
            "SELECT id FROM media WHERE station_id=?", (station_id,))]
        playlist_ids = [r[0] for r in conn.execute(
            "SELECT id FROM playlists WHERE station_id=?", (station_id,))]
        podcast_ids = [r[0] for r in conn.execute(
            "SELECT id FROM podcasts WHERE station_id=?", (station_id,))]
        streamer_ids = [r[0] for r in conn.execute(
            "SELECT id FROM streamers WHERE station_id=?", (station_id,))]
        group_ids = [r[0] for r in conn.execute(
            "SELECT id FROM playlist_groups WHERE station_id=?", (station_id,))]
        # Arquivos fora da pasta da estação (gravações etc.): só dentro
        # de data/, nunca caminho arbitrário gravado no banco.
        extra_files = []
        for table, col in (("streamer_broadcasts", "recording_path"),
                           ("podcast_episodes", "media_path")):
            try:
                if table == "podcast_episodes":
                    rows = conn.execute(
                        "SELECT e.media_path, e.art_path FROM podcast_episodes e"
                        " JOIN podcasts p ON p.id=e.podcast_id"
                        " WHERE p.station_id=?", (station_id,)).fetchall()
                    extra_files += [v for r in rows for v in r if v]
                else:
                    extra_files += [r[0] for r in conn.execute(
                        f"SELECT {col} FROM {table} WHERE station_id=?",
                        (station_id,)) if r[0]]
            except Exception:
                pass
        loc_ids = [station.get(c) for c in (
            "media_storage_location_id", "recordings_storage_location_id",
            "podcasts_storage_location_id") if station.get(c)]
        def _del_in(table, col, ids):
            if ids:
                conn.execute(
                    f"DELETE FROM {table} WHERE {col} IN"
                    f" ({','.join('?' * len(ids))})", ids)
        # Dependentes sem station_id próprio primeiro.
        _del_in("media_custom_fields", "media_id", media_ids)
        _del_in("playlist_media", "playlist_id", playlist_ids)
        _del_in("playlist_media", "media_id", media_ids)
        _del_in("playlist_members", "playlist_id", playlist_ids)
        _del_in("playlist_members", "member_playlist_id", playlist_ids)
        _del_in("playlist_group_members", "group_id", group_ids)
        _del_in("playlist_group_members", "playlist_id", playlist_ids)
        _del_in("podcast_episodes", "podcast_id", podcast_ids)
        _del_in("streamer_schedule", "streamer_id", streamer_ids)
        # Toda tabela com station_id (podcasts, sftp_users, hls, remotes,
        # analytics, site, role_permissions, unprocessable, dj_tokens...):
        # antes só uma lista fixa era limpa e o resto ficava órfão.
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            if table in ("stations", "sqlite_sequence"):
                continue
            cols = [r["name"] for r in conn.execute(
                f"PRAGMA table_info({table})")]
            if "station_id" in cols:
                conn.execute(f"DELETE FROM {table} WHERE station_id=?",
                             (station_id,))
        conn.execute("DELETE FROM stations WHERE id=?", (station_id,))
        # Locais de armazenamento individuais da estação (pasta dela):
        # local compartilhado/padrão de outra estação não sai.
        for loc_id in loc_ids:
            row = conn.execute(
                "SELECT path FROM storage_locations WHERE id=?",
                (loc_id,)).fetchone()
            if row and f"/stations/{station['short_name']}" in str(row[0]):
                conn.execute("DELETE FROM storage_locations WHERE id=?",
                             (loc_id,))
        conn.commit()
    finally:
        conn.close()
    # Arquivos da estação inteira (mídia, arte, podcasts, gravações,
    # branding, logo, fallback): antes ficavam no disco p/ sempre.
    short = station["short_name"]
    if short and "/" not in short and "\\" not in short and short not in (".", ".."):
        import shutil as _shutil
        _shutil.rmtree(DATA_DIR / "stations" / short, ignore_errors=True)
    for raw in extra_files:
        try:
            fp = Path(raw)
            if not fp.is_absolute():
                fp = DATA_DIR / raw
            fp = fp.resolve()
            if DATA_DIR.resolve() in fp.parents and fp.is_file():
                fp.unlink()
        except Exception:
            pass
    log_audit(user, "delete", "Station", station_id)
    return {"status": "deleted"}


@router.post("/api/stations/{station_id}/start")
def start_station(station_id: int, user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    conn = get_conn()
    conn.execute("UPDATE stations SET is_enabled=1 WHERE id=?", (station_id,))
    conn.execute("DELETE FROM now_playing WHERE station_id=?", (station_id,))
    conn.commit()
    conn.close()
    try:
        get_broadcaster(station_id, station["short_name"])
    except Exception:
        pass
    return {"status": "started"}


@router.post("/api/stations/{station_id}/restart")
def restart_station(station_id: int, user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    conn = get_conn()
    conn.execute("UPDATE stations SET is_enabled=1 WHERE id=?", (station_id,))
    conn.execute("DELETE FROM now_playing WHERE station_id=?", (station_id,))
    # Fila: só sobrevive o que pertence a playlists com keep_queue=1.
    conn.execute(
        "DELETE FROM station_queue WHERE station_id=? AND is_played=0"
        " AND (playlist_id IS NULL OR playlist_id NOT IN"
        " (SELECT id FROM playlists WHERE keep_queue=1))",
        (station_id,))
    conn.commit()
    conn.close()
    # Reinicia a transmissão de verdade (antes só limpava o now playing).
    try:
        from broadcast import restart_broadcaster
        restart_broadcaster(station_id, station["short_name"])
    except Exception:
        pass
    return {"status": "restarted"}


@router.post("/api/stations/{station_id}/hls")
def set_station_hls(station_id: int, payload: dict,
                    user: dict = Depends(require_station_edit)):
    """Liga/desliga o HLS da estação (reinicia a transmissão)."""
    station = _station_or_404(station_id)
    enabled = 1 if payload.get("enabled") else 0
    conn = get_conn()
    conn.execute("UPDATE stations SET hls_enabled=? WHERE id=?",
                 (enabled, station_id))
    conn.commit()
    conn.close()
    if station.get("is_enabled"):
        from broadcast import restart_broadcaster
        restart_broadcaster(station_id, station["short_name"])
    return {"status": "saved", "hls_enabled": enabled}


@router.get("/api/stations/{station_id}/hls-streams")
def list_hls_streams(station_id: int, user: dict = Depends(require_station_view)):
    """Streams HLS da estação (nome, formato, bitrate) — como o AzuraCast."""
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM station_hls_streams WHERE station_id=? ORDER BY id",
        (station_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


_HLS_FORMATS = ("aac", "aac_he", "aac_he_v2", "mp3", "opus")


def _restart_if_hls_on(station):
    if station.get("is_enabled") and station.get("hls_enabled"):
        try:
            from broadcast import restart_broadcaster
            restart_broadcaster(station["id"], station["short_name"])
        except Exception:
            pass


@router.post("/api/stations/{station_id}/hls-streams")
def create_hls_stream(station_id: int, payload: dict,
                      user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    max_hls = station.get("max_hls_streams") or 0
    name = (payload.get("name") or "").strip()
    fmt = (payload.get("format") or "aac").strip().lower()
    bitrate = int(payload.get("bitrate", 128) or 128)
    if not name:
        raise HTTPException(400, "name é obrigatório")
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise HTTPException(400, "nome do stream HLS: só letras, números e _")
    # Formatos oficiais do formulário (aac_he/aac_he_v2 eram recusados).
    if fmt not in _HLS_FORMATS:
        raise HTTPException(400, "formato inválido (aac, aac_he, aac_he_v2, mp3 ou opus)")
    max_br = station.get("max_bitrate") or 0
    if max_br > 0 and bitrate > max_br:
        raise HTTPException(400, f"bitrate acima do máximo da estação ({max_br} kbps)")
    conn = get_conn()
    if max_hls > 0:
        n = conn.execute("SELECT COUNT(*) FROM station_hls_streams WHERE station_id=?",
                         (station_id,)).fetchone()[0]
        if n >= max_hls:
            conn.close()
            raise HTTPException(400, f"limite de streams HLS atingido ({max_hls})")
    dup = conn.execute(
        "SELECT id FROM station_hls_streams WHERE station_id=? AND name=?",
        (station_id, name)).fetchone()
    if dup:
        conn.close()
        raise HTTPException(400, "já existe um stream HLS com esse nome")
    cur = conn.execute(
        "INSERT INTO station_hls_streams (station_id, name, format, bitrate)"
        " VALUES (?,?,?,?)", (station_id, name, fmt, bitrate))
    conn.commit()
    row = conn.execute("SELECT * FROM station_hls_streams WHERE id=?",
                       (cur.lastrowid,)).fetchone()
    conn.close()
    _restart_if_hls_on(station)
    return dict(row)


@router.put("/api/hls-streams/{stream_id}")
def update_hls_stream(stream_id: int, payload: dict,
                      user: dict = Depends(require_station_edit)):
    row = _row_or_404("station_hls_streams", stream_id, "Stream HLS")
    fields = {k: payload[k] for k in ("name", "format", "bitrate") if k in payload}
    if "format" in fields:
        fields["format"] = str(fields["format"] or "").strip().lower()
        if fields["format"] not in _HLS_FORMATS:
            raise HTTPException(400, "formato inválido (aac, aac_he, aac_he_v2, mp3 ou opus)")
    if "name" in fields:
        fields["name"] = str(fields["name"] or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+", fields["name"]):
            raise HTTPException(400, "nome do stream HLS: só letras, números e _")
    if "bitrate" in fields:
        try:
            fields["bitrate"] = int(fields["bitrate"] or 128)
        except (TypeError, ValueError):
            raise HTTPException(400, "bitrate inválido")
        st = _station_or_404(row["station_id"])
        max_br = st.get("max_bitrate") or 0
        if max_br > 0 and fields["bitrate"] > max_br:
            raise HTTPException(400, f"bitrate acima do máximo da estação ({max_br} kbps)")
    if not fields:
        return dict(row)
    conn = get_conn()
    if "name" in fields:
        dup = conn.execute(
            "SELECT id FROM station_hls_streams WHERE station_id=?"
            " AND name=? AND id<>?",
            (row["station_id"], fields["name"], stream_id)).fetchone()
        if dup:
            conn.close()
            raise HTTPException(400, "já existe um stream HLS com esse nome")
    conn.execute(
        f"UPDATE station_hls_streams SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), stream_id))
    conn.commit()
    row = conn.execute("SELECT * FROM station_hls_streams WHERE id=?",
                       (stream_id,)).fetchone()
    conn.close()
    _restart_if_hls_on(_station_or_404(row["station_id"]))
    return dict(row)


@router.delete("/api/hls-streams/{stream_id}")
def delete_hls_stream(stream_id: int, user: dict = Depends(require_station_edit)):
    row = _row_or_404("station_hls_streams", stream_id, "Stream HLS")
    conn = get_conn()
    conn.execute("DELETE FROM station_hls_streams WHERE id=?", (stream_id,))
    conn.commit()
    conn.close()
    _restart_if_hls_on(_station_or_404(row["station_id"]))
    return {"status": "deleted"}


@router.get("/api/stations/{station_id}/recordings")
def list_recordings(station_id: int, user: dict = Depends(require_station_view)):
    """Gravações das transmissões ao vivo (arquivos em recordings/)."""
    station = _station_or_404(station_id)
    rec_dir = DATA_DIR / "stations" / station["short_name"] / "recordings"
    out = []
    if rec_dir.exists():
        for p in sorted(rec_dir.iterdir(), key=lambda x: x.stat().st_mtime,
                        reverse=True):
            if p.is_file():
                out.append({"name": p.name, "size": p.stat().st_size,
                            "mtime": int(p.stat().st_mtime)})
    return out


@router.delete("/api/stations/{station_id}/recordings/{name}")
def delete_recording(station_id: int, name: str,
                     user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    rec_dir = (DATA_DIR / "stations" / station["short_name"]
               / "recordings").resolve()
    target = (rec_dir / name).resolve()
    if rec_dir not in target.parents:
        raise HTTPException(400, "nome inválido")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Gravação não encontrada")
    target.unlink()
    return {"status": "deleted"}


@router.get("/api/stations/{station_id}/recordings/{name}")
def download_recording(station_id: int, name: str,
                       user: dict = Depends(require_station_view)):
    # Gravação de DJ só com login + permissão na estação (view acima);
    # sem login o Depends já devolve 401.
    station = _station_or_404(station_id)
    rec_dir = (DATA_DIR / "stations" / station["short_name"]
               / "recordings").resolve()
    target = (rec_dir / name).resolve()
    if rec_dir not in target.parents:
        raise HTTPException(400, "nome inválido")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Gravação não encontrada")
    return FileResponse(target, filename=name)


@router.post("/api/stations/{station_id}/clone")
def clone_station(station_id: int, user: dict = Depends(require_admin)):
    """Clona a estação (só admin): configurações, playlists/músicas,
    mounts, webhooks, remotes, DJs, SFTP, podcasts/episódios, HLS e
    agendamentos — com ARQUIVOS PRÓPRIOS (cópia no disco, não o mesmo
    arquivo da origem), porta do DJ e senhas novas (estação, DJs e
    SFTP; relay sem senha) e agendas apontando p/ o clone. O clone
    nasce DESLIGADO p/ não subir transmissão/CPU sem o dono pedir."""
    import shutil as _shutil
    station = _station_or_404(station_id)
    conn = get_conn()
    base_short = (station["short_name"] + "-copia").strip()
    short = base_short
    n = 2
    while conn.execute("SELECT 1 FROM stations WHERE short_name=?",
                       (short,)).fetchone():
        short = f"{base_short}-{n}"
        n += 1
    src_dir = DATA_DIR / "stations" / station["short_name"]
    dst_dir = DATA_DIR / "stations" / short
    try:
        # Arquivos próprios: mídia, arte, podcasts, branding, foto dos
        # DJs e logo. Gravações/HLS/cache de upload não são clonados.
        for sub in ("media", "art", "podcasts", "branding", "streamer_art"):
            if (src_dir / sub).exists():
                _shutil.copytree(
                    src_dir / sub, dst_dir / sub,
                    ignore=_shutil.ignore_patterns(".flow_tmp", ".upload-*",
                                                   ".sftp-upload-*"))
        dst_dir.mkdir(parents=True, exist_ok=True)
        for logo in src_dir.glob("logo.*"):
            if logo.is_file():
                _shutil.copy2(logo, dst_dir / logo.name)

        def _own_path(old):
            """Caminho gravado da origem -> mesmo arquivo no clone."""
            if not old:
                return old
            text = str(old)
            marker = f"/stations/{station['short_name']}/"
            if marker in text:
                return str(dst_dir / text.split(marker, 1)[1])
            if text.startswith(f"stations/{station['short_name']}/"):
                return f"stations/{short}/" + text.split("/", 2)[2]
            return text

        cols = [r["name"] for r in conn.execute("PRAGMA table_info(stations)")]
        vals = {c: station[c] for c in cols if c not in ("id", "short_name", "name")}
        vals["short_name"] = short
        vals["name"] = station["name"] + " (cópia)"
        vals["is_enabled"] = 0
        if "dj_port" in vals:
            vals["dj_port"] = _next_dj_port(conn)
        for pw_col in ("source_password", "admin_password"):
            if pw_col in vals:
                vals[pw_col] = secrets.token_urlsafe(12)
        if vals.get("fallback_path"):
            vals["fallback_path"] = _own_path(vals["fallback_path"])
            if not Path(vals["fallback_path"]).exists():
                # Fallback fora de media/ (clones antigos): copia p/ media/.
                src_fb = Path(station["fallback_path"])
                if src_fb.exists():
                    dest_fb = dst_dir / "media" / src_fb.name
                    dest_fb.parent.mkdir(parents=True, exist_ok=True)
                    _shutil.copy2(src_fb, dest_fb)
                    vals["fallback_path"] = str(dest_fb)
                else:
                    vals["fallback_path"] = ""
        for url_col in ("branding_background_url",
                        "branding_default_album_art_url"):
            if vals.get(url_col):
                vals[url_col] = str(vals[url_col]).replace(
                    f"/api/station/{station_id}/", "/api/station/{new_id}/")
        if "radio_base_dir" in vals:
            vals["radio_base_dir"] = str(dst_dir)
        if "queue_cleared_until" in vals:
            vals["queue_cleared_until"] = ""
        keys = ", ".join(vals.keys())
        cur = conn.execute(
            f"INSERT INTO stations ({keys}) VALUES ({','.join('?' * len(vals))})",
            list(vals.values()))
        new_id = cur.lastrowid
        for url_col in ("branding_background_url",
                        "branding_default_album_art_url"):
            if vals.get(url_col) and "{new_id}" in str(vals[url_col]):
                conn.execute(
                    f"UPDATE stations SET {url_col}=? WHERE id=?",
                    (str(vals[url_col]).replace("{new_id}", str(new_id)), new_id))
        # Locais de armazenamento próprios do clone (cota da origem).
        try:
            from database import station_storage_location_id
            loc_vals = {}
            for col, stype in (
                    ("media_storage_location_id", "station_media"),
                    ("recordings_storage_location_id", "station_recordings"),
                    ("podcasts_storage_location_id", "station_podcasts")):
                if col in cols:
                    new_loc = station_storage_location_id(conn, stype, short)
                    old_loc = station.get(col)
                    if old_loc:
                        q = conn.execute(
                            "SELECT quota_bytes FROM storage_locations"
                            " WHERE id=?", (old_loc,)).fetchone()
                        if q and q[0]:
                            conn.execute(
                                "UPDATE storage_locations SET quota_bytes=?"
                                " WHERE id=?", (q[0], new_loc))
                    loc_vals[col] = new_loc
            if loc_vals:
                conn.execute(
                    "UPDATE stations SET "
                    + ", ".join(f"{k}=?" for k in loc_vals) + " WHERE id=?",
                    (*loc_vals.values(), new_id))
        except Exception:
            pass

        def _clone_rows(table, transform=None, where="station_id=?",
                        params=None):
            tcols = [r["name"] for r in conn.execute(
                f"PRAGMA table_info({table})")]
            mapping = {}
            for row in conn.execute(
                    f"SELECT * FROM {table} WHERE {where}",
                    params if params is not None else (station_id,)).fetchall():
                rvals = {c: row[c] for c in tcols if c != "id"}
                if "station_id" in rvals:
                    rvals["station_id"] = new_id
                if transform is not None:
                    rvals = transform(dict(row), rvals)
                    if rvals is None:
                        continue
                rkeys = ", ".join(rvals.keys())
                cur2 = conn.execute(
                    f"INSERT INTO {table} ({rkeys})"
                    f" VALUES ({','.join('?' * len(rvals))})",
                    list(rvals.values()))
                mapping[row["id"]] = cur2.lastrowid
            return mapping

        media_map = _clone_rows("media", lambda row, v: {
            **v, "path": _own_path(row["path"]),
            "art_path": _own_path(row.get("art_path") or "")})
        # Arte copiada tem o id antigo no nome: renomeia p/ o id novo.
        for old_mid, new_mid in media_map.items():
            row = conn.execute("SELECT art_path FROM media WHERE id=?",
                               (new_mid,)).fetchone()
            if row and row[0] and Path(row[0]).exists():
                art_p = Path(row[0])
                if art_p.stem == str(old_mid):
                    new_art = art_p.with_name(f"{new_mid}{art_p.suffix}")
                    if not new_art.exists():
                        art_p.rename(new_art)
                    conn.execute("UPDATE media SET art_path=? WHERE id=?",
                                 (str(new_art), new_mid))
            # Campos personalizados acompanham a música clonada.
            conn.execute(
                "INSERT OR IGNORE INTO media_custom_fields"
                " (media_id, field_id, value) SELECT ?, field_id, value"
                " FROM media_custom_fields WHERE media_id=?",
                (new_mid, old_mid))
        folder_map = _clone_rows("playlist_folders")
        playlist_map = _clone_rows("playlists", lambda row, v: {
            **v, "folder_id": folder_map.get(row.get("folder_id"))})
        for old_pid, new_pid in playlist_map.items():
            for pm in conn.execute(
                    "SELECT * FROM playlist_media WHERE playlist_id=?",
                    (old_pid,)).fetchall():
                if pm["media_id"] in media_map:
                    conn.execute(
                        "INSERT OR IGNORE INTO playlist_media"
                        " (playlist_id, media_id, position) VALUES (?,?,?)",
                        (new_pid, media_map[pm["media_id"]],
                         pm["position"] if "position" in pm.keys() else 0))
        group_map = _clone_rows("playlist_groups")
        for old_gid, new_gid in group_map.items():
            for gm in conn.execute(
                    "SELECT * FROM playlist_group_members WHERE group_id=?",
                    (old_gid,)).fetchall():
                if gm["playlist_id"] in playlist_map:
                    conn.execute(
                        "INSERT OR IGNORE INTO playlist_group_members"
                        " (group_id, playlist_id, weight) VALUES (?,?,?)",
                        (new_gid, playlist_map[gm["playlist_id"]],
                         gm["weight"] if "weight" in gm.keys() else 3))
        for old_pid, new_pid in playlist_map.items():
            for pm in conn.execute(
                    "SELECT * FROM playlist_members WHERE playlist_id=?",
                    (old_pid,)).fetchall():
                if pm["member_playlist_id"] in playlist_map:
                    conn.execute(
                        "INSERT OR IGNORE INTO playlist_members"
                        " (playlist_id, member_playlist_id, weight)"
                        " VALUES (?,?,?)",
                        (new_pid, playlist_map[pm["member_playlist_id"]],
                         pm["weight"] if "weight" in pm.keys() else 3))
        # Agenda das playlists: playlist e estação DO CLONE.
        _clone_rows("schedule", lambda row, v: (
            {**v, "playlist_id": playlist_map[row["playlist_id"]]}
            if row["playlist_id"] in playlist_map else None))
        _clone_rows("mount_points", lambda row, v: {
            **v, "intro_path": _own_path(row.get("intro_path") or "")})
        _clone_rows("webhooks")
        _clone_rows("station_hls_streams")
        _clone_rows("station_remotes", lambda row, v: {
            **v, "admin_password": "", "source_password": ""})
        streamer_map = _clone_rows("streamers", lambda row, v: {
            **v, "password_hash": hash_password(secrets.token_urlsafe(12)),
            "reactivate_at": "",
            "art_path": _own_path(row.get("art_path") or "")})
        for old_sid, new_sid in streamer_map.items():
            row = conn.execute("SELECT art_path FROM streamers WHERE id=?",
                               (new_sid,)).fetchone()
            if row and row[0]:
                art_p = DATA_DIR / row[0] if not Path(row[0]).is_absolute() \
                    else Path(row[0])
                if art_p.exists() and art_p.stem == str(old_sid):
                    new_art = art_p.with_name(f"{new_sid}{art_p.suffix}")
                    if not new_art.exists():
                        art_p.rename(new_art)
                    conn.execute(
                        "UPDATE streamers SET art_path=? WHERE id=?",
                        (str(new_art.relative_to(DATA_DIR)), new_sid))
            # Agenda do DJ clonado aponta p/ o DJ do clone.
            scols = [r["name"] for r in conn.execute(
                "PRAGMA table_info(streamer_schedule)") if r["name"] != "id"]
            conn.execute(
                "INSERT INTO streamer_schedule ("
                + ", ".join(scols) + ") SELECT "
                + ", ".join("?" if c == "streamer_id" else c for c in scols)
                + " FROM streamer_schedule WHERE streamer_id=?",
                (new_sid, old_sid))
        _clone_rows("sftp_users", lambda row, v: {
            **v, "password_hash": hash_password(secrets.token_urlsafe(12))})
        podcast_map = _clone_rows("podcasts", lambda row, v: {
            **v, "playlist_id": playlist_map.get(row.get("playlist_id")),
            "art_path": _own_path(row.get("art_path") or "")})
        for old_pod, new_pod in podcast_map.items():
            # Arte do podcast tem o id antigo no nome (podcasts/<id>.<ext>).
            row = conn.execute("SELECT art_path FROM podcasts WHERE id=?",
                               (new_pod,)).fetchone()
            if row and row[0] and Path(row[0]).exists():
                art_p = Path(row[0])
                if art_p.stem == str(old_pod):
                    new_art = art_p.with_name(f"{new_pod}{art_p.suffix}")
                    if not new_art.exists():
                        art_p.rename(new_art)
                    conn.execute("UPDATE podcasts SET art_path=? WHERE id=?",
                                 (str(new_art), new_pod))
            ecols = [r["name"] for r in conn.execute(
                "PRAGMA table_info(podcast_episodes)")]
            for ep in conn.execute(
                    "SELECT * FROM podcast_episodes WHERE podcast_id=?",
                    (old_pod,)).fetchall():
                evals = {c: ep[c] for c in ecols if c != "id"}
                evals["podcast_id"] = new_pod
                for path_col in ("media_path", "art_path"):
                    if path_col in evals and evals[path_col]:
                        own = _own_path(evals[path_col])
                        # Episódio mora em podcasts/<podcast_id>/...
                        own = own.replace(f"/podcasts/{old_pod}/",
                                          f"/podcasts/{new_pod}/")
                        src_ep = Path(evals[path_col])
                        if not Path(own).exists() and src_ep.exists():
                            Path(own).parent.mkdir(parents=True, exist_ok=True)
                            _shutil.copy2(src_ep, own)
                        evals[path_col] = own
                ekeys = ", ".join(evals.keys())
                conn.execute(
                    f"INSERT INTO podcast_episodes ({ekeys})"
                    f" VALUES ({','.join('?' * len(evals))})",
                    list(evals.values()))
            if old_pod != new_pod:
                _shutil.rmtree(dst_dir / "podcasts" / str(old_pod),
                               ignore_errors=True)
        conn.commit()
        row = conn.execute("SELECT * FROM stations WHERE id=?",
                           (new_id,)).fetchone()
        conn.close()
        return _public_station_row(dict(row))
    except Exception:
        try:
            conn.rollback()
            conn.close()
        except Exception:
            pass
        import shutil as _shutil2
        _shutil2.rmtree(dst_dir, ignore_errors=True)
        raise


@router.get("/api/stations/{station_id}/status")
def station_status(station_id: int):
    station = _station_or_404(station_id)
    _check_public_api(station)
    listeners = _live_listener_count(station_id)
    now = get_now_playing(station_id)
    return {"station": _public_station_row(station), "listeners": listeners,
            "autodj_running": bool(station["is_enabled"]),
            "now_playing": now}


# ---------- Tocando agora / stream ----------

def _with_relay_info(station_id: int, now):
    """Marca o now_playing quando a estação está transmitindo um relay:
    o painel, a página pública e os sites/apps mostram a música da
    rádio de origem (e que ela vem via relay, não do AutoDJ local)."""
    if not now:
        return now
    try:
        from remote_meta import get_active_relay
        relay = get_active_relay(station_id)
    except Exception:
        relay = None
    if relay:
        now["is_relay"] = True
        now["relay_source"] = relay.get("label") or ""
    return now


@router.get("/api/stations/{station_id}/nowplaying")
def nowplaying(station_id: int):
    _station_or_404(station_id)
    # Mantém a fila pré-preenchida: o "Tocando a seguir" passa a ser o
    # primeiro item da fila — a música que realmente vai tocar depois —
    # em vez de um sorteio novo a cada consulta.
    try:
        ensure_queue(station_id)
    except Exception:
        pass
    now = get_now_playing(station_id)
    # "A Seguir" é a próxima do loop (2ª entrada do par atual), não a
    # cabeça da fila — ela já foi consumida e a fila mostra a de depois.
    nxt = get_current_next(station_id) or pick_next_song(station_id)
    # Tempos: quanto já tocou da música atual e quando começa a próxima.
    from datetime import datetime, timedelta, timezone
    utcnow = datetime.now(timezone.utc)
    remaining = None
    # Relay / URL remoto: sem contagem de tempo na tela (oficial).
    if now and now.get("playlist_id"):
        _pc = get_conn()
        _pr = _pc.execute("SELECT source FROM playlists WHERE id=?",
                          (now["playlist_id"],)).fetchone()
        _pc.close()
        if _pr and _pr[0] == "remote_url":
            now["duration"] = 0
            now["elapsed_seconds"] = 0
            now["remaining_seconds"] = None
    if now and now.get("started_at") and now.get("duration"):
        try:
            started = datetime.fromisoformat(
                str(now["started_at"]).replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            elapsed = max(0.0, (utcnow - started).total_seconds())
            now["elapsed_seconds"] = round(elapsed)
            remaining = max(0.0, float(now["duration"]) - elapsed)
            now["remaining_seconds"] = round(remaining)
        except Exception:
            pass
    if nxt and remaining is not None:
        nxt["expected_in_seconds"] = round(remaining)
        nxt["expected_at"] = (utcnow + timedelta(seconds=remaining)).isoformat()
    conn = get_conn()
    listeners = _live_listener_count(station_id)
    # Capa real do álbum da música que está tocando (ou do DJ ao vivo).
    art_url = None
    live_art = conn.execute(
        "SELECT id, art_path FROM streamers WHERE station_id=? AND is_enabled=1"
        " AND art_path != '' ORDER BY id LIMIT 1",
        (station_id,)).fetchone()
    if now and now.get("media_id"):
        m = conn.execute("SELECT art_path FROM media WHERE id=?",
                         (now["media_id"],)).fetchone()
        if m and m["art_path"]:
            art_url = f"/api/media/{now['media_id']}/art"
    conn.close()
    if now:
        now["art_url"] = art_url
        _with_relay_info(station_id, now)
    if nxt and nxt.get("id"):
        conn = get_conn()
        m = conn.execute("SELECT art_path FROM media WHERE id=?",
                         (nxt["id"],)).fetchone()
        conn.close()
        nxt["art_url"] = (f"/api/media/{nxt['id']}/art"
                          if m and m["art_path"] else None)
    return {"station_id": station_id, "listeners": listeners,
            "now_playing": now, "playing_next": nxt,
            "live_streamer_art": ("/api/streamers/" +
                                  str(live_art["id"]) + "/art"
                                  if live_art else None)}


@router.put("/api/stations/{station_id}/nowplaying")
def update_now_playing_metadata(station_id: int, payload: dict,
                                user: dict = Depends(require_station_live)):
    """Atualiza os metadados da música que está tocando (como o modal
    Atualizar Metadados do AzuraCast). Se a música é um arquivo da mídia,
    atualiza o arquivo; se é ao vivo/remota, atualiza só o que está no ar."""
    _station_or_404(station_id)
    title = (payload.get("title") or "").strip()
    artist = (payload.get("artist") or "").strip()
    now = get_now_playing(station_id)
    if not now:
        raise HTTPException(400, "Nada tocando agora")
    conn = get_conn()
    if title:
        conn.execute("UPDATE now_playing SET title=? WHERE station_id=?",
                     (title, station_id))
    if artist:
        conn.execute("UPDATE now_playing SET artist=? WHERE station_id=?",
                     (artist, station_id))
    if now.get("media_id"):
        fields = {}
        if title:
            fields["title"] = title
        if artist:
            fields["artist"] = artist
        if fields:
            conn.execute(
                f"UPDATE media SET {', '.join(k + '=?' for k in fields)}"
                " WHERE id=?", (*fields.values(), now["media_id"]))
    conn.commit()
    conn.close()
    return {"status": "updated"}


@router.post("/api/stations/{station_id}/skip")
def skip_now_playing(station_id: int,
                     user: dict = Depends(require_station_live)):
    """Pula a música atual (como o botão Skip do AzuraCast).

    Só marca o pedido: o tocador interrompe a música em até ~2 s e segue
    para a próxima (da fila ou do sorteio). Ao vivo, o DJ controla o
    áudio — pular não faz sentido e devolve 400.
    """
    from autodj import live_is_fresh, request_skip

    _station_or_404(station_id)
    if live_is_fresh(station_id):
        raise HTTPException(400, "Está ao vivo — o DJ controla o áudio")
    now = get_now_playing(station_id)
    if not now:
        raise HTTPException(400, "Nada tocando agora")
    request_skip(station_id)
    return {"status": "skipped", "title": now.get("title"),
            "artist": now.get("artist")}


@router.post("/api/stations/{station_id}/nowplaying/restore")
def restore_now_playing_metadata(station_id: int,
                                 user: dict = Depends(require_station_live)):
    """Volta os metadados do que está tocando ao normal.

    O modal "Atualizar metadados" não tinha volta: o texto editado ficava
    grudado — no arquivo da mídia, para sempre (a linha da mídia era
    sobrescrita no banco); no relay, até a origem trocar de música (o
    poller só grava quando muda). Restaurar relê os metadados originais
    na hora: do arquivo (tags do MP3, ou o nome do arquivo quando não há
    tags) ou da origem do relay.
    """
    _station_or_404(station_id)
    now = get_now_playing(station_id)
    if not now:
        raise HTTPException(400, "Nada tocando agora")
    if now.get("is_live"):
        # Ao vivo já vem do estado do DJ, não do banco: já está normal.
        return {"status": "restored", "title": now["title"],
                "artist": now["artist"], "source": "live"}
    conn = get_conn()
    try:
        if now.get("media_id"):
            media = conn.execute(
                "SELECT * FROM media WHERE id=?",
                (now["media_id"],)).fetchone()
            if not media:
                raise HTTPException(400, "Música não encontrada na mídia")
            path = Path(media["path"])
            if not path.exists():
                raise HTTPException(
                    400, "Arquivo não encontrado no disco — reenvie a música para restaurar os metadados")
            meta = probe_media(path)
            conn.execute(
                "UPDATE media SET title=?, artist=?, album=?, genre=?"
                " WHERE id=?",
                (meta["title"], meta["artist"], meta["album"],
                 meta.get("genre", ""), media["id"]))
            conn.execute(
                "UPDATE now_playing SET title=?, artist=?"
                " WHERE station_id=?",
                (meta["title"], meta["artist"], station_id))
            conn.commit()
            return {"status": "restored", "title": meta["title"],
                    "artist": meta["artist"], "source": "file"}
        # Relay/remoto: busca a música atual na origem agora e grava; sem
        # resposta da origem, volta o placeholder (nome do relay).
        last = conn.execute(
            "SELECT playlist_id FROM play_history WHERE station_id=?"
            " ORDER BY played_at DESC, id DESC LIMIT 1",
            (station_id,)).fetchone()
        playlist = None
        if last and last["playlist_id"]:
            playlist = conn.execute(
                "SELECT * FROM playlists WHERE id=?",
                (last["playlist_id"],)).fetchone()
        url = None
        name = ""
        if playlist and (playlist["source"] or "") == "remote_url" and \
                (playlist["remote_url"] or "").strip():
            url = _resolve_remote_url(dict(playlist)) or \
                playlist["remote_url"].strip()
            name = playlist["name"]
        if not url:
            raise HTTPException(
                400, "Não foi possível identificar a origem do que está tocando")
        from remote_meta import fetch_remote_now_playing, update_remote_now_playing
        got = fetch_remote_now_playing(url, timeout=5)
        if got and got.get("title"):
            update_remote_now_playing(
                station_id, got["title"], got.get("artist") or "",
                playlist_id=playlist["id"], source_name=name)
            return {"status": "restored", "title": got["title"],
                    "artist": got.get("artist") or "", "source": "remote"}
        conn.execute(
            "UPDATE now_playing SET title=?, artist=? WHERE station_id=?",
            (name or "Relay", "Transmissão remota", station_id))
        conn.commit()
        return {"status": "restored", "title": name or "Relay",
                "artist": "Transmissão remota", "source": "relay"}
    finally:
        conn.close()


@router.get("/api/nowplaying")
def nowplaying_all(request: Request):
    """Lista no formato oficial do AzuraCast (ApiNowPlaying por
    estação, igual ao /api/nowplaying/<apelido>) — antes devolvia o
    formato interno {station_id, now_playing, playing_next}, que
    nenhum cliente oficial lê. Só estações ligadas com API pública."""
    conn = get_conn()
    stations = conn.execute(
        "SELECT * FROM stations WHERE is_enabled=1"
        " AND COALESCE(enable_public_api, 1)=1 ORDER BY name").fetchall()
    conn.close()
    return [_azura_nowplaying(st, request) for st in stations]


# ---------- Dashboard do frontend oficial (Vue) ----------
# O Dashboard.vue busca /api/frontend/dashboard/{notifications,charts,stations}.
# São adaptadores: devolvem os dados que já temos no formato ApiNowPlaying
# que o Vue espera (o nosso /api/nowplaying tem formato próprio).

@router.get("/api/frontend/dashboard/notifications")
def dashboard_notifications(user: dict = Depends(get_current_user)):
    return []


def _avatar_for(email: str) -> dict:
    """Avatar conforme avatar_service/avatar_default_url (Serviços).

    gravatar/libravatar: hash MD5 do e-mail no serviço escolhido, com
    a URL padrão como fallback (d=). disabled: só a URL padrão (ou
    vazio, e o Vue mostra as iniciais)."""
    import hashlib
    import urllib.parse
    settings = get_settings()
    service = str(settings.get("avatar_service") or "gravatar").lower()
    default_url = str(settings.get("avatar_default_url") or "").strip()
    if service not in ("gravatar", "libravatar"):
        return {"url_32": default_url, "url_64": default_url,
                "url_128": default_url,
                "service_name": "", "service_url": ""}
    digest = hashlib.md5(
        (email or "").strip().lower().encode()).hexdigest()
    if service == "libravatar":
        base = f"https://seccdn.libravatar.org/avatar/{digest}"
        name, home = "Libravatar", "https://www.libravatar.org"
    else:
        base = f"https://www.gravatar.com/avatar/{digest}"
        name, home = "Gravatar", "https://gravatar.com"
    fallback = urllib.parse.quote(default_url, safe="") if default_url \
        else "identicon"
    return {f"url_{size}": f"{base}?s={size}&d={fallback}"
            for size in (32, 64, 128)} | {
                "service_name": name, "service_url": home}


@router.get("/api/frontend/account/me")
def frontend_account_me(user: dict = Depends(get_current_user)):
    # Painel "Suas informações" do Dashboard.vue (UserInfoPanel).
    conn = get_conn()
    # Papel principal + papéis da lista, SEM repetir: quem foi criado
    # com roles:[1] tem role_id=1 E user_roles=(id,1) — sem dedup o
    # "Administrador" aparecia duas vezes no painel.
    role_ids = []
    for rid in ([user.get("role_id")] + [r["role_id"] for r in conn.execute(
            "SELECT role_id FROM user_roles WHERE user_id=?",
            (user["id"],)).fetchall()]):
        if rid and rid not in role_ids:
            role_ids.append(rid)
    roles = []
    for rid in role_ids:
        r = conn.execute("SELECT id, name FROM roles WHERE id=?",
                         (rid,)).fetchone()
        if r:
            roles.append({"id": r["id"], "name": r["name"]})
    conn.close()
    if user.get("is_admin") and not roles:
        roles = [{"id": 0, "name": "Administrador"}]
    return {"name": user.get("name") or None, "email": user["email"],
            "avatar": _avatar_for(user["email"]),
            "roles": roles}


@router.get("/api/frontend/dashboard/charts")
def dashboard_charts(user: dict = Depends(get_current_user)):
    # Gráfico "Ouvintes por Estação" do painel inicial (/dashboard),
    # igual ao ChartsAction do oficial: UMA série por estação ativa que
    # o usuário pode ver + "Todas as Estações" (só admin, com mais de
    # uma estação), abas Média e Ouvintes únicos, últimos 180 dias de
    # analytics diário. Antes devolvia uma série só ("Ouvintes", soma
    # de tudo, 30 dias, só das sessões do painel) — quase zerada, sem
    # o histórico importado e sem separar as estações.
    # Formato que o DashboardCharts.vue/TimeSeriesChart espera:
    # {average|unique: {metrics: [{label, type: "line", fill: false,
    #   data: [{x: ms, y}]}], alt: [{label, values: [{label: data,
    #   type: "time", original: ms, value: "N Ouvintes"}]}]}}
    # O componente fixa o mínimo do eixo X em 30 dias atrás; os 180
    # dias vão no payload igual ao oficial (zoom/alt mostram tudo).
    # Dias sem linha no analytics (hoje, estações do painel) vêm das
    # sessões de ouvintes — ver database.listener_daily_stats.
    import time as _time
    end = int(_time.time())
    start = end - 180 * 86400
    conn = get_conn()
    try:
        stations = [(r["id"], r["name"]) for r in conn.execute(
            "SELECT id, name FROM stations WHERE is_enabled=1"
            " ORDER BY id").fetchall()
            if _can_view_station(user, r["id"])]
        stats = listener_daily_stats(
            conn, [sid for sid, _name in stations], start, end,
            now_ts=end)
    finally:
        conn.close()
    # Série de cada estação + total (admin com 2+ estações, como o
    # oficial). Estação sem nenhum dado no período não ganha série
    # (também igual ao oficial).
    series = []
    if user.get("is_admin") and len(stations) > 1:
        totals = {}
        for sid, _name in stations:
            for bucket, (avg, unique) in stats[sid].items():
                t_avg, t_unique = totals.get(bucket, (0.0, None))
                if unique is not None:
                    t_unique = (t_unique or 0) + unique
                totals[bucket] = (round(t_avg + avg, 2), t_unique)
        if totals:
            series.append(("Todas as Estações", totals))
    for sid, name in stations:
        if stats[sid]:
            series.append((name, stats[sid]))

    def _block(index):
        metrics, alt = [], []
        for name, per_day in series:
            data, values = [], []
            for bucket in sorted(per_day):
                value = per_day[bucket][index]
                if value is None:
                    continue
                ms = bucket * 1000
                data.append({"x": ms, "y": value})
                values.append({
                    "label": datetime.fromtimestamp(
                        bucket, tz=timezone.utc).strftime("%Y-%m-%d"),
                    "type": "time", "original": ms,
                    "value": f"{value} Ouvintes"})
            if data:
                metrics.append({"label": name, "type": "line",
                                "fill": False, "data": data})
                alt.append({"label": name, "values": values})
        return {"metrics": metrics, "alt": alt}

    return {"average": _block(0), "unique": _block(1)}

def _station_default_art(station):
    """Arte padrão da estação (Marca > Arte padrão do álbum), se definida.

    Ordem: arte padrão do álbum (campo da aba Marca) > logo da estação
    (foto que o dono colocou na aba Marca) > nada (o chamador cai na
    genérica do Troço). Antes o logo NÃO era considerado: quem colocava
    só a foto na Marca via a capa genérica do painel em toda música sem
    capa, mesmo com o logo cadastrado.
    Aceita dict ou sqlite3.Row: o _azura_nowplaying recebe a estação como
    Row (fetchone cru), e o isinstance(dict) anterior rejeitava a Row —
    a arte padrão da Marca NUNCA chegava ao Tocando agora / A Seguir /
    Histórico (caía sempre na genérica), mesmo com logo cadastrada.
    """
    if station is None:
        return None
    try:
        url = station["branding_default_album_art_url"]
    except (KeyError, TypeError, IndexError):
        url = None
    url = (url or "").strip()
    if url:
        return url
    # Logo da estação (aba Marca): a foto do dono vira a capa quando a
    # música não tem capa e não há arte padrão definida.
    try:
        logo = _station_logo_url(station)
    except Exception:
        logo = None
    if logo:
        return logo
    # Marca global: Default Album Art URL e o asset "Default Album
    # Art" enviado no admin (antes salvos e nunca usados).
    settings = get_settings()
    global_url = str(settings.get("default_album_art_url") or "").strip()
    if global_url:
        return global_url
    if str(settings.get("admin_custom_album_art_url") or "").strip():
        return "/api/admin/custom_assets/album_art/file"
    return None


_EXTERNAL_ART_CACHE = {}
_EXTERNAL_ART_LOCK = threading.Lock()


def _external_art_cached(artist, title, album=""):
    """Capa externa p/ APIs sem travar a resposta: devolve o cache e
    busca em thread na primeira vez (a próxima consulta já mostra).
    Cache positivo 7 dias, negativo 1 dia."""
    import time as _t
    key = ((artist or "").strip().lower(), (title or "").strip().lower())
    if not key[0] or not key[1]:
        return None
    now = _t.time()
    with _EXTERNAL_ART_LOCK:
        hit = _EXTERNAL_ART_CACHE.get(key)
        if hit and now - hit[0] < (7 * 86400 if hit[1] else 86400):
            return hit[1]
        if hit and now - hit[0] < 60:
            return hit[1]
        _EXTERNAL_ART_CACHE[key] = (now, hit[1] if hit else None)
    def _fetch():
        try:
            from autodj import fetch_external_album_art_url
            url = fetch_external_album_art_url(artist, title, album)
        except Exception:
            url = None
        with _EXTERNAL_ART_LOCK:
            _EXTERNAL_ART_CACHE[key] = (_t.time(), url)
            if len(_EXTERNAL_ART_CACHE) > 5000:
                _EXTERNAL_ART_CACHE.clear()
                _EXTERNAL_ART_CACHE[key] = (_t.time(), url)
    threading.Thread(target=_fetch, daemon=True).start()
    return hit[1] if hit else None


def _azura_song(media_id, title, artist, album="", art_url=None,
                station=None, genre="", isrc="", lyrics="",
                base_url=""):
    title = (title or "").strip()
    artist = (artist or "").strip()
    # Ordem da arte: capa da mídia > arte padrão da estação > imagem
    # genérica do Troço Rádios (logo laranja — nunca a azul do AzuraCast).
    art = art_url
    if not art and setting_bool(
            get_settings(), "use_external_album_art_in_apis", False):
        art = _external_art_cached(artist, title, album)
    if not art:
        art = (_station_default_art(station)
               or "/static/img/generic_song.webp")
    # URL absoluta (ResolvableUrl oficial): site/app em outro domínio
    # quebrava a capa com caminho relativo.
    if base_url and art.startswith("/"):
        art = base_url.rstrip("/") + art
    # id oficial é o hash de 32 caracteres (mesmo da lista de pedidos),
    # não o id numérico interno.
    sid = None
    try:
        sid = station["id"] if station is not None else None
    except Exception:
        sid = None
    song_id = ""
    if media_id and sid:
        import hashlib as _hl
        song_id = _hl.md5(f"{sid}:{media_id}".encode()).hexdigest()
    return {"id": song_id,
            "text": (f"{artist} - {title}" if artist else title),
            "title": title, "artist": artist, "album": album or "",
            "genre": genre or "", "isrc": isrc or "",
            "lyrics": lyrics or "", "art": art, "custom_fields": []}


def _base_url(request):
    """URL pública do painel (sem / no fim).

    Respeita Configurações gerais: base_url gravada, prefer_browser_url
    (URL do navegador x base gravada) e always_use_ssl. A lógica mora
    em database.resolve_base_url (routes/public/oficial compartilham).
    """
    return resolve_base_url(request)


_NP_CACHE = {}
_NP_REFRESHING = set()  # chaves com refresh em andamento (single-flight)
_NP_LOCK = threading.Lock()
_NP_REFRESH_SEM = threading.Semaphore(2)  # no máximo 2 refreshes juntos


def _clear_np_cache():
    # Mudança de mount/estação vale na hora (antes o nowplaying
    # servia a lista antiga por até 3 s).
    with _NP_LOCK:
        _NP_CACHE.clear()


def _azura_nowplaying(st, request=None):
    # Cache com stale-while-revalidate: dashboard/apps chamam a
    # lista de 15 estações a cada poucos segundos e recalcular cada
    # uma (~10 consultas + sorteio da próxima) com CPU saturada
    # levava 7-14 s por chamada — e cada chamada lenta empurrava o
    # load, que deixava a próxima mais lenta ainda.
    # Agora: <3 s serve do cache; 3-60 s serve o cache na hora e
    # dispara UM refresh em segundo plano por estação (a próxima
    # chamada já vem fresca); sem cache ou >60 s calcula na hora.
    import time as _t
    base = _base_url(request)
    key = (st["id"], base)
    now = _t.monotonic()
    with _NP_LOCK:
        hit = _NP_CACHE.get(key)
    if hit and now - hit[0] < 3.0:
        # cache oficial: "hit" quando veio do cache (antes sempre
        # "database", mesmo servindo do cache de 3s).
        return {**hit[1], "cache": "hit"}
    if hit and now - hit[0] < 60.0:
        with _NP_LOCK:
            _start = key not in _NP_REFRESHING
            if _start:
                _NP_REFRESHING.add(key)
        if _start:
            _st = dict(st) if not isinstance(st, dict) else st
            def _refresh():
                # As 15 estações vencem juntas: sem limite, 15
                # refreshes em paralelo saturavam a CPU de novo.
                # Quem não pega o semáforo desiste — serve o cache
                # velho e a próxima chamada tenta de novo.
                if not _NP_REFRESH_SEM.acquire(blocking=False):
                    with _NP_LOCK:
                        _NP_REFRESHING.discard(key)
                    return
                try:
                    data = _azura_nowplaying_uncached(
                        _st, None, base_url=base)
                    with _NP_LOCK:
                        _NP_CACHE[key] = (_t.monotonic(), data)
                except Exception:
                    pass
                finally:
                    _NP_REFRESH_SEM.release()
                    with _NP_LOCK:
                        _NP_REFRESHING.discard(key)
            threading.Thread(target=_refresh, daemon=True,
                             name="nowplaying-refresh").start()
        return {**hit[1], "cache": "hit"}
    data = _azura_nowplaying_uncached(st, request, base_url=base)
    with _NP_LOCK:
        _NP_CACHE[key] = (now, data)
    return data


def _azura_nowplaying_uncached(st, request=None, base_url=None):
    """Uma estação no formato ApiNowPlaying oficial (o que o Vue lê).

    Usado pelo Dashboard, pelo Overview e pelo /api/nowplaying/{apelido}.
    """
    from datetime import datetime as _dt
    if base_url is None:
        base_url = _base_url(request)
    sid = st["id"]
    conn = get_conn()
    listeners = _live_listener_count(sid)
    now = get_now_playing(sid)
    is_live = live_is_fresh(sid)
    np = None
    played_at = None
    remaining = None
    if now:
        title = (now.get("title") or "").strip()
        artist = (now.get("artist") or "").strip()
        started = now.get("started_at") or ""
        try:
            played_at = int(_dt.fromisoformat(
                str(started).replace("Z", "+00:00")).replace(
                tzinfo=timezone.utc).timestamp())
        except Exception:
            played_at = int(_dt.now(timezone.utc).timestamp())
        duration = int(now.get("duration") or 0)
        album = genre = isrc = lyrics = ""
        if now.get("media_id"):
            m = conn.execute(
                "SELECT album, genre, isrc, lyrics, duration FROM media"
                " WHERE id=?", (now["media_id"],)).fetchone()
            if m:
                album = m["album"] or ""
                genre = m["genre"] or ""
                isrc = m["isrc"] or ""
                lyrics = m["lyrics"] or ""
                # now_playing.duration vem zerado em muita música
                # importada: cai para a duração da mídia, senão o
                # player público nunca mostra progresso/remaining.
                if not duration:
                    duration = int(m["duration"] or 0)
        elapsed = max(0, int(_dt.now(timezone.utc).timestamp() - played_at))
        if duration and elapsed > duration:
            elapsed = duration
        remaining = max(0, duration - elapsed) if duration else 0
        # Selo da playlist no Dashboard (como o AzuraCast oficial): o
        # nome da playlist de onde a música veio. O now_playing guarda o
        # playlist_id desde a correção; para músicas que começaram antes
        # dela, cai para o último registro do histórico.
        pname = None
        psource = None
        pid = now.get("playlist_id")
        if not pid and now.get("media_id"):
            h = conn.execute(
                "SELECT playlist_id FROM play_history WHERE station_id=?"
                " AND media_id=? ORDER BY id DESC LIMIT 1",
                (sid, now["media_id"])).fetchone()
            pid = h["playlist_id"] if h else None
        if pid:
            p = conn.execute(
                "SELECT name, source FROM playlists WHERE id=?",
                (pid,)).fetchone()
            if p:
                pname = p["name"]
                psource = p["source"]
        # Relay / URL remoto nao conta tempo (igual ao oficial): a
        # duracao interna (ex.: 30 min) e so para saber quando trocar;
        # na tela vai duration/elapsed zerados, sem barra de progresso.
        if psource == "remote_url":
            duration = 0
            elapsed = 0
            remaining = 0
        np = {
            "sh_id": now.get("id") or 0,
            "played_at": played_at,
            "duration": duration,
            "playlist": pname,
            "playlist_chain": None,
            "playlist_source": psource,
            "streamer": (live_dj_name(sid) or None) if is_live else None,
            "is_request": bool(now.get("is_request")),
            "song": _azura_song(now.get("media_id"), title, artist, album,
                                now.get("art_url"), station=st,
                                genre=genre, isrc=isrc, lyrics=lyrics,
                                base_url=base_url),
            "elapsed": elapsed,
            "remaining": remaining,
        }
    nxt = None
    try:
        # "A Seguir" é a próxima do loop (2ª entrada do par atual), não a
        # cabeça da fila — ela já foi consumida e a fila mostra a de depois.
        pick = get_current_next(sid) or pick_next_song(sid)
    except Exception:
        pick = None
    if pick:
        cued = None
        if played_at is not None and remaining is not None:
            cued = played_at + (int(now.get("duration") or 0)
                                if now else 0)
        # Selo da playlist no "A Seguir": o pick já traz playlist_name
        # (do sorteio da fila); se vier sem, busca pelo playlist_id.
        npname = pick.get("playlist_name")
        npsource = None
        npid = pick.get("playlist_id")
        if npid:
            p = conn.execute(
                "SELECT name, source FROM playlists WHERE id=?",
                (npid,)).fetchone()
            if p:
                npname = npname or p["name"]
                npsource = p["source"]
        nxt = {
            "cued_at": cued or int(_dt.now(timezone.utc).timestamp()),
            "played_at": None,
            "duration": float(pick.get("duration") or 0),
            "playlist": npname,
            "playlist_chain": None,
            "playlist_source": npsource,
            "is_request": bool(pick.get("is_request")
                               or pick.get("request_id")),
            "song": _azura_song(pick.get("id"), pick.get("title"),
                                pick.get("artist"),
                                pick.get("album") or "",
                                pick.get("art_url"), station=st,
                                genre=pick.get("genre") or "",
                                isrc=pick.get("isrc") or "",
                                lyrics=pick.get("lyrics") or "",
                                base_url=base_url),
        }
    # api_history_items da aba Editar: antes o histórico era fixo em
    # 5 e o campo não mudava nada.
    try:
        _rsc = (st["recent_songs_count"]
                if "recent_songs_count" in st.keys() else None)
        _hist_limit = int(_rsc if _rsc is not None else 5)
    except (TypeError, ValueError):
        _hist_limit = 5
    _hist_limit = max(0, min(50, _hist_limit))
    history = []
    for row in conn.execute(
            "SELECT h.id, h.media_id, h.playlist_id, h.title, h.artist,"
            " h.played_at, m.album, m.genre, m.isrc, m.lyrics, m.duration, m.art_path FROM play_history h"
            " LEFT JOIN media m ON m.id=h.media_id WHERE h.station_id=?"
            " ORDER BY h.id DESC LIMIT ?", (sid, _hist_limit)).fetchall():
        try:
            h_at = int(_dt.fromisoformat(
                str(row["played_at"]).replace("Z", "+00:00")).replace(
                tzinfo=timezone.utc).timestamp())
        except Exception:
            h_at = 0
        pname = None
        if row["playlist_id"]:
            p = conn.execute("SELECT name FROM playlists WHERE id=?",
                             (row["playlist_id"],)).fetchone()
            pname = (p["name"] if p else None)
        art = (f"/api/media/{row['media_id']}/art"
               if row["media_id"] and row["art_path"] else None)
        history.append({
            "sh_id": row["id"], "played_at": h_at,
            "duration": int(row["duration"] or 0),
            "playlist": pname, "playlist_chain": None,
            "playlist_source": None, "streamer": None,
            "is_request": False,
            "song": _azura_song(row["media_id"], row["title"],
                                row["artist"], row["album"], art,
                                station=st, genre=row["genre"] or "",
                                isrc=row["isrc"] or "",
                                lyrics=row["lyrics"] or "",
                                base_url=base_url),
        })
    conn.close()
    base = _base_url(request)
    return {
        "station": _azura_station(st, listeners, base),
        "listeners": {"total": listeners, "unique": listeners,
                      "current": listeners},
        "live": {"is_live": is_live,
                 "streamer_name": live_dj_name(sid) or "",
                 "broadcast_start": played_at if is_live else None,
                 "art": None},
        "now_playing": np,
        "playing_next": nxt,
        "song_history": history,
        "is_online": bool(st["is_enabled"]),
        "cache": "database",
    }


@router.get("/api/time")
def api_time():
    # O relógio do painel e o progresso do No Ar usam o horário do servidor.
    return {"timestamp": int(datetime.now(timezone.utc).timestamp())}


@router.get("/api/nowplaying_static/{short}.json")
def nowplaying_static(short: str, request: Request):
    """Now Playing estático (enable_static_nowplaying): mesmo payload
    do /api/nowplaying, com cache HTTP curto p/ CDN/proxy segurar a
    carga. Desligado no admin = 404 e o player volta ao polling."""
    if not setting_bool(get_settings(), "enable_static_nowplaying", True):
        raise HTTPException(404, "Now Playing estático desativado")
    conn = get_conn()
    st = conn.execute("SELECT * FROM stations WHERE short_name=?",
                      (short,)).fetchone()
    conn.close()
    if not st:
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(st))
    from fastapi.responses import JSONResponse
    return JSONResponse(
        _azura_nowplaying(st, request),
        headers={"Cache-Control": "public, max-age=3"})


@router.get("/api/nowplaying/{short}")
def nowplaying_public(short: str, request: Request):
    # O No Ar oficial (Vue) lê o tocando agora neste formato.
    conn = get_conn()
    st = conn.execute("SELECT * FROM stations WHERE short_name=?",
                      (short,)).fetchone()
    conn.close()
    if not st:
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(st))
    return _azura_nowplaying(st, request)


@router.get("/api/frontend/dashboard/stations")
def dashboard_stations(request: Request,
                       user: dict = Depends(get_current_user)):
    conn = get_conn()
    stations = conn.execute(
        "SELECT * FROM stations ORDER BY name").fetchall()
    if not user.get("is_admin"):
        stations = [st for st in stations
                    if _can_view_station(user, st["id"])]
    rows = []
    for st in stations:
        sid = st["id"]
        np = _azura_nowplaying(st, request)
        rows.append({
            "station": np["station"],
            "listeners": np["listeners"],
            "live": np["live"],
            "now_playing": np["now_playing"],
            "playing_next": np["playing_next"],
            "song_history": np["song_history"],
            "is_online": np["is_online"],
            "cache": np["cache"],
            "links": {"manage": f"/station/{sid}",
                      "public": f"/public/{st['short_name']}",
                      "listeners": f"/station/{sid}/reports/listeners"},
        })
    conn.close()
    # A tabela do Vue pagina com ?rowCount=N&current=P.
    try:
        per_page = int(request.query_params.get("rowCount") or 0)
    except ValueError:
        per_page = 0
    try:
        page = int(request.query_params.get("current") or 1)
    except ValueError:
        page = 1
    total = len(rows)
    if per_page:
        rows = rows[(page - 1) * per_page:page * per_page]
    return {"total": total, "rows": rows}


def _azura_station(st, listeners: int = 0, base_url: str = "",
                   show_all_mounts: bool = False):
    """Uma estação no formato ApiNowPlayingStation do AzuraCast.

    base_url é a URL pública do painel (ver _base_url): com ela, o
    painel de Transmissões e o player público mostram a URL completa
    (https://.../stream/teste) em vez de só o caminho (/stream/teste),
    como no AzuraCast real. Sem base_url, ficam os caminhos relativos.
    """
    short = st["short_name"]
    b = (base_url or "").rstrip("/")
    # Pontos de montagem de verdade (do banco): antes era um mount
    # fixo "/radio.mp3" MP3 128k, que não refletia o que o usuário
    # configurava no painel. O stream (/stream/{short}) sai no formato
    # e bitrate do mount padrão.
    mounts = []
    mounts_all = []
    try:
        conn = get_conn()
        # Mount oculto (is_visible_on_public_pages=0) não aparece na
        # lista do nowplaying/player público (oficial: só no perfil
        # logado, show_all_mounts=True). Mas o listen_url (mount
        # padrão) sai mesmo assim: é ele que o botão play do
        # Dashboard usa (stream.url = station.listen_url) — com
        # todos os mounts ocultos ele vinha null e o clique não
        # tocava nada. Por isso busca todos e filtra a lista aqui.
        mrows = conn.execute(
            "SELECT id, name, format, bitrate, is_default,"
            " custom_listen_url,"
            " COALESCE(is_visible_on_public_pages,1) AS is_visible"
            " FROM mount_points "
            "WHERE station_id=? AND is_enabled=1"
            " ORDER BY is_default DESC, id ASC", (st["id"],)).fetchall()
        remotes = []
        try:
            rvis = "" if show_all_mounts else \
                " AND COALESCE(is_visible_on_public_pages,1)=1"
            for r in conn.execute(
                    "SELECT id, display_name, url, mount,"
                    " custom_listen_url, listeners_total,"
                    " listeners_unique FROM station_remotes"
                    " WHERE station_id=?" + rvis + " ORDER BY id ASC",
                    (st["id"],)).fetchall():
                rurl = (r["custom_listen_url"] or "").strip()
                if not rurl:
                    rurl = (r["url"] or "").strip().rstrip("/")
                    mount = (r["mount"] or "").strip()
                    if mount and not rurl.endswith(mount):
                        rurl += mount if mount.startswith("/") \
                            else "/" + mount
                remotes.append({
                    "id": r["id"],
                    "name": (r["display_name"] or "").strip() or "Relay",
                    "url": rurl,
                    "listeners": {
                        "total": r["listeners_total"] or 0,
                        "unique": r["listeners_unique"] or 0,
                        "current": r["listeners_total"] or 0}})
        except Exception:
            remotes = []
        conn.close()
        for m in mrows:
            from urllib.parse import quote as _q
            mount_name = _normalize_mount_name(m["name"]) or "/radio.aac"
            custom_url = (m["custom_listen_url"] or "").strip() \
                if "custom_listen_url" in m.keys() else ""
            entry = {
                "id": m["id"],
                "name": "%s (%dkbps %s)" % (mount_name, int(m["bitrate"] or 128),
                                            (m["format"] or "mp3").upper()),
                "url": custom_url or f"{b}/listen/{_q(short)}"
                       f"{_q(mount_name, safe='/._-')}",
                "path": mount_name,
                "is_default": bool(m["is_default"]),
                "bitrate": int(m["bitrate"] or 128),
                "format": (m["format"] or "mp3").lower(),
                "listeners": {"total": listeners, "unique": listeners,
                              "current": listeners}}
            mounts_all.append(entry)
            if show_all_mounts or m["is_visible"]:
                mounts.append(entry)
    except Exception:
        mounts = []
        mounts_all = []
        remotes = []
    if not mounts_all and show_all_mounts:
        mounts = [{"id": 0, "name": "/radio.aac",
                   "url": f"{b}/listen/{short}/radio.aac", "path": "/radio.aac",
                   "is_default": True, "bitrate": 64,
                   "format": "aac",
                   "listeners": {"total": listeners, "unique": listeners,
                                 "current": listeners}}]
    # HLS ligado ou não é a configuração da estação (hls_enabled):
    # estava fixo em True, então mesmo com o HLS desativado no painel
    # a Visão Geral continuava mostrando a seção "Transmissão HTTP
    # (HLS)". O encoder já respeitava a configuração (broadcast.py);
    # só a exibição não refletia.
    hls_on = bool(st["hls_enabled"]) if "hls_enabled" in st.keys() else False
    hls_show = bool(st["hls_show_in_player"]) \
        if "hls_show_in_player" in st.keys() else True
    # listen_url oficial: /listen/<apelido>/<mount padrão> (antes era
    # /stream/<apelido>, que entrega sempre o mount padrão e quebra
    # quem monta a URL do mount secundário a partir dela). Cai para
    # o mount padrão mesmo oculto nas páginas públicas (mounts_all):
    # sem isso o play do Dashboard recebia url null e não tocava.
    _pool = mounts or mounts_all
    default_mount = next((m for m in _pool if m["is_default"]),
                         _pool[0] if _pool else {"url": None})
    return {
        "id": st["id"],
        "name": st["name"],
        "shortcode": short,
        "description": st["description"] or "",
        "frontend": (st["frontend_type"] if "frontend_type" in st.keys()
                     else None) or "icecast",
        "backend": (st["backend_type"] if "backend_type" in st.keys()
                    else None) or "liquidsoap",
        "timezone": st["timezone"] or "America/Sao_Paulo",
        "listen_url": default_mount["url"] if _pool else None,
        # url oficial é o site da estação (cadastro), não a página
        # pública (essa é public_player_url).
        "url": ((st["site_url"] if "site_url" in st.keys() else "")
                or None),
        "public_player_url": f"{b}/public/{short}",
        "playlist_pls_url": f"{b}/public/{short}/playlist.pls",
        "playlist_m3u_url": f"{b}/public/{short}/playlist.m3u",
        "is_public": bool(st["enable_public_pages"])
                     if "enable_public_pages" in st.keys() else True,
        "requests_enabled": bool(st["enable_requests"]),
        "mounts": mounts,
        "remotes": remotes,
        "hls_enabled": hls_on,
        # Player público só mostra HLS se ligado E liberado no player
        # (hls_show_in_player); showHls é o nome que o Vue lê.
        "hls_show_in_player": bool(hls_on and hls_show),
        "showHls": bool(hls_on and hls_show),
        # MP3 é o padrão (começa a tocar na hora): o HLS com segmentos
        # de 6 s demorava ~5 s para encher o buffer antes de tocar.
        # Respeita a configuração da estação (hls_is_default).
        "hls_is_default": bool(st["hls_is_default"]) if "hls_is_default" in st.keys() else False,
        "hls_url": f"{b}/hls/{short}/stream.m3u8" if hls_on else None,
        "hls_listeners": listeners,
    }


@router.get("/api/station/{station_id}/vue/profile")
def station_vue_profile(station_id: int, request: Request,
                        user: dict = Depends(require_station_view)):
    # Props da página Overview (Profile.vue): embeds públicos e dados do
    # frontend. As senhas são as REAIS da estação (do banco): a de
    # transmissão (source) é a que o encoder (BUTT/Mixxx) usa para
    # conectar; a de admin é a do Icecast; a de relay usa a de source
    # (um relay se autentica como fonte). Se alguma estiver vazia no
    # banco, gera uma segura e grava — antes estavam fixas em "" e a
    # seção "Serviço de transmissão" mostrava os três campos em branco.
    # As URLs de embed são ABSOLUTAS: o Construtor do widget faz
    # `new URL(url)` e uma URL relativa ("/public/...") estoura
    # "Invalid URL" e deixa o modal vazio — era o bug do modal
    # "Construtor do widget do player" sem conteúdo.
    st = _station_or_404(station_id)
    short = st["short_name"]
    base = _base_url(request)
    # Senha de transmissão/admin só para quem gerencia perfil/
    # transmissão (ou admin): viewer via as senhas reais de qualquer
    # estação só com login. Sem permissão, campos vazios e nada é
    # gerado/gravado.
    can_see_pw = _can_see_station_passwords(user, station_id)
    source_pw = (st.get("source_password") or "").strip() if can_see_pw else ""
    admin_pw = (st.get("admin_password") or "").strip() if can_see_pw else ""
    if can_see_pw and (not source_pw or not admin_pw):
        import secrets
        import string
        alphabet = string.ascii_letters + string.digits
        conn = get_conn()
        try:
            if not source_pw:
                source_pw = "".join(secrets.choice(alphabet) for _ in range(16))
                conn.execute("UPDATE stations SET source_password=? WHERE id=?",
                             (source_pw, station_id))
            if not admin_pw:
                admin_pw = "".join(secrets.choice(alphabet) for _ in range(16))
                conn.execute("UPDATE stations SET admin_password=? WHERE id=?",
                             (admin_pw, station_id))
            conn.commit()
        finally:
            conn.close()
    return {
        "nowPlayingProps": {
            "stationShortName": short,
            "useStatic": setting_bool(
                get_settings(), "enable_static_nowplaying", True),
            "useSse": False},
        "publicPageEmbedUrl": f"{base}/public/{short}",
        "publicOnDemandEmbedUrl": f"{base}/public/{short}/ondemand",
        "publicRequestEmbedUrl": f"{base}/public/{short}/requests",
        "publicHistoryEmbedUrl": f"{base}/public/{short}/history",
        "publicScheduleEmbedUrl": f"{base}/public/{short}/schedule",
        "publicPodcastsEmbedUrl": f"{base}/public/{short}/podcasts",
        "frontendAdminUri": "",
        "frontendAdminPassword": admin_pw,
        "frontendSourcePassword": source_pw,
        "frontendRelayPassword": ((st.get("relay_password") or "")
                                  or source_pw) if can_see_pw else "",
        "frontendPort": 8000,
    }


@router.get("/api/station/{station_id}/profile")
def station_profile(station_id: int, request: Request,
                    user: dict = Depends(require_station_view)):
    # Overview da estação: estação + estado dos serviços + agenda.
    st = _station_or_404(station_id)
    listeners = _live_listener_count(station_id)
    running = bool(st["is_enabled"])
    try:
        from schedule import upcoming_schedule
        sched = upcoming_schedule(station_id)
    except Exception:
        sched = []
    return {
        "station": _azura_station(st, listeners, _base_url(request),
                                  show_all_mounts=True),
        "services": {"backendRunning": running,
                     "frontendRunning": running,
                     "stationHasStarted": running,
                     "stationNeedsRestart": False},
        "schedule": sched,
    }


@router.get("/api/station/{station_id}/dashboard")
def station_dashboard(station_id: int,
                      user: dict = Depends(require_station_view)):
    # Globals que o layout da estação (StationsLayout.vue) busca para
    # montar a sidebar e o menu. Sem isso a página fica em "Loading...".
    st = _station_or_404(station_id)
    conn = get_conn()
    mounts = conn.execute(
        "SELECT COUNT(*) c FROM mount_points WHERE station_id=?",
        (station_id,)).fetchone()["c"]
    conn.close()
    short = st["short_name"]
    return {
        "id": st["id"],
        "name": st["name"],
        "shortName": short,
        "description": st["description"] or "",
        "isEnabled": bool(st["is_enabled"]),
        "hasStarted": bool(st["is_enabled"]),
        "needsRestart": False,
        "timezone": st["timezone"] or "America/Sao_Paulo",
        "offlineText": None,
        "maxBitrate": st.get("max_bitrate") or 0,
        "maxMounts": st.get("max_mounts") or mounts,
        "maxHlsStreams": st.get("max_hls_streams") or 0,
        # Valores reais do banco, não fixos: com enableOnDemand fixo em
        # False o painel oficial escondia a linha "Mídia Sob Demanda" do
        # cartão Páginas Públicas, mesmo com ela ligada na estação.
        "enablePublicPages": bool(st.get("enable_public_pages", 1)),
        "publicPageUrl": f"/public/{short}",
        "enableOnDemand": bool(st.get("enable_on_demand", 1)),
        "onDemandUrl": f"/public/{short}/ondemand",
        "enableStreamers": bool(st.get("enable_streamers", 1)),
        "webDjUrl": f"/webdj/{short}",
        "publicPodcastsUrl": f"/public/{short}/podcasts",
        "publicScheduleUrl": f"/public/{short}/schedule",
        "enableRequests": bool(st["enable_requests"]),
        "features": {
            "media": True, "sftp": True, "podcasts": True,
            "streamers": True, "webhooks": True,
            "requests": bool(st["enable_requests"]),
            "mountPoints": True, "hlsStreams": True,
            "remoteRelays": True, "customLiquidsoapConfig": False,
            "autoDjQueue": True,
        },
        "ipGeoAttribution": "Localização por <a href=\"https://ip-api.com\" target=\"_blank\" rel=\"noreferrer\">ip-api.com</a>",
        "backendType": "liquidsoap",
        "frontendType": "icecast",
        "canReload": True,
        "useManualAutoDj": False,
    }


def _client_ip(request: Request) -> str:
    """IP do visitante conforme ip_source (Configurações > Segurança).

    Padrão cloudflare: CF-Connecting-IP tem prioridade atrás do túnel.
    'local' usa só a conexão direta; 'xff' usa X-Forwarded-For.
    """
    return client_ip_from_request(request)


def _listener_identity(ip: str, ua: str):
    """(ip_hash, user_agent, resolver_geo) conforme analytics.

    all: hash do IP + UA + localização. no_ip: só agregado — sem hash
    de IP e sem geo (UA fica p/ navegador/dispositivo agregado).
    none: nada guardado além da sessão viva (contagem/limite/kick);
    a linha é apagada ao desconectar (_close_listener).
    """
    level = analytics_level()
    if level == "all":
        return ip_hash(ip), ua, True
    if level == "no_ip":
        return "", ua, False
    return "", "", False


def _check_listener_access(station, ip: str, ua: str):
    """Limite de ouvintes e bloqueios (configurações da estação). Levanta
    403/503 quando o ouvinte não pode entrar. Usado pelo /stream e pelos
    pontos de montagem."""
    import ipaddress
    for item in (station["banned_ips"] or "").replace(",", "\n").split("\n"):
        item = item.strip()
        if not item:
            continue
        if item == ip:
            raise HTTPException(403, "Acesso bloqueado para este IP")
        try:
            if ipaddress.ip_address(ip) in ipaddress.ip_network(item, strict=False):
                raise HTTPException(403, "Acesso bloqueado para este IP")
        except ValueError:
            pass
    _allowed_raw = (station["allowed_ips"]
                    if "allowed_ips" in station.keys() else "") or ""
    allowed = [x.strip() for x in _allowed_raw.replace(",", "\n").split("\n")
               if x.strip()]
    if allowed:
        import ipaddress as _ip
        ok = False
        for item in allowed:
            if item == ip:
                ok = True
                break
            try:
                if _ip.ip_address(ip) in _ip.ip_network(item, strict=False):
                    ok = True
                    break
            except ValueError:
                pass
        if not ok:
            raise HTTPException(403, "Este IP não está na lista de permitidos")
    ua_low = (ua or "").lower()
    for bad in (station["banned_user_agents"] or "").replace(",", "\n").split("\n"):
        if bad.strip() and bad.strip().lower() in ua_low:
            raise HTTPException(403, "Acesso bloqueado para este navegador")
    from geo import cached_country
    code, _name = cached_country(ip)
    banned_cc = [c.strip().upper() for c in
                 (station["banned_countries"] or "").replace(",", "\n").split("\n")
                 if c.strip()]
    if code and code.upper() in banned_cc:
        raise HTTPException(403, "Acesso bloqueado para este país")
    max_l = station["max_listeners"] or 0
    if max_l > 0:
        conn = get_conn()
        n = conn.execute(
            "SELECT COUNT(*) FROM listeners WHERE station_id=?"
            " AND disconnected_at IS NULL", (station["id"],)).fetchone()[0]
        conn.close()
        if n >= max_l:
            raise HTTPException(503, "Limite de ouvintes atingido")


def _live_listener_count(station_id: int | None = None) -> int:
    """Ouvintes ao vivo agora.

    MP3/relay: sessão aberta (disconnected_at NULL). HLS não tem conexão
    persistente: cada busca de playlist/segmento renova o last_seen, e a
    sessão conta por até 90 s sem atividade. Sessões HLS paradas são
    fechadas aqui mesmo (lazy cleanup), então o número desce sozinho
    quando o ouvinte sai — sem precisar recarregar a página."""
    conn = get_conn()
    try:
        if analytics_level() == "none":
            conn.execute(
                "DELETE FROM listeners WHERE stream LIKE '/hls/%' AND "
                "last_seen IS NOT NULL AND "
                "last_seen < datetime('now', '-90 seconds')")
        conn.execute(
            "UPDATE listeners SET disconnected_at=last_seen WHERE "
            "disconnected_at IS NULL AND stream LIKE '/hls/%' AND "
            "last_seen IS NOT NULL AND "
            "last_seen < datetime('now', '-90 seconds')")
        if station_id is None:
            row = conn.execute(
                "SELECT COUNT(*) c FROM listeners WHERE "
                "disconnected_at IS NULL AND (stream NOT LIKE '/hls/%' "
                "OR last_seen >= datetime('now', '-90 seconds'))"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) c FROM listeners WHERE station_id=? AND "
                "disconnected_at IS NULL AND (stream NOT LIKE '/hls/%' "
                "OR last_seen >= datetime('now', '-90 seconds'))",
                (station_id,)).fetchone()
        conn.commit()
        return int(row["c"]) if row else 0
    finally:
        conn.close()


def _register_hls_listener(station_id: int, ip: str, ua: str,
                           stream: str):
    """Ouvinte via HLS: sem conexão persistente, cada playlist/segmento
    buscado renova a sessão (mesmo IP + stream = mesmo ouvinte)."""
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc).strftime("%Y-%m-%d %H:%M:%S")
    stored_hash, stored_ua, do_geo = _listener_identity(ip, ua)
    conn = get_conn()
    try:
        # Sem hash de IP (no_ip/none), a sessão HLS é reconhecida pelo
        # user-agent + stream; com hash, pelo IP como antes.
        row = conn.execute(
            "SELECT id FROM listeners WHERE station_id=? AND ip_hash=? "
            "AND user_agent=? AND stream=? AND disconnected_at IS NULL",
            (station_id, stored_hash, stored_ua, stream)).fetchone()
        if row:
            conn.execute("UPDATE listeners SET last_seen=? WHERE id=?",
                         (now, row["id"]))
        else:
            cur = conn.execute(
                "INSERT INTO listeners (station_id, ip_hash, user_agent,"
                " stream, last_seen) VALUES (?,?,?,?,?)",
                (station_id, stored_hash, stored_ua, stream, now))
            conn.commit()
            if do_geo:
                resolve_location_async(ip, cur.lastrowid)
            from webhooks import fire
            fire(station_id, "listener_gained",
                 {"listener_id": cur.lastrowid})
            return
        conn.commit()
    finally:
        conn.close()


def _register_listener(station_id: int, ip: str, ua: str,
                       stream: str = "") -> int:
    stored_hash, stored_ua, do_geo = _listener_identity(ip, ua)
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO listeners (station_id, ip_hash, user_agent, stream)"
        " VALUES (?,?,?,?)",
        (station_id, stored_hash, stored_ua, stream))
    conn.commit()
    listener_id = cur.lastrowid
    conn.close()
    if do_geo:
        resolve_location_async(ip, listener_id)
    from webhooks import fire
    fire(station_id, "listener_gained", {"listener_id": listener_id})
    return listener_id


def _listener_kicked(listener_id: int) -> bool:
    """O admin desconectou este ouvinte? (o stream para de servir)."""
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT kicked FROM listeners WHERE id=?", (listener_id,)).fetchone()
        conn.close()
        return bool(row and row["kicked"])
    except Exception:
        return False


def _close_listener(station_id: int, listener_id: int):
    conn = get_conn()
    if analytics_level() == "none":
        # Sem analytics, a sessão não vira histórico: apaga ao sair.
        conn.execute("DELETE FROM listeners WHERE id=?", (listener_id,))
    else:
        conn.execute(
            "UPDATE listeners SET disconnected_at=datetime('now') WHERE id=?",
            (listener_id,))
    conn.commit()
    conn.close()
    from webhooks import fire
    fire(station_id, "listener_lost", {"listener_id": listener_id})


# ---------- Stream por mount (oficial: /listen/<apelido>/<mount>) ----------
# Cada mount entrega o SEU formato/bitrate: o broadcaster gera o mount
# padrão; mount secundário (ex.: /radio.aac AAC 64 com padrão MP3 128,
# ou o contrário) é transcodificado por ouvinte com FFmpeg. Antes o
# /listen ignorava o mount pedido e entregava sempre o padrão — o
# player pedia AAC e recebia MP3 (ou vice-versa) e não tocava.

_MOUNT_FORMATS = ("mp3", "aac", "ogg", "opus")
_MUXER_FOR_FORMAT = {"mp3": "mp3", "aac": "adts", "ogg": "ogg",
                     "opus": "opus"}
_DEMUXER_FOR_FORMAT = {"mp3": "mp3", "aac": "adts", "ogg": "ogg",
                       "opus": "ogg"}


def _mount_format_bitrate(mount):
    fmt = str((mount or {}).get("format") or "mp3").strip().lower()
    if fmt not in _MOUNT_FORMATS:
        fmt = "mp3"
    try:
        bitrate = int((mount or {}).get("bitrate") or 128)
    except (TypeError, ValueError):
        bitrate = 128
    return fmt, min(max(bitrate, 8), 512)


def _station_by_short_or_404(short):
    conn = get_conn()
    row = conn.execute("SELECT * FROM stations WHERE short_name=?",
                       (short,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Estação não encontrada")
    return dict(row)


def _mount_for_station(station_id, mount_name=None):
    """Mount habilitado da estação: o pedido (404 se não existir ou
    estiver desabilitado) ou, sem nome, o padrão. Estação sem nenhum
    mount: só o /stream genérico funciona (mount sintético direto do
    broadcaster); /listen/<qualquer> é 404."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM mount_points WHERE station_id=? AND is_enabled=1"
        " ORDER BY is_default DESC, id ASC", (station_id,)).fetchall()
    conn.close()
    mounts = [dict(r) for r in rows]
    if mount_name is None:
        if mounts:
            return mounts[0]
        return {"id": 0, "station_id": station_id, "name": "/radio.aac",
                "format": None, "bitrate": None, "is_default": 1,
                "is_enabled": 1, "relay_url": "", "intro_path": "",
                "max_listener_duration": 0, "enable_autodj": 1}
    wanted = _normalize_mount_name(mount_name)
    for mount in mounts:
        if _normalize_mount_name(mount.get("name")) == wanted:
            return mount
    raise HTTPException(404, "Mount point não encontrado")


def _station_still_enabled(station_id):
    try:
        conn = get_conn()
        row = conn.execute("SELECT is_enabled FROM stations WHERE id=?",
                           (station_id,)).fetchone()
        conn.close()
        return bool(row and row[0])
    except Exception:
        return True


async def _mount_audio_async(request, station, mount, broadcaster,
                             listener_id):
    """Áudio do mount pedido, assíncrono (enxerga a desconexão):
    direto quando formato/bitrate são os do broadcaster (mount
    padrão), transcodificado com FFmpeg quando são de outro mount.
    Para sozinho se o ouvinte for desconectado pelo admin, passar da
    duração máxima do mount, a estação for desligada ou o broadcaster
    morrer/restartar — nunca fica pendurado entregando silêncio."""
    import time as _time

    fmt, bitrate = _mount_format_bitrate(mount)
    if mount.get("format") is None:  # sintético: direto do broadcaster
        fmt, bitrate = broadcaster.format, broadcaster.bitrate
    intro_file = None
    intro = (mount.get("intro_path") or "").strip()
    if intro:
        candidate = Path(intro)
        if not candidate.is_absolute():
            candidate = (DATA_DIR / "stations" / station["short_name"]
                         / candidate)
        if candidate.is_file():
            intro_file = candidate
    direct = (not intro_file and fmt == broadcaster.format
              and bitrate == int(broadcaster.bitrate or 0))
    # Mount secundário sem intro: transcoder COMPARTILHADO por mount
    # (um ffmpeg pra todos os ouvintes, sob demanda, para ocioso) —
    # antes era um ffmpeg por ouvinte.
    transcoder = None
    if not direct and not intro_file:
        transcoder = get_mount_transcoder(
            broadcaster,
            _normalize_mount_name(mount.get("name")) or "/radio.aac",
            fmt, bitrate)
    q = transcoder.subscribe() if transcoder else broadcaster.subscribe()
    stop = threading.Event()
    proc = None
    out_q = None
    started = _time.time()
    try:
        max_dur = int(mount.get("max_listener_duration") or 0)
    except (TypeError, ValueError):
        max_dur = 0

    def _must_stop():
        if max_dur > 0 and _time.time() - started > max_dur:
            return True
        return _listener_kicked(listener_id)

    if not direct and transcoder is None:
        ffmpeg = get_ffmpeg()
        # _serve_mount já conferiu o FFmpeg antes de registrar o
        # ouvinte; aqui é só a rede de segurança.
        if not ffmpeg:
            broadcaster.unsubscribe(q)
            _close_listener(station["id"], listener_id)
            return
        in_args = ([] if intro_file else
                   ["-f", _DEMUXER_FOR_FORMAT.get(broadcaster.format, "mp3")])
        proc = subprocess.Popen(
            [ffmpeg, "-v", "error", "-threads", "1",
             "-probesize", "32768", "-analyzeduration", "0",
             "-fflags", "nobuffer", *in_args, "-i", "pipe:0", "-vn",
             "-flush_packets", "1",
             "-b:a", f"{bitrate}k", "-f", _MUXER_FOR_FORMAT[fmt], "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        out_q = queue.Queue(maxsize=240)

        def _feed():
            try:
                if intro_file:
                    with open(intro_file, "rb") as f:
                        while not stop.is_set():
                            chunk = f.read(8192)
                            if not chunk:
                                break
                            proc.stdin.write(chunk)
                    proc.stdin.flush()
                while not stop.is_set():
                    try:
                        chunk = q.get(timeout=1)
                    except queue.Empty:
                        if _must_stop() or not broadcaster.running:
                            break
                        continue
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        def _read():
            try:
                while True:
                    data = proc.stdout.read(8192)
                    if not data:
                        break
                    while not stop.is_set():
                        try:
                            out_q.put(data, timeout=1)
                            break
                        except queue.Full:
                            continue
            except Exception:
                pass
            finally:
                try:
                    out_q.put_nowait(None)
                except queue.Full:
                    pass

        threading.Thread(target=_feed, daemon=True).start()
        threading.Thread(target=_read, daemon=True).start()
    source_q = q if (direct or transcoder is not None) else out_q
    loop = asyncio.get_event_loop()
    last_check = 0.0
    try:
        while True:
            if await request.is_disconnected():
                break
            try:
                chunk = await loop.run_in_executor(
                    None, lambda: source_q.get(timeout=1))
            except queue.Empty:
                # Silêncio momentâneo não encerra o stream (antes o
                # gerador síncrono morria no primeiro timeout de 1 s);
                # só para por kick/duração/estação desligada/morte do
                # broadcaster com a fila vazia.
                if _must_stop():
                    break
                if not _station_still_enabled(station["id"]):
                    break
                if not broadcaster.running and q.empty() and (
                        direct or transcoder is not None or out_q.empty()):
                    break
                if proc is not None and proc.poll() is not None \
                        and out_q.empty():
                    break
                continue
            if chunk is None:  # FFmpeg encerrou
                break
            now = _time.time()
            if now - last_check >= 5:
                last_check = now
                if _must_stop():
                    break
                if not _station_still_enabled(station["id"]):
                    break
            yield chunk
    finally:
        stop.set()
        if transcoder is not None:
            transcoder.unsubscribe(q)
        else:
            broadcaster.unsubscribe(q)
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        _close_listener(station["id"], listener_id)


def _relay_stream(url: str):
    """Mount com relay_url: repassa o stream do outro servidor (só
    bytes, só http/https — file:// leria arquivo do servidor)."""
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(502, "Relay indisponível")
    if url_blocked_as_local(url):
        raise HTTPException(502, "Relay para endereço local bloqueado "
                                 "(filter_local_user_urls)")
    req = urllib.request.Request(url, headers={"User-Agent": "Troço Rádios/1.0"})
    resp = urllib.request.urlopen(req, timeout=10)
    try:
        while True:
            chunk = resp.read(8192)
            if not chunk:
                break
            yield chunk
    finally:
        resp.close()


async def _serve_mount(request, station, mount):
    """Serve um mount da estação (usado por /listen, /stream e
    /<mount>): estação desligada 503 sem pendurar nem ligar o
    broadcaster, mount inexistente já veio 404 de _mount_for_station,
    formato/bitrate os do mount pedido."""
    if not station.get("is_enabled"):
        raise HTTPException(503, "Estação parada")
    if (station.get("frontend_type") or "") == "none":
        # Frontend "Não utilizar": mount não serve áudio.
        raise HTTPException(503, "Serviço de transmissão desativado")
    fmt, _bitrate = _mount_format_bitrate(mount)
    if mount.get("format") is None:
        fmt = None
    relay_url = (mount.get("relay_url") or "").strip()
    if relay_url and not relay_url.lower().startswith(
            ("http://", "https://")):
        raise HTTPException(502, "Relay indisponível")
    if not relay_url and mount.get("enable_autodj", 1) in (0, False, "0"):
        # Mount só ao vivo (sem AutoDJ): só serve com DJ no ar.
        if not live_is_fresh(station["id"]):
            raise HTTPException(503, "Mount só ao vivo — nenhum DJ no ar")
    ip = _client_ip(request)
    ua = request.headers.get("user-agent", "")
    _check_listener_access(station, ip, ua)
    mount_name = _normalize_mount_name(mount.get("name")) or "/radio.aac"
    # frontend_config do mount (JSON ou XML do Icecast): respeita
    # max-listeners deste mount.
    _fc_raw = (mount.get("frontend_config") or "").strip()
    if _fc_raw and request.method != "HEAD":
        _max_mount = None
        try:
            _fc = json.loads(_fc_raw)
            if isinstance(_fc, dict):
                _max_mount = _fc.get("max-listeners",
                                     _fc.get("max_listeners"))
        except Exception:
            _m = re.search(r"<max-listeners>\s*(\d+)\s*</max-listeners>",
                           _fc_raw)
            _max_mount = int(_m.group(1)) if _m else None
        try:
            _max_mount = int(_max_mount) if _max_mount is not None else None
        except (TypeError, ValueError):
            _max_mount = None
        if _max_mount and _max_mount > 0:
            conn = get_conn()
            n = conn.execute(
                "SELECT COUNT(*) FROM listeners WHERE station_id=?"
                " AND disconnected_at IS NULL AND stream=?",
                (station["id"],
                 f"/listen/{station['short_name']}{mount_name}")
                ).fetchone()[0]
            conn.close()
            if n >= _max_mount:
                raise HTTPException(
                    503, "Limite de ouvintes deste mount atingido")
    if request.method == "HEAD":
        # Só cabeçalho: não abre stream, não registra ouvinte.
        return Response(status_code=200,
                        media_type=media_type_for_format(fmt or "mp3"),
                        headers={"Cache-Control": "no-cache, no-store"})
    if relay_url:
        listener_id = _register_listener(
            station["id"], ip, ua,
            stream=f"/listen/{station['short_name']}{mount_name}")
        from remote_meta import start_remote_poller
        stop_relay = start_remote_poller(
            station["id"], relay_url, label="Relay " + mount_name)
        gen = _relay_stream(relay_url)

        async def _relay_async():
            loop = asyncio.get_event_loop()
            pending = None
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    if _listener_kicked(listener_id):
                        break
                    if not _station_still_enabled(station["id"]):
                        break
                    if pending is None:
                        pending = loop.run_in_executor(
                            None, lambda: next(gen))
                    try:
                        chunk = await asyncio.wait_for(
                            asyncio.shield(pending), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    pending = None
                    yield chunk
            except StopIteration:
                pass
            except Exception:
                pass
            finally:
                if pending is not None and not pending.done():
                    pending.add_done_callback(
                        lambda f: f.exception()
                        if not f.cancelled() else None)
                try:
                    gen.close()
                except Exception:
                    pass
                try:
                    stop_relay()
                except Exception:
                    pass
                _close_listener(station["id"], listener_id)

        return StreamingResponse(
            _relay_async(), media_type=media_type_for_format(fmt or "mp3"),
            headers={"Cache-Control": "no-cache, no-store"})
    broadcaster = get_broadcaster(station["id"], station["short_name"])
    if fmt is None:
        fmt = broadcaster.format
    _fmt, bitrate = _mount_format_bitrate(mount)
    intro = (mount.get("intro_path") or "").strip()
    needs_transcode = (
        bool(intro) or fmt != broadcaster.format
        or (mount.get("format") is not None
            and bitrate != int(broadcaster.bitrate or 0)))
    if needs_transcode and not get_ffmpeg():
        raise HTTPException(
            503, "FFmpeg indisponível para este ponto de montagem")
    listener_id = _register_listener(
        station["id"], ip, ua,
        stream=f"/listen/{station['short_name']}{mount_name}")
    return StreamingResponse(
        _mount_audio_async(request, station, mount, broadcaster,
                           listener_id),
        media_type=media_type_for_format(fmt),
        headers={"Cache-Control": "no-cache, no-store"})


@router.get("/listen/{short}/{mount:path}")
async def listen_mount(short: str, mount: str, request: Request):
    """URL oficial do AzuraCast por ponto de montagem:
    /listen/<apelido>/radio.aac — cada mount com seu formato/bitrate;
    mount que não existe (ou desabilitado) é 404."""
    station = _station_by_short_or_404(short)
    mount_row = _mount_for_station(station["id"], mount)
    return await _serve_mount(request, station, mount_row)


@router.get("/stream/{short}")
async def stream_station(short: str, request: Request):
    """Stream genérico da estação: o mount padrão, no formato/bitrate
    dele. Estação desligada responde 503 na hora."""
    short = short[:-4] if short.endswith(".mp3") else short
    station = _station_by_short_or_404(short)
    mount_row = _mount_for_station(station["id"])
    return await _serve_mount(request, station, mount_row)


@router.get("/hls/{short}/stream.m3u8")
def hls_playlist(short: str, request: Request):
    station = _station_by_short_or_404(short)
    if not station.get("is_enabled"):
        raise HTTPException(503, "Estação parada")
    if not station.get("hls_enabled") or \
            (station.get("frontend_type") or "") == "none":
        raise HTTPException(503, "HLS desligado para esta estação")
    _check_listener_access(station, _client_ip(request),
                           request.headers.get("user-agent", ""))
    if request.method != "HEAD":
        # HEAD é só cabeçalho: não conta ouvinte nem liga o HLS.
        _register_hls_listener(station["id"], _client_ip(request),
                               request.headers.get("user-agent", ""),
                               f"/hls/{short}")
        get_broadcaster(station["id"], short)  # garante HLS gerando
    path = (DATA_DIR / "stations" / short / "hls" / "stream.m3u8")
    if not path.exists():
        raise HTTPException(503, "HLS ainda não está pronto — tente de novo em alguns segundos")
    return FileResponse(path, media_type="application/vnd.apple.mpegurl")


@router.get("/hls/{short}/{name}")
def hls_segment(short: str, name: str, request: Request):
    if ".." in name or "/" in name or not name.endswith(".ts"):
        raise HTTPException(400, "Segmento inválido")
    station = _station_by_short_or_404(short)
    if not station.get("is_enabled"):
        raise HTTPException(503, "Estação parada")
    if not station.get("hls_enabled") or \
            (station.get("frontend_type") or "") == "none":
        raise HTTPException(503, "HLS desligado para esta estação")
    _check_listener_access(station, _client_ip(request),
                           request.headers.get("user-agent", ""))
    if request.method != "HEAD":
        _register_hls_listener(station["id"], _client_ip(request),
                               request.headers.get("user-agent", ""),
                               f"/hls/{short}")
    path = (DATA_DIR / "stations" / short / "hls" / name)
    if not path.exists():
        raise HTTPException(404, "Segmento não encontrado")
    return FileResponse(path, media_type="video/MP2T")



# ---------- Mídia ----------

async def _stream_upload_to_tmp(file, tmp: Path, limit: int) -> int:
    """Grava o upload em temporário contando bytes (limite durante a
    leitura, não depois de encher memória/disco)."""
    size = 0
    with open(tmp, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                out.close()
                tmp.unlink(missing_ok=True)
                raise HTTPException(
                    413, f"Arquivo acima do limite de {limit // (1024 * 1024)} MB")
            out.write(chunk)
    return size


def _image_magic_ok(data: bytes) -> bool:
    return (data.startswith(b"\x89PNG\r\n\x1a\n")
            or data.startswith(b"\xff\xd8\xff")
            or data.startswith((b"GIF87a", b"GIF89a"))
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


def _check_image(data: bytes, limit: int = 2 * 1024 * 1024):
    if not data:
        raise HTTPException(400, "Arquivo vazio")
    if len(data) > limit:
        raise HTTPException(400, f"A imagem deve ter no máximo {limit // (1024 * 1024)} MB")
    if not _image_magic_ok(data):
        raise HTTPException(400, "Arquivo não é uma imagem válida (PNG, JPG, WEBP ou GIF)")


@router.get("/api/stations/{station_id}/media")
def list_media(station_id: int, q: str = "", folder: str = None, user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    conn = get_conn()
    if q:
        like = f"%{q}%"
        rows = conn.execute(
            "SELECT * FROM media WHERE station_id=? AND (title LIKE ? OR artist LIKE ?"
            " OR filename LIKE ? OR genre LIKE ?) ORDER BY title",
            (station_id, like, like, like, like),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM media WHERE station_id=? ORDER BY title", (station_id,)
        ).fetchall()
    conn.close()
    out = [dict(r) for r in rows]
    if folder is not None:
        # Só os arquivos da pasta atual (não das subpastas), como no original.
        # folder="" = pasta raiz. Sem o parâmetro, lista tudo (outras telas).
        target = str(_media_subdir(station["short_name"], folder))
        out = [m for m in out if str(Path(m["path"]).parent) == target]
    return out


@router.post("/api/stations/{station_id}/media/upload")
async def upload_media(station_id: int, file: UploadFile = File(...),
                       folder: str = Form(""),
                       flowFilename: str = Form(""),
                       user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    # Sem flowFilename vale o nome do arquivo enviado (antes caía num
    # nome genérico e a música perdia o nome/extensão no painel).
    filename = Path(flowFilename or file.filename or "arquivo").name
    dest = _media_subdir(station["short_name"], folder) / filename
    # Valida extensão/cota/tamanho e o áudio num temporário ANTES de
    # tocar no destino: mesmo nome inválido não destrói o existente;
    # válido substitui a mesma linha (playlists/campos ficam).
    tmp = upload_tmp_path(dest)
    try:
        await _stream_upload_to_tmp(file, tmp, max_upload_bytes())
        finalize_audio_upload(station, dest, tmp,
                              media_dir(station["short_name"]))
    except UploadRejected as exc:
        raise HTTPException(exc.status, exc.message)
    try:
        row = import_media_file(station, dest)
    except ValueError:
        raise HTTPException(
            422, "Arquivo não processável — veja em Mídia não processável")
    return row


@router.delete("/api/media/{media_id}")
def delete_media(media_id: int, user: dict = Depends(require_station_edit)):
    media = _row_or_404("media", media_id, "Mídia")
    conn = get_conn()
    conn.execute("DELETE FROM playlist_media WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM media WHERE id=?", (media_id,))
    conn.commit()
    conn.close()
    path = Path(media["path"])
    if path.exists():
        path.unlink()
    return {"status": "deleted"}


@router.get("/api/stations/{station_id}/media/duplicates")
def list_duplicate_media(station_id: int, user: dict = Depends(require_station_view)):
    """Músicas duplicadas: mesmo título + artista (ou mesmo arquivo)."""
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM media WHERE station_id=?"
        " AND NOT (TRIM(COALESCE(title,''))='' AND TRIM(COALESCE(artist,''))='')"
        " AND (LOWER(title), LOWER(artist))"
        " IN (SELECT LOWER(title), LOWER(artist) FROM media WHERE station_id=?"
        " AND NOT (TRIM(COALESCE(title,''))='' AND TRIM(COALESCE(artist,''))='')"
        " GROUP BY LOWER(title), LOWER(artist) HAVING COUNT(*) > 1)"
        " ORDER BY LOWER(title), LOWER(artist), filename",
        (station_id, station_id)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.get("/api/stations/{station_id}/media/unassigned")
def list_unassigned_media(station_id: int, user: dict = Depends(require_station_view)):
    """Músicas que não estão em nenhuma playlist."""
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM media WHERE station_id=? AND id NOT IN"
        " (SELECT media_id FROM playlist_media) ORDER BY title",
        (station_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.put("/api/media/{media_id}/on-demand")
def set_media_on_demand(media_id: int, payload: dict,
                        user: dict = Depends(require_station_edit)):
    """Marca/desmarca a música como mídia sob demanda (página pública)."""
    _row_or_404("media", media_id, "Mídia")
    enabled = 1 if payload.get("enabled") else 0
    conn = get_conn()
    conn.execute("UPDATE media SET is_on_demand=? WHERE id=?", (enabled, media_id))
    conn.commit()
    conn.close()
    return {"status": "saved", "is_on_demand": enabled}


@router.put("/api/media/{media_id}")
def update_media(media_id: int, payload: dict,
                 user: dict = Depends(require_station_edit)):
    """Edita os metadados da música (título, artista, álbum, gênero) e,
    se o nome do arquivo mudar, renomeia o arquivo no disco (como no
    AzuraCast: Editar Mídia / Renomear Arquivo)."""
    media = _row_or_404("media", media_id, "Mídia")
    fields = {}
    for key in ("title", "artist", "album", "genre", "lyrics", "isrc"):
        if key in payload:
            fields[key] = str(payload[key] or "")
    # Áudio avançado (como o AdvancedSettings do AzuraCast): volume,
    # fades, pontos de entrada/saída e duração personalizada.
    for key in ("amplify", "fade_in", "fade_out", "cue_in", "cue_out",
                "length_override", "cross_start_next"):
        if key in payload:
            # null/"" = limpar o campo (volta a NULL, não a 0 nem ao
            # valor antigo). cross_start_next é o nome oficial do
            # length_override.
            col = "length_override" if key == "cross_start_next" else key
            if payload[key] is None or payload[key] == "":
                fields[col] = None
            else:
                try:
                    fields[col] = float(payload[key])
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key} inválido")
    new_name = (payload.get("filename") or "").strip()
    if new_name and new_name != media["filename"]:
        new_name = Path(new_name).name
        if not new_name or "." not in new_name:
            raise HTTPException(400, "Nome de arquivo inválido")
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
    if not fields:
        return dict(media)
    conn = get_conn()
    conn.execute(
        "UPDATE media SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE id=?",
        (*fields.values(), media_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    conn.close()
    return dict(row)


# ---------- Capa do álbum + waveform da mídia ----------

def _resolve_media_art_path(media):
    """Resolve o arquivo de capa de uma mídia.

    O art_path gravado no banco pode ser um caminho absoluto de outra
    máquina (ex.: outro servidor). Nesse caso o arquivo existe no disco, mas em outro
    lugar — o painel devolvia 404 e a capa aparecia como corrompida.
    Resolve tentando, nesta ordem: o caminho gravado; o arquivo de mesmo
    nome na pasta art/ da estação nesta máquina. Devolve o Path ou None.
    """
    stored = (media.get("art_path") or "").strip()
    if stored:
        p = Path(stored)
        if p.exists():
            return p
        # Caminho de outra máquina: reaproveita o nome do arquivo.
        name = p.name
        station = _row_or_404("stations", media["station_id"], "Estação")
        cand = DATA_DIR / "stations" / station["short_name"] / "art" / name
        if cand.exists():
            return cand
        # Última chance: qualquer extensão com o id da mídia.
        for other in (DATA_DIR / "stations" / station["short_name"] / "art").glob(
                f"{media['id']}.*"):
            if other.is_file():
                return other
    return None


def _media_art_dir(media):
    station = _row_or_404("stations", media["station_id"], "Estação")
    d = DATA_DIR / "stations" / station["short_name"] / "art"
    d.mkdir(parents=True, exist_ok=True)
    return d


@router.post("/api/media/{media_id}/art")
async def upload_media_art(media_id: int, file: UploadFile = File(...),
                           user: dict = Depends(require_station_edit)):
    """Upload da capa do álbum da música (como a aba Album Art do AzuraCast)."""
    media = _row_or_404("media", media_id, "Mídia")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, WEBP ou GIF)")
    data = await file.read()
    _check_image(data)
    d = _media_art_dir(media)
    path = d / f"{media_id}{ext}"
    tmp = upload_tmp_path(path)
    tmp.write_bytes(data)
    tmp.replace(path)
    for old in d.glob(f"{media_id}.*"):
        if old != path:
            old.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE media SET art_path=? WHERE id=?",
                 (str(path), media_id))
    conn.commit()
    conn.close()
    return {"status": "saved",
            "art_url": f"/api/media/{media_id}/art?v={int(path.stat().st_mtime)}"}


@router.get("/api/media/{media_id}/art")
def serve_media_art(media_id: int):
    media = _row_or_404("media", media_id, "Mídia")
    path = _resolve_media_art_path(media)
    if path is None:
        raise HTTPException(404, "Música sem capa")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@router.delete("/api/media/{media_id}/art")
def delete_media_art(media_id: int, user: dict = Depends(require_station_edit)):
    media = _row_or_404("media", media_id, "Mídia")
    path = _resolve_media_art_path(media)
    if path is not None:
        try:
            path.unlink()
        except Exception:
            pass
    conn = get_conn()
    conn.execute("UPDATE media SET art_path='' WHERE id=?", (media_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/media/{media_id}/autocue")
def recalculate_autocue(media_id: int, user: dict = Depends(require_station_edit)):
    """Recalcula o AutoCue de uma música: mede o silêncio do começo e do
    fim, o ganho ReplayGain e o volume médio, e atualiza cue_in/cue_out
    com os valores medidos (como o AutoCue do AzuraCast)."""
    media = _row_or_404("media", media_id, "Mídia")
    path = Path(media["path"])
    if not path.exists():
        raise HTTPException(404, "Arquivo não encontrado no disco")
    analysis = analyze_audio(path)
    cue_in = float(analysis.get("cue_in") or 0)
    cue_out = float(analysis.get("cue_out") or 0)
    rg = {"track_gain": analysis.get("track_gain"),
          "track_peak": analysis.get("track_peak")} \
        if analysis.get("track_gain") is not None else ""
    conn = get_conn()
    conn.execute(
        "UPDATE media SET cue_in=?, cue_out=?, auto_cue=?, replaygain=?,"
        " mean_volume=?, max_volume=? WHERE id=?",
        (cue_in, cue_out,
         json.dumps({"cue_in": cue_in, "cue_out": cue_out,
                     "computed_at": datetime.now(timezone.utc).isoformat()}),
         json.dumps(rg) if rg else "",
         analysis.get("mean_volume"), analysis.get("max_volume"), media_id))
    conn.commit()
    row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    conn.close()
    return dict(row)


@router.get("/api/media/{media_id}/waveform")
def serve_media_waveform(media_id: int,
                         user: dict = Depends(require_station_view)):
    """Imagem da forma de onda da música (gerada com o FFmpeg, em cache).
    Exige login com view na estação: sem isso qualquer um enumerava
    media_id e disparava geração de imagem (CPU) sem autenticar."""
    media = _row_or_404("media", media_id, "Mídia")
    path = Path(media["path"])
    if not path.exists():
        raise HTTPException(404, "Arquivo não encontrado")
    out = path.parent / (path.stem + ".waveform.png")
    if not out.exists():
        ffmpeg = get_ffmpeg()
        if not ffmpeg:
            raise HTTPException(503, "FFmpeg não disponível")
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-threads", "1", "-y", "-i", str(path),
             "-filter_complex", "showwavespic=s=900x140:colors=#ff6b00",
             "-frames:v", "1", str(out)],
            capture_output=True, timeout=60)
        if not out.exists():
            raise HTTPException(500, "Não foi possível gerar a onda: " +
                                proc.stderr.decode(errors="ignore")[:200])
    return FileResponse(out, media_type="image/png")


@router.post("/api/stations/{station_id}/media/import-csv")
async def import_media_csv(station_id: int, file: UploadFile = File(...),
                           user: dict = Depends(require_station_edit)):
    """Importa metadados em massa por CSV (colunas: filename,title,artist,
    album,genre,lyrics,isrc). Associa pelo nome do arquivo."""
    import csv
    import io
    _station_or_404(station_id)
    raw = (await file.read()).decode("utf-8-sig", errors="ignore")
    reader = csv.DictReader(io.StringIO(raw))
    if not reader.fieldnames or "filename" not in [f.strip() for f in reader.fieldnames]:
        raise HTTPException(400, "O CSV precisa da coluna 'filename'")
    conn = get_conn()
    by_name = {r["filename"].lower(): r["id"] for r in conn.execute(
        "SELECT id, filename FROM media WHERE station_id=?",
        (station_id,)).fetchall()}
    updated, skipped = 0, 0
    for row in reader:
        fname = (row.get("filename") or "").strip().lower()
        mid = by_name.get(fname)
        if not mid:
            skipped += 1
            continue
        fields = {}
        for key in ("title", "artist", "album", "genre", "lyrics", "isrc"):
            if row.get(key) is not None and row[key] != "":
                fields[key] = row[key]
        if fields:
            conn.execute(
                f"UPDATE media SET {', '.join(k + '=?' for k in fields)}"
                " WHERE id=?", (*fields.values(), mid))
            updated += 1
        else:
            skipped += 1
    conn.commit()
    conn.close()
    return {"updated": updated, "skipped": skipped}


@router.get("/api/media/{media_id}/playlists")
def media_playlists(media_id: int, user: dict = Depends(require_station_view)):
    """Playlists que contêm esta música (aba Playlists do modal de edição)."""
    _row_or_404("media", media_id, "Mídia")
    conn = get_conn()
    rows = conn.execute(
        "SELECT p.* FROM playlists p JOIN playlist_media pm"
        " ON pm.playlist_id = p.id WHERE pm.media_id=? ORDER BY p.name",
        (media_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.get("/api/media/{media_id}/download")
def download_media(media_id: int, user: dict = Depends(require_station_view)):
    """Baixa o arquivo original da música."""
    from autodj import resolve_media_path
    media = _row_or_404("media", media_id, "Mídia")
    path = resolve_media_path(media)
    if path is None:
        raise HTTPException(404, "Arquivo não encontrado no disco")
    return FileResponse(path, filename=media["filename"])


def _media_subdir(short_name: str, folder: str) -> Path:
    """Subpasta da mídia da estação, com proteção contra sair do diretório."""
    base = media_dir(short_name)
    folder = (folder or "").strip().strip("/")
    target = (base / folder).resolve() if folder else base
    if target != base and base not in target.parents:
        raise HTTPException(400, "Pasta inválida")
    return target


@router.get("/api/stations/{station_id}/media/folders")
def list_media_folders(station_id: int, folder: str = "", user: dict = Depends(require_station_view)):
    """Pastas dentro da mídia da estação (navegação do gerenciador)."""
    station = _station_or_404(station_id)
    target = _media_subdir(station["short_name"], folder)
    folders = sorted(
        [{"name": d.name, "path": str(d.relative_to(media_dir(station["short_name"])))}
         for d in target.iterdir() if d.is_dir()],
        key=lambda f: f["name"].lower(),
    )
    parent = None
    if folder:
        parent = str(Path(folder).parent) if str(Path(folder).parent) != "." else ""
    return {"current": folder, "parent": parent, "folders": folders}


@router.post("/api/stations/{station_id}/media/folders")
def create_media_folder(station_id: int, payload: dict,
                        user: dict = Depends(require_station_edit)):
    """Cria uma pasta na mídia da estação (Nova Pasta)."""
    station = _station_or_404(station_id)
    name = Path(payload.get("name") or "").name
    if not name:
        raise HTTPException(400, "Nome da pasta é obrigatório")
    target = _media_subdir(station["short_name"], payload.get("parent", "")) / name
    if target.exists():
        raise HTTPException(409, "Já existe uma pasta com esse nome")
    target.mkdir(parents=True)
    return {"status": "created", "path": str(target.relative_to(media_dir(station["short_name"])) )}


@router.get("/api/stations/{station_id}/media/playlists")
def media_playlists_map(station_id: int, user: dict = Depends(require_station_view)):
    """Mapa mídia -> playlists (mostrado em cada linha da página de Mídia)."""
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT pm.media_id, p.id, p.name FROM playlist_media pm"
        " JOIN playlists p ON p.id = pm.playlist_id"
        " WHERE p.station_id=? ORDER BY p.name",
        (station_id,),
    ).fetchall()
    conn.close()
    out: dict = {}
    for r in rows:
        out.setdefault(str(r["media_id"]), []).append({"id": r["id"], "name": r["name"]})
    return out


@router.post("/api/media/batch")
def batch_media(payload: dict, user: dict = Depends(get_current_user)):
    """Ações em massa sobre músicas selecionadas (como o AzuraCast:
    excluir, adicionar à playlist, mover de pasta, fila, tocar agora,
    reprocessar)."""
    do = (payload.get("do") or "").strip()
    ids = []
    for raw in payload.get("media_ids", []):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        raise HTTPException(400, "Nenhuma música selecionada")
    if do not in ("delete", "playlist", "move", "queue", "play_now", "reprocess"):
        raise HTTPException(400, "Ação inválida")
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM media WHERE id IN (%s)" % ",".join("?" * len(ids)),
        tuple(ids),
    ).fetchall()
    conn.close()
    if not rows:
        raise HTTPException(404, "Nenhuma música encontrada")
    for r in rows:
        _perm = ("delete station media" if do == "delete"
                 else "manage station media")
        if not user_can(user, r["station_id"], _perm):
            raise HTTPException(403, "Sem permissão para editar esta estação")
    if len({r["station_id"] for r in rows}) > 1:
        raise HTTPException(
            400, "Selecione músicas de uma única estação por vez")
    station_id = rows[0]["station_id"]
    station = _station_or_404(station_id)
    done, skipped = 0, 0
    if do == "delete":
        conn = get_conn()
        for m in rows:
            conn.execute("DELETE FROM playlist_media WHERE media_id=?", (m["id"],))
            conn.execute("DELETE FROM media WHERE id=?", (m["id"],))
            path = Path(m["path"])
            if path.exists():
                path.unlink()
            done += 1
        conn.commit()
        conn.close()
    elif do == "playlist":
        playlist_id = payload.get("playlist_id")
        if not playlist_id:
            raise HTTPException(400, "Escolha uma playlist")
        conn = get_conn()
        pl = conn.execute(
            "SELECT * FROM playlists WHERE id=? AND station_id=?",
            (playlist_id, station_id),
        ).fetchone()
        if not pl:
            conn.close()
            raise HTTPException(404, "Playlist não encontrada")
        for m in rows:
            pos = conn.execute(
                "SELECT COALESCE(MAX(position), -1) m FROM playlist_media"
                " WHERE playlist_id=?", (playlist_id,),
            ).fetchone()["m"] + 1
            conn.execute(
                "INSERT OR IGNORE INTO playlist_media (playlist_id, media_id, position)"
                " VALUES (?,?,?)", (playlist_id, m["id"], pos),
            )
            done += 1
        conn.commit()
        conn.close()
    elif do == "move":
        target_dir = _media_subdir(station["short_name"], payload.get("folder", ""))
        target_dir.mkdir(parents=True, exist_ok=True)
        conn = get_conn()
        for m in rows:
            new_path = target_dir / m["filename"]
            if new_path.exists() and str(new_path) != m["path"]:
                skipped += 1
                continue
            old_path = Path(m["path"])
            if old_path.exists() and str(old_path) != str(new_path):
                old_path.rename(new_path)
            conn.execute("UPDATE media SET path=? WHERE id=?", (str(new_path), m["id"]))
            done += 1
        conn.commit()
        conn.close()
    elif do in ("queue", "play_now"):
        for m in rows:
            enqueue_media(station_id, dict(m))
            done += 1
        if do == "play_now":
            from broadcast import restart_broadcaster
            restart_broadcaster(station_id, station["short_name"])
    elif do == "reprocess":
        conn = get_conn()
        for m in rows:
            path = Path(m["path"])
            if not path.exists():
                skipped += 1
                continue
            meta = probe_media(path)
            if meta.get("ok"):
                conn.execute(
                    "UPDATE media SET title=?, artist=?, album=?, genre=?,"
                    " duration=? WHERE id=?",
                    (meta["title"], meta["artist"], meta["album"],
                     meta.get("genre", ""), meta["duration"], m["id"]),
                )
                done += 1
            else:
                conn.execute(
                    "INSERT INTO unprocessable_media (station_id, path, filename, error)"
                    " VALUES (?,?,?,?)",
                    (station_id, str(path), m["filename"],
                     "Não foi possível processar o arquivo (formato inválido ou corrompido)"),
                )
                conn.execute("DELETE FROM playlist_media WHERE media_id=?", (m["id"],))
                conn.execute("DELETE FROM media WHERE id=?", (m["id"],))
                done += 1
        conn.commit()
        conn.close()
    return {"status": "ok", "done": done, "skipped": skipped}


@router.get("/api/public/{short}/on-demand")
def public_on_demand(short: str):
    """Músicas sob demanda da página pública (ouvir/baixar)."""
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    if not station["enable_on_demand"]:
        conn.close()
        return []
    rows = conn.execute(
        "SELECT DISTINCT m.id, m.filename, m.title, m.artist, m.album,"
        " m.duration FROM media m LEFT JOIN playlist_media pm"
        " ON pm.media_id = m.id LEFT JOIN playlists p ON p.id = pm.playlist_id"
        " AND p.station_id=m.station_id AND p.is_enabled=1"
        " WHERE m.station_id=? AND (m.is_on_demand=1"
        " OR p.include_in_on_demand=1) ORDER BY m.title",
        (station["id"],)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.get("/api/public/{short}/media/{media_id}")
def public_on_demand_file(short: str, media_id: int):
    """Arquivo de mídia sob demanda (ouvir). Vale a mesma regra da
    lista: mídia marcada como sob demanda OU numa playlist com
    'include_in_on_demand' (antes só valia a marca da mídia, então
    tudo que vinha por playlist dava 404 e não tocava nada).

    Tocar NÃO exige download liberado: o botão de download é separado
    (só aparece quando enable_on_demand_download=1). Serve inline
    (sem Content-Disposition: attachment) para o <audio> do navegador
    tocar em vez de baixar, com Range para buscar no arquivo."""
    conn = get_conn()
    _st = conn.execute("SELECT * FROM stations WHERE short_name=?",
                       (short,)).fetchone()
    if _st:
        _check_public_api(dict(_st))
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    if not station["enable_on_demand"]:
        conn.close()
        raise HTTPException(404, "Mídia sob demanda desativada")
    row = conn.execute(
        "SELECT DISTINCT m.* FROM media m LEFT JOIN playlist_media pm"
        " ON pm.media_id = m.id LEFT JOIN playlists p"
        " ON p.id = pm.playlist_id AND p.station_id=m.station_id"
        " AND p.is_enabled=1 WHERE m.id=? AND m.station_id=?"
        " AND (m.is_on_demand=1 OR p.include_in_on_demand=1)",
        (media_id, station["id"])).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Mídia não encontrada")
    # O `path` gravado pode ser um caminho absoluto antigo (ex.: do
    # outro servidor) que não existe mais
    # nesta máquina. Resolve pelo nome do arquivo na pasta media/ da
    # estação, igual ao AutoDJ (resolve_media_path) — sem isso, toda
    # mídia migrada dava "Arquivo não encontrado" mesmo existindo.
    from autodj import resolve_media_path
    path = resolve_media_path(dict(row))
    if path is None:
        raise HTTPException(404, "Arquivo não encontrado")
    import mimetypes
    media_type = mimetypes.guess_type(str(path))[0] or "audio/mpeg"
    return FileResponse(path, media_type=media_type)


# ---------- Playlists ----------

@router.get("/api/stations/{station_id}/playlists")
def list_playlists(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM playlists WHERE station_id=? ORDER BY name", (station_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _validate_time_format(payload: dict):
    """Formato da hora certa da playlist: devolve (formato, modelo).
    Formato inválido ou modelo personalizado com ficha desconhecida
    devolve 400 com a explicação."""
    from hora_certa import TIME_FORMATS, parse_custom_template

    fmt = (payload.get("time_format") or "completo").strip()
    if fmt not in TIME_FORMATS:
        raise HTTPException(
            400, "Formato da hora inválido (use completo, curto, zararadio ou custom)")
    custom = (payload.get("time_custom") or "").strip()
    if fmt == "custom":
        try:
            parse_custom_template(custom)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return fmt, custom


@router.post("/api/stations/{station_id}/playlists")
def create_playlist(station_id: int, payload: dict,
                    user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    if "preserve_queue_on_restart" in payload and "keep_queue" not in payload:
        payload = {**payload,
                   "keep_queue": 1 if payload["preserve_queue_on_restart"] else 0}
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name é obrigatório")
    time_format, time_custom = _validate_time_format(payload)
    if payload.get("folder_id"):
        _row_in_station_or_404("playlist_folders", payload["folder_id"],
                               station_id, "Pasta")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO playlists (station_id, name, type, weight, trigger_value,"
        " is_enabled, include_in_requests, avoid_duplicates, play_order,"
        " folder_id, is_jingle, is_time_announcement, time_format,"
        " time_custom, play_per_hour_minute,"
        " source, remote_url,"
        " remote_type, description, include_in_on_demand, keep_queue,"
        " remote_buffer, backend_options, play_per_minutes)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (station_id, name, payload.get("type", "default"),
         payload.get("weight", 3), payload.get("trigger_value", 0),
         payload.get("is_enabled", 1), payload.get("include_in_requests", 1),
         payload.get("avoid_duplicates", 1), payload.get("play_order", "random"),
         payload.get("folder_id"), payload.get("is_jingle", 0),
         payload.get("is_time_announcement", 0),
         time_format, time_custom,
         payload.get("play_per_hour_minute", 0),
         payload.get("source", "songs"), payload.get("remote_url", ""),
         payload.get("remote_type", "stream"),
         payload.get("description", ""),
         payload.get("include_in_on_demand", 0),
         payload.get("keep_queue", 0),
         payload.get("remote_buffer") or 10,
         json.dumps(payload.get("backend_options") or {}),
         int(payload.get("play_per_minutes", 0) or 0)),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM playlists WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.put("/api/playlists/{playlist_id}")
def update_playlist(playlist_id: int, payload: dict,
                    user: dict = Depends(require_station_edit)):
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    if "preserve_queue_on_restart" in payload:
        payload = {**payload,
                   "keep_queue": 1 if payload["preserve_queue_on_restart"] else 0}
    if "time_format" in payload or "time_custom" in payload:
        merged = dict(playlist)
        merged.update(payload)
        fmt, custom = _validate_time_format(merged)
        payload = dict(payload)
        payload["time_format"] = fmt
        payload["time_custom"] = custom
    if payload.get("folder_id"):
        _row_in_station_or_404("playlist_folders", payload["folder_id"],
                               playlist["station_id"], "Pasta")
    fields = {k: payload[k] for k in
              ("name", "type", "weight", "trigger_value", "is_enabled",
               "include_in_requests", "avoid_duplicates", "play_order",
               "folder_id", "is_jingle", "is_time_announcement",
               "time_format", "time_custom",
               "play_per_hour_minute",
               "source", "remote_url", "remote_type", "description",
               "include_in_on_demand", "keep_queue",
               "remote_buffer", "play_per_minutes") if k in payload}
    if "backend_options" in payload:
        bo = payload["backend_options"]
        fields["backend_options"] = (json.dumps(bo) if isinstance(bo, (dict, list))
                                     else str(bo))
    if not fields:
        return playlist
    conn = get_conn()
    conn.execute(
        f"UPDATE playlists SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), playlist_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    conn.execute("DELETE FROM playlist_media WHERE playlist_id=?", (playlist_id,))
    conn.execute("DELETE FROM playlist_group_members WHERE playlist_id=?",
                 (playlist_id,))
    conn.execute("DELETE FROM schedule WHERE playlist_id=?", (playlist_id,))
    conn.execute("DELETE FROM playlists WHERE id=?", (playlist_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/stations/{station_id}/hora-certa/setup")
def hora_certa_setup(station_id: int,
                     user: dict = Depends(require_station_edit)):
    """Cria a playlist pronta "Hora Certa" (1x por hora, minuto 0)."""
    _row_or_404("stations", station_id, "Estação")
    from hora_certa import ensure_hora_certa_playlist

    return ensure_hora_certa_playlist(station_id)


@router.get("/api/stations/{station_id}/hora-certa/status")
def hora_certa_status_route(station_id: int,
                            user: dict = Depends(require_station_view)):
    """Estado da hora certa: playlist, partes de voz e motor de voz."""
    _row_or_404("stations", station_id, "Estação")
    from hora_certa import hora_certa_status

    return hora_certa_status(station_id)


@router.post("/api/stations/{station_id}/hora-certa/voice")
def hora_certa_voice(station_id: int,
                     user: dict = Depends(require_station_edit)):
    """Gera a voz padrão (números 0-59 + palavras) na pasta Hora Certa.

    Só gera o que falta: arquivos que a pessoa já subiu não são tocados.
    Sem espeak-ng no servidor, devolve 503 com a instrução de instalar.
    """
    _row_or_404("stations", station_id, "Estação")
    from hora_certa import generate_voice

    try:
        return generate_voice(station_id)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@router.post("/api/playlists/{playlist_id}/clone")
def clone_playlist(playlist_id: int, user: dict = Depends(require_station_edit)):
    """Clona a playlist (músicas, ordem e agendamentos), como no AzuraCast."""
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    cols = ("station_id", "name", "type", "weight", "trigger_value",
            "is_enabled", "include_in_requests", "avoid_duplicates",
            "play_order", "folder_id", "is_jingle", "is_time_announcement",
            "time_format", "time_custom",
            "play_per_hour_minute",
            "source", "remote_url", "remote_type", "description",
            "include_in_on_demand", "keep_queue", "remote_buffer",
            "backend_options", "play_per_minutes")
    select_cols = ["?" if c == "name" else c for c in cols]
    cur = conn.execute(
        "INSERT INTO playlists (" + ",".join(cols) + ")"
        " SELECT " + ",".join(select_cols) + " FROM playlists WHERE id=?",
        (playlist["name"] + " (cópia)", playlist_id),
    )
    new_id = cur.lastrowid
    conn.execute(
        "INSERT INTO playlist_media (playlist_id, media_id, position)"
        " SELECT ?, media_id, position FROM playlist_media WHERE playlist_id=?",
        (new_id, playlist_id),
    )
    conn.execute(
        "INSERT INTO schedule (playlist_id, station_id, start_time, end_time,"
        " days, start_date, end_date, loop_once, block_requests, reset_queue,"
        " reset_nested) SELECT ?, station_id, start_time, end_time, days,"
        " start_date, end_date, loop_once, block_requests, reset_queue,"
        " reset_nested FROM schedule WHERE playlist_id=?",
        (new_id, playlist_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM playlists WHERE id=?", (new_id,)).fetchone()
    conn.close()
    return dict(row)


@router.post("/api/playlists/{playlist_id}/apply")
def apply_playlist(playlist_id: int, payload: dict,
                   user: dict = Depends(require_station_edit)):
    """Aplica a playlist em outras estações (AzuraCast: "Apply to Stations").

    Copia a playlist (config, músicas e, se pedido, agendamentos) para as
    estações indicadas. As músicas são casadas pelo nome do arquivo, pois
    cada estação tem suas próprias linhas de mídia; as que não existem no
    destino são listadas em `missing` e puladas.
    """
    src_pl = _row_or_404("playlists", playlist_id, "Playlist")
    station_ids = payload.get("station_ids") or []
    copy_schedule = bool(payload.get("copy_schedule", True))
    if not station_ids:
        raise HTTPException(400, "escolha ao menos uma estação de destino")
    for sid in station_ids:
        _station_or_404(int(sid))
        if not user_can(user, int(sid), "manage station automation"):
            raise HTTPException(403, "Sem permissão para editar esta estação")
    conn = get_conn()
    members = conn.execute(
        "SELECT pm.media_id, pm.position, m.filename FROM playlist_media pm"
        " JOIN media m ON m.id = pm.media_id"
        " WHERE pm.playlist_id=? ORDER BY pm.position, m.id",
        (playlist_id,)).fetchall()
    sched = conn.execute(
        "SELECT * FROM schedule WHERE playlist_id=?", (playlist_id,)).fetchall()
    cols = [c for c in ("station_id", "name", "type", "weight",
                        "trigger_value", "is_enabled", "include_in_requests",
                        "avoid_duplicates", "play_order", "folder_id",
                        "is_jingle", "play_per_hour_minute", "source",
                        "remote_url", "remote_type", "description",
                        "include_in_on_demand", "keep_queue", "remote_buffer",
                        "backend_options")]
    results = []
    for sid in station_ids:
        if sid == src_pl["station_id"]:
            continue
        st = conn.execute("SELECT id, name FROM stations WHERE id=?",
                          (sid,)).fetchone()
        if not st:
            results.append({"station_id": sid, "status": "estação não encontrada"})
            continue
        exists = conn.execute(
            "SELECT id FROM playlists WHERE station_id=? AND name=?",
            (sid, src_pl["name"])).fetchone()
        if exists:
            results.append({"station_id": sid, "station_name": st["name"],
                            "status": "já existe uma playlist com esse nome",
                            "playlist_id": exists["id"]})
            continue
        values = {c: src_pl[c] for c in cols if c != "station_id"}
        values["station_id"] = sid
        values["folder_id"] = None  # pasta é da estação de origem
        cur = conn.execute(
            "INSERT INTO playlists (" + ",".join(values.keys()) + ")"
            " VALUES (" + ",".join("?" * len(values)) + ")",
            tuple(values.values()))
        new_id = cur.lastrowid
        added, missing = 0, []
        for m in members:
            base = (m["filename"] or "").rsplit("/", 1)[-1]
            target = conn.execute(
                "SELECT id FROM media WHERE station_id=? AND filename=?",
                (sid, m["filename"])).fetchone()
            if not target:
                target = conn.execute(
                    "SELECT id FROM media WHERE station_id=? AND filename LIKE ?",
                    (sid, "%/" + base)).fetchone()
            if not target:
                missing.append(base)
                continue
            conn.execute(
                "INSERT OR IGNORE INTO playlist_media (playlist_id, media_id, position)"
                " VALUES (?,?,?)", (new_id, target["id"], m["position"]))
            added += 1
        if copy_schedule:
            for s in sched:
                scols = [c for c in ("start_time", "end_time", "days",
                                     "start_date", "end_date", "loop_once",
                                     "block_requests", "reset_queue",
                                     "reset_nested")]
                conn.execute(
                    "INSERT INTO schedule (playlist_id, station_id, " +
                    ",".join(scols) + ") VALUES (?," + str(sid) + "," +
                    ",".join("?" * len(scols)) + ")",
                    (new_id, *[s[c] for c in scols]))
        conn.commit()
        results.append({"station_id": sid, "station_name": st["name"],
                        "status": "aplicada", "playlist_id": new_id,
                        "added": added, "missing": missing})
    conn.close()
    return {"results": results}


@router.get("/api/playlists/{playlist_id}/export")
def export_playlist(playlist_id: int, user: dict = Depends(require_station_view)):
    """Exporta a playlist como arquivo M3U (como no AzuraCast)."""
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.* FROM playlist_media pm JOIN media m ON m.id = pm.media_id"
        " WHERE pm.playlist_id=? ORDER BY pm.position, m.title",
        (playlist_id,)).fetchall()
    conn.close()
    lines = ["#EXTM3U"]
    for m in rows:
        label = (m["artist"] + " - " if m["artist"] else "") + (m["title"] or m["filename"])
        lines.append(f"#EXTINF:{int(m['duration'] or 0)},{label}")
        lines.append(m["filename"])
    name = "".join(c if c.isalnum() or c in "._-" else "_" for c in playlist["name"])
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        headers={"Content-Disposition": f'attachment; filename="{name}.m3u"'},
    )


@router.post("/api/stations/{station_id}/playlists/import")
async def import_playlist(station_id: int, file: UploadFile = File(...),
                          name: str = Form(""),
                          mode: str = Form("new"),
                          target_playlist_id: int = Form(0),
                          skip_duplicates: int = Form(1),
                          user: dict = Depends(require_station_edit)):
    """Importa uma playlist M3U/PLS (como no AzuraCast). Opções: criar uma
    playlist nova ou adicionar a uma existente, e pular músicas que já
    estão na playlist de destino."""
    _station_or_404(station_id)
    raw = (await file.read()).decode("utf-8", errors="ignore")
    fname = Path(file.filename or "playlist").name
    entries = []
    if fname.lower().endswith(".pls"):
        for line in raw.splitlines():
            line = line.strip()
            if line.lower().startswith("file"):
                _, _, value = line.partition("=")
                value = value.strip()
                if value:
                    entries.append(value)
    else:  # M3U: linhas que não são comentários
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                entries.append(line)
    if not entries:
        raise HTTPException(400, "Nenhuma música encontrada no arquivo")
    conn = get_conn()
    if mode == "existing" and target_playlist_id:
        target = conn.execute(
            "SELECT * FROM playlists WHERE id=? AND station_id=?",
            (target_playlist_id, station_id)).fetchone()
        if not target:
            conn.close()
            raise HTTPException(404, "Playlist de destino não encontrada")
        playlist_id = target_playlist_id
        playlist_name = target["name"]
        existing_ids = {r["media_id"] for r in conn.execute(
            "SELECT media_id FROM playlist_media WHERE playlist_id=?",
            (playlist_id,)).fetchall()} if skip_duplicates else set()
        pos0 = conn.execute(
            "SELECT COALESCE(MAX(position), -1) m FROM playlist_media"
            " WHERE playlist_id=?", (playlist_id,)).fetchone()["m"] + 1
    else:
        playlist_name = (name or Path(fname).stem).strip()
        cur = conn.execute(
            "INSERT INTO playlists (station_id, name, type, weight, is_enabled,"
            " include_in_requests) VALUES (?,?,?,?,?,?)",
            (station_id, playlist_name, "default", 3, 1, 1),
        )
        playlist_id = cur.lastrowid
        existing_ids = set()
        pos0 = 0
    media_rows = conn.execute(
        "SELECT id, filename FROM media WHERE station_id=?", (station_id,)).fetchall()
    by_name = {r["filename"].lower(): r["id"] for r in media_rows}
    added, skipped = 0, 0
    for pos, entry in enumerate(entries):
        base = Path(entry.replace("\\", "/")).name.lower()
        media_id = by_name.get(base)
        if not media_id or media_id in existing_ids:
            skipped += 1
            continue
        conn.execute(
            "INSERT OR IGNORE INTO playlist_media (playlist_id, media_id, position)"
            " VALUES (?,?,?)", (playlist_id, media_id, pos0 + pos),
        )
        added += 1
    conn.commit()
    row = conn.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()
    conn.close()
    return {"playlist": dict(row), "added": added, "skipped": skipped}


# ---------- Playlist extras: membros (fonte "playlists"), fila inteira, ordem de grupos ----------

@router.get("/api/playlists/{playlist_id}/members")
def list_playlist_members(playlist_id: int,
                          user: dict = Depends(require_station_view)):
    _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    rows = conn.execute(
        "SELECT pm.member_playlist_id AS id, p.name, pm.weight"
        " FROM playlist_members pm JOIN playlists p"
        " ON p.id = pm.member_playlist_id WHERE pm.playlist_id=?"
        " ORDER BY pm.weight DESC, p.name",
        (playlist_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/playlists/{playlist_id}/members")
def add_playlist_member(playlist_id: int, payload: dict,
                        user: dict = Depends(require_station_edit)):
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    member_id = payload.get("member_playlist_id")
    member = _row_or_404("playlists", member_id, "Playlist")
    if member["station_id"] != playlist["station_id"]:
        raise HTTPException(400, "A playlist membro é de outra estação")
    if member_id == playlist_id:
        raise HTTPException(400, "Uma playlist não pode ser membro dela mesma")
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO playlist_members"
        " (playlist_id, member_playlist_id, weight) VALUES (?,?,?)",
        (playlist_id, member_id, payload.get("weight", 3)))
    conn.commit()
    conn.close()
    return {"status": "added"}


@router.delete("/api/playlists/{playlist_id}/members/{member_id}")
def remove_playlist_member(playlist_id: int, member_id: int,
                           user: dict = Depends(require_station_edit)):
    conn = get_conn()
    conn.execute(
        "DELETE FROM playlist_members WHERE playlist_id=? AND member_playlist_id=?",
        (playlist_id, member_id))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/playlists/{playlist_id}/queue")
def queue_whole_playlist(playlist_id: int,
                         user: dict = Depends(require_station_edit)):
    """Enfileira a playlist inteira para tocar a seguir (QueueModal)."""
    from autodj import enqueue_media
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.* FROM playlist_media pm JOIN media m ON m.id = pm.media_id"
        " WHERE pm.playlist_id=? ORDER BY pm.position, m.id",
        (playlist_id,)).fetchall()
    conn.close()
    if not rows:
        raise HTTPException(400, "A playlist não tem músicas")
    count = 0
    for r in rows:
        enqueue_media(playlist["station_id"], dict(r), playlist_id=playlist_id)
        count += 1
    return {"status": "queued", "count": count}


@router.post("/api/stations/{station_id}/playlist-groups/reorder")
def reorder_playlist_groups(station_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    """Reordena os grupos de playlists (lista de ids na ordem desejada)."""
    _station_or_404(station_id)
    order = payload.get("order") or []
    conn = get_conn()
    for pos, gid in enumerate(order):
        conn.execute(
            "UPDATE playlist_groups SET position=? WHERE id=? AND station_id=?",
            (pos, gid, station_id))
    conn.commit()
    conn.close()
    return {"status": "reordered"}


@router.post("/api/playlists/{playlist_id}/media/{media_id}/move")
def move_playlist_media(playlist_id: int, media_id: int, payload: dict,
                        user: dict = Depends(require_station_edit)):
    """Move a música para cima/baixo na ordem da playlist."""
    direction = payload.get("direction")
    if direction not in ("up", "down"):
        raise HTTPException(400, "direction deve ser 'up' ou 'down'")
    conn = get_conn()
    rows = conn.execute(
        "SELECT media_id, position FROM playlist_media WHERE playlist_id=?"
        " ORDER BY position, media_id", (playlist_id,)).fetchall()
    ids = [r["media_id"] for r in rows]
    if media_id not in ids:
        conn.close()
        raise HTTPException(404, "Música não está na playlist")
    i = ids.index(media_id)
    j = i - 1 if direction == "up" else i + 1
    if j < 0 or j >= len(ids):
        conn.close()
        return {"status": "noop"}
    pos_i = rows[i]["position"]
    pos_j = rows[j]["position"]
    conn.execute(
        "UPDATE playlist_media SET position=? WHERE playlist_id=? AND media_id=?",
        (pos_j, playlist_id, media_id),
    )
    conn.execute(
        "UPDATE playlist_media SET position=? WHERE playlist_id=? AND media_id=?",
        (pos_i, playlist_id, ids[j]),
    )
    conn.commit()
    conn.close()
    return {"status": "moved"}


@router.post("/api/playlists/{playlist_id}/empty")
def empty_playlist(playlist_id: int, user: dict = Depends(require_station_edit)):
    """Remove todas as músicas da playlist (Esvaziar)."""
    _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    conn.execute("DELETE FROM playlist_media WHERE playlist_id=?", (playlist_id,))
    conn.commit()
    conn.close()
    return {"status": "emptied"}


@router.post("/api/playlists/{playlist_id}/reshuffle")
def reshuffle_playlist(playlist_id: int, user: dict = Depends(require_station_edit)):
    """Embaralha a ordem das músicas da playlist."""
    _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    rows = conn.execute(
        "SELECT media_id FROM playlist_media WHERE playlist_id=?",
        (playlist_id,)).fetchall()
    ids = [r["media_id"] for r in rows]
    random.shuffle(ids)
    for pos, media_id in enumerate(ids):
        conn.execute(
            "UPDATE playlist_media SET position=? WHERE playlist_id=? AND media_id=?",
            (pos, playlist_id, media_id),
        )
    conn.commit()
    conn.close()
    return {"status": "reshuffled", "count": len(ids)}


# ---------- Fase 4: Pastas e grupos de playlists, mídia não processável, AutoDJ ----------

@router.get("/api/stations/{station_id}/playlist-folders")
def list_playlist_folders(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM playlist_folders WHERE station_id=? ORDER BY name",
        (station_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/stations/{station_id}/playlist-folders")
def create_playlist_folder(station_id: int, payload: dict,
                           user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name é obrigatório")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO playlist_folders (station_id, name) VALUES (?,?)",
        (station_id, name))
    conn.commit()
    row = conn.execute("SELECT * FROM playlist_folders WHERE id=?",
                       (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/playlist-folders/{folder_id}")
def delete_playlist_folder(folder_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("playlist_folders", folder_id, "Pasta")
    conn = get_conn()
    conn.execute("UPDATE playlists SET folder_id=NULL WHERE folder_id=?", (folder_id,))
    conn.execute("DELETE FROM playlist_folders WHERE id=?", (folder_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.get("/api/stations/{station_id}/playlist-groups")
def list_playlist_groups(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM playlist_groups WHERE station_id=? ORDER BY name",
        (station_id,)).fetchall()
    groups = []
    for g in rows:
        g = dict(g)
        g["members"] = [dict(m) for m in conn.execute(
            "SELECT p.id, p.name, gm.weight FROM playlist_group_members gm"
            " JOIN playlists p ON p.id = gm.playlist_id WHERE gm.group_id=?"
            " ORDER BY p.name", (g["id"],)).fetchall()]
        groups.append(g)
    conn.close()
    return groups


@router.post("/api/stations/{station_id}/playlist-groups")
def create_playlist_group(station_id: int, payload: dict,
                          user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name é obrigatório")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO playlist_groups (station_id, name, weight, is_enabled)"
        " VALUES (?,?,?,?)",
        (station_id, name, payload.get("weight", 3), payload.get("is_enabled", 1)))
    conn.commit()
    row = conn.execute("SELECT * FROM playlist_groups WHERE id=?",
                       (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.put("/api/playlist-groups/{group_id}")
def update_playlist_group(group_id: int, payload: dict,
                          user: dict = Depends(require_station_edit)):
    group = _row_or_404("playlist_groups", group_id, "Grupo")
    fields = {k: payload[k] for k in ("name", "weight", "is_enabled") if k in payload}
    if not fields:
        return group
    conn = get_conn()
    conn.execute(
        f"UPDATE playlist_groups SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), group_id))
    conn.commit()
    conn.close()
    return _row_or_404("playlist_groups", group_id, "Grupo")


@router.delete("/api/playlist-groups/{group_id}")
def delete_playlist_group(group_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("playlist_groups", group_id, "Grupo")
    conn = get_conn()
    conn.execute("DELETE FROM playlist_group_members WHERE group_id=?", (group_id,))
    conn.execute("DELETE FROM playlist_groups WHERE id=?", (group_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/playlist-groups/{group_id}/members")
def add_group_member(group_id: int, payload: dict,
                     user: dict = Depends(require_station_edit)):
    group = _row_or_404("playlist_groups", group_id, "Grupo")
    playlist_id = payload.get("playlist_id")
    _row_in_station_or_404("playlists", playlist_id,
                           group["station_id"], "Playlist")
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO playlist_group_members (group_id, playlist_id, weight)"
        " VALUES (?,?,?)",
        (group_id, playlist_id, payload.get("weight", 3)))
    conn.commit()
    conn.close()
    return {"status": "added"}


@router.delete("/api/playlist-groups/{group_id}/members/{playlist_id}")
def remove_group_member(group_id: int, playlist_id: int,
                        user: dict = Depends(require_station_edit)):
    conn = get_conn()
    conn.execute(
        "DELETE FROM playlist_group_members WHERE group_id=? AND playlist_id=?",
        (group_id, playlist_id))
    conn.commit()
    conn.close()
    return {"status": "removed"}


@router.get("/api/stations/{station_id}/unprocessable")
def list_unprocessable(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM unprocessable_media WHERE station_id=? ORDER BY id DESC",
        (station_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.delete("/api/unprocessable/{item_id}")
def delete_unprocessable(item_id: int, user: dict = Depends(require_station_edit)):
    row = _row_or_404("unprocessable_media", item_id, "Mídia não processável")
    conn = get_conn()
    conn.execute("DELETE FROM unprocessable_media WHERE id=?", (item_id,))
    conn.commit()
    conn.close()
    path = Path(row["path"])
    if path.exists():
        path.unlink()
    return {"status": "deleted"}


@router.post("/api/unprocessable/{item_id}/reprocess")
def reprocess_unprocessable(item_id: int, user: dict = Depends(require_station_edit)):
    from autodj import probe_media
    row = _row_or_404("unprocessable_media", item_id, "Mídia não processável")
    path = Path(row["path"])
    if not path.exists():
        raise HTTPException(404, "Arquivo não encontrado no disco")
    meta = probe_media(path)
    if not meta.get("ok"):
        raise HTTPException(422, "O arquivo continua sem poder ser processado")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO media (station_id, path, filename, title, artist, album,"
        " duration, size) VALUES (?,?,?,?,?,?,?,?)",
        (row["station_id"], str(path), row["filename"], meta["title"],
         meta["artist"], meta["album"], meta["duration"], path.stat().st_size))
    conn.execute("DELETE FROM unprocessable_media WHERE id=?", (item_id,))
    conn.commit()
    media_row = conn.execute("SELECT * FROM media WHERE id=?",
                             (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(media_row)


@router.get("/api/stations/{station_id}/autodj")
def get_autodj_config(station_id: int, user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    return {"crossfade": station.get("crossfade") or 0,
            "autodj_duplicate_window":
                station.get("autodj_duplicate_window") or 15,
            "autodj_crossfade_method":
                station.get("autodj_crossfade_method") or "smart",
            "autodj_manual": station.get("autodj_manual") or 0,
            "autodj_queue_size": station.get("autodj_queue_size") or 5,
            "autodj_avoid_artist_duplicates":
                station.get("autodj_avoid_artist_duplicates") or 0,
            "autodj_config": station.get("autodj_config") or "",
            "enable_auto_cue": station.get("enable_auto_cue") or 0,
            "enable_replaygain_metadata":
                station.get("enable_replaygain_metadata") or 0,
            "audio_processing_method":
                station.get("audio_processing_method") or "",
            "crossfade_smart_high":
                station.get("crossfade_smart_high")
                if station.get("crossfade_smart_high") is not None else -15,
            "crossfade_smart_medium":
                station.get("crossfade_smart_medium")
                if station.get("crossfade_smart_medium") is not None else -32,
            "crossfade_smart_margin":
                station.get("crossfade_smart_margin")
                if station.get("crossfade_smart_margin") is not None else 8}


@router.put("/api/stations/{station_id}/autodj")
def update_autodj_config(station_id: int, payload: dict,
                         user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    # 0 é valor válido (janela 0 = repetir à vontade, limiar 0 dB) — não
    # usar `or <padrão>`, que transforma 0 no padrão.
    def _num(key, default):
        v = payload.get(key)
        return default if v is None or v == "" else v
    crossfade = float(_num("crossfade", 0))
    if crossfade < 0 or crossfade > 15:
        raise HTTPException(400, "Crossfade deve ser entre 0 e 15 segundos")
    window = int(_num("autodj_duplicate_window", 15))
    if window < 0 or window > 100:
        raise HTTPException(400, "Janela de repetição deve ser entre 0 e 100 músicas")
    method = str(payload.get("autodj_crossfade_method", "smart") or "smart")
    if method not in ("smart", "normal"):
        raise HTTPException(400, "Método de crossfade inválido")
    manual = 1 if payload.get("autodj_manual") else 0
    queue_size = int(_num("autodj_queue_size", 5))
    if queue_size < 1 or queue_size > 20:
        raise HTTPException(400, "Tamanho da fila deve ser entre 1 e 20")
    avoid_artist = 1 if payload.get("autodj_avoid_artist_duplicates") else 0
    cfg = str(payload.get("autodj_config", "") or "")
    auto_cue = 1 if payload.get("enable_auto_cue") else 0
    rg = 1 if payload.get("enable_replaygain_metadata") else 0
    apm = str(payload.get("audio_processing_method", "") or "")
    if apm not in ("", "loudnorm"):
        raise HTTPException(400, "Método de processamento de áudio inválido")
    smart_high = float(_num("crossfade_smart_high", -15))
    smart_medium = float(_num("crossfade_smart_medium", -32))
    smart_margin = float(_num("crossfade_smart_margin", 8))
    conn = get_conn()
    conn.execute(
        "UPDATE stations SET crossfade=?, autodj_duplicate_window=?,"
        " autodj_crossfade_method=?, autodj_manual=?, autodj_queue_size=?,"
        " autodj_avoid_artist_duplicates=?, autodj_config=?,"
        " enable_auto_cue=?, enable_replaygain_metadata=?,"
        " audio_processing_method=?, crossfade_smart_high=?,"
        " crossfade_smart_medium=?, crossfade_smart_margin=? WHERE id=?",
        (crossfade, window, method, manual, queue_size, avoid_artist, cfg,
         auto_cue, rg, apm, smart_high, smart_medium, smart_margin,
         station_id))
    conn.commit()
    conn.close()
    return {"crossfade": crossfade, "autodj_duplicate_window": window,
            "autodj_crossfade_method": method, "autodj_manual": manual,
            "autodj_queue_size": queue_size,
            "autodj_avoid_artist_duplicates": avoid_artist,
            "autodj_config": cfg, "enable_auto_cue": auto_cue,
            "enable_replaygain_metadata": rg,
            "audio_processing_method": apm,
            "crossfade_smart_high": smart_high,
            "crossfade_smart_medium": smart_medium,
            "crossfade_smart_margin": smart_margin}


@router.get("/api/playlists/{playlist_id}/media")
def playlist_media(playlist_id: int, user: dict = Depends(require_station_view)):
    _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.* FROM media m JOIN playlist_media pm ON pm.media_id = m.id"
        " WHERE pm.playlist_id=? ORDER BY pm.position, m.title",
        (playlist_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/playlists/{playlist_id}/media")
def add_playlist_media(playlist_id: int, payload: dict,
                       user: dict = Depends(require_station_edit)):
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    media_id = payload.get("media_id")
    _row_in_station_or_404("media", media_id,
                           playlist["station_id"], "Mídia")
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO playlist_media (playlist_id, media_id) VALUES (?,?)",
        (playlist_id, media_id),
    )
    conn.commit()
    conn.close()
    return {"status": "added"}


@router.delete("/api/playlists/{playlist_id}/media/{media_id}")
def remove_playlist_media(playlist_id: int, media_id: int,
                          user: dict = Depends(require_station_edit)):
    conn = get_conn()
    conn.execute(
        "DELETE FROM playlist_media WHERE playlist_id=? AND media_id=?",
        (playlist_id, media_id),
    )
    conn.commit()
    conn.close()
    return {"status": "removed"}


# ---------- Agendamento ----------

@router.get("/api/playlists/{playlist_id}/schedule")
def list_schedule(playlist_id: int, user: dict = Depends(require_station_view)):
    _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM schedule WHERE playlist_id=? ORDER BY start_time",
        (playlist_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/playlists/{playlist_id}/schedule")
def create_schedule(playlist_id: int, payload: dict,
                    user: dict = Depends(require_station_edit)):
    playlist = _row_or_404("playlists", playlist_id, "Playlist")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO schedule (playlist_id, station_id, start_time, end_time, days,"
        " start_date, end_date, loop_once, block_requests, reset_queue,"
        " reset_nested) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (playlist_id, playlist["station_id"], payload.get("start_time", "00:00"),
         payload.get("end_time", "23:59"), _normalize_days(payload.get("days")),
         payload.get("start_date", ""), payload.get("end_date", ""),
         payload.get("loop_once", 0), payload.get("block_requests", 0),
         payload.get("reset_queue", 0), payload.get("reset_nested", 0)),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM schedule WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/schedule/{schedule_id}")
def delete_schedule(schedule_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("schedule", schedule_id, "Agendamento")
    conn = get_conn()
    conn.execute("DELETE FROM schedule WHERE id=?", (schedule_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


# ---------- Fila (Upcoming Song Queue) ----------

@router.get("/api/stations/{station_id}/queue")
def list_queue(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    # A fila mostra as próximas músicas do AutoDJ — garante que ela
    # esteja preenchida antes de ler.
    try:
        ensure_queue(station_id)
    except Exception:
        pass
    conn = get_conn()
    rows = conn.execute(
        "SELECT q.*, p.name AS playlist_name FROM station_queue q"
        " LEFT JOIN playlists p ON p.id = q.playlist_id"
        " WHERE q.station_id=? AND q.is_played=0"
        " ORDER BY q.position, q.timestamp_cued, q.id",
        (station_id,),
    ).fetchall()
    np = conn.execute(
        "SELECT started_at, duration FROM now_playing WHERE station_id=?",
        (station_id,)).fetchone()
    conn.close()
    # Tempo previsto de cada item: o que falta da música atual + a duração
    # acumulada dos itens anteriores da fila.
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    remaining = 0.0
    if np and np["started_at"]:
        try:
            started = datetime.fromisoformat(str(np["started_at"]).replace("Z", "+00:00"))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            remaining = max(0.0, (np["duration"] or 0) - (now - started).total_seconds())
        except Exception:
            remaining = 0.0
    out = []
    acc = remaining
    for r in rows:
        d = dict(r)
        d["is_request"] = bool(d.get("request_id"))
        d["expected_in_seconds"] = round(acc)
        d["expected_at"] = (now + timedelta(seconds=acc)).isoformat()
        acc += float(d.get("duration") or 0)
        out.append(d)
    return out


@router.post("/api/stations/{station_id}/queue")
def add_queue_item(station_id: int, payload: dict,
                   user: dict = Depends(require_station_live)):
    _station_or_404(station_id)
    media_id = payload.get("media_id")
    custom_uri = (payload.get("custom_uri") or "").strip()
    if media_id:
        conn = get_conn()
        media = conn.execute(
            "SELECT * FROM media WHERE id=? AND station_id=?",
            (media_id, station_id),
        ).fetchone()
        conn.close()
        if not media:
            raise HTTPException(404, "Mídia não encontrada")
        if payload.get("playlist_id"):
            _row_in_station_or_404("playlists", payload["playlist_id"],
                                   station_id, "Playlist")
        queue_id = enqueue_media(station_id, dict(media),
                                 playlist_id=payload.get("playlist_id"))
    elif custom_uri:
        conn = get_conn()
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) m FROM station_queue"
            " WHERE station_id=? AND is_played=0",
            (station_id,),
        ).fetchone()["m"] + 1
        cur = conn.execute(
            "INSERT INTO station_queue (station_id, custom_uri, title, position)"
            " VALUES (?,?,?,?)",
            (station_id, custom_uri, custom_uri, pos),
        )
        conn.commit()
        queue_id = cur.lastrowid
        conn.close()
    else:
        raise HTTPException(400, "media_id ou custom_uri é obrigatório")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM station_queue WHERE id=?", (queue_id,)
    ).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/queue/{queue_id}")
def delete_queue_item(queue_id: int, user: dict = Depends(require_station_edit)):
    item = _row_or_404("station_queue", queue_id, "Item da fila")
    if item["sent_to_autodj"]:
        raise HTTPException(400, "Item já enviado ao AutoDJ e não pode ser excluído")
    conn = get_conn()
    conn.execute("DELETE FROM station_queue WHERE id=?", (queue_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/stations/{station_id}/queue/clear")
def clear_queue(station_id: int, user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM station_queue WHERE station_id=? AND is_played=0",
        (station_id,),
    )
    conn.commit()
    conn.close()
    # Não reenche na hora: sem isso o GET da fila (e o poll de now-playing)
    # recriava tudo imediatamente e o "limpar" parecia não funcionar.
    mark_queue_cleared(station_id)
    return {"status": "cleared", "removed": cur.rowcount}


@router.post("/api/stations/{station_id}/queue/reorder")
def reorder_queue(station_id: int, payload: dict,
                  user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    order = payload.get("order") or []
    conn = get_conn()
    for pos, queue_id in enumerate(order):
        conn.execute(
            "UPDATE station_queue SET position=? WHERE id=? AND station_id=?",
            (pos, queue_id, station_id),
        )
    conn.commit()
    conn.close()
    return {"status": "saved"}


# ---------- Pedidos de música (Song Requests) ----------

@router.get("/api/stations/{station_id}/requests")
def list_requests(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT r.*, m.title, m.artist, m.album FROM station_requests r"
        " JOIN media m ON m.id = r.track_id"
        " WHERE r.station_id=?"
        " ORDER BY r.played_at IS NOT NULL, r.timestamp DESC",
        (station_id,),
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["pending"] = d.get("played_at") is None
        out.append(d)
    return out


@router.post("/api/stations/{station_id}/requests/{request_id}/approve")
def approve_request(station_id: int, request_id: int,
                    user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    conn = get_conn()
    req = conn.execute(
        "SELECT * FROM station_requests WHERE id=? AND station_id=?",
        (request_id, station_id),
    ).fetchone()
    if not req or req["played_at"]:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado ou já atendido")
    media = conn.execute(
        "SELECT * FROM media WHERE id=?", (req["track_id"],)
    ).fetchone()
    conn.close()
    if not media:
        raise HTTPException(404, "Música não encontrada")
    queue_id = enqueue_media(station_id, dict(media),
                             request_id=request_id, front=True)
    conn = get_conn()
    conn.execute(
        "UPDATE station_requests SET played_at=datetime('now') WHERE id=?",
        (request_id,),
    )
    conn.commit()
    conn.close()
    return {"status": "approved", "queue_id": queue_id}


@router.post("/api/stations/{station_id}/requests/{request_id}/deny")
def deny_request(station_id: int, request_id: int,
                 user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT id FROM station_requests WHERE id=? AND station_id=?",
        (request_id, station_id),
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    conn.execute("DELETE FROM station_requests WHERE id=?", (request_id,))
    conn.commit()
    conn.close()
    return {"status": "denied"}


@router.get("/api/public/{short}/requests")
def public_requestable(short: str, q: str = ""):
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)
    ).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    if not station["enable_requests"]:
        conn.close()
        raise HTTPException(400, "Pedidos de música desativados nesta estação")
    sql = (
        "SELECT DISTINCT m.id, m.title, m.artist, m.album, m.duration"
        " FROM media m JOIN playlist_media pm ON pm.media_id = m.id"
        " JOIN playlists p ON p.id = pm.playlist_id"
        " WHERE p.station_id=? AND p.is_enabled=1 AND p.include_in_requests=1"
    )
    args = [station["id"]]
    if q:
        like = f"%{q}%"
        sql += " AND (m.title LIKE ? OR m.artist LIKE ? OR m.filename LIKE ?)"
        args += [like, like, like]
    sql += " ORDER BY m.title"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/public/{short}/request")
def submit_public_request(short: str, payload: dict, request: Request):
    _conn = get_conn()
    _st = _conn.execute("SELECT * FROM stations WHERE short_name=?",
                        (short,)).fetchone()
    _conn.close()
    if _st:
        _check_public_api(dict(_st))
    media_id = payload.get("media_id")
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)
    ).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    if not station["enable_requests"]:
        conn.close()
        raise HTTPException(400, "Pedidos de música desativados nesta estação")
    # Um agendamento ativo com "bloquear pedidos" impede pedidos agora.
    # O horário é o do fuso da estação, não o do servidor.
    now = now_local(station["id"])
    # Janela overnight/datas via motor (BETWEEN nunca bloqueava overnight)
    blocked = any(
        _window_start_date(now, r["start_time"], r["end_time"], r["days"],
                           r["start_date"], r["end_date"])
        for r in conn.execute(
            "SELECT s.start_time,s.end_time,s.days,s.start_date,s.end_date"
            " FROM schedule s JOIN playlists p ON p.id=s.playlist_id"
            " WHERE s.station_id=? AND s.block_requests=1 AND p.is_enabled=1",
            (station["id"],)).fetchall())
    if blocked:
        conn.close()
        raise HTTPException(
            400, "Pedidos bloqueados no horário atual da programação")
    media = conn.execute(
        "SELECT * FROM media WHERE id=? AND station_id=?",
        (media_id, station["id"]),
    ).fetchone()
    if not media:
        conn.close()
        raise HTTPException(404, "Música não encontrada")
    requestable = conn.execute(
        "SELECT COUNT(*) c FROM playlist_media pm"
        " JOIN playlists p ON p.id = pm.playlist_id"
        " WHERE pm.media_id=? AND p.station_id=? AND p.is_enabled=1"
        " AND p.include_in_requests=1",
        (media_id, station["id"]),
    ).fetchone()["c"]
    if not requestable:
        conn.close()
        raise HTTPException(400, "Esta música não pode ser pedida")
    pending = conn.execute(
        "SELECT COUNT(*) c FROM station_requests WHERE station_id=? AND track_id=?"
        " AND played_at IS NULL",
        (station["id"], media_id),
    ).fetchone()["c"]
    if pending:
        conn.close()
        raise HTTPException(400, "Esta música já foi pedida e vai tocar em breve")
    threshold = station["request_threshold"]
    threshold = threshold if threshold is not None else 15
    if threshold > 0:
        if media["artist"]:
            recent = conn.execute(
                "SELECT COUNT(*) c FROM play_history h"
                " JOIN media m ON m.id = h.media_id"
                " WHERE h.station_id=? AND h.played_at >= datetime('now', ?)"
                " AND (h.media_id=? OR m.artist=?)",
                (station["id"], f"-{threshold} minutes", media_id, media["artist"]),
            ).fetchone()["c"]
        else:
            recent = conn.execute(
                "SELECT COUNT(*) c FROM play_history h"
                " WHERE h.station_id=? AND h.played_at >= datetime('now', ?)"
                " AND h.media_id=?",
                (station["id"], f"-{threshold} minutes", media_id),
            ).fetchone()["c"]
        if recent:
            conn.close()
            raise HTTPException(
                400,
                "Esta música ou artista tocou recentemente. Aguarde um pouco"
                " antes de pedir novamente")
    ip = _client_ip(request)
    delay = station["request_delay"]
    delay = delay if delay is not None else 5
    min_seconds = max(15, delay * 60)
    last = conn.execute(
        "SELECT timestamp FROM station_requests WHERE ip=? ORDER BY timestamp DESC LIMIT 1",
        (ip,),
    ).fetchone()
    if last:
        elapsed = (datetime.utcnow()
                   - datetime.fromisoformat(last["timestamp"])).total_seconds()
        if elapsed < min_seconds:
            wait = int(min_seconds - elapsed)
            conn.close()
            raise HTTPException(
                400,
                f"Aguarde {wait} segundo(s) antes de pedir outra música")
    cur = conn.execute(
        "INSERT INTO station_requests (station_id, track_id, ip) VALUES (?,?,?)",
        (station["id"], media_id, ip),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM station_requests WHERE id=?", (cur.lastrowid,)
    ).fetchone()
    conn.close()
    return dict(row)


# ---------- Relays remotos (Remote Relays) ----------

REMOTE_TYPES = ("icecast", "shoutcast1", "shoutcast2", "azurarelay")
REMOTE_FIELDS = ("type", "display_name", "url", "mount", "custom_listen_url",
                 "admin_password", "is_visible_on_public_pages", "enable_autodj",
                 "autodj_format", "autodj_bitrate", "source_port", "source_mount",
                 "source_username", "source_password", "is_public")


def _public_remote(row: dict):
    row.pop("admin_password", None)
    row.pop("source_password", None)
    return row


_NP_DISPLAY_CACHE = {}  # stream_url -> (quando, tocando agora)
_NP_DISPLAY_TTL = 60.0


def _remote_now_playing(row: dict):
    """Tocando agora no relay remoto (a música que a outra rádio está
    tocando), ou None. Em paralelo e com cache: uma origem lenta não
    pode travar a página.

    A busca na origem tenta várias fontes em sequência (API, Icecast,
    Shoutcast, ICY) e uma origem morta/lenta custa segundos — sem este
    cache de 60 s, cada abertura do Perfil/Admin pagava o custo de novo
    e a página ficava no "Carregando...". O cache é só da exibição da
    lista: o "No Ar" (poller) tem o cache próprio, curto, e não é
    afetado."""
    try:
        import time
        from remote_meta import fetch_remote_now_playing
        url = (row.get("url") or "").strip()
        if not url:
            return None
        # A URL do relay é o endereço do servidor (ex.: https://radio.com);
        # o stream costuma ser <url><mount> — tenta o stream primeiro.
        mount = (row.get("mount") or "").strip()
        stream_url = url.rstrip("/") + mount if mount else url
        now = time.time()
        hit = _NP_DISPLAY_CACHE.get(stream_url)
        if hit and now - hit[0] < _NP_DISPLAY_TTL:
            return hit[1]
        result = fetch_remote_now_playing(stream_url, timeout=3)
        _NP_DISPLAY_CACHE[stream_url] = (now, result)
        return result
    except Exception:
        return None


def _playlist_relays(conn, station_id=None):
    """Playlists de URL remota como relays.

    O relay de uma rádio vive na playlist (source remote_url), não em
    station_remotes — sem isso, o admin dizia "nenhum relay configurado"
    e a aba Relays Remotos da estação ficava vazia mesmo com o relay
    tocando. O id "playlist-N" e is_playlist avisam o painel que esse
    relay se gerencia em Playlists, não aqui.
    """
    q = ("SELECT p.id, p.station_id, p.name, p.remote_url,"
         " s.name AS station_name, s.short_name"
         " FROM playlists p JOIN stations s ON s.id = p.station_id"
         " WHERE p.source='remote_url' AND p.remote_url<>''")
    args = []
    if station_id is not None:
        q += " AND p.station_id=?"
        args.append(station_id)
    q += " ORDER BY s.name, p.name"
    return [{
        "id": f"playlist-{r['id']}",
        "station_id": r["station_id"],
        "station_name": r["station_name"],
        "short_name": r["short_name"],
        "display_name": r["name"],
        "url": r["remote_url"],
        "type": "playlist",
        "mount": "",
        "is_playlist": True,
        "enable_autodj": False,
        "autodj_format": "mp3",
        "autodj_bitrate": 128,
    } for r in conn.execute(q, args).fetchall()]


@router.get("/api/stations/{station_id}/remotes")
def list_remotes(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, station_id, type, display_name, url, mount, custom_listen_url,"
        " is_visible_on_public_pages, enable_autodj, autodj_format, autodj_bitrate,"
        " source_port, source_mount, source_username, is_public, listeners_unique,"
        " listeners_total, is_editable FROM station_remotes WHERE station_id=?"
        " ORDER BY display_name",
        (station_id,),
    ).fetchall()
    dicts = [dict(r) for r in rows]
    dicts += _playlist_relays(conn, station_id)
    conn.close()
    # Em paralelo: um relay lento não atrasa os outros.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as pool:
        nps = list(pool.map(_remote_now_playing, dicts))
    for d, np_ in zip(dicts, nps):
        d["now_playing"] = np_
    return dicts


@router.post("/api/stations/{station_id}/remotes")
def create_remote(station_id: int, payload: dict,
                  user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    if (payload.get("type") or "icecast") not in REMOTE_TYPES:
        raise HTTPException(400, "type inválido")
    if not (payload.get("url") or "").strip():
        raise HTTPException(400, "url é obrigatório")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO station_remotes (station_id, type, display_name, url, mount,"
        " custom_listen_url, admin_password, is_visible_on_public_pages,"
        " enable_autodj, autodj_format, autodj_bitrate, source_port, source_mount,"
        " source_username, source_password, is_public)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (station_id, payload.get("type", "icecast"),
         payload.get("display_name", ""), payload.get("url", ""),
         payload.get("mount", ""), payload.get("custom_listen_url", ""),
         payload.get("admin_password", ""),
         payload.get("is_visible_on_public_pages", 1),
         payload.get("enable_autodj", 0), payload.get("autodj_format", "mp3"),
         payload.get("autodj_bitrate", 128), payload.get("source_port"),
         payload.get("source_mount", ""), payload.get("source_username", ""),
         payload.get("source_password", ""), payload.get("is_public", 0)),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM station_remotes WHERE id=?", (cur.lastrowid,)
    ).fetchone()
    conn.close()
    return _public_remote(dict(row))


@router.put("/api/remotes/{remote_id}")
def update_remote(remote_id: int, payload: dict,
                  user: dict = Depends(require_station_edit)):
    remote = _row_or_404("station_remotes", remote_id, "Relay remoto")
    fields = {k: payload[k] for k in REMOTE_FIELDS if k in payload}
    # Senha vazia mantém o valor atual.
    for pw in ("admin_password", "source_password"):
        if not fields.get(pw):
            fields.pop(pw, None)
    if "type" in fields and fields["type"] not in REMOTE_TYPES:
        raise HTTPException(400, "type inválido")
    if not fields:
        return _public_remote(remote)
    conn = get_conn()
    conn.execute(
        f"UPDATE station_remotes SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), remote_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM station_remotes WHERE id=?", (remote_id,)
    ).fetchone()
    conn.close()
    return _public_remote(dict(row))


@router.delete("/api/remotes/{remote_id}")
def delete_remote(remote_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("station_remotes", remote_id, "Relay remoto")
    conn = get_conn()
    conn.execute("DELETE FROM station_remotes WHERE id=?", (remote_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


# ---------- Arquivo de fallback (Custom Fallback File) ----------

FALLBACK_EXTS = {".mp3", ".m4a", ".ogg", ".flac", ".wav", ".aac", ".opus"}


def _fallback_file(station: dict):
    path = station.get("fallback_path") or ""
    return Path(path) if path else None


@router.get("/api/stations/{station_id}/fallback")
def get_fallback(station_id: int, user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    path = _fallback_file(station)
    if not path or not path.exists():
        return {"url": None, "filename": None}
    return {"url": f"/api/stations/{station_id}/fallback/file",
            "filename": path.name}


@router.get("/api/stations/{station_id}/fallback/file")
def download_fallback(station_id: int,
                      user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    path = _fallback_file(station)
    if not path or not path.exists():
        raise HTTPException(404, "Arquivo de fallback não encontrado")
    return FileResponse(path, media_type="audio/mpeg", filename=path.name)


@router.post("/api/stations/{station_id}/fallback")
async def upload_fallback(station_id: int, file: UploadFile = File(...),
                          user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    filename = Path(file.filename or "fallback.mp3").name
    ext = Path(filename).suffix.lower()
    if ext not in FALLBACK_EXTS:
        raise HTTPException(400, "Envie um arquivo de áudio (MP3, OGG, FLAC...)")
    dest = media_dir(station["short_name"]) / ("fallback" + ext)
    old = _fallback_file(station)
    # Temporário + validação (extensão/tamanho/cota/áudio) antes de
    # apagar/substituir o fallback atual: inválido não derruba o atual.
    tmp = upload_tmp_path(dest)
    try:
        await _stream_upload_to_tmp(file, tmp, 100 * 1024 * 1024)
        finalize_audio_upload(station, dest, tmp,
                              media_dir(station["short_name"]),
                              max_bytes=100 * 1024 * 1024,
                              keep_unprocessable=False)
    except UploadRejected as exc:
        raise HTTPException(exc.status, exc.message)
    if old and old.exists() and old != dest:
        old.unlink()
    conn = get_conn()
    conn.execute("UPDATE stations SET fallback_path=? WHERE id=?",
                 (str(dest), station_id))
    conn.commit()
    conn.close()
    return {"url": f"/api/stations/{station_id}/fallback/file",
            "filename": dest.name}


@router.delete("/api/stations/{station_id}/fallback")
def delete_fallback(station_id: int, user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    old = _fallback_file(station)
    if old and old.exists():
        old.unlink()
    conn = get_conn()
    conn.execute("UPDATE stations SET fallback_path='' WHERE id=?", (station_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


# ---------- DJs ao vivo (streamers) ----------

def _normalize_reactivate_at(value) -> str:
    """reactivate_at do DJ: ISO válido ou '' (null/"" limpa)."""
    if value is None or value == "":
        return ""
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(400, "reactivate_at inválido (use data/hora ISO)")
    return dt.isoformat()


@router.get("/api/stations/{station_id}/streamers")
def list_streamers(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, station_id, username, display_name, is_enabled,"
        " enforce_schedule, comments, art_path, reactivate_at FROM streamers"
        " WHERE station_id=? ORDER BY username",
        (station_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/stations/{station_id}/streamers")
def create_streamer(station_id: int, payload: dict,
                    user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not username or not password:
        raise HTTPException(400, "username e password são obrigatórios")
    conn = get_conn()
    # Usuário único na estação (o PUT oficial já conferia, o POST não):
    # dois DJs com o mesmo usuário e o login pegava o primeiro.
    dup = conn.execute(
        "SELECT id FROM streamers WHERE station_id=? AND username=?",
        (station_id, username)).fetchone()
    if dup:
        conn.close()
        raise HTTPException(400, "Já existe um DJ com esse usuário")
    cur = conn.execute(
        "INSERT INTO streamers (station_id, username, password_hash, display_name,"
        " is_enabled, enforce_schedule, comments, reactivate_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (station_id, username, hash_password(password),
         payload.get("display_name", username), payload.get("is_enabled", 1),
         payload.get("enforce_schedule", 0), payload.get("comments", ""),
         _normalize_reactivate_at(payload.get("reactivate_at"))),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, station_id, username, display_name, is_enabled,"
        " enforce_schedule, comments, art_path, reactivate_at"
        " FROM streamers WHERE id=?",
        (cur.lastrowid,)
    ).fetchone()
    conn.close()
    # A senha só é devolvida uma vez, na criação (como as chaves de API).
    return {**dict(row), "password": password}


@router.put("/api/streamers/{streamer_id}")
def update_streamer(streamer_id: int, payload: dict,
                    user: dict = Depends(require_station_edit)):
    _row_or_404("streamers", streamer_id, "DJ")
    fields = {k: payload[k] for k in
              ("display_name", "comments", "is_enabled",
               "enforce_schedule") if k in payload}
    if "reactivate_at" in payload:
        fields["reactivate_at"] = _normalize_reactivate_at(
            payload.get("reactivate_at"))
    if not fields:
        row = _row_or_404("streamers", streamer_id, "DJ")
        row.pop("password_hash", None)
        return row
    conn = get_conn()
    conn.execute(
        f"UPDATE streamers SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), streamer_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM streamers WHERE id=?", (streamer_id,)).fetchone()
    conn.close()
    out = dict(row)
    out.pop("password_hash", None)
    return out


@router.post("/api/streamers/{streamer_id}/art")
async def upload_streamer_art(streamer_id: int, file: UploadFile = File(...),
                              user: dict = Depends(require_station_edit)):
    """Foto do DJ (mostrada na página pública enquanto ele está ao vivo)."""
    row = _row_or_404("streamers", streamer_id, "DJ")
    ext = (Path(file.filename or "").suffix or "").lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(400, "Envie uma imagem PNG, JPG, WEBP ou GIF")
    conn = get_conn()
    station = conn.execute("SELECT short_name FROM stations WHERE id=?",
                           (row["station_id"],)).fetchone()
    conn.close()
    data = await file.read()
    _check_image(data)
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
    conn.execute("UPDATE streamers SET art_path=? WHERE id=?",
                 (str(dest.relative_to(DATA_DIR)), streamer_id))
    conn.commit()
    conn.close()
    return {"art_url": f"/api/public/{station['short_name']}"
                     f"/streamer-art/{streamer_id}"}


@router.get("/api/public/{short}/streamer-art/{streamer_id}")
def public_streamer_art(short: str, streamer_id: int):
    conn = get_conn()
    station = conn.execute(
        "SELECT id FROM stations WHERE short_name=?", (short,)).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    row = conn.execute(
        "SELECT art_path FROM streamers WHERE id=? AND station_id=?",
        (streamer_id, station["id"])).fetchone()
    conn.close()
    if not row or not row["art_path"]:
        raise HTTPException(404, "Sem foto")
    path = (DATA_DIR / row["art_path"]).resolve()
    if DATA_DIR.resolve() not in path.parents:
        raise HTTPException(404, "Sem foto")
    if not path.exists():
        raise HTTPException(404, "Arquivo não encontrado")
    return FileResponse(path)


@router.post("/api/streamers/{streamer_id}/reset-password")
def reset_streamer_password(streamer_id: int, payload: dict = None,
                            user: dict = Depends(require_station_edit)):
    """Gera (ou define) uma nova senha para o streamer e a devolve uma vez."""
    _row_or_404("streamers", streamer_id, "DJ")
    password = ((payload or {}).get("password") or "").strip() \
        or secrets.token_urlsafe(9)
    conn = get_conn()
    conn.execute("UPDATE streamers SET password_hash=? WHERE id=?",
                 (hash_password(password), streamer_id))
    conn.commit()
    conn.close()
    return {"password": password}


@router.get("/api/streamers/{streamer_id}/schedule")
def list_streamer_schedule(streamer_id: int,
                           user: dict = Depends(require_station_view)):
    """Agenda do DJ: janelas (dia da semana, início, fim). 0=domingo."""
    _row_or_404("streamers", streamer_id, "DJ")
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM streamer_schedule WHERE streamer_id=?"
        " ORDER BY day_of_week, start_time", (streamer_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/streamers/{streamer_id}/schedule")
def add_streamer_schedule(streamer_id: int, payload: dict,
                          user: dict = Depends(require_station_edit)):
    _row_or_404("streamers", streamer_id, "DJ")
    dow = int(payload.get("day_of_week", 0))
    start = (payload.get("start_time") or "00:00").strip()
    end = (payload.get("end_time") or "23:59").strip()
    if dow < 0 or dow > 6 or not start or not end:
        raise HTTPException(400, "Dia (0-6), início e fim são obrigatórios")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO streamer_schedule (streamer_id, day_of_week, start_time,"
        " end_time) VALUES (?,?,?,?)", (streamer_id, dow, start, end))
    conn.commit()
    row = conn.execute("SELECT * FROM streamer_schedule WHERE id=?",
                       (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.put("/api/streamers/{streamer_id}/enforce-schedule")
def set_streamer_enforce(streamer_id: int, payload: dict,
                         user: dict = Depends(require_station_edit)):
    """Liga/desliga o cumprimento da agenda do DJ."""
    _row_or_404("streamers", streamer_id, "DJ")
    conn = get_conn()
    conn.execute("UPDATE streamers SET enforce_schedule=? WHERE id=?",
                 (1 if payload.get("enforce") else 0, streamer_id))
    conn.commit()
    conn.close()
    return {"status": "saved"}


@router.delete("/api/streamers/schedule/{schedule_id}")
def delete_streamer_schedule(schedule_id: int,
                             user: dict = Depends(require_station_edit)):
    _row_or_404("streamer_schedule", schedule_id, "Janela")
    conn = get_conn()
    conn.execute("DELETE FROM streamer_schedule WHERE id=?", (schedule_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.delete("/api/streamers/{streamer_id}")
def delete_streamer(streamer_id: int, user: dict = Depends(require_station_edit)):
    row = _row_or_404("streamers", streamer_id, "DJ")
    conn = get_conn()
    # Agenda, transmissões/gravações e tokens do DJ saem junto (antes
    # ficavam órfãos; a agenda órfã ainda contava se um DJ novo
    # reusasse o id).
    recs = [r[0] for r in conn.execute(
        "SELECT recording_path FROM streamer_broadcasts"
        " WHERE streamer_id=? AND recording_path<>''", (streamer_id,))]
    conn.execute("DELETE FROM streamer_schedule WHERE streamer_id=?",
                 (streamer_id,))
    conn.execute("DELETE FROM streamer_broadcasts WHERE streamer_id=?",
                 (streamer_id,))
    conn.execute(
        "DELETE FROM dj_tokens WHERE station_id=? AND streamer_username=?",
        (row["station_id"], row.get("username") or ""))
    conn.execute("DELETE FROM streamers WHERE id=?", (streamer_id,))
    conn.commit()
    conn.close()
    try:
        st0 = _station_or_404(row["station_id"])
        base = DATA_DIR / "stations" / st0["short_name"]
        for rel in recs:
            pth = (base / rel).resolve()
            if DATA_DIR.resolve() in pth.parents and pth.is_file():
                pth.unlink(missing_ok=True)
        art = (row.get("art_path") or "").strip()
        if art:
            pth = (DATA_DIR / art).resolve()
            if DATA_DIR.resolve() in pth.parents and pth.is_file():
                pth.unlink(missing_ok=True)
    except Exception:
        pass
    return {"status": "deleted"}


# ---------- Usuários SFTP ----------

@router.get("/api/stations/{station_id}/sftp")
def list_sftp_users(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, station_id, username, created_at FROM sftp_users"
        " WHERE station_id=? ORDER BY username",
        (station_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _ensure_sftp_public_keys(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sftp_users)")}
    if "public_keys" not in cols:
        conn.execute(
            "ALTER TABLE sftp_users ADD COLUMN public_keys TEXT DEFAULT ''")
        conn.commit()


@router.post("/api/stations/{station_id}/sftp")
def create_sftp_user(station_id: int, payload: dict,
                     user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not username or not password:
        raise HTTPException(400, "username e password são obrigatórios")
    conn = get_conn()
    # Nome único no sistema todo (como no AzuraCast): o login SFTP é só
    # o usuário, sem estação — dois iguais e o servidor não saberia de
    # qual estação é a pasta.
    _ensure_sftp_public_keys(conn)
    dup = conn.execute(
        "SELECT id FROM sftp_users WHERE lower(username)=lower(?)",
        (username,)).fetchone()
    if dup:
        conn.close()
        raise HTTPException(400, "já existe um usuário SFTP com esse nome")
    public_keys = (payload.get("publicKeys")
                   or payload.get("public_keys") or "")
    cur = conn.execute(
        "INSERT INTO sftp_users (station_id, username, password_hash,"
        " public_keys) VALUES (?,?,?,?)",
        (station_id, username, hash_password(password),
         str(public_keys).strip()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, station_id, username, public_keys, created_at"
        " FROM sftp_users WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    log_audit(user, "create", "SftpUser", username,
              {"station_id": station_id})
    return dict(row)


def update_sftp_user(sftp_id: int, payload: dict,
                     user: dict = Depends(require_station_edit)):
    """Edita usuário SFTP: username, senha (vazia = mantém) e
    chaves públicas SSH."""
    existing = _row_or_404("sftp_users", sftp_id, "Usuário SFTP")
    payload = payload or {}
    username = (payload.get("username") or existing["username"]).strip()
    if not username:
        raise HTTPException(400, "username é obrigatório")
    conn = get_conn()
    _ensure_sftp_public_keys(conn)
    dup = conn.execute(
        "SELECT id FROM sftp_users WHERE lower(username)=lower(?)"
        " AND id<>?", (username, sftp_id)).fetchone()
    if dup:
        conn.close()
        raise HTTPException(400, "já existe um usuário SFTP com esse nome")
    password = payload.get("password") or ""
    public_keys = payload.get("publicKeys", payload.get("public_keys"))
    if password:
        conn.execute(
            "UPDATE sftp_users SET username=?, password_hash=? WHERE id=?",
            (username, hash_password(password), sftp_id))
    else:
        conn.execute("UPDATE sftp_users SET username=? WHERE id=?",
                     (username, sftp_id))
    if public_keys is not None:
        conn.execute("UPDATE sftp_users SET public_keys=? WHERE id=?",
                     (str(public_keys).strip(), sftp_id))
    conn.commit()
    row = conn.execute(
        "SELECT id, station_id, username, public_keys, created_at"
        " FROM sftp_users WHERE id=?", (sftp_id,)).fetchone()
    conn.close()
    log_audit(user, "update", "SftpUser", username,
              {"station_id": existing.get("station_id"),
               "password_changed": bool(password)})
    return dict(row)


@router.get("/api/admin/sftp-status")
def sftp_status(user: dict = Depends(require_admin)):
    """Status do servidor SFTP real (porta 2022, igual ao AzuraCast)."""
    from sftp_server import status
    return status()


_server_info_cache = {"at": 0.0, "public_ip": None}


def _machine_ips():
    """IPs da máquina (rede local + interface de saída)."""
    import socket
    ips = []
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip not in ips:
            ips.append(ip)
    except Exception:
        pass
    return ips


def _refresh_public_ip(timeout: int = 3):
    """Confere o IP público (ipify) e guarda no cache. Devolve o IP.

    Em segundo plano não trava a página; no cartão de conexão o
    O projeto quer verificar sempre, então lá a chamada é síncrona.
    """
    import time
    import urllib.request
    ip = None
    try:
        req = urllib.request.Request(
            "https://api.ipify.org",
            headers={"User-Agent": "TrocoRadios/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ip = resp.read().decode("utf-8", "ignore").strip() or None
            _server_info_cache["public_ip"] = ip
    except Exception:
        pass
    _server_info_cache["at"] = time.time()
    return ip


@router.get("/api/admin/server-info")
def server_info(request: Request, user: dict = Depends(require_admin)):
    """Endereços do servidor para conectar SFTP e encoder.

    O URL do painel nem sempre aponta para a VPS (túnel que mudou,
    domínio que ainda não aponta): o painel mostra também o IP da
    máquina, que é o endereço direto. O IP público é conferido no
    máximo a cada 10 minutos, em segundo plano — a primeira chamada
    depois de reiniciar pode vir sem ele (o painel mostra o IP local
    nesse caso) e a seguinte já traz o público.
    """
    import threading
    import time
    now = time.time()
    if now - _server_info_cache["at"] > 600:
        _server_info_cache["at"] = now
        threading.Thread(target=_refresh_public_ip, daemon=True).start()
    from sftp_server import status as _sftp_status
    srv = request.scope.get("server") or (None, None)
    return {"panel_url": str(request.base_url).rstrip("/"),
            "panel_host": request.url.hostname,
            "direct_port": srv[1] or 8000,
            "ips": _machine_ips(),
            "public_ip": _server_info_cache["public_ip"],
            "sftp_port": _sftp_status()["port"]}


@router.delete("/api/sftp/{sftp_id}")
def delete_sftp_user(sftp_id: int, user: dict = Depends(require_station_edit)):
    row = _row_or_404("sftp_users", sftp_id, "Usuário SFTP")
    conn = get_conn()
    conn.execute("DELETE FROM sftp_users WHERE id=?", (sftp_id,))
    conn.commit()
    conn.close()
    log_audit(user, "delete", "SftpUser", row.get("username"),
              {"station_id": row.get("station_id")})
    return {"status": "deleted"}


# ---------- Mount points ----------

@router.get("/api/stations/{station_id}/mounts")
def list_mounts(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM mount_points WHERE station_id=? ORDER BY is_default DESC",
        (station_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _validate_mount_bitrate(payload):
    bitrate = int(payload.get("bitrate", 128) or 128)
    if bitrate < 8 or bitrate > 512:
        raise HTTPException(400, "Bitrate deve ser entre 8 e 512 kbps")


def _validate_mount_payload(payload, station_id, exclude_id=None):
    """Nome normalizado/único na estação, formato válido e relay só
    http/https (file:// no relay leria arquivo do servidor)."""
    name = _normalize_mount_name(payload.get("name") or "/radio.mp3")
    if not re.fullmatch(r"/[A-Za-z0-9._\-/]+", name) or ".." in name:
        raise HTTPException(400, "Nome de mount inválido")
    fmt = str(payload.get("format") or "mp3").strip().lower()
    if fmt not in _MOUNT_FORMATS:
        raise HTTPException(400, "formato inválido (mp3, aac, ogg ou opus)")
    relay = str(payload.get("relay_url") or "").strip()
    if relay and not relay.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "relay_url precisa ser http:// ou https://")
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, name FROM mount_points WHERE station_id=?",
        (station_id,)).fetchall()
    conn.close()
    for row in rows:
        if row["id"] != exclude_id and \
                _normalize_mount_name(row["name"]) == name:
            raise HTTPException(
                400, "já existe um ponto de montagem com esse nome")
    return name, fmt, relay


@router.post("/api/stations/{station_id}/mounts")
def create_mount(station_id: int, payload: dict,
                 user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    _validate_mount_bitrate(payload)
    mount_name, mount_fmt, relay_url = _validate_mount_payload(
        payload, station_id)
    max_br = station.get("max_bitrate") or 0
    if max_br > 0 and int(payload.get("bitrate", 128) or 128) > max_br:
        raise HTTPException(400, f"bitrate acima do máximo da estação ({max_br} kbps)")
    max_mt = station.get("max_mounts") or 0
    conn = get_conn()
    if max_mt > 0:
        n = conn.execute("SELECT COUNT(*) FROM mount_points WHERE station_id=?",
                         (station_id,)).fetchone()[0]
        if n >= max_mt:
            conn.close()
            raise HTTPException(400, f"limite de pontos de montagem atingido ({max_mt})")
    if payload.get("is_default"):
        conn.execute(
            "UPDATE mount_points SET is_default=0 WHERE station_id=?",
            (station_id,))
    cur = conn.execute(
        "INSERT INTO mount_points (station_id, name, format, bitrate, is_default,"
        " is_enabled, display_name, is_public, relay_url, fallback_mount,"
        " intro_path, custom_listen_url, max_listener_duration, enable_autodj,"
        " is_visible_on_public_pages, authhash, frontend_config)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (station_id, mount_name,
         mount_fmt, payload.get("bitrate", 128),
         payload.get("is_default", 0), payload.get("is_enabled", 1),
         payload.get("display_name", ""), payload.get("is_public", 0),
         relay_url, payload.get("fallback_mount", ""),
         payload.get("intro_path", ""), payload.get("custom_listen_url", ""),
         int(payload.get("max_listener_duration", 0) or 0),
         payload.get("enable_autodj", 1),
         1 if payload.get("is_visible_on_public_pages",
                          payload.get("is_public", 1)) else 0,
         payload.get("authhash", "") or "",
         payload.get("frontend_config", "") or ""),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM mount_points WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    # O ponto de montagem define o formato/bitrate do stream de
    # verdade: reinicia o broadcaster para o novo mount valer.
    if station.get("is_enabled"):
        try:
            from broadcast import restart_broadcaster
            restart_broadcaster(station_id, station["short_name"])
        except Exception:
            pass
    _clear_np_cache()
    return dict(row)


@router.put("/api/mounts/{mount_id}")
def update_mount(mount_id: int, payload: dict,
                 user: dict = Depends(require_station_edit)):
    row = _row_or_404("mount_points", mount_id, "Mount point")
    if "bitrate" in payload:
        _validate_mount_bitrate(payload)
        st = _station_or_404(row["station_id"])
        max_br = st.get("max_bitrate") or 0
        if max_br > 0 and int(payload["bitrate"] or 128) > max_br:
            raise HTTPException(400, f"bitrate acima do máximo da estação ({max_br} kbps)")
    fields = {k: payload[k] for k in
              ("name", "display_name", "format", "bitrate", "is_default",
               "is_enabled", "is_public", "relay_url", "fallback_mount",
               "intro_path", "custom_listen_url", "max_listener_duration",
               "enable_autodj", "is_visible_on_public_pages",
               "authhash", "frontend_config")
              if k in payload}
    for _b in ("is_public", "is_visible_on_public_pages", "is_default",
               "is_enabled", "enable_autodj"):
        if _b in fields:
            fields[_b] = 1 if fields[_b] else 0
    if not fields:
        return dict(row)
    merged = dict(row)
    merged.update(fields)
    fields["name"], fields["format"], fields["relay_url"] = \
        _validate_mount_payload(merged, row["station_id"],
                                exclude_id=mount_id)
    conn = get_conn()
    if fields.get("is_default"):
        conn.execute(
            "UPDATE mount_points SET is_default=0 WHERE station_id=?",
            (row["station_id"],))
    conn.execute(
        f"UPDATE mount_points SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), mount_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM mount_points WHERE id=?", (mount_id,)).fetchone()
    conn.close()
    # O ponto de montagem define o formato/bitrate do stream de
    # verdade: reinicia o broadcaster para a mudança valer.
    st = _station_or_404(row["station_id"])
    if st.get("is_enabled"):
        try:
            from broadcast import restart_broadcaster
            restart_broadcaster(row["station_id"], st["short_name"])
        except Exception:
            pass
    _clear_np_cache()
    return dict(row)


@router.delete("/api/mounts/{mount_id}")
def delete_mount(mount_id: int, user: dict = Depends(require_station_edit)):
    row = _row_or_404("mount_points", mount_id, "Mount point")
    conn = get_conn()
    conn.execute("DELETE FROM mount_points WHERE id=?", (mount_id,))
    conn.commit()
    conn.close()
    # Arquivo de intro sai junto (antes ficava órfão no disco).
    try:
        _st0 = _station_or_404(row["station_id"])
        _intro = (row.get("intro_path") or "").strip()
        if _intro:
            _p = Path(_intro)
            if not _p.is_absolute():
                _p = DATA_DIR / "stations" / _st0["short_name"] / _p
            _p = _p.resolve()
            if DATA_DIR.resolve() in _p.parents and _p.is_file():
                _p.unlink(missing_ok=True)
    except Exception:
        pass
    # O ponto de montagem define o formato/bitrate do stream de
    # verdade: reinicia o broadcaster para a mudança valer.
    st = _station_or_404(row["station_id"])
    if st.get("is_enabled"):
        try:
            from broadcast import restart_broadcaster
            restart_broadcaster(row["station_id"], st["short_name"])
        except Exception:
            pass
    _clear_np_cache()
    return {"status": "deleted"}


# ---------- Webhooks ----------

@router.get("/api/stations/{station_id}/webhooks")
def list_webhooks(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM webhooks WHERE station_id=? ORDER BY name", (station_id,)
    ).fetchall()
    conn.close()
    out = [dict(r) for r in rows]
    # URL/config carregam segredo (token do Discord/Telegram etc.):
    # quem só visualiza a estação vê nome/tipo, não o destino — igual
    # à camada oficial (antes esta lista entregava tudo ao viewer).
    if not user_can(user, station_id, "manage station web hooks"):
        for row in out:
            row["url"] = None
            row["config"] = "{}"
    return out


def _normalize_webhook_payload(payload: dict) -> dict:
    """Triggers/tipo/throttle válidos na gravação (valor inválido antes
    gravava calado e o webhook nunca disparava, ou throttle texto
    derrubava com 500 no int())."""
    from webhooks import TRIGGERS, TYPES, parse_triggers
    out = dict(payload)
    if "triggers" in out:
        triggers = [t for t in parse_triggers(out.get("triggers"))
                    if t in TRIGGERS]
        out["triggers"] = json.dumps(triggers)
    if out.get("type") and out["type"] not in TYPES:
        raise HTTPException(400, "Tipo de webhook inválido")
    if "throttle_seconds" in out:
        try:
            out["throttle_seconds"] = max(
                0, int(out.get("throttle_seconds") or 0))
        except (TypeError, ValueError):
            raise HTTPException(400, "throttle_seconds inválido")
    if "is_enabled" in out:
        out["is_enabled"] = 1 if out["is_enabled"] else 0
    return out


@router.post("/api/stations/{station_id}/webhooks")
def create_webhook(station_id: int, payload: dict,
                   user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    payload = _normalize_webhook_payload(payload)
    conn = get_conn()
    cfg = payload.get("config") or {}
    cur = conn.execute(
        "INSERT INTO webhooks (station_id, name, type, url, triggers,"
        " is_enabled, config, throttle_seconds)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (station_id, payload.get("name", "Webhook"), payload.get("type", "generic"),
         payload.get("url", ""), payload.get("triggers", "song_changed"),
         payload.get("is_enabled", 1),
         json.dumps(cfg) if isinstance(cfg, dict) else str(cfg),
         int(payload.get("throttle_seconds", 0) or 0)),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM webhooks WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.put("/api/webhooks/{webhook_id}")
def update_webhook(webhook_id: int, payload: dict,
                   user: dict = Depends(require_station_edit)):
    _row_or_404("webhooks", webhook_id, "Webhook")
    payload = _normalize_webhook_payload(payload)
    fields = {k: payload[k] for k in
              ("name", "type", "url", "triggers", "is_enabled",
               "throttle_seconds") if k in payload}
    if "config" in payload:
        cfg = payload["config"]
        fields["config"] = (json.dumps(cfg) if isinstance(cfg, dict)
                            else str(cfg))
    if not fields:
        return _row_or_404("webhooks", webhook_id, "Webhook")
    conn = get_conn()
    conn.execute(
        f"UPDATE webhooks SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), webhook_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM webhooks WHERE id=?", (webhook_id,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/webhooks/{webhook_id}")
def delete_webhook(webhook_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("webhooks", webhook_id, "Webhook")
    conn = get_conn()
    conn.execute("DELETE FROM webhooks WHERE id=?", (webhook_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.post("/api/webhooks/{webhook_id}/test")
def test_webhook(webhook_id: int, user: dict = Depends(require_station_edit)):
    from webhooks import test
    hook = _row_or_404("webhooks", webhook_id, "Webhook")
    result = test(hook)
    if isinstance(result, dict):
        ok = bool(result.get("ok", result.get("success")))
        info = result.get("error") or result.get("message") or ""
    else:
        ok, info = result
    return {"success": bool(ok), "ok": bool(ok), "message": info,
            "error": "" if ok else info}


# ---------- Relatórios / ouvintes ----------

@router.get("/api/stations/{station_id}/schedule")
def station_schedule(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT s.*, p.name AS playlist_name FROM schedule s"
        " JOIN playlists p ON p.id = s.playlist_id"
        " WHERE s.station_id=? ORDER BY s.start_time",
        (station_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.get("/api/stations/{station_id}/listeners")
def station_listeners(station_id: int, limit: int = 50, q: str = "",
                      country: str = "", min_duration: int = 0,
                      max_duration: int = 0,
                      user: dict = Depends(require_station_view)):
    """Ouvintes com filtros (busca, país, duração) e duração calculada.
    O IP é guardado como hash (privacidade); a coluna mostra o início dele."""
    _station_or_404(station_id)
    conn = get_conn()
    where = ["station_id=?"]
    params = [station_id]
    if q:
        where.append("(ip_hash LIKE ? OR user_agent LIKE ? OR stream LIKE ?)")
        params += ["%" + q + "%"] * 3
    if country:
        where.append("country_code=?")
        params.append(country.upper())
    dur = ("CAST(strftime('%s', COALESCE(disconnected_at, datetime('now')))"
           " - strftime('%s', connected_at) AS INTEGER)")
    if min_duration:
        where.append(f"{dur}>=?")
        params.append(min_duration * 60)
    if max_duration:
        where.append(f"{dur}<=?")
        params.append(max_duration * 60)
    rows = conn.execute(
        "SELECT *, " + dur + " AS duration_seconds FROM listeners WHERE "
        + " AND ".join(where) +
        " ORDER BY connected_at DESC LIMIT ?",
        (*params, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.get("/api/stations/{station_id}/history")
def station_history(station_id: int, limit: int = 20, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT h.played_at, h.playlist_id,"
        " COALESCE(m.title, h.title) AS title,"
        " COALESCE(m.artist, h.artist) AS artist, m.duration,"
        " COALESCE(p.is_jingle, 0) AS is_jingle"
        " FROM play_history h LEFT JOIN media m ON m.id = h.media_id"
        " LEFT JOIN playlists p ON p.id = h.playlist_id"
        " WHERE h.station_id=? ORDER BY h.played_at DESC, h.id DESC LIMIT ?",
        (station_id, limit + 1),
    ).fetchall()
    conn.close()
    data = [dict(r) for r in rows]
    # Duração efetiva: a da mídia local quando existe; para relay (sem
    # mídia) é o tempo até a próxima música começar. A mais recente ainda
    # está tocando — duração desconhecida ("—", não 0:00).
    for i, r in enumerate(data):
        if not r.get("duration"):
            if i == 0:
                r["duration"] = None
            else:
                try:
                    gap = (parse_utc(data[i - 1]["played_at"])
                           - parse_utc(r["played_at"])).total_seconds()
                except Exception:
                    gap = 0
                r["duration"] = int(gap) if gap and gap > 0 else None
        # A origem às vezes manda "Artista - Música" só no título (ou com
        # o número da faixa na frente, "17 - Artista - Música"): separa.
        if not (r.get("artist") or "").strip() and (r.get("title") or ""):
            from remote_meta import split_artist_title
            a, t = split_artist_title(r["title"])
            if a:
                r["artist"], r["title"] = a, t
    # Vinheta não é música: some da exibição (continua no banco, porque
    # o agendamento de vinhetas conta as execuções no histórico).
    data = [r for r in data if not r.get("is_jingle")]
    for r in data:
        r.pop("is_jingle", None)
    return data[:limit]


@router.get("/api/stations/{station_id}/reports/soundexchange")
def soundexchange_report(station_id: int, days: int = 30, format: str = "", user: dict = Depends(require_station_view)):
    """Relatório de royalties SoundExchange: músicas tocadas no período,
    com artista, álbum, duração e nº de execuções (CSV para download)."""
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.title, m.artist, m.album, m.duration, COUNT(*) AS plays,"
        " MIN(h.played_at) AS first_played, MAX(h.played_at) AS last_played"
        " FROM play_history h LEFT JOIN media m ON m.id = h.media_id"
        " WHERE h.station_id=? AND h.played_at >= datetime('now', '-' || ? || ' days')"
        " GROUP BY m.title, m.artist, m.album, m.duration"
        " ORDER BY plays DESC, m.title",
        (station_id, days)).fetchall()
    conn.close()
    data = [dict(r) for r in rows]
    if format == "csv":
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Título", "Artista", "Álbum", "Duração (s)", "Execuções",
                    "Primeira execução", "Última execução"])
        for r in data:
            w.writerow([r["title"] or "", r["artist"] or "", r["album"] or "",
                        r["duration"] or 0, r["plays"], r["first_played"],
                        r["last_played"]])
        return Response(content=buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition":
                                 "attachment; filename=soundexchange.csv"})
    return data


@router.get("/api/stations/{station_id}/stats")
def station_stats(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    now = _live_listener_count(station_id)
    # "Hoje" é no fuso da estação: compara a data convertida (UTC -> fuso
    # da estação) em Python; date('now') no SQLite é UTC e errava de
    # madrugada (a virada do dia em Brasília é 03:00 UTC).
    today_local = now_local(station_id).date().isoformat()

    def _is_today(value):
        local = to_station_tz(value, station_id)
        return local is not None and local.date().isoformat() == today_local

    _conn_today = conn.execute(
        "SELECT ip_hash, connected_at FROM listeners WHERE station_id=?"
        " AND connected_at > datetime('now', '-2 days')",
        (station_id,)).fetchall()
    unique = len({r["ip_hash"] for r in _conn_today
                  if _is_today(r["connected_at"])})
    _plays_today = conn.execute(
        "SELECT played_at FROM play_history WHERE station_id=?"
        " AND played_at > datetime('now', '-2 days')",
        (station_id,)).fetchall()
    plays = sum(1 for r in _plays_today if _is_today(r["played_at"]))
    top = conn.execute(
        "SELECT m.title, m.artist, COUNT(*) c FROM play_history h"
        " JOIN media m ON m.id = h.media_id WHERE h.station_id=?"
        " AND h.played_at > datetime('now', '-30 days')"
        " GROUP BY h.media_id ORDER BY c DESC LIMIT 10",
        (station_id,)).fetchall()
    # Horas no fuso da estação: o SQLite não conhece fuso, então agrupa
    # em Python depois de converter cada conexão (UTC -> fuso da estação).
    _hourly_rows = conn.execute(
        "SELECT connected_at FROM listeners WHERE station_id=?"
        " AND connected_at > datetime('now', '-24 hours')",
        (station_id,)).fetchall()
    from collections import Counter as _HourCounter
    _hourly = _HourCounter()
    for _r in _hourly_rows:
        _local = to_station_tz(_r["connected_at"], station_id)
        if _local:
            _hourly[_local.strftime("%Y-%m-%d %H:00")] += 1
    hourly = [{"h": h, "c": _hourly[h]} for h in sorted(_hourly)]
    rows = conn.execute(
        "SELECT user_agent, country_code, country_name FROM listeners"
        " WHERE station_id=? AND connected_at > datetime('now', '-30 days')",
        (station_id,)).fetchall()
    from collections import Counter
    browsers = Counter()
    devices = Counter()
    oss = Counter()
    countries = Counter()
    for r in rows:
        p = parse_user_agent(r["user_agent"])
        browsers[p["browser"]] += 1
        devices[p["device"]] += 1
        oss[p["os"]] += 1
        countries[r["country_name"] or "Desconhecido"] += 1
    avg = conn.execute(
        "SELECT AVG((julianday(disconnected_at) - julianday(connected_at)) * 1440) m"
        " FROM listeners WHERE station_id=? AND disconnected_at IS NOT NULL"
        " AND connected_at > datetime('now', '-30 days')",
        (station_id,)).fetchone()["m"]
    conn.close()
    return {"listeners_now": now, "unique_today": unique, "plays_today": plays,
            "top_songs": [dict(r) for r in top],
            "hourly": [dict(r) for r in hourly],
            "browsers": browsers.most_common(10),
            "devices": devices.most_common(10),
            "oses": oss.most_common(10),
            "countries": countries.most_common(10),
            "avg_listen_minutes": round(avg or 0, 1)}


@router.post("/api/stations/{station_id}/listeners")
def listener_connect(station_id: int, payload: dict, user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO listeners (station_id, ip_hash, user_agent) VALUES (?,?,?)",
        (station_id, payload.get("ip_hash", ""), payload.get("user_agent", "")),
    )
    conn.commit()
    conn.close()
    return {"listener_id": cur.lastrowid}


@router.delete("/api/listeners/{listener_id}")
def listener_disconnect(listener_id: int, user: dict = Depends(require_station_edit)):
    _row_or_404("listeners", listener_id, "Ouvinte")
    conn = get_conn()
    conn.execute(
        "UPDATE listeners SET disconnected_at=datetime('now'), kicked=1"
        " WHERE id=?",
        (listener_id,),
    )
    conn.commit()
    conn.close()
    return {"status": "disconnected"}


# ---------- Página pública ----------

def _check_public_api(station):
    """enable_public_api (config da estação): sem ele, a API pública
    (tocando agora, histórico, pedidos, sob demanda) devolve 403."""
    if not station.get("enable_public_api", 1):
        raise HTTPException(403, "API pública desativada para esta estação")


@router.get("/api/public/{short}")
def public_station(short: str):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    full_station = dict(row)
    # Whitelist pública: nada de banned_ips/caminhos/dj_port/
    # station_config nem config interna — só o que a página mostra.
    station = {k: full_station.get(k) for k in (
        "id", "name", "short_name", "description", "genre", "site_url",
        "timezone", "is_enabled", "enable_requests", "enable_public_pages",
        "enable_on_demand", "enable_on_demand_download", "hls_enabled",
        "hls_show_in_player", "hls_is_default", "branding_offline_text",
        "branding_background_url", "branding_default_album_art_url",
        "branding_public_custom_css", "branding_public_custom_js",
        "live_broadcast_text", "logo_url") if k in full_station}
    station["logo_url"] = _station_logo_url(full_station)
    if not station.get("enable_public_pages", 1):
        conn.close()
        raise HTTPException(404, "Página pública desativada para esta estação")
    _check_public_api(full_station)
    now = get_now_playing(station["id"])
    _with_relay_info(station["id"], now)
    history = station_history(station["id"], limit=10)
    sched = conn.execute(
        "SELECT s.start_time, s.end_time, s.days, p.name AS playlist_name"
        " FROM schedule s JOIN playlists p ON p.id = s.playlist_id"
        " WHERE s.station_id=? ORDER BY s.start_time",
        (station["id"],)).fetchall()
    podcasts = conn.execute(
        "SELECT p.id, p.title, p.description, p.link, p.language, p.author,"
        " p.explicit, p.category,"
        " (SELECT COUNT(*) FROM podcast_episodes"
        " WHERE podcast_id=p.id AND publish_at<=datetime('now')) AS episodes"
        " FROM podcasts p WHERE p.station_id=? AND p.is_enabled=1 ORDER BY p.title",
        (station["id"],)).fetchall()
    listeners = conn.execute(
        "SELECT COUNT(*) c FROM listeners WHERE station_id=?"
        " AND disconnected_at IS NULL", (station["id"],)).fetchone()["c"]
    live_art = None
    if (now or {}).get("title") == "Ao vivo":
        art_row = conn.execute(
            "SELECT id, art_path FROM streamers WHERE station_id=?"
            " AND art_path<>'' AND (display_name=? OR username=?) LIMIT 1",
            (station["id"], now.get("artist", ""), now.get("artist", ""))
        ).fetchone()
        if art_row:
            live_art = (f"/api/public/{short}/streamer-art/"
                        f"{art_row['id']}")
    mounts = conn.execute(
        "SELECT name, format, bitrate, is_default, custom_listen_url"
        " FROM mount_points"
        " WHERE station_id=? AND is_enabled=1"
        " AND COALESCE(is_visible_on_public_pages, is_public)=1"
        " ORDER BY is_default DESC, name",
        (station["id"],)).fetchall()
    default_mount = conn.execute(
        "SELECT name, custom_listen_url FROM mount_points"
        " WHERE station_id=? AND is_enabled=1"
        " ORDER BY is_default DESC, id ASC LIMIT 1",
        (station["id"],)).fetchone()
    conn.close()
    # listen_url oficial /listen/<apelido>/<mount padrão>; stream_url
    # acompanha (antes /stream/<apelido>).
    if default_mount and (default_mount["custom_listen_url"] or "").strip():
        listen_url = default_mount["custom_listen_url"].strip()
    elif default_mount:
        listen_url = (f"/listen/{short}"
                      f"{_normalize_mount_name(default_mount['name'])}")
    else:
        listen_url = f"/listen/{short}/radio.aac"
    hls_on = bool(station.get("hls_enabled"))
    show_hls = bool(hls_on and station.get("hls_show_in_player", 1))
    return {"station": station, "now_playing": now, "history": history,
            "stream_url": listen_url,
            "listen_url": listen_url,
            "playlist_pls_url": f"/public/{short}/playlist.pls",
            "playlist_m3u_url": f"/public/{short}/playlist.m3u",
            "mounts": [dict(m) for m in mounts],
            "hls_enabled": hls_on,
            "hls_show_in_player": show_hls,
            "showHls": show_hls,
            "hls_is_default": bool(station.get("hls_is_default")),
            "logo_url": station.get("logo_url"),
            "enable_requests": bool(station.get("enable_requests")),
            "enable_on_demand": bool(station.get("enable_on_demand", 1)),
            "enable_on_demand_download": bool(
                station.get("enable_on_demand_download", 1)),
            "live_streamer_art": live_art,
            "schedule": [dict(s) for s in sched],
            "podcasts": [dict(p) for p in podcasts],
            "listeners": listeners}


# ---------- Administração: backup, usuários, papéis, configurações ----------

@router.post("/api/admin/backup")
def make_backup(payload: dict = None,
                user: dict = Depends(require_admin)):
    """Backup manual: respeita storage_location/path/exclude_media do
    modal oficial e o formato configurado (backup_format)."""
    payload = payload or {}
    from backup import record_backup_result
    try:
        path = export_backup(
            exclude_media=(payload.get("exclude_media")
                           if "exclude_media" in payload else None),
            storage_location=payload.get("storage_location"),
            filename=payload.get("path") or None)
    except ValueError as exc:
        record_backup_result(f"Backup manual falhou: {exc}")
        raise HTTPException(400, str(exc))
    record_backup_result(
        f"Backup manual concluído: {path.name} "
        f"({path.stat().st_size} bytes)")
    return {"success": True, "file": path.name,
            "size": path.stat().st_size,
            "logUrl": "/api/admin/backups/last-log"}


@router.get("/api/admin/backups")
def backups(user: dict = Depends(require_admin)):
    return list_backups()


@router.get("/api/admin/backups/last-log")
def backup_last_log(user: dict = Depends(require_admin)):
    """Log do último backup (backup_last_output) p/ o modal oficial."""
    return PlainTextResponse(
        str(get_settings().get("backup_last_output")
            or "Nenhum backup executado ainda."))


@router.get("/api/admin/backups/{name}")
def download_backup(name: str, user: dict = Depends(require_admin)):
    """Baixa um backup individual (pasta padrão ou local configurado)."""
    from backup import find_backup
    path = find_backup(name)
    if path is None:
        raise HTTPException(404, "Backup não encontrado")
    return FileResponse(path, filename=path.name)


@router.delete("/api/admin/backups/{name}")
def delete_backup(name: str, user: dict = Depends(require_admin)):
    from backup import find_backup
    path = find_backup(name)
    if path is None:
        raise HTTPException(404, "Backup não encontrado")
    path.unlink()
    return {"status": "deleted"}


@router.post("/api/admin/restore")
async def restore_backup(file: UploadFile = File(...),
                         user: dict = Depends(require_admin)):
    import tarfile
    import zipfile
    tmp = Path("/tmp") / f"restore_{file.filename}"
    tmp.write_bytes(await file.read())
    try:
        summary = import_backup(tmp)
    except (ValueError, zipfile.BadZipFile, tarfile.TarError) as e:  # noqa
        raise HTTPException(400, f"Backup inválido: {e}")
    finally:
        tmp.unlink(missing_ok=True)
    return summary


@router.get("/api/admin/users")
def list_users(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, email, name, role_id, is_admin FROM users ORDER BY email"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/admin/users")
def create_user(payload: dict, user: dict = Depends(require_admin)):
    email = (payload.get("email") or "").strip()
    # O formulário oficial manda `new_password` (e `roles`); aceitar
    # também `password` (chamadas diretas à API).
    password = payload.get("password") or payload.get("new_password") or ""
    if not email or not password:
        raise HTTPException(400, "email e password são obrigatórios")
    roles = payload.get("roles") or []
    if isinstance(roles, (int, str)):
        roles = [roles]
    roles = [int(r) for r in roles if str(r).strip() != ""]
    is_admin = 1 if (payload.get("is_admin") or 1 in roles) else 0
    role_id = payload.get("role_id")
    if role_id is None:
        role_id = roles[0] if roles else (1 if is_admin else None)
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, name, role_id, is_admin)"
            " VALUES (?,?,?,?,?)",
            (email, hash_password(password), payload.get("name", ""),
             role_id, is_admin),
        )
        user_id = cur.lastrowid
        for rid in roles:
            conn.execute(
                "INSERT OR IGNORE INTO user_roles (user_id, role_id)"
                " VALUES (?,?)", (user_id, rid))
        conn.commit()
    except Exception:
        conn.close()
        raise HTTPException(400, "e-mail já existe")
    row = conn.execute(
        "SELECT id, email, name, role_id, is_admin FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    conn.close()
    return dict(row)


@router.put("/api/admin/users/{user_id}")
def update_user(user_id: int, payload: dict,
                user: dict = Depends(require_admin)):
    """Edita o usuário e atribui papéis (lista de ids em `roles`)."""
    _row_or_404("users", user_id, "Usuário")
    fields = {k: payload[k] for k in ("name", "role_id", "is_admin")
              if k in payload}
    conn = get_conn()
    if fields:
        conn.execute(
            f"UPDATE users SET {', '.join(k + '=?' for k in fields)}"
            " WHERE id=?", (*fields.values(), user_id))
    if "roles" in payload:
        conn.execute("DELETE FROM user_roles WHERE user_id=?", (user_id,))
        for rid in payload["roles"] or []:
            conn.execute(
                "INSERT OR IGNORE INTO user_roles (user_id, role_id)"
                " VALUES (?,?)", (user_id, rid))
    if payload.get("password") or payload.get("new_password"):
        conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                     (hash_password(payload.get("password")
                                    or payload.get("new_password")), user_id))
    conn.commit()
    row = conn.execute(
        "SELECT id, email, name, role_id, is_admin FROM users WHERE id=?",
        (user_id,)).fetchone()
    roles = conn.execute(
        "SELECT role_id FROM user_roles WHERE user_id=?",
        (user_id,)).fetchall()
    conn.close()
    out = dict(row)
    out["roles"] = [r["role_id"] for r in roles]
    return out


@router.get("/api/admin/users/{user_id}")
def get_user(user_id: int, user: dict = Depends(require_admin)):
    row = _row_or_404("users", user_id, "Usuário")
    conn = get_conn()
    roles = conn.execute(
        "SELECT role_id FROM user_roles WHERE user_id=?",
        (user_id,)).fetchall()
    conn.close()
    out = dict(row)
    out.pop("password_hash", None)
    out.pop("totp_secret", None)
    out["roles"] = [r["role_id"] for r in roles]
    return out


@router.delete("/api/admin/users/{user_id}")
def delete_user(user_id: int, user: dict = Depends(require_admin)):
    conn = get_conn()
    conn.execute("DELETE FROM api_keys WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM user_roles WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.get("/api/admin/roles")
def list_roles(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute("SELECT * FROM roles ORDER BY name").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/admin/roles")
def create_role(payload: dict, user: dict = Depends(require_admin)):
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO roles (name, permissions) VALUES (?,?)",
            (payload.get("name", "Papel"),
             json.dumps(payload.get("permissions", []))),
        )
        conn.commit()
    except Exception:
        # Nome duplicado: fecha a conexão (sem isso, a transação aberta
        # trava o banco por ~1 minuto — ver bug "database is locked").
        conn.close()
        raise HTTPException(400, "já existe uma função com esse nome")
    row = conn.execute("SELECT * FROM roles WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/admin/roles/{role_id}")
def delete_role(role_id: int, user: dict = Depends(require_admin)):
    _row_or_404("roles", role_id, "Papel")
    conn = get_conn()
    conn.execute("DELETE FROM user_roles WHERE role_id=?", (role_id,))
    conn.execute("DELETE FROM role_permissions WHERE role_id=?", (role_id,))
    conn.execute("UPDATE users SET role_id=NULL WHERE role_id=?", (role_id,))
    conn.execute("DELETE FROM roles WHERE id=?", (role_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.get("/api/admin/settings")
def get_settings(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    return {r["key"]: r["value"] for r in rows}


@router.get("/api/branding")
def public_branding():
    """Nome da instância + branding global (login e páginas públicas)."""
    conn = get_conn()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    data = {r["key"]: r["value"] for r in rows}
    return {"site_name": data.get("site_name", "Troço Rádios"),
            "custom_css": data.get("internal_custom_css",
                                   data.get("custom_css", "")),
            "internal_custom_css": data.get("internal_custom_css",
                                            data.get("custom_css", "")),
            "public_custom_css": data.get("public_custom_css", ""),
            "public_custom_js": data.get("public_custom_js", ""),
            "public_theme": data.get("public_theme", "dark"),
            "hide_album_art": setting_bool(data, "hide_album_art", False),
            "hide_product_name": setting_bool(
                data, "hide_product_name", False),
            "homepage_redirect_url": data.get("homepage_redirect_url", ""),
            "default_album_art_url": data.get("default_album_art_url", ""),
            "background_url": ("/api/admin/custom_assets/background/file"
                               if str(data.get(
                                   "admin_custom_background_url")
                                   or "").strip() else ""),
            "browser_icon_url": (
                "/api/admin/custom_assets/browser_icon/file"
                if str(data.get("admin_custom_browser_icon_url")
                       or "").strip() else ""),
            "album_art_url": ("/api/admin/custom_assets/album_art/file"
                              if str(data.get(
                                  "admin_custom_album_art_url")
                                  or "").strip() else "")}


# ---------- Branding da estação ----------

@router.get("/api/stations/{station_id}/branding")
def get_station_branding(station_id: int,
                         user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    return {"offline_text": station.get("branding_offline_text", ""),
            "default_album_art_url": station.get(
                "branding_default_album_art_url", ""),
            "public_custom_css": station.get("branding_public_custom_css", ""),
            "public_custom_js": station.get("branding_public_custom_js", ""),
            "logo_url": station.get("logo_url")}


@router.put("/api/stations/{station_id}/branding")
def update_station_branding(station_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    if not user_can(user, station_id, "manage station profile"):
        raise HTTPException(403, "Sem permissão para editar esta estação")
    # Só o que veio no payload muda (campo ausente não apaga o resto);
    # ""/null presente LIMPA texto/CSS/JS.
    fields = {}
    for key, col in (("offline_text", "branding_offline_text"),
                     ("branding_offline_text", "branding_offline_text"),
                     ("default_album_art_url",
                      "branding_default_album_art_url"),
                     ("branding_default_album_art_url",
                      "branding_default_album_art_url"),
                     ("public_custom_css", "branding_public_custom_css"),
                     ("branding_public_custom_css",
                      "branding_public_custom_css"),
                     ("public_custom_js", "branding_public_custom_js"),
                     ("branding_public_custom_js",
                      "branding_public_custom_js")):
        if key in payload:
            fields[col] = payload[key] or ""
    if not fields:
        return {"status": "saved"}
    conn = get_conn()
    conn.execute(
        "UPDATE stations SET " + ", ".join(f"{k}=?" for k in fields) +
        " WHERE id=?", (*fields.values(), station_id))
    conn.commit()
    conn.close()
    return {"status": "saved"}


@router.post("/api/stations/{station_id}/branding/logo")
async def upload_station_logo(station_id: int, file: UploadFile = File(...),
                              user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    if not user_can(user, station_id, "manage station profile"):
        raise HTTPException(403, "Sem permissão para editar esta estação")
    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ("png", "jpg", "jpeg", "webp", "gif"):
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, WEBP ou GIF)")
    data = await file.read()
    _check_image(data)
    folder = BASE / "data" / "stations" / station["short_name"]
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"logo.{ext}"
    tmp = upload_tmp_path(dest)
    tmp.write_bytes(data)
    tmp.replace(dest)
    for old in folder.glob("logo.*"):
        if old != dest:
            old.unlink(missing_ok=True)
    return {"status": "saved",
            "logo_url": f"/api/stations/{station_id}/logo?v={int(dest.stat().st_mtime)}"}


@router.delete("/api/stations/{station_id}/branding/logo")
def delete_station_logo(station_id: int,
                        user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    if not user_can(user, station_id, "manage station profile"):
        raise HTTPException(403, "Sem permissão para editar esta estação")
    old = _station_logo_path(station)
    if old:
        old.unlink()
    return {"status": "deleted"}


@router.get("/api/stations/{station_id}/logo")
def serve_station_logo(station_id: int):
    station = _station_or_404(station_id)
    path = _station_logo_path(station)
    if not path:
        raise HTTPException(404, "Estação sem logo")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


# ---------- Logs reais da estação + editor de config do AutoDJ ----------

@router.get("/api/stations/{station_id}/logs")
def station_logs(station_id: int, kind: str = "", limit: int = 200,
                 user: dict = Depends(require_station_view)):
    """Eventos reais da estação (música, ao vivo, webhook, sistema)."""
    _station_or_404(station_id)
    conn = get_conn()
    if kind:
        rows = conn.execute(
            "SELECT * FROM station_events WHERE station_id=? AND kind=?"
            " ORDER BY id DESC LIMIT ?",
            (station_id, kind, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM station_events WHERE station_id=?"
            " ORDER BY id DESC LIMIT ?",
            (station_id, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.get("/api/stations/{station_id}/logs/raw")
def station_logs_raw(station_id: int, lines: int = 200,
                     user: dict = Depends(require_station_view)):
    """Últimas linhas do log do servidor que mencionam a estação."""
    from logbuffer import last_log_lines
    station = _station_or_404(station_id)
    short = station["short_name"]
    all_lines = last_log_lines(lines * 4)
    # O filtro testava as chaves do dict e nunca casava (sempre caía no
    # fallback de todas as linhas): filtra pelo texto da mensagem.
    mine = [ln for ln in all_lines
            if short in str(ln.get("message", ""))]
    # Sem linha da estação, lista vazia — o fallback antigo devolvia
    # o log inteiro do servidor (outras rádios) para qualquer viewer.
    lines = mine[-lines:]
    # O buffer guarda objetos {time, level, logger, message}: sem formatar,
    # o painel juntava tudo como "[object Object]" em vez de texto. A
    # mensagem já vem formatada ("INFO uvicorn.error: ..."), então não
    # repetir nível/logger aqui — senão o prefixo duplica na tela.
    return [f"{ln.get('time', '')} {ln.get('message', '')}"
            for ln in lines]


@router.get("/api/stations/{station_id}/autodj-config")
def get_autodj_config(station_id: int,
                      user: dict = Depends(require_station_view)):
    """Configuração avançada do AutoDJ (texto livre, JSON)."""
    station = _station_or_404(station_id)
    return {"config": station.get("autodj_config", ""),
            "crossfade_method": station.get("autodj_crossfade_method",
                                            "smart"),
            "manual": bool(station.get("autodj_manual", 0)),
            "queue_size": station.get("autodj_queue_size", 5),
            "avoid_artist_duplicates": bool(
                station.get("autodj_avoid_artist_duplicates", 0))}


@router.put("/api/stations/{station_id}/autodj-config")
def update_autodj_config(station_id: int, payload: dict,
                         user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    if not user_can(user, station_id, "manage station profile"):
        raise HTTPException(403, "Sem permissão para editar esta estação")
    config = payload.get("config", "")
    if config.strip():
        try:
            parsed = json.loads(config)
            if not isinstance(parsed, dict):
                raise ValueError("o JSON precisa ser um objeto")
        except Exception as e:
            raise HTTPException(400, f"Configuração inválida: {e}")
    conn = get_conn()
    conn.execute(
        "UPDATE stations SET autodj_config=?, autodj_crossfade_method=?,"
        " autodj_manual=?, autodj_queue_size=?,"
        " autodj_avoid_artist_duplicates=? WHERE id=?",
        (config, payload.get("crossfade_method", "smart"),
         1 if payload.get("manual") else 0,
         max(1, min(20, int(payload.get("queue_size", 5) or 5))),
         1 if payload.get("avoid_artist_duplicates") else 0, station_id))
    conn.commit()
    conn.close()
    return {"status": "saved"}


@router.get("/api/admin/geolite")
def geolite_status(user: dict = Depends(require_admin)):
    path = BASE / "data" / "geolite" / "GeoLite2-Country.mmdb"
    return {"installed": path.exists(),
            "size": path.stat().st_size if path.exists() else 0,
            "path": str(path)}


@router.post("/api/admin/geolite")
async def upload_geolite(file: UploadFile = File(...),
                         user: dict = Depends(require_admin)):
    """Envia o banco GeoLite2-Country.mmdb (país dos ouvintes)."""
    if not (file.filename or "").lower().endswith(".mmdb"):
        raise HTTPException(400, "Envie um arquivo .mmdb (GeoLite2-Country)")
    dest_dir = BASE / "data" / "geolite"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "GeoLite2-Country.mmdb"
    dest.write_bytes(await file.read())
    return {"status": "saved", "size": dest.stat().st_size}


@router.get("/api/admin/logs")
def admin_logs(lines: int = 200, user: dict = Depends(require_admin)):
    """Últimas linhas do log do sistema (como a página Logs do AzuraCast)."""
    from logbuffer import last_log_lines
    return last_log_lines(lines)


@router.get("/api/admin/relays")
def admin_relays(user: dict = Depends(require_admin)):
    """Todos os relays/remotos de todas as estações (AzuraRelays)."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT r.*, s.name AS station_name, s.short_name"
        " FROM station_remotes r JOIN stations s ON s.id = r.station_id"
        " ORDER BY s.name, r.display_name").fetchall()
    dicts = [_public_remote(dict(r)) for r in rows]
    dicts += _playlist_relays(conn)
    conn.close()
    # Pings em paralelo com timeout curto: um relay lento não pode travar
    # a página de Administração inteira (o viewAdmin espera esta resposta).
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(
            lambda d: _ping_url(d.get("url") or ""), dicts))
        nps = list(pool.map(_remote_now_playing, dicts))
    for d, (status, ms) in zip(dicts, results):
        d["status"] = status
        d["latency_ms"] = ms
    for d, np_ in zip(dicts, nps):
        d["now_playing"] = np_
    return dicts


_PING_CACHE = {}  # url -> (quando, (status, latência))


def _ping_url(url: str):
    """Verifica se um relay remoto responde (HEAD com timeout curto).

    Com cache de 60 s, igual ao tocando agora: sem ele, cada abertura
    do Admin pagava o HEAD de novo (~1 s por origem lenta) e a página
    ficava no "Carregando..."."""
    import time
    if not url:
        return "sem_url", None
    now = time.time()
    hit = _PING_CACHE.get(url)
    if hit and now - hit[0] < _NP_DISPLAY_TTL:
        return hit[1]
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "TrocoRadios/1.0"})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=3) as resp:
            result = ("online" if resp.status < 400 else "erro",
                      int((time.time() - t0) * 1000))
    except urllib.error.HTTPError as e:
        result = ("online" if e.code < 500 else "erro", None)
    except Exception:
        result = "offline", None
    _PING_CACHE[url] = (now, result)
    return result


def warm_remote_displays():
    """Aquece o cache de exibição dos relays (tocando agora + ping).

    Roda em segundo plano na inicialização: sem isso, a primeira
    abertura do Perfil/Admin depois de reiniciar pagava a busca na
    origem morta/lenta (~2 s) e a página ficava no "Carregando...".
    """
    import time
    time.sleep(3)
    try:
        conn = get_conn()
        rows = conn.execute(
            "SELECT url, mount FROM station_remotes"
            " WHERE url<>''").fetchall()
        urls = [(r["url"], r["mount"] or "") for r in rows]
        urls += [(r[0], "") for r in conn.execute(
            "SELECT remote_url FROM playlists WHERE source='remote_url'"
            " AND remote_url<>''").fetchall()]
        conn.close()
        for url, mount in dict.fromkeys(urls):
            _ping_url(url)
            _remote_now_playing({"url": url, "mount": mount})
    except Exception:
        pass


@router.get("/api/admin/debug")
def admin_debug(user: dict = Depends(require_admin)):
    """Informações do sistema para depuração."""
    import platform
    import shutil
    import sys
    ffmpeg = get_ffmpeg()
    ffprobe = get_ffprobe()
    db_size = 0
    try:
        from database import DB_PATH
        db_size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    except Exception:
        pass
    conn = get_conn()
    counts = {
        "stations": conn.execute("SELECT COUNT(*) c FROM stations").fetchone()["c"],
        "media": conn.execute("SELECT COUNT(*) c FROM media").fetchone()["c"],
        "listeners_now": _live_listener_count(),
    }
    conn.close()
    ffmpeg_version = ""
    if ffmpeg:
        try:
            out = subprocess.run([ffmpeg, "-version"], capture_output=True,
                                 text=True, timeout=5)
            ffmpeg_version = out.stdout.splitlines()[0] if out.stdout else ""
        except Exception:
            pass
    return {
        "version": get_version(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "ffmpeg": ffmpeg or "não encontrado",
        "ffmpeg_version": ffmpeg_version,
        "ffprobe": ffprobe or "não encontrado",
        # Debug do admin: disco livre real do servidor.
        "disk_free_gb": round(shutil.disk_usage(BASE).free / 1e9, 2),
        "db_size_mb": round(db_size / 1e6, 2),
        **counts,
    }


@router.get("/api/admin/updates")
def admin_updates(user: dict = Depends(require_admin)):
    """Verifica se há atualização no GitHub (linkmusic/troco-radios-py)."""
    latest = None
    error = ""
    # "Verificar atualizações" desligado no Admin: não chama o GitHub.
    try:
        _conn = get_conn()
        _row = _conn.execute(
            "SELECT value FROM settings WHERE key='check_for_updates'"
        ).fetchone()
        _conn.close()
        if _row and str(_row[0]).lower() in ("0", "false", "off"):
            return {"version": get_version(), "installed_commit": "",
                    "latest": None,
                    "error": "Verificação de atualizações desativada"
                             " nas configurações.",
                    "hint": "", "current_release": get_version(),
                    "latest_release": None,
                    "needs_release_update": False,
                    "needs_rolling_update": False,
                    "rolling_updates_available": 0,
                    "can_switch_to_stable": True}
    except Exception:
        pass
    channel = str(get_settings().get("release_channel")
                  or "stable").strip().lower()
    if channel not in ("stable", "rolling"):
        channel = "stable"
    try:
        if channel == "stable":
            # Stable: só release publicada (tag), não commit solto.
            req = urllib.request.Request(
                "https://api.github.com/repos/linkmusic/troco-radios-py"
                "/releases/latest",
                headers={"User-Agent": "Troco-Radios"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                rel = json.loads(resp.read().decode("utf-8"))
            tag = str(rel.get("tag_name") or "").strip()
            if tag:
                latest = {"sha": tag, "tag": tag,
                          "message": rel.get("name") or tag,
                          "date": rel.get("published_at") or ""}
        else:
            # Rolling: últimos commits, ignorando os que só atualizam
            # o version.json.
            req = urllib.request.Request(
                "https://api.github.com/repos/linkmusic/troco-radios-py/commits?sha=main&per_page=5",
                headers={"User-Agent": "Troco-Radios"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                commits = json.loads(resp.read().decode("utf-8"))
            for data in commits:
                msg = (data.get("commit", {}).get("message", "") or "")
                if msg.startswith("version.json:"):
                    continue
                latest = {"sha": data.get("sha", ""),
                          "message": msg.splitlines()[0],
                          "date": data.get("commit", {}).get("committer", {})
                          .get("date", "")}
                break
    except Exception as e:
        # Repositório privado: a API do GitHub devolve 404 sem token.
        if "404" in str(e):
            error = ("Sem releases publicadas — verificação automática indisponível;"
                     " atualize com git pull.")
        else:
            error = str(e)
    installed = {"version": get_version(), "commit": ""}
    try:
        vf = Path(__file__).parent.parent / "version.json"
        if vf.exists():
            installed = json.loads(vf.read_text())
    except Exception:
        pass
    installed_commit = installed.get("commit", "")
    # Formato oficial ApiAdminUpdateDetails (a página Vue lê
    # needs_release_update; sem ele, "VERIFICAR ATUALIZAÇÕES" nunca
    # mudava nada). Os campos antigos (version, installed_commit,
    # latest, error, hint) ficam para o painel antigo (app.js).
    if channel == "stable" and latest and latest.get("tag"):
        def _vt(value):
            parts = []
            for piece in str(value).strip().lstrip("vV").split("."):
                digits = "".join(c for c in piece if c.isdigit())
                parts.append(int(digits) if digits else 0)
            return tuple(parts)
        needs_release = _vt(latest["tag"]) > _vt(get_version())
        latest_release = latest["tag"]
    else:
        needs_release = bool(
            latest and latest.get("sha") and installed_commit
            and not latest["sha"].startswith(installed_commit)
            and not installed_commit.startswith(latest["sha"][:7]))
        latest_release = latest.get("sha", "")[:7] if latest else None
    return {"version": get_version(),
            "installed_commit": installed_commit,
            "release_channel": channel,
            "latest": latest, "error": error,
            "hint": "Para atualizar: git pull e reinicie o servidor.",
            "current_release": get_version(),
            "latest_release": latest_release,
            "needs_release_update": needs_release,
            "needs_rolling_update": bool(
                channel == "rolling" and needs_release),
            "rolling_updates_available": (
                1 if channel == "rolling" and needs_release else 0),
            "can_switch_to_stable": channel != "stable"}


@router.put("/api/admin/updates")
def admin_update_web(user: dict = Depends(require_admin)):
    """Atualização via Web (botão da página Atualizações).

    Atualizar o código é feito pelo operador (git pull + reinício);
    o botão da web não baixa código novo. O que a
    atualização via Web faz de verdade aqui é reiniciar o painel, que é
    o passo final de qualquer atualização (e pega código novo que já
    tenha sido deployado). O reinício acontece 1,5 s depois, para a
    resposta sair antes de o processo morrer.
    """
    import threading, subprocess, time, os, shutil
    # Reinicia via systemd quando o serviço existe; sem caminho de
    # reinício conhecido, erro honesto em vez de fingir que reiniciou.
    cmd = None
    if shutil.which("systemctl"):
        cmd = ["sudo", "-n", "systemctl", "restart", "troco-radios"]
    if cmd is None:
        raise HTTPException(
            501, "Reinício pela web não está disponível nesta"
                 " instalação; reinicie o serviço manualmente.")
    log_audit(user, "update", "Settings", "web-update")
    def _restart():
        time.sleep(1.5)
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         start_new_session=True)
    threading.Thread(target=_restart, daemon=True).start()
    return {"success": True,
            "message": ("Atualização iniciada. A instalação será "
                        "reiniciada em breve.")}


@router.put("/api/admin/settings")
def update_settings(payload: dict, user: dict = Depends(require_admin)):
    # Mesmo caminho do formulário oficial: valida, normaliza bool
    # (antes gravava "True"/"False") e limpa o cache de settings.
    import oficial_admin as _oa
    payload = dict(payload or {})
    _oa._validate_settings(payload)
    if "use_radio_proxy" in payload:
        payload["use_radio_proxy"] = True
    conn = get_conn()
    for key, value in payload.items():
        if isinstance(value, bool):
            value = "1" if value else "0"
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, "" if value is None else str(value)),
        )
    conn.commit()
    conn.close()
    from database import clear_settings_cache
    clear_settings_cache()
    return {"status": "saved"}


# ---------- Fase 2: Log de auditoria, chaves de API, campos personalizados,
# ---------- locais de armazenamento e permissões por função ----------

ACTIONS = ["view", "manage", "edit", "delete", "broadcast"]


def log_audit(user, operation, cls, identifier, changes=None, target=None,
              target_class=""):
    """Registra uma ação no log de auditoria (como o AuditLog do original)."""
    try:
        conn = get_conn()
        conn.execute(
            "INSERT INTO audit_log (operation, operation_text, class, identifier,"
            " target_class, target, changes, user) VALUES (?,?,?,?,?,?,?,?)",
            (operation, operation, cls, str(identifier), target_class,
             str(target or ""), json.dumps(changes or {}),
             (user or {}).get("email", "")),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def user_can(user, station_id, action):
    """True se o usuário pode executar a ação na estação (admin pode tudo).

    Vale o papel principal (users.role_id) E os papéis atribuídos na
    lista (user_roles) — antes só o principal contava, e marcar um papel
    na lista do usuário não liberava nada.
    """
    if user.get("is_admin"):
        return True
    role_ids = [r for r in [user.get("role_id")] if r]
    conn = get_conn()
    role_ids += [r["role_id"] for r in conn.execute(
        "SELECT role_id FROM user_roles WHERE user_id=?", (user["id"],)).fetchall()]
    if not role_ids:
        conn.close()
        return False
    # Nome oficial exato do recurso; sem "edit" genérico (granular
    # oficial). Permissão de estação só vale na estação dela; linha
    # global (station_id NULL) só conta se for permissão global.
    if action == "edit":
        conn.close()
        return False
    if action == "broadcast":
        action = "manage station broadcasting"
    for rid in role_ids:
        row = conn.execute(
            "SELECT 1 FROM role_permissions WHERE role_id=? AND"
            " ((action_name=? AND station_id=?)"
            "  OR (station_id IS NULL AND action_name IN"
            "      ('administer all','administer stations',"
            "       'view administration')))"
            " LIMIT 1",
            (rid, action, station_id),
        ).fetchone()
        if row:
            conn.close()
            return True
    conn.close()
    return False


@router.get("/api/admin/audit-log")
def list_audit_log(limit: int = 100, user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["changes"] = json.loads(d.get("changes") or "{}")
        except Exception:
            d["changes"] = {}
        out.append(d)
    return out


# ----- Chaves de API -----
@router.get("/api/admin/api-keys")
def list_api_keys(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute(
        "SELECT k.id, k.user_id, k.name, k.created_at, u.email FROM api_keys k"
        " LEFT JOIN users u ON u.id = k.user_id"
        " WHERE lower(k.name) NOT IN ('login', 'oficial', 'login-token')"
        " ORDER BY k.id DESC"
    ).fetchall()
    conn.close()
    return [{"id": r["id"], "user_id": r["user_id"], "name": r["name"],
             "email": r["email"], "created_at": r["created_at"],
             "key_preview": "••••••••"} for r in rows]


@router.post("/api/admin/api-keys")
def create_api_key_admin(payload: dict, user: dict = Depends(require_admin)):
    target_id = payload.get("user_id") or payload.get("user") or user["id"]
    if isinstance(target_id, str) and not target_id.isdigit():
        _conn = get_conn()
        _row = _conn.execute("SELECT id FROM users WHERE email=?",
                             (target_id,)).fetchone()
        _conn.close()
        if not _row:
            raise HTTPException(404, "Usuário não encontrado")
        target_id = _row["id"]
    _conn = get_conn()
    _exists = _conn.execute("SELECT id FROM users WHERE id=?",
                            (int(target_id),)).fetchone()
    _conn.close()
    if not _exists:
        raise HTTPException(404, "Usuário não encontrado")
    target_id = int(target_id)
    name = (payload.get("name") or payload.get("comment")
            or "Chave de API").strip()
    if name.lower() in SESSION_KEY_NAMES:
        raise HTTPException(
            400, "Esse nome é reservado para sessões de login")
    record = create_api_token_record(target_id, name)
    log_audit(user, "create", "ApiKey", name, {"name": name})
    conn = get_conn()
    row = conn.execute(
        "SELECT email FROM users WHERE id=?", (target_id,)).fetchone()
    conn.close()
    # "key" em claro só nesta resposta; no banco fica só o hash.
    return {"id": record["id"], "user_id": target_id, "name": name,
            "email": row["email"] if row else None,
            "created_at": record["created_at"], "key": record["key"]}


@router.delete("/api/admin/api-keys/{key_id}")
def delete_api_key_admin(key_id: int, user: dict = Depends(require_admin)):
    row = _row_or_404("api_keys", key_id, "Chave de API")
    if (row.get("name") or "").lower() in SESSION_KEY_NAMES:
        raise HTTPException(400, "Sessão de login não é chave de API")
    conn = get_conn()
    conn.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
    conn.commit()
    conn.close()
    log_audit(user, "delete", "ApiKey", row["name"])
    return {"status": "deleted"}


@router.get("/api/account/api-keys")
def list_own_api_keys(user: dict = Depends(get_current_user)):
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, name, created_at FROM api_keys WHERE user_id=?"
        " AND lower(name) NOT IN ('login', 'oficial', 'login-token')"
        " ORDER BY id DESC",
        (user["id"],)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/account/api-keys")
def create_own_api_key(payload: dict, user: dict = Depends(get_current_user)):
    name = (payload.get("name") or "Chave de API").strip()
    if name.lower() in SESSION_KEY_NAMES:
        raise HTTPException(
            400, "Esse nome é reservado para sessões de login")
    record = create_api_token_record(user["id"], name)
    log_audit(user, "create", "ApiKey", name, {"name": name})
    # id real da linha criada; "key" em claro só nesta resposta
    # (no banco fica só o hash sha256).
    return {"id": record["id"], "name": name,
            "created_at": record["created_at"], "key": record["key"]}


@router.delete("/api/account/api-keys/{key_id}")
def delete_own_api_key(key_id: int, user: dict = Depends(get_current_user)):
    row = _row_or_404("api_keys", key_id, "Chave de API")
    if (row.get("name") or "").lower() in SESSION_KEY_NAMES:
        raise HTTPException(400, "Sessão de login não é chave de API")
    if row["user_id"] != user["id"] and not user.get("is_admin"):
        raise HTTPException(403, "Sem permissão")
    conn = get_conn()
    conn.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
    conn.commit()
    conn.close()
    log_audit(user, "delete", "ApiKey", row["name"])
    return {"status": "deleted"}


# ----- Campos personalizados -----
def _short_name(name):
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()
    return s or "campo"


@router.get("/api/admin/custom-fields")
def list_custom_fields(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute("SELECT * FROM custom_fields ORDER BY name").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/admin/custom-fields")
def create_custom_field(payload: dict, user: dict = Depends(require_admin)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name é obrigatório")
    short = (payload.get("short_name") or _short_name(name)).strip()
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO custom_fields (name, short_name, auto_assign) VALUES (?,?,?)",
            (name, short, payload.get("auto_assign", "")),
        )
        conn.commit()
    except Exception:
        conn.close()
        raise HTTPException(400, "short_name já existe")
    row = conn.execute("SELECT * FROM custom_fields WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    log_audit(user, "create", "CustomField", name)
    return dict(row)


@router.put("/api/admin/custom-fields/{field_id}")
def update_custom_field(field_id: int, payload: dict, user: dict = Depends(require_admin)):
    existing = _row_or_404("custom_fields", field_id, "Campo personalizado")
    payload = payload or {}
    name = (payload.get("name") or "").strip() if "name" in payload \
        else existing.get("name")
    if not name:
        raise HTTPException(400, "name é obrigatório")
    short = (payload.get("short_name") or "").strip() \
        if "short_name" in payload else existing.get("short_name")
    if not short:
        short = _short_name(name)
    auto_assign = payload.get("auto_assign", existing.get("auto_assign") or "")
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE custom_fields SET name=?, short_name=?, auto_assign=?"
            " WHERE id=?", (name, short, auto_assign, field_id))
        conn.commit()
    except Exception:
        conn.close()
        raise HTTPException(400, "short_name já existe")
    row = conn.execute("SELECT * FROM custom_fields WHERE id=?", (field_id,)).fetchone()
    conn.close()
    log_audit(user, "update", "CustomField", name,
              {"short_name": short, "auto_assign": auto_assign})
    return dict(row)


@router.delete("/api/admin/custom-fields/{field_id}")
def delete_custom_field(field_id: int, user: dict = Depends(require_admin)):
    row = _row_or_404("custom_fields", field_id, "Campo personalizado")
    conn = get_conn()
    conn.execute("DELETE FROM media_custom_fields WHERE field_id=?", (field_id,))
    conn.execute("DELETE FROM custom_fields WHERE id=?", (field_id,))
    conn.commit()
    conn.close()
    log_audit(user, "delete", "CustomField", row["name"])
    return {"status": "deleted"}


@router.get("/api/stations/{station_id}/media/{media_id}/custom-fields")
def get_media_custom_fields(station_id: int, media_id: int,
                            user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    _row_in_station_or_404("media", media_id, station_id, "Mídia")
    conn = get_conn()
    fields = conn.execute("SELECT * FROM custom_fields ORDER BY name").fetchall()
    values = {r["field_id"]: r["value"] for r in conn.execute(
        "SELECT field_id, value FROM media_custom_fields WHERE media_id=?", (media_id,))}
    conn.close()
    return [{"id": f["id"], "name": f["name"], "short_name": f["short_name"],
             "value": values.get(f["id"], "")} for f in fields]


@router.put("/api/stations/{station_id}/media/{media_id}/custom-fields")
def set_media_custom_fields(station_id: int, media_id: int, payload: dict,
                            user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    _row_in_station_or_404("media", media_id, station_id, "Mídia")
    values = payload.get("values")
    if values is None:
        values = payload.get("custom_fields") or {}
    conn = get_conn()
    try:
        by_short = {r["short_name"]: r["id"] for r in conn.execute(
            "SELECT id, short_name FROM custom_fields")}
        valid_ids = set(by_short.values())
        for key, value in (values or {}).items():
            field_id = int(key) if str(key).isdigit() else by_short.get(str(key))
            if field_id is None or field_id not in valid_ids:
                raise HTTPException(400, f"Campo personalizado desconhecido: {key}")
            if value is None or value == "":
                conn.execute(
                    "DELETE FROM media_custom_fields"
                    " WHERE media_id=? AND field_id=?", (media_id, field_id))
            else:
                conn.execute(
                    "INSERT INTO media_custom_fields (media_id, field_id, value)"
                    " VALUES (?,?,?) ON CONFLICT(media_id, field_id)"
                    " DO UPDATE SET value=excluded.value",
                    (media_id, field_id, str(value)))
        conn.commit()
    finally:
        conn.close()
    return {"status": "saved"}


# ----- Locais de armazenamento -----
@router.get("/api/admin/storage-locations")
def list_storage_locations(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute("SELECT * FROM storage_locations ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/admin/storage-locations")
def create_storage_location(payload: dict, user: dict = Depends(require_admin)):
    stype = (payload.get("type") or "station_media").strip()
    adapter = (payload.get("adapter") or "local").strip()
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO storage_locations (type, adapter, path, s3_key, s3_secret,"
        " s3_region, s3_version, s3_bucket, s3_endpoint, s3_path_style,"
        " dropbox_app_key, dropbox_app_secret, dropbox_token, dropbox_refresh_token,"
        " sftp_host, sftp_user, sftp_password, sftp_port, sftp_key, sftp_key_pass,"
        " quota_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (stype, adapter, payload.get("path", ""), payload.get("s3_key", ""),
         payload.get("s3_secret", ""), payload.get("s3_region", ""),
         payload.get("s3_version", ""), payload.get("s3_bucket", ""),
         payload.get("s3_endpoint", ""), 1 if payload.get("s3_path_style") else 0,
         payload.get("dropbox_app_key", ""), payload.get("dropbox_app_secret", ""),
         payload.get("dropbox_token", ""), payload.get("dropbox_refresh_token", ""),
         payload.get("sftp_host", ""), payload.get("sftp_user", ""),
         payload.get("sftp_password", ""), int(payload.get("sftp_port") or 22),
         payload.get("sftp_key", ""), payload.get("sftp_key_pass", ""),
         payload.get("quota_bytes")),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM storage_locations WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    log_audit(user, "create", "StorageLocation", f"{stype}/{adapter}")
    return dict(row)


@router.put("/api/admin/storage-locations/{location_id}")
def update_storage_location(location_id: int, payload: dict, user: dict = Depends(require_admin)):
    _row_or_404("storage_locations", location_id, "Local de armazenamento")
    fields = {k: payload[k] for k in
              ("type", "adapter", "path", "s3_key", "s3_secret", "s3_region",
               "s3_version", "s3_bucket", "s3_endpoint", "s3_path_style",
               "dropbox_app_key", "dropbox_app_secret", "dropbox_token",
               "dropbox_refresh_token", "sftp_host", "sftp_user", "sftp_password",
               "sftp_port", "sftp_key", "sftp_key_pass", "quota_bytes", "used_bytes")
              if k in payload}
    if not fields:
        return _row_or_404("storage_locations", location_id, "Local de armazenamento")
    conn = get_conn()
    conn.execute(
        f"UPDATE storage_locations SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), location_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM storage_locations WHERE id=?", (location_id,)).fetchone()
    conn.close()
    log_audit(user, "update", "StorageLocation",
              f"{row['type']}/{row['adapter']}",
              {k: ("***" if "secret" in k or "password" in k
                   or "token" in k or "key" in k else v)
               for k, v in fields.items()})
    return dict(row)


@router.delete("/api/admin/storage-locations/{location_id}")
def delete_storage_location(location_id: int, user: dict = Depends(require_admin)):
    row = _row_or_404("storage_locations", location_id, "Local de armazenamento")
    conn = get_conn()
    conn.execute("DELETE FROM storage_locations WHERE id=?", (location_id,))
    conn.commit()
    conn.close()
    log_audit(user, "delete", "StorageLocation", f"{row['type']}/{row['adapter']}")
    return {"status": "deleted"}


# ----- Permissões por função -----
@router.get("/api/admin/permissions/actions")
def list_permission_actions(user: dict = Depends(require_admin)):
    return [{"name": a} for a in ACTIONS]


@router.get("/api/admin/roles/{role_id}/permissions")
def list_role_permissions(role_id: int, user: dict = Depends(require_admin)):
    _row_or_404("roles", role_id, "Função")
    conn = get_conn()
    rows = conn.execute(
        "SELECT p.*, s.name AS station_name FROM role_permissions p"
        " LEFT JOIN stations s ON s.id = p.station_id WHERE p.role_id=? ORDER BY p.id",
        (role_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/admin/roles/{role_id}/permissions")
def add_role_permission(role_id: int, payload: dict, user: dict = Depends(require_admin)):
    _row_or_404("roles", role_id, "Função")
    action = (payload.get("action_name") or "").strip()
    if action not in ACTIONS:
        raise HTTPException(400, "Ação inválida")
    station_id = payload.get("station_id") or None
    if station_id:
        _station_or_404(station_id)
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO role_permissions (role_id, station_id, action_name) VALUES (?,?,?)",
        (role_id, station_id, action),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM role_permissions WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    log_audit(user, "create", "RolePermission", f"função {role_id}: {action}")
    return dict(row)


@router.delete("/api/admin/permissions/{permission_id}")
def delete_role_permission(permission_id: int, user: dict = Depends(require_admin)):
    row = _row_or_404("role_permissions", permission_id, "Permissão")
    conn = get_conn()
    conn.execute("DELETE FROM role_permissions WHERE id=?", (permission_id,))
    conn.commit()
    conn.close()
    log_audit(user, "delete", "RolePermission", f"função {row['role_id']}: {row['action_name']}")
    return {"status": "deleted"}


# ---------- Fase 3: Conta — dois fatores (TOTP), perfil, sessões ----------

@router.post("/api/login/2fa")
def login_2fa(payload: dict):
    temp = payload.get("temp_token", "")
    conn = get_conn()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(twofa_pending)")}
    if "attempts" not in cols:
        conn.execute(
            "ALTER TABLE twofa_pending ADD COLUMN attempts INTEGER DEFAULT 0")
        conn.commit()
    pending = conn.execute(
        "SELECT * FROM twofa_pending WHERE token=? AND"
        " created_at > datetime('now', '-10 minutes')", (temp,)
    ).fetchone()
    if not pending:
        conn.close()
        raise HTTPException(401, "Sessão de dois fatores expirada — faça login de novo")
    if int(pending["attempts"] or 0) >= 5:
        conn.execute("DELETE FROM twofa_pending WHERE token=?", (temp,))
        conn.commit()
        conn.close()
        raise HTTPException(429, "Muitas tentativas de código. Faça login de novo.")
    row = conn.execute("SELECT * FROM users WHERE id=?", (pending["user_id"],)).fetchone()
    if not row or not totp_verify(row["totp_secret"], payload.get("code", "")):
        # Rate-limit do 2FA: 5 códigos errados queimam o temp_token.
        attempts = int(pending["attempts"] or 0) + 1
        if attempts >= 5:
            conn.execute("DELETE FROM twofa_pending WHERE token=?", (temp,))
            conn.commit()
            conn.close()
            raise HTTPException(429, "Muitas tentativas de código. Faça login de novo.")
        conn.execute(
            "UPDATE twofa_pending SET attempts=? WHERE token=?",
            (attempts, temp))
        conn.commit()
        conn.close()
        raise HTTPException(401, "Código inválido")
    conn.execute("DELETE FROM twofa_pending WHERE token=?", (temp,))
    conn.commit()
    conn.close()
    token = create_api_token(row["id"])
    return {"token": token, "user": {"id": row["id"], "email": row["email"],
                                     "name": row["name"], "is_admin": row["is_admin"]}}


@router.get("/api/account/2fa")
def get_2fa(user: dict = Depends(get_current_user)):
    enabled = bool(user.get("totp_enabled"))
    return {"enabled": enabled, "two_factor_enabled": enabled,
            "has_secret": bool(user.get("has_totp_secret")
                               or user.get("totp_secret"))}


def _confirm_password(user_id, payload):
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    if not row or not verify_password((payload or {}).get("password", ""),
                                      row["password_hash"]):
        raise HTTPException(401, "Confirme a senha atual para continuar")
    return row


@router.post("/api/account/2fa/setup")
def setup_2fa(payload: dict = None, user: dict = Depends(get_current_user)):
    # Setup exige a senha atual (sessão roubada não troca o 2FA) e,
    # se já houver 2FA ligado, também o código atual. O segredo novo
    # fica pendente — o oficial só muda no enable confirmado.
    payload = payload or {}
    row = _confirm_password(user["id"], payload)
    if row["totp_enabled"]:
        current = payload.get("current_code") or payload.get("code") or ""
        if not totp_verify(row["totp_secret"], current):
            raise HTTPException(
                401, "Informe o código atual do autenticador para trocar o 2FA")
    secret = totp_new_secret()
    otpauth = (f"otpauth://totp/Troço Rádios:{user['email']}?secret={secret}&issuer=Troço Rádios")
    qr_data = None
    try:
        import base64 as _b64
        import io as _io
        import qrcode
        img = qrcode.make(otpauth)
        buf = _io.BytesIO()
        img.save(buf, format="PNG")
        qr_data = "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode()
    except Exception:
        qr_data = None
    import time as _t
    conn = get_conn()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    for col, ddl in (("totp_pending_secret", "TEXT DEFAULT ''"),
                     ("totp_pending_at", "INTEGER DEFAULT 0"),
                     ("totp_pending_attempts", "INTEGER DEFAULT 0")):
        if col not in cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
    conn.execute(
        "UPDATE users SET totp_pending_secret=?, totp_pending_at=?,"
        " totp_pending_attempts=0 WHERE id=?",
        (secret, int(_t.time()), user["id"]))
    conn.commit()
    conn.close()
    return {"secret": secret, "otpauth_url": otpauth, "totp_uri": otpauth,
            "qr": qr_data, "qr_code": qr_data}


@router.post("/api/account/2fa/enable")
def enable_2fa(payload: dict, user: dict = Depends(get_current_user)):
    import hmac as _hmac
    import time as _t
    code = payload.get("code") or payload.get("otp") or ""
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(401, "Usuário não encontrado")
    pending = row["totp_pending_secret"] if "totp_pending_secret" in row.keys() else ""
    pending_at = row["totp_pending_at"] if "totp_pending_at" in row.keys() else 0
    if not pending or int(_t.time()) - int(pending_at or 0) > 600:
        conn.close()
        raise HTTPException(
            400, "Configure o 2FA de novo (setup com a senha) e confirme em até 10 minutos")
    sent_secret = payload.get("secret") or ""
    if sent_secret and not _hmac.compare_digest(sent_secret, pending):
        conn.close()
        raise HTTPException(401, "Código inválido")
    if not totp_verify(pending, code):
        attempts = int(row["totp_pending_attempts"] or 0) + 1
        if attempts >= 5:
            conn.execute(
                "UPDATE users SET totp_pending_secret='', totp_pending_at=0,"
                " totp_pending_attempts=0 WHERE id=?", (user["id"],))
            conn.commit()
            conn.close()
            raise HTTPException(429, "Muitas tentativas. Configure o 2FA de novo.")
        conn.execute(
            "UPDATE users SET totp_pending_attempts=? WHERE id=?",
            (attempts, user["id"]))
        conn.commit()
        conn.close()
        raise HTTPException(401, "Código inválido")
    conn.execute(
        "UPDATE users SET totp_secret=?, totp_enabled=1,"
        " totp_pending_secret='', totp_pending_at=0,"
        " totp_pending_attempts=0 WHERE id=?",
        (pending, user["id"]))
    conn.commit()
    conn.close()
    return {"status": "enabled", "two_factor_enabled": True}


@router.post("/api/account/2fa/disable")
def disable_2fa(payload: dict, user: dict = Depends(get_current_user)):
    row = _confirm_password(user["id"], payload)
    conn = get_conn()
    conn.execute(
        "UPDATE users SET totp_enabled=0, totp_secret='',"
        " totp_pending_secret='', totp_pending_at=0,"
        " totp_pending_attempts=0 WHERE id=?", (user["id"],))
    conn.commit()
    conn.close()
    return {"status": "disabled", "two_factor_enabled": False}


# ---------- Passkeys (WebAuthn) ----------
@router.get("/api/account/passkeys")
def list_passkeys(user: dict = Depends(get_current_user)):
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, name, credential_id, created_at FROM passkeys"
        " WHERE user_id=? ORDER BY id", (user["id"],)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/account/passkeys/register/options")
def passkey_register_options(request: Request, payload: dict,
                             user: dict = Depends(get_current_user)):
    import json as _json
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria, ResidentKeyRequirement,
        UserVerificationRequirement,
    )
    rp_id, _origin = rp_from_request(request)
    challenge = new_challenge()
    options = generate_registration_options(
        rp_id=rp_id, rp_name="Troço Rádios",
        user_id=str(user["id"]).encode(),
        user_name=user["email"],
        user_display_name=user["name"] or user["email"],
        challenge=challenge,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED),
    )
    store_challenge(challenge, "register", user_id=user["id"])
    return _json.loads(options_to_json(options))


@router.post("/api/account/passkeys/register/verify")
def passkey_register_verify(request: Request, payload: dict,
                            user: dict = Depends(get_current_user)):
    from webauthn import verify_registration_response
    from webauthn.helpers import bytes_to_base64url
    rp_id, origin = rp_from_request(request)
    credential = payload.get("credential") or {}
    token = payload.get("challenge") or ""
    challenge, _uid, _email = take_challenge(token, "register")
    if challenge is None:
        raise HTTPException(400, "Desafio expirado — tente registrar de novo")
    try:
        verified = verify_registration_response(
            credential=credential, expected_challenge=challenge,
            expected_origin=origin, expected_rp_id=rp_id,
        )
    except Exception as e:
        raise HTTPException(400, f"Passkey inválida: {e}")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO passkeys (user_id, name, credential_id, public_key,"
        " sign_count) VALUES (?,?,?,?,?)",
        (user["id"], (payload.get("name") or "Passkey").strip(),
         bytes_to_base64url(verified.credential_id),
         bytes_to_base64url(verified.credential_public_key),
         verified.sign_count))
    conn.commit()
    row = conn.execute(
        "SELECT id, name, credential_id, created_at FROM passkeys WHERE id=?",
        (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/account/passkeys/{passkey_id}")
def delete_passkey(passkey_id: int, user: dict = Depends(get_current_user)):
    row = _row_or_404("passkeys", passkey_id, "Passkey")
    if row["user_id"] != user["id"]:
        raise HTTPException(403, "Sem permissão")
    conn = get_conn()
    conn.execute("DELETE FROM passkeys WHERE id=?", (passkey_id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}


@router.get("/api/login/passkey/options")
def passkey_login_options_get(request: Request):
    # O frontend oficial (Vue) busca as opções com GET ao carregar o login;
    # o nosso painel antigo usava POST com {"email": ...}.
    return passkey_login_options(request, {})


@router.post("/api/login/passkey/options")
def passkey_login_options(request: Request, payload: dict):
    import json as _json
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import PublicKeyCredentialDescriptor
    rp_id, _origin = rp_from_request(request)
    email = (payload.get("email") or "").strip()
    allow = []
    user_id = None
    if email:
        conn = get_conn()
        u = conn.execute("SELECT id FROM users WHERE email=?",
                         (email,)).fetchone()
        if u:
            user_id = u["id"]
            rows = conn.execute(
                "SELECT credential_id FROM passkeys WHERE user_id=?",
                (user_id,)).fetchall()
            allow = [PublicKeyCredentialDescriptor(
                id=_b64url_decode(r["credential_id"])) for r in rows]
        conn.close()
    challenge = new_challenge()
    options = generate_authentication_options(
        rp_id=rp_id, challenge=challenge, allow_credentials=allow)
    store_challenge(challenge, "login", user_id=user_id, email=email)
    return _json.loads(options_to_json(options))


@router.post("/api/login/passkey/verify")
def passkey_login_verify(request: Request, payload: dict):
    from webauthn import verify_authentication_response
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
    rp_id, origin = rp_from_request(request)
    credential = payload.get("credential") or {}
    token = payload.get("challenge") or ""
    challenge, _uid, email = take_challenge(token, "login")
    if challenge is None:
        raise HTTPException(400, "Desafio expirado — tente entrar de novo")
    # Descobre o usuário: pelo e-mail, ou pelo userHandle (passkey descoberta).
    user = None
    if email:
        conn = get_conn()
        user = conn.execute("SELECT * FROM users WHERE email=?",
                            (email,)).fetchone()
        conn.close()
    cred_id_b64 = credential.get("id", "")
    conn = get_conn()
    pk = conn.execute("SELECT * FROM passkeys WHERE credential_id=?",
                      (cred_id_b64,)).fetchone()
    if pk and not user:
        user = conn.execute("SELECT * FROM users WHERE id=?",
                            (pk["user_id"],)).fetchone()
    if not pk or not user or pk["user_id"] != user["id"]:
        conn.close()
        raise HTTPException(401, "Passkey desconhecida")
    try:
        verified = verify_authentication_response(
            credential=credential, expected_challenge=challenge,
            expected_origin=origin, expected_rp_id=rp_id,
            credential_public_key=base64url_to_bytes(pk["public_key"]),
            credential_current_sign_count=pk["sign_count"],
        )
    except Exception as e:
        conn.close()
        raise HTTPException(401, f"Passkey inválida: {e}")
    conn.execute("UPDATE passkeys SET sign_count=? WHERE id=?",
                 (verified.new_sign_count, pk["id"]))
    conn.commit()
    conn.close()
    token = create_api_token(user["id"], "login")
    return {"token": token,
            "user": {"id": user["id"], "email": user["email"],
                     "name": user["name"], "is_admin": user["is_admin"]}}


@router.get("/api/account/sessions")
def list_sessions(user: dict = Depends(get_current_user)):
    conn = get_conn()
    import time as _t
    rows = conn.execute(
        "SELECT id, name, created_at, expires_at FROM api_keys"
        " WHERE user_id=? AND name IN ('login', 'oficial', 'login-token')"
        " AND (expires_at IS NULL OR expires_at > ?)"
        " ORDER BY id DESC", (user["id"], int(_t.time()))
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.delete("/api/account/sessions/{session_id}")
def revoke_session(session_id: int, user: dict = Depends(get_current_user)):
    row = _row_or_404("api_keys", session_id, "Sessão")
    if (row.get("name") or "") not in SESSION_KEY_NAMES:
        raise HTTPException(400, "Isso não é uma sessão de login")
    if row["user_id"] != user["id"]:
        raise HTTPException(403, "Sem permissão")
    conn = get_conn()
    conn.execute("DELETE FROM api_keys WHERE id=?", (session_id,))
    conn.commit()
    conn.close()
    return {"status": "revoked"}


@router.put("/api/account/profile")
def update_profile(payload: dict, user: dict = Depends(get_current_user)):
    name = (payload.get("name") or "").strip()
    email = (payload.get("email") or "").strip()
    if not email:
        raise HTTPException(400, "E-mail é obrigatório")
    conn = get_conn()
    existing = conn.execute(
        "SELECT id FROM users WHERE email=? AND id<>?", (email, user["id"])).fetchone()
    if existing:
        conn.close()
        raise HTTPException(400, "E-mail já está em uso")
    conn.execute("UPDATE users SET name=?, email=? WHERE id=?", (name, email, user["id"]))
    conn.commit()
    log_audit(user, "update", "User", email, {"name": name})
    row = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    conn.close()
    return {"id": row["id"], "email": row["email"], "name": row["name"],
            "is_admin": row["is_admin"]}


# ---------- Fase 5: Podcasts, feed RSS, WebDJ ----------

# Categorias oficiais (Apple Podcasts): o formulário manda lista de
# nomes; guardamos TODAS em JSON na coluna category (antes só a 1ª,
# e na edição nem isso). Valor antigo em texto puro continua lendo.
PODCAST_CATEGORIES = [
    "Arts", "Business", "Comedy", "Education", "Fiction", "Government",
    "History", "Health & Fitness", "Kids & Family", "Leisure", "Music",
    "News", "Religion & Spirituality", "Science", "Society & Culture",
    "Sports", "TV & Film", "Technology", "True Crime",
]


def parse_podcast_categories(value) -> list:
    if isinstance(value, list):
        out = []
        for item in value:
            name = ""
            if isinstance(item, dict):
                name = item.get("category") or item.get("name") or item.get("text") or ""
            elif item is not None:
                name = str(item)
            name = name.strip()
            if name and name not in out:
                out.append(name)
        return out
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parse_podcast_categories(parsed)
        except ValueError:
            pass
        return [value.strip()]
    return []


def dump_podcast_categories(value) -> str:
    cats = parse_podcast_categories(value)
    return json.dumps(cats, ensure_ascii=False) if cats else ""


def normalize_publish_at(value):
    """publish_at guardado sempre 'YYYY-MM-DD HH:MM:SS' (hora local).

    O Vue manda ISO com 'T' ('2026-12-13T16:43:01'); guardado cru, a
    comparação de texto publish_at <= '2026-12-13 17:00:00' falhava
    ('T' > ' ') e o episódio publicado hoje sumia do feed/download até
    o dia seguinte. ISO com fuso é convertido p/ hora local sem fuso;
    vazio/inválido devolve o valor original (quem chama decide)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return text
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def move_waveform_sidecars(old_path, new_path):
    """Renomear/mover a mídia leva junto o cache da onda
    (<nome>.waveform.png/.json); sem isso a onda antiga ficava órfã e
    um arquivo novo com o mesmo nome herdava a onda do anterior."""
    old_path, new_path = Path(old_path), Path(new_path)
    for suffix in (".waveform.png", ".waveform.json"):
        src = old_path.parent / (old_path.stem + suffix)
        dst = new_path.parent / (new_path.stem + suffix)
        try:
            if src.exists() and src != dst:
                src.replace(dst)
        except Exception:
            pass


@router.get("/api/stations/{station_id}/podcasts")
def list_podcasts(station_id: int, user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM podcast_episodes"
        " WHERE podcast_id=p.id) AS episodes"
        " FROM podcasts p WHERE p.station_id=? ORDER BY p.title",
        (station_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/stations/{station_id}/podcasts")
def create_podcast(station_id: int, payload: dict,
                   user: dict = Depends(require_station_edit)):
    _station_or_404(station_id)
    if payload.get("playlist_id"):
        _row_in_station_or_404("playlists", payload["playlist_id"],
                               station_id, "Playlist")
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "title é obrigatório")
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO podcasts (station_id, title, description, link, language,"
        " author, email, explicit, is_enabled, source, playlist_id, category,"
        " branding_config, playlist_auto_publish)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (station_id, title, payload.get("description", ""), payload.get("link", ""),
         payload.get("language", "pt-BR"), payload.get("author", ""),
         payload.get("email", ""), int(bool(payload.get("explicit", 0))),
         int(bool(payload.get("is_enabled", 1))), payload.get("source", "manual"),
         payload.get("playlist_id"),
         dump_podcast_categories(payload.get("categories")
                                 if "categories" in payload
                                 else payload.get("category", "")),
         json.dumps(payload.get("branding_config") or {}),
         int(bool(payload.get("playlist_auto_publish", 0)))))
    conn.commit()
    row = conn.execute("SELECT * FROM podcasts WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.put("/api/podcasts/{podcast_id}")
def update_podcast(podcast_id: int, payload: dict,
                   user: dict = Depends(require_station_edit)):
    podcast = _row_or_404("podcasts", podcast_id, "Podcast")
    if payload.get("playlist_id"):
        _row_in_station_or_404("playlists", payload["playlist_id"],
                               podcast["station_id"], "Playlist")
    fields = {k: payload[k] for k in
              ("title", "description", "link", "language", "author", "email",
               "source", "playlist_id") if k in payload}
    for _b in ("explicit", "is_enabled", "playlist_auto_publish"):
        if _b in payload:
            fields[_b] = int(bool(payload[_b]))
    if "categories" in payload:
        fields["category"] = dump_podcast_categories(payload.get("categories"))
    elif "category" in payload:
        fields["category"] = dump_podcast_categories(payload.get("category"))
    if "branding_config" in payload:
        fields["branding_config"] = json.dumps(
            payload.get("branding_config") or {})
    if not fields:
        return podcast
    conn = get_conn()
    conn.execute(
        f"UPDATE podcasts SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        (*fields.values(), podcast_id))
    conn.commit()
    row = conn.execute("SELECT * FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/podcasts/{podcast_id}")
def delete_podcast(podcast_id: int, user: dict = Depends(require_station_edit)):
    podcast = _row_or_404("podcasts", podcast_id, "Podcast")
    conn = get_conn()
    files = []
    for r in conn.execute(
            "SELECT media_path, art_path FROM podcast_episodes"
            " WHERE podcast_id=?", (podcast_id,)):
        files += [v for v in r if v]
    if podcast.get("art_path"):
        files.append(podcast["art_path"])
    conn.execute("DELETE FROM podcast_episodes WHERE podcast_id=?", (podcast_id,))
    conn.execute("DELETE FROM podcasts WHERE id=?", (podcast_id,))
    conn.commit()
    conn.close()
    for raw in files:
        try:
            fp = Path(raw)
            if not fp.is_absolute():
                fp = DATA_DIR / raw
            if DATA_DIR.resolve() in fp.resolve().parents:
                fp.unlink(missing_ok=True)
        except Exception:
            pass
    return {"status": "deleted"}


@router.get("/api/podcasts/{podcast_id}/episodes")
def list_episodes(podcast_id: int, user: dict = Depends(require_station_view)):
    _row_or_404("podcasts", podcast_id, "Podcast")
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM podcast_episodes WHERE podcast_id=?"
        " ORDER BY publish_at DESC, id DESC",
        (podcast_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@router.post("/api/podcasts/{podcast_id}/episodes")
async def create_episode(podcast_id: int, request: Request,
                         user: dict = Depends(require_station_edit)):
    podcast = _row_or_404("podcasts", podcast_id, "Podcast")
    form = await request.form()
    title = (form.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "title é obrigatório")
    station = _station_or_404(podcast["station_id"])
    media_path = ""
    media_filename = ""
    duration = 0.0
    upload = form.get("file") or form.get("media_file")
    if upload is not None and getattr(upload, "filename", None):
        podcasts_dir = media_dir(station["short_name"]).parent / "podcasts"
        dest = podcasts_dir / str(podcast_id)
        dest.mkdir(parents=True, exist_ok=True)
        filename = Path(upload.filename).name
        target = dest / filename
        # Nome já usado por OUTRO episódio: não sobrescreve — ganha
        # sufixo. Validação/cota no temporário antes de gravar.
        if target.exists():
            stem, suffix = target.stem, target.suffix
            n = 2
            while target.exists():
                target = dest / f"{stem}-{n}{suffix}"
                n += 1
            filename = target.name
        tmp = upload_tmp_path(target)
        try:
            await _stream_upload_to_tmp(upload, tmp, max_upload_bytes())
            meta = finalize_audio_upload(
                station, target, tmp, podcasts_dir,
                kind="station_podcasts", keep_unprocessable=False)
        except UploadRejected as exc:
            raise HTTPException(exc.status, exc.message)
        media_path = str(target)
        media_filename = filename
        duration = meta.get("duration", 0) or 0
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO podcast_episodes (podcast_id, title, description, link,"
        " publish_at, explicit, season_number, episode_number, media_path,"
        " media_filename, duration) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (podcast_id, title, form.get("description", ""), form.get("link", ""),
         normalize_publish_at(form.get("publish_at"))
         or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         1 if form.get("explicit") in ("1", "true", "on") else 0,
         form.get("season_number") or None, form.get("episode_number") or None,
         media_path, media_filename, duration))
    conn.commit()
    row = conn.execute("SELECT * FROM podcast_episodes WHERE id=?",
                       (cur.lastrowid,)).fetchone()
    conn.close()
    return dict(row)


@router.delete("/api/podcast-episodes/{episode_id}")
def delete_episode(episode_id: int, user: dict = Depends(require_station_edit)):
    row = _row_or_404("podcast_episodes", episode_id, "Episódio")
    conn = get_conn()
    conn.execute("DELETE FROM podcast_episodes WHERE id=?", (episode_id,))
    conn.commit()
    conn.close()
    for raw in (row.get("media_path"), row.get("art_path")):
        if raw:
            fp = Path(raw)
            if not fp.is_absolute():
                fp = DATA_DIR / raw
            try:
                if DATA_DIR.resolve() in fp.resolve().parents:
                    fp.unlink(missing_ok=True)
            except Exception:
                pass
    return {"status": "deleted"}


@router.get("/api/public/{short}/podcasts")
def public_podcasts(short: str):
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    rows = conn.execute(
        "SELECT id, station_id, title, description, link, language, author,"
        " explicit, category FROM podcasts"
        " WHERE station_id=? AND is_enabled=1 ORDER BY title",
        (station["id"],)).fetchall()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = []
    for p in rows:
        p = dict(p)
        eps = conn.execute(
            "SELECT id, title, description, publish_at, duration, season_number,"
            " episode_number FROM podcast_episodes WHERE podcast_id=?"
            " AND replace(publish_at,'T',' ')<=? ORDER BY publish_at DESC",
            (p["id"], now)).fetchall()
        p["episodes"] = [dict(e) for e in eps]
        out.append(p)
    conn.close()
    return out


@router.get("/api/public/{short}/podcasts/{podcast_id}/episodes/{episode_id}/download")
def download_episode(short: str, podcast_id: int, episode_id: int):
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    row = None
    if station:
        row = conn.execute(
            "SELECT e.* FROM podcast_episodes e"
            " JOIN podcasts p ON p.id = e.podcast_id"
            " WHERE e.id=? AND e.podcast_id=? AND p.station_id=?"
            " AND p.is_enabled=1 AND replace(e.publish_at,'T',' ')<=?",
            (episode_id, podcast_id, station["id"],
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"))).fetchone()
    conn.close()
    if not row or not row["media_path"] or not Path(row["media_path"]).exists():
        raise HTTPException(404, "Episódio não encontrado")
    return FileResponse(row["media_path"], media_type="audio/mpeg",
                        filename=row["media_filename"] or "episodio.mp3")


@router.post("/api/podcasts/{podcast_id}/art")
async def upload_podcast_art(podcast_id: int, file: UploadFile = File(...),
                             user: dict = Depends(require_station_edit)):
    """Upload da arte do podcast."""
    podcast = _row_or_404("podcasts", podcast_id, "Podcast")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, WEBP ou GIF)")
    data = await file.read()
    _check_image(data)
    station = _row_or_404("stations", podcast["station_id"], "Estação")
    d = DATA_DIR / "stations" / station["short_name"] / "podcasts"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{podcast_id}{ext}"
    tmp = upload_tmp_path(path)
    tmp.write_bytes(data)
    tmp.replace(path)
    for old in d.glob(f"{podcast_id}.*"):
        if old.is_file() and old != path:
            old.unlink(missing_ok=True)
    conn = get_conn()
    conn.execute("UPDATE podcasts SET art_path=? WHERE id=?",
                 (str(path), podcast_id))
    conn.commit()
    conn.close()
    return {"status": "saved",
            "art_url": f"/api/podcasts/{podcast_id}/art?v={int(path.stat().st_mtime)}"}


@router.get("/api/podcasts/{podcast_id}/art")
def serve_podcast_art(podcast_id: int):
    podcast = _row_or_404("podcasts", podcast_id, "Podcast")
    if not podcast.get("art_path") or not Path(podcast["art_path"]).exists():
        raise HTTPException(404, "Podcast sem arte")
    return FileResponse(podcast["art_path"],
                        headers={"Cache-Control": "no-cache"})


@router.get("/feed/{short}/{podcast_id}")
def podcast_feed(short: str, podcast_id: int, request: Request):
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    podcast = conn.execute(
        "SELECT * FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    if (not station or not podcast or podcast["station_id"] != station["id"]
            or not podcast["is_enabled"]):
        # Podcast desativado não publica feed (antes o feed seguia no
        # ar com os episódios, só o download bloqueava).
        conn.close()
        raise HTTPException(404, "Podcast não encontrado")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    eps = conn.execute(
        "SELECT * FROM podcast_episodes WHERE podcast_id=?"
        " AND replace(publish_at,'T',' ')<=?"
        " ORDER BY publish_at DESC", (podcast_id, now)).fetchall()
    conn.close()
    # Sem episódios publicados o feed continua sendo RSS válido (o
    # assinante/Apple valida a URL antes do 1º episódio; 404 quebrava).

    podcast = dict(podcast)
    # Atras do tunel, request.base_url e o host interno: o feed saia
    # com enclosure/image apontando para localhost.
    base = _base_url(request)
    items = []
    for e in eps:
        e = dict(e)
        try:
            _pub_dt = datetime.fromisoformat(
                str(e["publish_at"]).replace("Z", "+00:00"))
            if _pub_dt.tzinfo is not None:
                _pub_dt = _pub_dt.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, TypeError):
            _pub_dt = datetime.now()
        pub = _pub_dt.strftime("%a, %d %b %Y %H:%M:%S -0000")
        enc = ""
        if e["media_path"]:
            url = (f"{base}/api/public/{short}/podcasts/{podcast_id}"
                   f"/episodes/{e['id']}/download")
            # length (bytes) é obrigatório no RSS e o type tem que ser
            # o do arquivo real (wav/ogg não é audio/mpeg).
            import mimetypes as _mt
            _mime = (_mt.guess_type(e["media_filename"] or e["media_path"])[0]
                     or "audio/mpeg")
            try:
                _len = Path(e["media_path"]).stat().st_size
            except Exception:
                _len = 0
            enc = (f'<enclosure url="{xml_escape(url)}" length="{_len}"'
                   f' type="{xml_escape(_mime)}"/>')
        dur = ""
        if e["duration"]:
            mins = int(e["duration"] // 60)
            secs = int(e["duration"] % 60)
            dur = f"<itunes:duration>{mins:02d}:{secs:02d}</itunes:duration>"
        items.append(
            f"<item><title>{xml_escape(e['title'])}</title>"
            f"<link>{xml_escape(e['link'] or '')}</link>"
            f"<description>{xml_escape(e['description'] or '')}</description>"
            f"{enc}<guid isPermaLink=\"false\">podcast-{podcast_id}-ep-{e['id']}</guid>"
            f"<pubDate>{pub}</pubDate>{dur}</item>")
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
        "<channel>"
        f"<title>{xml_escape(podcast['title'])}</title>"
        f"<link>{xml_escape(podcast['link'] or '')}</link>"
        f"<description>{xml_escape(podcast['description'] or '')}</description>"
        f"<language>{xml_escape(podcast['language'] or 'pt-BR')}</language>"
        f"<itunes:author>{xml_escape(podcast['author'] or '')}</itunes:author>"
        f"<itunes:explicit>{'true' if podcast['explicit'] else 'false'}</itunes:explicit>"
        + "".join(
            f"<itunes:category text=\"{xml_escape(cat)}\"/>"
            for cat in parse_podcast_categories(podcast.get("category")))
        + (f"<itunes:image href=\"{base}/api/podcasts/{podcast_id}/art\"/>"
           if podcast.get("art_path") else "")
        + "".join(items) +
        "</channel></rss>")
    return Response(content=rss, media_type="application/rss+xml")


def _dj_token_station(short: str, token: str):
    """Valida o token de DJ (WebDJ) e devolve a estação, ou None."""
    if not token:
        return None
    conn = get_conn()
    row = conn.execute(
        "SELECT s.* FROM dj_tokens t JOIN stations s ON s.id = t.station_id"
        " WHERE t.token=? AND s.short_name=?", (token, short)).fetchone()
    conn.close()
    return dict(row) if row else None


@router.get("/api/public/{short}/webdj/library")
def webdj_library(short: str, token: str = ""):
    """Biblioteca da estação para o painel de playlists do WebDJ
    (playlists + músicas, com a URL de cada arquivo)."""
    station = _dj_token_station(short, token)
    if not station:
        raise HTTPException(401, "Token de DJ inválido")
    conn = get_conn()
    playlists = conn.execute(
        "SELECT id, name FROM playlists WHERE station_id=? AND is_enabled=1"
        " ORDER BY name", (station["id"],)).fetchall()
    media = conn.execute(
        "SELECT m.id, m.title, m.artist, m.duration, m.filename,"
        " pm.playlist_id FROM media m LEFT JOIN playlist_media pm"
        " ON pm.media_id = m.id WHERE m.station_id=? ORDER BY m.title",
        (station["id"],)).fetchall()
    conn.close()
    return {"playlists": [dict(p) for p in playlists],
            "media": [dict(m) for m in media],
            "token": token}


@router.get("/api/public/{short}/webdj/media/{media_id}")
def webdj_media_file(short: str, media_id: int, token: str = ""):
    """Arquivo de música para o deck do WebDJ (só com token de DJ válido)."""
    station = _dj_token_station(short, token)
    if not station:
        raise HTTPException(401, "Token de DJ inválido")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM media WHERE id=? AND station_id=?",
        (media_id, station["id"])).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Música não encontrada")
    path = Path(row["path"])
    if not path.exists():
        raise HTTPException(404, "Arquivo não encontrado")
    return FileResponse(path, filename=row["filename"])


@router.post("/api/public/{short}/webdj/login")
def webdj_login(short: str, payload: dict):
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    row = conn.execute(
        "SELECT * FROM streamers WHERE station_id=? AND username=? AND is_enabled=1",
        (station["id"], payload.get("username", ""))).fetchone()
    conn.close()
    if not row or not verify_password(payload.get("password", ""), row["password_hash"]):
        raise HTTPException(401, "Usuário ou senha inválidos")
    if not (station["enable_streamers"]
            if "enable_streamers" in station.keys() else 1):
        raise HTTPException(403, "Streamers desativados nesta estação")
    react = ((row["reactivate_at"] if "reactivate_at" in row.keys() else "")
             or "").strip()
    if react:
        from datetime import datetime as _dt, timezone as _tz
        try:
            until = _dt.fromisoformat(react)
            # reactivate_at com fuso (ISO +offset) quebrava a
            # comparação naive x aware com TypeError (500 no login).
            now_cmp = _dt.now(_tz.utc) if until.tzinfo else _dt.now()
            if now_cmp < until:
                raise HTTPException(
                    403, "DJ desativado até " + until.strftime("%d/%m %H:%M"))
        except ValueError:
            pass
    if not streamer_schedule_ok(row["id"], bool(row["enforce_schedule"])):
        raise HTTPException(403, "Fora do horário da sua agenda de DJ")
    token = secrets.token_hex(24)
    conn = get_conn()
    conn.execute("DELETE FROM dj_tokens WHERE station_id=?", (station["id"],))
    conn.execute(
        "INSERT INTO dj_tokens (token, station_id, streamer_username)"
        " VALUES (?,?,?)", (token, station["id"], row["username"]))
    conn.commit()
    conn.close()
    return {"token": token, "display_name": row["display_name"] or row["username"]}


@router.websocket("/ws/dj/{station_id}")
async def dj_websocket(websocket: WebSocket, station_id: int, token: str = ""):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM dj_tokens WHERE token=? AND station_id=? AND"
        " created_at > datetime('now', '-10 minutes')",
        (token, station_id)).fetchone()
    if row:
        conn.execute("DELETE FROM dj_tokens WHERE token=?", (token,))
        conn.commit()
    conn.close()
    if not row:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    dj_name = row["streamer_username"]
    ffmpeg = get_ffmpeg()
    if not ffmpeg:
        await websocket.close(code=1011)
        return
    proc = subprocess.Popen(
        [ffmpeg, "-v", "error", "-threads", "1", "-i", "pipe:0", "-threads", "1", "-filter_threads", "1", "-f", "mp3", "-b:a", "128k", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def _pump():
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                live_push(station_id, chunk, dj_name)
        except Exception:
            pass

    thread = threading.Thread(target=_pump, daemon=True)
    thread.start()
    try:
        while True:
            data = await websocket.receive_bytes()
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (BrokenPipeError, ValueError):
                break
    except WebSocketDisconnect:
        pass
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.kill()
        # WebDJ fechou: encerra o ao vivo na hora (sem isso o ouvinte
        # ficava até 5 s sem som e o player travava mudo para sempre).
        from autodj import live_ended
        live_ended(station_id)


# ---------- Pontos de montagem (ouvintes) ----------
# No AzuraCast original, cada mount também responde na raiz:
# /radio.mp3 (ou /radio.aac) entrega o áudio da estação no formato e
# bitrate daquele mount. Esta rota fica POR ÚLTIMO no roteador para
# não roubar nenhuma outra rota (só casa com um segmento único, e só
# responde quando o nome existe como mount no banco). O áudio em si
# é o mesmo _serve_mount do /listen/<apelido>/<mount>.
@router.get("/{mount_name}")
async def mount_listener(mount_name: str, request: Request):
    wanted = _normalize_mount_name(mount_name)
    conn = get_conn()
    rows = conn.execute(
        "SELECT m.*, s.id AS _station_id FROM mount_points m"
        " JOIN stations s ON s.id = m.station_id"
        " WHERE m.is_enabled=1"
        " ORDER BY s.is_enabled DESC, m.is_default DESC, m.id ASC"
    ).fetchall()
    conn.close()
    mount = None
    for row in rows:
        if _normalize_mount_name(row["name"]) == wanted:
            mount = dict(row)
            break
    if not mount:
        raise HTTPException(404, "Mount point não encontrado")
    station = _station_or_404(mount["_station_id"])
    return await _serve_mount(request, station, mount)



# ---------- Site e App publicáveis (Troço Rádios) ----------
# Os modelos vivem em templates/; por estação o painel edita a cópia de
# trabalho, renderiza (adaptador VPS + config) e publica no GitHub da
# estação. Endpoints públicos: /api/nowplaying/<apelido> (formato do
# AzuraCast) e /api/public/<apelido>/site-* (config, visitas, presença).

def _api_base_url(request: Request, site: dict) -> str:
    """Base pública da VPS para os arquivos publicados: config da estação
    > settings.public_base_url > URL do próprio painel."""
    cfg = site.get("site_config") or {}
    base = (cfg.get("api_base_url") or "").strip()
    if base:
        return base.rstrip("/")
    conn = get_conn()
    row = conn.execute(
        "SELECT value FROM settings WHERE key='public_base_url'").fetchone()
    conn.close()
    if row and (row["value"] or "").strip():
        return row["value"].strip().rstrip("/")
    return _base_url(request)


# (A rota duplicada /api/nowplaying/{short} que ficava aqui nunca
# rodava — a primeira registrada vence — e devolvia formato divergente
# do oficial. Removida; vale a de _azura_nowplaying, com arte absoluta.)

@router.get("/api/public/{short}/site-config")
def public_site_config(short: str, request: Request):
    """Config do site da estação + visitantes (o que o adaptador VPS lê).
    Sem config no painel, settings=null e o modelo usa os padrões dele.
    A config do painel (campos simples) vai junto com o overlay no
    formato Settings (hero.title, player.streamUrl...) — sem o overlay
    os modelos ignoravam o nome/stream da estação."""
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not station:
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    site = get_station_site(station["id"])
    cfg = site.get("site_config") or {}
    base = _api_base_url(request, site)
    settings = {**cfg, **site_settings_overlay(dict(station), cfg, base)}
    return {"settings": settings,
            "visitorsStats": visitors_stats(station["id"])}


@router.post("/api/public/{short}/site-visit")
async def public_site_visit(short: str, payload: dict, request: Request):
    """Conta 1 visita por sessão+dia (com país por IP)."""
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not station:
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    session_id = (payload.get("session_id") or "").strip() or "anon"
    ip = _client_ip(request)
    code, name = resolve_country(ip) if ip else ("BR", "Brasil")
    return record_site_visit(
        station["id"], session_id, {"code": code, "name": name})


@router.post("/api/public/{short}/site-presence")
async def public_site_presence_post(short: str, payload: dict):
    """Heartbeat de presença (1 sessão online)."""
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not station:
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    session_id = (payload.get("session_id") or "").strip()
    if not session_id:
        raise HTTPException(400, "session_id é obrigatório")
    return record_site_presence(station["id"], session_id)


@router.get("/api/public/{short}/site-presence")
def public_site_presence_get(short: str):
    """Quem está online agora: {online, rows: [{session_id, last_active}]}."""
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not station:
        raise HTTPException(404, "Estação não encontrada")
    _check_public_api(dict(station))
    rows = presence_rows(station["id"])
    return {"online": len(rows), "rows": rows}


@router.get("/api/site-templates")
def api_site_templates(user: dict = Depends(get_current_user)):
    return list_templates()


@router.get("/api/stations/{station_id}/site")
def api_get_station_site(station_id: int,
                         user: dict = Depends(require_station_view)):
    _station_or_404(station_id)
    site = get_station_site(station_id)
    site["working_model"] = {
        "site": working_model(_station_or_404(station_id)["short_name"], "site"),
        "app": working_model(_station_or_404(station_id)["short_name"], "app"),
    }
    return site


@router.put("/api/stations/{station_id}/site")
def api_put_station_site(station_id: int, payload: dict,
                         user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    site = upsert_station_site(station_id, payload)
    # Se o modelo trocou, a cópia de trabalho é recriada no próximo render
    # (o frontend confirma antes de salvar).
    site["working_model"] = {
        "site": working_model(station["short_name"], "site"),
        "app": working_model(station["short_name"], "app"),
    }
    return site


@router.get("/api/stations/{station_id}/site/files")
def api_site_files(station_id: int, kind: str = "site",
                   user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    site = get_station_site(station_id)
    model_id = site.get(f"{kind}_model") or ("site-b" if kind == "site" else "app")
    from siteapp import init_working_copy
    init_working_copy(station["short_name"], kind, model_id)
    return {"kind": kind, "model": model_id, "files": list_working_files(station["short_name"], kind)}


@router.get("/api/stations/{station_id}/site/files/{path:path}")
def api_site_file_get(station_id: int, path: str, kind: str = "site",
                      user: dict = Depends(require_station_view)):
    station = _station_or_404(station_id)
    try:
        return {"path": path, "content": read_working_file(station["short_name"], kind, path)}
    except FileNotFoundError:
        raise HTTPException(404, "Arquivo não encontrado")
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/api/stations/{station_id}/site/files/{path:path}")
def api_site_file_put(station_id: int, path: str, payload: dict,
                      kind: str = "site",
                      user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    try:
        write_working_file(station["short_name"], kind, path,
                           payload.get("content", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "saved", "path": path}


@router.delete("/api/stations/{station_id}/site/files/{path:path}")
def api_site_file_delete(station_id: int, path: str, kind: str = "site",
                         user: dict = Depends(require_station_edit)):
    station = _station_or_404(station_id)
    site = get_station_site(station_id)
    model_id = site.get(f"{kind}_model") or ("site-b" if kind == "site" else "app")
    try:
        revert_working_file(station["short_name"], kind, path, model_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "reverted", "path": path}


@router.post("/api/stations/{station_id}/site/preview")
def api_site_preview(station_id: int, payload: dict, request: Request,
                     user: dict = Depends(require_station_edit)):
    """Renderiza + build Vite do modelo. Devolve a URL da prévia."""
    station = _station_or_404(station_id)
    kind = (payload.get("kind") or "site").strip()
    if kind not in ("site", "app"):
        raise HTTPException(400, "kind deve ser 'site' ou 'app'")
    site = get_station_site(station_id)
    base = _api_base_url(request, site)
    result = build_preview(dict(station), kind, base)
    if not result.get("ok"):
        raise HTTPException(500, result.get("error") or "build falhou")
    return {"status": "ok",
            "preview_url": f"/site-preview/{station_id}/{kind}/"}


@router.post("/api/stations/{station_id}/site/publish")
def api_site_publish(station_id: int, payload: dict, request: Request,
                     user: dict = Depends(require_station_edit)):
    """Publica o modelo renderizado no GitHub da estação."""
    station = _station_or_404(station_id)
    kind = (payload.get("kind") or "site").strip()
    if kind not in ("site", "app"):
        raise HTTPException(400, "kind deve ser 'site' ou 'app'")
    site = get_station_site(station_id)
    base = _api_base_url(request, site)
    result = publish_station(dict(station), kind, base)
    if not result.get("ok"):
        raise HTTPException(400, result.get("message") or "publicação falhou")
    return result


@router.post("/api/stations/{station_id}/site/apk")
async def api_upload_apk(station_id: int, file: UploadFile = File(...),
                         user: dict = Depends(require_station_edit)):
    """Envia o APK do app direto no painel (o botão Baixar APK baixa dele)."""
    station = _station_or_404(station_id)
    name = (file.filename or "").strip()
    if not name.lower().endswith(".apk"):
        raise HTTPException(400, "O arquivo precisa ser um APK (.apk)")
    target = apk_dir(station["short_name"])
    target.mkdir(parents=True, exist_ok=True)
    tmp = target / "app.apk.tmp"
    size = 0
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > APK_MAX_BYTES:
                    raise HTTPException(400, "APK maior que 300 MB")
                f.write(chunk)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(apk_file_path(station["short_name"]))
    set_apk_meta(station_id, name, size)
    return {"status": "ok", "apk_filename": name, "apk_size": size,
            "apk_download_url": apk_download_url(station["short_name"])}


@router.delete("/api/stations/{station_id}/site/apk")
def api_delete_apk(station_id: int,
                   user: dict = Depends(require_station_edit)):
    """Remove o APK enviado (o botão volta a usar a URL do GitHub, se houver)."""
    station = _station_or_404(station_id)
    apk_file_path(station["short_name"]).unlink(missing_ok=True)
    clear_apk_meta(station_id)
    return {"status": "deleted"}


@router.get("/api/public/{short}/apk")
def api_public_apk(short: str):
    """Baixa o APK enviado no painel. Público de propósito: é o botão
    "Baixar APK" do menu da estação."""
    conn = get_conn()
    station = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not station:
        raise HTTPException(404, "Estação não encontrada")
    path = apk_file_path(station["short_name"])
    if not path.is_file():
        raise HTTPException(404, "Nenhum APK enviado para esta estação")
    site = get_station_site(station["id"])
    return FileResponse(
        path, media_type="application/vnd.android.package-archive",
        filename=site.get("apk_filename") or "app.apk")


@router.get("/site-preview/{station_id}/{kind}/{path:path}")
def site_preview_file(station_id: int, kind: str, path: str):
    """Serve o build de prévia (dist) da estação. Público de propósito:
    a prévia é o site público da estação e o iframe não consegue mandar
    o token de login — o conteúdo é o mesmo que vai para o Vercel."""
    import mimetypes
    station = _station_or_404(station_id)
    if kind not in ("site", "app"):
        raise HTTPException(400, "kind deve ser 'site' ou 'app'")
    from siteapp import preview_dir
    base = preview_dir(station["short_name"], kind).resolve()
    rel = (path or "").strip("/")
    target = (base / rel).resolve() if rel else (base / "index.html")
    if target != base and base not in target.parents:
        raise HTTPException(404, "Arquivo não encontrado")
    # SPA: qualquer caminho sem arquivo serve o index.html
    if not target.is_file():
        target = base / "index.html"
    if not target.is_file():
        raise HTTPException(404, "Prévia ainda não gerada — clique em Prévia.")
    media = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return FileResponse(str(target), media_type=media)


@router.get("/api/admin/github-status")
def api_github_status(repo_url: str = None,
                      user: dict = Depends(require_admin)):
    return github_status(repo_url)
