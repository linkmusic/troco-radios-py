import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Correções pós-verificação:

1. Visualizador de logs mostrava "undefined": /logs/raw devolvia um
   array de linhas e o Vue lê data.contents ({contents, eof, position}).
2. Localização sem cidade: o servidor lia o IP de borda da Cloudflare
   (X-Forwarded-For) em vez do IP real (CF-Connecting-IP), e o cache
   guardava linhas sem cidade por 30 dias (resíduo da época em que só
   se resolvia o país).

Uso: .venv/bin/python scripts/test_logs_geo_fix.py (servidor no ar)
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


def req(method, path, token=None):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    r = urllib.request.Request(BASE + path, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


# --- IP real (sem servidor): CF-Connecting-IP ganha do X-Forwarded-For ---
sys.path.insert(0, "app")
from routes import _client_ip  # noqa: E402


class _Req:
    def __init__(self, headers, host):
        self.headers = headers
        self.client = type("C", (), {"host": host})()


check("IP real: CF-Connecting-IP tem prioridade",
      _client_ip(_Req({"cf-connecting-ip": "189.60.10.20",
                       "x-forwarded-for": "104.29.192.171"},
                      "10.0.0.1")) == "189.60.10.20")
check("IP real: sem CF, usa X-Forwarded-For",
      _client_ip(_Req({"x-forwarded-for": "104.29.192.171, 10.0.0.2"},
                      "10.0.0.1")) == "104.29.192.171")
check("IP real: sem proxy, usa o cliente",
      _client_ip(_Req({}, "127.0.0.1")) == "127.0.0.1")

# --- Cache sem cidade expira em 1 dia (não 30) ---
from database import get_conn  # noqa: E402
from geo import resolve_location  # noqa: E402

# 8.8.8.8 é IP público de verdade (203.0.113.x é faixa de documentação
# e _is_public_ip a rejeita antes mesmo de olhar o cache).
conn = get_conn()
conn.execute(
    "INSERT OR REPLACE INTO listener_geo (ip_prefix, country_code,"
    " country_name, city, region, lat, lon, resolved_at)"
    " VALUES ('8.8.8.0', 'US', 'Estados Unidos', '', '', NULL, NULL,"
    " datetime('now', '-5 days'))")
conn.commit()
conn.close()
loc = resolve_location("8.8.8.8")
check("Cache sem cidade e velho: consulta de novo (não devolve vazio)",
      loc["city"] != "", loc)
conn = get_conn()
conn.execute("DELETE FROM listener_geo WHERE ip_prefix='8.8.8.0'")
conn.commit()
conn.close()

# --- Logs no formato oficial ---
data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = urllib.request.Request(
    BASE + "/api/login", data=data,
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]

st, body = req("GET", "/api/station/1/logs/raw", token)
raw = json.loads(body) if st == 200 else {}
check("Log do servidor: 200 e contents é texto",
      st == 200 and isinstance(raw.get("contents"), str)
      and len(raw["contents"]) > 0, (st, str(raw)[:120]))
check("Log do servidor: position é número e eof é False",
      isinstance(raw.get("position"), int) and raw.get("eof") is False, raw)
st, body = req("GET",
               f"/api/station/1/logs/raw?position={raw.get('position', 0)}",
               token)
raw2 = json.loads(body) if st == 200 else {}
# O próprio acesso ao log gera linha nova no server.log entre as duas
# chamadas, então a segunda pode trazer conteúdo — o certo é a posição
# nunca voltar e o conteúdo ser texto.
check("Log do servidor: position avança e conteúdo é texto",
      st == 200 and isinstance(raw2.get("contents"), str)
      and raw2.get("position", 0) >= raw.get("position", 0), raw2)
st, body = req("GET", "/api/station/1/logs/events", token)
ev = json.loads(body) if st == 200 else {}
check("Eventos: 200 e contents é texto com eof True",
      st == 200 and isinstance(ev.get("contents"), str)
      and ev.get("eof") is True, (st, str(ev)[:120]))

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
