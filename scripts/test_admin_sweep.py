import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Varredura do painel admin (Vue): abre cada página de /admin e
registra as requisições /api/ com status >= 400 e páginas que
carregam vazias. Uso: .venv/bin/python scripts/test_admin_sweep.py
"""
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
PAGES = [
    "/admin", "/admin/stations", "/admin/users", "/admin/settings",
    "/admin/branding", "/admin/logs", "/admin/storage_locations",
    "/admin/backups", "/admin/debug", "/admin/updates",
    "/admin/permissions", "/admin/auditlog", "/admin/api_keys",
    "/admin/custom_fields", "/admin/relays",
]


def main():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_page()
        state = {"page": "login", "fails": []}

        def on_resp(r):
            if r.status >= 400 and "/api/" in r.url:
                state["fails"].append((state["page"], r.status, r.url))

        pg.on("response", on_resp)
        pg.goto(BASE + "/login", wait_until="networkidle")
        pg.fill('input[type="email"], input[name="username"]', "admin@localhost")
        pg.fill('input[type="password"]', os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        pg.click('button[type="submit"]')
        pg.wait_for_url("**/dashboard**", timeout=15000)
        print("login ok")
        for path in PAGES:
            state["page"] = path
            state["fails"] = []
            try:
                pg.goto(BASE + path, wait_until="networkidle", timeout=30000)
            except Exception as e:
                print(f"{path}: NAVEGACAO FALHOU {e}")
                continue
            pg.wait_for_timeout(1800)
            body = pg.locator("body").inner_text()
            print(f"{path}: api-falhas={len(state['fails'])} texto={len(body)} chars")
            for _, st, url in state["fails"]:
                print(f"    {st} {url}")
        b.close()


if __name__ == "__main__":
    main()
