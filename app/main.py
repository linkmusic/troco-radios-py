"""Aplicação principal do Troço Rádios (Python + FastAPI)."""

import html as _html
import json as _json
import os
import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

import oficial
import oficial_admin
import oficial_api
import public_pages
import routes
from assets import ensure_assets
from api_messages import translate_api_message
from auth import get_user_by_token, hash_password, migrate_api_keys_to_hash
from i18n import html_lang, resolve_locale
from database import get_conn, get_settings, init_db, setting_bool
from logbuffer import install_log_buffer, set_debug_mode
from source import source_app

BASE = Path(__file__).resolve().parent.parent

# /docs é a documentação do usuário (em português), não a API: o Swagger
# fica em /api/docs e o ReDoc em /api/redoc. Antes o /docs abria o Swagger
# e a "Documentação" do menu abria a API em vez do guia.
app = FastAPI(title="Troço Rádios", docs_url="/api/docs",
              redoc_url="/api/redoc")


def _error_html(status: int, detail: str, locale: str = 'pt_BR') -> str:
    """Página de erro na identidade Troço (preto + laranja).

    Sem ela, abrir um endereço errado no navegador mostrava o JSON
    cru numa página branca, fora da marca (mesma família do bug do
    login branco). Só vale para navegação HTML fora de /api/: API,
    players e streams continuam recebendo o JSON de sempre.
    """
    try:
        site_name = str(get_settings().get("site_name")
                        or "Troço Rádios").strip()
    except Exception:
        site_name = "Troço Rádios"
    titles = {404: "Página não encontrada", 403: "Acesso negado",
              500: "Erro interno", 503: "Serviço indisponível"}
    title = translate_api_message(titles.get(status, "Erro"), locale)
    detail = translate_api_message(detail, locale)
    return f"""<!DOCTYPE html>
<html lang="{html_lang(locale)}" data-bs-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#ff6b00">
<title>{_html.escape(title)} — {_html.escape(site_name)}</title>
<link rel="icon" type="image/png" href="/favicon.ico">
<style>
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:flex;align-items:center;
justify-content:center;background:#000;color:#f5f5f5;
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
padding:24px}}
.card{{background:#111;border:1px solid #262626;border-radius:16px;
padding:36px 32px;max-width:440px;width:100%;text-align:center;
box-shadow:0 12px 40px rgba(0,0,0,.6)}}
.code{{font-size:56px;font-weight:800;color:#ff6b00;line-height:1}}
h1{{font-size:22px;margin:14px 0 8px;color:#fff}}
p{{color:#a3a3a3;margin:0 0 24px;line-height:1.5}}
a.btn{{display:inline-block;background:#ff6b00;color:#fff;
text-decoration:none;font-weight:700;padding:12px 26px;
border-radius:10px}}
a.btn:hover{{background:#e65c00}}
.brand{{margin-top:22px;color:#737373;font-size:13px}}
</style>
</head>
<body>
<div class="card">
<div class="code">{status}</div>
<h1>{_html.escape(title)}</h1>
<p>{_html.escape(detail)}</p>
<a class="btn" href="/login">Ir para o login</a>
<div class="brand">{_html.escape(site_name)}</div>
</div>
</body>
</html>"""


def _wants_html(request: Request) -> bool:
    return ("text/html" in (request.headers.get("accept") or "")
            and not request.url.path.startswith("/api/"))


def _request_locale(request: Request) -> str:
    """Idioma das mensagens: preferência do usuário logado, senão
    ?lang=/cookie/Accept-Language/TROCO_LOCALE."""
    try:
        token = request.cookies.get("azura_token") or ""
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:].strip()
        user = get_user_by_token(token) if token else None
        if user:
            pref = get_settings().get(f"user:{user['id']}:locale")
            if pref:
                return resolve_locale(request, pref)
    except Exception:
        pass
    return resolve_locale(request)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    locale = _request_locale(request)
    if _wants_html(request) and exc.status_code >= 400:
        detail = (exc.detail if isinstance(exc.detail, str)
                  else "Algo deu errado.")
        return HTMLResponse(_error_html(exc.status_code, detail, locale),
                            status_code=exc.status_code,
                            headers=getattr(exc, "headers", None))
    detail = exc.detail
    if isinstance(detail, str):
        detail = translate_api_message(detail, locale)
    return JSONResponse({"detail": detail},
                        status_code=exc.status_code,
                        headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def _server_error(request: Request, exc: Exception):
    locale = _request_locale(request)
    if _wants_html(request):
        return HTMLResponse(
            _error_html(500, "Algo deu errado no servidor. "
                             "Tente de novo em instantes.", locale),
            status_code=500)
    return JSONResponse(
        {"detail": translate_api_message("Internal Server Error", locale)},
        status_code=500)
class _SettingsMiddleware:
    """Efeitos reais de api_access_control e always_use_ssl.

    CORS: o cabeçalho Access-Control-Allow-Origin vem da configuração
    (padrão "*", p/ os sites/apps em outro domínio lerem a API
    pública; lista de origens separadas por vírgula restringe; vazio
    desliga o CORS). always_use_ssl: redireciona http->https (menos
    localhost, p/ não trancar o acesso local) e manda HSTS no https.
    ASGI puro: não guarda o corpo (stream de áudio passa direto)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        try:
            settings = get_settings()
        except Exception:
            settings = {}
        proto = (headers.get("x-forwarded-proto")
                 or scope.get("scheme") or "http").split(",")[0].strip()
        host = (headers.get("x-forwarded-host")
                or headers.get("host") or "").split(",")[0].strip()
        hostname = host.rsplit(":", 1)[0].strip("[]").lower()
        if (setting_bool(settings, "always_use_ssl", False)
                and proto == "http" and host
                and hostname not in ("localhost", "127.0.0.1", "::1")):
            path = scope.get("path") or "/"
            query = (scope.get("query_string") or b"").decode("latin-1")
            location = f"https://{host}{path}"
            if query:
                location += "?" + query
            await send({"type": "http.response.start", "status": 301,
                        "headers": [(b"location",
                                     location.encode("latin-1")),
                                    (b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return
        origin = headers.get("origin") or ""
        allow_origin = None
        if origin:
            configured = str(settings.get("api_access_control")
                             if "api_access_control" in settings
                             else "*").strip()
            if configured == "*":
                allow_origin = "*"
            elif configured:
                allowed = [o.strip() for o in
                           configured.replace("\n", ",").replace(" ", ",")
                           .split(",") if o.strip()]
                if origin in allowed:
                    allow_origin = origin
        if (scope.get("method") == "OPTIONS" and origin
                and headers.get("access-control-request-method")):
            resp_headers = [(b"content-length", b"0"),
                            (b"access-control-allow-methods",
                             b"GET, HEAD, POST, PUT, DELETE, OPTIONS"),
                            (b"access-control-allow-headers",
                             (headers.get(
                                 "access-control-request-headers")
                              or "*").encode("latin-1")),
                            (b"access-control-max-age", b"86400")]
            if allow_origin:
                resp_headers.append(
                    (b"access-control-allow-origin",
                     allow_origin.encode("latin-1")))
                resp_headers.append((b"vary", b"Origin"))
            await send({"type": "http.response.start", "status": 200,
                        "headers": resp_headers})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_settings(message):
            if message["type"] == "http.response.start":
                extra = []
                if allow_origin:
                    extra.append((b"access-control-allow-origin",
                                  allow_origin.encode("latin-1")))
                    extra.append((b"vary", b"Origin"))
                if (setting_bool(settings, "always_use_ssl", False)
                        and proto == "https"):
                    extra.append((b"strict-transport-security",
                                  b"max-age=31536000; includeSubDomains"))
                if extra:
                    message = dict(message)
                    message["headers"] = list(
                        message.get("headers") or []) + extra
            await send(message)

        await self.app(scope, receive, send_with_settings)



class _LocaleMiddleware:
    """Traduz message/formatted_message/detail das respostas JSON da
    API para o idioma do usuário/visitante. Só mexe em JSON pequeno
    de /api/; stream de áudio e downloads passam direto."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not (scope.get("path") or "") \
                .startswith("/api/"):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        locale = _request_locale(request)
        if locale.startswith("pt"):
            await self.app(scope, receive, send)
            return
        start = None
        body = b""

        async def capture(message):
            nonlocal start, body
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] == "http.response.body":
                body += message.get("body") or b""
                if message.get("more_body"):
                    return
                headers = {k.decode("latin-1").lower():
                           v.decode("latin-1")
                           for k, v in start.get("headers") or []}
                if ("application/json" in headers.get("content-type", "")
                        and 0 < len(body) <= 2_000_000):
                    try:
                        data = _json.loads(body)

                        def walk(node):
                            if isinstance(node, dict):
                                return {
                                    k: (translate_api_message(v, locale)
                                        if k in ("message",
                                                 "formatted_message",
                                                 "detail", "error",
                                                 "description")
                                        and isinstance(v, str)
                                        else walk(v))
                                    for k, v in node.items()}
                            if isinstance(node, list):
                                return [walk(item) for item in node]
                            return node

                        body = _json.dumps(
                            walk(data), ensure_ascii=False).encode()
                    except Exception:
                        pass
                new_headers = [(k, v) for k, v in start.get("headers") or []
                               if k.lower() != b"content-length"]
                new_headers.append(
                    (b"content-length", str(len(body)).encode()))
                await send({**start, "headers": new_headers})
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, capture)


app.add_middleware(_LocaleMiddleware)
app.add_middleware(_SettingsMiddleware)
# O router oficial vem antes: /login e /dashboard precisam casar antes
# do curinga /{mount_name} do routes.router. Os adaptadores da API oficial
# (/api/station/...) também vão antes, pelo mesmo motivo.
# Ajuda/Documentação (/docs): documentação própria, adaptada da
# estrutura oficial para o nosso painel (o nosso não tem tudo do
# oficial, então não manda para o site deles).
# Tem que vir ANTES do routes.router: o curinga /{mount_name} dele casa
# com "/docs" e devolveria "Mount point não encontrado" antes de chegar
# aqui. Os links de ajuda do painel apontam para /docs/... (ex.:
# /docs/user-guide/streaming-software/); cada um cai na seção certa.
_DOCS_ANCHORS = {
    "getting-started/updates": "atualizacoes",
    "getting-started/updates/release-channels": "atualizacoes",
    "getting-started/installation": "instalacao",
    "user-guide/playlists/advanced": "playlists",
    "user-guide/playlists": "playlists",
    "user-guide/streaming-software": "ao-vivo",
    "user-guide/stations": "estacoes",
    "user-guide/media": "midia",
    "user-guide/public-pages": "paginas-publicas",
    "user-guide/podcasts": "podcasts",
    "user-guide/requests": "pedidos",
    "user-guide/reports": "relatorios",
    "user-guide/users": "usuarios",
    "user-guide/backup": "backup",
    "help/optimizing": "solucao-de-problemas",
    "help/troubleshooting": "solucao-de-problemas",
}


def _docs_file(request):
    # Documentação própria, adaptada do oficial para o nosso painel:
    # português para pt_*, inglês para os demais idiomas.
    from i18n import resolve_locale
    locale = resolve_locale(request)
    # Ajuda/documentação nos 20 idiomas do painel.
    name = {
        "pt_BR": "docs_pt.html", "pt_PT": "docs_pt-pt.html",
        "en_US": "docs_en.html", "es_ES": "docs_es.html",
        "de_DE": "docs_de.html", "fr_FR": "docs_fr.html",
        "it_IT": "docs_it.html", "nl_NL": "docs_nl.html",
        "pl_PL": "docs_pl.html", "cs_CZ": "docs_cs.html",
        "el_GR": "docs_el.html", "hu_HU": "docs_hu.html",
        "nb_NO": "docs_nb.html", "sv_SE": "docs_sv.html",
        "tr_TR": "docs_tr.html", "ru_RU": "docs_ru.html",
        "uk_UA": "docs_uk.html", "ja_JP": "docs_ja.html",
        "ko_KR": "docs_ko.html", "zh_CN": "docs_zh.html",
    }.get(locale, "docs_en.html")
    path = BASE / "app" / name
    if not path.exists():
        path = BASE / "app" / "docs_pt.html"
    return FileResponse(path, media_type="text/html")


@app.get("/docs", include_in_schema=False)
def docs_index(request: Request):
    return _docs_file(request)


@app.get("/docs/{path:path}", include_in_schema=False)
def docs_page(request: Request, path: str):
    anchor = _DOCS_ANCHORS.get(path.rstrip("/"), "")
    if anchor:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(f"/docs#{anchor}", status_code=302)
    return _docs_file(request)


def _auto_update_watch():
    """Atualização automática (opção na aba Atualizar): uma vez por
    dia, se estiver ligada e houver versão nova, atualiza sozinho."""
    import threading, time

    def _loop():
        time.sleep(300)
        while True:
            try:
                from database import get_settings
                if str(get_settings().get("auto_update") or "0") in (
                        "1", "true", "True"):
                    import routes as _routes
                    info = _routes._admin_updates_info()
                    if info and info.get("needs_release_update"):
                        _routes._do_web_update()
            except Exception:
                pass
            time.sleep(86400)

    threading.Thread(target=_loop, daemon=True).start()


_auto_update_watch()
app.include_router(oficial.router)
app.include_router(oficial_api.router)
app.include_router(oficial_admin.router)
app.include_router(public_pages.router)
app.include_router(routes.router)
app.mount("/source", source_app)
app.mount("/static", StaticFiles(directory=BASE / "frontend"), name="static")


class _SourceMiddleware:
    """Encoder ao vivo no mount ou na raiz: um programa como o BUTT
    conecta em /radio.mp3 (o mount) ou em / (Shoutcast). As rotas GET
    desses endereços devolveriam 405 para PUT/POST/SOURCE, então este
    middleware ASGI puro (não guarda o corpo, como o BaseHTTPMiddleware
    faria) desvia esses métodos para o source_app antes do roteador.
    O source_app resolve o mount/apelido e autentica pelo DJ."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in ("PUT", "POST", "SOURCE"):
            path = scope.get("path", "").strip("/")
            if "/" not in path and (path == "" or self._is_source_path(path)):
                await source_app(scope, receive, send)
                return
        await self.app(scope, receive, send)

    @staticmethod
    def _is_source_path(path: str) -> bool:
        try:
            conn = get_conn()
            row = conn.execute(
                "SELECT 1 FROM mount_points WHERE name=? OR name=?"
                " UNION SELECT 1 FROM stations WHERE short_name=?",
                (path, "/" + path, path)).fetchone()
            conn.close()
            return row is not None
        except Exception:
            return False


app.add_middleware(_SourceMiddleware)


@app.on_event("startup")
def startup():
    install_log_buffer()
    try:
        set_debug_mode(setting_bool(get_settings(), "debug_mode", False))
    except Exception:
        pass
    ensure_assets()
    init_db()
    # Chaves/sessões antigas em texto puro viram hash sha256 no
    # lugar; quem já usa a chave/sessão não é deslogado (a
    # autenticação hasheia o token apresentado). Idempotente.
    try:
        migrate_api_keys_to_hash()
    except Exception:
        pass
    conn = get_conn()
    # Ouvintes "presos" de antes do reinício: as conexões TCP morreram
    # com o processo antigo, então nenhuma sessão aberta é real. Sem
    # isso o contador de ouvintes ao vivo ficava travado (ex.: 2 para
    # sempre) depois de cada reinício do servidor.
    conn.execute(
        "UPDATE listeners SET disconnected_at=datetime('now') WHERE "
        "disconnected_at IS NULL")
    conn.commit()
    count = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    if count == 0 and not (os.environ.get("TROCO_ADMIN_PASSWORD")
                           or os.environ.get("AZURACAST_ADMIN_PASSWORD")):
        # Instalação nova, igual ao AzuraCast oficial: a primeira
        # visita abre /setup e a pessoa escolhe e-mail, senha e a
        # primeira rádio. Sem conta padrão nenhuma.
        print("AVISO: instalação nova — abra o painel no navegador "
              "para criar a conta de administrador e a primeira rádio "
              "(tela /setup).")
    elif count == 0:
        # Sem senha padrão conhecida: ou a definida pelo operador no
        # ambiente, ou uma aleatória impressa uma única vez no log.
        admin_email = (os.environ.get("TROCO_ADMIN_EMAIL")
                       or os.environ.get("AZURACAST_ADMIN_EMAIL")
                       or "admin@localhost").strip()
        password = (os.environ.get("TROCO_ADMIN_PASSWORD")
                    or os.environ.get("AZURACAST_ADMIN_PASSWORD")
                    or secrets.token_urlsafe(18))
        conn.execute(
            "INSERT INTO users (email, password_hash, name, is_admin)"
            " VALUES (?,?,?,1)",
            (admin_email, hash_password(password), "Administrador"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO roles (name, permissions) VALUES (?,?)",
            ("Administrador", "[]"),
        )
        conn.commit()
        if (os.environ.get("TROCO_ADMIN_PASSWORD")
                or os.environ.get("AZURACAST_ADMIN_PASSWORD")):
            print(f"AVISO: usuário admin criado ({admin_email}) "
                  "com a senha definida no ambiente.")
        else:
            print(f"AVISO: usuário admin criado ({admin_email}) "
                  f"com senha inicial aleatória: {password} — anote e "
                  "troque em Administração > Usuários.")
    # Admin sem função: liga à função Administrador (o seed antigo não
    # preenchia role_id e a coluna Funções ficava vazia no painel).
    try:
        conn.execute(
            "UPDATE users SET role_id=(SELECT id FROM roles"
            " WHERE name='Administrador' LIMIT 1)"
            " WHERE is_admin=1 AND (role_id IS NULL OR role_id=0)")
        conn.commit()
    except Exception:
        pass
    # Função Administrador nasce com todas as permissões globais e
    # ligada aos admins em user_roles (o seed antigo deixava a função
    # vazia e a edição abria com tudo desmarcado). Uma vez só, com
    # flag em settings, para não desfazer ajuste manual depois.
    try:
        seeded = conn.execute(
            "SELECT value FROM settings WHERE key='admin_role_seeded'"
        ).fetchone()
        if not seeded:
            conn.execute(
                "INSERT OR IGNORE INTO roles (name, permissions)"
                " VALUES ('Administrador', '[]')")
            admin_role = conn.execute(
                "SELECT id FROM roles WHERE name='Administrador'"
            ).fetchone()
            if admin_role:
                for action in (
                        "administer all", "view administration",
                        "view system logs", "administer settings",
                        "administer api keys", "administer stations",
                        "administer custom fields", "administer backups",
                        "administer storage locations"):
                    conn.execute(
                        "INSERT OR IGNORE INTO role_permissions"
                        " (role_id, station_id, action_name)"
                        " VALUES (?,NULL,?)", (admin_role["id"], action))
                conn.execute(
                    "INSERT OR IGNORE INTO user_roles (user_id, role_id)"
                    " SELECT id, ? FROM users WHERE is_admin=1",
                    (admin_role["id"],))
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value)"
                " VALUES ('admin_role_seeded', '1')")
            conn.commit()
    except Exception:
        pass
    conn.close()
    # Backup automático agendado (config em Administração > Configurações
    # > auto_backup_days; 0 = desligado): verifica 1x por hora.
    import threading
    import time as _time

    def _auto_backup_loop():
        """Backup automático (modal oficial de Backups).

        backup_enabled ligado: todo dia no backup_time_code (HHMM,
        UTC), respeitando exclude_media/format/storage_location e
        podando por backup_keep_copies (dias). Sem backup_enabled
        gravado, vale o legado auto_backup_days (intervalo em dias).
        Verifica a cada minuto; o resultado vai p/ backup_last_run/
        backup_last_output (tela mostra "Last run" e o log)."""
        from datetime import datetime, timezone
        while True:
            try:
                _time.sleep(60)
                from backup import (export_backup, list_backups,
                                    prune_old_backups,
                                    record_backup_result)
                cfg = get_settings()
                if "backup_enabled" in cfg:
                    if not setting_bool(cfg, "backup_enabled", False):
                        continue
                    try:
                        code = int(cfg.get("backup_time_code") or 0)
                    except (TypeError, ValueError):
                        code = 0
                    now = datetime.now(timezone.utc)
                    if now.hour * 100 + now.minute < code:
                        continue
                    try:
                        last_run = int(cfg.get("backup_last_run") or 0)
                    except (TypeError, ValueError):
                        last_run = 0
                    if last_run and datetime.fromtimestamp(
                            last_run, timezone.utc).date() == now.date():
                        continue
                else:
                    try:
                        days = int(cfg.get("auto_backup_days") or 0)
                    except (TypeError, ValueError):
                        days = 0
                    if not days:
                        continue
                    newest = max((b.get("mtime") or 0
                                  for b in list_backups()), default=0)
                    if _time.time() - newest <= days * 86400:
                        continue
                try:
                    path = export_backup()
                    removed = prune_old_backups(
                        cfg.get("backup_keep_copies"))
                    record_backup_result(
                        f"Backup automático concluído: {path.name} "
                        f"({path.stat().st_size} bytes); "
                        f"{removed} cópia(s) antiga(s) removida(s).")
                except Exception as exc:
                    record_backup_result(
                        f"Backup automático falhou: {exc}")
            except Exception:
                pass

    threading.Thread(target=_auto_backup_loop, daemon=True).start()
    # Servidor SFTP real (porta 2022, igual ao AzuraCast): envia músicas
    # para a pasta de mídia.
    try:
        from sftp_server import start_sftp_server
        import os as _os
        _port = int(_os.environ.get("TROCO_SFTP_PORT")
                    or _os.environ.get("AZURACAST_SFTP_PORT", "2022"))
        start_sftp_server(_port)
    except Exception as e:
        print(f"AVISO: SFTP não iniciou: {e}")
    # Ouvinte TCP cru do encoder ao vivo (porta 8001): o BUTT/Mixxx manda
    # o áudio cru sem framing HTTP, e o uvicorn/h11 fecha essa conexão
    # na hora — por isso o ao vivo nunca entrava pelo painel (8000).
    try:
        from source import start_source_server
        start_source_server()
    except Exception as e:
        print(f"AVISO: encoder ao vivo não iniciou: {e}")
    # Aquece o cache de exibição dos relays em segundo plano (a primeira
    # abertura do Perfil/Admin não paga a busca na origem lenta).
    try:
        from routes import warm_remote_displays
        threading.Thread(target=warm_remote_displays, daemon=True).start()
    except Exception:
        pass
    # AutoDJ sempre ligado (como no AzuraCast original): cada estação
    # ativa já começa tocando na inicialização, então o "Tocando agora"
    # e o stream existem mesmo sem nenhum ouvinte conectado.
    from broadcast import get_broadcaster
    conn = get_conn()
    for st in conn.execute(
            "SELECT id, short_name FROM stations WHERE is_enabled=1"):
        try:
            get_broadcaster(st["id"], st["short_name"])
        except Exception as e:
            print(f"AVISO: não foi possível iniciar a estação {st['short_name']}: {e}")
    conn.close()
    # Vigia do broadcaster: se a thread de transmissão de uma estação
    # ativa morrer (exceção, ffmpeg...), recria em até 60 s. Sem isso a
    # estação ficava muda até o próximo ouvinte ou restart do servidor.
    def _broadcaster_watchdog():
        import time as _time
        from broadcast import _broadcasters, get_broadcaster as _gb
        while True:
            _time.sleep(60)
            try:
                c = get_conn()
                rows = c.execute(
                    "SELECT id, short_name FROM stations WHERE is_enabled=1"
                ).fetchall()
                c.close()
                for st in rows:
                    b = _broadcasters.get(st["id"])
                    if b is None or not b.running:
                        print(f"VIGIA: reiniciando transmissão da estação "
                              f"{st['short_name']} (thread parada)")
                        _gb(st["id"], st["short_name"])
            except Exception:
                pass
    threading.Thread(target=_broadcaster_watchdog, daemon=True).start()
    # Hora certa automática: gera os MP3s da hora (vozes centrais em
    # data/hora_certa/<voz>/) a cada minuto, no fuso de cada estação,
    # e cria a playlist "Hora Certa" (a cada 2 músicas) quando não
    # existe. Sem vozes, o loop não faz nada (só acorda a cada minuto).
    try:
        from hora_certa import start_auto_hora_certa
        start_auto_hora_certa()
    except Exception as e:
        print(f"AVISO: hora certa automática não iniciou: {e}")
    # Túnel Cloudflare (OPT-IN, desligado por padrão): expõe o painel
    # numa URL pública. Só liga com ENABLE_TUNNEL=1. Dois modos:
    # - PERMANENTE (token): se houver um token de túnel nomeado — na
    #   variável de ambiente CLOUDFLARE_TUNNEL_TOKEN ou no arquivo
    #   data/tunnel_token.txt — roda `cloudflared tunnel run --token`,
    #   que conecta no túnel fixo do Cloudflare (com domínio próprio).
    #   O token NUNCA vai para o log, para o GitHub nem para o zip.
    # - TEMPORÁRIO (sem token): `cloudflared tunnel --url`, que gera uma
    #   URL https://....trycloudflare.com e a imprime no log. Útil em
    #   host sem URL pública própria. Se falhar, o painel continua no
    #   ar normalmente. Sem ENABLE_TUNNEL=1, nada disso roda e nenhum
    #   binário é baixado.
    # O binário do cloudflared é baixado para data/ (gravável e
    # persistente) e reutilizado nos próximos starts — o pycloudflared
    # baixa para dentro do site-packages, que em alguns hosts é só leitura
    # e dá Permission denied na hora de executar.
    if os.environ.get("ENABLE_TUNNEL", "0").strip().lower() in ("1", "true", "yes"):
        def _cloudflare_tunnel():
            import re
            import subprocess
            import urllib.request
            from pathlib import Path
            root = Path(__file__).resolve().parent.parent
            bin_path = root / "data" / "cloudflared"
            if not bin_path.exists():
                try:
                    bin_path.parent.mkdir(parents=True, exist_ok=True)
                    import platform
                    _arch = ("arm64" if platform.machine() in
                             ("aarch64", "arm64") else "amd64")
                    url = ("https://github.com/cloudflare/cloudflared/"
                           "releases/latest/download/"
                           f"cloudflared-linux-{_arch}")
                    with urllib.request.urlopen(url, timeout=180) as resp:
                        bin_path.write_bytes(resp.read())
                    bin_path.chmod(0o755)
                    print("[tunnel] cloudflared baixado.", flush=True)
                except Exception as exc:
                    print(f"[tunnel] não baixou o cloudflared ({exc}); "
                          "painel sem túnel.", flush=True)
                    return
            # Token do túnel permanente (não vai para o log).
            token = (os.environ.get("CLOUDFLARE_TUNNEL_TOKEN") or "").strip()
            if not token:
                try:
                    token = (root / "data" / "tunnel_token.txt").read_text(
                        encoding="utf-8").strip()
                except Exception:
                    token = ""
            try:
                port = int(os.environ.get("PORT", "8000"))
                if token:
                    proc = subprocess.Popen(
                        [str(bin_path), "tunnel", "--no-autoupdate",
                         "run", "--token", token],
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                        encoding="utf-8")
                else:
                    proc = subprocess.Popen(
                        [str(bin_path), "tunnel", "--url",
                         f"http://127.0.0.1:{port}"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                        encoding="utf-8")
            except Exception as exc:
                print(f"[tunnel] não iniciou o cloudflared ({exc}); "
                      "painel sem túnel.", flush=True)
                return
            if token:
                # Túnel permanente: aguarda a conexão registrar e imprime
                # o hostname que o cloudflared anunciar (sem o token).
                host_pat = re.compile(
                    r"(?:Registered tunnel connection|"
                    r"hostname[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9._-]+\.[A-Za-z]{2,})")
                for _ in range(200):
                    line = proc.stderr.readline()
                    if not line:
                        break
                    if "Registered tunnel connection" in line:
                        print("=" * 60, flush=True)
                        print("[tunnel] Túnel permanente conectado.",
                              flush=True)
                        print("=" * 60, flush=True)
                        return
                    match = host_pat.search(line)
                    if match and "trycloudflare" not in match.group(1):
                        print("=" * 60, flush=True)
                        print("[tunnel] Painel público (domínio próprio): "
                              f"https://{match.group(1)}", flush=True)
                        print("=" * 60, flush=True)
                        return
                print("[tunnel] túnel permanente iniciado (sem hostname "
                      "no log); painel sem URL confirmada.", flush=True)
                return
            pattern = re.compile(r"https?://\S+\.trycloudflare\.com")
            for _ in range(200):
                line = proc.stderr.readline()
                if not line:
                    break
                match = pattern.search(line)
                if match:
                    print("=" * 60, flush=True)
                    print(f"[tunnel] Painel público (Cloudflare): "
                          f"{match.group(0)}", flush=True)
                    print("=" * 60, flush=True)
                    return
            print("[tunnel] não foi possível abrir o túnel (sem URL); "
                  "painel sem túnel.", flush=True)
        threading.Thread(target=_cloudflare_tunnel, daemon=True).start()


@app.get("/")
def index():
    # homepage_redirect_url (branding do admin): se configurado, a home
    # redireciona para a URL (p. ex. a página pública de uma estação).
    try:
        from database import get_conn
        conn = get_conn()
        row = conn.execute(
            "SELECT value FROM settings WHERE key='homepage_redirect_url'"
        ).fetchone()
        conn.close()
        url = (row["value"] or "").strip() if row else ""
        if url:
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url, status_code=302)
    except Exception:
        pass
    # Painel antigo removido (2026-12-10, por decisão do projeto): só o
    # painel oficial (/login + /dashboard) existe. A home vai para ele.
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/login", status_code=302)


# As páginas públicas (/public/<apelido>[/<subpágina>], /embed/<apelido>
# e /webdj/<apelido>) agora são as oficiais do AzuraCast (Vue) e vivem
# em public_pages.py — o shell antigo (public.html / webdj.html) não é
# mais servido. Qualquer outro caminho continua 404.

# HEAD em toda rota GET: o @router.get do FastAPI registra só GET
# (sem HEAD automático), então monitor/player que faz HEAD recebia
# 405 em tudo — stream (/listen, /stream, /<mount>), público,
# nowplaying, playlist.m3u/.pls, /api/health e páginas. HEAD aqui é
# o GET sem corpo: o handler roda igual (mesmo status e cabeçalhos,
# inclusive 404 de mount e 503 de estação desligada) e o servidor
# descarta o corpo. Quem não pode abrir stream infinito nem contar
# ouvinte em HEAD trata isso no próprio handler: _serve_mount já
# devolve só o cabeçalho e o HLS não registra ouvinte. Fica no fim
# do arquivo para pegar também a rota "/" registrada acima.
def _allow_head_on_get(routes, _seen=None):
    # O include_router desta versão do FastAPI não copia as rotas
    # para app.routes: guarda um _IncludedRouter com o router
    # original dentro. Por isso a busca desce recursivamente
    # (routes/original_router/router) em vez de olhar só o topo —
    # olhar só o topo liberava HEAD só em "/" e "/docs".
    _seen = _seen if _seen is not None else set()
    for _route in routes:
        if id(_route) in _seen:
            continue
        _seen.add(id(_route))
        _methods = getattr(_route, "methods", None)
        if _methods and "GET" in _methods:
            _methods.add("HEAD")
        for _attr in ("routes", "original_router", "router"):
            _sub = getattr(_route, _attr, None)
            if _sub is None:
                continue
            _allow_head_on_get(
                _sub if isinstance(_sub, list)
                else getattr(_sub, "routes", []), _seen)


_allow_head_on_get(app.routes)
