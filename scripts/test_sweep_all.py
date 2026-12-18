import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Varredura de telas do painel Troço Rádios: todas as abas abrem sem erro
e os botões abrem os modais. Cada passo tem timeout curto e imprime na hora
para não travar a varredura inteira num só ponto.
Roda com: .venv/bin/python scripts/test_sweep_all.py
"""
import json
import urllib.request
import urllib.error
from playwright.sync_api import sync_playwright

BASE = "http://localhost:8000"
S = "#/station/1/"
PAGES = [
    ("Dashboard", "#/"),
    ("Perfil", S + "profile"),
    ("Mídia", S + "media"),
    ("Playlists", S + "playlists"),
    ("Agendamento", S + "schedule"),
    ("Streamers", S + "streamers"),
    ("Mounts", S + "mounts"),
    ("HLS", S + "hls"),
    ("Webhooks", S + "webhooks"),
    ("SFTP", S + "sftp"),
    ("Mídia em Massa", S + "bulk-media"),
    ("Podcasts", S + "podcasts"),
    ("Fila", S + "queue"),
    ("Pedidos", S + "requests"),
    ("Relays", S + "remotes"),
    ("Fallback", S + "fallback"),
    ("Relatórios", S + "reports"),
    ("Relatórios/Ouvintes", S + "reports/listeners"),
    ("Relatórios/Timeline", S + "reports/timeline"),
    ("Relatórios/SoundExchange", S + "reports/soundexchange"),
    ("Logs", S + "logs"),
    ("Configurações", S + "settings"),
    ("Branding", S + "branding"),
    ("Reiniciar", S + "restart"),
    ("Admin", "#/admin"),
    ("Minha Conta", "#/account"),
]
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("OK  " if ok else "FALHOU"), "-", name, ("| " + str(detail)[:120] if detail else ""), flush=True)


def api(method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Authorization": "Bearer " + token,
                                        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, {}


# dados de teste para os botões de editar (streamer/mount/webhook)
_, login = api("POST", "/api/login", "", {"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login["token"]
_, dj = api("POST", "/api/stations/1/streamers", TOKEN,
            {"username": "djsweep", "password": "senha123", "display_name": "DJ Sweep", "comments": "teste"})
_, mt = api("POST", "/api/stations/1/mounts", TOKEN,
            {"name": "/sweep.mp3", "display_name": "Sweep", "format": "mp3", "bitrate": 128})
_, wh = api("POST", "/api/stations/1/webhooks", TOKEN,
            {"name": "Sweep Hook", "type": "generic", "url": "http://127.0.0.1:9/hook",
             "triggers": "song_changed", "is_enabled": 1})

with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append("console." + m.type + ": " + m.text) if m.type == "error" else None)
    page.goto(BASE + "/", timeout=15000)
    page.wait_for_selector("#username", timeout=10000)
    page.fill("#username", "admin@localhost")
    page.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
    page.click("button[type=submit]")
    page.wait_for_selector("#content", timeout=15000)

    for name, route in PAGES:
        errors.clear()
        try:
            page.evaluate("location.hash = '" + route + "'")
            # A página mostra "Carregando..." enquanto busca os dados:
            # espera o carregamento terminar (até 10 s) em vez de medir
            # no meio dele. Primeiro espera o spinner APARECER: sem
            # isso, a espera voltava na hora com o conteúdo da página
            # anterior (que não tem "Carregando") e o teste media a
            # página errada.
            try:
                page.wait_for_function(
                    "document.querySelector('#content').innerText"
                    ".includes('Carregando')",
                    timeout=500)
                page.wait_for_function(
                    "!document.querySelector('#content').innerText"
                    ".includes('Carregando')",
                    timeout=10000)
            except Exception:
                pass
            txt = page.locator("#content").inner_text(timeout=8000)
            has_error = "Erro:" in txt or "não encontrada" in txt.lower()
            check(f"Página {name}", (not has_error) and len(txt) > 20 and not errors,
                  f"erros={errors[:1]}" if errors or has_error else f"{len(txt)} caracteres")
        except Exception as e:
            check(f"Página {name}", False, str(e)[:120])

    def open_modal(route, selector, name):
        errors.clear()
        try:
            page.evaluate("location.hash = '" + route + "'")
            page.locator(selector).first.wait_for(state="visible", timeout=15000)
            page.locator(selector).first.click(timeout=10000)
            page.wait_for_selector("#app-modal.show", timeout=5000)
            page.wait_for_timeout(600)
            txt = page.locator("#app-modal").inner_text(timeout=5000)
            page.evaluate("bootstrap.Modal.getInstance(document.getElementById('app-modal')).hide()")
            page.locator("#app-modal.show").wait_for(state="detached", timeout=5000)
            page.locator(".modal-backdrop").wait_for(state="detached", timeout=5000)
            check(name, len(txt) > 10 and not errors, f"erros={errors[:1]}" if errors else "")
        except Exception as e:
            check(name, False, str(e)[:120])

    open_modal("#/", "#btn-new-station", "Botão Nova Estação (dashboard)")
    open_modal(S + "playlists", "#btn-new-playlist", "Botão Nova Playlist")
    open_modal(S + "playlists", "#btn-import-playlist", "Botão Importar M3U/PLS")

    try:
        errors.clear()
        page.evaluate("location.hash = '#/station/1/media'")
        page.wait_for_timeout(1000)
        page.locator("[data-edit-media]").first.wait_for(state="visible", timeout=15000)
        page.locator("[data-edit-media]").first.click(timeout=10000)
        page.wait_for_selector("#app-modal.show", timeout=5000)
        page.wait_for_timeout(600)
        # o conteúdo do "Áudio avançado" só aparece ao clicar na aba
        page.locator("#app-modal .nav-link", has_text="Áudio avançado").click()
        page.wait_for_timeout(600)
        txt = page.locator("#app-modal").inner_text(timeout=5000)
        check("Modal Editar Mídia + Áudio avançado", "Áudio avançado" in txt and "Fade de entrada" in txt and "Volume (dB)" in txt and not errors)
        page.evaluate("bootstrap.Modal.getInstance(document.getElementById('app-modal')).hide()")
        page.locator("#app-modal.show").wait_for(state="detached", timeout=5000)
        page.locator(".modal-backdrop").wait_for(state="detached", timeout=5000)
        page.locator("#media-rows input[type=checkbox]").first.click(timeout=10000)
        page.wait_for_timeout(400)
        body = page.inner_text("#content")
        check("Toolbar 'Com selecionados' na mídia", "Com selecionados" in body)
    except Exception as e:
        check("Modal Editar Mídia / seleção", False, str(e)[:120])

    try:
        errors.clear()
        page.evaluate("location.hash = '#/station/1/playlists'")
        page.wait_for_timeout(800)
        page.locator("[data-edit-playlist]").first.wait_for(state="visible", timeout=15000)
        page.locator("[data-edit-playlist]").first.click(timeout=10000)
        page.wait_for_selector("#app-modal.show", timeout=5000)
        page.wait_for_timeout(600)
        txt = page.locator("#app-modal").inner_text(timeout=5000)
        check("Modal Editar Playlist (fonte remota)", "Fonte da playlist" in txt and not errors)
        page.evaluate("bootstrap.Modal.getInstance(document.getElementById('app-modal')).hide()")
        page.locator("#app-modal.show").wait_for(state="detached", timeout=5000)
        page.locator(".modal-backdrop").wait_for(state="detached", timeout=5000)
        page.locator("[data-manage-playlist]").first.click(timeout=10000)
        page.wait_for_selector("#app-modal.show", timeout=5000)
        page.wait_for_timeout(600)
        check("Modal Gerenciar Playlist", True)
        page.evaluate("bootstrap.Modal.getInstance(document.getElementById('app-modal')).hide()")
        page.locator("#app-modal.show").wait_for(state="detached", timeout=5000)
        page.locator(".modal-backdrop").wait_for(state="detached", timeout=5000)
    except Exception as e:
        check("Modal Editar/Gerenciar Playlist", False, str(e)[:120])

    open_modal(S + "streamers", "#btn-new-streamer", "Botão Novo Streamer")
    open_modal(S + "streamers", "[data-edit-streamer]", "Botão Editar Streamer (comentários/foto)")
    open_modal(S + "mounts", "#btn-new-mount", "Botão Novo Mount")
    open_modal(S + "mounts", "[data-edit-mount]", "Botão Editar Mount (campos novos)")
    open_modal(S + "webhooks", "#btn-new-webhook", "Botão Novo Webhook (gatilhos)")
    open_modal(S + "webhooks", "[data-edit-webhook]", "Botão Editar Webhook")
    open_modal(S + "sftp", "#btn-new-sftp", "Botão Novo Usuário SFTP")
    open_modal(S + "podcasts", "#btn-new-podcast", "Botão Novo Podcast")
    open_modal(S + "schedule", "#btn-new-schedule", "Botão Novo Agendamento")
    open_modal(S + "remotes", "#btn-new-remote", "Botão Novo Relay")
    open_modal("#/admin", "#btn-new-station-admin", "Botão Nova Estação (admin)")

    try:
        page.evaluate("location.hash = '#/station/1/settings'")
        page.wait_for_timeout(800)
        check("Configurações: flags página pública",
              page.locator("#st-pub").count() == 1 and page.locator("#st-od").count() == 1 and page.locator("#st-odd").count() == 1)
    except Exception as e:
        check("Configurações: flags página pública", False, str(e)[:120])

    try:
        page.evaluate("location.hash = '#/admin'")
        page.locator("text=Relays Conectados").first.wait_for(state="visible", timeout=20000)
        txt = page.inner_text("#content")
        check("Admin: cards Estações/Relays/Logs",
              "Estações" in txt and "Relays Conectados" in txt and "Logs do Sistema" in txt)
        page.locator("#btn-refresh-logs").wait_for(state="visible", timeout=15000)
        page.click("#btn-refresh-logs", timeout=10000)
        page.wait_for_timeout(500)
        check("Admin: botão Atualizar Logs", True)
    except Exception as e:
        check("Admin: novos cards", False, str(e)[:120])

    try:
        page.evaluate("location.hash = '#/station/1/reports'")
        page.wait_for_timeout(800)
        txt = page.inner_text("#content")
        check("Relatórios: links SoundExchange/Pedidos sem duplicata",
              "Royalties SoundExchange" in txt and "Pedidos de Música" in txt and "Fila de Músicas (histórico)" not in txt)
    except Exception as e:
        check("Relatórios: links", False, str(e)[:120])

    try:
        page.goto(BASE + "/", timeout=15000)
        page.wait_for_timeout(600)
        check("Rodapé 'Baseado e inspirado no AzuraCast' (painel)",
              "Baseado e inspirado no AzuraCast" in page.inner_text("#footer"))
    except Exception as e:
        check("Rodapé painel", False, str(e)[:120])

    try:
        errors.clear()
        page.goto(BASE + "/public/teste", timeout=15000)
        page.wait_for_timeout(1200)
        txt = page.inner_text("body")
        check("Página pública", "Rádio Teste" in txt and "Baseado e inspirado no AzuraCast" in txt and not errors,
              f"erros={errors[:1]}" if errors else "")
    except Exception as e:
        check("Página pública", False, str(e)[:120])

    try:
        errors.clear()
        page.goto(BASE + "/webdj/teste", timeout=15000)
        page.wait_for_timeout(1000)
        txt = page.inner_text("body")
        check("WebDJ", "WebDJ" in txt and not errors, f"erros={errors[:1]}" if errors else "")
    except Exception as e:
        check("WebDJ", False, str(e)[:120])

    b.close()

# limpeza dos dados de teste da varredura
if isinstance(dj, dict) and dj.get("id"):
    api("DELETE", f"/api/streamers/{dj['id']}", TOKEN)
if isinstance(mt, dict) and mt.get("id"):
    api("DELETE", f"/api/mounts/{mt['id']}", TOKEN)
if isinstance(wh, dict) and wh.get("id"):
    api("DELETE", f"/api/webhooks/{wh['id']}", TOKEN)

fails = [r for r in results if not r[1]]
print("\n================ RESUMO ================", flush=True)
print(f"Total: {len(results)} | OK: {len(results) - len(fails)} | Falhas: {len(fails)}", flush=True)
for n, _, d in fails:
    print(" - FALHOU:", n, "|", d, flush=True)
