import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""URLs completas nas Transmissões (regressão).

Bug: o painel de Transmissões (StreamsPanel) mostrava só o caminho
("/stream/teste", "/hls/teste/stream.m3u8") porque _azura_station
devolvia URLs relativas. No AzuraCast real elas são absolutas
(https://radio.exemplo/stream/teste). Agora a base vem da requisição
(respeitando X-Forwarded-Host/Proto atrás de proxy).

Uso: .venv/bin/python scripts/test_station_urls.py (servidor no ar)
"""
import json
import sys
import urllib.error
import urllib.request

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


def req(method, path, token=None, headers=None):
    h = dict(headers or {})
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(BASE + path, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = urllib.request.Request(
    BASE + "/api/login", data=data,
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]

# Acesso direto: base http://localhost:8000
st, prof = req("GET", "/api/station/1/profile", token)
s = json.loads(prof)["station"]
check("Profile direto: listen_url completa",
      s["listen_url"] == "http://localhost:8000/stream/teste", s["listen_url"])
check("Profile direto: mount url completa",
      s["mounts"][0]["url"] == "http://localhost:8000/stream/teste",
      s["mounts"][0]["url"])
check("Profile direto: hls_url completa",
      s["hls_url"] == "http://localhost:8000/hls/teste/stream.m3u8",
      s["hls_url"])

# Atrás de proxy: base pública, sem localhost
fwd = {"X-Forwarded-Host":
       "painel.exemplo.com",
       "X-Forwarded-Proto": "https"}
st, np = req("GET", "/api/nowplaying/teste", headers=fwd)
s = json.loads(np)["station"]
check("NowPlaying via proxy: listen_url pública",
      s["listen_url"] == "https://fluffy-space-goggles-97xw7596wwq424gg-8000.app.github.dev/stream/teste",
      s["listen_url"])
check("NowPlaying via proxy: hls_url pública",
      s["hls_url"] == "https://fluffy-space-goggles-97xw7596wwq424gg-8000.app.github.dev/hls/teste/stream.m3u8",
      s["hls_url"])
check("NowPlaying via proxy: sem localhost",
      "localhost" not in s["listen_url"] and "localhost" not in s["hls_url"],
      s["listen_url"])

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
