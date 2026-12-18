import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Cidade/estado do ouvinte (regressão).

Bug: a coluna Localização da página de Ouvintes mostrava só o país
("Brazil") — cidade e estado sempre vinham None, porque o geo.py só
resolvia o país. Agora resolve cidade/estado/país/coordenadas (GeoLite
City ou ip-api.com, com cache por /24) e a descrição vira
"Cidade, Estado, País", como no AzuraCast real.

Uso: .venv/bin/python scripts/test_listener_geo.py (servidor no ar)
"""
import json
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, "app")
from database import get_conn  # noqa: E402
from geo import ip_hash, resolve_location  # noqa: E402

BASE = "http://localhost:8000"
ok = fail = 0
FAILURES = []
TEST_IP = "189.60.10.20"  # IP público brasileiro (Rio de Janeiro, RJ)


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
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


# 1) Resolução direta
loc = resolve_location(TEST_IP)
check("resolve_location acha a cidade", loc["city"] == "Rio de Janeiro", loc)
check("resolve_location acha o estado",
      loc["region"] in ("Rio de Janeiro", "RJ"), loc)
check("resolve_location acha o país",
      loc["country_name"] in ("Brasil", "Brazil"), loc)
check("resolve_location traz coordenadas",
      loc["lat"] is not None and loc["lon"] is not None, loc)

# IP privado/local não resolve nem quebra
loc_local = resolve_location("127.0.0.1")
check("IP local fica sem localização",
      not loc_local["city"] and not loc_local["country_name"], loc_local)

# 2) Linha de ouvinte de ponta a ponta (como o registro real faz)
st, login = req("POST", "/api/login",
                body=None) if False else (None, None)
import urllib.request as _u
data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = _u.Request(BASE + "/api/login", data=data,
               headers={"Content-Type": "application/json"}, method="POST")
with _u.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]

conn = get_conn()
cur = conn.execute(
    "INSERT INTO listeners (station_id, ip_hash, user_agent, stream)"
    " VALUES (1, ?, 'Mozilla/5.0 (X11; Linux x86_64) Chrome/157.0.0.0',"
    " '/radio.mp3')", (ip_hash(TEST_IP),))
lid = cur.lastrowid
conn.commit()
conn.close()
try:
    from geo import resolve_location_async
    resolve_location_async(TEST_IP, lid)
    got = None
    for _ in range(25):
        time.sleep(0.2)
        conn = get_conn()
        row = conn.execute(
            "SELECT city, region, country_name FROM listeners WHERE id=?",
            (lid,)).fetchone()
        conn.close()
        if row and row["city"]:
            got = dict(row)
            break
    check("Linha do ouvinte ganha cidade/estado em segundo plano",
          bool(got and got["city"] == "Rio de Janeiro"), got)

    st, live_raw = req("GET", "/api/station/1/listeners", token)
    live = json.loads(live_raw)
    mine = [x for x in live if x.get("hash") == ip_hash(TEST_IP)]
    check("API ao vivo devolve a linha de teste", len(mine) == 1, len(live))
    if mine:
        loc_api = mine[0]["location"]
        check("API: description vira 'Cidade, Estado, País'",
              (loc_api.get("description") or "").startswith("Rio de Janeiro,"),
              loc_api)
        check("API: city/region preenchidos",
              loc_api.get("city") == "Rio de Janeiro"
              and loc_api.get("region") in ("Rio de Janeiro", "RJ"), loc_api)
        check("API: lat/lon preenchidos",
              loc_api.get("lat") is not None, loc_api)
finally:
    conn = get_conn()
    conn.execute("DELETE FROM listeners WHERE id=?", (lid,))
    conn.execute("DELETE FROM listener_geo WHERE ip_prefix=?",
                 ("189.60.10.0",))
    conn.commit()
    conn.close()

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
