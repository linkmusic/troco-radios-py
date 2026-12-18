import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 1440, "height": 900})
        bad, jserr = [], []
        pg.on("response", lambda r: bad.append(f"{r.status} {r.url.split('8000')[-1][:90]}") if r.status >= 400 else None)
        pg.on("pageerror", lambda e: jserr.append(str(e)[:150]))
        pg.on("console", lambda m: jserr.append("CONSOLE: " + m.text[:120]) if m.type == "error" and "credential" not in m.text.lower() else None)
        await pg.goto("http://127.0.0.1:8000/login", wait_until="networkidle")
        await pg.wait_for_timeout(1000)
        await pg.fill("#username", "admin@localhost")
        await pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        await pg.click("button[type=submit]")
        await pg.wait_for_selector("text=Rádio Teste", timeout=15000)
        await pg.goto("http://127.0.0.1:8000/station/1/reports/listeners", wait_until="networkidle")
        await pg.wait_for_timeout(8000)
        print("BAD:", bad, flush=True)
        print("JS:", jserr, flush=True)
        m = await pg.evaluate("() => { const c = document.querySelector('#map-container canvas'); return c ? 'map canvas OK ' + c.width + 'x' + c.height : 'sem canvas'; }")
        print("MAPA:", m, flush=True)
        await pg.screenshot(path="preview-azura/shot-listeners-mapa.png")
        await b.close()
asyncio.run(main())
