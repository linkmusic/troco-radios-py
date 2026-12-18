import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste do botão Pular música (Troço Rádios).

Cobre: pular a música atual vai para a próxima da fila/sorteio em
poucos segundos, e pular sem nada tocando devolve 400.

Uso: .venv/bin/python scripts/test_skip.py (servidor no ar)
"""
import json
import subprocess
import sys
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
        inner = resp.get("now_playing")
        return inner if isinstance(inner, dict) else {}
    return {}


def wait_np(sid, token, pred, timeout=20):
    for _ in range(int(timeout * 2)):
        cur = np_of(sid, token)
        if pred(cur):
            return cur
        time.sleep(0.5)
    return np_of(sid, token)


for freq, name in ((440, "s1"), (550, "s2")):
    subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:duration=30",
                    "-f", "mp3", f"/tmp/{name}.mp3", "-y"], capture_output=True)
MP3 = {n: open(f"/tmp/{n}.mp3", "rb").read() for n in ("s1", "s2")}

st, login = req("POST", "/api/login",
                body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("Login admin", st == 200 and bool(TOKEN))
if not TOKEN:
    print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)

# Nada tocando -> 400.
SHORT0 = "skipnp" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Skip Nada", "short_name": SHORT0})
SID0 = station.get("id") if isinstance(station, dict) else None
check("Estação parada criada", st in (200, 201) and SID0, station)
st, nope = req("POST", f"/api/stations/{SID0}/skip", TOKEN)
check("Pular sem nada tocando -> 400", st == 400, nope)
st, _ = req("DELETE", f"/api/stations/{SID0}", TOKEN)
check("Estação parada removida", st in (200, 204))

# Duas músicas de 30 s: pula a primeira e cai na segunda.
SHORT = "skip" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Skip Teste", "short_name": SHORT})
SID = station.get("id") if isinstance(station, dict) else None
check("Estação de teste criada", st in (200, 201) and SID, station)
MIDS = []
for n in ("s1", "s2"):
    st, up = upload(f"/api/stations/{SID}/media/upload", TOKEN, f"{n}.mp3", MP3[n])
    mid = up.get("id") if isinstance(up, dict) else None
    MIDS.append(mid)
    check(f"Upload {n}.mp3", st in (200, 201) and mid, up)
st, pl = req("POST", f"/api/stations/{SID}/playlists", TOKEN,
             {"name": "Duas", "type": "default", "weight": 3})
PLID = pl.get("id") if isinstance(pl, dict) else None
check("Playlist criada", st in (200, 201) and PLID, pl)
for mid in MIDS:
    st, _ = req("POST", f"/api/playlists/{PLID}/media", TOKEN, {"media_id": mid})
    check(f"Música {mid} na playlist", st in (200, 201))
st, _ = req("POST", f"/api/stations/{SID}/start", TOKEN)
check("Estação iniciada", st in (200, 201))
cur = wait_np(SID, TOKEN, lambda n: n.get("media_id") in MIDS, timeout=30)
first = cur.get("media_id")
check("Tocando a primeira música", first in MIDS, cur)
other = MIDS[1] if first == MIDS[0] else MIDS[0]
st, skipped = req("POST", f"/api/stations/{SID}/skip", TOKEN)
check("Pular devolve 200", st == 200, skipped)
cur = wait_np(SID, TOKEN, lambda n: n.get("media_id") == other, timeout=20)
check("Depois de pular, toca a outra música",
      cur.get("media_id") == other, cur)
st, _ = req("DELETE", f"/api/stations/{SID}", TOKEN)
check("Estação de teste removida", st in (200, 204))

print(f"\nTotal: {ok + fail} | OK: {ok} | Falhas: {fail}")
if FAILURES:
    print("Falharam:", FAILURES)
sys.exit(1 if fail else 0)
