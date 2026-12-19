import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Bloco sequencial (merge/loop_once) e anti-varredura do AutoDJ.

Cobre: bloco de intervalo começa pelo início em cada janela (não
rotacionado), toca inteiro na ordem sem vinheta intercalada, a fila
nasce com o bloco na ordem, backend_options "merge" em texto puro
vale, caminho de mídia de outra máquina resolve pelo nome,
interrupt de duas playlists não ping-ponga varrendo a programação
e peça que falhou sai da rotação.

Uso: numa cópia limpa (sem data/ de produção):
  python3 -c "import sys;sys.path.insert(0,'app');import database;database.init_db()"
  .venv/bin/python scripts/test_bloco_sequencial.py
Recusa rodar se já houver estação no banco.
"""
import os
os.chdir(ROOT)
import sys
sys.path.insert(0, str(ROOT / "app"))
import database  # noqa: F401
from database import get_conn
from timeutil import now_local
import subprocess, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import autodj

ok = fail = 0
def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1; print("OK   -", name)
    else:
        fail += 1; print("FALHOU -", name, "|", detail)

# mídia real
media_dir = Path("data/stations/teste/media"); media_dir.mkdir(parents=True, exist_ok=True)
def make_mp3(name, freq=440, dur=3):
    p = media_dir / name
    subprocess.run(["ffmpeg","-y","-v","error","-f","lavfi","-i",
                    f"sine=frequency={freq}:duration={dur}", str(p)], check=True)
    return p


_c = get_conn()
if _c.execute("SELECT COUNT(*) c FROM stations").fetchone()["c"]:
    print("Banco já tem estação: rode numa cópia limpa, sem data/ de produção.")
    sys.exit(2)
_c.close()
conn = get_conn()
conn.execute("INSERT INTO stations (id,name,short_name,timezone,autodj_queue_size,is_enabled) VALUES (1,'Teste','teste','America/Fortaleza',5,1)")
def media(title, fname, freq=440, stored=None):
    make_mp3(fname, freq)
    cur = conn.execute("INSERT INTO media (station_id,path,filename,title,artist,duration) VALUES (1,?,?,?,?,3)",
                       (stored or str((media_dir/fname).resolve()), fname, title, "Artista"))
    return cur.lastrowid
def playlist(name, ptype="default", order="random", backend="{}", trigger=0, weight=3):
    cur = conn.execute("INSERT INTO playlists (station_id,name,type,weight,trigger_value,play_order,backend_options,avoid_duplicates) VALUES (1,?,?,?,?,?,?,0)",
                       (name, ptype, weight, trigger, order, backend))
    return cur.lastrowid
def add(pid, mid, pos):
    conn.execute("INSERT INTO playlist_media (playlist_id,media_id,position) VALUES (?,?,?)", (pid, mid, pos))

music = playlist("Playlist Musical", weight=10)
mids = [media(f"Musica {i}", f"mus{i}.mp3", 400+i*40) for i in range(3)]
for i, m in enumerate(mids): add(music, m, i)
jingle = playlist("Vinhetas", "once_per_x_songs", trigger=1)
jid = media("Vinheta", "vinheta.mp3", 880); add(jingle, jid, 0)

# bloco intervalo: merge texto puro + loop_once, janela ativa agora
block = playlist("Intervalo", "scheduled", "sequential", backend="merge", weight=1)
# voltamos com caminho de OUTRA máquina (migração): arquivo existe aqui pelo nome
bids = [media("Voltamos", "voltamos.mp3", 520, stored="/outra/maquina/media/voltamos.mp3"),
        media("Chamada", "chamada.mp3", 560),
        media("Estamos de volta", "estamos.mp3", 600)]
for i, m in enumerate(bids): add(block, m, i)
now = now_local(1)
start = (now - timedelta(minutes=10)).strftime("%H:%M")
end = (now + timedelta(minutes=50)).strftime("%H:%M")
conn.execute("INSERT INTO schedule (playlist_id,station_id,start_time,end_time,days,loop_once) VALUES (?,1,?,?,'1,2,3,4,5,6,7',1)",
             (block, start, end))
# bloco anterior parou no meio: última peça tocada foi a Chamada, 2h atrás
past = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
conn.execute("INSERT INTO play_history (station_id,media_id,playlist_id,title,played_at) VALUES (1,?,?,?,?)",
             (bids[1], block, "Chamada", past))
conn.commit(); conn.close()

check("backend_options texto puro merge", autodj._backend_options("merge") == {"merge": 1})

song = autodj.pick_next_song(1, consume=False, ignore_queue=True)
check("bloco começa pelo voltamos (não rotacionado, sem vinheta)",
      song and song["title"] == "Voltamos", song and song["title"])
check("caminho de outra máquina resolvido pelo nome",
      song and Path(song["path"]).exists(), song and song["path"])

# toca o bloco inteiro na ordem
titles = []
for _ in range(3):
    s = autodj.pick_next_song(1, consume=True, ignore_queue=True)
    titles.append(s["title"] if s else None)
    c = get_conn()
    c.execute("INSERT INTO play_history (station_id,media_id,playlist_id,title) VALUES (1,?,?,?)",
              (s["id"], s["playlist_id"], s["title"]))
    c.commit(); c.close()
check("bloco inteiro na ordem", titles == ["Voltamos", "Chamada", "Estamos de volta"], titles)

s = autodj.pick_next_song(1, consume=False, ignore_queue=True)
check("depois do bloco volta a rotação/vinheta",
      s and s["playlist_id"] != block, s and (s["title"], s["playlist_id"]))

# ensure_queue: fila nasce com o bloco na ordem, sem vinheta dentro
c = get_conn()
c.execute("DELETE FROM play_history WHERE played_at >= datetime('now','-1 hour')")
c.execute("DELETE FROM station_queue")
# fila velha com música + vinheta antes do bloco
for pos, (mid, pid) in enumerate([(mids[0], music), (jid, jingle)]):
    c.execute("INSERT INTO station_queue (station_id,media_id,playlist_id,position,duration) VALUES (1,?,?,?,3)",
              (mid, pid, pos))
c.commit(); c.close()
autodj._SCHEDULE_STARTED.clear()
autodj.ensure_queue(1)
c = get_conn()
q = [(r["title"], r["playlist_id"]) for r in c.execute(
    "SELECT m.title, q.playlist_id FROM station_queue q JOIN media m ON m.id=q.media_id "
    "WHERE q.is_played=0 ORDER BY q.position, q.id")]
c.close()
check("fila começa com o bloco na ordem, sem vinheta/música dentro",
      [x[0] for x in q[:3]] == ["Voltamos", "Chamada", "Estamos de volta"], q)

# interrupt ping-pong: duas playlists interrupt ativas
conn = get_conn(); c = conn
for name in ("Interrupt A", "Interrupt B"):
    pid = playlist(name, "scheduled", "random", backend='["interrupt"]')
    mid = media(name, name.replace(" ", "_") + ".mp3", 700)
    add(pid, mid, 0)
    c.execute("INSERT INTO schedule (playlist_id,station_id,start_time,end_time,days) VALUES (?,1,?,?,'1,2,3,4,5,6,7')",
              (pid, start, end))
c.commit(); c.close()
autodj._LAST_INTERRUPT.clear(); autodj._INTERRUPT_CACHE.clear()
results = []
for i in range(8):
    autodj._INTERRUPT_CACHE.clear()
    results.append(autodj._interrupt_due(1, music, now_local(1)))
check("interrupt não ping-ponga (máx. 1 por playlist/janela)",
      sum(1 for r in results if r) <= 2, results)

# mídia falha sai da rotação
autodj._mark_failed(1, bids[0])
c = get_conn(); c.execute("DELETE FROM play_history WHERE played_at >= datetime('now','-1 hour')")
c.execute("DELETE FROM station_queue"); c.commit(); c.close()
s = autodj.pick_next_song(1, consume=False, ignore_queue=True)
check("peça falha pulada, bloco segue na próxima",
      s and s["title"] == "Chamada", s and s["title"])

# reset_queue só no restart: janela ativa não limpa fila nem interrompe
conn = get_conn()
rq = playlist("ResetQ", "scheduled", "sequential", backend="{}")
rqid = media("ResetQ peca", "resetq.mp3", 760); add(rq, rqid, 0)
conn.execute("INSERT INTO schedule (playlist_id,station_id,start_time,end_time,days,reset_queue) VALUES (?,1,?,?,'1,2,3,4,5,6,7',1)",
             (rq, start, end))
conn.execute("DELETE FROM schedule WHERE playlist_id IN (SELECT id FROM playlists WHERE name LIKE 'Interrupt %')")
conn.execute("DELETE FROM station_queue")
conn.execute("INSERT INTO station_queue (station_id,media_id,playlist_id,position,duration) VALUES (1,?,?,0,3)",
             (mids[0], music))
conn.commit(); conn.close()
autodj._SCHEDULE_STARTED.clear(); autodj._LAST_INTERRUPT.clear()
autodj._INTERRUPT_CACHE.clear()
check("reset_queue não interrompe na janela",
      autodj._interrupt_due(1, music, now_local(1)) is False)
autodj.pick_next_song(1, consume=False, ignore_queue=True)
c = get_conn()
q = c.execute("SELECT COUNT(*) c FROM station_queue WHERE is_played=0").fetchone()["c"]
c.close()
check("reset_queue não limpa a fila na janela", q >= 1, q)
removed = autodj.apply_restart_queue_policy(1)
c = get_conn()
q = c.execute("SELECT COUNT(*) c FROM station_queue WHERE is_played=0 AND playlist_id=?",
              (rq,)).fetchone()["c"]
c.close()
check("restart aplica a política de fila", isinstance(removed, int), removed)

print(f"\n{ok}/{ok+fail} passaram")
sys.exit(1 if fail else 0)
