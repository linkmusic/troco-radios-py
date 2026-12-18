import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Ouvintes ao vivo x histórico + Páginas Públicas (regressão).

Bug: GET /api/station/{id}/listeners ignorava os parâmetros e devolvia
sempre o histórico inteiro — a aba "Ao vivo" mostrava 56 ouvintes e
174 h como se estivessem ao vivo. O painel oficial usa o mesmo endpoint
para as duas abas: sem start/end = só quem está conectado agora; com
start/end = só o período. Também cobre: CSV, o cartão Páginas Públicas
(enableOnDemand vinha fixo False e escondia a linha "Mídia Sob Demanda")
e as subpáginas públicas (/podcasts, /schedule, /ondemand...), que davam
404.

Uso: .venv/bin/python scripts/test_listeners_live.py (servidor no ar)
"""
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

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
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


st, login = req("POST", "/api/login",
                body={"email": "admin@localhost",
                      "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = json.loads(login).get("token") if st == 200 else None
check("Login admin", bool(TOKEN))

# --- Páginas Públicas: valores reais do banco ---
st, dash = req("GET", "/api/station/1/dashboard", TOKEN)
d = json.loads(dash)
check("Dashboard: Páginas Públicas ligadas", d.get("enablePublicPages") is True, d)
check("Dashboard: Mídia Sob Demanda ligada (não fixa False)",
      d.get("enableOnDemand") is True, d)
check("Dashboard: URL da Mídia Sob Demanda",
      d.get("onDemandUrl") == "/public/teste/ondemand", d)

# --- Subpáginas públicas ---
for sub in ("podcasts", "schedule", "ondemand", "requests", "history"):
    st, _ = req("GET", f"/public/teste/{sub}")
    check(f"Subpágina pública /public/teste/{sub} abre (200)", st == 200, st)
st, _ = req("GET", "/public/teste/xyz")
check("Subpágina pública inexistente dá 404", st == 404, st)

# --- Ouvintes: ao vivo só tem sessão aberta ---
st, live_raw = req("GET", "/api/station/1/listeners", TOKEN)
live = json.loads(live_raw)
import sqlite3
conn = sqlite3.connect("data/azuracast.db")
open_rows = conn.execute(
    "SELECT COUNT(*) FROM listeners WHERE station_id=1 AND "
    "disconnected_at IS NULL").fetchone()[0]
conn.close()
check("Ao vivo devolve só sessões abertas",
      len(live) == open_rows, (len(live), open_rows))
check("Ao vivo: tempo conectado dos abertos é até agora (>0 ou sessão nova)",
      all(r.get("connected_time", 0) >= 0 for r in live), live[:1])

# --- Ouvintes: histórico respeita o período ---
from urllib.parse import quote as _q
now = datetime.now(timezone.utc)
start = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
end = now.strftime("%Y-%m-%dT%H:%M:%S+00:00")
st, hist_raw = req("GET",
                   f"/api/station/1/listeners?start={_q(start)}&end={_q(end)}",
                   TOKEN)
hist = json.loads(hist_raw)
check("Histórico (2 dias) devolve linhas", len(hist) > 0, len(hist))
check("Histórico tem mais linhas que o ao vivo",
      len(hist) >= len(live), (len(hist), len(live)))

# --- CSV ---
st, csv = req("GET", "/api/station/1/listeners?format=csv", TOKEN)
check("Download CSV devolve cabeçalho",
      st == 200 and csv.startswith("IP,Tempo (s),Início,Fim"), csv[:80])

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
