import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste da hora certa falada (estilo ZaraRadio).

Cobre: playlist pronta (setup idempotente), geração da voz padrão
(espeak-ng), status/partes, composição do anúncio (hora cheia, hora 1,
minuto 1, parte faltando, uma vez por hora, modo manual), flag
is_time_announcement na API de playlists e o anúncio tocando de
verdade no AutoDJ (broadcaster da estação de teste).

Uso: .venv/bin/python scripts/test_hora_certa.py (com o servidor no ar)
"""
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

BASE = "http://localhost:8000"
ok = fail = 0
FAILURES = []


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name)
    else:
        fail += 1
        FAILURES.append(name)
        print("FALHOU -", name, "|", detail)


def api(method, path, token=None, body=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            text = r.read().decode()
            return r.status, (json.loads(text) if text else {})
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        try:
            return e.code, json.loads(text)
        except Exception:
            return e.code, {"detail": text}


# --- login ---
st, login = api("POST", "/api/login", body={"email": "admin@localhost",
                                            "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("login admin", st == 200 and bool(TOKEN), str(login)[:120])

# --- estação de teste (limpa e recria) ---
from database import get_conn

conn = get_conn()
old = conn.execute("SELECT id FROM stations WHERE short_name='hctest'").fetchone()
conn.close()
if old:
    api("DELETE", "/api/stations/%d" % old["id"], TOKEN)
conn = get_conn()
cur = conn.execute(
    "INSERT INTO stations (name, short_name, description, timezone,"
    " is_enabled, autodj_manual) VALUES ('HoraCertaTeste', 'hctest', '',"
    " 'America/Sao_Paulo', 0, 0)")
STATION_ID = cur.lastrowid
conn.commit()
conn.close()
check("estação de teste criada", STATION_ID > 0, str(STATION_ID))

# --- status antes do setup ---
st, hc = api("GET", "/api/stations/%d/hora-certa/status" % STATION_ID, TOKEN)
check("status sem playlist", st == 200 and hc.get("has_playlist") is False, str(hc))

# --- setup ---
st, pl = api("POST", "/api/stations/%d/hora-certa/setup" % STATION_ID, TOKEN)
check("setup cria playlist", st == 200 and pl.get("name") == "Hora Certa",
      str(pl)[:200])
check("setup: once_per_hour minuto 0",
      pl.get("type") == "once_per_hour" and (pl.get("play_per_hour_minute") or 0) == 0,
      str(pl.get("type")) + "/" + str(pl.get("play_per_hour_minute")))
check("setup: flag is_time_announcement",
      pl.get("is_time_announcement") == 1, str(pl.get("is_time_announcement")))
PLAYLIST_ID = pl["id"]
st, pl2 = api("POST", "/api/stations/%d/hora-certa/setup" % STATION_ID, TOKEN)
check("setup idempotente (mesma playlist)",
      st == 200 and pl2.get("id") == PLAYLIST_ID, str(pl2.get("id")))

# --- voz padrão ---
t0 = time.time()
st, voice = api("POST", "/api/stations/%d/hora-certa/voice" % STATION_ID, TOKEN)
dt = time.time() - t0
check("voz: 66 partes criadas",
      st == 200 and len(voice.get("created") or []) == 66,
      "status=%s criadas=%s falhas=%s (%.1fs)" % (
          st, len(voice.get("created") or []), voice.get("failed"), dt))
check("voz: nenhuma falha", st == 200 and not voice.get("failed"),
      str(voice.get("failed"))[:200])
st, voice2 = api("POST", "/api/stations/%d/hora-certa/voice" % STATION_ID, TOKEN)
check("voz de novo: nada a criar, 66 já existiam",
      st == 200 and len(voice2.get("created") or []) == 0
      and len(voice2.get("skipped") or []) == 66,
      str(voice2)[:200])

# --- status depois da voz ---
st, hc = api("GET", "/api/stations/%d/hora-certa/status" % STATION_ID, TOKEN)
check("status: 66/66 partes", st == 200 and hc.get("parts_found") == 66
      and not hc.get("missing"), str(hc))

# --- composição (direto, com hora fixa) ---
from hora_certa import compose_hora_certa

TZ = ZoneInfo("America/Sao_Paulo")


def at(hour, minute):
    return datetime(2026, 12, 8, hour, minute, tzinfo=TZ)


song = compose_hora_certa(STATION_ID, at(14, 30))
check("compõe 14:30",
      song and song.get("title") == "Hora certa"
      and song.get("artist") == "Agora são 14 horas e 30 minutos",
      str((song or {}).get("artist")))
check("compõe 14:30: arquivo existe e tem duração",
      bool(song) and Path(song["path"]).exists()
      and float(song.get("duration") or 0) > 2,
      str(song.get("duration") if song else None))
song = compose_hora_certa(STATION_ID, at(1, 0))
check("compõe 01:00 (hora, sem minutos)",
      song and song.get("artist") == "Agora são 1 hora",
      str((song or {}).get("artist")))
song = compose_hora_certa(STATION_ID, at(14, 1))
check("compõe 14:01 (minuto)",
      song and song.get("artist") == "Agora são 14 horas e 1 minuto",
      str((song or {}).get("artist")))
song = compose_hora_certa(STATION_ID, at(14, 0))
check("compõe 14:00 (sem minutos)",
      song and song.get("artist") == "Agora são 14 horas",
      str((song or {}).get("artist")))

# --- parte faltando: tira o "14" da playlist ---
conn = get_conn()
row = conn.execute(
    "SELECT m.id FROM media m JOIN playlist_media pm ON pm.media_id = m.id"
    " WHERE pm.playlist_id=? AND m.title='14'", (PLAYLIST_ID,)).fetchone()
conn.execute("DELETE FROM playlist_media WHERE playlist_id=? AND media_id=?",
             (PLAYLIST_ID, row["id"]))
conn.commit()
conn.close()
song = compose_hora_certa(STATION_ID, at(14, 30))
check("sem a parte 14, não anuncia (não trava)",
      song is None, str(song))
conn = get_conn()
conn.execute(
    "INSERT INTO playlist_media (playlist_id, media_id, position)"
    " VALUES (?,?, (SELECT COALESCE(MAX(position), -1) + 1 FROM"
    " playlist_media WHERE playlist_id=?))",
    (PLAYLIST_ID, row["id"], PLAYLIST_ID))
conn.commit()
conn.close()

# --- uma vez por hora: já tocou nesta hora, não anuncia de novo ---
# played_at em UTC da mesma hora do "agora" fixo do teste (14:45 -03
# = 17:45 UTC); datetime('now') seria a hora real e não casaria.
conn = get_conn()
conn.execute(
    "INSERT INTO play_history (station_id, media_id, playlist_id,"
    " played_at, title, artist) VALUES (?,?,?, '2026-12-08 17:30:00',"
    " 'Hora certa', 'Agora são 14 horas e 30 minutos')",
    (STATION_ID, 0, PLAYLIST_ID))
conn.commit()
conn.close()
song = compose_hora_certa(STATION_ID, at(14, 45))
check("já tocou nesta hora: não repete",
      song is None, str(song))
conn = get_conn()
conn.execute("DELETE FROM play_history WHERE playlist_id=?", (PLAYLIST_ID,))
conn.commit()
conn.close()
song = compose_hora_certa(STATION_ID, at(14, 45))
check("histórico limpo: anuncia de novo",
      song and song.get("artist") == "Agora são 14 horas e 45 minutos",
      str((song or {}).get("artist")))

# --- modo manual: não anuncia ---
conn = get_conn()
conn.execute("UPDATE stations SET autodj_manual=1 WHERE id=?", (STATION_ID,))
conn.commit()
conn.close()
song = compose_hora_certa(STATION_ID, at(14, 45))
check("modo manual: não anuncia", song is None, str(song))
conn = get_conn()
conn.execute("UPDATE stations SET autodj_manual=0 WHERE id=?", (STATION_ID,))
conn.commit()
conn.close()

# --- flag na API de playlists ---
st, _ = api("PUT", "/api/playlists/%d" % PLAYLIST_ID, TOKEN,
            {"is_time_announcement": 0})
st, rows = api("GET", "/api/stations/%d/playlists" % STATION_ID, TOKEN)
flagged = [r for r in rows if r["id"] == PLAYLIST_ID]
check("PUT zera a flag", st == 200 and flagged
      and flagged[0].get("is_time_announcement") == 0, str(flagged))
st, _ = api("PUT", "/api/playlists/%d" % PLAYLIST_ID, TOKEN,
            {"is_time_announcement": 1})
st, rows = api("GET", "/api/stations/%d/playlists" % STATION_ID, TOKEN)
flagged = [r for r in rows if r["id"] == PLAYLIST_ID]
check("PUT volta a flag", st == 200 and flagged
      and flagged[0].get("is_time_announcement") == 1, str(flagged))

# --- toca de verdade no AutoDJ ---
st, _ = api("PUT", "/api/playlists/%d" % PLAYLIST_ID, TOKEN,
            {"type": "once_per_x_minutes", "trigger_value": 1})
check("playlist vira 1x a cada 1 minuto p/ o teste ao vivo",
      st == 200, str(st))
st, _ = api("POST", "/api/stations/%d/start" % STATION_ID, TOKEN)
check("estação ligada (broadcaster)", st == 200, str(st))
found = None
for _ in range(18):
    time.sleep(5)
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM play_history WHERE station_id=? AND title='Hora certa'"
        " ORDER BY id DESC LIMIT 1", (STATION_ID,)).fetchone()
    conn.close()
    if row:
        found = dict(row)
        break
check("anúncio tocou no AutoDJ (histórico)",
      bool(found), "nada em play_history após 90s")
if found:
    check("histórico com a playlist certa",
          found.get("playlist_id") == PLAYLIST_ID, str(found.get("playlist_id")))

# --- limpeza ---
st, _ = api("DELETE", "/api/stations/%d" % STATION_ID, TOKEN)
check("estação de teste apagada", st == 200, str(st))

print("\n================ RESUMO HORA CERTA ================")
print("Total: %d | OK: %d | Falhas: %d" % (ok + fail, ok, fail))
if FAILURES:
    print("Falhas:", ", ".join(FAILURES))
sys.exit(1 if fail else 0)
