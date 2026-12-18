import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Agenda da estação (Visão geral + abas "Visualizar agendamento").

Antes: /profile devolvia "schedule": [] fixo, /streamers/schedule nem
existia e /playlists/schedule devolvia uma DataTable — as três visões
ficavam vazias, qualquer que fosse a agenda criada.

Uso: .venv/bin/python scripts/test_schedule_views.py (servidor no ar)
Cria uma lista e um DJ de teste com agenda e apaga os dois no fim.
"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, "app")
from schedule import _iter_windows  # noqa: E402

BASE = "http://localhost:8000"
TZ = ZoneInfo("America/Sao_Paulo")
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


def _dt(h, m, day):
    return datetime.combine(day, datetime.min.time().replace(hour=h, minute=m),
                            tzinfo=TZ)


def _item(start, end, dows=None, sd=None, ed=None, loop_once=False):
    return {"start": start, "end": end, "dows": set(dows or []),
            "start_date": sd, "end_date": ed, "loop_once": loop_once}


# ---------- Parte A: expansão de janelas (sem servidor) ----------
WED = datetime(2026, 12, 9, tzinfo=TZ).date()  # quarta-feira
MON = datetime(2026, 12, 14, tzinfo=TZ).date()  # segunda seguinte
w = _iter_windows(_item((10, 0), (12, 0), {1, 2, 3, 4, 5}),
                  _dt(9, 0, WED), _dt(13, 0, WED + timedelta(days=1)))
check("janela seg-sex 10-12 gera qua e qui",
      len(w) == 2 and w[0][0] == _dt(10, 0, WED)
      and w[1][0] == _dt(10, 0, WED + timedelta(days=1)), w)
w = _iter_windows(_item((22, 0), (2, 0)),
                  _dt(20, 0, WED), _dt(10, 0, WED + timedelta(days=1)))
check("janela 22-02 vira a noite (qua 22h -> qui 02h)",
      len(w) == 1 and w[0] == (_dt(22, 0, WED), _dt(2, 0, WED + timedelta(days=1))), w)
w = _iter_windows(_item((10, 0), (11, 0), {1}),
                  _dt(9, 0, WED), _dt(9, 0, WED + timedelta(days=6)))
check("só segundas: uma janela na segunda seguinte",
      len(w) == 1 and w[0][0] == _dt(10, 0, MON), w)
w = _iter_windows(_item((10, 0), (11, 0), loop_once=True),
                  _dt(9, 0, WED), _dt(9, 0, WED + timedelta(days=3)))
check("loop_once: só a primeira ocorrência",
      len(w) == 1 and w[0][0] == _dt(10, 0, WED), w)
w = _iter_windows(_item((10, 0), (11, 0), sd=WED + timedelta(days=1)),
                  _dt(9, 0, WED), _dt(9, 0, WED + timedelta(days=3)))
check("start_date: nada antes de amanhã",
      len(w) == 2 and w[0][0] == _dt(10, 0, WED + timedelta(days=1)), w)
w = _iter_windows(_item((10, 0), (11, 0), ed=WED),
                  _dt(9, 0, WED), _dt(9, 0, WED + timedelta(days=3)))
check("end_date: nada depois de hoje",
      len(w) == 1 and w[0][0] == _dt(10, 0, WED), w)

# ---------- Parte B: endpoints (servidor) ----------
data = json.dumps({"email": "admin@localhost",
                   "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
r = urllib.request.Request(
    BASE + "/api/login", data=data,
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(r, timeout=20) as resp:
    token = json.loads(resp.read())["token"]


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


now = datetime.now(TZ)
today_vue_day = now.isoweekday()  # 1=seg..7=dom
pl_start = (now + timedelta(hours=2)).replace(second=0, microsecond=0)
pl_end = pl_start + timedelta(hours=2)
dj_start = (now + timedelta(hours=3)).replace(second=0, microsecond=0)
dj_end = dj_start + timedelta(hours=2)


def hhmm(dt):
    return dt.hour * 100 + dt.minute


pl_id = dj_id = None
try:
    st, pl = req("POST", "/api/station/1/playlists", {
        "name": "AgendaTeste", "source": "songs", "order": "random",
        "type": "default", "is_enabled": True,
        "schedule_items": [{"start_time": hhmm(pl_start),
                            "end_time": hhmm(pl_end),
                            "days": [today_vue_day]}]})
    pl_id = pl.get("id")
    check("cria lista agendada", st == 200 and pl_id, (st, pl))

    st, dj = req("POST", "/api/station/1/streamers", {
        "streamer_username": "djagenda", "display_name": "DJ Agenda",
        "password": "djagenda123", "is_active": True,
        "schedule_items": [{"start_time": hhmm(dj_start),
                            "end_time": hhmm(dj_end),
                            "days": [today_vue_day]}]})
    dj_id = dj.get("id")
    check("cria DJ agendado", st == 200 and dj_id, (st, dj))

    st, prof = req("GET", "/api/station/1/profile")
    sched = prof.get("schedule") or []
    pl_ev = [e for e in sched if e.get("type") == "playlist"
             and e.get("name") == "AgendaTeste"]
    dj_ev = [e for e in sched if e.get("type") == "streamer"
             and e.get("name") == "DJ Agenda"]
    check("Visão geral: lista agendada aparece",
          st == 200 and len(pl_ev) == 1
          and pl_ev[0]["start_timestamp"] == int(pl_start.timestamp())
          and pl_ev[0]["end_timestamp"] == int(pl_end.timestamp())
          and pl_ev[0]["is_now"] is False
          and pl_ev[0]["description"] == "Playlist: AgendaTeste",
          (st, sched))
    check("Visão geral: DJ agendado aparece",
          len(dj_ev) == 1
          and dj_ev[0]["start_timestamp"] == int(dj_start.timestamp())
          and dj_ev[0]["description"] == "Streamer: DJ Agenda", sched)
    check("Visão geral: ordenada por início",
          [e["start_timestamp"] for e in sched]
          == sorted(e["start_timestamp"] for e in sched), sched)

    q = ("?start=" + urllib.parse.quote(now.replace(hour=0, minute=0).isoformat())
         + "&end=" + urllib.parse.quote(
             (now + timedelta(days=2)).replace(hour=0, minute=0).isoformat()))
    st, evs = req("GET", "/api/station/1/playlists/schedule" + q)
    pl_cal = [e for e in evs if isinstance(e, dict)
              and e.get("type") == "playlist"
              and e.get("title") == "AgendaTeste"]
    check("calendário das listas: evento da lista agendada",
          st == 200 and isinstance(evs, list) and len(pl_cal) == 1
          and pl_cal[0]["start"] == pl_start.isoformat()
          and pl_cal[0]["end"] == pl_end.isoformat()
          and pl_cal[0]["edit_url"] == f"/api/station/1/playlist/{pl_id}",
          (st, evs))

    st, evs = req("GET", "/api/station/1/streamers/schedule" + q)
    dj_cal = [e for e in evs if isinstance(e, dict)
              and e.get("type") == "streamer"
              and e.get("title") == "DJ Agenda"]
    check("calendário dos DJs: evento do DJ agendado",
          st == 200 and isinstance(evs, list) and len(dj_cal) == 1
          and dj_cal[0]["start"] == dj_start.isoformat()
          and dj_cal[0]["streamer_username"] == "djagenda"
          and dj_cal[0]["edit_url"] == f"/api/station/1/streamer/{dj_id}",
          (st, evs))
finally:
    if pl_id:
        req("DELETE", f"/api/station/1/playlist/{pl_id}")
    if dj_id:
        req("DELETE", f"/api/station/1/streamer/{dj_id}")
    st, prof = req("GET", "/api/station/1/profile")
    check("limpeza: teste removido da agenda",
          not [e for e in (prof.get("schedule") or [])
               if e.get("name") in ("AgendaTeste", "DJ Agenda")], prof)

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
