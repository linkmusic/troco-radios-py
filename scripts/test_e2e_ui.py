import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste E2E de jornadas reais no painel (Playwright).
Cobre o que a varredura 51/51 NÃO cobre: criar estação, subir mídia,
criar playlist + agendamento, streamer, mount, usuário, backup, tocar a
página pública, WebDJ e navegação no celular — tudo clicando na interface.
Uso: .venv/bin/python scripts/test_e2e_ui.py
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
        print(f"FALHOU - {name} | {str(detail)[:200]}")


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
    # --- setup: token + arquivos de teste ---
    st, login = api("POST", "/api/login",
                    body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
    TOKEN = login.get("token") if isinstance(login, dict) else None
    if not TOKEN:
        print("FALHOU - login admin", login)
        return 1
    tmp = Path("/tmp")
    for name, freq in (("e2e1.mp3", 440), ("e2e2.mp3", 554)):
        p = tmp / name
        if not p.exists():
            subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi",
                            "-i", f"sine=frequency={freq}:duration=5",
                            "-y", str(p)], check=True)

    from playwright.sync_api import sync_playwright
    errors = []
    created_station = None
    created_user = None

    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        pg.on("pageerror", lambda e: errors.append(str(e)))

        def nav(hash_):
            errors.clear()
            pg.evaluate(f"location.hash = '{hash_}'")
            pg.wait_for_timeout(1200)

        def open_modal(btn, name):
            pg.locator(btn).first.wait_for(state="visible", timeout=15000)
            pg.locator(btn).first.click(timeout=10000)
            pg.wait_for_selector("#app-modal.show", timeout=5000)
            pg.wait_for_timeout(600)

        def close_modal():
            pg.evaluate("bootstrap.Modal.getInstance(document.getElementById('app-modal')).hide()")
            pg.locator("#app-modal.show").wait_for(state="detached", timeout=5000)
            pg.locator(".modal-backdrop").wait_for(state="detached", timeout=5000)

        # 1. Login — espera o dashboard aparecer (o tempo varia com a
        # carga do servidor; 1,5 s fixo falhava 3x seguidas sem ser bug).
        pg.goto(BASE + "/")
        pg.wait_for_timeout(1200)
        pg.fill("#username", "admin@localhost")
        pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
        pg.click("button[type=submit]")
        try:
            pg.locator("#content", has_text="Rádio Teste").wait_for(timeout=15000)
            login_ok = True
        except Exception:
            login_ok = False
        check("login via UI mostra o dashboard",
              login_ok, pg.inner_text("#content")[:150])

        # 2. Criar estação via UI
        try:
            open_modal("#btn-new-station", "nova estação")
            pg.fill("#form-new-station input[name='name']", f"E2E Rádio {SUFFIX}")
            pg.fill("#form-new-station input[name='short_name']", f"e2e{SUFFIX}")
            pg.click("#save-new-station")
            pg.wait_for_timeout(1500)
            st, stations = api("GET", "/api/stations", TOKEN)
            row = next((s for s in stations if s["short_name"] == f"e2e{SUFFIX}"), None)
            created_station = row["id"] if row else None
            check("criar estação via UI", bool(row), stations)
        except Exception as e:
            check("criar estação via UI", False, str(e)[:150])
        if not created_station:
            print("sem estação, abortando fluxos da estação")
            b.close()
            return 1
        SID = created_station
        S = f"#/station/{SID}/"

        # 3. Upload de 2 músicas via UI
        try:
            nav(S + "media")
            open_modal("#btn-upload", "upload")
            pg.locator("#form-upload input[name='file']").set_input_files(
                [str(tmp / "e2e1.mp3"), str(tmp / "e2e2.mp3")])
            pg.wait_for_timeout(800)
            check("upload lista 2 arquivos na fila",
                  pg.locator("#upload-list").inner_text().count("na fila") == 2)
            pg.click("#save-upload")
            pg.locator("#upload-list:has-text('✓ enviado')").first.wait_for(timeout=30000)
            pg.wait_for_timeout(1000)
            up_txt = pg.locator("#upload-list").inner_text()
            check("upload via UI: 2 músicas enviadas",
                  up_txt.count("✓ enviado") == 2, up_txt[:200])
            close_modal()
            pg.wait_for_timeout(1200)
            txt = pg.inner_text("#content")
            # a tabela mostra o TÍTULO (sem extensão): e2e1.mp3 vira "e2e1"
            check("upload via UI: músicas listadas na tabela",
                  "e2e1" in txt and "e2e2" in txt, txt[:200])
        except Exception as e:
            check("upload via UI", False, str(e)[:150])

        # 4. Criar playlist via UI
        try:
            nav(S + "playlists")
            open_modal("#btn-new-playlist", "nova playlist")
            pg.fill("#form-playlist input[name='name']", f"E2E Playlist {SUFFIX}")
            pg.click("#save-playlist")
            pg.wait_for_timeout(1500)
            st, pls = api("GET", f"/api/stations/{SID}/playlists", TOKEN)
            pl = next((x for x in pls if x["name"] == f"E2E Playlist {SUFFIX}"), None)
            check("criar playlist via UI", bool(pl), pls)
            pl_id = pl["id"] if pl else None
        except Exception as e:
            check("criar playlist via UI", False, str(e)[:150])
            pl_id = None

        # 5. Agendamento via UI (aba do formulário)
        if pl_id:
            try:
                nav(S + "playlists")
                pg.locator(f"[data-edit-playlist='{pl_id}']").first.click(timeout=10000)
                pg.wait_for_selector("#app-modal.show", timeout=5000)
                pg.wait_for_timeout(600)
                pg.locator("button:has-text('Agendamento')").first.click()
                pg.wait_for_timeout(500)
                pg.fill("#pl-sched-start", "00:00")
                pg.fill("#pl-sched-end", "23:59")
                pg.click("#pl-sched-add")
                pg.wait_for_timeout(800)
                lst = pg.locator("#pl-sched-list").inner_text()
                check("agendamento via UI: horário adicionado na lista",
                      "00:00" in lst and "23:59" in lst, lst[:150])
                pg.click("#save-playlist")
                pg.wait_for_timeout(1200)
                st, sched = api("GET", f"/api/playlists/{pl_id}/schedule", TOKEN)
                check("agendamento via UI: salvo no servidor",
                      isinstance(sched, list) and len(sched) == 1, sched)
                close_modal()
            except Exception as e:
                check("agendamento via UI", False, str(e)[:150])

        # 6. Streamer via UI
        try:
            nav(S + "streamers")
            open_modal("#btn-new-streamer", "novo streamer")
            pg.fill("#form-streamer input[name='username']", f"dje2e{SUFFIX}")
            pg.fill("#form-streamer input[name='password']", "SenhaForte123")
            pg.fill("#form-streamer input[name='display_name']", f"DJ E2E {SUFFIX}")
            pg.click("#save-streamer")
            pg.wait_for_timeout(1500)
            st, strs = api("GET", f"/api/stations/{SID}/streamers", TOKEN)
            check("criar streamer via UI",
                  any(s["username"] == f"dje2e{SUFFIX}" for s in strs), strs)
            txt = pg.inner_text("#content")
            check("streamer via UI: aparece na tabela",
                  f"dje2e{SUFFIX}" in txt, txt[:150])
            close_modal()
        except Exception as e:
            check("criar streamer via UI", False, str(e)[:150])

        # 7. Mount via UI
        try:
            nav(S + "mounts")
            open_modal("#btn-new-mount", "novo mount")
            pg.fill("#form-mount input[name='name']", f"/e2e{SUFFIX}.mp3")
            pg.fill("#form-mount input[name='bitrate']", "128")
            pg.click("#save-mount")
            pg.wait_for_timeout(1500)
            st, mounts = api("GET", f"/api/stations/{SID}/mounts", TOKEN)
            check("criar mount via UI",
                  any(m["name"] == f"/e2e{SUFFIX}.mp3" for m in mounts), mounts)
            close_modal()
        except Exception as e:
            check("criar mount via UI", False, str(e)[:150])

        # 8. Página pública: tocar de verdade
        try:
            pg.goto(BASE + "/public/teste")
            pg.wait_for_timeout(2000)
            txt = pg.inner_text("body")
            check("página pública carrega (nome + tocando agora)",
                  "Rádio Teste" in txt and ("Tocando" in txt or "Ao vivo" in txt or "Música" in txt), txt[:200])
            pg.click("#play-btn")
            # rádio ao vivo demora alguns segundos para sincronizar o MP3
            # no navegador; espera até 15 s pelo currentTime andar
            state = None
            for _ in range(15):
                pg.wait_for_timeout(1000)
                state = pg.evaluate("() => { const a = document.getElementById('player'); return {paused: a.paused, time: a.currentTime, ready: a.readyState}; }")
                if state["time"] > 0:
                    break
            check("página pública: áudio tocando de verdade",
                  state["paused"] is False and state["time"] > 0, state)
        except Exception as e:
            check("página pública: tocar", False, str(e)[:150])

        # 9. WebDJ carrega
        try:
            pg.goto(BASE + "/webdj/teste")
            pg.wait_for_timeout(2000)
            txt = pg.inner_text("body")
            check("WebDJ carrega (tela de login do DJ)",
                  "Transmita ao vivo" in txt and "Entre com a conta" in txt, txt[:200])
        except Exception as e:
            check("WebDJ carrega", False, str(e)[:150])

        # 10. Admin: criar usuário + backup via UI
        try:
            pg.goto(BASE + "/")
            pg.wait_for_timeout(1200)
            nav("#/admin")
            pg.locator("text=Relays Conectados").first.wait_for(state="visible", timeout=20000)
            open_modal("#btn-new-user", "novo usuário")
            pg.fill("#form-user input[name='email']", f"e2e{SUFFIX}@teste.local")
            pg.fill("#form-user input[name='name']", f"Usuário E2E {SUFFIX}")
            pg.fill("#form-user input[name='password']", "SenhaForte123")
            pg.locator("#form-user button[type='submit'], #save-user").first.click(timeout=5000)
            pg.wait_for_timeout(1500)
            st, users = api("GET", "/api/admin/users", TOKEN)
            u = next((x for x in users if x["email"] == f"e2e{SUFFIX}@teste.local"), None)
            created_user = u["id"] if u else None
            check("criar usuário via UI (admin)", bool(u), users)
            close_modal()
        except Exception as e:
            check("criar usuário via UI (admin)", False, str(e)[:150])
        try:
            pg.click("#btn-backup")
            pg.locator("text=azuracast_backup_").first.wait_for(state="visible", timeout=60000)
            check("criar backup via UI (admin)", True)
        except Exception as e:
            check("criar backup via UI (admin)", False, str(e)[:150])

        # 11. Celular: menu lateral + navegação
        try:
            pg2 = b.new_page(viewport={"width": 375, "height": 667})
            pg2.on("pageerror", lambda e: errors.append(str(e)))
            pg2.goto(BASE + "/")
            pg2.wait_for_timeout(1200)
            pg2.fill("#username", "admin@localhost")
            pg2.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
            pg2.click("button[type=submit]")
            pg2.wait_for_timeout(1500)
            # o hambúrguer só existe com uma estação aberta (sem estação
            # não há sidebar, igual ao AzuraCast original)
            pg2.evaluate("location.hash = '#/station/1/'")
            pg2.wait_for_timeout(1500)
            pg2.locator("#navbar-toggle").first.click(timeout=5000)
            pg2.wait_for_timeout(800)
            pg2.locator("#sidebar a[href*='playlists'], #sidebar-content a[href*='playlists']").first.click(timeout=5000)
            pg2.wait_for_timeout(1500)
            txt = pg2.inner_text("#content")
            check("celular: menu lateral navega para playlists",
                  "Playlists" in txt and len(txt) > 20, txt[:150])
            pg2.close()
        except Exception as e:
            check("celular: menu lateral", False, str(e)[:150])

        check("zero erros de JS durante os fluxos", len(errors) == 0, errors[:2])
        b.close()

    # --- limpeza ---
    if created_station:
        api("DELETE", f"/api/stations/{created_station}", TOKEN)
        subprocess.run(["rm", "-rf", f"{ROOT}/data/stations/e2e{SUFFIX}"],
                       check=False)
    if created_user:
        api("DELETE", f"/api/admin/users/{created_user}", TOKEN)
    print(f"\n================ RESUMO E2E ================")
    print(f"Total: {ok + fail} | OK: {ok} | Falhas: {fail}")
    if failures:
        print("Falhas:")
        for f in failures:
            print(f" - {f}")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
