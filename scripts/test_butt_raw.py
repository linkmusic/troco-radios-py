import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Reproduz o BUTT de verdade (não o simulador com chunked/Content-Length).

O BUTT/Mixxx (libshout) conecta com `SOURCE /radio.mp3 ICE/1.0` (ou
HTTP/1.0), cabeçalhos Icecast e o MP3 cru em seguida, SEM Content-Length
e SEM Transfer-Encoding: chunked — o corpo é infinito. Os testes antigos
usavam chunked ou Content-Length, por isso passavam e o BUTT real falha:
o painel continua na playlist normal.

Uso: .venv/bin/python scripts/test_butt_raw.py (servidor local no ar)
"""
import base64
import json
import socket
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
        print("FALHOU -", name, "|", str(detail)[:300], flush=True)


def req(method, path, token=None, body=None):
    data = None
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=data, headers=headers,
                               method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            out = resp.read()
            return resp.status, json.loads(out.decode() or "null")
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            return e.code, json.loads(out.decode() or "null")
        except Exception:
            return e.code, out


def nowplaying():
    st, r = req("GET", "/api/stations/1/nowplaying")
    return (r or {}).get("now_playing") or {}


subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                "-i", "sine=frequency=660:duration=12",
                "-f", "mp3", "/tmp/live-test.mp3", "-y"],
               capture_output=True)
MP3 = open("/tmp/live-test.mp3", "rb").read()
assert len(MP3) > 10000, len(MP3)

st, login = req("POST", "/api/login",
                body={"email": "admin@localhost",
                      "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("Login admin", st == 200 and TOKEN)

DJ_USER = "djbutt" + str(int(time.time()) % 100000)
DJ_PASS = "SenhaDJ123"
st, dj = req("POST", "/api/stations/1/streamers", TOKEN,
             {"username": DJ_USER, "password": DJ_PASS,
              "display_name": "DJ Butt Raw"})
DJ_ID = dj.get("id") if isinstance(dj, dict) else None
check("DJ criado", st in (200, 201) and DJ_ID, dj)


def raw_butt(version="ICE/1.0", hold_seconds=10.0, port=8001):
    """Socket cru estilo BUTT: SOURCE sem Content-Length e sem chunked.
    Porta 8001 = ouvinte TCP cru do encoder (o uvicorn/8000 fecha esse
    corpo sem framing na hora). Devolve (primeira_resposta,
    [nowplaying durante], erro)."""
    auth = base64.b64encode(f"{DJ_USER}:{DJ_PASS}".encode()).decode()
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.settimeout(5)
    head = (f"SOURCE /radio.mp3 {version}\r\n"
            f"Authorization: Basic {auth}\r\n"
            "Content-Type: audio/mpeg\r\n"
            "ice-name: DJ Butt Raw\r\n"
            "ice-public: 0\r\n\r\n").encode()
    s.sendall(head)
    try:
        first = s.recv(4096)
    except socket.timeout:
        first = b"<sem resposta em 5s>"
    except Exception as e:
        first = f"<erro ao ler resposta: {e}>".encode()
    seen = []

    def stream():
        try:
            sent = 0
            t0 = time.time()
            while time.time() - t0 < hold_seconds:
                chunk = MP3[sent % len(MP3):(sent % len(MP3)) + 8192]
                if not chunk:
                    sent = 0
                    continue
                s.sendall(chunk)
                sent += len(chunk)
                time.sleep(0.25)
        except Exception as e:
            seen.append(f"stream-erro: {e}")

    th = threading.Thread(target=stream, daemon=True)
    th.start()
    for _ in range(3):
        time.sleep(3)
        seen.append(nowplaying())
    try:
        s.shutdown(socket.SHUT_WR)
    except Exception:
        pass
    s.close()
    th.join(timeout=5)
    return first, seen, None


for version in ("HTTP/1.0", "ICE/1.0"):
    print(f"--- variante {version} na porta 8001 (ouvinte cru) ---",
          flush=True)
    first, seen, _ = raw_butt(version=version, port=8001)
    print("resposta do servidor:", first[:200], flush=True)
    print("nowplaying durante:", seen, flush=True)
    live = any(isinstance(n, dict) and n.get("title") == "Ao vivo"
               for n in seen if isinstance(n, dict))
    check(f"Ao vivo com SOURCE {version} sem Content-Length/chunked",
          live, seen)

# Senha errada no ouvinte cru -> 401 e nada de ao vivo.
try:
    auth_bad = base64.b64encode(f"{DJ_USER}:senha-errada".encode()).decode()
    s = socket.create_connection(("127.0.0.1", 8001), timeout=10)
    s.settimeout(5)
    s.sendall(f"SOURCE /radio.mp3 ICE/1.0\r\nAuthorization: Basic "
              f"{auth_bad}\r\nContent-Type: audio/mpeg\r\n\r\n".encode())
    resp_bad = s.recv(4096)
    s.close()
except Exception as e:
    resp_bad = str(e).encode()
check("Senha errada no ouvinte cru recusada (401)",
      resp_bad.startswith(b"HTTP/1.0 401"), resp_bad[:120])

time.sleep(7)
np_after = nowplaying()
check("Depois do DJ sair, o No Ar volta para o AutoDJ",
      np_after.get("title") != "Ao vivo", np_after)

st, _ = req("DELETE", f"/api/streamers/{DJ_ID}", TOKEN)
check("DJ apagado", st == 200, st)

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
