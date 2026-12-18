import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste da fila do AutoDJ (Troço Rádios).

Cobre: a fila pré-preenchida com as próximas músicas, o "Tocando a
seguir" estável (o que mostra é o que toca), os tempos (atual/final da
música, hora da próxima), a regra de não repetir a mesma música 2 vezes
seguidas com playlist pequena (3 músicas), o jingle na frente da fila e o
modo manual sem preenchimento.

Uso: .venv/bin/python scripts/test_autodj_queue.py (com o servidor no ar)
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


# ---------- setup ----------
for freq, name in ((440, "q1"), (550, "q2"), (660, "q3"), (880, "qj")):
    subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:duration=5",
                    "-f", "mp3", f"/tmp/{name}.mp3", "-y"], capture_output=True)
MP3 = {n: open(f"/tmp/{n}.mp3", "rb").read() for n in ("q1", "q2", "q3", "qj")}

st, login = req("POST", "/api/login",
                body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("Login admin", st == 200 and TOKEN)

SHORT = "fila" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Fila Teste", "short_name": SHORT})
SID = station.get("id") if isinstance(station, dict) else None
check("Estação de teste criada", st in (200, 201) and SID, station)
if not SID:
    print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)

# 3 músicas na playlist "Pequena" (o caso do bug: repetia 2x seguidas).
MIDS = []
for n in ("q1", "q2", "q3"):
    st, up = upload(f"/api/stations/{SID}/media/upload", TOKEN, f"{n}.mp3", MP3[n])
    mid = up.get("id") if isinstance(up, dict) else None
    MIDS.append(mid)
    check(f"Upload {n}.mp3", st in (200, 201) and mid, up)
st, pl = req("POST", f"/api/stations/{SID}/playlists", TOKEN,
             {"name": "Pequena", "type": "default", "weight": 3})
PLID = pl.get("id") if isinstance(pl, dict) else None
check("Playlist Pequena criada", st in (200, 201) and PLID, pl)
for mid in MIDS:
    st, _ = req("POST", f"/api/playlists/{PLID}/media", TOKEN, {"media_id": mid})
    check(f"Música {mid} na playlist", st in (200, 201))

# Fila com 5 lugares (padrão).
st, cfg = req("GET", f"/api/stations/{SID}/autodj", TOKEN)
cfg = dict(cfg) if isinstance(cfg, dict) else {}
cfg["autodj_queue_size"] = 5
st, _ = req("PUT", f"/api/stations/{SID}/autodj", TOKEN, cfg)
check("Fila configurada para 5", st == 200)

from autodj import ensure_queue, pick_next_song, set_now_playing
from database import get_conn

# ---------- T1: fila pré-preenchida ----------
st, queue = req("GET", f"/api/stations/{SID}/queue", TOKEN)
ids = [q.get("media_id") for q in queue] if isinstance(queue, list) else []
check("Fila tem as 3 músicas da playlist", len(ids) == 3, queue)
check("Fila sem música repetida", len(set(ids)) == len(ids) == 3, ids)
check("Fila vem da playlist Pequena",
      all(q.get("playlist_name") == "Pequena" for q in queue), queue)

# ---------- T2: "Tocando a seguir" estável e igual à fila ----------
st, np1 = req("GET", f"/api/stations/{SID}/nowplaying", TOKEN)
st, np2 = req("GET", f"/api/stations/{SID}/nowplaying", TOKEN)
n1 = (np1.get("playing_next") or {}).get("id")
n2 = (np2.get("playing_next") or {}).get("id")
check("Próxima música é a mesma nas 2 consultas", n1 and n1 == n2, (n1, n2))
check("Próxima música é o 1º item da fila", n1 == ids[0], (n1, ids))

# ---------- T3: tempos ----------
# Simula a música atual tocando (o que o radio_stream faz).
first = queue[0]
conn = get_conn()
media = conn.execute("SELECT * FROM media WHERE id=?",
                     (first["media_id"],)).fetchone()
conn.close()
set_now_playing(SID, dict(media))
st, np3 = req("GET", f"/api/stations/{SID}/nowplaying", TOKEN)
now = np3.get("now_playing") or {}
nxt = np3.get("playing_next") or {}
check("Tocando agora tem tempo atual/final",
      now.get("elapsed_seconds") is not None
      and now.get("remaining_seconds") is not None
      and now.get("duration", 0) > 0, now)
check("Próxima música tem hora prevista",
      nxt.get("expected_at") and nxt.get("expected_in_seconds") is not None, nxt)
st, queue3 = req("GET", f"/api/stations/{SID}/queue", TOKEN)
check("Fila tem hora prevista por item",
      isinstance(queue3, list) and queue3
      and all(q.get("expected_at") for q in queue3), queue3)

# ---------- T4: 12 músicas seguidas sem repetir 2x ----------
conn = get_conn()
conn.execute("DELETE FROM play_history WHERE station_id=?", (SID,))
conn.execute("DELETE FROM station_queue WHERE station_id=?", (SID,))
conn.execute("DELETE FROM now_playing WHERE station_id=?", (SID,))
conn.commit()
conn.close()
played = []
prev = None
repeated = False
for _ in range(12):
    song = pick_next_song(SID, consume=True)
    if not song or not song.get("id"):
        break
    if song["id"] == prev:
        repeated = True
    played.append(song["id"])
    prev = song["id"]
    set_now_playing(SID, song)
    ensure_queue(SID)
check("12 músicas sem repetir 2x seguidas", len(played) == 12 and not repeated, played)
check("Rotação usa as 3 músicas", set(played) == set(MIDS), played)

# ---------- T5: jingle devido entra na frente ----------
st, jpl = req("POST", f"/api/stations/{SID}/playlists", TOKEN,
              {"name": "Vinheta", "type": "default", "weight": 3,
               "is_jingle": 1, "trigger_value": 2})
JPLID = jpl.get("id") if isinstance(jpl, dict) else None
st, up = upload(f"/api/stations/{SID}/media/upload", TOKEN, "qj.mp3", MP3["qj"])
JMID = up.get("id") if isinstance(up, dict) else None
st, _ = req("POST", f"/api/playlists/{JPLID}/media", TOKEN, {"media_id": JMID})
check("Playlist jingle criada", JPLID and JMID, (JPLID, JMID))
def _jingle_due_once():
    conn = get_conn()
    conn.execute("DELETE FROM play_history WHERE station_id=?", (SID,))
    conn.execute("DELETE FROM station_queue WHERE station_id=?", (SID,))
    conn.commit()
    conn.close()
    # 2 músicas normais tocadas = jingle devido (1 a cada 2).
    for mid in MIDS[:2]:
        conn = get_conn()
        m = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
        conn.close()
        set_now_playing(SID, dict(m))
    ensure_queue(SID)
    st, q = req("GET", f"/api/stations/{SID}/queue", TOKEN)
    return q


# O broadcaster da estação toca a vinheta a cada 2 músicas (músicas de
# 5 s): se ele tocar a vinheta entre o setup e o ensure_queue, o
# contador zera e a vinheta deixa de estar devida — repete o setup até
# 3 vezes em vez de falhar sem motivo. (Desligar a estação não serve:
# o ensure_queue não preenche com a estação parada.)
queue5 = None
for _ in range(3):
    queue5 = _jingle_due_once()
    if (isinstance(queue5, list) and queue5
            and queue5[0].get("playlist_id") == JPLID):
        break
    time.sleep(1)
check("Jingle entrou na frente da fila",
      isinstance(queue5, list) and queue5
      and queue5[0].get("playlist_id") == JPLID, queue5)

# ---------- T6: modo manual não preenche ----------
st, cfg = req("GET", f"/api/stations/{SID}/autodj", TOKEN)
cfg = dict(cfg) if isinstance(cfg, dict) else {}
cfg["autodj_manual"] = 1
st, _ = req("PUT", f"/api/stations/{SID}/autodj", TOKEN, cfg)
conn = get_conn()
conn.execute("DELETE FROM station_queue WHERE station_id=?", (SID,))
conn.commit()
conn.close()
check("Modo manual: ensure_queue não adiciona nada", ensure_queue(SID) == 0)
st, queue6 = req("GET", f"/api/stations/{SID}/queue", TOKEN)
check("Modo manual: fila continua vazia", queue6 == [], queue6)
cfg["autodj_manual"] = 0
st, _ = req("PUT", f"/api/stations/{SID}/autodj", TOKEN, cfg)
check("Modo manual: volta a preencher", ensure_queue(SID) > 0)

# ---------- T8: o anti-duplicata da playlist manda na repetição ----------
# Playlist "Dupla" com 2 músicas; a "Pequena" é desligada e o jingle
# também, para todo sorteio vir só da Dupla.
st, dpl = req("POST", f"/api/stations/{SID}/playlists", TOKEN,
              {"name": "Dupla", "type": "default", "weight": 3,
               "avoid_duplicates": 0})
DPLID = dpl.get("id") if isinstance(dpl, dict) else None
for mid in MIDS[:2]:
    st, _ = req("POST", f"/api/playlists/{DPLID}/media", TOKEN, {"media_id": mid})
st1, _ = req("PUT", f"/api/playlists/{PLID}", TOKEN, {"is_enabled": 0})
st2, _ = req("DELETE", f"/api/playlists/{JPLID}", TOKEN)
conn = get_conn()
rows = [dict(r) for r in conn.execute(
    "SELECT name, is_enabled, is_jingle, avoid_duplicates FROM playlists"
    " WHERE station_id=?", (SID,))]
conn.close()
by_name = {r["name"]: r for r in rows}
check("Setup T8: Pequena desligada, Vinheta apagada",
      st1 == 200 and st2 in (200, 204)
      and by_name.get("Pequena", {}).get("is_enabled") == 0
      and "Vinheta" not in by_name, rows)
check("Playlist Dupla criada", DPLID, dpl)
# Desliga a estação: o vigia do servidor liga o broadcaster de toda
# estação ativa a cada 60 s, e ele tocaria (músicas de 5 s) e gravaria
# no play_history no meio dos sorteios, trocando o "último tocado".
# pick_next_song não exige estação ativa, então os sorteios seguem.
st, _ = req("PUT", f"/api/stations/{SID}", TOKEN, {"is_enabled": 0})
check("T8: estação desligada (sem broadcaster atrapalhando)", st == 200, st)
time.sleep(2)
conn = get_conn()
conn.execute("DELETE FROM play_history WHERE station_id=?", (SID,))
conn.execute("DELETE FROM station_queue WHERE station_id=?", (SID,))
conn.commit()
conn.close()
for mid in MIDS[:2]:
    conn = get_conn()
    m = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
    conn.close()
    set_now_playing(SID, dict(m))
last_id = MIDS[1]
peeks = [pick_next_song(SID, ignore_queue=True) for _ in range(30)]
peeks = [p["id"] for p in peeks if p and p.get("id")]
check("Anti-duplicata DESLIGADO: sorteio pode repetir a última",
      last_id in peeks, peeks)
st, _ = req("PUT", f"/api/playlists/{DPLID}", TOKEN, {"avoid_duplicates": 1})
peeks2 = [pick_next_song(SID, ignore_queue=True) for _ in range(30)]
peeks2_names = [(p or {}).get("playlist_name") for p in peeks2]
peeks2 = [p["id"] for p in peeks2 if p and p.get("id")]
check("Anti-duplicata LIGADO: nunca repete a última",
      peeks2 and all(p == MIDS[0] for p in peeks2)
      and all(n == "Dupla" for n in peeks2_names),
      (peeks2, peeks2_names))

# ---------- limpeza ----------
st, _ = req("DELETE", f"/api/stations/{SID}", TOKEN)
check("Estação de teste removida", st == 200)

print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
sys.exit(1 if fail else 0)
