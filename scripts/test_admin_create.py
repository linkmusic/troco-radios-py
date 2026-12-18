import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste fim a fim da criação de estação pelo painel admin (Vue):
abre o modal, verifica o fuso padrão, seleciona America/Sao_Paulo,
cria a rádio, confere na lista e exclui pela interface.
Uso: .venv/bin/python scripts/test_admin_create.py
"""
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
fails = []


def main():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_page()
        pg.on("response", lambda r: fails.append(
            (r.status, r.url)) if r.status >= 400 and "/api/" in r.url else None)
        pg.goto(BASE + "/login", wait_until="networkidle")
        pg.fill('input[type="email"], input[name="username"]', "admin@localhost")
        pg.fill('input[type="password"]', os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        pg.click('button[type="submit"]')
        pg.wait_for_url("**/dashboard**", timeout=15000)
        print("login ok")
        pg.goto(BASE + "/admin/stations", wait_until="networkidle")
        pg.wait_for_timeout(2000)
        pg.locator("button:has-text('Add'), button:has-text('Adicionar')").first.click()
        pg.wait_for_timeout(1500)
        tz = pg.locator("#edit_form_timezone")
        print("opções de fuso:", tz.locator("option").count())
        print("fuso padrão no select:", repr(tz.input_value()))
        tz.select_option("America/Sao_Paulo")
        print("fuso após selecionar:", tz.input_value())
        pg.fill("#edit_form_name", "Rádio Teste Criar")
        pg.fill("#edit_form_short_name", "teste-criar")
        pg.locator("#station_edit_modal button:has-text('Save'), #station_edit_modal button:has-text('Salvar')").first.click()
        pg.wait_for_timeout(2500)
        main_text = pg.locator("#main").inner_text()
        print("criada aparece na lista:", "Rádio Teste Criar" in main_text)
        print("falhas de API até aqui:", [f for f in fails if f[0] >= 400])
        # Excluir pela interface
        row = pg.locator("tr:has-text('Rádio Teste Criar')")
        print("linha da rádio visível:", row.is_visible())
        row.locator("button:has-text('Delete'), button:has-text('Excluir')").first.click()
        pg.wait_for_timeout(1200)
        confirm = pg.locator("button:has-text('Delete'), button:has-text('Excluir'), button:has-text('Confirm')").last
        if confirm.is_visible():
            confirm.click()
        pg.wait_for_timeout(2500)
        main_text = pg.locator("#main").inner_text()
        print("excluída sumiu da lista:", "Rádio Teste Criar" not in main_text)
        print("falhas de API no total:", [f for f in fails if f[0] >= 400])
        b.close()


if __name__ == "__main__":
    main()
