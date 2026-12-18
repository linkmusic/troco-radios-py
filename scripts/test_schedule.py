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
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]

async def main():
    global TOKEN
    req = urllib.request.Request(BASE + "/api/login",
        data=json.dumps({"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    TOKEN = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())["token"]
    st, dj = api("POST", "/api/station/1/streamers", {"streamer_username": "djagenda", "streamer_password": "senhaAgenda1", "display_name": "DJ Agenda", "is_active": True})
    dj_id = dj["id"]
    print("DJ criado id:", dj_id, flush=True)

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
        await pg.goto(BASE + "/station/1/streamers", wait_until="networkidle")
        await pg.wait_for_selector("text=djagenda", timeout=60000)
        await pg.click("text=djagenda >> xpath=ancestor::tr//button[contains(., 'Editar')]")
        await pg.wait_for_timeout(2000)
        await pg.click(".modal.show >> text=Agendamento")
        await pg.wait_for_timeout(1500)
        await pg.click(".modal.show >> text=Adicionar item de agendamento")
        await pg.wait_for_timeout(1500)
        # preenche horario 10:00 - 12:00
        await pg.fill("#edit_form_start_time_0", "10:00")
        await pg.fill("#edit_form_end_time_0", "12:00")
        # marca segunda e quarta
        await pg.check("#edit_form_days_0_1")
        await pg.check("#edit_form_days_0_3")
        await pg.click(".modal.show button[type=submit]")
        await pg.wait_for_timeout(3000)
        print("apos salvar agenda BAD:", bad, "JS:", jserr, flush=True)
        await b.close()
    st, dj2 = api("GET", f"/api/station/1/streamer/{dj_id}")
    items = dj2.get("schedule_items") or dj2.get("schedule") or []
    print("schedule_items via API:", json.dumps(items), flush=True)
    c = __import__("sqlite3").connect("data/azuracast.db")
    print("linhas no banco:", c.execute("SELECT day_of_week, start_time, end_time FROM streamer_schedule WHERE streamer_id=? ORDER BY day_of_week", (dj_id,)).fetchall(), flush=True)
    c.close()
    api("DELETE", f"/api/station/1/streamer/{dj_id}")
    print("DJ de teste apagado", flush=True)
asyncio.run(main())
