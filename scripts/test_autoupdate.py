import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
import asyncio, json, urllib.request
from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8000"
TOKEN = None

def api(method, path, payload=None):
    req = urllib.request.Request(BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())

async def main():
    global TOKEN
    # login via API para obter token
    req = urllib.request.Request(BASE + "/api/login",
        data=json.dumps({"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    TOKEN = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())["token"]

    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 1440, "height": 900})
        await pg.goto(BASE + "/login", wait_until="networkidle")
        await pg.wait_for_timeout(1000)
        await pg.fill("#username", "admin@localhost")
        await pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        await pg.click("button[type=submit]")
        await pg.wait_for_selector("text=Rádio Teste", timeout=15000)

        # --- Teste A: lista de playlists atualiza sozinha ---
        await pg.goto(BASE + "/station/1/playlists", wait_until="networkidle")
        await pg.wait_for_timeout(3000)
        antes = await pg.evaluate("() => document.body.innerText.includes('AutoTeste')")
        print("A: AutoTeste visivel ANTES de criar:", antes, flush=True)
        created = api("POST", "/api/station/1/playlists", {"name": "AutoTeste", "type": "default"})
        print("A: playlist criada id:", created.get("id"), flush=True)
        await pg.wait_for_timeout(30000)  # intervalo padrao 20s + margem
        depois = await pg.evaluate("() => document.body.innerText.includes('AutoTeste')")
        print("A: AutoTeste visivel DEPOIS (sem recarregar):", depois, flush=True)

        # --- Teste B: ouvintes ao vivo na Visao geral ---
        await pg.goto(BASE + "/station/1", wait_until="networkidle")
        await pg.wait_for_timeout(3000)
        def ouvintes():
            return pg.evaluate("""() => {
                const els = [...document.querySelectorAll('.listeners-total')].map(e => e.textContent.trim());
                return els;
            }""")
        print("B: ouvintes ANTES:", await ouvintes(), flush=True)
        # gera ouvinte HLS por 30s em background
        stop = asyncio.Event()
        async def hls_loop():
            import urllib.request as u
            while not stop.is_set():
                try:
                    u.urlopen(BASE + "/hls/teste/stream.m3u8", timeout=10).read()
                except Exception:
                    pass
                await asyncio.sleep(4)
        task = asyncio.create_task(hls_loop())
        await pg.wait_for_timeout(30000)
        print("B: ouvintes DURANTE HLS (sem recarregar):", await ouvintes(), flush=True)
        stop.set()
        await task

        # --- Teste C: formulario nao perde o que foi digitado ---
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_timeout(3000)
        name_sel = "input[name='name'], #edit_form_name"
        try:
            await pg.fill(name_sel, "Rádio Teste XXX", timeout=5000)
        except Exception as e:
            print("C: seletor do nome nao achado:", str(e)[:100], flush=True)
            name_sel = None
        if name_sel:
            await pg.wait_for_timeout(30000)
            val = await pg.evaluate(f"() => document.querySelector({name_sel!r})?.value")
            print("C: valor do nome apos 30s (sem salvar):", repr(val), flush=True)

        # limpeza: apaga playlist de teste
        api("DELETE", f"/api/station/1/playlist/{created.get('id')}")
        print("A: playlist de teste apagada", flush=True)
        await b.close()
asyncio.run(main())
