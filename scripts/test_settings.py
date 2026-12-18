import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
import asyncio
from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8000"

async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 1440, "height": 900})
        bad, jserr = [], []
        pg.on("response", lambda r: bad.append(f"{r.status} {r.url.split('8000')[-1][:70]}") if r.status >= 400 else None)
        pg.on("pageerror", lambda e: jserr.append(str(e)[:120]))
        pg.on("console", lambda m: jserr.append("CONSOLE: " + m.text[:100]) if m.type == "error" and "credential" not in m.text.lower() else None)
        await pg.goto(BASE + "/login", wait_until="networkidle")
        await pg.wait_for_timeout(1000)
        await pg.fill("#username", "admin@localhost")
        await pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        await pg.click("button[type=submit]")
        await pg.wait_for_selector("text=Rádio Teste", timeout=15000)
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_selector("form .nav-link:has-text('AutoDJ')", timeout=60000)
        await pg.evaluate("() => [...document.querySelectorAll('form .nav-link')].find(x => x.innerText.trim() === 'AutoDJ')?.click()")
        await pg.wait_for_timeout(1500)
        st = await pg.evaluate("() => { const el = document.querySelector('#edit_form_backend_crossfade'); return {vis: el ? el.offsetParent !== null : 'ausente', val: el?.value}; }")
        print("ANTES fill:", st, flush=True)
        await pg.fill("#edit_form_backend_crossfade", "7")
        print("fill 7 OK", flush=True)
        await pg.click("button[type=submit]")
        await pg.wait_for_timeout(4000)
        print("apos salvar BAD:", bad, "JS:", jserr, flush=True)
        print("url apos salvar:", pg.url, flush=True)
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_selector("form .nav-link:has-text('AutoDJ')", timeout=60000)
        v1 = await pg.evaluate("() => document.querySelector('#edit_form_backend_crossfade')?.value")
        print("crossfade apos reload:", v1, flush=True)
        await pg.evaluate("() => [...document.querySelectorAll('form .nav-link')].find(x => x.innerText.trim() === 'AutoDJ')?.click()")
        await pg.wait_for_timeout(1500)
        st2 = await pg.evaluate("() => { const el = document.querySelector('#edit_form_backend_crossfade'); return {vis: el ? el.offsetParent !== null : 'ausente', val: el?.value}; }")
        print("ANTES restore:", st2, flush=True)
        await pg.fill("#edit_form_backend_crossfade", "5")
        print("fill 5 OK", flush=True)
        await pg.click("button[type=submit]")
        await pg.wait_for_timeout(4000)
        print("apos restaurar BAD:", bad, "JS:", jserr, flush=True)
        print("url apos restaurar:", pg.url, flush=True)
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_selector("form .nav-link:has-text('AutoDJ')", timeout=60000)
        v2 = await pg.evaluate("() => document.querySelector('#edit_form_backend_crossfade')?.value")
        print("crossfade final:", v2, flush=True)
        await b.close()
asyncio.run(main())
