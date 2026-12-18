import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste do relay: o "No Ar" mostra a música da rádio de origem.

Cobre:
- a busca do "tocando agora" da origem por API do AzuraCast, Icecast
  status-json, Shoutcast e metadados ICY do próprio stream;
- a atualização do now_playing (só quando a música muda) + histórico;
- o poller de relay (playlist remota e mount com relay_url) e o fim
  dele quando o relay para (o stop interrompe até um trecho longo);
- o "Tocando agora" dos relays remotos na lista do painel.

Uso: .venv/bin/python scripts/test_relay_nowplaying.py (servidor no ar)
"""
import http.server
import json
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

BASE = "http://localhost:8000"
ok = fail = 0
FAILURES = []


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name, flush=True)
    else:
        fail += 1
        FAILURES.append(name)
        print("FALHOU -", name, "|", str(detail)[:200], flush=True)


def req(method, path, token=None, body=None, raw=False):
    data = None
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            out = resp.read()
            return resp.status, (out if raw else json.loads(out.decode() or "null"))
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            return e.code, json.loads(out.decode() or "null")
        except Exception:
            return e.code, out


# ---------- rádio de origem falsa (4 portas, 1 fonte por porta) ----------
subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=5",
                "-f", "mp3", "/tmp/relay-origin.mp3", "-y"], capture_output=True)
ORIGIN_MP3 = open("/tmp/relay-origin.mp3", "rb").read()
META = b"StreamTitle='Artista Origem - Musica da Origem';"
META_BLOCK = bytes([len(META) // 16]) + META + b"\x00" * (len(META) // 16 * 16 - len(META))


class OriginHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _stream(self):
        audio = (ORIGIN_MP3 * 40)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("icy-name", "Radio Origem Teste")
        self.send_header("icy-metaint", "8192")
        self.end_headers()
        try:
            pos = 0
            while True:
                chunk = audio[pos:pos + 8192]
                if len(chunk) < 8192:
                    pos = 0
                    continue
                self.wfile.write(chunk)
                self.wfile.write(META_BLOCK)
                self.wfile.flush()
                pos += 8192
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        mode = self.server.mode
        path = self.path.split("?")[0]
        if path in ("/radio.mp3", "/relay"):
            if mode == "icy-only":
                return self._stream()
            # Nas outras portas o stream também existe (é o que o
            # relay toca), mas o "tocando agora" vem da outra fonte.
            return self._stream()
        if path == "/api/nowplaying" and mode == "api":
            body = json.dumps([{
                "station": {"id": 1, "name": "Radio Origem API",
                            "shortcode": "origem"},
                "now_playing": {"song": {"title": "Musica da API",
                                         "artist": "Artista API"}}}]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/status-json.xsl" and mode == "status":
            body = json.dumps({"icestats": {"source": [{
                "listenurl": f"http://127.0.0.1:{self.server.server_address[1]}/radio.mp3",
                "mount": "/radio.mp3",
                "server_name": "Radio Origem Status",
                "title": "Cantora Status - Musica do Status"}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if mode == "shoutcast" and path == "/currentsong":
            body = b"Artista Shout - Musica Shout"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if mode == "shoutcast" and path == "/7.html":
            body = b"1,1,0,0,1,128,Artista Shout - Musica Shout"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


class OriginServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_origin(port, mode):
    srv = OriginServer(("127.0.0.1", port), OriginHandler)
    srv.mode = mode
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


ORIGINS = [start_origin(8911, "api"), start_origin(8912, "icy-only"),
           start_origin(8913, "status"), start_origin(8914, "shoutcast")]
time.sleep(0.5)

from remote_meta import (fetch_remote_now_playing, split_artist_title,
                         start_remote_poller, update_remote_now_playing)
from database import get_conn

# ---------- T1: divisão artista - título ----------
check("split 'A - B'", split_artist_title("A - B") == ("A", "B"))
check("split sem hífen", split_artist_title("Só Música") == ("", "Só Música"))
check("split com hífen no título",
      split_artist_title("A - B - C") == ("A", "B - C"))

# ---------- T2-T5: uma fonte por porta ----------
info = fetch_remote_now_playing("http://127.0.0.1:8911/radio.mp3")
check("API AzuraCast da origem", bool(info) and info["title"] == "Musica da API"
      and info["artist"] == "Artista API" and info["source"] == "azuracast", info)
info = fetch_remote_now_playing("http://127.0.0.1:8913/radio.mp3")
check("Icecast status-json", bool(info) and info["title"] == "Musica do Status"
      and info["artist"] == "Cantora Status" and info["source"] == "icecast", info)
info = fetch_remote_now_playing("http://127.0.0.1:8912/radio.mp3")
check("Metadados ICY do stream", bool(info) and info["title"] == "Musica da Origem"
      and info["artist"] == "Artista Origem" and info["source"] == "icy", info)
info = fetch_remote_now_playing("http://127.0.0.1:8914/qualquer.mp3")
check("Shoutcast currentsong", bool(info) and info["title"] == "Musica Shout"
      and info["artist"] == "Artista Shout" and info["source"] == "shoutcast", info)

# ---------- T6: origem fora do ar não trava nem levanta ----------
t0 = time.time()
info = fetch_remote_now_playing("http://127.0.0.1:9/radio.mp3", timeout=2)
check("Origem fora do ar -> None e rápido",
      info is None and time.time() - t0 < 8, f"{info} em {time.time() - t0:.1f}s")

# ---------- T7: grava no No Ar só quando muda + histórico ----------
def _np(station_id):
    conn = get_conn()
    row = conn.execute("SELECT title, artist FROM now_playing WHERE station_id=?",
                       (station_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _hist_count(station_id, title):
    conn = get_conn()
    n = conn.execute("SELECT COUNT(*) c FROM play_history WHERE station_id=?"
                     " AND title=?", (station_id, title)).fetchone()["c"]
    conn.close()
    return n


changed = update_remote_now_playing(1, "Musica Teste Relay", "Artista Teste",
                                    playlist_id=1, source_name="Origem Teste")
check("update_remote_now_playing muda o No Ar",
      changed and (_np(1) or {}).get("title") == "Musica Teste Relay", _np(1))
check("Histórico guarda título/artista do relay",
      _hist_count(1, "Musica Teste Relay") >= 1)
n_before = _hist_count(1, "Musica Teste Relay")
changed2 = update_remote_now_playing(1, "Musica Teste Relay", "Artista Teste",
                                     playlist_id=1)
check("Mesma música não duplica o histórico",
      changed2 is False and _hist_count(1, "Musica Teste Relay") == n_before)

# ---------- T8: poller atualiza o No Ar sozinho ----------
stop = start_remote_poller(1, "http://127.0.0.1:8911/radio.mp3",
                           playlist_id=1, label="Origem API")
seen = None
for _ in range(30):
    time.sleep(0.5)
    if (_np(1) or {}).get("title") == "Musica da API":
        seen = True
        break
check("Poller do relay põe a música da origem no No Ar", bool(seen), _np(1))
stop()
time.sleep(2)

# ---------- login / mounts ----------
st, login = req("POST", "/api/login",
                body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("Login admin", st == 200 and TOKEN)

# ---------- T9: mount com relay_url (o servidor inteiro) ----------
# Cria um mount próprio apontando para a origem falsa (não usa o mount
# de outro teste, que aponta para a porta 8901 do test_tudo).
MOUNT_NAME = "/relaytest" + str(int(time.time()) % 100000) + ".mp3"
st, mount = req("POST", "/api/stations/1/mounts", TOKEN,
                {"name": MOUNT_NAME, "format": "mp3", "bitrate": 128,
                 "relay_url": "http://127.0.0.1:8911/relay"})
MID = mount.get("id") if isinstance(mount, dict) else None
check("Mount de relay criado", st in (200, 201) and MID, mount)
relay_resp = None
relay_thread = None


def _open_relay():
    global relay_resp
    try:
        r = urllib.request.Request("http://127.0.0.1:8000" + MOUNT_NAME)
        relay_resp = urllib.request.urlopen(r, timeout=10)
        relay_resp.read(16384)
        time.sleep(30)  # segura a conexão até o teste fechar
    except Exception:
        pass


relay_thread = threading.Thread(target=_open_relay, daemon=True)
relay_thread.start()
got_relay = None
for _ in range(40):
    time.sleep(0.5)
    st, np_ = req("GET", "/api/stations/1/nowplaying")
    now = (np_ or {}).get("now_playing") or {}
    if now.get("is_relay") and now.get("title") == "Musica da API":
        got_relay = now
        break
check("Mount relay: No Ar vira a música da origem (is_relay)",
      bool(got_relay), got_relay)
try:
    if relay_resp:
        relay_resp.close()
except Exception:
    pass
time.sleep(1)
relay_gone = None
for _ in range(30):
    time.sleep(0.5)
    st, np_ = req("GET", "/api/stations/1/nowplaying")
    now = (np_ or {}).get("now_playing") or {}
    if not now.get("is_relay"):
        relay_gone = True
        break
check("Mount relay: sem ouvinte no relay, o is_relay some", bool(relay_gone))
if MID:
    st, _ = req("DELETE", f"/api/mounts/{MID}", TOKEN)
    check("Mount de relay apagado", st == 200, st)

# ---------- T10: playlist de URL remota (AutoDJ do servidor) ----------
SHORT = "relay" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Relay Teste", "short_name": SHORT})
SID = station.get("id") if isinstance(station, dict) else None
check("Estação de teste criada", st in (200, 201) and SID, station)
PLID = None
if SID:
    st, pl = req("POST", f"/api/stations/{SID}/playlists", TOKEN,
                 {"name": "Origem", "type": "default", "weight": 3,
                  "source": "remote_url",
                  "remote_url": "http://127.0.0.1:8911/radio.mp3",
                  "remote_type": "stream"})
    PLID = pl.get("id") if isinstance(pl, dict) else None
    check("Playlist remota criada", st in (200, 201) and PLID, pl)
got_remote = None
if SID:
    for _ in range(90):
        time.sleep(0.5)
        st, np_ = req("GET", f"/api/stations/{SID}/nowplaying")
        now = (np_ or {}).get("now_playing") or {}
        if now.get("is_relay") and now.get("title") == "Musica da API":
            got_remote = now
            break
    check("Playlist remota: AutoDJ mostra a música da origem",
          bool(got_remote), got_remote)
    # Parar tem que interromper o trecho longo na hora (não em 30 min).
    t0 = time.time()
    st, _ = req("PUT", f"/api/stations/{SID}", TOKEN, {"is_enabled": 0})
    check("Desativar a estação", st == 200, st)
    stopped = None
    for _ in range(30):
        time.sleep(0.5)
        st, np_ = req("GET", f"/api/stations/{SID}/nowplaying")
        now = (np_ or {}).get("now_playing") or {}
        if not now.get("is_relay"):
            stopped = time.time() - t0
            break
    check("Stop interrompe o relay em segundos", stopped is not None and stopped < 15,
          f"{stopped}s" if stopped else "não parou")
    st, _ = req("DELETE", f"/api/stations/{SID}", TOKEN)
    check("Estação de teste apagada", st == 200, st)

# ---------- T11: relays remotos mostram o tocando agora ----------
st, remotes = req("GET", "/api/stations/1/remotes", TOKEN)
check("Lista de relays remotos", st == 200 and isinstance(remotes, list), st)
if isinstance(remotes, list) and remotes:
    check("Relay remoto tem now_playing (ou None sem travar)",
          all("now_playing" in r for r in remotes), remotes[0])
st, admin_relays = req("GET", "/api/admin/relays", TOKEN)
check("Admin relays com now_playing",
      st == 200 and isinstance(admin_relays, list)
      and all("now_playing" in r for r in (admin_relays or [])), st)

# ---------- T11: relay com origem morta não gira o AutoDJ ----------
# URL que recusa conexão na hora (porta 9): o trecho falha em <1 s.
# Antes da correção, o loop pegava o mesmo relay de novo várias vezes por
# segundo — o relógio do No Ar zerava sem parar, o histórico explodia de
# linhas vazias e o contador "Músicas hoje" subia milhares de vezes.
SHORT2 = "morto" + str(int(time.time()) % 100000)
st, station2 = req("POST", "/api/stations", TOKEN,
                   {"name": "Relay Morto", "short_name": SHORT2})
SID2 = station2.get("id") if isinstance(station2, dict) else None
check("Estação de relay morto criada", st in (200, 201) and SID2, station2)
if SID2:
    st, pl2 = req("POST", f"/api/stations/{SID2}/playlists", TOKEN,
                  {"name": "Morto", "type": "default", "weight": 3,
                   "source": "remote_url",
                   "remote_url": "http://127.0.0.1:9/morto.mp3",
                   "remote_type": "stream"})
    check("Playlist de relay morto criada", st in (200, 201) and pl2, pl2)
    up = None
    for _ in range(120):
        time.sleep(0.5)
        st, np_ = req("GET", f"/api/stations/{SID2}/nowplaying")
        now = (np_ or {}).get("now_playing") or {}
        if now.get("title") == "Morto":
            up = True
            break
    check("Relay morto: AutoDJ pega o relay", bool(up))
    time.sleep(20)
    st, h1 = req("GET", f"/api/stations/{SID2}/history?limit=100", TOKEN)
    rows1 = h1 if isinstance(h1, list) else []
    time.sleep(10)
    st, h2 = req("GET", f"/api/stations/{SID2}/history?limit=100", TOKEN)
    rows2 = h2 if isinstance(h2, list) else []
    check("Relay morto: histórico não explode (<=3 linhas em 10 s)",
          len(rows2) - len(rows1) <= 3, f"{len(rows1)} -> {len(rows2)}")
    st, np1 = req("GET", f"/api/stations/{SID2}/nowplaying")
    now1 = (np1 or {}).get("now_playing") or {}
    e1, s1 = now1.get("elapsed_seconds"), now1.get("started_at")
    time.sleep(6)
    st, np2 = req("GET", f"/api/stations/{SID2}/nowplaying")
    now2 = (np2 or {}).get("now_playing") or {}
    e2, s2 = now2.get("elapsed_seconds"), now2.get("started_at")
    check("Relay morto: relógio avança sem zerar",
          e1 is not None and e2 is not None and e2 > e1 and s1 == s2,
          f"{e1} -> {e2} ({s1} / {s2})")
    got = 0
    try:
        r = urllib.request.Request(f"http://127.0.0.1:8000/stream/{SHORT2}")
        with urllib.request.urlopen(r, timeout=15) as resp:
            got = len(resp.read(65536))
    except Exception:
        got = -1
    check("Relay morto: stream entrega áudio (silêncio) em vez de travar",
          got > 0, got)
    st, logs = req("GET", f"/api/stations/{SID2}/logs?limit=50", TOKEN)
    msgs = " ".join((e or {}).get("message", "")
                    for e in (logs if isinstance(logs, list) else []))
    check("Relay morto: erro registrado no log",
          "Relay fora do ar" in msgs, msgs[:150])
    st, _ = req("PUT", f"/api/stations/{SID2}", TOKEN, {"is_enabled": 0})
    st, _ = req("DELETE", f"/api/stations/{SID2}", TOKEN)
    check("Estação de relay morto apagada", st == 200, st)

# ---------- T12: histórico limpo, duração, relays na lista, log em texto --
# - "17 - Artista - Música" não vira artista "17";
# - a linha placeholder "Relay" é completada com a música real, não empilhada;
# - a duração do relay é o tempo até a próxima música (a mais recente é "—");
# - o relay da playlist aparece em /remotes e em /api/admin/relays;
# - /logs/raw devolve texto, não objetos.
from remote_meta import split_artist_title, update_remote_now_playing
check("split tira o número da faixa",
      split_artist_title("17 - Zezé - Comendo em sua mão")
      == ("Zezé", "Comendo em sua mão")
      and split_artist_title("BRUNA KARLA - A Vitória")
      == ("BRUNA KARLA", "A Vitória")
      and split_artist_title("RADIO MIL ALELUIA") == ("", "RADIO MIL ALELUIA"),
      split_artist_title("17 - Zezé - Comendo em sua mão"))
update_remote_now_playing(1, "05 - Fulano - Beltrano", "")
st, h1 = req("GET", "/api/stations/1/history?limit=10", TOKEN)
rows1 = h1 if isinstance(h1, list) else []
check("update_remote_now_playing separa 'Artista - Música' e tira o número",
      any(r.get("title") == "Beltrano" and r.get("artist") == "Fulano"
          for r in rows1), rows1[:3])
st, raw = req("GET", "/api/stations/1/logs/raw?lines=20", TOKEN)
check("Log do servidor devolve texto (não [object Object])",
      isinstance(raw, list) and all(isinstance(x, str) for x in (raw or [])),
      str(raw)[:120])
SHORT3 = "relay12" + str(int(time.time()) % 100000)
st, station3 = req("POST", "/api/stations", TOKEN,
                   {"name": "Relay Doze", "short_name": SHORT3})
SID3 = station3.get("id") if isinstance(station3, dict) else None
check("Estação do T12 criada", st in (200, 201) and SID3, station3)
if SID3:
    st, pl3 = req("POST", f"/api/stations/{SID3}/playlists", TOKEN,
                  {"name": "Relay12", "type": "default", "weight": 3,
                   "source": "remote_url",
                   "remote_url": "http://127.0.0.1:8911/radio.mp3",
                   "remote_type": "stream"})
    PL3 = pl3.get("id") if isinstance(pl3, dict) else None
    check("Playlist de relay do T12 criada", st in (200, 201) and PL3, pl3)
    got = False
    for _ in range(120):
        time.sleep(0.5)
        st, h = req("GET", f"/api/stations/{SID3}/history?limit=10", TOKEN)
        rows = h if isinstance(h, list) else []
        if any(r.get("title") == "Musica da API" for r in rows):
            got = True
            break
    check("Poller registra a música real da origem", got, rows)
    st, h = req("GET", f"/api/stations/{SID3}/history?limit=10", TOKEN)
    rows = h if isinstance(h, list) else []
    check("Sem linha placeholder 'Relay' empilhada no histórico",
          not any(r.get("title") == "Relay12"
                  and r.get("artist") == "Transmissão remota" for r in rows),
          rows)
    st, pj = req("POST", f"/api/stations/{SID3}/playlists", TOKEN,
                 {"name": "Vinheta12", "type": "default", "weight": 1,
                  "is_jingle": 1})
    PJ = pj.get("id") if isinstance(pj, dict) else None
    if PJ:
        from database import get_conn as _gc
        _c = _gc()
        _c.execute("INSERT INTO play_history (station_id, media_id,"
                   " playlist_id, title, artist) VALUES (?,?,?, ?,?)",
                   (SID3, None, PJ, "Vinheta Teste", ""))
        _c.commit()
        _c.close()
        st, h = req("GET", f"/api/stations/{SID3}/history?limit=10", TOKEN)
        rows = h if isinstance(h, list) else []
        check("Vinheta não aparece no histórico exibido",
              not any(r.get("title") == "Vinheta Teste" for r in rows),
              rows)
    # played_at tem resolução de 1 s: sem esperar, as duas linhas caem no
    # mesmo segundo e o intervalo dá 0 (duração desconhecida).
    time.sleep(2)
    update_remote_now_playing(SID3, "Outra Musica", "Outro Artista",
                              playlist_id=PL3, source_name="Relay12")
    time.sleep(1)
    st, h = req("GET", f"/api/stations/{SID3}/history?limit=10", TOKEN)
    rows = h if isinstance(h, list) else []
    newest = rows[0] if rows else {}
    older = rows[1] if len(rows) > 1 else {}
    check("Duração: a mais recente é desconhecida (null, não 0:00)",
          newest.get("title") == "Outra Musica"
          and newest.get("duration") is None, newest)
    check("Duração: a anterior tem a duração até a próxima música",
          older.get("title") == "Musica da API"
          and isinstance(older.get("duration"), int)
          and older["duration"] > 0, older)
    st, rems = req("GET", f"/api/stations/{SID3}/remotes", TOKEN)
    rems = rems if isinstance(rems, list) else []
    check("Relay da playlist aparece em /remotes com o tocando agora",
          any(r.get("is_playlist") and r.get("display_name") == "Relay12"
              and (r.get("now_playing") or {}).get("title") == "Musica da API"
              for r in rems), rems)
    st, adm = req("GET", "/api/admin/relays", TOKEN)
    adm = adm if isinstance(adm, list) else []
    check("Relay da playlist aparece em /api/admin/relays",
          any(r.get("is_playlist") and r.get("display_name") == "Relay12"
              and r.get("type") == "playlist" for r in adm), adm)
    st, _ = req("PUT", f"/api/stations/{SID3}", TOKEN, {"is_enabled": 0})
    st, _ = req("DELETE", f"/api/stations/{SID3}", TOKEN)
    check("Estação do T12 apagada", st == 200, st)

for srv in ORIGINS:
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass

print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
sys.exit(1 if fail else 0)
