import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Varredura das páginas do painel oficial: HTTP >=400 e erros de JS.

Uso: .venv/bin/python scripts/sweep_oficial.py
Login com o admin de teste e visita cada rota, esperando a página
carregar. No fim imprime as rotas com problema (BAD/JS vazios = OK).
"""
import asyncio
from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8000"

ROUTES = [
    "/dashboard",
    "/station/1",
    "/station/1/files",
    "/station/1/playlists",
    "/station/1/podcasts",
    "/station/1/streamers",
    "/station/1/mounts",
    "/station/1/remotes",
    "/station/1/webhooks",
    "/station/1/reports/overview",
    "/station/1/reports/timeline",
    "/station/1/reports/listeners",
    "/station/1/reports/soundexchange",
    "/station/1/reports/requests",
    "/station/1/queue",
    "/station/1/logs",
    "/station/1/settings",
    "/station/1/branding",
    "/station/1/sftp_users",
    "/station/1/restart",
    "/station/1/hls_streams",
    "/station/1/bulk-media",
    "/station/1/fallback",
    "/station/1/ls_config",
    "/station/1/stereo_tool_config",
    "/station/1/profile/edit",
    "/admin",
    "/admin/users",
    "/admin/stations",
    "/admin/settings",
    "/admin/backups",
    "/admin/logs",
    "/admin/api-keys",
    "/admin/permissions",
    "/admin/auditlog",
    "/admin/custom_fields",
    "/admin/storage_locations",
    "/admin/relays",
    "/admin/debug",
    "/admin/updates",
    "/admin/branding",
    "/admin/install_shoutcast",
    "/admin/install_rsas",
    "/admin/install_stereo_tool",
    "/admin/install_geolite",
    "/profile",
]


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 1440, "height": 900})
        bad, jserr = [], []
        pg.on("response", lambda r: bad.append(
            f"{r.status} {r.url.split('8000')[-1][:100]}")
            if r.status >= 400 else None)
        pg.on("pageerror", lambda e: jserr.append(str(e)[:180]))
        pg.on("console", lambda m: jserr.append("CONSOLE: " + m.text[:120])
              if m.type == "error" and "credential" not in m.text.lower()
              else None)
        await pg.goto(BASE + "/login", wait_until="networkidle")
        await pg.wait_for_timeout(1000)
        await pg.fill("#username", "admin@localhost")
        await pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        await pg.click("button[type=submit]")
        await pg.wait_for_selector("text=Rádio Teste", timeout=15000)
        problems = 0
        for route in ROUTES:
            bad.clear()
            jserr.clear()
            try:
                await pg.goto(BASE + route, wait_until="networkidle")
                await pg.wait_for_timeout(3000)
            except Exception as e:
                print(f"{route} NAV-ERROR: {str(e)[:120]}", flush=True)
                problems += 1
                continue
            if bad or jserr:
                problems += 1
                print(f"{route} BAD: {bad} JS: {jserr}", flush=True)
            else:
                print(f"{route} OK", flush=True)
        print(f"TOTAL: {len(ROUTES)} rotas, {problems} com problema",
              flush=True)
        await b.close()


asyncio.run(main())
