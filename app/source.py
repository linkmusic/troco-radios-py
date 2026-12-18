"""Fonte ao vivo Icecast/Shoutcast (BUTT, Mixxx, RadioBOSS...).

Dois caminhos de entrada, mesma autenticação e mesmo áudio ao vivo:

1. Endpoint ASGI puro, montado em /source (uvicorn, porta 8000): serve
   para clientes que mandam o corpo com framing HTTP (Content-Length ou
   Transfer-Encoding: chunked) — é o que os testes simulados usavam.
2. Ouvinte TCP cru na porta SOURCE_PORT (8001 por padrão): é o caminho
   do encoder DE VERDADE. O BUTT/Mixxx (libshout) manda
   `SOURCE /radio.mp3 ICE/1.0` e o MP3 cru em seguida, SEM Content-Length
   e SEM chunked — o corpo é infinito. O uvicorn/h11 trata esse corpo
   como vazio (responde 200 e fecha a conexão na hora, e o painel nunca
   sai do AutoDJ — reproduzido em scripts/test_butt_raw.py). O ouvinte
   cru lê os cabeçalhos na mão e depois o socket cru, como o Icecast faz.

Como o AzuraCast original, o programa conecta no PONTO DE MONTAGEM
(ex.: /radio.mp3) ou em /source/<apelido-da-estação>. O usuário pode ser o
usuário do DJ ou "source" (o padrão do BUTT/Mixxx); o que vale é a SENHA
do DJ (ou a senha de transmissão da estação). Um handler FastAPI normal
não serve aqui: ao devolver a resposta, o servidor para de entregar o
corpo para uma tarefa em segundo plano, então o áudio nunca chegava. Aqui
a resposta só é completada no fim da conexão.
"""

import asyncio
import base64
import os
import socket
import threading

from auth import verify_password
from autodj import (live_ended, live_push, register_live_connection,
                    streamer_schedule_ok, unregister_live_connection)
from database import get_conn

# Porta do encoder de verdade (BUTT/Mixxx): socket TCP cru, sem HTTP.
# Mudar com AZURACAST_SOURCE_PORT. O painel (8000) continua no uvicorn.
SOURCE_PORT = 8001
_source_running = {"running": False, "port": SOURCE_PORT, "error": ""}


def source_status():
    return dict(_source_running)


async def _reply(send, status: int, text: str):
    body = text.encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [[b"content-type", b"text/plain; charset=utf-8"],
                            [b"content-length", str(len(body)).encode()]]})
    await send({"type": "http.response.body", "body": body})


def _find_station(path: str):
    """Resolve o endereço que o encoder usou: apelido da estação
    (/source/<apelido> ou <apelido>) ou ponto de montagem (/radio.mp3).
    Devolve a linha da estação ou None."""
    path = (path or "").strip("/")
    if path.startswith("source/"):
        path = path[len("source/"):]
    if not path:
        return None
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM stations WHERE short_name=?", (path,)).fetchone()
        if row:
            return dict(row)
        mount = conn.execute(
            "SELECT s.* FROM mount_points m JOIN stations s"
            " ON s.id = m.station_id WHERE m.name=? OR m.name=?",
            (path, "/" + path)).fetchone()
        return dict(mount) if mount else None
    finally:
        conn.close()


def _find_streamer(station_id, username, password):
    """Acha o streamer da estação: primeiro pelo usuário, depois só pela
    senha (o BUTT/Mixxx mandam usuário 'source' por padrão). Devolve a
    linha do streamer ou None."""
    if not password:
        return None
    conn = get_conn()
    try:
        if username:
            row = conn.execute(
                "SELECT * FROM streamers WHERE station_id=? AND username=?"
                " AND is_enabled=1", (station_id, username)).fetchone()
            if row and verify_password(password, row["password_hash"]):
                return dict(row)
        rows = conn.execute(
            "SELECT * FROM streamers WHERE station_id=? AND is_enabled=1",
            (station_id,)).fetchall()
        for row in rows:
            if verify_password(password, row["password_hash"]):
                return dict(row)
        return None
    finally:
        conn.close()


def _streamer_blocked(station, streamer):
    """enable_streamers desligado ou streamer desativado até reactivate_at."""
    if streamer is None:
        return None
    if not station.get("enable_streamers", 1):
        return "Streamers desativados nesta estação"
    react = (streamer.get("reactivate_at") or "").strip()
    if react:
        from datetime import datetime as _dt, timezone as _tz
        try:
            until = _dt.fromisoformat(react)
            now_cmp = _dt.now(_tz.utc) if until.tzinfo else _dt.now()
            if now_cmp < until:
                return ("DJ desativado até " +
                        until.strftime("%d/%m %H:%M") +
                        " (desconectou e a estação desativa o DJ por 15 min)")
        except ValueError:
            pass
    return None


def _find_streamer_anywhere(username, password):
    """Para o Shoutcast (que conecta na raiz, sem apelido na URL): acha o
    streamer pelo usuário ou só pela senha, em qualquer estação."""
    if not password:
        return None
    conn = get_conn()
    try:
        if username:
            row = conn.execute(
                "SELECT * FROM streamers WHERE username=? AND is_enabled=1",
                (username,)).fetchone()
            if row and verify_password(password, row["password_hash"]):
                return dict(row)
        rows = conn.execute(
            "SELECT * FROM streamers WHERE is_enabled=1").fetchall()
        for row in rows:
            if verify_password(password, row["password_hash"]):
                return dict(row)
        return None
    finally:
        conn.close()


def _parse_auth(headers):
    """Usuário e senha do encoder: Basic (Icecast) ou icy-password
    (Shoutcast). Devolve (usuário, senha)."""
    auth = headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode("utf-8", "ignore")
            user, _, pwd = decoded.partition(":")
            if user == "source" and ":" in pwd:
                user, _, pwd = pwd.partition(":")
            return user, pwd
        except Exception:
            pass
    user = headers.get("icy-username", "") or "source"
    pwd = headers.get("icy-password", "")
    # MediaCast (e outros sem campo de usuário) manda "usuario:senha"
    # no campo da senha.
    if user == "source" and ":" in pwd:
        user, _, pwd = pwd.partition(":")
    return user, pwd


def _log_refused(station, username, path, reason):
    """Registra a tentativa de ao vivo recusada no log da estação (o
    painel mostra em Logs), SEM a senha: o dono vê qual usuário e qual
    mount/endereço chegou — e se a tentativa nem chegou ao servidor, não
    aparece nada. Não loga a senha nunca."""
    from database import log_station_event
    msg = (f"Ao vivo recusado: usuário '{username}' em '{path}'"
           f" ({reason})")
    try:
        if station is not None:
            log_station_event(station["id"], "live", msg)
        else:
            print("AO VIVO " + msg + " (estação não encontrada)")
    except Exception:
        pass


def _resolve_encoder(path, username, password):
    """Resolve (estação, streamer, nome do DJ, erro) — lógica comum ao
    caminho ASGI (uvicorn) e ao socket cru (BUTT de verdade).
    `erro` é None ou (status, motivo); a recusa já é registrada no log
    da estação, sem a senha."""
    station = _find_station(path)
    streamer = None
    if station is not None:
        streamer = _find_streamer(station["id"], username, password)
        if streamer is None and password and (
                station.get("source_password")
                or station.get("streamer_password")):
            # Senha de transmissão/streamer da estação (vale para
            # qualquer DJ); streamer_password salvava mas não entrava.
            if password in (station.get("source_password"),
                            station.get("streamer_password")):
                dj_name = username if username != "source" else "DJ"
                return station, None, dj_name, None
    else:
        # Sem estação na URL (Shoutcast na raiz): resolve pelas credenciais.
        streamer = _find_streamer_anywhere(username, password)
        if streamer is not None:
            conn = get_conn()
            row = conn.execute(
                "SELECT * FROM stations WHERE id=?",
                (streamer["station_id"],)).fetchone()
            conn.close()
            station = dict(row) if row else None
    if station is None or streamer is None:
        _log_refused(station, username, path,
                     "usuário ou senha inválidos")
        return station, None, "", (401, "usuário ou senha inválidos")
    blocked = _streamer_blocked(station, streamer)
    if blocked:
        _log_refused(station, username, path, blocked)
        return station, streamer, "", (403, blocked)
    if not streamer_schedule_ok(streamer["id"], bool(streamer["enforce_schedule"])):
        _log_refused(station, username, path,
                     "fora do horário da agenda de DJ")
        return station, streamer, "", (403, "fora do horário da agenda de DJ")
    dj_name = streamer["display_name"] or streamer["username"]
    return station, streamer, dj_name, None


def _after_disconnect(station, streamer_id):
    """Desativa o DJ por 15 min depois de desconectar, se a estação
    configurou `disconnect_deactivate_streamer`."""
    if streamer_id is not None and station.get("disconnect_deactivate_streamer"):
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        until = (_dt.now(_tz.utc)
                 + _td(minutes=15)).isoformat(timespec="seconds")
        conn = get_conn()
        conn.execute("UPDATE streamers SET reactivate_at=? WHERE id=?",
                     (until, streamer_id))
        conn.commit()
        conn.close()


async def source_app(scope, receive, send):
    if scope["type"] != "http":
        return
    if scope["method"] not in ("PUT", "POST", "SOURCE"):
        await _reply(send, 405, "Use PUT (Icecast) ou SOURCE (Shoutcast)")
        return
    path = scope.get("path", "")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in scope.get("headers", [])}
    username, password = _parse_auth(headers)
    station, streamer, dj_name, error = _resolve_encoder(path, username, password)
    if error:
        status, reason = error
        if status == 401:
            await send({"type": "http.response.start", "status": 401,
                        "headers": [[b"content-type", b"text/plain; charset=utf-8"],
                                    [b"www-authenticate", 'Basic realm="Troço Rádios"'.encode("latin-1")]]})
            await send({"type": "http.response.body",
                        "body": "Usuário ou senha inválidos".encode("utf-8")})
        else:
            await _reply(send, 403, reason)
        return
    await _serve(send, receive, station, dj_name,
                 streamer["id"] if streamer else None)


async def _serve(send, receive, station, dj_name, streamer_id):
    # 200 imediato (o programa considera conectado) e o corpo fica aberto.
    await send({"type": "http.response.start", "status": 200,
                "headers": [[b"content-type", b"text/plain; charset=utf-8"]],
                })
    from database import log_station_event
    log_station_event(station["id"], "live",
                      "DJ conectado: " + dj_name)
    # O Desconectar do painel acorda este loop pelo evento (o receive
    # fica parado quando o encoder não manda nada — sem o timeout o
    # corte nunca chegaria numa conexão ociosa).
    kill = threading.Event()
    register_live_connection(station["id"], kill.set)
    try:
        while True:
            try:
                msg = await asyncio.wait_for(receive(), timeout=2.0)
            except asyncio.TimeoutError:
                if kill.is_set():
                    break
                continue
            if msg["type"] == "http.disconnect":
                break
            if msg["type"] == "http.request":
                body = msg.get("body", b"")
                if body:
                    live_push(station["id"], body, dj_name)
                if kill.is_set():
                    break
                if not msg.get("more_body", False):
                    break
    except Exception:
        pass
    finally:
        unregister_live_connection(station["id"], kill.set)
        # Encerra o ao vivo na hora: sem isso o _live_stream ficava até
        # 5 s sem devolver nada e o ouvinte travava mudo para sempre.
        live_ended(station["id"])
    log_station_event(station["id"], "live",
                      "DJ desconectado: " + dj_name)
    _after_disconnect(station, streamer_id)
    await send({"type": "http.response.body", "body": b"OK"})


# ---------- Ouvinte TCP cru (encoder de verdade) ----------

def _recv_headers(conn):
    """Lê os cabeçalhos HTTP/Icecast do socket cru até a linha em branco.
    Devolve (cabeçalho, resto) — o resto já pode ser áudio e não pode
    ser perdido. None se a conexão fechar antes dos cabeçalhos."""
    buf = b""
    conn.settimeout(10)
    while b"\r\n\r\n" not in buf and len(buf) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            return None, b""
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def _handle_source_conn(conn, addr, listen_port=None):
    """Uma conexão de encoder no socket cru: autentica, responde 200 e
    empurra cada pedaço de áudio cru para o ao vivo até desconectar."""
    from database import log_station_event
    try:
        head, rest = _recv_headers(conn)
        if head is None:
            return
        lines = head.decode("latin-1", "ignore").split("\r\n")
        req = lines[0].split()
        if len(req) < 2:
            return
        method, path = req[0].upper(), req[1]
        if method not in ("SOURCE", "PUT", "POST"):
            conn.sendall(b"HTTP/1.0 405 Method Not Allowed\r\n"
                         b"Content-Type: text/plain\r\n\r\n"
                         b"Use SOURCE (Icecast) ou PUT")
            return
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                headers[k.strip().lower()] = v.strip()
        username, password = _parse_auth(headers)
        print(f"Encoder: {method} {path} usuário '{username}' "
              f"de {addr[0]} porta {listen_port}")
        # A porta do DJ identifica a estação: resolve por ela
        # PRIMEIRO. Antes resolvia pelo path e só re-resolvia se não
        # desse erro — encoder no mount "/radio.mp3" (que várias
        # estações têm) caía na primeira estação com esse mount,
        # a senha do DJ da estação certa não casava e voltava 401
        # mesmo conectando na porta certa dela.
        station = streamer = None
        dj_name, error = "", None
        if listen_port:
            _c = get_conn()
            _row = _c.execute(
                "SELECT * FROM stations WHERE dj_port=?",
                (int(listen_port),)).fetchone()
            _c.close()
            if _row:
                station, streamer, dj_name, error = _resolve_encoder(
                    _row["short_name"], username, password)
        if station is None and error is None:
            station, streamer, dj_name, error = _resolve_encoder(
                path, username, password)
        if error:
            status, reason = error
            body = reason.encode("utf-8")
            resp = (f"HTTP/1.0 {status} "
                    f"{'Unauthorized' if status == 401 else 'Forbidden'}\r\n"
                    f"Content-Type: text/plain; charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\n")
            if status == 401:
                resp += 'WWW-Authenticate: Basic realm="Troço Rádios"\r\n'
            conn.sendall(resp.encode("latin-1") + b"\r\n" + body)
            return
        conn.sendall(b"HTTP/1.0 200 OK\r\n"
                     b"Content-Type: text/plain; charset=utf-8\r\n\r\n")
        log_station_event(station["id"], "live",
                          "DJ conectado: " + dj_name)
        # O Desconectar do painel corta este socket (shutdown acorda o
        # recv parado em outra thread; sem isso o encoder ficava ligado
        # e o ao vivo voltava sozinho quando acabava o bloqueio).
        def _close_conn():
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        register_live_connection(station["id"], _close_conn)
        conn.settimeout(60)
        try:
            if rest:
                live_push(station["id"], rest, dj_name)
            while True:
                try:
                    data = conn.recv(8192)
                except socket.timeout:
                    break
                if not data:
                    break
                live_push(station["id"], data, dj_name)
        finally:
            unregister_live_connection(station["id"], _close_conn)
            # Encerra o ao vivo na hora: sem isso o _live_stream ficava até
            # 5 s sem devolver nada e o ouvinte travava mudo para sempre.
            live_ended(station["id"])
            log_station_event(station["id"], "live",
                              "DJ desconectado: " + dj_name)
            _after_disconnect(station,
                              streamer["id"] if streamer else None)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


_listening_ports = set()


def _serve_port(port):
    import time as _time
    srv = None
    for _attempt in range(30):
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("0.0.0.0", port))
            srv.listen(50)
            break
        except Exception as e:
            try:
                srv.close()
            except Exception:
                pass
            srv = None
            if _attempt == 0:
                print(f"Encoder: porta {port} ocupada, tentando de novo "
                      f"por 60 s ({e})")
            _time.sleep(2)
    if srv is None:
        print(f"AVISO: encoder não ouviu na porta {port}")
        _listening_ports.discard(port)
        return
    _source_running["running"] = True
    _source_running["error"] = None
    print(f"Encoder ao vivo ouvindo na porta {port} "
          f"(BUTT/Mixxx -> /radio.aac)")
    while True:
        try:
            conn, addr = srv.accept()
        except Exception:
            return
        threading.Thread(target=_handle_source_conn,
                         args=(conn, addr, port), daemon=True).start()


def _station_ports():
    ports = {8001}
    try:
        conn = get_conn()
        for r in conn.execute(
                "SELECT dj_port FROM stations WHERE dj_port IS NOT NULL"):
            if r[0]:
                ports.add(int(r[0]))
        conn.close()
    except Exception:
        pass
    return ports


def start_source_server(port=None):
    """Ouvinte TCP cru do encoder em CADA porta de rádio (dj_port,
    gerada automática e única a partir de 8001) + vigia que abre a
    porta de rádio nova sem reiniciar."""
    def _watch():
        import time as _time
        while True:
            for p in sorted(_station_ports()):
                if p not in _listening_ports:
                    _listening_ports.add(p)
                    threading.Thread(target=_serve_port, args=(p,),
                                     daemon=True).start()
            _time.sleep(30)
    threading.Thread(target=_watch, daemon=True).start()
