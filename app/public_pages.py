"""Páginas públicas oficiais (Vue) por estação — Troço Rádios.

Substitui a página pública própria antiga (frontend/public.html) e o
WebDJ próprio (frontend/webdj.html) pelas páginas oficiais do AzuraCast
(FullPlayer, History, OnDemand, Schedule, Podcasts, Requests, EmbedPlayer
e WebDJ), servidas pelo mesmo bundle Vue do painel.

Como funciona:
- Cada rota /public/<apelido>[/<subpágina>] e /webdj/<apelido> devolve um
  shell HTML que carrega a entrada Vue correspondente e chama
  window.vueComponent('#app', GLOBALS), com componentProps no formato que
  cada componente oficial espera (ver frontend/components/Public/ no
  checkout oficial, só como referência — nada é enviado ao AzuraCast).
- O player (Player.vue) lê o tocando agora em /api/nowplaying/<apelido>
  (poll de 20 s, sem SSE) e o relógio em /api/time; os streams vêm dos
  mounts/HLS do próprio /api/nowplaying.
- As listas (pedidos, sob demanda) usam o provedor de tabela oficial
  (useApiItemProvider): mandam rowCount/current/searchPhrase/sort/sortOrder
  e esperam {total, rows}.
- O WebDJ oficial usa a biblioteca @webcast.js/webcaster: abre um
  WebSocket com subprotocolo "webcast", manda um "hello" com usuário e
  senha do DJ e depois os pedaços de áudio (WebM/Opus). O endpoint
  /ws/webdj/<apelido> fala esse protocolo e joga o áudio no ao vivo do
  mesmo jeito que o /ws/dj próprio fazia.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import html as _html
import json
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote as _urlquote

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (FileResponse, HTMLResponse,
                               JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)

from database import (client_ip_from_request, get_conn, get_settings,
                      resolve_base_url, setting_bool)
from i18n import html_lang, locale_globals, resolve_locale, translate
from timeutil import now_local

router = APIRouter()

BASE = Path(__file__).resolve().parent.parent
VITE_DIST = BASE / "frontend" / "vite_dist"
LAYOUT_CSS = "assets/Layout-Dx0ql2RE.css"

# Entradas Vue das páginas públicas (chave do manifest -> arquivo).
_ENTRY_KEYS = {
    "full": "js/pages/Public/FullPlayer.js",
    "history": "js/pages/Public/History.js",
    "ondemand": "js/pages/Public/OnDemand.js",
    "schedule": "js/pages/Public/Schedule.js",
    "podcasts": "js/pages/Public/Podcasts.js",
    "requests": "js/pages/Public/Requests.js",
    "embed": "js/pages/Public/Player.js",
    "webdj": "js/pages/Public/WebDJ.js",
}
# Reserva, caso o manifest não esteja no disco (mesmo nomes do bundle v8).
_ENTRY_FALLBACK = {
    "full": "assets/PublicFullPlayer-D5JQqKqK.js",
    "history": "assets/PublicHistory-31f67cvE.js",
    "ondemand": "assets/PublicOnDemand-753Sqmzd.js",
    "schedule": "assets/PublicSchedule-BJ4WNRaT.js",
    "podcasts": "assets/PublicPodcasts-FHaxeOZ6.js",
    "requests": "assets/PublicRequests-5yRxtOxl.js",
    "embed": "assets/PublicPlayer-Ba6cPJFt.js",
    "webdj": "assets/PublicWebDJ-BWxoISSv.js",
}

_MANIFEST = None


def _entry(name: str) -> tuple[str, list[str]]:
    """(arquivo JS, arquivos CSS) da entrada Vue (resolve pelo manifest,
    com reserva). O CSS é coletado da entrada E de todos os pedaços JS
    que ela importa: o manifest só lista o CSS próprio de cada entrada,
    e o CSS do FullCalendar (ScheduleView-*.css, 13 KB) vive no pedaço
    compartilhado — sem ele a grade da agenda desmonta (os dias empilham
    numa coluna estreita)."""
    global _MANIFEST
    if _MANIFEST is None:
        try:
            _MANIFEST = json.loads(
                (VITE_DIST / ".vite" / "manifest.json").read_text())
        except Exception:
            _MANIFEST = {}
    key = _ENTRY_KEYS[name]
    hit = _MANIFEST.get(key) or {}
    js = hit.get("file") or _ENTRY_FALLBACK[name]
    css: list[str] = []
    seen: set[str] = set()

    def _walk(k: str):
        if k in seen:
            return
        seen.add(k)
        node = _MANIFEST.get(k) or {}
        for c in node.get("css") or []:
            if c not in css:
                css.append(c)
        for imp in node.get("imports") or []:
            _walk(imp)

    _walk(key)
    return js, css


def _widget_from_request(request) -> dict:
    """Customização do widget pela query string, igual ao oficial
    (WidgetCustomization::fromRequest): ?primary_color=ff0000&autoplay=1
    &hide_album_art=1&volume=10... Antes os parâmetros eram ignorados e
    o embed saía sempre no padrão, mesmo com o código de incorporação
    gerado pelo painel pedindo cores/autoplay."""
    w = _widget_defaults()
    if request is None:
        return w
    q = request.query_params

    def _bool(name):
        return (q.get(name) or "").strip().lower() in ("1", "true", "yes", "on")

    def _color(name):
        v = (q.get(name) or "").strip().lstrip("#")
        return v if re.fullmatch(r"[a-fA-F0-9]{6}", v) else None

    w["primaryColor"] = _color("primary_color")
    w["backgroundColor"] = _color("bg_color")
    w["textColor"] = _color("text_color")
    if "hide_album_art" in q:
        w["showAlbumArt"] = not _bool("hide_album_art")
    w["roundedCorners"] = _bool("rounded")
    w["autoplay"] = _bool("autoplay")
    w["showVolumeControls"] = not _bool("hide_volume")
    w["showTrackProgress"] = not _bool("hide_progress")
    w["showStreamSelection"] = not _bool("hide_streams")
    w["showHistoryButton"] = not _bool("hide_history")
    w["showRequestButton"] = not _bool("hide_requests")
    w["showPlaylistButton"] = not _bool("hide_playlist")
    w["enablePopupPlayer"] = _bool("allow_popup")
    w["continuousPlay"] = _bool("continuous")
    try:
        vol = int(q.get("volume"))
        w["initialVolume"] = max(0, min(100, vol))
    except (TypeError, ValueError):
        pass
    layout = (q.get("layout") or "").strip()
    if layout in ("horizontal", "vertical", "compact"):
        w["layout"] = layout
    css = q.get("custom_css") or ""
    if css:
        try:
            w["customCss"] = base64.b64decode(css, validate=True).decode(
                "utf-8", "replace")
        except Exception:
            pass
    return w


def _widget_defaults() -> dict:
    """defaultWidgetSettings (entities/PublicPlayer.ts, oficial).

    showAlbumArt respeita hide_album_art da Marca global (antes o
    campo salvava e o player público continuava mostrando a capa)."""
    return {
        "showAlbumArt": not setting_bool(
            get_settings(), "hide_album_art", False), "roundedCorners": False, "autoplay": False,
        "showVolumeControls": True, "showTrackProgress": True,
        "showStreamSelection": True, "showHistoryButton": True,
        "showRequestButton": True, "showPlaylistButton": True,
        "initialVolume": 75, "layout": "horizontal",
        "enablePopupPlayer": False, "continuousPlay": False,
        "customCss": "", "primaryColor": None, "backgroundColor": None,
        "textColor": None,
    }


def _globals(component_props: dict, locale: str = "pt_BR") -> dict:
    return {
        **locale_globals(locale),
        "timeConfig": None, "apiCsrf": None,
        "dashboardProps": None, "user": None, "notifications": [],
        "componentProps": component_props,
    }


def _shell(entry: tuple[str, list[str]], component_props: dict, title: str,
           station: dict | None = None, solid_bg: bool = False,
           locale: str = "pt_BR") -> str:
    entry_js, entry_css = entry
    data = json.dumps(_globals(component_props, locale),
                      ensure_ascii=False).replace("</", "<\\/")
    # Páginas de lista (Histórico, Podcasts, Sob demanda, Programação,
    # Pedidos) são embutidas como widget em sites de terceiros: com a
    # imagem de fundo da Marca atrás e a lista transparente, o texto
    # ficava ilegível. Nelas o fundo é sólido, na cor do tema público
    # vigente (--bs-body-bg: #22252f no dark, branco no light, e
    # acompanha o browser) — fundo fixo escuro com tema light deixava
    # texto escuro sobre fundo escuro. Sem a imagem da Marca aqui; ela
    # só fica no player/página cheia. CSS custom da estação (injetado
    # depois, no <head>) continua vencendo.
    settings = get_settings()
    theme = str(settings.get("public_theme") or "dark").strip().lower()
    if theme not in ("browser", "light", "dark"):
        theme = "dark"
    theme_script = ""
    if theme == "browser":
        theme_script = (
            "<script>document.documentElement.dataset.bsTheme="
            "matchMedia('(prefers-color-scheme: dark)').matches"
            "?'dark':'light';</script>\n")
        theme = "dark"
    hide_product = setting_bool(settings, "hide_product_name", False)
    site_name = str(settings.get("site_name") or "Troço Rádios").strip()
    page_title = title if hide_product else f"{title} — {site_name}"
    favicon = ("/api/admin/custom_assets/browser_icon/file"
               if str(settings.get("admin_custom_browser_icon_url")
                      or "").strip() else "/favicon.ico")
    if solid_bg:
        bg = "background-color:var(--bs-body-bg);"
    else:
        bg = ""
        bgu = ""
        if station:
            bgu = _safe_css_url(station.get("branding_background_url"))
        if not bgu and str(settings.get(
                "admin_custom_background_url") or "").strip():
            bgu = "/api/admin/custom_assets/background/file"
        if bgu:
            bg = ("background-image:url('" + bgu + "');"
                  "background-size:cover;background-position:center;"
                  "background-attachment:fixed;")
    css_links = "".join(
        f'<link rel="stylesheet" href="/static/vite_dist/{c}">\n'
        for c in entry_css)
    # CSS/JS personalizados da Marca (aba Marca > CSS/JS público): o
    # oficial injeta nas páginas públicas (station-custom); aqui os
    # campos eram salvos no painel e nunca chegavam à página.
    # CSS/JS da Marca global primeiro, o da estação depois (vence no
    # conflito). Antes o global salvava e nunca chegava à página.
    custom_css = ""
    custom_js = ""
    css_parts = [str(settings.get("public_custom_css") or "").strip()]
    js_parts = [str(settings.get("public_custom_js") or "").strip()]
    if station:
        css_parts.append(
            (station.get("branding_public_custom_css") or "").strip())
        js_parts.append(
            (station.get("branding_public_custom_js") or "").strip())
    for css in css_parts:
        if css:
            custom_css += ("<style>" + css.replace("</style", "<\\/style")
                           + "</style>\n")
    for js in js_parts:
        if js:
            custom_js += ("<script>" + js.replace("</script", "<\\/script")
                          + "</script>\n")
    if hide_product:
        # Remove o rodapé "Powered by ..." do Vue quando ele montar.
        custom_js += (
            "<script>(function(){var kill=function(){"
            "document.querySelectorAll('footer,.footer').forEach("
            "function(el){if(/azuracast|troço rádios/i.test("
            "el.textContent||''))el.style.display='none';});};"
            "new MutationObserver(kill).observe(document.body,"
            "{childList:true,subtree:true});kill();})();</script>\n")
    return f"""<!DOCTYPE html>
<html lang="{html_lang(locale)}" data-bs-theme="{theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#ff6b00">
<title>{_html.escape(page_title)}</title>
<link rel="icon" href="{favicon}">
{theme_script}
<link rel="stylesheet" href="/static/vite_dist/{LAYOUT_CSS}">
{css_links}{custom_css}</head>
<body style="{bg}">
<div id="app"></div>
<script type="module" src="/static/vite_dist/{entry_js}"></script>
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
{custom_js}</body>
</html>"""


def _safe_css_url(url) -> str:
    """URL segura para url('...') dentro de style="...": só http(s) ou
    caminho relativo, sem aspas/parênteses/<> (a URL vem da config da
    estação e quebrava o atributo -> XSS na página pública)."""
    url = (url or "").strip()
    if not url or any(c in url for c in "'\"()<>\\ \t\r\n"):
        return ""
    if url.startswith(("http://", "https://", "/")):
        return _html.escape(url, quote=True)
    return ""


def _show_hls(station: dict) -> bool:
    """showHls do player conforme a config da estação: HLS ligado E
    "mostrar HLS no player" (antes era True fixo)."""
    return bool(station.get("hls_enabled", 1)
                and station.get("hls_show_in_player", 1))


def _check_public_pages(station: dict):
    """enable_public_pages desligado fecha as páginas públicas (antes
    só a API pública era checada e a página continuava no ar)."""
    if not station.get("enable_public_pages", 1):
        raise HTTPException(
            403, "Páginas públicas desativadas para esta estação")


def listen_url(station: dict, base_url: str = "") -> str:
    """URL de escuta no formato oficial: /listen/<apelido>/<mount>,
    com o mount padrão (habilitado) da estação; sem mount cadastrado,
    /radio.aac (mesma reserva do nowplaying em routes.py)."""
    short = station["short_name"]
    mount = "/radio.aac"
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT name FROM mount_points WHERE station_id=?"
            " AND is_enabled=1 ORDER BY is_default DESC, id ASC"
            " LIMIT 1", (station["id"],)).fetchone()
        conn.close()
        if row and row["name"]:
            mount = row["name"]
            if not mount.startswith("/"):
                mount = "/" + mount
    except Exception:
        pass
    mount = _urlquote(mount, safe="/._-")
    return f"{(base_url or '').rstrip('/')}/listen/{_urlquote(short)}{mount}"


def _page_html(body: str) -> HTMLResponse:
    """Página pública embutível em site de terceiro (igual ao oficial:
    X-Frame-Options * + X-Robots-Tag index, nofollow)."""
    return HTMLResponse(body, headers={
        "X-Frame-Options": "*", "X-Robots-Tag": "index, nofollow"})


def _station_by_short(short: str) -> dict:
    conn = get_conn()
    st = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not st:
        raise HTTPException(404, "Estação não encontrada")
    return dict(st)


def _check_public_api(station: dict):
    if not station.get("enable_public_api", 1):
        raise HTTPException(403, "API pública desativada para esta estação")


def _np_props(short: str) -> dict:
    # enable_static_nowplaying: player lê /api/nowplaying_static/*.json
    # (cacheável); desligado, poll direto em /api/nowplaying. Sem SSE.
    return {"stationShortName": short,
            "useStatic": setting_bool(
                get_settings(), "enable_static_nowplaying", True),
            "useSse": False}


def _page_params(request: Request):
    try:
        per_page = int(request.query_params.get("rowCount") or 0)
    except ValueError:
        per_page = 0
    try:
        page = int(request.query_params.get("current") or 1)
    except ValueError:
        page = 1
    search = (request.query_params.get("searchPhrase") or "").strip()
    sort = request.query_params.get("sort") or ""
    order = (request.query_params.get("sortOrder") or "ASC").upper()
    return per_page, page, search, sort, order


def _song_id(station_id: int, media_id: int) -> str:
    """Id de 32 caracteres da música (ApiSong.id), determinístico."""
    return hashlib.md5(f"{station_id}:{media_id}".encode()).hexdigest()


def _station_logo_url(station: dict) -> str | None:
    """URL do logo da estação (foto da aba Marca), se existir no disco."""
    folder = BASE / "data" / "stations" / station["short_name"]
    for ext in ("png", "jpg", "jpeg", "webp", "gif"):
        if (folder / f"logo.{ext}").exists():
            return f"/api/stations/{station['id']}/logo"
    return None


def _song_art(station: dict, media: dict) -> str | None:
    """URL da capa da música: capa embutida > arte padrão > logo da
    estação > genérica. O logo (foto da aba Marca) é a capa quando a
    música não tem capa e não há arte padrão definida — a genérica do
    Troço só aparece quando o dono não colocou imagem nenhuma na Marca."""
    if media.get("art_path"):
        return f"/api/media/{media['id']}/art"
    default = station.get("branding_default_album_art_url") or ""
    if default:
        return default
    logo = _station_logo_url(station)
    if logo:
        return logo
    settings = get_settings()
    global_url = str(settings.get("default_album_art_url") or "").strip()
    if global_url:
        return global_url
    if str(settings.get("admin_custom_album_art_url") or "").strip():
        return "/api/admin/custom_assets/album_art/file"
    return "/static/img/generic_song.webp"


def _song_dict(station: dict, media: dict) -> dict:
    title = media.get("title") or ""
    artist = media.get("artist") or ""
    text = f"{artist} - {title}" if artist and title else (title or artist)
    return {
        "id": _song_id(station["id"], media["id"]),
        "text": text, "title": title, "artist": artist,
        "album": media.get("album") or "",
        "genre": media.get("genre") or "",
        "isrc": media.get("isrc") or "",
        "lyrics": media.get("lyrics") or "",
        "art": _song_art(station, media),
        "custom_fields": [],
    }


def _base_url(request: Request) -> str:
    """URL pública respeitando base_url/prefer_browser_url/always_use_ssl."""
    return resolve_base_url(request)


# ---------- Páginas ----------

@router.get("/public/{short}")
def public_full(short: str, request: Request):
    st = _station_by_short(short)
    _check_public_pages(st)
    # ?embed=1 (oficial) e players de mídia (VLC/mpv) pedindo a página
    # pública: embed vira o player embutido; player de mídia recebe a
    # playlist .pls, igual ao PlayerAction oficial.
    if (request.query_params.get("embed") or "").strip().lower() in (
            "1", "true", "yes", "on", "embed", "social"):
        return public_embed(short, request)
    ua = (request.headers.get("user-agent") or "").lower()
    if any(x in ua for x in ("mpv", "vlc", "applecoremedia")):
        return RedirectResponse(f"/public/{short}/playlist.pls")
    props = {
        "stationName": st["name"],
        "enableRequests": bool(st["enable_requests"]),
        "downloadPlaylistUri": f"/public/{short}/playlist.pls",
        "player": {
            "nowPlayingProps": _np_props(short),
            "offlineText": (st.get("offline_text")
                            or st.get("branding_offline_text") or ""),
            "showHls": _show_hls(st),
            "showAlbumArt": _widget_from_request(request)["showAlbumArt"],
            "autoplay": _widget_from_request(request)["autoplay"],
            "widgetCustomization": _widget_from_request(request),
        },
        "requests": {
            "requestListUri": f"/api/public/{short}/requests-list",
            "showAlbumArt": not setting_bool(get_settings(), "hide_album_art", False), "customFields": [],
        },
    }
    return _page_html(_shell(_entry("full"), props, st["name"], st,
                             locale=resolve_locale(request)))


@router.get("/public/{short}/history")
def public_history(short: str, request: Request = None):
    st = _station_by_short(short)
    _check_public_pages(st)
    props = {"nowPlayingProps": _np_props(short), "showAlbumArt": not setting_bool(get_settings(), "hide_album_art", False)}
    locale = resolve_locale(request)
    return _page_html(_shell(
        _entry("history"), props,
        f"{translate(locale, 'history')} — {st['name']}", st,
        solid_bg=True, locale=locale))


@router.get("/public/{short}/ondemand")
def public_ondemand(short: str, request: Request = None):
    st = _station_by_short(short)
    _check_public_pages(st)
    props = {
        "listUrl": f"/api/public/{short}/ondemand-list",
        "stationName": st["name"], "customFields": [],
        "showDownloadButton": bool(st.get("enable_on_demand_download", 1)),
    }
    locale = resolve_locale(request)
    return _page_html(_shell(
        _entry("ondemand"), props,
        f"{translate(locale, 'ondemand')} — {st['name']}", st,
        solid_bg=True, locale=locale))


@router.get("/public/{short}/ondemand/embed")
def public_ondemand_embed(short: str, request: Request = None):
    return public_ondemand(short, request)


@router.get("/public/{short}/schedule")
def public_schedule(short: str, request: Request = None):
    st = _station_by_short(short)
    _check_public_pages(st)
    props = {
        "scheduleUrl": f"/api/public/{short}/schedule-events",
        "stationName": st["name"],
        "stationTimeZone": st["timezone"] or "America/Sao_Paulo",
    }
    locale = resolve_locale(request)
    return _page_html(_shell(
        _entry("schedule"), props,
        f"{translate(locale, 'schedule')} — {st['name']}", st,
        solid_bg=True, locale=locale))


@router.get("/public/{short}/schedule/embed")
def public_schedule_embed(short: str, request: Request = None):
    return public_schedule(short, request)


@router.get("/public/{short}/podcasts")
def public_podcasts(short: str, request: Request = None):
    st = _station_by_short(short)
    _check_public_pages(st)
    # baseUrl oficial é a raiz pública da estação (/public/<apelido>):
    # com /podcasts no fim o roteador Vue montava /podcasts/podcast/...
    # e a navegação interna quebrava. groupLayout vem da query.
    layout = "table"
    if request is not None:
        layout = (request.query_params.get("layout") or "table").strip() \
            or "table"
    props = {
        "stationId": st["id"], "stationName": st["name"],
        "stationTz": st["timezone"] or "America/Sao_Paulo",
        "baseUrl": f"/public/{short}",
        "groupLayout": layout,
    }
    return _page_html(_shell(
        _entry("podcasts"), props, f"Podcasts — {st['name']}", st,
        solid_bg=True, locale=resolve_locale(request)))


@router.get("/public/{short}/requests")
def public_requests(short: str, request: Request = None):
    st = _station_by_short(short)
    _check_public_pages(st)
    props = {
        "requestListUri": f"/api/public/{short}/requests-list",
        "showAlbumArt": not setting_bool(get_settings(), "hide_album_art", False), "customFields": [],
    }
    locale = resolve_locale(request)
    return _page_html(_shell(
        _entry("requests"), props,
        f"{translate(locale, 'requests')} — {st['name']}", st,
        solid_bg=True, locale=locale))


@router.get("/public/{short}/embed-requests")
def public_embed_requests(short: str, request: Request = None):
    return public_requests(short, request)


@router.get("/public/{short}/embed")
@router.get("/public/{short}/social")
def public_embed(short: str, request: Request = None):
    st = _station_by_short(short)
    _check_public_pages(st)
    props = {
        "nowPlayingProps": _np_props(short),
        "offlineText": (st.get("offline_text")
                        or st.get("branding_offline_text") or ""),
        "showHls": _show_hls(st),
        "showAlbumArt": _widget_from_request(request)["showAlbumArt"],
        "autoplay": _widget_from_request(request)["autoplay"],
        "widgetCustomization": _widget_from_request(request),
    }
    return _page_html(_shell(
        _entry("embed"), props, st["name"], st,
        locale=resolve_locale(request)))


@router.get("/embed/{short}")
def embed_page(short: str, request: Request):
    return public_embed(short, request)


@router.get("/public/{short}/oembed/{fmt}")
def public_oembed(short: str, fmt: str, request: Request):
    """OEmbed oficial (compartilhar a rádio em blog/WordPress/Discord):
    sem ele o link da página pública não virava player embutido."""
    st = _station_by_short(short)
    _check_public_pages(st)
    base = _base_url(request)
    embed_url = f"{base}/public/{_urlquote(short)}/social"
    result = {
        "version": "1.0", "title": st["name"],
        "thumbnail_url": (f"{base}/api/nowplaying/{_urlquote(short)}"
                          f"/art/{int(time.time())}.jpg"),
        "thumbnail_width": 128, "thumbnail_height": 128,
        "provider_name": (st["name"] if setting_bool(
            get_settings(), "hide_product_name", False)
            else str(get_settings().get("site_name") or "Troço Rádios")),
        "provider_url": base,
        "type": "rich", "width": 400, "height": 200,
        "html": ('<iframe width="100%" height="200" '
                 'sandbox="allow-same-origin allow-scripts allow-popups" '
                 f'src="{embed_url}" frameborder="0" allowfullscreen/>'),
    }
    if fmt == "xml":
        items = "".join(
            f"<{k}>{_html.escape(str(v))}</{k}>" for k, v in result.items())
        return Response(
            f'<?xml version="1.0" encoding="utf-8"?><oembed>{items}</oembed>',
            media_type="application/xml")
    return JSONResponse(result)


@router.get("/public/{short}/app.webmanifest")
def public_webmanifest(short: str, request: Request):
    """Manifest PWA oficial da página pública (instalar a rádio como
    app no celular)."""
    st = _station_by_short(short)
    _check_public_pages(st)
    base = _base_url(request)
    logo = _station_logo_url(st)
    icons = ([{"src": f"{base}{logo}", "sizes": "512x512",
               "type": "image/png"}] if logo else
             [{"src": f"{base}/favicon.ico", "sizes": "512x512",
               "type": "image/png"}])
    return JSONResponse({
        "name": st["name"], "short_name": st["name"],
        "description": st.get("description") or "",
        "start_url": f"/public/{short}", "scope": f"/public/{short}",
        "display": "standalone", "background_color": "#22252f",
        "theme_color": "#ff6b00", "icons": icons,
    }, media_type="application/manifest+json")


@router.get("/public/{short}/podcast/{podcast_id}")
@router.get("/public/{short}/podcast/{podcast_id}/episode/{episode_id}")
def public_podcast_page(short: str, podcast_id: int, request: Request,
                        episode_id: int = None):
    return public_podcasts(short, request)


@router.get("/public/{short}/podcast/{podcast_id}/feed")
def public_podcast_feed(short: str, podcast_id: int):
    return RedirectResponse(f"/feed/{short}/{podcast_id}")


@router.get("/api/transmissor/porta/{port}")
def transmissor_por_porta(port: int):
    """Resolve a estação pela porta do DJ (login do transmissor)."""
    conn = get_conn()
    row = conn.execute(
        "SELECT short_name, name FROM stations WHERE dj_port=?",
        (port,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Porta não encontrada")
    return {"short": row["short_name"], "name": row["name"]}


@router.get("/transmissor/baixar")
def transmissor_baixar():
    html = (BASE / "frontend" / "baixar-transmissor.html").read_text(
        encoding="utf-8")
    return HTMLResponse(html)


@router.get("/transmissor")
def transmissor_geral():
    html = (BASE / "frontend" / "transmissor.html").read_text(
        encoding="utf-8")
    html = (html.replace("__STATION_NAME__", "Entre com usuário, senha e a porta da sua rádio")
                .replace("__SHORT__", ""))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.get("/transmissor/{short}")
def transmissor_page(short: str):
    """Transmissor simples do Troço Rádios: mesma entrada ao vivo do
    WebDJ (/ws/webdj), tela só com login do DJ, fontes de áudio com
    mudo, medidor e botão de entrar ao vivo. É a versão web que os
    apps abrem por dentro."""
    st = _station_by_short(short)
    html = (BASE / "frontend" / "transmissor.html").read_text(
        encoding="utf-8")
    html = (html.replace("__STATION_NAME__", _html.escape(st["name"]))
                .replace("__SHORT__", _html.escape(short, quote=True)))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.get("/webdj/{short}")
@router.get("/public/{short}/dj")
def webdj_page(short: str, request: Request):
    st = _station_by_short(short)
    # O WebDJ oficial conecta no endpoint webcast (ws/wss) da estação.
    base = _base_url(request)
    ws_base = base.replace("http://", "ws://").replace("https://", "wss://")
    props = {
        "stationName": st["name"],
        "baseUri": f"{ws_base}/ws/webdj/{short}",
    }
    return _page_html(_shell(
        _entry("webdj"), props, f"WebDJ — {st['name']}", st,
        locale=resolve_locale(request)))


# ---------- Arquivos de playlist (.pls / .m3u) ----------

def _playlist_streams(st: dict, base: str):
    """Streams da playlist pública, igual ao PlaylistAction oficial:
    TODOS os mounts habilitados e visíveis nas páginas públicas +
    remotes visíveis + HLS (se ligado e visível no player). Antes só
    ia o mount padrão: quem baixava a playlist nunca via o MP3 128
    nem o relay, mesmo configurados como públicos."""
    streams = []
    conn = get_conn()
    try:
        mounts = conn.execute(
            "SELECT name, display_name, custom_listen_url FROM mount_points"
            " WHERE station_id=? AND is_enabled=1"
            " AND COALESCE(is_visible_on_public_pages,1)=1"
            " ORDER BY is_default DESC, id ASC", (st["id"],)).fetchall()
        remotes = []
        try:
            remotes = conn.execute(
                "SELECT display_name, url, mount, custom_listen_url"
                " FROM station_remotes WHERE station_id=?"
                " AND COALESCE(is_visible_on_public_pages,1)=1"
                " ORDER BY id ASC", (st["id"],)).fetchall()
        except Exception:
            remotes = []
    finally:
        conn.close()
    for m in mounts:
        name = m["name"] or "/radio.aac"
        if not name.startswith("/"):
            name = "/" + name
        url = (m["custom_listen_url"] or "").strip() or (
            f"{base}/listen/{_urlquote(st['short_name'])}"
            f"{_urlquote(name, safe='/._-')}")
        label = (m["display_name"] or "").strip() or name
        streams.append((f"{st['name']} - {label}", url))
    for r in remotes:
        url = (r["custom_listen_url"] or "").strip()
        if not url:
            url = (r["url"] or "").strip().rstrip("/")
            mount = (r["mount"] or "").strip()
            if mount and not url.endswith(mount):
                url += mount if mount.startswith("/") else "/" + mount
        if url:
            label = (r["display_name"] or "").strip() or "Relay"
            streams.append((f"{st['name']} - {label}", url))
    if st.get("hls_enabled") and st.get("hls_show_in_player", 1):
        hls = (f"{st['name']} - HLS",
               f"{base}/hls/{_urlquote(st['short_name'])}/stream.m3u8")
        if st.get("hls_is_default"):
            streams.insert(0, hls)
        else:
            streams.append(hls)
    if not streams:
        streams = [(st["name"], listen_url(st, base))]
    # Nome/URL numa linha só (quebra de linha injetava entrada falsa).
    return [(" ".join(str(t).splitlines()), " ".join(str(u).splitlines()))
            for t, u in streams]


@router.get("/public/{short}/playlist.pls")
@router.get("/public/{short}/playlist")
def playlist_pls(short: str, request: Request):
    st = _station_by_short(short)
    _check_public_pages(st)
    streams = _playlist_streams(st, _base_url(request))
    lines = ["[playlist]"]
    for i, (title, url) in enumerate(streams, 1):
        lines += [f"File{i}={url}", f"Title{i}={title}", f"Length{i}=-1", ""]
    lines += [f"NumberOfEntries={len(streams)}", "Version=2"]
    return PlainTextResponse(
        "\n".join(lines) + "\n", media_type="audio/x-scpls",
        headers={"Content-Disposition":
                 f'attachment; filename="{short}.pls"'})


@router.get("/public/{short}/playlist.m3u")
def playlist_m3u(short: str, request: Request):
    st = _station_by_short(short)
    _check_public_pages(st)
    streams = _playlist_streams(st, _base_url(request))
    body = "#EXTM3U\n" + "".join(
        f"#EXTINF:-1,{title}\n{url}\n" for title, url in streams)
    return PlainTextResponse(
        body, media_type="audio/x-mpegurl",
        headers={"Content-Disposition":
                 f'attachment; filename="{short}.m3u"'})


# ---------- APIs das páginas públicas ----------

# /api/time já existe em routes.py ({timestamp}) — o player usa ele.
@router.get("/api/public/{short}/requests-list")
def public_requests_list(short: str, request: Request):
    """Músicas que podem ser pedidas, no formato ApiStationRequest
    ({request_id, request_url, song}) com paginação oficial."""
    st = _station_by_short(short)
    _check_public_api(st)
    if not st["enable_requests"]:
        raise HTTPException(400, "Pedidos de música desativados nesta estação")
    per_page, page, search, sort, order = _page_params(request)
    conn = get_conn()
    sql = (
        "SELECT DISTINCT m.id, m.title, m.artist, m.album, m.genre,"
        " m.isrc, m.lyrics, m.art_path FROM media m JOIN playlist_media pm"
        " ON pm.media_id = m.id JOIN playlists p"
        " ON p.id = pm.playlist_id"
        " WHERE p.station_id=? AND p.is_enabled=1"
        " AND p.include_in_requests=1")
    args = [st["id"]]
    if search:
        like = f"%{search}%"
        sql += " AND (m.title LIKE ? OR m.artist LIKE ? OR m.filename LIKE ?)"
        args += [like, like, like]
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    items = []
    for m in rows:
        m = dict(m)
        items.append({
            "request_id": _song_id(st["id"], m["id"]),
            "request_url": f"/api/station/{st['id']}/request/{m['id']}",
            "song": _song_dict(st, m),
        })
    total = len(items)
    if sort in ("title", "artist", "album", "genre"):
        items.sort(key=lambda i: (i["song"].get(sort) or "").lower(),
                   reverse=(order == "DESC"))
    else:
        items.sort(key=lambda i: (i["song"].get("title") or "").lower())
    if per_page > 0:
        items = items[(page - 1) * per_page:page * per_page]
    return {"total": total, "rows": items}


@router.get("/api/public/{short}/ondemand-list")
def public_ondemand_list(short: str, request: Request):
    """Músicas sob demanda, no formato ApiStationOnDemand
    ({track_id, download_url, media, playlist}) com paginação oficial."""
    st = _station_by_short(short)
    _check_public_api(st)
    if not st["enable_on_demand"]:
        return {"total": 0, "rows": []}
    per_page, page, search, sort, order = _page_params(request)
    conn = get_conn()
    sql = (
        "SELECT DISTINCT m.id, m.title, m.artist, m.album, m.genre,"
        " m.isrc, m.lyrics, m.art_path, p.name AS playlist_name FROM media m"
        " LEFT JOIN playlist_media pm ON pm.media_id = m.id"
        " LEFT JOIN playlists p ON p.id = pm.playlist_id"
        " AND p.station_id = m.station_id AND p.is_enabled=1"
        " WHERE m.station_id=? AND (m.is_on_demand=1"
        " OR p.include_in_on_demand=1)")
    args = [st["id"]]
    if search:
        like = f"%{search}%"
        sql += " AND (m.title LIKE ? OR m.artist LIKE ? OR m.filename LIKE ?)"
        args += [like, like, like]
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    items = []
    seen = set()
    for m in rows:
        m = dict(m)
        if m["id"] in seen:
            continue
        seen.add(m["id"])
        items.append({
            "track_id": _song_id(st["id"], m["id"]),
            # download_url é também o play do Vue: com download
            # desligado ela vinha null e nem ouvir dava. O botão de
            # baixar é separado (showDownloadButton).
            "download_url": f"/api/public/{short}/media/{m['id']}",
            "media": _song_dict(st, m),
            "playlist": m.get("playlist_name") or "",
        })
    total = len(items)
    if sort in ("title", "artist", "album"):
        items.sort(key=lambda i: (i["media"].get(sort) or "").lower(),
                   reverse=(order == "DESC"))
    else:
        items.sort(key=lambda i: (i["media"].get("title") or "").lower())
    if per_page > 0:
        items = items[(page - 1) * per_page:page * per_page]
    return {"total": total, "rows": items}


@router.get("/api/public/{short}/schedule-events")
def public_schedule_events(short: str, request: Request):
    """Eventos da programação para o FullCalendar ([{title, start, end}]),
    playlists + DJs, no fuso da estação."""
    from schedule import calendar_events
    st = _station_by_short(short)
    _check_public_api(st)
    start = request.query_params.get("start")
    end = request.query_params.get("end")
    events = []
    for kind in ("playlist", "streamer"):
        for row, _item, start_dt, end_dt in calendar_events(
                st["id"], kind, start, end):
            if kind == "playlist":
                name = row.get("name") or ""
            else:
                name = (row.get("display_name") or row.get("username") or "")
            events.append({
                "title": name,
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
            })
    events.sort(key=lambda e: e["start"])
    return events


@router.post("/api/station/{station_id}/request/{media_id}")
@router.get("/api/station/{station_id}/request/{media_id}")
def submit_station_request(station_id: str, media_id: str, request: Request):
    """Pedir uma música (URL oficial /api/station/{id}/request/{media_id}).

    Mesmas regras do POST /api/public/<apelido>/request: pedido bloqueado
    no horário, música não pedível, já pedida, tocou recentemente, e o
    intervalo mínimo entre pedidos do mesmo IP.
    """
    from datetime import datetime as _dt
    from timeutil import now_local
    conn = get_conn()
    # station_id oficial aceita id OU apelido; media_id aceita o id
    # numérico ou o hash de 32 caracteres (unique_id oficial).
    station = conn.execute(
        "SELECT * FROM stations WHERE id=? OR short_name=?",
        (station_id, station_id)).fetchone()
    if not station:
        conn.close()
        raise HTTPException(404, "Estação não encontrada")
    station = dict(station)
    _check_public_api(station)
    if not station["enable_requests"]:
        conn.close()
        raise HTTPException(400, "Pedidos de música desativados nesta estação")
    if not str(media_id).isdigit():
        row = conn.execute(
            "SELECT id FROM media WHERE station_id=?",
            (station["id"],)).fetchall()
        media_id = next(
            (r["id"] for r in row
             if _song_id(station["id"], r["id"]) == media_id), 0)
    else:
        media_id = int(media_id)
    now = now_local(station["id"])
    # Janela overnight/datas via motor: o BETWEEN antigo nunca
    # bloqueava janela que cruza a meia-noite (ex.: 22:00-02:00) na
    # URL oficial que a página Vue usa.
    from autodj import _window_start_date
    blocked = any(
        _window_start_date(now, r["start_time"], r["end_time"], r["days"],
                           r["start_date"], r["end_date"])
        for r in conn.execute(
            "SELECT s.start_time,s.end_time,s.days,s.start_date,s.end_date"
            " FROM schedule s JOIN playlists p ON p.id=s.playlist_id"
            " WHERE s.station_id=? AND s.block_requests=1"
            " AND p.is_enabled=1", (station["id"],)).fetchall())
    if blocked:
        conn.close()
        raise HTTPException(
            400, "Pedidos bloqueados no horário atual da programação")
    media = conn.execute(
        "SELECT * FROM media WHERE id=? AND station_id=?",
        (media_id, station["id"])).fetchone()
    if not media:
        conn.close()
        raise HTTPException(404, "Música não encontrada")
    media = dict(media)
    requestable = conn.execute(
        "SELECT COUNT(*) c FROM playlist_media pm"
        " JOIN playlists p ON p.id = pm.playlist_id"
        " WHERE pm.media_id=? AND p.station_id=? AND p.is_enabled=1"
        " AND p.include_in_requests=1",
        (media_id, station["id"])).fetchone()["c"]
    if not requestable:
        conn.close()
        raise HTTPException(400, "Esta música não pode ser pedida")
    pending = conn.execute(
        "SELECT COUNT(*) c FROM station_requests WHERE station_id=? AND track_id=?"
        " AND played_at IS NULL",
        (station["id"], media_id)).fetchone()["c"]
    if pending:
        conn.close()
        raise HTTPException(
            400, "Esta música já foi pedida e vai tocar em breve")
    threshold = station["request_threshold"]
    threshold = threshold if threshold is not None else 15
    if threshold > 0:
        if media["artist"]:
            recent = conn.execute(
                "SELECT COUNT(*) c FROM play_history h"
                " JOIN media m ON m.id = h.media_id"
                " WHERE h.station_id=? AND h.played_at >= datetime('now', ?)"
                " AND (h.media_id=? OR m.artist=?)",
                (station["id"], f"-{threshold} minutes", media_id,
                 media["artist"])).fetchone()["c"]
        else:
            recent = conn.execute(
                "SELECT COUNT(*) c FROM play_history h"
                " WHERE h.station_id=? AND h.played_at >= datetime('now', ?)"
                " AND h.media_id=?",
                (station["id"], f"-{threshold} minutes", media_id)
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
    # Limite por IP vale entre TODAS as estações (oficial), não por
    # estação: dava para floodar pedindo em cada rádio em sequência.
    last = conn.execute(
        "SELECT timestamp FROM station_requests WHERE ip=?"
        " ORDER BY timestamp DESC LIMIT 1",
        (ip,)).fetchone()
    if last:
        elapsed = (_dt.utcnow()
                   - _dt.fromisoformat(last["timestamp"])).total_seconds()
        if elapsed < min_seconds:
            wait = int(min_seconds - elapsed)
            conn.close()
            raise HTTPException(
                400, f"Aguarde {wait} segundo(s) antes de pedir outra música")
    conn.execute(
        "INSERT INTO station_requests (station_id, track_id, ip) VALUES (?,?,?)",
        (station["id"], media_id, ip))
    conn.commit()
    conn.close()
    title = media.get("title") or "Música"
    return {"success": True,
            "message": f"Pedido recebido: {title}. Vai tocar em breve!",
            "formatted_message": f"Pedido recebido: {title}. Vai tocar em breve!"}


def _client_ip(request: Request) -> str:
    """IP do cliente conforme ip_source (Configurações > Segurança)."""
    return client_ip_from_request(request)


# ---------- WebDJ oficial (protocolo webcast) ----------

@router.websocket("/ws/webdj/{short}")
async def webdj_websocket(websocket: WebSocket, short: str):
    """WebDJ oficial: o navegador abre WebSocket com subprotocolo
    "webcast" e manda um hello JSON {type:"hello", data:{mime, user,
    password}} e depois os pedaços de áudio (WebM/Opus). Autentica o DJ
    pelo usuário/senha da tabela de streamers e joga o áudio no ao vivo
    (FFmpeg Opus -> MP3 128k), igual ao /ws/dj próprio."""
    from auth import verify_password
    from autodj import live_ended, live_push, set_live_metadata
    from ffmpeg import get_ffmpeg

    conn = get_conn()
    st = conn.execute(
        "SELECT * FROM stations WHERE short_name=?", (short,)).fetchone()
    conn.close()
    if not st:
        await websocket.close(code=1008)
        return
    station_id = st["id"]
    if not (st["enable_streamers"]
            if "enable_streamers" in st.keys() else 1):
        await websocket.close(code=1008)
        return
    # O cliente exige que o servidor selecione o subprotocolo "webcast".
    proto = (websocket.headers.get("sec-websocket-protocol") or "")
    await websocket.accept(
        subprotocol="webcast" if "webcast" in proto else None)
    # Primeiro quadro: hello com as credenciais do DJ.
    try:
        # Sem timeout, uma conexão que nunca manda o hello fica aberta
        # para sempre (acúmulo de sockets sem autenticação).
        hello_raw = await asyncio.wait_for(
            websocket.receive_text(), timeout=15)
        hello = json.loads(hello_raw)
    except Exception:
        await websocket.close(code=1008)
        return
    if hello.get("type") != "hello":
        await websocket.close(code=1008)
        return
    data = hello.get("data") or {}
    username = str(data.get("user") or "")
    password = str(data.get("password") or "")
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM streamers WHERE station_id=? AND username=?"
        " AND is_enabled=1", (station_id, username)).fetchone()
    conn.close()
    if not row or not verify_password(password, row["password_hash"]):
        await websocket.close(code=1008)
        return
    # DJ desativado temporariamente (reactivate_at, igual ao encoder
    # externo em source.py): o WebDJ ignorava e entrava assim mesmo.
    react = ""
    try:
        react = (row["reactivate_at"] or "").strip()
    except Exception:
        react = ""
    if react:
        try:
            _until = datetime.fromisoformat(react)
            from datetime import timezone as _tz
            _now = datetime.now(_tz.utc) if _until.tzinfo else datetime.now()
            if _now < _until:
                await websocket.close(code=1008)
                return
        except ValueError:
            pass
    # Porta da rádio: o transmissor pede usuário, senha e porta; se a
    # porta vier e não bater com a da estação, recusa (código 4403
    # para a tela mostrar "porta errada"). O WebDJ oficial não manda
    # porta e continua entrando.
    port = data.get("port")
    if port not in (None, ""):
        try:
            station_port = int(st["dj_port"] or 8001)
        except Exception:
            station_port = 8001
        if int(port) != station_port:
            await websocket.close(code=4403)
            return
    dj_name = row["display_name"] or row["username"]
    # Horário do DJ: fora da agenda (quando o DJ exige agenda), o ao vivo
    # é recusado, igual ao encoder externo (source.py).
    try:
        from autodj import streamer_schedule_ok
        if not streamer_schedule_ok(
                row["id"], bool(row.get("enforce_schedule"))):
            await websocket.close(code=1008)
            return
    except Exception:
        pass
    ffmpeg = get_ffmpeg()
    if not ffmpeg:
        await websocket.close(code=1011)
        return
    proc = subprocess.Popen(
        [ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "mp3", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-"],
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
    # Escrita no ffmpeg em thread própria com fila: escrever direto no
    # handler async travava o loop de eventos quando o pipe enchia e a
    # conexão caía/reconectava sem parar.
    import queue as _queue
    in_q = _queue.Queue(maxsize=200)
    def _writer():
        while True:
            data = in_q.get()
            if data is None:
                break
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                break
    threading.Thread(target=_writer, daemon=True).start()
    try:
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if "bytes" in msg and msg["bytes"]:
                try:
                    in_q.put_nowait(msg["bytes"])
                except Exception:
                    pass
            elif "text" in msg and msg["text"]:
                try:
                    payload = json.loads(msg["text"])
                except Exception:
                    continue
                if payload.get("type") == "metadata":
                    md = payload.get("data") or {}
                    set_live_metadata(
                        station_id,
                        str(md.get("artist") or ""),
                        str(md.get("title") or ""))
    except WebSocketDisconnect:
        pass
    finally:
        try:
            in_q.put_nowait(None)
        except Exception:
            pass
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.kill()
        live_ended(station_id)


# ---------- API pública oficial (/api/station/<id>/...) ----------
# A página Vue de podcasts e clientes oficiais chamam estes caminhos;
# sem eles a página pública de podcasts abria vazia (404) e clientes
# AzuraCast não liam pedidos/ondemand/agenda desta instalação.

def _station_by_id_or_short(station_id: str) -> dict:
    conn = get_conn()
    st = conn.execute(
        "SELECT * FROM stations WHERE id=? OR short_name=?",
        (station_id, station_id)).fetchone()
    conn.close()
    if not st:
        raise HTTPException(404, "Estação não encontrada")
    return dict(st)


@router.get("/api/station/{station_id}/requests")
def official_requests_list(station_id: str, request: Request):
    st = _station_by_id_or_short(station_id)
    return public_requests_list(st["short_name"], request)


@router.get("/api/station/{station_id}/ondemand")
def official_ondemand_list(station_id: str, request: Request):
    st = _station_by_id_or_short(station_id)
    return public_ondemand_list(st["short_name"], request)


@router.get("/api/station/{station_id}/ondemand/download/{media_id}")
def official_ondemand_download(station_id: str, media_id: str):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    if not st.get("enable_on_demand"):
        raise HTTPException(404, "Mídia sob demanda desativada")
    if not str(media_id).isdigit():
        conn = get_conn()
        rows = conn.execute(
            "SELECT id FROM media WHERE station_id=?",
            (st["id"],)).fetchall()
        conn.close()
        media_id = next(
            (r["id"] for r in rows
             if _song_id(st["id"], r["id"]) == media_id), 0)
    conn = get_conn()
    row = conn.execute(
        "SELECT DISTINCT m.* FROM media m"
        " LEFT JOIN playlist_media pm ON pm.media_id=m.id"
        " LEFT JOIN playlists p ON p.id=pm.playlist_id"
        " AND p.station_id=m.station_id AND p.is_enabled=1"
        " WHERE m.id=? AND m.station_id=?"
        " AND (m.is_on_demand=1 OR p.include_in_on_demand=1)",
        (int(media_id), st["id"])).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Mídia não encontrada")
    from autodj import resolve_media_path
    path = resolve_media_path(dict(row))
    if path is None:
        raise HTTPException(404, "Arquivo não encontrado")
    import mimetypes
    return FileResponse(
        path, media_type=mimetypes.guess_type(str(path))[0] or "audio/mpeg",
        filename=row["filename"] or Path(path).name)


@router.get("/api/station/{station_id}/schedule")
def official_schedule(station_id: str, request: Request):
    st = _station_by_id_or_short(station_id)
    return public_schedule_events(st["short_name"], request)


@router.get("/api/nowplaying/{short}/art")
@router.get("/api/nowplaying/{short}/art/{timestamp}.jpg")
def nowplaying_art(short: str, timestamp: str = ""):
    """Arte do que está tocando (URL oficial p/ og:image/oEmbed/apps)."""
    st = _station_by_short(short)
    _check_public_api(st)
    conn = get_conn()
    np = conn.execute(
        "SELECT media_id FROM now_playing WHERE station_id=?",
        (st["id"],)).fetchone()
    art_path = None
    if np and np["media_id"]:
        m = conn.execute("SELECT art_path FROM media WHERE id=?",
                         (np["media_id"],)).fetchone()
        art_path = m["art_path"] if m else None
    conn.close()
    if art_path:
        return RedirectResponse(f"/api/media/{np['media_id']}/art")
    logo = _station_logo_url(st)
    if logo:
        return RedirectResponse(logo)
    default = (st.get("branding_default_album_art_url") or "").strip()
    if default:
        return RedirectResponse(default)
    settings = get_settings()
    global_url = str(settings.get("default_album_art_url") or "").strip()
    if global_url:
        return RedirectResponse(global_url)
    if str(settings.get("admin_custom_album_art_url") or "").strip():
        return RedirectResponse("/api/admin/custom_assets/album_art/file")
    return RedirectResponse("/static/img/generic_song.webp")


# ---------- Podcasts públicos ----------

def _publish_now(st: dict) -> str:
    # publish_at é hora local da estação; comparar com UTC do servidor
    # escondia episódio recém-publicado (ou soltava futuro antes da hora).
    return now_local(st["id"]).strftime("%Y-%m-%d %H:%M:%S")


def _public_podcast(st: dict, row: dict, conn) -> dict:
    n_eps = conn.execute(
        "SELECT COUNT(*) c FROM podcast_episodes WHERE podcast_id=?"
        " AND (publish_at IS NULL OR replace(publish_at,'T',' ')<=?)",
        (row["id"], _publish_now(st))).fetchone()["c"]
    cats = [c.strip() for c in str(row.get("category") or "").split(",")
            if c.strip()]
    return {
        "id": row["id"], "title": row.get("title") or "",
        "link": row.get("link") or None,
        "description": row.get("description") or "",
        "description_short": (row.get("description") or "")[:200],
        "explicit": bool(row.get("explicit")),
        "is_enabled": bool(row.get("is_enabled")),
        "language": row.get("language") or "pt_BR",
        "author": row.get("author") or "",
        "has_custom_art": bool(row.get("art_path")),
        "art": (f"/api/station/{st['id']}/public/podcast/{row['id']}/art"
                if row.get("art_path") else None),
        "art_updated_at": None,
        "guid": hashlib.md5(
            f"podcast-{st['id']}-{row['id']}".encode()).hexdigest(),
        "is_published": bool(row.get("is_enabled")),
        "episodes": n_eps,
        "categories": [{"category": c, "text": c, "name": c} for c in cats],
        "links": {
            "self": f"/api/station/{st['id']}/public/podcast/{row['id']}",
            "episodes": (f"/api/station/{st['id']}/public/podcast"
                         f"/{row['id']}/episodes"),
            "art": f"/api/station/{st['id']}/public/podcast/{row['id']}/art",
            "public": f"/public/{st['short_name']}/podcast/{row['id']}",
            "feed": f"/public/{st['short_name']}/podcast/{row['id']}/feed",
        },
    }


def _resolve_episode_file(st: dict, podcast_id: int, stored):
    """Arquivo do episódio mesmo com path de outra máquina (migrado):
    procura pelo nome na pasta de podcasts da estação."""
    if not stored:
        return None
    p = Path(stored)
    if p.exists():
        return p
    base = BASE / "data" / "stations" / st["short_name"] / "podcasts"
    cand = base / str(podcast_id) / p.name
    if cand.exists():
        return cand
    if base.exists():
        for cand in base.glob(f"*/{p.name}"):
            return cand
    return None


def _public_episode(st: dict, podcast_id: int, r: dict) -> dict:
    has_media = bool(r.get("media_path"))
    base = (f"/api/station/{st['id']}/public/podcast/{podcast_id}"
            f"/episode/{r['id']}")
    return {
        "id": r["id"], "title": r.get("title") or "",
        "description": r.get("description") or "",
        "link": r.get("link") or None,
        "publish_at": r.get("publish_at"),
        "explicit": bool(r.get("explicit")),
        "season_number": r.get("season_number"),
        "episode_number": r.get("episode_number"),
        "duration": r.get("duration") or 0,
        "media_filename": r.get("media_filename") or "",
        "has_media": has_media,
        "media": ({"filename": r.get("media_filename") or "",
                   "duration": r.get("duration") or 0} if has_media else None),
        "has_custom_art": bool(r.get("art_path")),
        "art": f"{base}/art" if r.get("art_path") else None,
        "links": {"self": base, "art": f"{base}/art",
                  "download": f"{base}/download",
                  "play": f"{base}/play",
                  "media": f"{base}/download"},
    }


def _published_podcast(st: dict, podcast_id: int) -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcasts WHERE id=? AND station_id=?"
        " AND is_enabled=1", (podcast_id, st["id"])).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Podcast não encontrado")
    return dict(row)


@router.get("/api/station/{station_id}/public/podcasts")
def public_podcasts_list(station_id: str, request: Request):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM podcasts WHERE station_id=? AND is_enabled=1"
        " ORDER BY title", (st["id"],)).fetchall()
    items = [_public_podcast(st, dict(r), conn) for r in rows]
    conn.close()
    per_page, page, search, _sort, _order = _page_params(request)
    if search:
        items = [i for i in items
                 if search.lower() in (i["title"] + i["author"]).lower()]
    total = len(items)
    if per_page > 0:
        items = items[(page - 1) * per_page:page * per_page]
    return {"total": total, "rows": items}


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}")
def public_podcast_get(station_id: str, podcast_id: int):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    row = _published_podcast(st, podcast_id)
    conn = get_conn()
    out = _public_podcast(st, row, conn)
    conn.close()
    return out


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/art")
@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/art-{timestamp}.jpg")
def public_podcast_art(station_id: str, podcast_id: int,
                       timestamp: str = ""):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    row = _published_podcast(st, podcast_id)
    if not row.get("art_path") or not Path(row["art_path"]).exists():
        raise HTTPException(404, "Podcast sem arte")
    return FileResponse(row["art_path"],
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episodes")
def public_episodes_list(station_id: str, podcast_id: int,
                         request: Request):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    _published_podcast(st, podcast_id)
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM podcast_episodes WHERE podcast_id=?"
        " AND (publish_at IS NULL OR replace(publish_at,'T',' ')<=?)"
        " ORDER BY publish_at DESC, id DESC",
        (podcast_id, _publish_now(st))).fetchall()
    conn.close()
    items = [_public_episode(st, podcast_id, dict(r)) for r in rows]
    per_page, page, search, _sort, _order = _page_params(request)
    if search:
        items = [i for i in items if search.lower() in i["title"].lower()]
    total = len(items)
    if per_page > 0:
        items = items[(page - 1) * per_page:page * per_page]
    return {"total": total, "rows": items}


def _published_episode(st: dict, podcast_id: int, episode_id: int) -> dict:
    _published_podcast(st, podcast_id)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM podcast_episodes WHERE id=? AND podcast_id=?"
        " AND (publish_at IS NULL OR replace(publish_at,'T',' ')<=?)",
        (episode_id, podcast_id, _publish_now(st))).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Episódio não encontrado")
    return dict(row)


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episode/{episode_id}")
def public_episode_get(station_id: str, podcast_id: int, episode_id: int):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    return _public_episode(
        st, podcast_id, _published_episode(st, podcast_id, episode_id))


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episode/{episode_id}/art")
@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episode/{episode_id}/art-{timestamp}.jpg")
def public_episode_art(station_id: str, podcast_id: int, episode_id: int,
                       timestamp: str = ""):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    row = _published_episode(st, podcast_id, episode_id)
    path = _resolve_episode_file(st, podcast_id, row.get("art_path"))
    if path is None:
        raise HTTPException(404, "Episódio sem arte")
    return FileResponse(path,
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episode/{episode_id}/download")
@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episode/{episode_id}/download.{extension}")
def public_episode_download(station_id: str, podcast_id: int,
                            episode_id: int, extension: str = ""):
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    row = _published_episode(st, podcast_id, episode_id)
    path = _resolve_episode_file(st, podcast_id, row.get("media_path"))
    if path is None:
        raise HTTPException(404, "Episódio não encontrado")
    import mimetypes
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(str(path))[0] or "audio/mpeg",
        filename=row.get("media_filename") or "episodio.mp3")


@router.get("/api/station/{station_id}/public/podcast/{podcast_id}/episode/{episode_id}/play")
def public_episode_play(station_id: str, podcast_id: int, episode_id: int):
    """Ouvir o episódio na página pública: inline com Range."""
    st = _station_by_id_or_short(station_id)
    _check_public_api(st)
    row = _published_episode(st, podcast_id, episode_id)
    path = _resolve_episode_file(st, podcast_id, row.get("media_path"))
    if path is None:
        raise HTTPException(404, "Episódio não encontrado")
    import mimetypes
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(str(path))[0] or "audio/mpeg",
        content_disposition_type="inline")
