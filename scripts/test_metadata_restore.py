import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste do "Voltar ao normal" dos metadados (Troço Rádios).

O bug: o modal "Atualizar metadados" não tinha volta — o texto editado
ficava grudado. No arquivo da mídia, para sempre (a linha da mídia era
sobrescrita no banco); no relay, até a origem trocar de música (o poller
só grava quando muda).

Cobre:
- arquivo local: editar -> restaurar volta título/artista das tags do
  MP3 no No Ar E na linha da mídia;
- arquivo sumido do disco: restaurar devolve 400 com explicação;
- relay: editar -> restaurar busca a música atual na origem na hora e
  volta o No Ar para ela;
- nada tocando: restaurar devolve 400.

Uso: .venv/bin/python scripts/test_metadata_restore.py (servidor no ar)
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


def upload(path, token, filename, data):
    boundary = "----testboundary1234"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\nContent-Type: audio/mpeg\r\n\r\n").encode() \
        + data + b"\r\n" + f"--{boundary}--\r\n".encode()
    r = urllib.request.Request(BASE + path, data=body, method="POST",
                               headers={"Authorization": "Bearer " + token,
                                        "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]


def np_of(sid, token):
    st, resp = req("GET", f"/api/stations/{sid}/nowplaying", token)
    if isinstance(resp, dict):
        # GET /nowplaying devolve {station_id, listeners, now_playing: {...}}
        inner = resp.get("now_playing")
        return inner if isinstance(inner, dict) else {}
    return {}


def media_row(mid, token, sid):
    st, rows = req("GET", f"/api/stations/{sid}/media", token)
    if isinstance(rows, list):
        for r in rows:
            if r.get("id") == mid:
                return r
    return {}


def wait_np(sid, token, pred, timeout=90):
    for _ in range(int(timeout)):
        cur = np_of(sid, token)
        if pred(cur):
            return cur
        time.sleep(1)
    return np_of(sid, token)


# ---------- rádio de origem falsa (status-json) ----------
subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=5",
                "-f", "mp3", "/tmp/relay-origin.mp3", "-y"], capture_output=True)
ORIGIN_MP3 = open("/tmp/relay-origin.mp3", "rb").read()


class OriginHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/radio.mp3", "/relay"):
            audio = ORIGIN_MP3 * 40
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("icy-name", "Radio Origem Teste")
            self.end_headers()
            try:
                self.wfile.write(audio[:8192])
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if path == "/status-json.xsl":
            body = json.dumps({"icestats": {"source": [{
                "listenurl": "http://127.0.0.1:8915/radio.mp3",
                "mount": "/radio.mp3",
                "server_name": "Radio Origem Status",
                "title": "Cantora Status - Musica do Status"}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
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


ORIGIN = OriginServer(("127.0.0.1", 8915), OriginHandler)
threading.Thread(target=ORIGIN.serve_forever, daemon=True).start()
time.sleep(0.5)

# ---------- MP3 com tags conhecidas (60 s, para não trocar no meio) ----------
subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=60",
                "-metadata", "title=Musica Original",
                "-metadata", "artist=Artista Original",
                "-f", "mp3", "/tmp/meta-orig.mp3", "-y"], capture_output=True)
MP3 = open("/tmp/meta-orig.mp3", "rb").read()

st, login = req("POST", "/api/login",
                body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("Login admin", st == 200 and bool(TOKEN))
if not TOKEN:
    print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)

# ---------- CASO 1: arquivo local ----------
SHORT = "meta" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Meta Teste", "short_name": SHORT})
SID = station.get("id") if isinstance(station, dict) else None
check("Estação de teste criada", st in (200, 201) and SID, station)

st, up = upload(f"/api/stations/{SID}/media/upload", TOKEN, "meta-orig.mp3", MP3)
MID = up.get("id") if isinstance(up, dict) else None
check("Upload com tags lidas do arquivo",
      st in (200, 201) and up.get("title") == "Musica Original"
      and up.get("artist") == "Artista Original", up)
FILE_PATH = up.get("path") if isinstance(up, dict) else None

st, pl = req("POST", f"/api/stations/{SID}/playlists", TOKEN,
             {"name": "Geral", "type": "default", "weight": 3})
PLID = pl.get("id") if isinstance(pl, dict) else None
check("Playlist criada", st in (200, 201) and PLID, pl)
st, _ = req("POST", f"/api/playlists/{PLID}/media", TOKEN, {"media_id": MID})
check("Música na playlist", st in (200, 201))

st, _ = req("POST", f"/api/stations/{SID}/start", TOKEN)
check("Estação iniciada", st in (200, 201))
cur = wait_np(SID, TOKEN, lambda n: n.get("media_id") == MID)
check("Tocando a música de teste", cur.get("media_id") == MID, cur)

st, edited = req("PUT", f"/api/stations/{SID}/nowplaying", TOKEN,
                 {"title": "Titulo Editado", "artist": "Artista Editado"})
check("Editar metadados (PUT)", st == 200, edited)
cur = np_of(SID, TOKEN)
check("No Ar mostra o texto editado",
      cur.get("title") == "Titulo Editado"
      and cur.get("artist") == "Artista Editado", cur)
row = media_row(MID, TOKEN, SID)
check("Linha da mídia também foi sobrescrita (o bug)",
      row.get("title") == "Titulo Editado"
      and row.get("artist") == "Artista Editado", row)

st, back = req("POST", f"/api/stations/{SID}/nowplaying/restore", TOKEN)
check("Restaurar volta ao normal",
      st == 200 and back.get("title") == "Musica Original"
      and back.get("artist") == "Artista Original"
      and back.get("source") == "file", back)
cur = np_of(SID, TOKEN)
check("No Ar voltou ao original",
      cur.get("title") == "Musica Original"
      and cur.get("artist") == "Artista Original", cur)
row = media_row(MID, TOKEN, SID)
check("Linha da mídia voltou ao original",
      row.get("title") == "Musica Original"
      and row.get("artist") == "Artista Original", row)

# Arquivo sumido do disco: restaurar tem que avisar, não inventar.
st, _ = req("PUT", f"/api/stations/{SID}/nowplaying", TOKEN,
            {"title": "Titulo Editado 2", "artist": "Artista Editado 2"})
if FILE_PATH and Path(FILE_PATH).exists():
    Path(FILE_PATH).unlink()
st, gone = req("POST", f"/api/stations/{SID}/nowplaying/restore", TOKEN)
check("Arquivo sumido -> 400 explicando",
      st == 400 and "disco" in str(gone.get("detail", "")), gone)

st, _ = req("DELETE", f"/api/stations/{SID}", TOKEN)
check("Estação de teste removida", st in (200, 204))

# ---------- CASO 2: relay ----------
SHORT2 = "metarel" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Meta Relay Teste", "short_name": SHORT2})
SID2 = station.get("id") if isinstance(station, dict) else None
check("Estação de relay criada", st in (200, 201) and SID2, station)
st, pl = req("POST", f"/api/stations/{SID2}/playlists", TOKEN,
             {"name": "Origem", "type": "default", "weight": 3,
              "source": "remote_url",
              "remote_url": "http://127.0.0.1:8915/radio.mp3",
              "remote_type": "stream"})
check("Playlist de relay criada",
      st in (200, 201) and pl.get("source") == "remote_url", pl)
st, _ = req("POST", f"/api/stations/{SID2}/start", TOKEN)
check("Estação de relay iniciada", st in (200, 201))
cur = wait_np(SID2, TOKEN,
              lambda n: n.get("title") == "Musica do Status")
check("Poller pôs a música da origem no No Ar",
      cur.get("title") == "Musica do Status"
      and cur.get("artist") == "Cantora Status", cur)
st, _ = req("PUT", f"/api/stations/{SID2}/nowplaying", TOKEN,
            {"title": "Texto Meu", "artist": "Eu Mesmo"})
cur = np_of(SID2, TOKEN)
check("Relay com texto editado",
      cur.get("title") == "Texto Meu", cur)
st, back = req("POST", f"/api/stations/{SID2}/nowplaying/restore", TOKEN)
check("Restaurar o relay volta a música da origem",
      st == 200 and back.get("title") == "Musica do Status"
      and back.get("artist") == "Cantora Status"
      and back.get("source") == "remote", back)
cur = np_of(SID2, TOKEN)
check("No Ar do relay voltou ao original",
      cur.get("title") == "Musica do Status"
      and cur.get("artist") == "Cantora Status", cur)
st, _ = req("DELETE", f"/api/stations/{SID2}", TOKEN)
check("Estação de relay removida", st in (200, 204))

# ---------- CASO 3: nada tocando ----------
SHORT3 = "metanp" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Meta Nada Tocando", "short_name": SHORT3})
SID3 = station.get("id") if isinstance(station, dict) else None
check("Estação parada criada", st in (200, 201) and SID3, station)
st, nope = req("POST", f"/api/stations/{SID3}/nowplaying/restore", TOKEN)
check("Nada tocando -> 400", st == 400, nope)
st, _ = req("DELETE", f"/api/stations/{SID3}", TOKEN)
check("Estação parada removida", st in (200, 204))

ORIGIN.shutdown()
ORIGIN.server_close()

print(f"\nTotal: {ok + fail} | OK: {ok} | Falhas: {fail}")
if FAILURES:
    print("Falharam:", FAILURES)
sys.exit(1 if fail else 0)
