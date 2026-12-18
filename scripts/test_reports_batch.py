import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Linha do tempo, estatísticas, chaves API e listas especiais de arquivos.

Bugs: a Linha do tempo dava 500 (int() em played_at texto) e "Sem
registros" (comparação SQL texto x inteiro); Melhor/Pior e Mais Tocadas
vinham vazios pelo mesmo motivo e com nomes de campo errados
(delta_total em vez de stat_delta); "Tempo de Escuta" dava 404 (a rota
era /listening-time e o Vue chama /by-listening-time); a coluna Dono
das Chaves API vinha vazia (user como string em vez de {email}) e a
descrição na conta vinha vazia (campo `name`, não `comment`); as
listas Músicas Duplicadas / Não Processáveis / Não Atribuídas abriam
a pasta normal (special:* ignorado).

Uso: .venv/bin/python scripts/test_reports_batch.py (servidor no ar)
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


data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = urllib.request.Request(
    BASE + "/api/login", data=data,
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]

RANGE = "start=2026-11-26T00%3A00%3A00-03%3A00&end=2026-12-09T23%3A59%3A59-03%3A00"

# --- Linha do tempo ---
st, body = req("GET", f"/api/station/1/history?{RANGE}&rowCount=25&current=1",
               token)
h = json.loads(body) if st == 200 else {}
check("Timeline: sem 500", st == 200, st)
check("Timeline: traz registros", h.get("total", 0) > 0, h.get("total"))
row0 = (h.get("rows") or [{}])[0]
check("Timeline: played_at é timestamp",
      isinstance(row0.get("played_at"), int) and row0["played_at"] > 0, row0)
check("Timeline: ouvintes e delta preenchidos",
      row0.get("listeners_start") is not None
      and row0.get("delta_total") is not None, row0)
st, body = req("GET", "/api/station/1/history?rowCount=25&current=1", token)
h2 = json.loads(body) if st == 200 else {}
check("Timeline sem datas: sem 500 e com registros",
      st == 200 and h2.get("total", 0) > 0, (st, h2.get("total")))

# --- Estatísticas ---
st, body = req("GET",
               f"/api/station/1/reports/overview/best-and-worst?{RANGE}",
               token)
bw = json.loads(body) if st == 200 else {}
check("Best/Worst: 200", st == 200, st)
check("Best/Worst: mais tocadas com plays",
      len(bw.get("mostPlayed", [])) > 0
      and bw["mostPlayed"][0].get("num_plays", 0) > 0, bw.get("mostPlayed"))
best = (bw.get("bestAndWorst") or {}).get("best") or []
check("Best/Worst: melhor com stat_delta/stat_start/stat_end",
      len(best) > 0 and "stat_delta" in best[0]
      and "stat_start" in best[0] and best[0].get("song", {}).get("id"),
      best[:1])
st, body = req("GET",
               f"/api/station/1/reports/overview/by-listening-time?{RANGE}",
               token)
lt = json.loads(body) if st == 200 else {}
check("Tempo de Escuta: 200 (não 404)", st == 200, st)
check("Tempo de Escuta: faixas com valores",
      len(lt.get("all", [])) == 7
      and sum(x.get("value", 0) for x in lt["all"]) > 0, lt.get("all"))

# --- Chaves API ---
st, body = req("GET",
               "/api/admin/api-keys?internal=true&rowCount=5&current=1",
               token)
ak = json.loads(body) if st == 200 else {}
r0 = (ak.get("rows") or [{}])[0]
check("API Keys admin: dono é objeto {email}",
      isinstance(r0.get("user"), dict) and r0["user"].get("email"), r0)
check("API Keys admin: descrição preenchida",
      bool(r0.get("comment")), r0)
st, body = req("GET",
               "/api/frontend/account/api-keys?internal=true&rowCount=5&current=1",
               token)
ak2 = json.loads(body) if st == 200 else {}
r1 = (ak2.get("rows") or [{}])[0]
check("API Keys conta: descrição preenchida",
      bool(r1.get("comment")), r1)

# --- Listas especiais de arquivos ---
for kind, name in [("duplicates", "Duplicadas"),
                   ("unprocessable", "Não processáveis"),
                   ("unassigned", "Não atribuídas")]:
    st, body = req(
        "GET",
        f"/api/station/1/files/list?currentDirectory=special%3A{kind}&rowCount=25&current=1",
        token)
    fl = json.loads(body) if st == 200 else {}
    rows = fl.get("rows") or []
    normal = all((x.get("type") == "directory") for x in rows)
    check(f"Arquivos {name}: não é a pasta normal",
          st == 200 and not (rows and normal), (st, fl.get("total")))

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
