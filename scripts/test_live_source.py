import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste da transmissão ao vivo (como o BUTT faz).

Simula um encoder Icecast/Shoutcast conectando no ponto de montagem:
- usuário "source" + senha do DJ (o padrão do BUTT/Mixxx);
- usuário do DJ + senha do DJ;
- cabeçalho icy-password (Shoutcast, método SOURCE);
- senha errada -> 401;
- durante a conexão, o No Ar mostra "Ao vivo" com o nome do DJ mesmo
  sem nenhum ouvinte, e volta para a música do AutoDJ sozinho quando o
  DJ sai (igual ao AzuraCast).

Uso: .venv/bin/python scripts/test_live_source.py (servidor no ar)
"""
import base64
import http.client
import json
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

DJ_USER = "djteste" + str(int(time.time()) % 100000)
DJ_PASS = "SenhaDJ123"
st, dj = req("POST", "/api/stations/1/streamers", TOKEN,
             {"username": DJ_USER, "password": DJ_PASS,
              "display_name": "DJ Teste"})
DJ_ID = dj.get("id") if isinstance(dj, dict) else None
check("DJ criado", st in (200, 201) and DJ_ID, dj)


def put_encoder(path, auth_user, auth_pass, method="PUT", icy=False,
                hold_seconds=6.0):
    """PUT/SOURCE com o corpo enviado aos poucos (como um encoder de
    verdade, que fica conectado transmitindo). Devolve (status, erro)."""
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=20)
    headers = {"Content-Type": "audio/mpeg",
               "Content-Length": str(len(MP3))}
    if icy:
        headers["icy-username"] = auth_user
        headers["icy-password"] = auth_pass
    else:
        raw = base64.b64encode(f"{auth_user}:{auth_pass}".encode()).decode()
        headers["Authorization"] = "Basic " + raw
    conn.putrequest(method, path, skip_host=False, skip_accept_encoding=True)
    for k, v in headers.items():
        conn.putheader(k, v)
    conn.endheaders()
    sent = 0
    step = 8192
    t0 = time.time()
    try:
        while sent < len(MP3):
            chunk = MP3[sent:sent + step]
            conn.send(chunk)
            sent += len(chunk)
            if time.time() - t0 < hold_seconds:
                time.sleep(0.25)
        resp = conn.getresponse()
        resp.read()
        return resp.status, None
    except Exception as e:
        return None, str(e)
    finally:
        conn.close()


def put_quick(path, auth_user, auth_pass, method="PUT", icy=False):
    return put_encoder(path, auth_user, auth_pass, method=method,
                       icy=icy, hold_seconds=0)


# 1) Senha errada -> 401 (e nada de ao vivo).
st, _ = put_quick("/radio.mp3", "source", "senha-errada")
check("Senha errada recusada (401)", st == 401, st)

# 2) "source" + senha do DJ, conexão longa: No Ar vira "Ao vivo" no meio.
result = {}
th = threading.Thread(target=lambda: result.update(
    {"r": put_encoder("/radio.mp3", "source", DJ_PASS)}))
th.start()
time.sleep(2)
np_live = nowplaying()
check("No Ar mostra 'Ao vivo' com o DJ (sem precisar de ouvinte)",
      np_live.get("title") == "Ao vivo"
      and np_live.get("artist") == "DJ Teste", np_live)
# Ouvinte recebe áudio enquanto o DJ está no ar.
heard = []
try:
    c = http.client.HTTPConnection("127.0.0.1", 8000, timeout=10)
    c.request("GET", "/stream/teste")
    r = c.getresponse()
    heard = r.read(4096)
    c.close()
except Exception as e:
    heard = str(e).encode()
check("Ouvinte recebe áudio durante o ao vivo",
      isinstance(heard, bytes) and len(heard) > 0, len(heard))
th.join()
check("Encoder 'source' + senha do DJ conecta (200)",
      (result.get("r") or (None,))[0] == 200, result.get("r"))
time.sleep(7)
np_after = nowplaying()
check("Depois do DJ sair, o No Ar volta para o AutoDJ",
      np_after.get("title") != "Ao vivo", np_after)

# 3) Usuário do DJ + senha do DJ.
st, _ = put_quick("/radio.mp3", DJ_USER, DJ_PASS)
check("Encoder com usuário do DJ conecta (200)", st == 200, st)
time.sleep(7)

# 4) Shoutcast: SOURCE + icy-password no /source/<apelido>.
st, _ = put_quick("/source/teste", DJ_USER, DJ_PASS,
                  method="SOURCE", icy=True)
check("Shoutcast SOURCE + icy-password conecta (200)", st == 200, st)
time.sleep(7)

# 5) Senha de transmissão da estação vale para qualquer DJ.
st, _ = req("PUT", "/api/stations/1", TOKEN,
            {"source_password": "SenhaTransmissao123"})
check("Senha de transmissão configurada", st == 200, st)
st, _ = put_quick("/radio.mp3", "source", "SenhaTransmissao123")
check("Encoder com senha de transmissão conecta (200)", st == 200, st)
time.sleep(7)

st, _ = req("DELETE", f"/api/streamers/{DJ_ID}", TOKEN)
check("DJ apagado", st == 200, st)

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
