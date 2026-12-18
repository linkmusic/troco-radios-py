import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
import asyncio, json, sqlite3, urllib.request
from playwright.async_api import async_playwright

BASE = "http://127.0.0.1:8000"
TOKEN = None

def api(method, path, payload=None):
    req = urllib.request.Request(BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]

def db_hash():
    c = sqlite3.connect("data/azuracast.db")
    r = c.execute("SELECT password_hash FROM streamers WHERE id=263").fetchone()
    c.close()
    return r[0] if r else None

async def main():
    global TOKEN
    req = urllib.request.Request(BASE + "/api/login",
        data=json.dumps({"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    TOKEN = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())["token"]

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

        # --- 1. Settings: crossfade 5 -> 7 -> salvar -> recarregar -> voltar 5 ---
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_selector("form .nav-link:has-text('AutoDJ')", timeout=60000)
        await pg.evaluate("() => [...document.querySelectorAll('form .nav-link')].find(x => x.innerText.trim() === 'AutoDJ')?.click()")
        await pg.wait_for_timeout(1500)
        v0 = await pg.evaluate("() => document.querySelector('#edit_form_backend_crossfade')?.value")
        print("SETTINGS crossfade inicial:", v0, flush=True)
        await pg.fill("#edit_form_backend_crossfade", "7")
        await pg.click("button[type=submit]")
        await pg.wait_for_timeout(3000)
        print("SETTINGS apos salvar BAD:", bad, "JS:", jserr, flush=True)
        bad.clear(); jserr.clear()
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_selector("form .nav-link:has-text('AutoDJ')", timeout=60000)
        v1 = await pg.evaluate("() => document.querySelector('#edit_form_backend_crossfade')?.value")
        print("SETTINGS crossfade apos reload:", v1, flush=True)
        await pg.evaluate("() => [...document.querySelectorAll('form .nav-link')].find(x => x.innerText.trim() === 'AutoDJ')?.click()")
        await pg.wait_for_timeout(1500)
        await pg.fill("#edit_form_backend_crossfade", "5")
        await pg.click("button[type=submit]")
        await pg.wait_for_timeout(3000)
        await pg.goto(BASE + "/station/1/profile/edit", wait_until="networkidle")
        await pg.wait_for_selector("form .nav-link:has-text('AutoDJ')", timeout=60000)
        v2 = await pg.evaluate("() => document.querySelector('#edit_form_backend_crossfade')?.value")
        print("SETTINGS crossfade restaurado:", v2, "BAD:", bad, "JS:", jserr, flush=True)
        bad.clear(); jserr.clear()

        # --- 2. SFTP: criar via UI e excluir via UI ---
        # limpa resto de rodada anterior
        _st, _users = api("GET", "/api/station/1/sftp-users?rowCount=0")
        for _u in (_users.get("rows", []) if isinstance(_users, dict) else _users):
            if _u.get("username") == "teste_sftp_ui":
                api("DELETE", f"/api/station/1/sftp-user/{_u['id']}")
        await pg.goto(BASE + "/station/1/sftp_users", wait_until="networkidle")
        await pg.wait_for_selector("text=ADICIONAR USUÁRIO SFTP", timeout=60000)
        await pg.click("text=ADICIONAR USUÁRIO SFTP")
        await pg.wait_for_timeout(2000)
        modal_inputs = await pg.evaluate("() => [...document.querySelectorAll('.modal.show input')].map(i => i.type + ':' + (i.name||i.id))")
        print("SFTP modal inputs:", modal_inputs, flush=True)
        await pg.fill(".modal.show input[type=text]", "teste_sftp_ui")
        await pg.fill(".modal.show input[type=password]", "senhaSftp123")
        await pg.click(".modal.show button[type=submit]")
        await pg.wait_for_timeout(3000)
        print("SFTP apos criar BAD:", bad, "JS:", jserr, flush=True)
        presente = await pg.evaluate("() => document.body.innerText.includes('teste_sftp_ui')")
        print("SFTP usuario na lista:", presente, flush=True)
        bad.clear(); jserr.clear()
        await pg.click("text=teste_sftp_ui >> xpath=ancestor::tr//button[contains(., 'Excluir')]")
        await pg.wait_for_timeout(1500)
        confirm = await pg.evaluate("() => { const btns=[...document.querySelectorAll('.modal.show button, .modal button')].filter(x=>/EXCLUIR|CONFIRMAR|SIM/i.test(x.textContent) && x.offsetParent); if(btns.length){btns[btns.length-1].click(); return 'confirmado';} return 'sem modal'; }")
        await pg.wait_for_timeout(2500)
        print("SFTP excluir:", confirm, "BAD:", bad, "JS:", jserr, flush=True)
        ausente = await pg.evaluate("() => !document.body.innerText.includes('teste_sftp_ui')")
        print("SFTP usuario sumiu da lista:", ausente, flush=True)
        bad.clear(); jserr.clear()

        # --- 3. DJ: nome + enforce + senha via modal ---
        h0 = db_hash()
        await pg.goto(BASE + "/station/1/streamers", wait_until="networkidle")
        await pg.wait_for_selector("text=djclique", timeout=60000)
        await pg.click("text=djclique >> xpath=ancestor::tr//button[contains(., 'Editar')]")
        await pg.wait_for_timeout(2000)
        await pg.fill("#edit_form_display_name", "DJ Clique UI")
        await pg.fill("#edit_form_streamer_password", "novasenha456")
        await pg.check("#form_edit_enforce_schedule")
        await pg.click(".modal.show button[type=submit]")
        await pg.wait_for_timeout(3000)
        print("DJ apos salvar BAD:", bad, "JS:", jserr, flush=True)
        st, dj = api("GET", "/api/station/1/streamer/263")
        print("DJ via API: display=", dj.get("display_name"), "enforce=", dj.get("enforce_schedule"), "senha mudou:", db_hash() != h0, flush=True)
        # --- 4. DJ arte: upload via aba Arte ---
        await pg.click("text=djclique >> xpath=ancestor::tr//button[contains(., 'Editar')]")
        await pg.wait_for_timeout(2000)
        await pg.click(".modal.show >> text=Arte")
        await pg.wait_for_timeout(1500)
        art_input = await pg.evaluate("() => { const i = document.querySelector('.modal.show input[type=file]'); return i ? (i.id||i.name||'file-input') : null; }")
        print("DJ arte input:", art_input, flush=True)
        if art_input:
            await pg.set_input_files(".modal.show input[type=file]", "frontend/img/favicon-troco-radios.png")
            await pg.wait_for_timeout(1500)
            await pg.click(".modal.show button[type=submit]")
            await pg.wait_for_timeout(3000)
            print("DJ arte apos salvar BAD:", bad, "JS:", jserr, flush=True)
            import urllib.request as u
            try:
                resp = u.urlopen(BASE + "/api/station/1/streamers/art/263", timeout=10)
                print("DJ arte GET:", resp.status, resp.headers.get("Content-Type"), flush=True)
            except Exception as e:
                print("DJ arte GET erro:", str(e)[:120], flush=True)
            st2, _ = api("DELETE", "/api/station/1/streamers/art/263")
            print("DJ arte DELETE:", st2, flush=True)
        # --- 5. DJ agendamento: adicionar item ---
        await pg.click("text=djclique >> xpath=ancestor::tr//button[contains(., 'Editar')]")
        await pg.wait_for_timeout(2000)
        await pg.click(".modal.show >> text=Agendamento")
        await pg.wait_for_timeout(1500)
        await pg.click(".modal.show >> text=Adicionar item de agendamento")
        await pg.wait_for_timeout(1500)
        sched_inputs = await pg.evaluate("() => [...document.querySelectorAll('.modal.show input, .modal.show select')].map(i => (i.tagName.toLowerCase()) + ':' + (i.id||i.name||i.type) + '=' + (i.value||'')).slice(0, 20)")
        print("DJ agenda inputs:", sched_inputs, flush=True)
        await b.close()
asyncio.run(main())
