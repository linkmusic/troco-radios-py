import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste de SEGURANÇA do painel: usuário normal vs admin.
Verifica que nada vaza: sem token, usuário sem papel, usuário só-leitura
e usuário editor — cada um só vê e só mexe no que pode.
Uso: .venv/bin/python scripts/test_seguranca.py
"""
import json
import subprocess
import sys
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
        print(f"FALHOU - {name} | {str(detail)[:180]}")


def api(m, p, token=None, body=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + p, data=data, method=m)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            b = r.read()
            return r.status, (b if raw else json.loads(b.decode() or "{}"))
    except urllib.error.HTTPError as e:
        return e.code, (e.read() if raw else json.loads(e.read().decode() or "{}"))


def login(email, pw):
    _, b = api("POST", "/api/login", body={"email": email, "password": pw})
    return b.get("token") if isinstance(b, dict) else None


def main():
    ADM = login("admin@localhost", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
    if not ADM:
        print("FALHOU - login admin")
        return 1
    tmp = Path("/tmp")
    mp3 = tmp / "seg.mp3"
    if not mp3.exists():
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=5", "-y", str(mp3)],
                       check=True)

    # ---------- setup: estação 2 + usuários + papéis ----------
    _, st2 = api("POST", "/api/stations", ADM,
                 {"name": f"Seg Rádio 2 {SUFFIX}", "short_name": f"seg2{SUFFIX}"})
    SID2 = st2["id"]
    # mídia na estação 2 (para testes de acesso cruzado por id)
    import http.client
    def upload(sid, token, path):
        boundary = "----segtest"
        data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{path.name}\"\r\nContent-Type: audio/mpeg\r\n\r\n").encode()
        data += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            BASE + f"/api/stations/{sid}/media/upload", data=data, method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")
    st, m2 = upload(SID2, ADM, mp3)
    MEDIA2 = m2.get("id")
    _, pl2 = api("POST", f"/api/stations/{SID2}/playlists", ADM, {"name": "Pl2"})
    PL2 = pl2.get("id")

    def mk_user(email):
        _, u = api("POST", "/api/admin/users", ADM,
                   {"email": email, "name": email.split("@")[0], "password": "SenhaForte123"})
        return u["id"], login(email, "SenhaForte123")

    NOPAPEL_ID, NOPAPEL = mk_user(f"nopapel{SUFFIX}@seg.local")
    SOVISAO_ID, SOVISAO = mk_user(f"sovisao{SUFFIX}@seg.local")
    EDITOR_ID, EDITOR = mk_user(f"editor{SUFFIX}@seg.local")
    _, role_view = api("POST", "/api/admin/roles", ADM, {"name": f"SoLeitura{SUFFIX}"})
    _, role_edit = api("POST", "/api/admin/roles", ADM, {"name": f"Editor{SUFFIX}"})
    RV, RE = role_view["id"], role_edit["id"]
    api("POST", f"/api/admin/roles/{RV}/permissions", ADM,
        {"action_name": "view", "station_id": 1})
    api("POST", f"/api/admin/roles/{RE}/permissions", ADM,
        {"action_name": "edit", "station_id": 1})
    api("PUT", f"/api/admin/users/{SOVISAO_ID}", ADM, {"roles": [RV]})
    api("PUT", f"/api/admin/users/{EDITOR_ID}", ADM, {"roles": [RE]})

    # ---------- 1. admin como usuário sem papel -> tudo 403 ----------
    admin_paths = [
        ("GET", "/api/admin/users", None),
        ("POST", "/api/admin/users", {"email": "x@x.local", "name": "x", "password": "SenhaForte123"}),
        ("GET", "/api/admin/users/1", None),
        ("GET", "/api/admin/roles", None),
        ("POST", "/api/admin/roles", {"name": "Hacker"}),
        ("GET", "/api/admin/settings", None),
        ("PUT", "/api/admin/settings", {"site_name": "HACKEADO"}),
        ("GET", "/api/admin/backups", None),
        ("POST", "/api/admin/backup", {}),
        ("GET", "/api/admin/audit-log", None),
        ("GET", "/api/admin/api-keys", None),
        ("GET", "/api/admin/custom-fields", None),
        ("GET", "/api/admin/storage-locations", None),
        ("GET", "/api/admin/relays", None),
        ("GET", "/api/admin/debug", None),
        ("GET", "/api/admin/updates", None),
        ("GET", "/api/admin/sftp-status", None),
        ("GET", "/api/admin/geolite", None),
    ]
    bad = []
    for m, p, body in admin_paths:
        st, _ = api(m, p, NOPAPEL, body)
        if st != 403:
            bad.append(f"{m} {p} -> {st}")
    check("admin: sem papel leva 403 em tudo", not bad, "; ".join(bad))

    # ---------- 2. escritas na estação como sem papel -> 403 ----------
    _, listeners = api("GET", "/api/stations/1/listeners", ADM)
    LID = listeners[0]["id"] if listeners else 99999
    writes = [
        ("POST", "/api/stations", {"name": "X", "short_name": "x"}),
        ("PUT", "/api/stations/1", {"name": "HACKEADO"}),
        ("POST", "/api/stations/1/start", {}),
        ("POST", "/api/stations/1/restart", {}),
        ("POST", "/api/stations/1/hls", {"enabled": False}),
        ("POST", "/api/stations/1/clone", {}),
        ("PUT", "/api/stations/1/nowplaying", {"title": "HACKEADO"}),
        ("POST", "/api/stations/1/playlists", {"name": "Hacker"}),
        ("POST", "/api/stations/1/queue", {"media_id": 1}),
        ("POST", "/api/stations/1/streamers", {"username": "hacker", "password": "SenhaForte123"}),
        ("POST", "/api/stations/1/mounts", {"name": "/hacker.mp3", "bitrate": 128}),
        ("POST", "/api/stations/1/webhooks", {"name": "H", "type": "generic", "url": "https://example.com/x"}),
        ("POST", "/api/stations/1/remotes", {"name": "R", "url": "https://example.com/r.mp3", "type": "icecast"}),
        ("POST", "/api/stations/1/sftp", {"username": "hacker", "password": "SenhaForte123"}),
        ("PUT", "/api/stations/1/autodj", {"crossfade": 15}),
        ("PUT", "/api/stations/1/autodj-config", {"crossfade_seconds": 15}),
        ("POST", "/api/stations/1/media/folders", {"name": "hacker"}),
        ("POST", "/api/media/batch", {"do": "delete", "media_ids": [1]}),
        ("DELETE", "/api/media/1", None),
        ("PUT", "/api/media/1", {"title": "HACKEADO"}),
        ("POST", f"/api/playlists/{PL2}/apply", {"station_ids": [1]}),
        ("DELETE", f"/api/listeners/{LID}", None),
    ]
    bad = []
    for m, p, body in writes:
        st, b = api(m, p, NOPAPEL, body)
        if st != 403:
            bad.append(f"{m} {p} -> {st} {str(b)[:60]}")
    check("escritas: sem papel leva 403 em tudo", not bad, "; ".join(bad))

    # ---------- 3. leituras da estação como sem papel -> 403 ----------
    reads = [
        "/api/stations/1", "/api/stations/1/media", "/api/stations/1/playlists",
        "/api/stations/1/mounts", "/api/stations/1/webhooks", "/api/stations/1/streamers",
        "/api/stations/1/sftp", "/api/stations/1/stats", "/api/stations/1/logs",
        "/api/stations/1/recordings", "/api/stations/1/queue", "/api/stations/1/requests",
        "/api/stations/1/listeners", "/api/stations/1/branding", "/api/stations/1/autodj",
        "/api/stations/1/autodj-config", "/api/stations/1/history", "/api/stations/1/schedule",
        "/api/stations/1/remotes", "/api/stations/1/fallback",
        f"/api/media/{MEDIA2}/download", f"/api/playlists/{PL2}/media",
        f"/api/playlists/{PL2}/schedule", "/api/stations/1/media/duplicates",
        "/api/stations/1/media/unassigned", "/api/stations/1/media/folders",
        "/api/stations/1/media/playlists", "/api/stations/1/playlist-folders",
        "/api/stations/1/playlist-groups", "/api/stations/1/reports/soundexchange",
    ]
    bad = []
    for p in reads:
        st, _ = api("GET", p, NOPAPEL)
        if st != 403:
            bad.append(f"{p} -> {st}")
    check("leituras: sem papel leva 403 em tudo", not bad, "; ".join(bad))

    # lista de estações filtrada: sem papel vê zero
    st, lst = api("GET", "/api/stations", NOPAPEL)
    check("lista de estações: sem papel vê zero", st == 200 and lst == [], lst)

    # ---------- 4. sem token -> 401 nas internas, 200 nas públicas ----------
    need_401 = [
        "/api/stations/1/media", "/api/stations/1/webhooks", "/api/stations/1/sftp",
        "/api/stations/1/stats", "/api/stations/1/mounts", "/api/stations/1/streamers",
        "/api/stations/1/remotes", "/api/stations/1/playlists", "/api/stations/1/schedule",
        "/api/stations/1/history", "/api/stations/1/listeners", "/api/stations/1/recordings",
        "/api/me", "/api/admin/users", "/api/stations",
        f"/api/media/{MEDIA2}/download",
    ]
    bad = []
    for p in need_401:
        st, _ = api("GET", p)
        if st != 401:
            bad.append(f"{p} -> {st}")
    st, _ = api("DELETE", f"/api/listeners/{LID}")
    if st != 401:
        bad.append(f"DELETE listener sem token -> {st}")
    check("sem token: internas dão 401", not bad, "; ".join(bad))

    pub_ok = [
        ("/api/health", 200), ("/api/stations/1/nowplaying", 200),
        ("/api/public/teste", 200), ("/api/stations/1/status", 200),
        ("/api/branding", 200),
    ]
    bad = []
    for p, want in pub_ok:
        st, _ = api("GET", p)
        if st != want:
            bad.append(f"{p} -> {st} (queria {want})")
    # logo/arte/waveform são públicos; 404 só diz que o arquivo não existe
    for p in ("/api/stations/1/logo", "/api/media/1/art", "/api/media/1/waveform"):
        st, _ = api("GET", p, raw=True)
        if st in (401, 403):
            bad.append(f"{p} -> {st} (não devia pedir login)")
    check("sem token: públicas continuam abertas", not bad, "; ".join(bad))
    # stream é infinito: NÃO ler o corpo todo (r.read() nunca volta);
    # só abre, lê 4 KB e fecha
    try:
        req = urllib.request.Request(BASE + "/stream/teste")
        with urllib.request.urlopen(req, timeout=15) as r:
            chunk = r.read(4096)
            st = r.status
    except urllib.error.HTTPError as e:
        st, chunk = e.code, b""
    check("sem token: stream continua aberto", st == 200 and len(chunk) > 0, st)
    st, _ = api("GET", "/hls/teste/stream.m3u8", raw=True)
    check("sem token: HLS continua aberto", st == 200, st)

    # ---------- 5. só-leitura na estação 1 ----------
    st, lst = api("GET", "/api/stations", SOVISAO)
    check("só-leitura: lista só a estação 1",
          st == 200 and [s["short_name"] for s in lst] == ["teste"], lst)
    st, m = api("GET", "/api/stations/1/media", SOVISAO)
    check("só-leitura: lê mídia da estação 1", st == 200 and isinstance(m, list), st)
    st, w = api("GET", "/api/stations/1/webhooks", SOVISAO)
    check("só-leitura: lê webhooks da estação 1", st == 200, st)
    st, _ = api("POST", "/api/stations/1/playlists", SOVISAO, {"name": "X"})
    check("só-leitura: NÃO cria playlist", st == 403, st)
    st, _ = api("PUT", "/api/stations/1/nowplaying", SOVISAO, {"title": "X"})
    check("só-leitura: NÃO muda nowplaying", st == 403, st)
    st, _ = api("DELETE", "/api/media/1", SOVISAO)
    check("só-leitura: NÃO apaga mídia", st == 403, st)
    st, _ = api("GET", f"/api/stations/{SID2}/media", SOVISAO)
    check("só-leitura: NÃO lê estação 2", st == 403, st)
    st, _ = api("GET", "/api/admin/users", SOVISAO)
    check("só-leitura: NÃO abre admin", st == 403, st)

    # ---------- 6. editor na estação 1 ----------
    st, pl = api("POST", "/api/stations/1/playlists", EDITOR, {"name": f"PlEditor{SUFFIX}"})
    pled = pl.get("id") if st == 200 else None
    check("editor: cria playlist na estação 1", st == 200, (st, pl))
    st, _ = api("POST", "/api/stations/1/queue", EDITOR, {"media_id": 1})
    check("editor: coloca na fila (ao vivo)", st == 200, st)
    st, _ = api("PUT", "/api/stations/1/nowplaying", EDITOR, {"title": "Editor testando", "artist": "Teste"})
    check("editor: muda nowplaying (ao vivo)", st == 200, st)
    st, _ = api("POST", f"/api/stations/{SID2}/playlists", EDITOR, {"name": "X"})
    check("editor: NÃO cria playlist na estação 2", st == 403, st)
    st, _ = api("DELETE", f"/api/media/{MEDIA2}", EDITOR)
    check("editor: NÃO apaga mídia da estação 2", st == 403, st)
    st, _ = api("GET", f"/api/media/{MEDIA2}/download", EDITOR)
    check("editor: NÃO baixa mídia da estação 2", st == 403, st)
    st, _ = api("POST", f"/api/playlists/{PL2}/apply", EDITOR, {"station_ids": [1]})
    check("editor: NÃO aplica playlist da estação 2", st == 403, st)
    st, _ = api("GET", "/api/admin/settings", EDITOR)
    check("editor: NÃO abre admin", st == 403, st)
    if pled:
        api("DELETE", f"/api/playlists/{pled}", EDITOR)
    st, q = api("GET", "/api/stations/1/queue", EDITOR)
    for item in q:
        if item.get("media_id") == 1 and item.get("title") == "Teste Ao Vivo":
            api("DELETE", f"/api/queue/{item['id']}", EDITOR)

    # ---------- 7. auto-escalação ----------
    st, _ = api("PUT", f"/api/admin/users/{NOPAPEL_ID}", NOPAPEL, {"is_admin": 1})
    check("auto-escalação: não vira admin pelo endpoint de usuário", st == 403, st)
    st, _ = api("POST", "/api/admin/roles", NOPAPEL, {"name": "Hacker"})
    check("auto-escalação: não cria papel", st == 403, st)
    st, me = api("PUT", "/api/account/profile", NOPAPEL,
                 {"name": "Normal", "email": f"nopapel{SUFFIX}@seg.local", "is_admin": 1})
    st2, me2 = api("GET", "/api/me", NOPAPEL)
    check("auto-escalação: perfil não vira admin",
          me2.get("is_admin") is not True, me2)
    # token inválido / sem token
    st, _ = api("GET", "/api/me", "token-invalido-123")
    check("token inválido dá 401", st == 401, st)
    st, _ = api("GET", "/api/me")
    check("sem token no /api/me dá 401", st == 401, st)
    # chave de API de usuário normal não abre admin
    _, key = api("POST", "/api/account/api-keys", NOPAPEL, {"name": "ChaveSeg"})
    st, _ = api("GET", "/api/admin/users", key.get("key") or key.get("token") or "x")
    check("chave de API normal não abre admin", st in (401, 403), st)
    if isinstance(key, dict) and key.get("id"):
        api("DELETE", f"/api/account/api-keys/{key['id']}", NOPAPEL)

    # título real de uma mídia da estação 1 (para as checagens de UI não
    # dependerem de um arquivo específico que pode não existir mais)
    _, mlist = api("GET", "/api/stations/1/media", SOVISAO)
    TITULO = (mlist[0].get("title") or mlist[0].get("filename")) if mlist else "musica3"

    # ---------- 8. UI como usuário sem papel ----------
    from playwright.sync_api import sync_playwright
    errors = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(BASE + "/")
        pg.wait_for_timeout(1200)
        pg.fill("#username", f"nopapel{SUFFIX}@seg.local")
        pg.fill("#password", "SenhaForte123")
        pg.click("button[type=submit]")
        # Espera o dashboard aparecer de verdade: esperar o "Carregando..."
        # sumir não basta, porque antes do spinner o #content está vazio
        # (o formulário de login fica noutro elemento) e a espera voltava
        # na hora, antes do dashboard renderizar.
        try:
            pg.wait_for_function(
                "document.querySelector('#content').innerText"
                ".includes('Nenhuma estação')",
                timeout=10000)
        except Exception:
            pass
        txt = pg.inner_text("#content")
        check("UI sem papel: dashboard sem estações",
              "Rádio Teste" not in txt and "Nenhuma estação" in txt, txt[:150])
        check("UI sem papel: sem botão Nova Estação",
              pg.locator("#btn-new-station").count() == 0)
        check("UI sem papel: sem menu Administração",
              pg.locator("#menu-admin-item:visible").count() == 0)
        pg.evaluate("location.hash = '#/admin'")
        pg.wait_for_timeout(1500)
        txt = pg.inner_text("#content")
        check("UI sem papel: #/admin mostra acesso restrito",
              "restrito" in txt.lower() and "Usuários" not in txt, txt[:150])
        pg.evaluate("location.hash = '#/station/1/media'")
        pg.wait_for_timeout(2500)
        txt = pg.inner_text("#content")
        check("UI sem papel: mídia da estação 1 não vaza",
              TITULO not in txt, txt[:150])
        # só-leitura vê a estação e a mídia
        pg2 = b.new_page()
        pg2.goto(BASE + "/")
        pg2.wait_for_timeout(1200)
        pg2.fill("#username", f"sovisao{SUFFIX}@seg.local")
        pg2.fill("#password", "SenhaForte123")
        pg2.click("button[type=submit]")
        pg2.wait_for_timeout(1800)
        txt = pg2.inner_text("#content")
        check("UI só-leitura: vê a estação 1",
              "Rádio Teste" in txt, txt[:150])
        pg2.evaluate("location.hash = '#/station/1/media'")
        pg2.wait_for_timeout(2500)
        txt = pg2.inner_text("#content")
        check("UI só-leitura: vê a mídia da estação 1",
              TITULO in txt, txt[:150])
        check("UI só-leitura: sem menu Administração",
              pg2.locator("#menu-admin-item:visible").count() == 0)
        pg2.close()
        check("zero erros de JS na UI de segurança", len(errors) == 0, errors[:2])
        b.close()

    # ---------- limpeza ----------
    for uid in (NOPAPEL_ID, SOVISAO_ID, EDITOR_ID):
        api("DELETE", f"/api/admin/users/{uid}", ADM)
    for rid in (RV, RE):
        api("DELETE", f"/api/admin/roles/{rid}", ADM)
    api("DELETE", f"/api/stations/{SID2}", ADM)
    subprocess.run(["rm", "-rf",
                    f"{ROOT}/data/stations/seg2{SUFFIX}"],
                   check=False)
    print(f"\n================ RESUMO SEGURANÇA ================")
    print(f"Total: {ok + fail} | OK: {ok} | Falhas: {fail}")
    if failures:
        print("Falhas:")
        for f in failures:
            print(f" - {f}")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
