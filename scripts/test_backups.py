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
        pg.on("response", lambda r: bad.append(f"{r.status} {r.url.split('8000')[-1][:80]}") if r.status >= 400 else None)
        pg.on("pageerror", lambda e: jserr.append(str(e)[:150]))
        pg.on("console", lambda m: jserr.append("CONSOLE: " + m.text[:120]) if m.type == "error" and "credential" not in m.text.lower() else None)
        await pg.goto("http://127.0.0.1:8000/login", wait_until="networkidle")
        await pg.wait_for_timeout(1000)
        await pg.fill("#username", "admin@localhost")
        await pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        await pg.click("button[type=submit]")
        await pg.wait_for_selector("text=Rádio Teste", timeout=15000)
        await pg.goto("http://127.0.0.1:8000/admin/backups", wait_until="networkidle")
        await pg.wait_for_timeout(4000)
        hits = await pg.evaluate("""() => {
            const out = [];
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            let n;
            while (n = walker.nextNode()) {
                if (/azuracast/i.test(n.nodeValue) && !/azuracast\\.local/i.test(n.nodeValue)) out.push(n.nodeValue.trim().slice(0, 70));
            }
            return out.slice(0, 4);
        }""")
        print("azura_visivel:", hits, flush=True)
        print("tem botao Restaurar:", await pg.evaluate("() => document.body.innerText.includes('Restaurar backup')"), flush=True)
        print("tem 'Envie um arquivo':", await pg.evaluate("() => document.body.innerText.includes('Envie um arquivo de backup')"), flush=True)
        print("lista tem troco_radios_backup:", await pg.evaluate("() => document.body.innerText.includes('troco_radios_backup')"), flush=True)
        print("BAD:", bad, "JS:", jserr, flush=True)
        await pg.screenshot(path="preview-azura/shot-backups-novo.png")
        await b.close()
asyncio.run(main())
