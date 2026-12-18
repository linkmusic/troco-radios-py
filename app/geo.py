"""Relatórios: cidade/estado/país do ouvinte (GeoLite ou consulta pública
com cache) e leitura do user-agent (navegador, sistema operacional,
dispositivo).

A localização é resolvida sem travar a conexão do ouvinte: a linha é
criada sem localização e uma thread resolve e atualiza depois. Ordem de
resolução:
1) banco GeoLite2-City.mmdb (ou -Country, só país), se o admin tiver
   enviado um para data/geolite/ (o mesmo arquivo que o AzuraCast usa);
2) consulta pública ip-api.com, com cache de 30 dias por /24;
3) IPs privados/locais ficam sem localização (a coluna mostra "Local").
"""

import hashlib
import ipaddress
import json
import threading
import urllib.request
from pathlib import Path

from database import get_conn

BASE = Path(__file__).resolve().parent.parent
GEOLITE_CITY_PATH = BASE / "data" / "geolite" / "GeoLite2-City.mmdb"
GEOLITE_PATH = BASE / "data" / "geolite" / "GeoLite2-Country.mmdb"

_EMPTY_LOC = {"country_code": "", "country_name": "", "city": "",
              "region": "", "region_name": "", "lat": None, "lon": None}


def _loc(country_code="", country_name="", city="", region="",
         region_name="", lat=None, lon=None):
    return {"country_code": country_code or "",
            "country_name": country_name or "",
            "city": city or "", "region": region or "",
            "region_name": region_name or "",
            "lat": lat, "lon": lon}


def ip_hash(ip: str) -> str:
    return hashlib.sha256((ip or "").encode()).hexdigest()[:16]


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_global and not addr.is_private and not addr.is_loopback
    except ValueError:
        return False


def _prefix(ip: str) -> str:
    try:
        net = ipaddress.ip_network(ip + "/24", strict=False)
        return str(net.network_address)
    except ValueError:
        return ip


def _names(d: dict):
    names = (d or {}).get("names", {})
    return names.get("pt-BR") or names.get("en") or ""


def _from_geolite(ip: str):
    """GeoLite local: City (cidade/estado/país) primeiro, Country só país."""
    try:
        import maxminddb
    except Exception:
        return None
    try:
        if GEOLITE_CITY_PATH.exists():
            with maxminddb.open_database(str(GEOLITE_CITY_PATH)) as reader:
                data = reader.get(ip)
            if data:
                country = data.get("country") or {}
                city = data.get("city") or {}
                subs = data.get("subdivisions") or []
                sub = subs[0] if subs else {}
                loc = data.get("location") or {}
                return _loc(country.get("iso_code", ""),
                            _names(country), _names(city),
                            _names(sub), _names(sub),
                            loc.get("latitude"), loc.get("longitude"))
        if GEOLITE_PATH.exists():
            with maxminddb.open_database(str(GEOLITE_PATH)) as reader:
                data = reader.get(ip)
            if data and "country" in data:
                country = data["country"]
                return _loc(country.get("iso_code", ""),
                            _names(country))
    except Exception:
        return None
    return None


def _from_ip_api(ip: str):
    """ip-api.com (grátis, sem chave): cidade, estado, país e coordenadas,
    em português (lang=pt-BR)."""
    try:
        req = urllib.request.Request(
            "http://ip-api.com/json/"
            f"{ip}?fields=status,countryCode,country,city,regionName,"
            "region,lat,lon&lang=pt-BR",
            headers={"User-Agent": "AzuraCast-Python/1.0"},
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read() or b"{}")
        if data.get("status") == "success":
            return _loc(data.get("countryCode", ""), data.get("country", ""),
                        data.get("city", ""), data.get("regionName", ""),
                        data.get("regionName", ""),
                        data.get("lat"), data.get("lon"))
    except Exception:
        pass
    return None


def resolve_location(ip: str) -> dict:
    """Cidade/estado/país/coordenadas do IP (dict). Usa o cache antes de
    consultar; IP privado/local devolve tudo vazio."""
    if not ip or not _is_public_ip(ip):
        return dict(_EMPTY_LOC)
    prefix = _prefix(ip)
    conn = get_conn()
    # Linha com cidade/estado vale 30 dias; linha sem cidade (resíduo da
    # época em que só se resolvia o país, ex. o prefixo 104.29.192.0 da
    # Cloudflare, guardado em 2026-12-05) vale só 1 dia — depois disso
    # consulta de novo, em vez de devolver "só o país" para sempre.
    row = conn.execute(
        "SELECT country_code, country_name, city, region, lat, lon"
        " FROM listener_geo WHERE ip_prefix=?"
        " AND (((COALESCE(city, '') <> '' OR COALESCE(region, '') <> '')"
        " AND resolved_at > datetime('now', '-30 days'))"
        " OR ((COALESCE(city, '') = '' AND COALESCE(region, '') = '')"
        " AND resolved_at > datetime('now', '-1 days')))",
        (prefix,)).fetchone()
    conn.close()
    if row:
        return _loc(row["country_code"], row["country_name"],
                    row["city"], row["region"], "", row["lat"], row["lon"])
    result = _from_geolite(ip) or _from_ip_api(ip) or dict(_EMPTY_LOC)
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO listener_geo (ip_prefix, country_code,"
        " country_name, city, region, lat, lon) VALUES (?,?,?,?,?,?,?)",
        (prefix, result["country_code"], result["country_name"],
         result["city"], result["region"], result["lat"], result["lon"]))
    conn.commit()
    conn.close()
    return result


def resolve_country(ip: str):
    """Retorna (código, nome do país) ou (\"\", \"\"). Compatibilidade."""
    loc = resolve_location(ip)
    return (loc["country_code"], loc["country_name"])


def cached_country(ip: str):
    """País só do cache (sem consulta na rede): usado no bloqueio por país,
    para não atrasar a conexão do ouvinte."""
    if not ip or not _is_public_ip(ip):
        return ("", "")
    conn = get_conn()
    row = conn.execute(
        "SELECT country_code, country_name FROM listener_geo WHERE ip_prefix=?"
        " AND resolved_at > datetime('now', '-30 days')",
        (_prefix(ip),)).fetchone()
    conn.close()
    if row:
        return (row["country_code"], row["country_name"])
    return ("", "")


def resolve_location_async(ip: str, listener_id: int):
    """Resolve cidade/estado/país em segundo plano e atualiza a linha
    do ouvinte (sem travar a conexão)."""
    def _run():
        try:
            loc = resolve_location(ip)
            if not loc["country_code"] and not loc["city"]:
                return
            conn = get_conn()
            conn.execute(
                "UPDATE listeners SET country_code=?, country_name=?,"
                " city=?, region=?, lat=?, lon=? WHERE id=?",
                (loc["country_code"], loc["country_name"], loc["city"],
                 loc["region"], loc["lat"], loc["lon"], listener_id))
            conn.commit()
            conn.close()
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def resolve_country_async(ip: str, listener_id: int):
    """Compatibilidade: mesmo que resolve_location_async."""
    resolve_location_async(ip, listener_id)


# ---------- User-Agent ----------

def parse_user_agent(ua: str) -> dict:
    ua = ua or ""
    low = ua.lower()
    if "edg/" in low or "edge/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "chrome/" in low and "chromium" not in low:
        browser = "Chrome"
    elif "firefox/" in low:
        browser = "Firefox"
    elif "safari/" in low and "chrome" not in low:
        browser = "Safari"
    elif "msie" in low or "trident/" in low:
        browser = "Internet Explorer"
    elif "curl" in low:
        browser = "cURL"
    elif "vlc" in low:
        browser = "VLC"
    elif "ffmpeg" in low:
        browser = "FFmpeg"
    else:
        browser = "Outro"
    if "android" in low:
        os_name = "Android"
    elif "iphone" in low or "ipad" in low or "ios" in low:
        os_name = "iOS"
    elif "windows" in low:
        os_name = "Windows"
    elif "mac os" in low or "macintosh" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "Outro"
    if "iphone" in low or "android" in low and "mobile" in low:
        device = "Celular"
    elif "ipad" in low or "tablet" in low:
        device = "Tablet"
    elif "mobile" in low:
        device = "Celular"
    else:
        device = "Computador"
    return {"browser": browser, "os": os_name, "device": device}
