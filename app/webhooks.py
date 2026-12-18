"""Disparo de webhooks da estação (como no AzuraCast).

Gatilhos oficiais: song_changed, song_changed_live, listener_gained,
listener_lost, live_connect, live_disconnect, station_offline, station_online.
Tipos oficiais: generic, discord, telegram, mastodon, bluesky, twitter,
tunein, getmeradio, radiode, radioreg, groupme, matomo, google_analytics,
email. Cada tipo tem seus próprios campos (guardados em `config`, JSON) e
seu formato de envio — igual ao oficial. O disparo é assíncrono (thread
daemon com timeout curto) para nunca travar a transmissão nem a resposta
da API. O `throttle_seconds` limita a frequência ("só disparar 1x a cada
X segundos").
"""

import json
import smtplib
import threading
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage

from database import get_conn, log_station_event

TRIGGERS = ("song_changed", "song_changed_live", "listener_gained",
            "listener_lost", "live_connect", "live_disconnect",
            "station_offline", "station_online")

TYPES = ("generic", "discord", "telegram", "mastodon", "bluesky",
         "twitter", "tunein", "getmeradio", "radiode", "radioreg",
         "groupme", "matomo", "google_analytics", "email")

_last_fired = {}


def parse_triggers(value):
    """Triggers guardados: lista JSON (frontend oficial manda array e o
    create grava json.dumps) ou texto separado por vírgula (formato
    antigo). Antes o fire() só fazia split(",") — '["song_changed"]'
    virava '["song_changed"' e NENHUM webhook criado pela tela oficial
    disparava de verdade (só o botão Testar, que não passa por aqui)."""
    if isinstance(value, (list, tuple)):
        items = list(value)
    elif isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
            items = parsed if isinstance(parsed, list) else []
        except ValueError:
            items = value.split(",")
    else:
        items = str(value or "").split(",")
    out = []
    for item in items:
        t = str(item).strip().strip('[]"\'')
        # compat: o valor antigo "song_change" vale como "song_changed"
        if t == "song_change":
            t = "song_changed"
        if t and t not in out:
            out.append(t)
    return out


def _fmt(template, payload):
    """Substitui {title}, {artist}, {album}, {station}, {listeners}."""
    out = template or "🎵 {title} — {artist} na {station}"
    for key in ("title", "artist", "album", "station", "listeners"):
        out = out.replace("{" + key + "}",
                          str(payload.get(key, "") or ""))
    return out


def _check_user_url(url):
    """filter_local_user_urls nos destinos informados pelo usuário."""
    from database import url_blocked_as_local
    if url_blocked_as_local(url, resolve_dns=True):
        raise RuntimeError(
            "URL de destino local/privada bloqueada "
            "(filter_local_user_urls)")


def _http(method, url, data=None, headers=None, timeout=5):
    _check_user_url(url)
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=headers or {})
    if body and "Content-Type" not in (headers or {}):
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _get(url, params, timeout=5):
    _check_user_url(url)
    full = url + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(full, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _send(hook, trigger, payload):
    """Envia um webhook no formato do seu tipo. Devolve (ok, status/info)."""
    cfg = {}
    try:
        cfg = json.loads(hook.get("config") or "{}")
    except Exception:
        cfg = {}
    wtype = hook.get("type") or "generic"
    url = hook.get("url") or ""
    title = payload.get("title", "")
    artist = payload.get("artist", "")
    album = payload.get("album", "")
    message = _fmt(cfg.get("message"), payload)
    try:
        if wtype == "discord":
            _http("POST", url, {"embeds": [{
                "title": title or "Tocando agora",
                "description": message,
                "color": 16753920,
                "fields": ([{"name": "Artista", "value": artist, "inline": True}]
                           if artist else []),
            }]})
        elif wtype == "telegram":
            _http("POST",
                  "https://api.telegram.org/bot" + cfg.get("bot_token", "") +
                  "/sendMessage",
                  {"chat_id": cfg.get("chat_id", ""), "text": message})
        elif wtype == "mastodon":
            instance = (cfg.get("instance_url") or "").rstrip("/")
            _http("POST", instance + "/api/v1/statuses",
                  {"status": message},
                  {"Authorization": "Bearer " + cfg.get("access_token", "")})
        elif wtype == "bluesky":
            _status, body = _http(
                "POST", "https://bsky.social/xrpc/"
                "com.atproto.server.createSession",
                {"identifier": cfg.get("identifier", ""),
                 "password": cfg.get("app_password", "")})
            sess = json.loads(body)
            _http("POST", "https://bsky.social/xrpc/"
                  "com.atproto.repo.createRecord",
                  {"repo": sess["did"],
                   "collection": "app.bsky.feed.post",
                   "record": {"text": message,
                              "createdAt": time.strftime(
                                  "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                              "$type": "app.bsky.feed.post"}},
                  {"Authorization": "Bearer " + sess["accessJwt"]})
        elif wtype == "twitter":
            _http("POST", "https://api.twitter.com/2/tweets",
                  {"text": message},
                  {"Authorization": "Bearer " + cfg.get("bearer_token", "")})
        elif wtype == "tunein":
            _get("https://air.radiotime.com/Playing.ashx", {
                "partnerId": cfg.get("partner_id", ""),
                "stationId": cfg.get("station_id", ""),
                "title": title, "artist": artist, "album": album})
        elif wtype == "getmeradio":
            _get("https://services.getmeradio.com/api/song_update/", {
                "token": cfg.get("token", ""),
                "station_id": cfg.get("station_id", ""),
                "title": title, "artist": artist})
        elif wtype == "radiode":
            _get("https://api.radio.de/info/v2/pushmetadata/playingsong", {
                "broadcast": cfg.get("broadcastsubdomain", ""),
                "apikey": cfg.get("apikey", ""),
                "title": title, "artist": artist, "album": album})
        elif wtype == "radioreg":
            _http("POST", url, {
                "title": title, "artist": artist, "album": album,
                "station": payload.get("station", "")},
                {"X-API-KEY": cfg.get("apikey", "")})
        elif wtype == "groupme":
            _http("POST", "https://api.groupme.com/v3/bots/post",
                  {"bot_id": cfg.get("bot_id", ""), "text": message})
        elif wtype == "matomo":
            base = (cfg.get("matomo_url") or "").rstrip("/")
            _get(base + "/matomo.php", {
                "idsite": cfg.get("site_id", ""), "rec": 1,
                "action_name": "Tocando agora: " + title,
                "url": payload.get("stream_url", "")})
        elif wtype == "google_analytics":
            _http("POST",
                  "https://www.google-analytics.com/mp/collect?"
                  "measurement_id=" + cfg.get("measurement_id", "") +
                  "&api_secret=" + cfg.get("api_secret", ""),
                  {"client_id": "troco-radios",
                   "events": [{"name": "song_changed",
                               "params": {"song_title": title,
                                          "song_artist": artist}}]})
        elif wtype == "email":
            _send_email(cfg, trigger, payload, message)
        else:  # generic
            _http("POST", url, {"event": trigger, **payload})
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def send_mail(to, subject, body):
    """Envia e-mail pelo SMTP do admin (Serviços > E-mail).

    Respeita mail_enabled, remetente (nome + endereço) e o campo
    "conexão segura": ligado = TLS implícito (porta 465, SMTP_SSL) ou
    STARTTLS nas outras portas; desligado = conexão simples.
    Levanta RuntimeError com o motivo (nada de fingir que enviou)."""
    from database import get_settings, setting_bool
    settings = get_settings()
    # Legado: SMTP configurado antes do campo mail_enabled existir
    # continua enviando; com o campo gravado, ele manda.
    mail_on = setting_bool(settings, "mail_enabled", False) or (
        "mail_enabled" not in settings
        and bool(str(settings.get("smtp_host") or "").strip()))
    if not mail_on:
        raise RuntimeError(
            "Entrega de e-mail desativada nas configurações "
            "(mail_enabled).")
    host = str(settings.get("mail_smtp_host")
               or settings.get("smtp_host") or "").strip()
    if not host:
        raise RuntimeError("SMTP não configurado no admin")
    try:
        port = int(settings.get("mail_smtp_port")
                   or settings.get("smtp_port") or 587)
    except (TypeError, ValueError):
        port = 587
    if port <= 0:
        port = 587
    sender_email = str(settings.get("mail_sender_email")
                       or settings.get("smtp_from")
                       or settings.get("mail_smtp_username")
                       or settings.get("smtp_user") or "").strip()
    sender_name = str(settings.get("mail_sender_name") or "").strip()
    username = str(settings.get("mail_smtp_username")
                   or settings.get("smtp_user") or "").strip()
    password = str(settings.get("mail_smtp_password")
                   or settings.get("smtp_password") or "")
    secure = setting_bool(settings, "mail_smtp_secure", False)
    if "mail_smtp_secure" not in settings and "smtp_tls" in settings:
        secure = setting_bool(settings, "smtp_tls", False)
    msg = EmailMessage()
    msg["From"] = (f"{sender_name} <{sender_email}>"
                   if sender_name and sender_email else sender_email)
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if secure and port == 465:
        server_ctx = smtplib.SMTP_SSL(host, port, timeout=10)
    else:
        server_ctx = smtplib.SMTP(host, port, timeout=10)
    with server_ctx as server:
        if secure and port != 465:
            server.starttls()
        if username:
            server.login(username, password)
        server.send_message(msg)


def _send_email(cfg, trigger, payload, message):
    """Webhook de e-mail via o SMTP configurado no admin."""
    send_mail(
        cfg.get("to", ""),
        _fmt(cfg.get("subject") or "[{station}] {title} — {artist}",
             payload),
        message)


def fire(station_id, trigger, payload=None):
    """Dispara o gatilho para os webhooks ativos da estação que o assinam."""
    if trigger not in TRIGGERS:
        return
    # enable_all_webhooks desligado no admin: nenhuma estação dispara.
    try:
        from database import get_settings, setting_bool
        if not setting_bool(get_settings(), "enable_all_webhooks", True):
            return
    except Exception:
        pass
    conn = get_conn()
    try:
        hooks = conn.execute(
            "SELECT * FROM webhooks WHERE station_id=? AND is_enabled=1",
            (station_id,)).fetchall()
        station = conn.execute(
            "SELECT name, short_name FROM stations WHERE id=?",
            (station_id,)).fetchone()
    finally:
        conn.close()
    body = {"event": trigger, "station_id": station_id,
            "station": station["name"] if station else "",
            "stream_url": ("/stream/" + station["short_name"]
                           if station else ""),
            **(payload or {})}
    for hook in hooks:
        triggers = parse_triggers(hook["triggers"])
        if trigger not in triggers:
            continue
        throttle = int(hook["throttle_seconds"] or 0)
        if throttle:
            last = _last_fired.get(hook["id"], 0)
            if time.time() - last < throttle:
                continue
            _last_fired[hook["id"]] = time.time()
        hook = dict(hook)
        threading.Thread(target=_fire_one,
                         args=(station_id, hook, trigger, body),
                         daemon=True).start()


def _fire_one(station_id, hook, trigger, body):
    ok, info = _send(hook, trigger, body)
    log_station_event(
        station_id, "webhook",
        "Webhook '" + (hook.get("name") or hook.get("type")) +
        "' disparado: " + trigger + (" (ok)" if ok else " (falha: " +
        str(info)[:80] + ")"))


def test(hook):
    """Testa um webhook (como o botão Testar): dispara song_changed."""
    try:
        from database import get_settings, setting_bool
        if not setting_bool(get_settings(), "enable_all_webhooks", True):
            return {"ok": False, "status": 0,
                    "error": ("Web hooks desativados pelo administrador "
                              "(enable_all_webhooks)")}
    except Exception:
        pass
    ok, info = _send(dict(hook), "song_changed",
                     {"title": "Música de teste", "artist": "Troço Rádios",
                      "station": "", "listeners": 0})
    return {"ok": ok, "status": 200 if ok else 0, "error": "" if ok else info}
