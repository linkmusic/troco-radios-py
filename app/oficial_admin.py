"""Adaptadores do frontend oficial do AzuraCast (Vue) — área de administração.

Mesma ideia do oficial_api.py: o Vue chama /api/admin/... no formato
oficial; o motor Python já tinha quase tudo em /api/admin/... com nomes
ligeiramente diferentes (/api/admin/audit-log, /api/admin/custom-fields)
ou em formato de lista simples, enquanto o Vue espera {total, rows}.

Regra de compatibilidade: quando o Vue chama a lista com
`internal=true`, devolve-se o formato oficial {total, rows}; sem ele,
devolve-se a lista simples que o painel antigo usa — os dois painéis
chamam as mesmas URLs.
"""
import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from auth import get_current_user, hash_api_key, require_admin
from database import get_conn
from oficial_api import _dt_page, _dt_params, station_quota_bytes
from routes import (
    _check_image,
    _row_or_404,
    _station_or_404,
    require_station_edit,
    require_station_view,
)

router = APIRouter()

BASE = Path(__file__).resolve().parent.parent

SETTINGS_DEFAULTS = {
    "site_name": "Troço Rádios",
    "base_url": "",
    "release_channel": "stable",
    "enable_analytics": "1",
    "history_days": "14",
    "auto_backup_days": "7",
    "debug_mode": "0",
    "homepage_redirect_url": "",
    # Padrão da marca é preto: sem escolha salva, páginas públicas
    # nascem dark (o login é sempre preto, ver oficial._login_html).
    # Escolha explícita light/browser continua valendo nas públicas.
    "public_theme": "dark",
    "hide_album_art": "0",
    "hide_product_name": "0",
    "default_album_art_url": "",
    "public_custom_css": "",
    "public_custom_js": "",
    "internal_custom_css": "",
    "smtp_host": "",
    "smtp_port": "25",
    # Campos do formulário oficial de Configurações (antes fora da
    # lista: salvar descartava tudo em silêncio e reabrir resetava).
    "prefer_browser_url": "1",
    "use_radio_proxy": "1",
    "enable_static_nowplaying": "1",
    "sync_disabled": "0",
    "analytics": "all",
    "always_use_ssl": "0",
    "ip_source": "cloudflare",  # atrás do túnel; "local" esconderia o ouvinte
    "api_access_control": "*",
    "enable_liquidsoap_editing": "1",
    "enable_all_webhooks": "1",
    "filter_local_user_urls": "1",
    "check_for_updates": "1",
    "acme_email": "",
    "acme_domains": "",
    "mail_enabled": "0",
    "mail_sender_name": "",
    "mail_sender_email": "",
    "mail_smtp_host": "",
    "mail_smtp_port": "0",
    "mail_smtp_secure": "0",
    "mail_smtp_username": "",
    "mail_smtp_password": "",
    "avatar_service": "gravatar",
    "avatar_default_url": "",
    "use_external_album_art_in_apis": "0",
    "use_external_album_art_when_processing_media": "0",
    "last_fm_api_key": "",
    # Backup automático (modal oficial de Backups).
    "backup_enabled": "0",
    "backup_time_code": "",
    "backup_exclude_media": "0",
    "backup_keep_copies": "2",
    "backup_storage_location": "",
    "backup_format": "zip",
    "backup_last_run": "",
    "backup_last_output": "",
}

# Tipos que o formulário oficial espera de volta (bool/int, não "1").
_SETTINGS_BOOL_KEYS = {
    "prefer_browser_url", "use_radio_proxy", "enable_static_nowplaying",
    "sync_disabled", "always_use_ssl", "enable_liquidsoap_editing",
    "enable_all_webhooks", "filter_local_user_urls", "check_for_updates",
    "mail_enabled", "mail_smtp_secure", "use_external_album_art_in_apis",
    "use_external_album_art_when_processing_media", "backup_enabled",
    "backup_exclude_media",
}
_SETTINGS_INT_KEYS = {
    "mail_smtp_port", "backup_keep_copies", "backup_storage_location",
    "history_keep_days",
}


def _typed_settings(settings: dict) -> dict:
    out = dict(settings)
    for key in _SETTINGS_BOOL_KEYS:
        if key in out:
            out[key] = str(out[key]).lower() in ("1", "true", "on", "yes")
    for key in _SETTINGS_INT_KEYS:
        if key in out:
            try:
                out[key] = int(out[key])
            except (TypeError, ValueError):
                out[key] = None
    return out


def _audit(user, operation, cls, identifier, changes=None):
    try:
        import routes as _routes
        _routes.log_audit(user, operation, cls, identifier, changes)
    except Exception:
        pass


def _settings() -> dict:
    conn = get_conn()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    out = dict(SETTINGS_DEFAULTS)
    out.update({r["key"]: r["value"] for r in rows})
    return out


def _save_settings(payload: dict):
    payload = dict(payload or {})
    # Nome do site: o formulário oficial usa instance_name (geral e
    # marca); sem traduzir aqui, salvar a marca não gravava site_name.
    # instance_name presente vence um site_name velho reenviado junto.
    if payload.get("instance_name") is not None:
        payload["site_name"] = payload.pop("instance_name")
    # O envio de e-mail (webhooks) lê smtp_*; o formulário oficial
    # grava mail_smtp_* — espelha p/ a configuração valer de verdade.
    for mail_key, smtp_key in (
            ("mail_smtp_host", "smtp_host"),
            ("mail_smtp_port", "smtp_port"),
            ("mail_smtp_username", "smtp_user"),
            ("mail_smtp_password", "smtp_password"),
            ("mail_sender_email", "smtp_from")):
        # Espelha também o vazio: limpar o campo no formulário tem
        # que apagar o smtp_* antigo, senão o e-mail continuava
        # saindo pelo servidor que o admin acabou de remover.
        if mail_key in payload:
            payload[smtp_key] = payload[mail_key]
    # use_radio_proxy: esta instalação não tem porta de escuta direta
    # por estação (a porta da rádio é a do encoder); o stream sai
    # sempre pela porta web (/listen). Campo escondido na tela e
    # forçado ligado aqui, em vez de salvar um "desligado" sem efeito.
    if "use_radio_proxy" in payload:
        payload["use_radio_proxy"] = True
    _validate_settings(payload)
    if "mail_smtp_secure" in payload:
        payload["smtp_tls"] = payload["mail_smtp_secure"]
    if "analytics" in payload:
        payload["enable_analytics"] = (
            "0" if str(payload["analytics"]).lower() == "none" else "1")
    conn = get_conn()
    for key, value in payload.items():
        if (key not in SETTINGS_DEFAULTS and not key.startswith("smtp_")
                and not key.startswith("admin_custom_")):
            continue
        if isinstance(value, bool):
            # bool do Vue virava "True"/"False" e a leitura (== "1")
            # mostrava desligado — campo parecia não salvar.
            value = "1" if value else "0"
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, "" if value is None else str(value)))
    conn.commit()
    conn.close()
    try:
        from database import clear_settings_cache
        clear_settings_cache()
    except Exception:
        pass
    if "debug_mode" in payload:
        try:
            from logbuffer import set_debug_mode
            set_debug_mode(str(payload["debug_mode"]).lower()
                           in ("1", "true", "on", "yes"))
        except Exception:
            pass


def _validate_settings(payload: dict):
    """Recusa valor que o motor não conseguiria aplicar (em vez de
    salvar e o campo parecer quebrado depois)."""
    import re as _re
    checks = (
        ("analytics", ("all", "no_ip", "none")),
        ("ip_source", ("local", "cloudflare", "xff")),
        ("avatar_service", ("gravatar", "libravatar", "disabled")),
        ("public_theme", ("browser", "light", "dark")),
        ("backup_format", ("zip", "tgz", "tzst")),
        ("release_channel", ("stable", "rolling")),
    )
    for key, allowed in checks:
        if key in payload and payload[key] not in (None, ""):
            if str(payload[key]).strip().lower() not in allowed:
                raise HTTPException(
                    400, f"Valor inválido para {key}: {payload[key]}")
            payload[key] = str(payload[key]).strip().lower()
    for key in ("base_url", "homepage_redirect_url",
                "default_album_art_url", "avatar_default_url"):
        value = str(payload.get(key) or "").strip()
        if value and not _re.match(r"https?://[^/\s]+", value) \
                and not value.startswith("/"):
            raise HTTPException(
                400, f"{key} precisa ser uma URL http(s) válida.")
    if "backup_time_code" in payload and payload["backup_time_code"] not in (None, ""):
        try:
            code = int(payload["backup_time_code"])
        except (TypeError, ValueError):
            raise HTTPException(400, "Horário do backup inválido (HHMM).")
        if not (0 <= code // 100 <= 23 and 0 <= code % 100 <= 59):
            raise HTTPException(400, "Horário do backup inválido (HHMM).")
        payload["backup_time_code"] = code
    for key in ("history_days", "history_keep_days", "auto_backup_days",
                "backup_keep_copies", "mail_smtp_port"):
        if key in payload and payload[key] not in (None, ""):
            try:
                number = int(payload[key])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} precisa ser um número.")
            if number < 0 or (key == "mail_smtp_port" and number > 65535):
                raise HTTPException(400, f"{key} fora do intervalo válido.")
            payload[key] = number


def _role_name(conn, role_id):
    if not role_id:
        return None
    row = conn.execute("SELECT name FROM roles WHERE id=?", (role_id,)).fetchone()
    return row["name"] if row else None


# timezone/locale/show_24_hour_time do usuário: a tabela users não tem
# essas colunas (schema é de outra frente) e routes.create/update_user
# as ignora — guardar na tabela settings por usuário, sem mudar schema.
_USER_PREF_KEYS = ("timezone", "locale", "show_24_hour_time")


def _user_prefs(user_id) -> dict:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE ?",
            (f"user:{user_id}:%",)).fetchall()
    finally:
        conn.close()
    prefs = {r["key"].rsplit(":", 1)[-1]: r["value"] for r in rows}
    return {
        "timezone": prefs.get("timezone") or None,
        "locale": prefs.get("locale") or None,
        "show_24_hour_time": (prefs.get("show_24_hour_time") == "1"
                              if "show_24_hour_time" in prefs else None),
    }


def _save_user_prefs(user_id, payload: dict):
    payload = payload or {}
    if not any(k in payload for k in _USER_PREF_KEYS):
        return
    tz = payload.get("timezone")
    if tz:
        import zoneinfo
        if str(tz) not in zoneinfo.available_timezones():
            raise HTTPException(400, f"Fuso horário inválido: {tz}")
    conn = get_conn()
    try:
        for key in _USER_PREF_KEYS:
            if key not in payload:
                continue
            value = payload.get(key)
            if isinstance(value, bool):
                value = "1" if value else "0"
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"user:{user_id}:{key}",
                 "" if value is None else str(value)))
        conn.commit()
    finally:
        conn.close()


# --- Usuários ----------------------------------------------------------------

@router.get("/api/admin/vue/users")
def oficial_vue_users(user: dict = Depends(require_admin)):
    conn = get_conn()
    roles = {str(r["id"]): r["name"] for r in conn.execute(
        "SELECT id, name FROM roles ORDER BY name").fetchall()}
    conn.close()
    import zoneinfo
    return {"roles": roles,
            "timezones": {name: name for name in
                          sorted(zoneinfo.available_timezones())},
            "locales": {"pt_BR": "Português (Brasil)",
                        "en_US": "English", "es_ES": "Español"}}


@router.get("/api/admin/users")
def oficial_list_users(request: Request, user: dict = Depends(require_admin)):
    import routes as _routes
    internal = request.query_params.get("internal") == "true"
    rows = _routes.list_users(user)
    if not internal:
        return rows
    conn = get_conn()
    # Admin sem função explícita é Administrador (o seed antigo não
    # preenchia role_id); sem isso a coluna Funções aparece vazia.
    admin_role = conn.execute(
        "SELECT id, name FROM roles WHERE name='Administrador'").fetchone()
    mapped = []
    for r in rows:
        # Funcoes de verdade ficam em user_roles (usuario pode ter
        # varias); role_id e so a principal. Usuario importado do
        # backup oficial vinha sem role_id e a coluna Funcoes
        # aparecia com "[]" mesmo tendo funcao/permissoes.
        roles = [{"id": x["id"], "name": x["name"]} for x in conn.execute(
            "SELECT ro.id, ro.name FROM user_roles ur"
            " JOIN roles ro ON ro.id = ur.role_id"
            " WHERE ur.user_id=? ORDER BY ro.name", (r["id"],)).fetchall()]
        if not roles and r.get("role_id"):
            roles = [{"id": r["role_id"],
                      "name": _role_name(conn, r["role_id"])}]
        if not roles and r.get("is_admin") and admin_role:
            roles = [{"id": admin_role["id"], "name": admin_role["name"]}]
        prefs = _user_prefs(r["id"])
        mapped.append({
            "id": r["id"], "email": r.get("email"), "name": r.get("name"),
            "timezone": prefs["timezone"], "locale": prefs["locale"],
            "show_24_hour_time": prefs["show_24_hour_time"],
            "two_factor_secret": None, "created_at": None, "updated_at": None,
            "roles": roles,
            "is_me": r["id"] == user.get("id"),
            "links": {"self": f"/api/admin/user/{r['id']}"},
        })
    conn.close()
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("name", "email"))


@router.post("/api/admin/users")
def oficial_create_user(payload: dict, user: dict = Depends(require_admin)):
    import routes as _routes
    out = _routes.create_user(payload, user)
    _save_user_prefs(out["id"], payload)
    out.update(_user_prefs(out["id"]))
    out.pop("password_hash", None)
    out.pop("totp_secret", None)
    return out


@router.get("/api/admin/user/{user_id}")
def oficial_get_user(user_id: int, user: dict = Depends(require_admin)):
    import routes as _routes
    out = _routes.get_user(user_id, user)
    # routes.get_user tira password_hash mas devolvia totp_secret:
    # segredo 2FA nunca sai pela API (só se está ligado ou não).
    out["totp_enabled"] = bool(out.pop("totp_enabled", 0))
    out.pop("totp_secret", None)
    out.pop("password_hash", None)
    out["two_factor_secret"] = None
    out.update(_user_prefs(user_id))
    # O formulário mapeia roles por `id` (objetos), não ids soltos:
    # com [1] o checkbox Administrador abria desmarcado.
    role_ids = list(out.get("roles") or [])
    if out.get("is_admin"):
        conn = get_conn()
        admin_role = conn.execute(
            "SELECT id FROM roles WHERE name='Administrador'").fetchone()
        conn.close()
        if admin_role and admin_role["id"] not in role_ids:
            role_ids = [admin_role["id"], *role_ids]
    conn = get_conn()
    out["roles"] = [{"id": rid, "name": _role_name(conn, rid)}
                    for rid in role_ids]
    conn.close()
    return out


@router.put("/api/admin/user/{user_id}")
def oficial_update_user(user_id: int, payload: dict,
                        user: dict = Depends(require_admin)):
    import routes as _routes
    payload = dict(payload or {})
    # O formulário manda só `roles`: is_admin/role_id derivam dele,
    # senão salvar a edição dessincronizava o acesso de admin.
    if "roles" in payload:
        roles = [int(r) for r in (payload.get("roles") or [])
                 if str(r).strip() != ""]
        payload["roles"] = roles
        conn = get_conn()
        admin_role = conn.execute(
            "SELECT id FROM roles WHERE name='Administrador'").fetchone()
        conn.close()
        admin_id = admin_role["id"] if admin_role else 1
        payload["is_admin"] = 1 if admin_id in roles else 0
        payload["role_id"] = roles[0] if roles else None
    out = _routes.update_user(user_id, payload, user)
    _save_user_prefs(user_id, payload)
    out.update(_user_prefs(user_id))
    out.pop("password_hash", None)
    out.pop("totp_secret", None)
    return out


@router.delete("/api/admin/user/{user_id}")
def oficial_delete_user(user_id: int, user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_user(user_id, user)


# --- Estações (admin) ----------------------------------------------------------

@router.get("/api/admin/vue/stations")
def oficial_vue_stations(user: dict = Depends(require_admin)):
    import zoneinfo
    # Sem filtrar por "/": o formulário usa "UTC" como padrão e o
    # oficial lista todos os fusos (UTC, EST, CET...). Com o filtro,
    # o select abria em branco e o usuário não conseguia escolher o fuso.
    tz = {name: name for name in sorted(zoneinfo.available_timezones())}
    return {
        "formProps": {
            "timezones": tz, "countries": {},
            "isRsasInstalled": False, "isShoutcastInstalled": False,
            "isStereoToolInstalled": True,
        },
        "frontendTypes": {"python": "Python (leve)"},
        "backendTypes": {"python": "Python (leve)"},
    }


@router.get("/api/admin/stations")
def oficial_list_admin_stations(request: Request,
                                user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.list_stations(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    mapped = [{
        "id": r["id"], "name": r.get("name"), "short_name": r.get("short_name"),
        "description": r.get("description") or "",
        "is_enabled": bool(r.get("is_enabled")),
        "timezone": r.get("timezone") or "America/Sao_Paulo",
        "links": {"self": f"/api/station/{r['id']}/profile/edit"},
    } for r in rows]
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("name", "short_name"))


@router.post("/api/admin/stations")
def oficial_create_admin_station(payload: dict,
                                 user: dict = Depends(require_admin)):
    # O formulário de criação do Vue envia POST para a mesma URL da
    # lista (/api/admin/stations). Só existia o GET, então criar uma
    # rádio devolvia 405 Method Not Allowed.
    import routes as _routes
    return _routes.create_station(payload, user)


@router.get("/api/admin/stations/storage-locations")
def oficial_admin_stations_storage_locations(request: Request,
                                             user: dict = Depends(require_admin)):
    # O formulário de edição da estação espera as opções agrupadas por
    # tipo, no formato {value, text} — antes devolvíamos a lista crua
    # e os três selects ficavam sem opção nenhuma.
    import routes as _routes
    rows = _routes.list_storage_locations(user)

    def _opts(stype):
        return [{"value": r["id"],
                 "text": r.get("path") or r.get("adapter") or str(r["id"])}
                for r in rows if r.get("type") == stype]

    return {"media_storage_location": _opts("station_media"),
            "recordings_storage_location": _opts("station_recordings"),
            "podcasts_storage_location": _opts("station_podcasts")}


# --- Configurações (admin) ------------------------------------------------------

@router.get("/api/admin/vue/settings")
def oficial_vue_settings(user: dict = Depends(require_admin)):
    settings = _settings()
    return {"releaseChannel": settings.get("release_channel", "stable"),
            "site_name": settings.get("site_name"),
            "instance_name": settings.get("site_name")}


@router.get("/api/admin/settings/general")
def oficial_settings_general(request: Request,
                             user: dict = Depends(require_admin)):
    settings = _settings()
    # O formulário oficial usa os nomes instance_name/history_keep_days
    # e exige base_url preenchida; sem eles o campo vem vazio e o
    # navegador bloqueia o salvar ("Preencha este campo.").
    settings["instance_name"] = settings.get("site_name") or "Troço Rádios"
    try:
        settings["history_keep_days"] = int(settings.get("history_days") or 14)
    except (TypeError, ValueError):
        settings["history_keep_days"] = 14
    if not (settings.get("base_url") or "").strip():
        import routes as _routes
        settings["base_url"] = _routes._base_url(request)
    # mail_smtp_* antigos guardados só como smtp_* aparecem no form.
    if not settings.get("mail_smtp_host") and settings.get("smtp_host"):
        settings["mail_smtp_host"] = settings["smtp_host"]
    return _typed_settings(settings)


@router.put("/api/admin/settings/general")
def oficial_put_settings_general(payload: dict,
                                 user: dict = Depends(require_admin)):
    # Mapeia os nomes do formulário oficial para as chaves guardadas.
    mapped = dict(payload or {})
    if "instance_name" in mapped:
        mapped["site_name"] = mapped.pop("instance_name")
    if "history_keep_days" in mapped:
        mapped["history_days"] = mapped.pop("history_keep_days")
    _save_settings(mapped)
    _audit(user, "update", "Settings", "general",
           {k: "***" if "password" in k or "api_key" in k else v
            for k, v in mapped.items()})
    return {"success": True, "message": "Configurações salvas."}


@router.get("/api/admin/settings/branding")
def oficial_settings_branding(user: dict = Depends(require_admin)):
    settings = _settings()
    return {
        "site_name": settings.get("site_name"),
        "instance_name": settings.get("site_name"),
        "public_theme": settings.get("public_theme"),
        "hide_product_name": str(settings.get("hide_product_name")
                                 ).lower() in ("1", "true", "on"),
        "hide_album_art": str(settings.get("hide_album_art")
                              ).lower() in ("1", "true", "on"),
        "default_album_art_url": settings.get("default_album_art_url"),
        "public_custom_css": settings.get("public_custom_css"),
        "public_custom_js": settings.get("public_custom_js"),
        "internal_custom_css": settings.get("internal_custom_css"),
        # Sem este campo o formulário abria em branco e salvar
        # apagava o redirecionamento da home já configurado.
        "homepage_redirect_url": settings.get("homepage_redirect_url") or "",
    }


@router.put("/api/admin/settings/branding")
def oficial_put_settings_branding(payload: dict,
                                  user: dict = Depends(require_admin)):
    _save_settings(payload)
    _audit(user, "update", "Settings", "branding",
           {k: v for k, v in (payload or {}).items()})
    return {"success": True, "message": "Marca salva."}


@router.get("/api/admin/settings/backup")
def oficial_settings_backup(user: dict = Depends(require_admin)):
    settings = _typed_settings(_settings())
    return {
        "auto_backup_days": settings.get("auto_backup_days"),
        "backup_enabled": settings.get("backup_enabled", False),
        "backup_time_code": (int(settings["backup_time_code"])
                             if str(settings.get("backup_time_code")
                                    or "").strip().isdigit() else None),
        "backup_exclude_media": settings.get("backup_exclude_media", False),
        "backup_keep_copies": settings.get("backup_keep_copies") or 2,
        "backup_storage_location": settings.get("backup_storage_location"),
        "backup_format": settings.get("backup_format") or "zip",
        "backup_last_run": (int(settings["backup_last_run"])
                            if str(settings.get("backup_last_run")
                                   or "").strip().isdigit() else None),
        "backup_last_output": settings.get("backup_last_output") or None,
    }


@router.put("/api/admin/settings/backup")
def oficial_put_settings_backup(payload: dict,
                                user: dict = Depends(require_admin)):
    _save_settings(payload)
    _audit(user, "update", "Settings", "backup",
           {k: v for k, v in (payload or {}).items()})
    return {"success": True, "message": "Backup configurado."}


# --- Backups ---------------------------------------------------------------------

@router.get("/api/admin/vue/backups")
def oficial_vue_backups(user: dict = Depends(require_admin)):
    conn = get_conn()
    try:
        locations = {str(r["id"]): (r["path"] or f"Local {r['id']}")
                     for r in conn.execute(
                         "SELECT id, path FROM storage_locations"
                         " WHERE type='backup' ORDER BY id").fetchall()}
    finally:
        conn.close()
    return {"isDocker": False, "storageLocations": locations}


@router.get("/api/admin/backups")
def oficial_list_backups(request: Request, user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.backups(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    mapped = [{
        "path": r["name"], "basename": r["name"], "pathEncoded": r["name"],
        "timestamp": r["mtime"], "size": r["size"], "storageLocationId": 1,
        "links": {"self": f"/api/admin/backups/{r['name']}",
                  "delete": f"/api/admin/backups/{r['name']}",
                  "download": f"/api/admin/backups/{r['name']}"},
    } for r in rows]
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("basename",))


@router.post("/api/admin/backups/run")
def oficial_run_backup(payload: dict = None,
                       user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.make_backup(payload or {}, user)


@router.get("/api/admin/backups/last-log")
def oficial_backup_last_log(user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.backup_last_log(user)


@router.get("/api/admin/backups/{name}")
def oficial_download_backup(name: str, user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.download_backup(name, user)


@router.delete("/api/admin/backups/{name}")
def oficial_delete_backup(name: str, user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_backup(name, user)


# --- Log de auditoria --------------------------------------------------------------

@router.get("/api/admin/auditlog")
def oficial_auditlog(request: Request, user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.list_audit_log(500, user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    mapped = []
    for r in rows:
        changes_raw = r.get("changes") or {}
        if isinstance(changes_raw, str):
            try:
                changes_raw = json.loads(changes_raw)
            except (ValueError, TypeError):
                changes_raw = {}
        changes = []
        if isinstance(changes_raw, dict):
            for field, value in changes_raw.items():
                if isinstance(value, dict):
                    changes.append({"field": field,
                                    "from": str(value.get("from", value.get("old", ""))),
                                    "to": str(value.get("to", value.get("new", "")))})
                else:
                    changes.append({"field": field, "from": "",
                                    "to": str(value)})
        elif isinstance(changes_raw, list):
            changes = changes_raw
        # O banco guarda "YYYY-MM-DD HH:MM:SS" (UTC); o Vue usa luxon
        # fromISO e mostra "Invalid DateTime" sem o T e o fuso.
        ts = (r.get("timestamp") or "").strip()
        if ts and "T" not in ts:
            ts = ts.replace(" ", "T") + "+00:00"
        mapped.append({
            "id": r.get("id"), "user": r.get("user") or "",
            "operation": r.get("operation") or "",
            "operation_text": r.get("operation_text") or "",
            "target": r.get("target") or "",
            "target_class": r.get("target_class") or "",
            "identifier": r.get("identifier") or "",
            "timestamp": ts,
            "created_at": ts,
            "message": " ".join(x for x in [r.get("operation_text") or r.get("operation"),
                                             r.get("class"), r.get("identifier")]
                                if x),
            "changes": changes,
        })
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("user", "operation"))


# --- Campos personalizados -----------------------------------------------------------

@router.get("/api/admin/vue/custom_fields")
def oficial_vue_custom_fields(user: dict = Depends(require_admin)):
    # Tags conhecidas p/ o select "Linked Media File Tag" (antes {}
    # e o select só tinha a opção de tag personalizada).
    return {
        "autoAssignTypes": {
            "title": "Título", "artist": "Artista", "album": "Álbum",
            "genre": "Gênero", "composer": "Compositor",
            "isrc": "ISRC", "lyrics": "Letra",
            "album_artist": "Artista do álbum", "year": "Ano",
            "track_number": "Número da faixa",
        },
        "autoAssignAliases": {
            "albumartist": "album_artist", "track": "track_number",
            "date": "year",
        },
    }


@router.get("/api/admin/custom_fields")
def oficial_list_custom_fields(request: Request,
                               user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.list_custom_fields(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    mapped = [{
        "id": r["id"], "name": r.get("name"), "short_name": r.get("short_name"),
        "auto_assign": r.get("auto_assign") or "",
        "type": r.get("type") or "text",
        "links": {"self": f"/api/admin/custom_field/{r['id']}"},
    } for r in rows]
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search, keys=("name",))


@router.post("/api/admin/custom_fields")
def oficial_create_custom_field(payload: dict,
                                user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.create_custom_field(payload, user)


@router.get("/api/admin/custom_field/{field_id}")
def oficial_get_custom_field(field_id: int, user: dict = Depends(require_admin)):
    return _row_or_404("custom_fields", field_id, "Campo personalizado")


@router.put("/api/admin/custom_field/{field_id}")
def oficial_update_custom_field(field_id: int, payload: dict,
                                user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.update_custom_field(field_id, payload, user)


@router.delete("/api/admin/custom_field/{field_id}")
def oficial_delete_custom_field(field_id: int,
                                user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_custom_field(field_id, user)


# --- Locais de armazenamento -----------------------------------------------------------

# Pastas reais de cada tipo, relativas à instalação atual: o painel
# se adapta ao servidor onde está, sem caminho fixo de outra máquina.
_STORAGE_DEFAULT_DIRS = {
    "station_media": "stations",
    "station_recordings": "recordings",
    "station_podcasts": "podcasts",
    "backup": "backups",
}


def _storage_default_path(stype: str) -> Path | None:
    sub = _STORAGE_DEFAULT_DIRS.get(stype or "")
    return (BASE / "data" / sub) if sub else None


def _parse_quota(value) -> int | None:
    """Cota do formulário oficial: texto com unidade ('1 GB',
    '500 MB') ou número. Vazio = sem cota definida (None)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 10000 else int(value * 1024 ** 3)
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    import re as _re
    m = _re.match(r"^([\d.]+)\s*([a-zA-Z]{0,2})$", text)
    if not m:
        return None
    amount = float(m.group(1))
    if not m.group(2):
        # Número puro: grande = bytes, pequeno = GB (como o numérico).
        return int(amount) if amount > 10000 else int(amount * 1024 ** 3)
    unit = m.group(2).upper()
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2,
            "GB": 1024 ** 3, "TB": 1024 ** 4}.get(unit)
    if mult is None:
        return None
    return int(amount * mult)


_STORAGE_CAMEL_TO_SNAKE = {
    "storageQuota": None,  # vira quota_bytes via _parse_quota
    "dropboxAppKey": "dropbox_app_key",
    "dropboxAppSecret": "dropbox_app_secret",
    "dropboxAuthToken": "dropbox_token",
    "s3CredentialKey": "s3_key",
    "s3CredentialSecret": "s3_secret",
    "s3Region": "s3_region",
    "s3Version": "s3_version",
    "s3Bucket": "s3_bucket",
    "s3Endpoint": "s3_endpoint",
    "s3UsePathStyle": "s3_path_style",
    "sftpHost": "sftp_host",
    "sftpPort": "sftp_port",
    "sftpUsername": "sftp_user",
    "sftpPassword": "sftp_password",
    "sftpPrivateKey": "sftp_key",
    "sftpPrivateKeyPassPhrase": "sftp_key_pass",
}


def _translate_storage_payload(payload: dict, is_create: bool = False) -> dict:
    """Traduz o formulário oficial (camelCase, cota em texto) para as
    colunas do banco. Sem isso a cota nunca salvava.

    Path/quota que o usuário digitou são respeitados: antes, caminho
    local que ainda não existia era trocado em silêncio pela pasta
    padrão do tipo (editar o path "não salvava"), editar só a cota
    reescrevia o path para o padrão, e cota vazia apagava a cota."""
    out = dict(payload or {})
    quota_raw = None
    quota_seen = False
    for key in ("storageQuota", "storage_quota", "quota"):
        if key in out:
            quota_raw = out.pop(key)
            quota_seen = True
    if quota_seen:
        quota = _parse_quota(quota_raw)
        if quota is not None or is_create:
            out["quota_bytes"] = quota
        # quota vazia numa edição = não mexer na cota guardada
    elif out.get("quota_bytes") is not None:
        out["quota_bytes"] = _parse_quota(out["quota_bytes"])
    for camel, snake in _STORAGE_CAMEL_TO_SNAKE.items():
        if snake and camel in out:
            out[snake] = out.pop(camel)
    if "s3_path_style" in out:
        out["s3_path_style"] = 1 if out["s3_path_style"] else 0
    if (out.get("adapter") or "local") == "local":
        path = str(out.get("path") or "").strip()
        if path:
            # Caminho informado vale como está; cria a pasta se der.
            out["path"] = path
            try:
                Path(path).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        elif is_create:
            default = _storage_default_path(out.get("type") or "")
            if default is not None:
                default.mkdir(parents=True, exist_ok=True)
                out["path"] = str(default)
        else:
            # Edição sem path: não tocar no caminho guardado.
            out.pop("path", None)
    return out


def _human_size(nbytes: int) -> str:
    n = float(nbytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def _dir_size(path: str) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _storage_mapped(row: dict) -> dict:
    """Linha do banco -> formulário oficial (camelCase, cota em
    texto, path guardado). Usado no GET e no retorno de criar/editar:
    antes criar/editar devolvia a linha crua e o formulário relia
    storageQuota/path vazios, parecendo que não salvou."""
    row = dict(row or {})
    for camel, snake in _STORAGE_CAMEL_TO_SNAKE.items():
        if snake:
            row[camel] = row.get(snake)
    row["s3UsePathStyle"] = bool(row.get("s3_path_style"))
    quota = int(row.get("quota_bytes") or 0)
    row["storageQuota"] = _human_size(quota) if quota else ""
    if (row.get("adapter") or "local") == "local" and not row.get("path"):
        default = _storage_default_path(row.get("type") or "")
        if default is not None:
            row["path"] = str(default)
    return row


@router.get("/api/admin/storage_locations")
def oficial_list_storage_locations(request: Request,
                                   user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.list_storage_locations(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    # O Vue filtra por aba (?type=station_media...); sem o filtro cada
    # aba mostrava todos os locais. E sem adapter/uri/stations/espaço
    # as linhas aparecem em branco.
    type_filter = (request.query_params.get("type") or "").strip()
    if type_filter:
        rows = [r for r in rows if (r.get("type") or "") == type_filter]
    conn = get_conn()
    station_cols = {
        "station_media": "media_storage_location_id",
        "station_recordings": "recordings_storage_location_id",
        "station_podcasts": "podcasts_storage_location_id",
    }
    mapped = []
    for r in rows:
        loc_id = r["id"]
        adapter = (r.get("adapter") or "local").lower()
        path = r.get("path") or ""
        col = station_cols.get(r.get("type") or "")
        stations = []
        if col:
            try:
                stations = [s["name"] for s in conn.execute(
                    f"SELECT name FROM stations WHERE {col}=? ORDER BY name",
                    (loc_id,)).fetchall()]
            except Exception:
                stations = []
        # Mostra o caminho GUARDADO: trocar pelo padrão quando ele
        # não existe aqui fazia a edição do path parecer não salvar.
        # Só path vazio cai na pasta padrão do tipo.
        if adapter == "local" and not path:
            _default = _storage_default_path(r.get("type") or "")
            if _default is not None:
                path = str(_default)
        used, total, percent = None, None, None
        if adapter == "local" and path:
            used = _dir_size(path)
            # Total = cota do local (ou cota por rádio × rádios nele),
            # nunca o disco do servidor compartilhado.
            total = int(r.get("quota_bytes") or 0) or \
                station_quota_bytes() * max(1, len(stations))
            percent = round(used / total * 100, 1) if total else 0
        mapped.append({
            "id": loc_id, "type": r.get("type") or "station_media",
            "path": path, "adapter": adapter,
            "uri": path if adapter == "local" else (r.get("path") or ""),
            "stations": stations,
            "storageUsed": _human_size(used) if used is not None else "",
            # A tela mostra "usado / available": available é o total.
            "storageAvailable": _human_size(total) if total else None,
            "storageUsedPercent": percent,
            "quota_bytes": r.get("quota_bytes"),
            "storageQuota": (_human_size(int(r["quota_bytes"]))
                             if r.get("quota_bytes") else ""),
            "is_enabled": True,
            "links": {"self": f"/api/admin/storage_location/{loc_id}"},
        })
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("path", "type"))


@router.post("/api/admin/storage_locations")
def oficial_create_storage_location(payload: dict,
                                    user: dict = Depends(require_admin)):
    import routes as _routes
    row = _routes.create_storage_location(
        _translate_storage_payload(payload, is_create=True), user)
    return _storage_mapped(row)


@router.get("/api/admin/storage_location/{location_id}")
def oficial_get_storage_location(location_id: int,
                                 user: dict = Depends(require_admin)):
    row = dict(_row_or_404("storage_locations", location_id,
                            "Local de armazenamento"))
    return _storage_mapped(row)


@router.put("/api/admin/storage_location/{location_id}")
def oficial_update_storage_location(location_id: int, payload: dict,
                                    user: dict = Depends(require_admin)):
    import routes as _routes
    existing = dict(_row_or_404("storage_locations", location_id,
                                 "Local de armazenamento"))
    merged = {"type": existing.get("type"),
              "adapter": existing.get("adapter"), **(payload or {})}
    row = _routes.update_storage_location(
        location_id, _translate_storage_payload(merged), user)
    return _storage_mapped(row)


@router.delete("/api/admin/storage_location/{location_id}")
def oficial_delete_storage_location(location_id: int,
                                    user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_storage_location(location_id, user)


# --- Relays (admin) ----------------------------------------------------------------------

@router.get("/api/admin/relays/list")
def oficial_list_admin_relays(request: Request,
                              user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.admin_relays(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    # Campos que a tabela oficial lê (name/base_url/
    # is_visible_on_public_pages/created_at/updated_at): antes as
    # linhas apareciam em branco.
    now_iso = datetime.now(timezone.utc).isoformat()
    mapped = [{
        "id": r.get("id"),
        "name": r.get("display_name") or r.get("station_name") or "",
        "display_name": r.get("display_name"),
        "base_url": r.get("url") or "",
        "url": r.get("url"), "station_name": r.get("station_name"),
        "is_public": bool(r.get("is_public")),
        "is_visible_on_public_pages": bool(
            r.get("is_visible_on_public_pages", r.get("is_public"))),
        "created_at": r.get("created_at") or now_iso,
        "updated_at": r.get("updated_at") or now_iso,
        "links": {"self": f"/api/admin/relays/{r.get('id')}"},
    } for r in rows]
    row_count, current, search = _dt_params(request)
    return _dt_page(mapped, row_count, current, search,
                    keys=("display_name", "url", "station_name"))


# --- Logs (admin) --------------------------------------------------------------------------

@router.get("/api/admin/logs")
def oficial_admin_logs(lines: int | None = None,
                       user: dict = Depends(require_admin)):
    # O painel antigo (frontend/js/app.js, viewAdmin) chama
    # /api/admin/logs?lines=200 e espera uma LISTA de {time, message}
    # (sysLogs.map). A página oficial de Logs chama sem parâmetro e
    # espera {globalLogs, stationLogs}. Sem o lines, a lista quebrava
    # o Admin antigo ("sysLogs.map is not a function").
    if lines is not None:
        from logbuffer import last_log_lines
        return last_log_lines(lines)
    conn = get_conn()
    stations = conn.execute(
        "SELECT id, name FROM stations ORDER BY name").fetchall()
    conn.close()
    global_logs = [{
        "key": "server", "name": "Log do servidor", "path": "server.log",
        "tail": True,
        "links": {"self": "/api/admin/logs/server"},
    }]
    station_logs = [{
        "id": s["id"], "name": s["name"],
        "logs": [{
            "key": "events", "name": "Eventos da estação",
            "path": "station_events", "tail": False,
            "links": {"self": f"/api/station/{s['id']}/logs/events"},
        }],
    } for s in stations]
    return {"globalLogs": global_logs, "stationLogs": station_logs}


@router.get("/api/admin/logs/server")
def oficial_admin_logs_server(lines: int = 200, position: int = 0,
                              user: dict = Depends(require_admin)):
    # O StreamingLogView espera ApiLogContents {contents, position, eof}:
    # com a lista que voltava antes, data.contents era undefined e o
    # modal escrevia "undefined" a cada 2,5 s (visto 2026-12-09 20:46 -03).
    from logbuffer import log_lines_since
    contents, pos, eof = log_lines_since(position, lines)
    return {"contents": contents, "position": pos, "eof": eof}


# --- Chaves de API (admin) -------------------------------------------------------------------

@router.get("/api/admin/api-keys")
def oficial_list_admin_api_keys(request: Request,
                                user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.list_api_keys(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    # O Vue lê user.email (objeto) — com string, a coluna Dono ficava
    # vazia e parecia que as chaves não apareciam.
    mapped = [{
        "id": r.get("id"), "user": {"email": r.get("email") or ""},
        "comment": r.get("name") or "",
        "created_at": r.get("created_at"),
        "links": {"self": f"/api/admin/api-key/{r.get('id')}"},
    } for r in rows]
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("user", "comment"))


@router.post("/api/admin/api-keys")
def oficial_create_admin_api_key(payload: dict,
                                 user: dict = Depends(require_admin)):
    import routes as _routes
    payload = dict(payload or {})
    if payload.get("comment") and not payload.get("name"):
        payload["name"] = payload["comment"]
    out = _routes.create_api_key_admin(payload, user)
    if isinstance(out, dict):
        out.setdefault("comment", out.get("name") or "")
        if not out.get("id") and out.get("key"):
            conn = get_conn()
            row = conn.execute("SELECT id FROM api_keys WHERE key=?",
                               (hash_api_key(out["key"]),)).fetchone()
            conn.close()
            if row:
                out["id"] = row["id"]
    return out


@router.delete("/api/admin/api-key/{key_id}")
def oficial_delete_admin_api_key(key_id: int,
                                 user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_api_key_admin(key_id, user)


# --- Funções e permissões ----------------------------------------------------------------------

@router.get("/api/admin/vue/permissions")
def oficial_vue_permissions(user: dict = Depends(require_admin)):
    conn = get_conn()
    stations = {str(s["id"]): s["name"] for s in conn.execute(
        "SELECT id, name FROM stations ORDER BY name").fetchall()}
    conn.close()
    return {
        "stations": stations,
        "globalPermissions": {
            "administer all": "Administrar tudo",
            "view administration": "Ver administração",
            "view system logs": "Ver logs do sistema",
            "administer settings": "Gerenciar configurações",
            "administer api keys": "Gerenciar chaves de API",
            "administer stations": "Gerenciar estações",
            "administer custom fields": "Gerenciar campos personalizados",
            "administer backups": "Gerenciar cópias de segurança",
            "administer storage locations": "Gerenciar locais de armazenamento",
        },
        "stationPermissions": {
            "administer all": "Administrar tudo",
            "view station management": "Ver gerenciamento da estação",
            "view station reports": "Ver relatórios da estação",
            "view station logs": "Ver logs da estação",
            "manage station profile": "Gerenciar perfil",
            "manage station broadcasting": "Gerenciar transmissão",
            "manage station streamers": "Gerenciar DJs/streamers",
            "manage station mounts": "Gerenciar pontos de montagem",
            "manage station remotes": "Gerenciar relés remotos",
            "manage station media": "Gerenciar mídia",
            "delete station media": "Excluir mídia",
            "manage station automation": "Gerenciar automação",
            "manage station web hooks": "Gerenciar web hooks",
            "manage station podcasts": "Gerenciar podcasts",
        },
    }


def _role_mapped(conn, r: dict) -> dict:
    perms = conn.execute(
        "SELECT rp.*, s.name AS station_name FROM role_permissions rp"
        " LEFT JOIN stations s ON s.id=rp.station_id"
        " WHERE rp.role_id=? ORDER BY rp.station_id, rp.action_name",
        (r["id"],)).fetchall()
    glob = [p["action_name"] for p in perms if p["station_id"] is None]
    by_station = {}
    for p in perms:
        if p["station_id"] is None:
            continue
        key = p["station_id"]
        by_station.setdefault(key, {
            "id": key, "station_id": key,
            "station_name": p["station_name"] or str(key),
            "permissions": []})["permissions"].append(p["action_name"])
    return {
        "id": r["id"], "name": r.get("name"),
        "permissions": {"global": glob,
                        "station": list(by_station.values())},
        "links": {"self": f"/api/admin/role/{r['id']}"},
    }


def _save_role_permissions(conn, role_id: int, payload: dict):
    """Grava as permissões do formulário oficial
    {permissions: {global: [...], station: [{id, permissions: [...]}]}}."""
    perms = (payload or {}).get("permissions") or {}
    if not isinstance(perms, dict):
        return
    conn.execute("DELETE FROM role_permissions WHERE role_id=?", (role_id,))
    for action in perms.get("global") or []:
        conn.execute(
            "INSERT OR IGNORE INTO role_permissions"
            " (role_id, station_id, action_name) VALUES (?,NULL,?)",
            (role_id, action))
    for entry in perms.get("station") or []:
        if not isinstance(entry, dict):
            continue
        sid = entry.get("id") or entry.get("station_id")
        if not sid:
            continue
        for action in entry.get("permissions") or []:
            conn.execute(
                "INSERT OR IGNORE INTO role_permissions"
                " (role_id, station_id, action_name) VALUES (?,?,?)",
                (role_id, int(sid), action))


@router.get("/api/admin/roles")
def oficial_list_roles(request: Request, user: dict = Depends(require_admin)):
    import routes as _routes
    rows = _routes.list_roles(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    conn = get_conn()
    mapped = [_role_mapped(conn, r) for r in rows]
    conn.close()
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("name",))


@router.post("/api/admin/roles")
def oficial_create_role(payload: dict, user: dict = Depends(require_admin)):
    import routes as _routes
    row = _routes.create_role(payload, user)
    conn = get_conn()
    _save_role_permissions(conn, row["id"], payload)
    conn.commit()
    out = _role_mapped(conn, row)
    conn.close()
    return out


@router.get("/api/admin/role/{role_id}")
def oficial_get_role(role_id: int, user: dict = Depends(require_admin)):
    # Sem esta rota o formulário de edição abria vazio com erro
    # (links.self aponta para cá).
    row = dict(_row_or_404("roles", role_id, "Função"))
    conn = get_conn()
    out = _role_mapped(conn, row)
    conn.close()
    return out


@router.put("/api/admin/role/{role_id}")
def oficial_update_role(role_id: int, payload: dict,
                        user: dict = Depends(require_admin)):
    _row_or_404("roles", role_id, "Função")
    conn = get_conn()
    if payload.get("name"):
        conn.execute("UPDATE roles SET name=? WHERE id=?",
                     (payload["name"], role_id))
    if "permissions" in (payload or {}):
        _save_role_permissions(conn, role_id, payload)
    conn.commit()
    row = dict(conn.execute("SELECT * FROM roles WHERE id=?",
                            (role_id,)).fetchone())
    out = _role_mapped(conn, row)
    conn.close()
    return out


@router.delete("/api/admin/role/{role_id}")
def oficial_delete_role(role_id: int, user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_role(role_id, user)


@router.get("/api/admin/permissions/actions")
def oficial_permissions_actions(user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.list_permission_actions(user)


@router.get("/api/admin/roles/{role_id}/permissions")
def oficial_role_permissions(role_id: int, user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.list_role_permissions(role_id, user)


@router.post("/api/admin/roles/{role_id}/permissions")
def oficial_set_role_permissions(role_id: int, payload: dict,
                                 user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.add_role_permission(role_id, payload, user)


@router.delete("/api/admin/permissions/{permission_id}")
def oficial_delete_permission(permission_id: int,
                              user: dict = Depends(require_admin)):
    import routes as _routes
    return _routes.delete_role_permission(permission_id, user)


# --- Estatísticas do servidor -------------------------------------------------

def _readable(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def _cgroup_value(path: str) -> int | None:
    """Lê um valor em bytes de um arquivo do cgroup (v2 ou v1)."""
    try:
        with open(path) as f:
            raw = f.read().strip()
        if raw in ("max", ""):
            return None
        return int(raw)
    except Exception:
        return None


def _cgroup_stat(path: str) -> dict:
    out = {}
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    try:
                        out[parts[0]] = int(parts[1])
                    except ValueError:
                        pass
    except Exception:
        pass
    return out


def _cpu_stats():
    # Uso de CPU do CONTAINER (cgroup), não do hospedeiro: /proc/stat e
    # os.getloadavg() são do host — num sandbox, mostravam 377 GB de RAM
    # e 27,9% de CPU do host. O painel oficial espera os valores como
    # número em string SEM "%" (o Vue acrescenta o "%"); com "%" a barra
    # ficava com largura inválida ("27.9%%") e o uso não aparecia certo.
    try:
        cpus = None
        try:
            with open("/sys/fs/cgroup/cpu.max") as f:
                quota, period = f.read().split()
            if quota != "max":
                cpus = max(1.0, int(quota) / int(period))
        except Exception:
            pass
        if cpus is None:
            cpus = float(os.cpu_count() or 1)

        def _usage_usec():
            st = _cgroup_stat("/sys/fs/cgroup/cpu.stat")
            if "usage_usec" in st:
                return st["usage_usec"]
            try:
                with open("/sys/fs/cgroup/cpuacct/cpuacct.usage") as f:
                    return int(f.read().strip()) // 1000
            except Exception:
                return None

        u0 = _usage_usec()
        t0 = time.monotonic()
        time.sleep(0.25)
        u1 = _usage_usec()
        t1 = time.monotonic()
        if u0 is not None and u1 is not None and t1 > t0:
            usage = max(0.0, min(100.0, ((u1 - u0) / 1e6) / ((t1 - t0) * cpus) * 100))
        else:
            usage = 0.0
        return {
            "total": {"name": "Total", "usage": f"{usage:.1f}",
                      "idle": f"{100.0 - usage:.1f}",
                      "io_wait": "0", "steal": "0"},
            "cores": [],
            "load": list(os.getloadavg()),
        }
    except Exception:
        return {"total": {"name": "Total", "usage": "0", "idle": "100",
                          "io_wait": "0", "steal": "0"},
                "cores": [], "load": [0, 0, 0]}


def _mem_stats():
    # Memória do CONTAINER (cgroup v2/v1), não do hospedeiro: /proc/meminfo
    # é do host (num sandbox, 377 GB). Sem cgroup (VPS/máquina), cai para
    # o /proc/meminfo. O painel oficial também lê cached/buffers/etc. —
    # sem eles o "Em Cache" ficava em branco.
    def _mem_shape(total, free, used, cached, buffers=0, shmem=0,
                   sreclaim=0):
        return {"total_bytes": str(total),
                "total_readable": _readable(total),
                "free_bytes": str(free),
                "free_readable": _readable(free),
                "buffers_bytes": str(buffers),
                "buffers_readable": _readable(buffers),
                "cached_bytes": str(cached),
                "cached_readable": _readable(cached),
                "sReclaimable_bytes": str(sreclaim),
                "sReclaimable_readable": _readable(sreclaim),
                "shmem_bytes": str(shmem),
                "shmem_readable": _readable(shmem),
                "used_bytes": str(used),
                "used_readable": _readable(used)}

    # cgroup v2
    total = _cgroup_value("/sys/fs/cgroup/memory.max")
    current = _cgroup_value("/sys/fs/cgroup/memory.current")
    if total is None:
        # cgroup v1
        total = _cgroup_value(
            "/sys/fs/cgroup/memory/memory.limit_in_bytes")
        current = _cgroup_value(
            "/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if total is not None and current is not None:
        if total > (1 << 62):  # sem limite: usa o host
            total = None
        else:
            st = _cgroup_stat("/sys/fs/cgroup/memory.stat")
            cached = st.get("file", st.get("cache", st.get("total_cache", 0)))
            shmem = st.get("shmem", 0)
            used = max(0, current - cached)
            free = max(0, total - current)
            mem = _mem_shape(total, free, used, cached, 0, shmem, 0)
            return mem, _mem_shape(0, 0, 0, 0)
    # Sem cgroup: /proc/meminfo (VPS/máquina — host = servidor).
    mem = {"MemTotal": 0, "MemFree": 0, "MemAvailable": 0, "Buffers": 0,
           "Cached": 0, "Shmem": 0, "SReclaimable": 0,
           "SwapTotal": 0, "SwapFree": 0}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in mem:
                    mem[key] = int(value.split()[0]) * 1024
    except Exception:
        pass
    total = mem["MemTotal"]
    free = mem["MemAvailable"] or mem["MemFree"]
    used = max(0, total - free)
    return (_mem_shape(total, free, used, mem["Cached"], mem["Buffers"],
                       mem["Shmem"], mem["SReclaimable"]),
            _mem_shape(mem["SwapTotal"], mem["SwapFree"],
                       max(0, mem["SwapTotal"] - mem["SwapFree"]), 0))


@router.get("/api/admin/server/stats")
def oficial_server_stats(user: dict = Depends(require_admin)):
    memory, swap = _mem_stats()
    # Página de sistema do admin: disco real do servidor inteiro.
    # (Nas telas da rádio vale a cota de 20 GB, ver station_quota.)
    disk = shutil.disk_usage("/")
    disk_shape = {"total_bytes": str(disk.total),
                  "total_readable": _readable(disk.total),
                  "free_bytes": str(disk.free),
                  "free_readable": _readable(disk.free),
                  "used_bytes": str(disk.used),
                  "used_readable": _readable(disk.used)}
    network = []
    try:
        with open("/proc/net/dev") as f:
            for line in f:
                if ":" not in line:
                    continue
                name, rest = line.split(":", 1)
                name = name.strip()
                if name == "lo":
                    continue
                vals = rest.split()
                if len(vals) < 16:
                    continue
                def _section(rx: bool):
                    b = vals[0] if rx else vals[8]
                    return {"speed_bytes": b,
                            "speed_readable": _readable(int(b)),
                            "packets": vals[1] if rx else vals[9],
                            "errs": vals[2] if rx else vals[10],
                            "drop": vals[3] if rx else vals[11],
                            "fifo": vals[4] if rx else vals[12],
                            "frame": vals[5] if rx else vals[13],
                            "carrier": "0" if rx else vals[14],
                            "compressed": vals[6] if rx else vals[15]}
                network.append({"interface_name": name,
                                "received": _section(True),
                                "transmitted": _section(False)})
    except Exception:
        pass
    return {"cpu": _cpu_stats(), "memory": memory, "swap": swap,
            "disk": disk_shape, "network": network}


@router.get("/api/admin/services")
def oficial_services(user: dict = Depends(require_admin)):
    services = [{"name": "Servidor web (Python)",
                 "description": "Painel e API (FastAPI)",
                 "running": True,
                 "links": {"self": "/api/admin/services/web"}}]
    conn = get_conn()
    stations = conn.execute(
        "SELECT id, name, short_name, is_enabled FROM stations").fetchall()
    conn.close()
    # Só CONSULTA o registro: get_broadcaster criaria/iniciaria o
    # broadcaster de estação parada só por abrir a página.
    any_autodj = False
    try:
        from broadcast import _broadcasters
        enabled_ids = {s["id"] for s in stations if s["is_enabled"]}
        any_autodj = any(
            getattr(b, "running", False)
            for sid, b in list(_broadcasters.items())
            if sid in enabled_ids)
    except Exception:
        pass
    services.append({"name": "AutoDJ", "description": "Tocador das estações",
                     "running": any_autodj,
                     "links": {"self": "/api/admin/services/autodj"}})
    try:
        import subprocess
        hls = subprocess.run(["pgrep", "-f", "hls"],
                             capture_output=True).returncode == 0
    except Exception:
        hls = False
    services.append({"name": "HLS", "description": "Transmissão HLS",
                     "running": hls,
                     "links": {"self": "/api/admin/services/hls"}})
    try:
        from sftp_server import status as _sftp_status
        sftp_running = bool(_sftp_status().get("running"))
    except Exception:
        sftp_running = False
    services.append({"name": "SFTP", "description": "Envio de arquivos (porta 2022)",
                     "running": sftp_running,
                     "links": {"self": "/api/admin/services/sftp"}})
    return services


@router.post("/api/admin/send-test-message")
def oficial_send_test_message(payload: dict,
                              user: dict = Depends(require_admin)):
    """Mensagem de teste de verdade: e-mail pelo SMTP configurado."""
    email = str((payload or {}).get("email") or "").strip()
    if not email or "@" not in email:
        raise HTTPException(400, "Informe o e-mail de destino do teste.")
    from webhooks import send_mail
    try:
        send_mail(email, "Mensagem de teste — Troço Rádios",
                  "Esta é uma mensagem de teste do painel Troço Rádios. "
                  "Se você recebeu, o envio de e-mail está funcionando.")
    except Exception as exc:
        raise HTTPException(502, f"Falha ao enviar o teste: {exc}")
    _audit(user, "update", "Settings", "send-test-message",
           {"email": email})
    return {"success": True,
            "message": f"Mensagem de teste enviada para {email}."}


# --- Tokens de login (link mágico) ----------------------------------------------

def _ensure_login_tokens_table():
    conn = get_conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS login_tokens ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,"
        " token_hash TEXT, comment TEXT, type TEXT,"
        " expires_at INTEGER, created_at INTEGER)")
    conn.commit()
    conn.close()


@router.get("/api/admin/login_tokens")
def oficial_list_login_tokens(request: Request,
                              user: dict = Depends(require_admin)):
    _ensure_login_tokens_table()
    conn = get_conn()
    rows = conn.execute(
        "SELECT lt.*, u.email FROM login_tokens lt"
        " LEFT JOIN users u ON u.id=lt.user_id ORDER BY lt.id DESC").fetchall()
    conn.close()
    mapped = [{
        "id": r["id"], "user": r["email"] or str(r["user_id"]),
        "comment": r["comment"] or "", "type": r["type"] or "login",
        "expires_at": r["expires_at"], "created_at": r["created_at"],
        "links": {"self": f"/api/admin/login_token/{r['id']}"},
    } for r in rows]
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("user", "comment"))


@router.post("/api/admin/login_tokens")
def oficial_create_login_token(payload: dict,
                               user: dict = Depends(require_admin)):
    import hashlib
    import secrets
    _ensure_login_tokens_table()
    target = payload.get("user")
    conn = get_conn()
    if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
        row = conn.execute("SELECT * FROM users WHERE id=?", (int(target),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM users WHERE email=?",
                           (target or "",)).fetchone()
    if row is None:
        conn.close()
        raise HTTPException(404, "Usuário não encontrado")
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    expires_minutes = int(payload.get("expires_minutes") or 60)
    expires_at = int(time.time()) + expires_minutes * 60
    cur = conn.execute(
        "INSERT INTO login_tokens (user_id, token_hash, comment, type,"
        " expires_at, created_at) VALUES (?,?,?,?,?,?)",
        (row["id"], token_hash, payload.get("comment") or "",
         payload.get("type") or "login", expires_at, int(time.time())))
    conn.commit()
    conn.close()
    return {"id": cur.lastrowid, "user": row["email"],
            "comment": payload.get("comment") or "",
            "token": token,
            "login_url": f"/login?token={token}",
            "expires_at": expires_at}


@router.delete("/api/admin/login_token/{token_id}")
def oficial_delete_login_token(token_id: int,
                               user: dict = Depends(require_admin)):
    _ensure_login_tokens_table()
    conn = get_conn()
    conn.execute("DELETE FROM login_tokens WHERE id=?", (token_id,))
    conn.commit()
    conn.close()
    return {"success": True}


# --- Depuração ----------------------------------------------------------------------

@router.get("/api/admin/debug/sync-tasks")
def oficial_debug_sync_tasks(user: dict = Depends(require_admin)):
    return []


@router.get("/api/admin/debug/queues")
def oficial_debug_queues(user: dict = Depends(require_admin)):
    conn = get_conn()
    media_count = conn.execute(
        "SELECT COUNT(*) FROM station_queue WHERE is_played=0").fetchone()[0]
    conn.close()
    return [
        {"name": "high_priority", "count": 0, "url": "/api/admin/debug/queues/high_priority"},
        {"name": "normal_priority", "count": 0, "url": "/api/admin/debug/queues/normal_priority"},
        {"name": "low_priority", "count": 0, "url": "/api/admin/debug/queues/low_priority"},
        {"name": "media", "count": media_count, "url": "/api/admin/debug/queues/media"},
        {"name": "backup", "count": 0, "url": "/api/admin/debug/queues/backup"},
    ]


@router.get("/api/admin/debug/stations")
def oficial_debug_stations(user: dict = Depends(require_admin)):
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, name, short_name, is_enabled FROM stations ORDER BY name").fetchall()
    conn.close()
    # URLs dos botões de depuração por estação (antes ausentes:
    # clicar chamava PUT undefined).
    return [{"id": r["id"], "name": r["name"], "short_name": r["short_name"],
             "is_enabled": bool(r["is_enabled"]),
             "clearQueueUrl": f"/api/admin/debug/stations/{r['id']}/clear-queue",
             "getNextSongUrl": f"/api/admin/debug/stations/{r['id']}/get-next-song",
             "getNowPlayingUrl": f"/api/admin/debug/stations/{r['id']}/get-now-playing",
             "clearComputedAutoCueUrl": f"/api/admin/debug/stations/{r['id']}/clear-computed-autocue",
             "syncMediaAllowEmptyStorageUrl": f"/api/admin/debug/stations/{r['id']}/sync-media"}
            for r in rows]


@router.put("/api/admin/debug/stations/{station_id}/clear-queue")
@router.post("/api/admin/debug/stations/{station_id}/clear-queue")
def oficial_debug_station_clear_queue(station_id: int,
                                      user: dict = Depends(require_admin)):
    _station_or_404(station_id)
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM station_queue WHERE station_id=? AND is_played=0",
        (station_id,))
    conn.commit()
    conn.close()
    _audit(user, "delete", "StationQueue", station_id,
           {"removed": cur.rowcount})
    return {"success": True,
            "message": f"{cur.rowcount} item(ns) removido(s) da fila da estação."}


@router.put("/api/admin/debug/stations/{station_id}/get-next-song")
@router.post("/api/admin/debug/stations/{station_id}/get-next-song")
def oficial_debug_station_next_song(station_id: int,
                                    user: dict = Depends(require_admin)):
    _station_or_404(station_id)
    try:
        from autodj import get_current_next
        nxt = get_current_next(station_id)
    except Exception:
        nxt = None
    return {"success": True, "logs": [{
        "datetime": datetime.now(timezone.utc).isoformat(),
        "channel": "debug", "level": 200,
        "message": f"Próxima música: {nxt or 'nenhuma na fila'}",
        "context": [], "extra": [], "formatted": str(nxt or "")}]}


@router.put("/api/admin/debug/stations/{station_id}/get-now-playing")
@router.post("/api/admin/debug/stations/{station_id}/get-now-playing")
def oficial_debug_station_now_playing(station_id: int,
                                      user: dict = Depends(require_admin)):
    _station_or_404(station_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT title, artist, started_at, listeners FROM now_playing"
        " WHERE station_id=?", (station_id,)).fetchone()
    conn.close()
    msg = (f"{row['artist']} - {row['title']} (desde {row['started_at']},"
           f" {row['listeners']} ouvinte(s))" if row
           else "Nada tocando agora nesta estação.")
    return {"success": True, "logs": [{
        "datetime": datetime.now(timezone.utc).isoformat(),
        "channel": "debug", "level": 200, "message": msg,
        "context": [], "extra": [], "formatted": msg}]}


@router.put("/api/admin/debug/stations/{station_id}/clear-computed-autocue")
@router.post("/api/admin/debug/stations/{station_id}/clear-computed-autocue")
def oficial_debug_station_clear_autocue(station_id: int,
                                        user: dict = Depends(require_admin)):
    _station_or_404(station_id)
    conn = get_conn()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(media)")}
    sets = [f"{c}=NULL" for c in
            ("cue_in", "cue_out", "fade_in", "fade_out",
             "length_override") if c in cols]
    removed = 0
    if sets:
        cur = conn.execute(
            f"UPDATE media SET {', '.join(sets)} WHERE station_id=?",
            (station_id,))
        removed = cur.rowcount
        conn.commit()
    conn.close()
    _audit(user, "update", "Station", station_id,
           {"clear_computed_autocue": removed})
    return {"success": True,
            "message": f"Valores calculados do AutoCue limpos em {removed} mídia(s)."}


@router.put("/api/admin/debug/stations/{station_id}/sync-media")
@router.post("/api/admin/debug/stations/{station_id}/sync-media")
def oficial_debug_station_sync_media(station_id: int,
                                     user: dict = Depends(require_admin)):
    # Sincroniza disco <-> banco da estação: importa áudio novo da
    # pasta media e remove do banco mídia cujo arquivo sumiu (é o
    # botão "allow empty storage": se a pasta estiver vazia, remove
    # tudo — por isso o oficial pede confirmação).
    station = _station_or_404(station_id)
    from autodj import AUDIO_EXTS, import_media_file, media_dir
    folder = media_dir(station["short_name"])
    on_disk = {}
    for path in folder.rglob("*"):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTS:
            on_disk[str(path)] = path
    conn = get_conn()
    rows = [dict(r) for r in conn.execute(
        "SELECT id, path, filename FROM media WHERE station_id=?",
        (station_id,)).fetchall()]
    conn.close()
    known = set()
    removed = 0
    for row in rows:
        rel = str(row.get("path") or "")
        match = None
        for full in on_disk:
            if full == rel or full.endswith("/" + str(row.get("filename") or "")):
                match = full
                break
        if match:
            known.add(match)
        else:
            conn = get_conn()
            conn.execute("DELETE FROM playlist_media WHERE media_id=?",
                         (row["id"],))
            conn.execute("DELETE FROM media WHERE id=?", (row["id"],))
            conn.commit()
            conn.close()
            removed += 1
    imported = 0
    for full, path in on_disk.items():
        if full in known:
            continue
        try:
            import_media_file(station, path)
            imported += 1
        except Exception:
            pass
    _audit(user, "update", "Station", station_id,
           {"sync_media_imported": imported, "sync_media_removed": removed})
    return {"success": True,
            "message": f"Sincronização concluída: {imported} importada(s),"
                       f" {removed} removida(s) do banco."}


@router.put("/api/admin/debug/clear-cache")
@router.post("/api/admin/debug/clear-cache")
def oficial_debug_clear_cache(user: dict = Depends(require_admin)):
    try:
        from routes import _NP_DISPLAY_CACHE
        _NP_DISPLAY_CACHE.clear()
    except Exception:
        pass
    _audit(user, "update", "Debug", "clear-cache")
    return {"success": True, "message": "Cache limpo."}


@router.put("/api/admin/debug/clear-queue")
@router.post("/api/admin/debug/clear-queue")
def oficial_debug_clear_queue(user: dict = Depends(require_admin)):
    conn = get_conn()
    cur = conn.execute("DELETE FROM station_queue WHERE is_played=0")
    conn.commit()
    conn.close()
    _audit(user, "delete", "StationQueue", "all",
           {"removed": cur.rowcount})
    return {"success": True, "message": f"{cur.rowcount} item(ns) removido(s) da fila."}


# --- Atualizações ---------------------------------------------------------------------

@router.get("/api/admin/vue/updates")
def oficial_vue_updates(user: dict = Depends(require_admin)):
    import routes as _routes
    settings = _settings()
    info = _routes.admin_updates(user)
    latest = info.get("latest") or {}
    return {
        "releaseChannel": settings.get("release_channel", "stable"),
        "enableWebUpdates": True,
        "initialUpdateInfo": {
            "current_release": info.get("version"),
            "latest_release": latest.get("sha", "")[:7] or None,
            "needs_release_update": info.get("needs_release_update",
                                             False),
            "needs_rolling_update": False,
            "rolling_updates_available": 0,
            "can_switch_to_stable": True,
        },
    }


# --- Assets personalizados (admin) ------------------------------------------------------

def _admin_asset_path(kind: str):
    dest_dir = BASE / "data" / "branding"
    existing = [dest_dir / f"admin-{kind}{ext}" for ext in
                (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico")]
    existing = [c for c in existing if c.exists()]
    return max(existing, key=lambda c: c.stat().st_mtime) if existing else None


@router.get("/api/admin/custom_assets/{kind}")
def oficial_admin_get_custom_asset(kind: str,
                                   user: dict = Depends(require_admin)):
    path = _admin_asset_path(kind)
    if path is not None:
        return {"hasRecord": True,
                "url": f"/api/admin/custom_assets/{kind}/file"
                       f"?v={int(path.stat().st_mtime)}"}
    settings = _settings()
    url = settings.get(f"admin_custom_{kind}_url")
    return {"hasRecord": bool(url), "url": url or None}


@router.post("/api/admin/custom_assets/{kind}")
async def oficial_admin_post_custom_asset(kind: str, file: UploadFile = File(...),
                                         user: dict = Depends(require_admin)):
    if kind not in ("background", "album_art", "browser_icon"):
        raise HTTPException(404, "Tipo de asset desconhecido")
    ext = Path(file.filename or "asset.png").suffix.lower() or ".png"
    if ext not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"}:
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, GIF, WebP ou ICO)")
    data = await file.read()
    if ext == ".ico":
        if not data.startswith(b"\x00\x00\x01\x00") or len(data) > 5 * 1024 * 1024:
            raise HTTPException(400, "Arquivo .ico inválido ou acima de 5 MB")
    else:
        _check_image(data, limit=5 * 1024 * 1024)
    dest_dir = BASE / "data" / "branding"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"admin-{kind}{ext}"
    tmp = dest_dir / f".upload-admin-{kind}{ext}"
    tmp.write_bytes(data)
    tmp.replace(dest)
    for old in dest_dir.glob(f"admin-{kind}.*"):
        if old.is_file() and old != dest:
            old.unlink(missing_ok=True)
    url = f"/api/admin/custom_assets/{kind}/file"
    _save_settings({f"admin_custom_{kind}_url": url})
    return {"hasRecord": True, "url": f"{url}?v={int(dest.stat().st_mtime)}"}


@router.get("/api/admin/custom_assets/{kind}/file")
def oficial_admin_get_custom_asset_file(kind: str):
    path = _admin_asset_path(kind)
    if path is None:
        raise HTTPException(404, "Asset não encontrado")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@router.delete("/api/admin/custom_assets/{kind}")
def oficial_admin_delete_custom_asset(kind: str,
                                      user: dict = Depends(require_admin)):
    dest_dir = BASE / "data" / "branding"
    for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"):
        path = dest_dir / f"admin-{kind}{ext}"
        if path.exists():
            path.unlink()
    _save_settings({f"admin_custom_{kind}_url": ""})
    return {"hasRecord": False, "url": None}


# --- Serviços proprietários / não instalados ----------------------------------------------

def _not_installed(name: str):
    return {"is_installed": False, "version": None,
            "message": f"{name} não está instalado nesta versão leve."}


@router.get("/api/admin/acme")
def oficial_acme(user: dict = Depends(require_admin)):
    return {"is_installed": False,
            "message": "ACME/Let's Encrypt é gerenciado fora do painel nesta versão leve."}


@router.put("/api/admin/acme")
def oficial_acme_generate(user: dict = Depends(require_admin)):
    # Botão "Generate/Renew Certificate": sem ACME nesta instalação
    # (TLS vem do túnel/proxy), erro honesto em vez de 405/sucesso falso.
    raise HTTPException(
        501, "Let's Encrypt não está disponível nesta instalação: o "
             "HTTPS é gerenciado fora do painel (túnel/proxy).")


@router.get("/api/admin/rsas")
def oficial_rsas(user: dict = Depends(require_admin)):
    return _not_installed("RSAS")


@router.get("/api/admin/rsas/license")
def oficial_rsas_license(user: dict = Depends(require_admin)):
    return {"license": None, "is_installed": False}


@router.get("/api/admin/shoutcast")
def oficial_shoutcast(user: dict = Depends(require_admin)):
    return _not_installed("Shoutcast DNAS")


@router.get("/api/admin/stereo_tool")
def oficial_admin_stereo_tool(user: dict = Depends(require_admin)):
    # Sem o binário proprietário: o pós-processamento "Stereo Tool"
    # roda como cadeia FFmpeg equivalente no encoder único de cada
    # estação que ativar (ver broadcast.station_processing_filter).
    # Licença/.sts não são executados.
    return {"is_installed": True, "version": None,
            "engine": "ffmpeg-equivalent", "sts_executed": False,
            "message": ("Stereo Tool via equivalente FFmpeg no "
                        "encoder de cada estação (Editar > AutoDJ > "
                        "Pós-processamento). O binário/licença/.sts "
                        "proprietários não são executados.")}


# --- Conta (aliases /api/frontend/account/*) ------------------------------------------------

@router.get("/api/frontend/account/api-keys")
def oficial_account_api_keys(request: Request,
                             user: dict = Depends(get_current_user)):
    import routes as _routes
    rows = _routes.list_own_api_keys(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    # As linhas trazem `name` (não `comment`): sem isso a descrição
    # vinha sempre vazia na página da conta.
    mapped = [{
        "id": r.get("id"), "comment": r.get("name") or "",
        "created_at": r.get("created_at"),
        "links": {"self": f"/api/frontend/account/api-key/{r.get('id')}"},
    } for r in rows]
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("comment",))


@router.post("/api/frontend/account/api-keys")
def oficial_account_create_api_key(payload: dict,
                                   user: dict = Depends(get_current_user)):
    import routes as _routes
    payload = dict(payload or {})
    if payload.get("comment") and not payload.get("name"):
        payload["name"] = payload["comment"]
    out = _routes.create_own_api_key(payload, user)
    if isinstance(out, dict):
        # routes.create_own_api_key já devolve o id real; o fallback
        # abaixo (busca pelo hash) cobre resposta sem id.
        if not out.get("id") and out.get("key"):
            conn = get_conn()
            row = conn.execute(
                "SELECT id, created_at FROM api_keys WHERE key=?"
                " AND user_id=?",
                (hash_api_key(out["key"]), user["id"])).fetchone()
            conn.close()
            if row:
                out["id"] = row["id"]
                out.setdefault("created_at", row["created_at"])
        out.setdefault("comment", out.get("name") or "")
    return out


@router.delete("/api/frontend/account/api-key/{key_id}")
def oficial_account_delete_api_key(key_id: int,
                                   user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.delete_own_api_key(key_id, user)


@router.get("/api/frontend/account/passkeys")
def oficial_account_passkeys(request: Request,
                             user: dict = Depends(get_current_user)):
    import routes as _routes
    rows = _routes.list_passkeys(user)
    internal = request.query_params.get("internal") == "true"
    if not internal:
        return rows
    mapped = [{
        "id": r.get("id"), "name": r.get("name") or r.get("display_name") or "",
        "created_at": r.get("created_at"),
        "links": {"self": f"/api/frontend/account/passkey/{r.get('id')}"},
    } for r in rows]
    row_count, current, search = _dt_params(request, default_row_count=0)
    return _dt_page(mapped, row_count, current, search, keys=("name",))


@router.delete("/api/frontend/account/passkey/{passkey_id}")
def oficial_account_delete_passkey(passkey_id: int,
                                   user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.delete_passkey(passkey_id, user)


@router.post("/api/frontend/account/password")
def oficial_account_password(payload: dict,
                             user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.change_password(payload, user)


@router.get("/api/frontend/account/two-factor")
def oficial_account_two_factor(user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.get_2fa(user)


@router.post("/api/frontend/account/two-factor/setup")
def oficial_account_2fa_setup(payload: dict = None,
                              user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.setup_2fa(payload or {}, user)


@router.put("/api/frontend/account/two-factor")
def oficial_account_2fa_put(payload: dict = None,
                            user: dict = Depends(get_current_user)):
    # Fluxo do Vue oficial: PUT sem secret = setup (exige a senha no
    # corpo); PUT com {secret, otp} = confirmar e ligar.
    import routes as _routes
    payload = payload or {}
    if payload.get("secret") or payload.get("otp") or payload.get("code"):
        return _routes.enable_2fa(payload, user)
    return _routes.setup_2fa(payload, user)


@router.delete("/api/frontend/account/two-factor")
async def oficial_account_2fa_delete(request: Request,
                                     user: dict = Depends(get_current_user)):
    import routes as _routes
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    return _routes.disable_2fa(payload or {}, user)


@router.post("/api/frontend/account/two-factor/enable")
def oficial_account_2fa_enable(payload: dict,
                               user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.enable_2fa(payload, user)


@router.post("/api/frontend/account/two-factor/disable")
def oficial_account_2fa_disable(payload: dict,
                                user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.disable_2fa(payload, user)


@router.post("/api/frontend/account/webauthn/register")
def oficial_account_webauthn_register(request: Request, payload: dict,
                                      user: dict = Depends(get_current_user)):
    import routes as _routes
    return _routes.passkey_register_options(request, payload, user)


# --- Controle global -------------------------------------------------------------------------

@router.post("/api/frontend/restart")
def oficial_global_restart(user: dict = Depends(require_admin)):
    import routes as _routes
    conn = get_conn()
    ids = [r["id"] for r in conn.execute("SELECT id FROM stations").fetchall()]
    conn.close()
    for sid in ids:
        try:
            _routes.restart_station(sid, user)
        except Exception:
            pass
    return {"success": True, "message": "Todas as estações reiniciadas."}


@router.post("/api/frontend/start")
def oficial_global_start(user: dict = Depends(require_admin)):
    import routes as _routes
    conn = get_conn()
    ids = [r["id"] for r in conn.execute("SELECT id FROM stations").fetchall()]
    conn.close()
    for sid in ids:
        try:
            _routes.start_station(sid, user)
        except Exception:
            pass
    return {"success": True, "message": "Todas as estações iniciadas."}


@router.post("/api/frontend/stop")
def oficial_global_stop(user: dict = Depends(require_admin)):
    conn = get_conn()
    conn.execute("UPDATE stations SET is_enabled=0")
    conn.execute("DELETE FROM now_playing")
    conn.commit()
    conn.close()
    return {"success": True, "message": "Todas as estações paradas."}


@router.post("/api/nowplaying/update")
def oficial_nowplaying_update(payload: dict,
                              user: dict = Depends(get_current_user)):
    import routes as _routes
    station_id = payload.get("station_id") or payload.get("station")
    if not station_id:
        raise HTTPException(400, "station_id é obrigatório")
    return _routes.update_now_playing_metadata(int(station_id), payload, user)
