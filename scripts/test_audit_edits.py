import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Auditoria E2E dos fluxos de EDITAR no painel (Playwright).
Clica de verdade nos botões de editar que os testes anteriores nunca
clicaram: usuário (admin), streamer, estação, playlist, mount e o
conteúdo de Site/App. Verifica se o que foi salvo aparece no servidor.
Uso: .venv/bin/python scripts/test_audit_edits.py
"""
import json
import subprocess
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path

BASE = "http://localhost:8000"
SUFFIX = datetime.now().strftime("%H%M%S")
ok = fail = 0
failures = []


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"OK   - {name}")
    else:
        fail += 1
        failures.append(name)
        print(f"FALHOU - {name} | {str(detail)[:250]}")


def api(m, p, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + p, data=data, method=m)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def main():
    st, login = api("POST", "/api/login",
                    body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
    TOKEN = login.get("token")
    if not TOKEN:
        print("FALHOU - login admin", login)
        return 1

    # --- setup via API ---
    st, role = api("POST", "/api/admin/roles", TOKEN, {"name": f"AuditRole{SUFFIX}"})
    ROLE_ID = role.get("id")
    st, usr = api("POST", "/api/admin/users", TOKEN,
                  {"email": f"audit{SUFFIX}@teste.local", "name": "Audit User",
                   "password": "senha123"})
    USER_ID = usr.get("id")
    st, dj = api("POST", "/api/stations/1/streamers", TOKEN,
                 {"username": f"djaudit{SUFFIX}", "password": "djSenha123",
                  "display_name": "DJ Audit", "is_enabled": 1})
    DJ_ID = dj.get("id")
    _, pl0 = api("GET", "/api/stations/1/playlists", TOKEN)
    geral = next((p for p in pl0 if p["name"] == "Geral"), pl0[0] if pl0 else None)
    PL_ID = geral["id"] if geral else None
    _, mnt0 = api("GET", "/api/stations/1/mounts", TOKEN)
    MNT_ID = mnt0[0]["id"] if mnt0 else None
    _, site0 = api("GET", "/api/stations/1/site", TOKEN)
    orig_site_name = (site0.get("site_config") or {}).get("name")

    from playwright.sync_api import sync_playwright
    errors = []        # exceções JS não tratadas (pageerror)
    own_failures = []  # respostas >= 400 do NOSSO servidor (BASE)
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)))
        # só conta falha no nosso servidor: a prévia carrega imagens e APIs
        # externas (Unsplash, rss2json) que podem falhar na rede desta VM —
        # isso não é bug nosso e não entra na conta.
        pg.on("response", lambda r: own_failures.append(f"{r.status} {r.url}")
              if r.status >= 400 and r.url.startswith(BASE) else None)

        def nav(hash_):
            errors.clear()
            own_failures.clear()
            pg.evaluate(f"location.hash = '{hash_}'")
            pg.wait_for_timeout(1500)

        def open_modal(sel):
            pg.locator(sel).first.wait_for(state="visible", timeout=15000)
            pg.locator(sel).first.click(timeout=10000)
            pg.wait_for_selector("#app-modal.show", timeout=5000)
            pg.wait_for_timeout(600)

        # 1. Login via UI
        pg.goto(BASE + "/")
        pg.wait_for_timeout(1200)
        pg.fill("#username", "admin@localhost")
        pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        pg.click("button[type=submit]")
        # Espera o dashboard aparecer de verdade: esperar o "Carregando..."
        # sumir não basta, porque antes do spinner o #content está vazio
        # (o formulário de login fica noutro elemento) e a espera voltava
        # na hora, antes do dashboard renderizar.
        try:
            pg.wait_for_selector("#dashboard", timeout=10000)
        except Exception:
            pass
        check("login via UI", "Rádio Teste" in pg.inner_text("#content"))

        # 2. EDITAR USUÁRIO (admin)
        try:
            nav("#/admin")
            open_modal(f'[data-edit-user="{USER_ID}"]')
            prefilled = pg.input_value('#form-edit-user input[name="name"]')
            check("editar usuário: modal abre com nome atual",
                  prefilled == "Audit User", prefilled)
            pg.fill('#form-edit-user input[name="name"]', "Audit Editado")
            pg.fill('#form-edit-user input[name="password"]', "novaSenha123")
            pg.check('#form-edit-user input[name="is_admin"]')
            if ROLE_ID:
                pg.check(f'#form-edit-user input[name="roles"][value="{ROLE_ID}"]')
            pg.click("#save-edit-user")
            pg.wait_for_timeout(1500)
            st, u = api("GET", f"/api/admin/users/{USER_ID}", TOKEN)
            check("editar usuário: nome salvo no servidor",
                  u.get("name") == "Audit Editado", u)
            check("editar usuário: admin marcado salvo",
                  u.get("is_admin") == 1, u)
            check("editar usuário: papel atribuído salvo",
                  ROLE_ID in (u.get("roles") or []), u)
            st, lg = api("POST", "/api/login",
                         body={"email": f"audit{SUFFIX}@teste.local",
                               "password": "novaSenha123"})
            check("editar usuário: nova senha funciona no login",
                  bool(lg.get("token")), lg)
        except Exception as e:
            check("editar usuário via UI", False, str(e)[:200])

        # 3. EDITAR STREAMER
        try:
            nav("#/station/1/streamers")
            open_modal(f'[data-edit-streamer="{DJ_ID}"]')
            prefilled = pg.input_value('#form-streamer input[name="display_name"]')
            check("editar streamer: modal abre com nome atual",
                  prefilled == "DJ Audit", prefilled)
            pg.fill('#form-streamer input[name="display_name"]', "DJ Audit Editado")
            pg.click("#save-streamer")
            pg.wait_for_timeout(1500)
            st, djs = api("GET", "/api/stations/1/streamers", TOKEN)
            dj = next((d for d in djs if d["id"] == DJ_ID), None)
            check("editar streamer: nome salvo no servidor",
                  dj and dj.get("display_name") == "DJ Audit Editado", dj)
        except Exception as e:
            check("editar streamer via UI", False, str(e)[:200])

        # 4. EDITAR ESTAÇÃO (página admin)
        try:
            nav("#/admin")
            open_modal('[data-edit-station="1"]')
            pg.fill('#form-station-admin textarea[name="description"]',
                    "Descrição auditada " + SUFFIX)
            pg.click('#form-station-admin button[type="submit"]')
            pg.wait_for_timeout(1500)
            check("editar estação: modal fecha após salvar",
                  pg.evaluate("!document.querySelector('#app-modal.show') && !document.querySelector('.modal-backdrop')"))
            st, s = api("GET", "/api/stations/1", TOKEN)
            check("editar estação: descrição salva no servidor",
                  ("Descrição auditada " + SUFFIX) in (s.get("description") or ""), s)
        except Exception as e:
            check("editar estação via UI", False, str(e)[:200])

        # 5. EDITAR PLAYLIST
        try:
            nav("#/station/1/playlists")
            open_modal(f'[data-edit-playlist="{PL_ID}"]')
            pg.fill('#form-playlist input[name="name"]', "Geral Audit " + SUFFIX)
            pg.click("#save-playlist")
            pg.wait_for_timeout(1500)
            st, pls = api("GET", "/api/stations/1/playlists", TOKEN)
            pl = next((x for x in pls if x["id"] == PL_ID), None)
            check("editar playlist: nome salvo no servidor",
                  pl and pl.get("name") == "Geral Audit " + SUFFIX, pl)
        except Exception as e:
            check("editar playlist via UI", False, str(e)[:200])

        # 6. EDITAR MOUNT
        try:
            nav("#/station/1/mounts")
            open_modal(f'[data-edit-mount="{MNT_ID}"]')
            pg.fill('#form-mount input[name="bitrate"]', "192")
            pg.click("#save-mount")
            pg.wait_for_timeout(1500)
            st, mnts = api("GET", "/api/stations/1/mounts", TOKEN)
            mn = next((x for x in mnts if x["id"] == MNT_ID), None)
            check("editar mount: bitrate salvo no servidor",
                  mn and mn.get("bitrate") == 192, mn)
        except Exception as e:
            check("editar mount via UI", False, str(e)[:200])

        # 6b. CRIAR + EDITAR STREAM HLS
        hls_id = None
        try:
            nav("#/station/1/hls")
            open_modal("#btn-new-hls")
            pg.fill('#form-hls input[name="name"]', "Audit Alta " + SUFFIX)
            pg.fill('#form-hls input[name="bitrate"]', "192")
            pg.click('#form-hls button[type="submit"]')
            pg.wait_for_timeout(1500)
            st, streams = api("GET", "/api/stations/1/hls-streams", TOKEN)
            hs = next((x for x in streams if x["name"] == "Audit Alta " + SUFFIX), None)
            hls_id = hs["id"] if hs else None
            check("criar stream HLS via UI: salvo no servidor",
                  bool(hs) and hs.get("bitrate") == 192, hs)
            if hls_id:
                nav("#/station/1/hls")
                open_modal(f'[data-edit-hls="{hls_id}"]')
                pg.fill('#form-hls input[name="bitrate"]', "96")
                pg.click('#form-hls button[type="submit"]')
                pg.wait_for_timeout(1500)
                st, streams = api("GET", "/api/stations/1/hls-streams", TOKEN)
                hs2 = next((x for x in streams if x["id"] == hls_id), None)
                check("editar stream HLS via UI: bitrate salvo no servidor",
                      hs2 and hs2.get("bitrate") == 96, hs2)
        except Exception as e:
            check("stream HLS via UI", False, str(e)[:200])

        # 7. SITE/APP: salvar conteúdo
        try:
            nav("#/station/1/site")
            pg.wait_for_selector("#sa-name", timeout=15000)
            pg.fill("#sa-name", "Rádio Audit " + SUFFIX)
            pg.click("#btn-save-config")
            pg.wait_for_timeout(1500)
            st, site = api("GET", "/api/stations/1/site", TOKEN)
            check("site/app: nome do conteúdo salvo no servidor",
                  (site.get("site_config") or {}).get("name") == "Rádio Audit " + SUFFIX,
                  site.get("site_config"))
        except Exception as e:
            check("site/app: salvar conteúdo via UI", False, str(e)[:200])

        # 8. SITE/APP: abas internas + upload de APK via UI
        try:
            nav("#/station/1/site")
            pg.wait_for_selector("#sa-subtabs", timeout=15000)
            pg.click('#sa-subtabs [data-sub="modelo"]')
            pg.wait_for_timeout(400)
            check("site/app: aba Modelo e cores abre",
                  pg.is_visible("#sa-pane-modelo")
                  and pg.is_visible("#sa-color1-pick"))
            pg.click('#sa-subtabs [data-sub="publicar"]')
            pg.wait_for_timeout(400)
            check("site/app: aba Publicar abre",
                  pg.is_visible("#sa-pane-publicar")
                  and pg.is_visible("#btn-publish"))
            # trocar para a aba App e enviar o APK
            pg.click("#tab-app")
            # o render é assíncrono: esperar o campo de APK (só existe no
            # App) provar que o render terminou, senão o clique na sub-aba
            # cai no DOM antigo e se perde.
            pg.wait_for_selector("#sa-apk-file", timeout=15000)
            pg.click('#sa-subtabs [data-sub="publicar"]')
            pg.wait_for_timeout(400)
            apk_path = "/tmp/audit-app.apk"
            Path(apk_path).write_bytes(b"PK\x03\x04FAKEAPK-AUDIT" + b"\x00" * 64)
            pg.set_input_files("#sa-apk-file", apk_path)
            pg.click("#btn-upload-apk")
            pg.wait_for_timeout(2000)
            st, site = api("GET", "/api/stations/1/site", TOKEN)
            check("site/app: APK enviado via UI aparece no servidor",
                  site.get("apk_filename") == "audit-app.apk", site)
            dl_req = urllib.request.Request(BASE + "/api/public/teste/apk")
            try:
                with urllib.request.urlopen(dl_req, timeout=15) as resp:
                    dl_status, dl_bytes = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                dl_status, dl_bytes = e.code, b""
            check("site/app: APK enviado baixa igual ao enviado",
                  dl_status == 200 and dl_bytes == Path(apk_path).read_bytes())
            st, s = api("GET", "/api/stations/1", TOKEN)
            check("site/app: botão Baixar APK aponta o arquivo enviado",
                  s.get("apk_pub_url") == "/api/public/teste/apk", s)
            pg.click('#sa-subtabs [data-sub="publicar"]')
            pg.wait_for_timeout(400)
            pg.click("#btn-del-apk")
            pg.wait_for_selector("#app-modal.show", timeout=5000)
            pg.wait_for_timeout(600)
            pg.click("#confirm-dlg-yes")
            pg.wait_for_timeout(2000)
            st, site = api("GET", "/api/stations/1/site", TOKEN)
            check("site/app: APK removido via UI some do servidor",
                  not site.get("apk_filename"), site)
        except Exception as e:
            check("site/app: upload de APK via UI", False, str(e)[:200])

        # 9. PRÉVIA: gerar, alternar celular/computador, abrir em tela cheia
        try:
            nav("#/station/1/site")
            pg.wait_for_selector("#btn-preview", timeout=15000)
            pg.click('#sa-subtabs [data-sub="publicar"]')
            pg.wait_for_timeout(400)
            pg.click("#btn-preview")
            pg.wait_for_selector("#sa-preview[src^='/site-preview/']", timeout=180000)
            pg.wait_for_timeout(1000)
            check("prévia: gera e carrega no iframe",
                  pg.evaluate("document.getElementById('sa-preview').src").startswith("http"))
            check("prévia: link tela cheia aponta a prévia",
                  "/site-preview/" in (pg.get_attribute("#btn-prev-full", "href") or ""))
            pg.click("#btn-prev-phone")
            pg.wait_for_timeout(400)
            check("prévia: modo celular estreita a moldura",
                  pg.evaluate("document.getElementById('sa-preview-frame').style.maxWidth") == "390px")
            pg.click("#btn-prev-desktop")
            pg.wait_for_timeout(400)
            check("prévia: modo computador volta a largura total",
                  pg.evaluate("document.getElementById('sa-preview-frame').style.maxWidth") == "100%")
            pg.click('#sa-subtabs [data-sub="conteudo"]')
            pg.wait_for_timeout(400)
            pg.click("#btn-goto-preview")
            pg.wait_for_timeout(400)
            check("prévia: botão Ver prévia leva à aba Publicar",
                  pg.is_visible("#sa-pane-publicar"))
        except Exception as e:
            check("prévia via UI", False, str(e)[:200])

        # 9. EXCLUIR USUÁRIO via UI (modal confirmDlg — o confirm() nativo
        # não abre em navegador headless e o botão não fazia nada na VPS)
        try:
            nav("#/admin")
            pg.locator(f'[data-del-user="{USER_ID}"]').first.wait_for(state="visible", timeout=15000)
            pg.locator(f'[data-del-user="{USER_ID}"]').first.click(timeout=10000)
            pg.wait_for_selector("#app-modal.show", timeout=5000)
            pg.wait_for_timeout(600)
            check("excluir usuário: modal de confirmação abre",
                  "Excluir este usuário?" in pg.inner_text("#app-modal-body"))
            pg.click("#confirm-dlg-yes")
            pg.wait_for_timeout(1500)
            st, _u = api("GET", f"/api/admin/users/{USER_ID}", TOKEN)
            check("excluir usuário: usuário some do servidor", st == 404, st)
        except Exception as e:
            check("excluir usuário via UI", False, str(e)[:200])

        check("zero erros de JS durante as edições",
              len(errors) == 0 and len(own_failures) == 0,
              (errors + own_failures)[:3])
        b.close()

    # --- cleanup: restaurar + apagar dados de teste ---
    if 'hls_id' in dir() and hls_id:
        api("DELETE", f"/api/hls-streams/{hls_id}", TOKEN)
    if PL_ID:
        api("PUT", f"/api/playlists/{PL_ID}", TOKEN, {"name": "Geral"})
    if MNT_ID:
        api("PUT", f"/api/mounts/{MNT_ID}", TOKEN, {"bitrate": 128})
    if DJ_ID:
        api("DELETE", f"/api/streamers/{DJ_ID}", TOKEN)
    if USER_ID:
        api("DELETE", f"/api/admin/users/{USER_ID}", TOKEN)
    if ROLE_ID:
        api("DELETE", f"/api/admin/roles/{ROLE_ID}", TOKEN)
    api("PUT", "/api/stations/1", TOKEN, {"description": ""})
    if orig_site_name is not None:
        st, site = api("GET", "/api/stations/1/site", TOKEN)
        cfg = site.get("site_config") or {}
        cfg["name"] = orig_site_name
        api("PUT", "/api/stations/1/site", TOKEN, {"site_config": cfg})
    print(f"\n{ok} OK, {fail} FALHARAM")
    if failures:
        print("Falhas:", failures)
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
