import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Pop-ups de ação (ApiStatus): os botões do painel (Pular música,
Desconectar, Iniciar, Parar, Reiniciar — useMakeApiCall e Restart.vue)
leem data.formatted_message e data.success para o pop-up no canto
superior direito. Sem esses campos o toast vinha vazio, só a barra
laranja com o X.

Ordem importa: pular primeiro (com música tocando), parar por último
e ligar de novo no fim para deixar a estação como estava.

Uso: .venv/bin/python scripts/test_api_status.py (servidor no ar)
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


def req(method, path, token, body=None):
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + token}
    data = json.dumps(body if body is not None else {}).encode()
    r = urllib.request.Request(BASE + path, data=data, headers=headers,
                               method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = urllib.request.Request(
    BASE + "/api/login", data=data,
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]

# (endpoint, mensagem esperada no pop-up)
CASES = [
    ("/api/station/1/backend/skip", "Música pulada."),
    ("/api/station/1/backend/disconnect", "Nenhum DJ ao vivo conectado."),
    ("/api/station/1/frontend/disconnect", "Nenhum DJ ao vivo conectado."),
    ("/api/station/1/backend/restart", "Transmissão reiniciada."),
    ("/api/station/1/frontend/restart", "Transmissão reiniciada."),
    ("/api/station/1/restart", "Transmissão reiniciada."),
    ("/api/station/1/reload", "Transmissão recarregada."),
    ("/api/station/1/backend/stop", "Transmissão parada."),
    ("/api/station/1/backend/start", "Transmissão iniciada."),
    ("/api/station/1/frontend/stop", "Transmissão parada."),
    ("/api/station/1/frontend/start", "Transmissão iniciada."),
]
for path, expected in CASES:
    st, body = req("POST", path, token)
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = {}
    check(f"{path}: success true e mensagem '{expected}'",
          st == 200 and data.get("success") is True
          and data.get("formatted_message") == expected, (st, body[:200]))

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
