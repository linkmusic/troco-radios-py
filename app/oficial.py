"""Páginas do frontend oficial do AzuraCast (Vue) servidas pelo motor Python.

O login oficial é um form HTML comum (POST form-encoded na própria URL),
não uma chamada JSON — por isso ele vive aqui como rota de página, e não
no /api. O painel (dashboard) é um SPA com roteador em modo history, então
o mesmo shell serve /dashboard, /profile, /admin/* e /station/*.

Autenticação: o Vue não manda Authorization; ele usa o cookie de sessão
`azura_token`, como o AzuraCast original. O token é o mesmo api_key do
nosso /api/login, só entregue por cookie.
"""

import html as _html
import json
import threading
import time as _time
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from auth import (GLOBAL_PERMISSIONS, STATION_PERMISSIONS,
                  get_or_create_api_token, get_user_by_token,
                  revoke_api_token, user_permissions,
                  verify_password)
from database import (analytics_level, client_ip_from_request,
                      get_conn, get_settings, setting_bool)
from i18n import (COOKIE_NAME as LOCALE_COOKIE, SUPPORTED_LOCALES,
                  html_lang, locale_globals, resolve_locale, translate)

BASE = Path(__file__).resolve().parent.parent
LOGIN_FILE = BASE / "frontend" / "oficial" / "index.html"

router = APIRouter()

COOKIE_NAME = "azura_token"



def _user_from_request(request: Request):
    token = request.cookies.get(COOKIE_NAME) or ""
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
    return get_user_by_token(token) if token else None


def _permissions(user):
    # Fonte única em auth.user_permissions (inclui o papel principal
    # users.role_id, que esta cópia ignorava, e não promove permissão
    # de estação sem station_id a global).
    return user_permissions(user)


def _login_html(error: str | None = None, locale: str = "pt_BR") -> str:
    text = LOGIN_FILE.read_text(encoding="utf-8")
    _g = locale_globals(locale)
    text = text.replace('lang="pt-BR"', f'lang="{html_lang(locale)}"', 1)
    text = text.replace("locale: 'pt_BR'", f"locale: '{_g['locale']}'")
    text = text.replace("localeShort: 'pt'",
                        f"localeShort: '{_g['localeShort']}'")
    text = text.replace("localeWithDashes: 'pt-BR'",
                        f"localeWithDashes: '{_g['localeWithDashes']}'")
    text = text.replace(
        "Painel da rádio — Troço Rádios.",
        translate(locale, "panel_description") + " — Troço Rádios.")
    # Seletor de idioma do login: todos os idiomas do oficial.
    _options = "".join(
        f'<option value="{code}"'
        + (" selected" if code == locale else "")
        + f'>{label}</option>'
        for code, label in SUPPORTED_LOCALES.items())
    text = text.replace(
        '<div id="app"></div>',
        '<nav style="position:fixed;top:1rem;right:1rem;z-index:9999">'
        '<select aria-label="Language" '
        'onchange="location.href=\'/login?lang=\'+this.value" '
        'style="background:#111;color:#f5f5f5;border:1px solid #333;'
        'border-radius:.375rem;padding:.25rem .5rem">'
        + _options + '</select></nav><div id="app"></div>', 1)
    # Login é a porta da marca: SEMPRE preto + laranja (identidade
    # Troço), independente do public_theme. O public_theme (light/
    # dark/browser) vale só nas páginas públicas da estação; aplicar
    # ele aqui (2.0.128) deixava o card do login branco fora da
    # identidade quando o tema público era light. O CSS da marca vai
    # ANTES do CSS/fundo personalizados da Marca (injetados abaixo,
    # mais perto do </head>): branding customizado continua vencendo.
    text = text.replace('data-bs-theme="light"',
                        'data-bs-theme="dark"', 1)
    if 'data-bs-theme="' not in text:
        text = text.replace("<html", '<html data-bs-theme="dark"', 1)
    text = text.replace(
        "</head>",
        "<style>/* Troço Rádios: login preto da marca */"
        "html{color-scheme:dark}"
        "body.page-minimal{background-color:#000;color:#f5f5f5}"
        ".public-page .card{background-color:#111;"
        "border:1px solid #262626;color:#f5f5f5;"
        "box-shadow:0 12px 40px rgba(0,0,0,.6)}"
        ".public-page .card-title{color:#fff}"
        ".public-page .card-subtitle,.public-page .text-muted{"
        "color:#a3a3a3!important}"
        ".public-page .form-control{background-color:#171717;"
        "border-color:#333;color:#f5f5f5}"
        ".public-page .form-control:focus{background-color:#171717;"
        "border-color:#ff6b00;color:#fff;"
        "box-shadow:0 0 0 .25rem rgba(255,107,0,.25)}"
        ".public-page .form-control::placeholder{color:#737373}"
        ".public-page .btn-primary{--bs-btn-bg:#ff6b00;"
        "--bs-btn-border-color:#ff6b00;--bs-btn-color:#fff;"
        "--bs-btn-hover-bg:#e65c00;--bs-btn-hover-border-color:#e65c00;"
        "--bs-btn-hover-color:#fff;--bs-btn-active-bg:#cc5600;"
        "--bs-btn-active-border-color:#cc5600}"
        ".public-page a{color:#fb923c}"
        "</style></head>", 1)
    try:
        settings = get_settings()
        site_name = str(settings.get("site_name")
                        or "Troço Rádios").strip()
        hide_product = setting_bool(settings, "hide_product_name", False)
        text = text.replace(
            "hideProductName: true",
            "hideProductName: " + ("true" if hide_product else "false"))
        text = text.replace(
            "instanceName: 'Troço Rádios'",
            "instanceName: " + json.dumps(site_name, ensure_ascii=False))
        text = text.replace(
            "<title>Troço Rádios</title>",
            f"<title>{_html.escape(site_name)}</title>")
        # public_theme NÃO entra no login (ver acima): ele só rege as
        # páginas públicas da estação (public_pages._shell).
        if str(settings.get("admin_custom_browser_icon_url")
               or "").strip():
            text = text.replace(
                'href="/favicon.ico"',
                'href="/api/admin/custom_assets/browser_icon/file"', 1)
        # CSS/JS público da Marca também vale no login (descrição do
        # campo no formulário oficial).
        css = str(settings.get("public_custom_css") or "").strip()
        if css:
            text = text.replace(
                "</head>",
                "<style>" + css.replace("</style", "<\\/style")
                + "</style></head>", 1)
        js = str(settings.get("public_custom_js") or "").strip()
        if js:
            text = text.replace(
                "</body>",
                "<script>" + js.replace("</script", "<\\/script")
                + "</script></body>", 1)
        background = str(settings.get("admin_custom_background_url")
                         or "").strip()
        if background:
            text = text.replace(
                "</head>",
                "<style>body{background-image:url("
                "'/api/admin/custom_assets/background/file');"
                "background-size:cover;background-position:center;}"
                "</style></head>", 1)
    except Exception:
        pass
    if error:
        alert = (
            '<div class="alert alert-danger alert-dismissible fade show" '
            'role="alert" style="position:fixed;top:1rem;left:50%;transform:'
            'translateX(-50%);z-index:9999;max-width:480px;width:calc(100% - 2rem)">'
            f"{_html.escape(error)}"
            '<button type="button" class="btn-close" data-bs-dismiss="alert"'
            ' aria-label="' + translate(locale, "close") + '"></button></div>'
        )
        text = text.replace('<div id="app"></div>', alert + '<div id="app"></div>')
    return text


# Freio de força bruta no login (em memória, por processo): sem ele o
# form oficial aceitava tentativas ilimitadas. 10 falhas em 10 min por
# (IP, e-mail) -> 429 até a janela passar; sucesso limpa o contador.
_LOGIN_FAILURES: dict = {}
_LOGIN_LOCK = threading.Lock()
_LOGIN_MAX_FAILURES = 10
_LOGIN_WINDOW = 600
# Hash descartável: verificar contra ele quando o e-mail não existe
# iguala o tempo de resposta (não entrega se a conta existe).
_DUMMY_HASH = "0" * 32 + "$" + "0" * 64


def _client_ip(request: Request) -> str:
    """IP conforme ip_source (Configurações > Segurança)."""
    return client_ip_from_request(request)


def _login_blocked(key) -> bool:
    now = _time.time()
    with _LOGIN_LOCK:
        hits = [t for t in _LOGIN_FAILURES.get(key, [])
                if now - t < _LOGIN_WINDOW]
        _LOGIN_FAILURES[key] = hits
        return len(hits) >= _LOGIN_MAX_FAILURES


def _login_failed(key) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.setdefault(key, []).append(_time.time())
        # Não deixar o dict crescer sem limite com e-mails inventados.
        if len(_LOGIN_FAILURES) > 5000:
            now = _time.time()
            for k in [k for k, v in _LOGIN_FAILURES.items()
                      if not v or now - v[-1] >= _LOGIN_WINDOW]:
                _LOGIN_FAILURES.pop(k, None)


def _set_session_cookie(resp, request: Request, token: str,
                        max_age=None) -> None:
    # Secure quando a requisição chegou por HTTPS (atrás do túnel/proxy
    # vale o x-forwarded-proto); em HTTP local continua funcionando.
    proto = (request.headers.get("x-forwarded-proto")
             or request.url.scheme or "")
    secure = (proto.split(",")[0].strip() == "https"
              or setting_bool(get_settings(), "always_use_ssl", False))
    resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax",
                    secure=secure, path="/", max_age=max_age)



def _needs_setup() -> bool:
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) c FROM users").fetchone()["c"] == 0
    finally:
        conn.close()


def _setup_html(locale: str) -> str:
    """Tela de instalação (primeiro acesso), como no AzuraCast
    oficial: cria a conta de administrador e a primeira rádio."""
    t = lambda key: _html.escape(translate(locale, key))
    options = "".join(
        f'<option value="{code}"'
        + (" selected" if code == locale else "")
        + f'>{label}</option>'
        for code, label in SUPPORTED_LOCALES.items())
    from timeutil import official_timezone_options
    timezones = official_timezone_options()
    tz_options = "".join(f'<option value="{tz}"'
                         + (" selected" if tz == "America/Sao_Paulo" else "")
                         + f'>{label}</option>'
                         for tz, label in timezones.items())
    return f"""<!DOCTYPE html>
<html lang="{html_lang(locale)}" data-bs-theme="dark">
<head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{t('setup_title')} — Troço Rádios</title>
<style>
html{{color-scheme:dark}}body{{margin:0;min-height:100vh;display:flex;
align-items:center;justify-content:center;background:#000;color:#f5f5f5;
font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;padding:1rem}}
.card{{background:#111;border:1px solid #262626;border-radius:.5rem;
box-shadow:0 12px 40px rgba(0,0,0,.6);max-width:520px;width:100%;
padding:2rem}}h1{{font-size:1.4rem;margin:0 0 .5rem;text-align:center}}
.sub{{color:#a3a3a3;text-align:center;margin:0 0 1.5rem}}
h2{{font-size:1rem;color:#fb923c;margin:1.5rem 0 .75rem}}
label{{display:block;margin:.75rem 0 .25rem;font-weight:600}}
input,select{{width:100%;box-sizing:border-box;background:#171717;
border:1px solid #333;border-radius:.375rem;color:#f5f5f5;
padding:.6rem .75rem}}input:focus,select:focus{{outline:none;
border-color:#ff6b00;box-shadow:0 0 0 .25rem rgba(255,107,0,.25)}}
.hint{{color:#737373;font-size:.85rem;margin-top:.25rem}}
button{{width:100%;margin-top:1.75rem;background:#ff6b00;border:0;
border-radius:.375rem;color:#fff;font-weight:700;padding:.8rem;
cursor:pointer}}button:hover{{background:#e65c00}}
#erro{{display:none;background:#3b1111;border:1px solid #7f1d1d;
border-radius:.375rem;padding:.75rem;margin-bottom:1rem}}
.lang{{position:fixed;top:1rem;right:1rem}}
.lang select{{width:auto;background:#111;padding:.25rem .5rem}}
</style></head><body>
<nav class="lang"><select aria-label="Language"
onchange="location.href='/setup?lang='+this.value">{options}</select></nav>
<div class="card">
<h1>{t('setup_title')}</h1>
<p class="sub">{t('setup_welcome')}</p>
<div id="erro" role="alert"></div>
<form id="setup-form">
<h2>{t('setup_admin_account')}</h2>
<label for="name">{t('setup_your_name')}</label>
<input id="name" name="name" autocomplete="name">
<label for="email">{t('setup_email')}</label>
<input id="email" name="email" type="email" required
 autocomplete="email" placeholder="nome@exemplo.com">
<label for="password">{t('setup_password')}</label>
<input id="password" name="password" type="password" required
 minlength="8" autocomplete="new-password">
<div class="hint">{t('setup_password_hint')}</div>
<h2>{t('setup_station')}</h2>
<label for="station_name">{t('setup_station_name')}</label>
<input id="station_name" name="station_name" required>
<label for="station_description">{t('setup_station_description')}</label>
<input id="station_description" name="station_description">
<label for="timezone">{t('setup_timezone')}</label>
<select id="timezone" name="timezone">{tz_options}</select>
<button type="submit">{t('setup_button')}</button>
</form></div>
<script>
document.getElementById('setup-form').addEventListener('submit',
async function (ev) {{
  ev.preventDefault();
  var data = Object.fromEntries(new FormData(ev.target).entries());
  var resp = await fetch('/api/setup', {{method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify(data)}});
  if (resp.ok) {{ location.href = '/login'; return; }}
  var body = await resp.json().catch(function () {{ return {{}}; }});
  var erro = document.getElementById('erro');
  erro.textContent = body.detail || 'Erro ' + resp.status;
  erro.style.display = 'block';
}});
</script></body></html>"""


@router.get("/setup")
def setup_page(request: Request):
    if not _needs_setup():
        return RedirectResponse(url="/login", status_code=303)
    locale = resolve_locale(request)
    resp = HTMLResponse(_setup_html(locale))
    if request.query_params.get("lang"):
        resp.set_cookie(LOCALE_COOKIE, locale, max_age=365 * 86400,
                        path="/", samesite="lax")
    return resp


@router.get("/login")
def login_page(request: Request):
    if _needs_setup():
        return RedirectResponse(url="/setup", status_code=303)
    locale = resolve_locale(request)
    # Link mágico do admin: /login?token=... entra direto, sem senha.
    token = request.query_params.get("token") or ""
    if token:
        import hashlib
        import time
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        conn = get_conn()
        conn.execute(
            "CREATE TABLE IF NOT EXISTS login_tokens ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,"
            " token_hash TEXT, comment TEXT, type TEXT,"
            " expires_at INTEGER, created_at INTEGER)")
        row = conn.execute(
            "SELECT lt.*, u.email, u.id AS user_id, u.totp_enabled"
            " FROM login_tokens lt JOIN users u ON u.id=lt.user_id"
            " WHERE lt.token_hash=?", (token_hash,)).fetchone()
        if row and int(row["expires_at"] or 0) > int(time.time()):
            user_id = row["user_id"]
            conn.execute("DELETE FROM login_tokens WHERE id=?", (row["id"],))
            conn.commit()
            conn.close()
            if row["totp_enabled"]:
                # Link mágico NÃO ignora o 2FA: quem ligou o segundo
                # fator entra com senha + código (o link é consumido).
                return HTMLResponse(
                    _login_html(translate(locale, "login_2fa_required"),
                                locale),
                    status_code=401)
            api_token = get_or_create_api_token(user_id, "login-token")
            resp = RedirectResponse(url="/dashboard", status_code=303)
            _set_session_cookie(resp, request, api_token)
            return resp
        conn.close()
        return HTMLResponse(
            _login_html(translate(locale, "login_link_invalid"), locale),
            status_code=401)
    resp = HTMLResponse(_login_html(locale=locale))
    if request.query_params.get("lang"):
        resp.set_cookie(LOCALE_COOKIE, locale, max_age=365 * 86400,
                        path="/", samesite="lax")
    return resp


@router.post("/login")
async def login_submit(request: Request):
    # Aceita o formulário do painel e também JSON (app/ferramenta que
    # posta {"username": ..., "password": ...}); campo faltando volta
    # para a tela de login com aviso, nunca erro cru em JSON.
    locale = resolve_locale(request)
    username = password = remember = ""
    try:
        if "application/json" in request.headers.get("content-type", ""):
            data = await request.json()
            if isinstance(data, dict):
                username = str(data.get("username")
                               or data.get("email") or "")
                password = str(data.get("password") or "")
                remember = str(data.get("remember") or "")
        else:
            form = await request.form()
            username = str(form.get("username") or "")
            password = str(form.get("password") or "")
            remember = str(form.get("remember") or "")
    except Exception:
        username = password = remember = ""
    if not username.strip() or not password:
        return HTMLResponse(
            _login_html(translate(locale, "login_invalid"), locale),
            status_code=401)
    key = (_client_ip(request), username.strip().lower())
    if _login_blocked(key):
        return HTMLResponse(
            _login_html(translate(locale, "login_blocked"), locale),
            status_code=429)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM users WHERE email=? COLLATE NOCASE",
        (username.strip(),)).fetchone()
    conn.close()
    if not row:
        verify_password(password, _DUMMY_HASH)
    if not row or not verify_password(password, row["password_hash"]):
        _login_failed(key)
        return HTMLResponse(
            _login_html(translate(locale, "login_invalid"), locale),
            status_code=401)
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(key, None)
    if row["totp_enabled"]:
        # O form oficial não tem etapa de 2FA; quem usa 2FA entra pelo
        # painel antigo (/api/login + código) por enquanto.
        return HTMLResponse(
            _login_html(translate(locale, "login_2fa_required"), locale),
            status_code=401)
    token = get_or_create_api_token(row["id"], "oficial")
    resp = RedirectResponse(url="/dashboard", status_code=303)
    _set_session_cookie(resp, request, token,
                        max_age=(30 * 86400 if remember else None))
    return resp


@router.get("/logout")
def logout_page(request: Request):
    token = request.cookies.get(COOKIE_NAME) or ""
    if token:
        revoke_api_token(token)
    resp = RedirectResponse(url="/login", status_code=303)
    proto = (request.headers.get("x-forwarded-proto")
             or request.url.scheme or "")
    resp.delete_cookie(COOKIE_NAME, path="/", httponly=True,
                       samesite="lax",
                       secure=(proto.split(",")[0].strip() == "https"))
    return resp


def _dashboard_html(user, request=None) -> str:
    from version import get_version
    # Nome/analytics/capa do Admin valem no painel (antes fixos:
    # trocar o nome da instância ou desligar analytics não mudava
    # nada na tela).
    _settings = get_settings()
    _analytics = analytics_level(_settings)
    # Preferências do usuário (admin > usuário): idioma, fuso e 24h
    # valem no painel (antes salvavam e a tela ficava fixa em pt_BR).
    _prefs = {k.rsplit(":", 1)[-1]: v for k, v in _settings.items()
              if k.startswith(f"user:{user['id']}:")}
    _locale = resolve_locale(request, _prefs.get("locale"))
    _locales = {code: (locale_globals(code)["localeShort"],
                       locale_globals(code)["localeWithDashes"])
                for code in SUPPORTED_LOCALES}
    _time_config = {}
    if _prefs.get("timezone"):
        _time_config["timeZone"] = _prefs["timezone"]
    if "show_24_hour_time" in _prefs:
        _time_config["hourCycle"] = (
            "h23" if _prefs["show_24_hour_time"] == "1" else "h12")
    _site_name = str(_settings.get("site_name") or "Troço Rádios")
    _favicon = ("/api/admin/custom_assets/browser_icon/file"
                if str(_settings.get("admin_custom_browser_icon_url")
                       or "").strip() else "/favicon.ico")
    _internal_css = str(_settings.get("internal_custom_css")
                        or "").strip()
    _internal_style = (
        "<style>" + _internal_css.replace("</style", "<\\/style")
        + "</style>\n" if _internal_css else "")
    globals_ = {
        "locale": _locale,
        "localeShort": _locales[_locale][0],
        "localeWithDashes": _locales[_locale][1],
        "timeConfig": _time_config or None,
        "apiCsrf": None,
        "dashboardProps": {
            "instanceName": _settings.get("site_name") or "Troço Rádios",
            "homeUrl": "/dashboard",
            "logoutUrl": "/logout",
            "version": get_version(),
            "isDocker": False,
            "platform": "Python",
            "showCharts": True,
            "showAlbumArt": not setting_bool(
                _settings, "hide_album_art", False),
            "supportedLocales": dict(SUPPORTED_LOCALES),
            # "all" (padrão do oficial): o painel coleta ouvintes e
            # histórico; "none" escondia as abas Clientes/Navegadores/
            # Países dos relatórios da estação no Vue.
            "analyticsLevel": _analytics,
        },
        "user": {"id": user["id"],
                 "displayName": user.get("name") or user["email"],
                 "permissions": _permissions(user)},
        "notifications": [],
        "componentProps": [],
    }
    data = json.dumps(globals_, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="{html_lang(_locale)}" data-bs-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#ff6b00">
<meta property="og:title" content="{_html.escape(_site_name, quote=True)}">
<meta property="og:description" content="{translate(_locale, 'panel_description')} — {_html.escape(_site_name, quote=True)}.">
<meta property="og:image" content="/static/img/favicon-troco-radios.png">
<meta name="twitter:card" content="summary">
<title>{_html.escape(_site_name)}</title>
<link rel="icon" href="{_favicon}">
<link rel="stylesheet" href="/static/vite_dist/assets/Layout-Dx0ql2RE.css">
{_internal_style}
<!-- Crossfade, AutoCue, ReplayGain e pós-processamento fora do painel (CPU); desligados no motor. -->
<script src="/static/hide-fields.js?v=2.0.156"></script>
</head>
<body class="page-full">
<div id="app"></div>
<script type="module" src="/static/vite_dist/assets/Dashboard-BUmeID5A.js"></script>
<script type="module">
  const GLOBALS = {data};
  const tryMount = () => {{
    if (window.vueComponent) {{
      window.vueComponent('#app', GLOBALS);
    }} else {{
      setTimeout(tryMount, 100);
    }}
  }};
  tryMount();
</script>
</body>
</html>"""


def _dashboard_page(request: Request):
    user = _user_from_request(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    return HTMLResponse(_dashboard_html(user, request))


@router.get("/dashboard")
def dashboard_page(request: Request):
    return _dashboard_page(request)


@router.get("/profile")
def profile_page(request: Request):
    return _dashboard_page(request)


@router.get("/admin")
def admin_page(request: Request):
    return _dashboard_page(request)


@router.get("/admin/{rest:path}")
def admin_subpage(request: Request, rest: str):
    return _dashboard_page(request)


@router.get("/station/{rest:path}")
def station_page(request: Request, rest: str):
    return _dashboard_page(request)
