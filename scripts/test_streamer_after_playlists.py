import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Reproduz o cenário do bug do DJ: visitar Playlists antes de criar um
streamer. Antes da correção, o modal de streamer validava o escopo
"stations-playlists" (em branco, nome obrigatório) e o Salvar não
enviava nada. Uso: .venv/bin/python scripts/test_streamer_after_playlists.py
"""
import sys

BASE = "http://localhost:8000"
STATION = 1


def main():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        posts = []
        pg.on("request", lambda r: posts.append(r.url)
              if r.method == "POST" and "/streamers" in r.url else None)
        pg.goto(BASE + "/login")
        pg.fill("input[name='username']", "admin@localhost")
        pg.fill("input[name='password']", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        pg.click("button[type='submit']")
        pg.wait_for_url("**/dashboard", timeout=15000)
        print("login ok")
        # 1. Visita Playlists (registra o formulário em branco no store).
        pg.goto(BASE + f"/station/{STATION}/playlists")
        pg.wait_for_timeout(3000)
        print("playlists visitada")
        # 2. Vai para Streamers e cria um DJ.
        pg.goto(BASE + f"/station/{STATION}/streamers")
        pg.wait_for_timeout(3000)
        import re
        pg.get_by_text(re.compile("Adicionar Streamer", re.I)).first.click()
        pg.wait_for_timeout(1500)
        pg.fill("#edit_form_streamer_username", "teste-dj-e2e")
        pg.fill("#edit_form_streamer_password", "Teste@1234")
        pg.fill("#edit_form_display_name", "DJ E2E")
        pg.get_by_text(re.compile("Salvar Alterações", re.I)).first.click()
        pg.wait_for_timeout(3000)
        created = any("/streamers" in u for u in posts)
        print("POST /streamers enviado:", created)
        body = pg.inner_text("body")
        listed = "teste-dj-e2e" in body or "DJ E2E" in body
        print("DJ aparece na lista:", listed)
        b.close()
        if created and listed:
            print("PASSOU - DJ criado após visitar Playlists")
            return 0
        print("FALHOU - DJ não foi criado")
        return 1


if __name__ == "__main__":
    sys.exit(main())
