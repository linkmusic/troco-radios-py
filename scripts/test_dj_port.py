import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Porta do DJ (Editar perfil > Transmissão).

O formulário mostrava 8000 (a porta do painel) como porta do DJ —
quem configurava o BUTT com 8000 caía no uvicorn e o ao vivo não
entrava. A porta do encoder é a 8001 (ouvinte TCP cru), a mesma do
cartão de conexão da aba Transmissão ao vivo. A porta do frontend
(ouvintes) continua 8000.

Uso: .venv/bin/python scripts/test_dj_port.py (servidor no ar)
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


def req(method, path, body=None):
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + token}
    data = json.dumps(body if body is not None else {}).encode()
    rq = urllib.request.Request(BASE + path, data=data, headers=headers,
                                method=method)
    try:
        with urllib.request.urlopen(rq, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"_error": e.read().decode()[:200]}


data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = urllib.request.Request(
    BASE + "/api/login", data=data,
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]

st, prof = req("GET", "/api/station/1/profile/edit")
bk = (prof.get("backend_config") or {})
fc = (prof.get("frontend_config") or {})
check("Editar perfil: porta do DJ é 8001",
      st == 200 and bk.get("dj_port") == 8001, (st, bk.get("dj_port")))
check("Editar perfil: porta do frontend (ouvintes) é 8000",
      fc.get("port") == 8000, fc.get("port"))
check("Editar perfil: ponto de montagem do DJ é /radio.mp3",
      bk.get("dj_mount_point") == "/radio.mp3", bk.get("dj_mount_point"))

st, vue = req("GET", "/api/station/1/vue/streamers")
check("Transmissão ao vivo: mesma porta do DJ (8001)",
      st == 200 and vue.get("connectionStreamPort") == 8001,
      (st, vue.get("connectionStreamPort")))

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
