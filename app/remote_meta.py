"""Tocando agora da rádio de origem, quando a nossa estação transmite
um relay (playlist de URL remota ou mount com relay_url).

O problema: antes, durante um relay o "No Ar" mostrava só o nome da
playlist ("Transmissão remota") — nunca a música que a outra rádio
está tocando de verdade. O AzuraCast real mostra a música da origem,
porque o próprio stream (ou a API da origem) diz o que está passando.

Como se descobre (nesta ordem, a primeira que responder vence):
1) API pública do AzuraCast da origem: {origem}/api/nowplaying
   (lista as estações dela com título/artista — usa quando há 1 só
   estação, ou quando o caminho do stream casa com o apelido dela).
2) Icecast: {origem}/status-json.xsl — cada fonte traz "title" e o
   mount; casa pelo caminho do stream, senão usa a primeira fonte.
3) Shoutcast: /currentsong?sid=1, /7.html e /stats?sid=1.
4) Metadados ICY do próprio stream: GET com "Icy-MetaData: 1" e o
   cabeçalho icy-metaint diz de quantos em quantos bytes vem um bloco
   de metadados com StreamTitle='Artista - Música'. É o que o usuário
   quis dizer com "o stream ali mostra o que está passando".

Tudo com timeout curto e cache de 15 s por URL: uma origem lenta ou
fora do ar nunca trava o painel nem o "No Ar" (devolve None e segue
mostrando o último título conhecido). O poller em segundo plano
(atualiza o now_playing da estação a cada 10 s, só quando a música
muda) é o que alimenta o painel, a página pública, o embed e os
sites/apps publicados — todos leem a mesma tabela now_playing.
"""

import http.client
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from database import get_conn
from timeutil import parse_utc

_CACHE = {}  # url -> (timestamp, resultado ou None)
_CACHE_TTL_OK = 15.0
_CACHE_TTL_FAIL = 5.0
_POLLERS = {}  # (station_id, url) -> {"stop": Event, "refs": int, ...}
_POLLERS_LOCK = threading.Lock()


def fix_mojibake(text):
    """Conserta texto UTF-8 lido como latin-1/cp1252 (mojibake).

    Origens brasileiras mandam StreamTitle em latin-1 ou UTF-8, e
    alguns relays reencodam UTF-8 como se fosse latin-1, gerando
    mojibake duplo. Se o texto tem a assinatura (Ã/Â seguido de
    continuacao) e reencodar em cp1252/latin-1 + decodificar UTF-8
    funciona, usa o consertado; senao devolve o original intacto
    ("SAO" com til, "Angela" com circunflexo nao sao tocados: a
    redecodificacao falha e o original fica).
    """
    if not text or not isinstance(text, str):
        return text or ""
    # Origem manda escape literal (\\xC9, \\xC3\\xAA): vira bytes e
    # decodifica UTF-8/latin-1 em vez de mostrar o escape no painel.
    if "\\x" in text:
        import re as _re
        def _esc(m):
            return bytes([int(m.group(1), 16)]).decode("latin-1")
        text = _re.sub(r"\\\\x([0-9a-fA-F]{2})", _esc, text)
        text = _re.sub(r"\\x([0-9a-fA-F]{2})", _esc, text)
    if "\u00c3" not in text and "\u00c2" not in text:
        return text
    for enc in ("cp1252", "latin-1"):
        try:
            fixed = text.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if fixed and "\ufffd" not in fixed:
            return fixed
    return text


def _decode_text(raw):
    """Bytes de metadado -> str: UTF-8 estrito, senao cp1252/latin-1.

    Decodificar tudo como utf-8/ignore (antes) comia os acentos de
    origem latin-1 ("Musica" sem acento, ou caractere sumido) e o
    mojibake passava direto para o painel/historico.
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return fix_mojibake(raw)
    raw = bytes(raw).strip(b"\x00")
    for enc in ("utf-8", "cp1252"):
        try:
            return fix_mojibake(raw.decode(enc))
        except UnicodeDecodeError:
            continue
    return fix_mojibake(raw.decode("latin-1", errors="ignore"))


def split_artist_title(text: str):
    """'Artista - Música' -> (artista, música). Sem ' - ', tudo é título.

    Algumas origens mandam o número da faixa na frente ("17 - Artista -
    Música"): sem tirar o número, o "artista" virava "17" e o título
    ficava com "Artista - Música" inteiro.
    """
    text = fix_mojibake((text or "").strip())
    m = re.match(r"^\d{1,3}\s*[-–]\s*(.+ - .+)$", text)
    if m:
        text = m.group(1).strip()
    if " - " in text:
        artist, _, title = text.partition(" - ")
        return artist.strip(), title.strip()
    if " – " in text:
        artist, _, title = text.partition(" – ")
        return artist.strip(), title.strip()
    return "", text


def _origin(url: str):
    try:
        p = urllib.parse.urlparse(url)
        if not p.scheme or not p.netloc:
            return None, ""
        return f"{p.scheme}://{p.netloc}", (p.path or "")
    except Exception:
        return None, ""


def _http_get(url: str, timeout: float, headers=None):
    # filter_local_user_urls: origem de relay é URL do usuário.
    from database import url_blocked_as_local
    if url_blocked_as_local(url):
        raise RuntimeError("URL local bloqueada (filter_local_user_urls)")
    req = urllib.request.Request(
        url, headers={"User-Agent": "TrocoRadios/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        # Leitura limitada: em servidor de stream, /api/nowplaying ou
        # /currentsong pode devolver o proprio audio sem fim — ler tudo
        # pendurava o poller para sempre e o player nunca mostrava a
        # musica do relay.
        return resp.status, resp.read(262144)


def _from_azuracast_api(url: str, timeout: float):
    """{origem}/api/nowplaying — formato do AzuraCast."""
    origin, path = _origin(url)
    if not origin:
        return None
    try:
        status, raw = _http_get(origin + "/api/nowplaying", timeout)
        if status >= 400:
            return None
        data = json.loads(_decode_text(raw))
        if not isinstance(data, list) or not data:
            return None
        chosen = None
        if len(data) == 1:
            chosen = data[0]
        else:
            # Várias estações na origem: casa pelo apelido no caminho.
            short = path.strip("/").split("/")[0].lower() if path.strip("/") else ""
            for item in data:
                st = item.get("station") or {}
                code = (st.get("shortcode") or "").lower()
                if code and (code in path.lower() or code == short):
                    chosen = item
                    break
        if not chosen:
            return None
        song = (chosen.get("now_playing") or {}).get("song") or {}
        title = (song.get("title") or "").strip()
        artist = (song.get("artist") or "").strip()
        if not title:
            return None
        st = chosen.get("station") or {}
        return {"title": title, "artist": artist,
                "station_name": st.get("name") or "",
                "source": "azuracast"}
    except Exception:
        return None


def _from_icecast_status(url: str, timeout: float):
    origin, path = _origin(url)
    if not origin:
        return None
    try:
        status, raw = _http_get(origin + "/status-json.xsl", timeout)
        if status >= 400:
            return None
        data = json.loads(_decode_text(raw))
        sources = ((data.get("icestats") or {}).get("source"))
        if not sources:
            return None
        if isinstance(sources, dict):
            sources = [sources]
        chosen = None
        for src in sources:
            listen = (src.get("listenurl") or "")
            mount = (src.get("mount") or "")
            if path and (path == mount or listen.endswith(path)):
                chosen = src
                break
        if chosen is None:
            chosen = sources[0]
        title_raw = (chosen.get("title") or "").strip()
        if not title_raw:
            return None
        artist, title = split_artist_title(title_raw)
        return {"title": title, "artist": artist,
                "station_name": (chosen.get("server_name") or ""),
                "source": "icecast"}
    except Exception:
        return None


def _from_shoutcast(url: str, timeout: float):
    origin, _path = _origin(url)
    if not origin:
        return None
    # /currentsong?sid=1 — texto puro com a música atual.
    for endpoint, parse in (
        ("/currentsong?sid=1", "text"),
        ("/7.html", "csv"),
        ("/stats?sid=1", "xml"),
    ):
        try:
            status, raw = _http_get(origin + endpoint, timeout)
            if status >= 400:
                continue
            text = _decode_text(raw).strip()
            song = None
            name = ""
            if parse == "text":
                song = text
            elif parse == "csv":
                parts = text.split(",")
                if len(parts) >= 7:
                    song = parts[6].strip()
            else:
                m = re.search(r"<SONGTITLE>(.*?)</SONGTITLE>", text, re.S)
                if m:
                    import html as _html
                    text = _html.unescape(text)
                    m = re.search(r"<SONGTITLE>(.*?)</SONGTITLE>", text, re.S)
                if m:
                    song = m.group(1).strip()
                n = re.search(r"<SERVERTITLE>(.*?)</SERVERTITLE>", text, re.S)
                if n:
                    name = n.group(1).strip()
            if song:
                artist, title = split_artist_title(song)
                return {"title": title, "artist": artist,
                        "station_name": name, "source": "shoutcast"}
        except Exception:
            continue
    return None


def _from_icy(url: str, timeout: float):
    """Lê o StreamTitle dos metadados ICY do próprio stream."""
    try:
        p = urllib.parse.urlparse(url)
        if not p.scheme or not p.netloc:
            return None
        conn_cls = (http.client.HTTPSConnection if p.scheme == "https"
                    else http.client.HTTPConnection)
        conn = conn_cls(p.netloc, timeout=timeout)
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        try:
            conn.request("GET", path, headers={
                "User-Agent": "TrocoRadios/1.0",
                "Icy-MetaData": "1",
                "Accept": "*/*",
                "Connection": "close",
            })
            resp = conn.getresponse()
            if resp.status >= 400:
                return None
            metaint = resp.getheader("icy-metaint")
            name = fix_mojibake(resp.getheader("icy-name") or "")
            if not metaint:
                return None
            try:
                metaint = int(metaint)
            except ValueError:
                return None
            if metaint <= 0:
                return None
            # Lê áudio até o primeiro bloco de metadados (no máximo
            # ~256 KB de áudio: com metaint 8192–32768 isso é rápido).
            remaining = metaint
            read_total = 0
            while remaining > 0 and read_total < 262144:
                chunk = resp.read(min(remaining, 8192))
                if not chunk:
                    return None
                remaining -= len(chunk)
                read_total += len(chunk)
            length_byte = resp.read(1)
            if not length_byte:
                return None
            meta_len = length_byte[0] * 16
            if meta_len <= 0:
                return None
            meta = resp.read(meta_len)
            if not meta:
                return None
            text = _decode_text(meta)
            # Titulo pode ter apostrofo: vai ate ';StreamUrl= ou o fim.
            m = (re.search(r"StreamTitle='(.*?)';StreamUrl=", text, re.S)
                 or re.search(r"StreamTitle='(.*?)';?\s*$", text, re.S)
                 or re.search(r"StreamTitle='([^']*)';", text))
            if not m or not m.group(1).strip():
                return None
            artist, title = split_artist_title(m.group(1).strip())
            return {"title": title, "artist": artist,
                    "station_name": name, "source": "icy"}
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        return None


def fetch_remote_now_playing(url: str, timeout: float = 5.0):
    """Tocando agora da rádio de origem, ou None se não der para saber.

    Nunca levanta exceção e nunca demora mais que ~timeout por tentativa
    (cada fonte tem o seu próprio timeout curto). Resultado em cache.
    """
    url = (url or "").strip()
    if not url:
        return None
    now = time.time()
    hit = _CACHE.get(url)
    if hit:
        ts, result = hit
        ttl = _CACHE_TTL_OK if result else _CACHE_TTL_FAIL
        if now - ts < ttl:
            return result
    result = None
    # Metadados do proprio stream primeiro (ICY StreamTitle, como o
    # oficial le do relay); API/status da origem como reserva.
    for fn in (_from_icy, _from_azuracast_api, _from_icecast_status,
               _from_shoutcast):
        try:
            result = fn(url, timeout)
        except Exception:
            result = None
        if result and "<" in (result.get("title") or ""):
            result = None  # pagina HTML nao e metadado de musica
        if result:
            break
    _CACHE[url] = (now, result)
    return result


def update_remote_now_playing(station_id: int, title: str, artist: str,
                              playlist_id=None, source_name: str = ""):
    """Grava a música do relay no now_playing da estação, SÓ quando mudou.

    Também registra no histórico (play_history guarda título/artista
    próprios quando não há mídia local) e dispara o webhook de troca de
    música, como o set_now_playing do AutoDJ. Retorna True se mudou.
    """
    title = fix_mojibake((title or "").strip())
    artist = fix_mojibake((artist or "").strip())
    if not title:
        return False
    # A origem às vezes manda "Artista - Música" só no título (artista
    # vazio): sem separar, a Linha do Tempo mostra o título inteiro e o
    # artista em branco.
    if not artist and " - " in title:
        artist, title = split_artist_title(title)
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT title, artist FROM now_playing WHERE station_id=?",
            (station_id,)).fetchone()
        if row and row["title"] == title and row["artist"] == artist:
            return False
        conn.execute(
            "INSERT INTO now_playing (station_id, media_id, title, artist,"
            " duration, started_at) VALUES (?,?,?, ?,0,datetime('now'))"
            " ON CONFLICT(station_id) DO UPDATE SET media_id=NULL,"
            " title=excluded.title, artist=excluded.artist, duration=0,"
            " started_at=datetime('now')",
            (station_id, None, title, artist),
        )
        # A primeira música do relay chega segundos depois do trecho
        # começar: o AutoDJ já registrou a linha placeholder ("Relay —
        # Transmissão remota") no histórico. Em vez de empilhar as duas,
        # completa a linha do placeholder com a música de verdade.
        replaced = False
        if playlist_id:
            last = conn.execute(
                "SELECT id, playlist_id, title, artist, played_at"
                " FROM play_history WHERE station_id=?"
                " ORDER BY played_at DESC, id DESC LIMIT 1",
                (station_id,)).fetchone()
            if last and last["playlist_id"] == playlist_id \
                    and last["artist"] == "Transmissão remota" \
                    and last["title"] == (source_name or ""):
                try:
                    age = (datetime.now(timezone.utc)
                           - parse_utc(last["played_at"])).total_seconds()
                except Exception:
                    age = 9999
                if age < 180:
                    conn.execute(
                        "UPDATE play_history SET title=?, artist=?"
                        " WHERE id=?",
                        (title, artist, last["id"]))
                    replaced = True
        if not replaced:
            conn.execute(
                "INSERT INTO play_history (station_id, media_id, playlist_id,"
                " title, artist) VALUES (?,?,?, ?,?)",
                (station_id, None, playlist_id, title, artist),
            )
        conn.commit()
    finally:
        conn.close()
    from database import log_station_event
    label = f"Relay: {artist} - {title}".strip(" -") if artist else f"Relay: {title}"
    if source_name:
        label += f" ({source_name})"
    log_station_event(station_id, "song", label)
    try:
        from webhooks import fire
        fire(station_id, "song_changed",
             {"title": title, "artist": artist, "duration": 0,
              "playlist": source_name or "Relay"})
    except Exception:
        pass
    return True


def _poller_loop(station_id: int, url: str, playlist_id, label: str):
    key = (station_id, url)
    while True:
        with _POLLERS_LOCK:
            entry = _POLLERS.get(key)
            if not entry or entry["refs"] <= 0:
                _POLLERS.pop(key, None)
                return
        try:
            info = fetch_remote_now_playing(url)
            if info:
                with _POLLERS_LOCK:
                    e = _POLLERS.get(key)
                    if e and info.get("station_name"):
                        e["station_name"] = info["station_name"]
                update_remote_now_playing(
                    station_id, info["title"], info["artist"],
                    playlist_id=playlist_id,
                    source_name=label or info.get("station_name") or "")
        except Exception:
            pass
        for _ in range(10):
            with _POLLERS_LOCK:
                entry = _POLLERS.get(key)
                if not entry or entry["refs"] <= 0:
                    _POLLERS.pop(key, None)
                    return
            time.sleep(1)


def start_remote_poller(station_id: int, url: str, playlist_id=None,
                        label: str = ""):
    """Começa (ou reutiliza) o poller do relay desta estação.

    Devolve uma função stop(): cada ouvinte/trecho de relay chama start
    na entrada e stop() na saída; o poller só para quando o último sair.
    """
    url = (url or "").strip()
    if not url:
        return lambda: None
    key = (station_id, url)
    with _POLLERS_LOCK:
        entry = _POLLERS.get(key)
        if entry is None:
            entry = {"stop": threading.Event(), "refs": 0,
                     "playlist_id": playlist_id, "label": label or ""}
            _POLLERS[key] = entry
            threading.Thread(
                target=_poller_loop,
                args=(station_id, url, playlist_id, label or ""),
                daemon=True).start()
        entry["refs"] += 1

    def _stop():
        with _POLLERS_LOCK:
            e = _POLLERS.get(key)
            if e:
                e["refs"] -= 1

    return _stop


def get_active_relay(station_id: int):
    """Relay ativo nesta estação agora (url + nome da origem), ou None."""
    with _POLLERS_LOCK:
        for (sid, url), entry in list(_POLLERS.items()):
            if sid == station_id and entry["refs"] > 0:
                # Nome da rádio de origem (quando já descoberto) para
                # mostrar no painel; senão, o nome da playlist/mount.
                label = (entry.get("station_name") or entry.get("label") or "")
                return {"url": url, "label": label,
                        "playlist_id": entry.get("playlist_id")}
    return None


def active_relay_count(station_id: int) -> int:
    with _POLLERS_LOCK:
        return sum(1 for (sid, _u), e in _POLLERS.items()
                   if sid == station_id and e["refs"] > 0)
