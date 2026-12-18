"""Agenda da estação: listas de reprodução e DJs.

O painel oficial tem três visões da mesma agenda:
- Visão geral (tela inicial): próximos itens, de agora até o fim de
  amanhã, no formato ApiStationSchedule ({type: playlist|streamer}).
- Aba "Visualizar agendamento" das Listas: eventos do FullCalendar com
  as agendas das listas (GET /playlists/schedule?start=&end=).
- Aba "Visualizar agendamento" dos DJs: eventos do FullCalendar com as
  agendas dos DJs (GET /streamers/schedule?start=&end=).

Fontes (igual ao AzuraCast oficial): só listas (ativadas, não-jingle)
e DJs (ativos). Relés remotos NÃO têm agenda no AzuraCast oficial —
nem no formulário nem no banco — então não aparecem aqui.

Formato guardado: start_time/end_time 'HH:MM'; dias da lista em ISO
1=seg..7=dom (CSV em schedule.days; legado 0=dom e convertido na
leitura e migrado no banco); DJ: uma linha por dia em
streamer_schedule.day_of_week no formato das rotas 0=dom..6=sab
(7 tambem aceito), convertido para ISO aqui; start_date/end_date
opcionais; loop_once (toca a fila uma vez por janela).
"""
from datetime import date, datetime, time, timedelta, timezone

from database import get_conn
from timeutil import now_local, station_tz


# ---------- Leitura do banco ----------

def _parse_hhmm(text):
    """'10:00' / '10:00:00' / 1000 -> (hora, minuto) ou None."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        v = int(text)
        return (v // 100, v % 100) if 0 <= v // 100 <= 23 else None
    s = str(text).strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    if 0 <= h <= 23 and 0 <= m <= 59:
        return (h, m)
    return None


def _parse_date(text):
    if not text:
        return None
    try:
        return date.fromisoformat(str(text).strip()[:10])
    except ValueError:
        return None


def _iso_dow(d):
    """Dia gravado -> ISO (1=seg..7=dom) ou None.

    0 e o domingo do formato antigo do painel (0=dom,1=seg..6=sab):
    vira 7. 1..6 ja sao iguais nos dois formatos e 7 (domingo ISO,
    formato oficial) NUNCA pode ser descartado — era o bug: agenda de
    domingo sumia da visao/calendario.
    """
    try:
        d = int(d)
    except (TypeError, ValueError):
        return None
    if d == 0:
        return 7
    return d if 1 <= d <= 7 else None


def _dows_from_csv(text):
    """'1,2,7' -> {1,2,7} (ISO 1=seg..7=dom). Vazio = todos os dias."""
    out = set()
    for part in str(text or "").split(","):
        part = part.strip()
        if part == "":
            continue
        d = _iso_dow(part)
        if d is not None:
            out.add(d)
    return out


def _load_playlist_items(conn, station_id):
    """[(linha da lista, item)] — só listas ativadas, não-jingle, com
    agenda. item = {id, start, end, dows, start_date, end_date, loop_once}
    com start/end como (hora, minuto)."""
    out = []
    rows = conn.execute(
        "SELECT p.*, s.id AS sched_id, s.start_time, s.end_time, s.days,"
        " s.start_date, s.end_date, s.loop_once"
        " FROM schedule s JOIN playlists p ON p.id=s.playlist_id"
        " WHERE p.station_id=? AND p.is_enabled=1 AND p.is_jingle=0"
        " ORDER BY p.name, s.id",
        (station_id,)).fetchall()
    for r in rows:
        d = dict(r)
        start = _parse_hhmm(d.get("start_time"))
        end = _parse_hhmm(d.get("end_time"))
        if start is None or end is None:
            continue
        out.append((d, {
            "id": d["sched_id"], "start": start, "end": end,
            "dows": _dows_from_csv(d.get("days")),
            "start_date": _parse_date(d.get("start_date")),
            "end_date": _parse_date(d.get("end_date")),
            "loop_once": bool(d.get("loop_once")),
        }))
    return out


def _load_streamer_items(conn, station_id):
    """[(linha do DJ, item)] — só DJs ativos. As linhas por dia são
    agrupadas por janela (mesmo horário e mesmas datas)."""
    out = []
    rows = conn.execute(
        "SELECT st.*, ss.id AS sched_id, ss.day_of_week, ss.start_time,"
        " ss.end_time, ss.start_date, ss.end_date"
        " FROM streamer_schedule ss JOIN streamers st"
        " ON st.id=ss.streamer_id"
        " WHERE st.station_id=? AND st.is_enabled=1"
        " ORDER BY st.display_name, ss.start_time, ss.id",
        (station_id,)).fetchall()
    groups = {}
    for r in rows:
        d = dict(r)
        start = _parse_hhmm(d.get("start_time"))
        end = _parse_hhmm(d.get("end_time"))
        if start is None or end is None:
            continue
        key = (d["id"], start, end, d.get("start_date"), d.get("end_date"))
        g = groups.get(key)
        if g is None:
            g = {"row": d, "item": {
                "id": d["sched_id"], "start": start, "end": end,
                "dows": set(),
                "start_date": _parse_date(d.get("start_date")),
                "end_date": _parse_date(d.get("end_date")),
                "loop_once": False,
            }}
            groups[key] = g
        # DJ gravado 0=dom..6=sab (rotas) ou 7=dom (ISO): normaliza.
        dow = _iso_dow(d.get("day_of_week"))
        if dow is not None:
            g["item"]["dows"].add(dow)
        g["item"]["id"] = min(g["item"]["id"], d["sched_id"])
    for g in groups.values():
        out.append((g["row"], g["item"]))
    return out


# ---------- Expansão de ocorrências ----------

def _iter_windows(item, range_start, range_end):
    """Janelas (início, fim) do item dentro de [range_start, range_end]
    (datetimes aware no fuso da estação). Fim < início = vira a noite;
    fim == início = janela de 15 minutos (oficial). Dias vazios =
    todos os dias; loop_once não muda a janela (é o motor que para
    depois de tocar a fila uma vez dentro dela)."""
    start_hm, end_hm = item["start"], item["end"]
    dows = item["dows"]
    sd, ed = item["start_date"], item["end_date"]
    windows = []
    day = range_start.date() - timedelta(days=1)
    last = range_end.date() + timedelta(days=1)
    while day <= last:
        dow = day.isoweekday()  # ISO: 1=seg .. 7=dom
        if not dows or dow in dows:
            start_dt = datetime.combine(day, time(*start_hm),
                                        tzinfo=range_start.tzinfo)
            end_dt = datetime.combine(day, time(*end_hm),
                                      tzinfo=range_start.tzinfo)
            if end_dt == start_dt:
                end_dt += timedelta(minutes=15)
            elif end_dt < start_dt:
                end_dt += timedelta(days=1)
            if sd is not None and end_dt.date() < sd:
                pass
            elif ed is not None and start_dt.date() > ed:
                pass
            elif start_dt < range_end and end_dt > range_start:
                windows.append((start_dt, end_dt))
        day += timedelta(days=1)
    windows.sort()
    return windows


def _iso(dt):
    return dt.isoformat()


# ---------- Visão geral: próximos itens ----------

def upcoming_schedule(station_id, now=None):
    """Próximos itens da agenda, de agora até o fim de amanhã (fuso da
    estação), no formato ApiStationSchedule. Igual ao AzuraCast oficial
    (StationScheduleRepository::getUpcomingSchedule)."""
    tz = station_tz(station_id)
    now = now or now_local(station_id)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    range_start = now
    range_end = datetime.combine(now.date() + timedelta(days=1),
                                 time(23, 59, 59), tzinfo=tz)
    conn = get_conn()
    events = []
    for row, item in _load_playlist_items(conn, station_id):
        for start_dt, end_dt in _iter_windows(item, range_start, range_end):
            name = row.get("name") or ""
            events.append({
                "id": item["id"], "type": "playlist",
                "name": name, "title": name,
                "description": f"Playlist: {name}",
                "start_timestamp": int(start_dt.timestamp()),
                "start": _iso(start_dt),
                "end_timestamp": int(end_dt.timestamp()),
                "end": _iso(end_dt),
                "is_now": start_dt <= now < end_dt,
            })
    for row, item in _load_streamer_items(conn, station_id):
        for start_dt, end_dt in _iter_windows(item, range_start, range_end):
            name = row.get("display_name") or row.get("username") or ""
            events.append({
                "id": item["id"], "type": "streamer",
                "name": name, "title": name,
                "description": f"Streamer: {name}",
                "start_timestamp": int(start_dt.timestamp()),
                "start": _iso(start_dt),
                "end_timestamp": int(end_dt.timestamp()),
                "end": _iso(end_dt),
                "is_now": start_dt <= now < end_dt,
            })
    conn.close()
    events.sort(key=lambda e: e["start_timestamp"])
    return events


# ---------- Calendário (FullCalendar) ----------

def _parse_range_param(value, tz, default):
    if not value:
        return default
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return default
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def calendar_events(station_id, kind, start_param=None, end_param=None):
    """Eventos do FullCalendar para a aba de agenda (kind 'playlist' ou
    'streamer'). O FullCalendar manda ?start= &end= (ISO); sem eles,
    mostra a semana atual. Devolve (eventos, row_por_id) — o chamador
    completa os campos próprios de cada tipo."""
    tz = station_tz(station_id)
    now = now_local(station_id)
    range_start = _parse_range_param(
        start_param, tz, now - timedelta(days=1))
    range_end = _parse_range_param(
        end_param, tz, now + timedelta(days=8))
    conn = get_conn()
    if kind == "playlist":
        loaded = _load_playlist_items(conn, station_id)
    else:
        loaded = _load_streamer_items(conn, station_id)
    out = []
    for row, item in loaded:
        for start_dt, end_dt in _iter_windows(item, range_start, range_end):
            out.append((row, item, start_dt, end_dt))
    conn.close()
    out.sort(key=lambda w: w[2])
    return out
