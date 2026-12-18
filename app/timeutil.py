"""Fuso horário por estação (Troço Rádios).

Regra de ouro: o banco grava TUDO em UTC (o `datetime('now')` do SQLite é
UTC e os dados antigos já são UTC — nada é migrado nem convertido no
banco). A conversão acontece só em dois pontos:

(a) lógica de "parede de relógio" (agendamentos de playlist, agenda de
    DJ, bloqueio de pedidos): usa "agora no fuso da estação";
(b) exibição: o frontend interpreta o timestamp como UTC e formata no
    fuso da estação (ver `fmtDateTime` em `frontend/js/app.js`).

Sem fuso válido configurado, cai para America/Sao_Paulo.
"""
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, available_timezones

DEFAULT_TZ = "America/Sao_Paulo"

_TZ_CACHE = {}  # station_id -> (timestamp, tz_name)
_TZ_TTL = 60.0


def official_timezones() -> list:
    """Lista de fusos igual à do AzuraCast oficial (PHP
    DateTimeZone::listIdentifiers): só os fusos IANA canônicos +
    Etc/* + UTC, sem duplicados/apelidos antigos nem nomes internos
    (posix/, right/, Factory, localtime, Brazil/*, US/*...)."""
    names = set()
    try:
        with open("/usr/share/zoneinfo/tzdata.zi",
                  encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "Z":
                    names.add(parts[1])
                elif len(parts) >= 3 and parts[0] == "L":
                    # Links Etc/* e UTC fazem parte da lista oficial.
                    if parts[2].startswith("Etc/") or parts[2] == "UTC":
                        names.add(parts[2])
    except OSError:
        names = set()
    if not names:
        skip_prefixes = ("posix/", "right/", "Brazil/", "Canada/",
                         "Chile/", "Mexico/", "US/", "Australia/")
        names = {n for n in available_timezones()
                 if not n.startswith(skip_prefixes)
                 and n not in ("Factory", "localtime")}
    names.discard("Factory")
    names.add("UTC")
    return sorted(names)


def official_timezone_options() -> dict:
    """Opções de fuso no formato do AzuraCast oficial: rótulo com o
    deslocamento UTC na frente — "(UTC-03:00) America/Sao_Paulo",
    "(UTC+01:00) Europe/Berlin" — ordenado pelo deslocamento."""
    from datetime import datetime, timezone as _tz
    now = datetime.now(_tz.utc)
    rows = []
    for name in official_timezones():
        try:
            offset = now.astimezone(ZoneInfo(name)).utcoffset()
            seconds = int(offset.total_seconds()) if offset else 0
        except Exception:
            seconds = 0
        sign = "+" if seconds >= 0 else "-"
        hours, minutes = divmod(abs(seconds) // 60, 60)
        label = f"(UTC{sign}{hours:02d}:{minutes:02d}) {name}"
        rows.append((seconds, name, label))
    rows.sort()
    return {name: label for _, name, label in rows}


def valid_timezone(name) -> bool:
    """True se o nome é um fuso IANA válido (ex.: America/Sao_Paulo)."""
    if not name or not isinstance(name, str):
        return False
    try:
        return name in available_timezones()
    except Exception:
        try:
            ZoneInfo(name)
            return True
        except Exception:
            return False


def station_tz_name(station_id: int) -> str:
    """Fuso configurado na estação (stations.timezone), com fallback."""
    now = time.time()
    hit = _TZ_CACHE.get(station_id)
    if hit and now - hit[0] < _TZ_TTL:
        return hit[1]
    name = DEFAULT_TZ
    try:
        from database import get_conn
        conn = get_conn()
        row = conn.execute(
            "SELECT timezone FROM stations WHERE id=?", (station_id,)
        ).fetchone()
        conn.close()
        if row and row["timezone"] and valid_timezone(row["timezone"]):
            name = row["timezone"]
    except Exception:
        pass
    _TZ_CACHE[station_id] = (now, name)
    return name


def station_tz(station_id: int) -> ZoneInfo:
    return ZoneInfo(station_tz_name(station_id))


def now_utc() -> datetime:
    """Agora, com fuso (UTC)."""
    return datetime.now(timezone.utc)


def now_local(station_id: int) -> datetime:
    """Agora no fuso da estação (aware)."""
    return now_utc().astimezone(station_tz(station_id))


def parse_utc(value):
    """String do banco ("YYYY-MM-DD HH:MM:SS", UTC, sem fuso) ou ISO com
    offset -> datetime aware em UTC. Retorna None se inválido."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def to_station_tz(value, station_id: int):
    """Timestamp do banco (UTC) -> datetime aware no fuso da estação."""
    dt = parse_utc(value)
    if dt is None:
        return None
    return dt.astimezone(station_tz(station_id))
