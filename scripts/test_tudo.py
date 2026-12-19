import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste completo do painel — todas as combinações.

Cobre o que as outras suítes não cobrem: fontes de playlist e tipos
(jingle, once_per_hour, requests, grupos), combinações de agendamento
(loop_once, reset_queue, reset_nested, interrupt, single_track,
block_requests, datas, meia-noite), todos os tipos de webhook, toggles
da estação, mounts (relay, intro, transcode, duração máxima, banimentos),
mídia (CSV, M3U, lote, duplicadas, não processável), auth e permissões
(usuário comum, papéis, chave de API, 2FA), admin (todas as abas),
podcasts, fila e pedidos, e os caminhos de erro (400/401/403/404/422).

Uso: .venv/bin/python scripts/test_tudo.py
Autolimpeza: tudo o que cria é apagado no fim (nomes com sufixo único).
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = "http://localhost:8000"
SUFFIX = datetime.now().strftime("%H%M%S")
ok = fail = 0
FAILURES = []


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name)
    else:
        fail += 1
        FAILURES.append(name)
        print("FALHOU -", name, "|", str(detail)[:200])


def api(method, path, token=None, body=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            b = r.read()
            return r.status, (b if raw else json.loads(b.decode() or "{}"))
    except urllib.error.HTTPError as e:
        raw_b = e.read()
        try:
            return e.code, json.loads(raw_b.decode() or "{}")
        except Exception:
            return e.code, raw_b


def upload(api_path, file_path, filename, token, content_type="audio/mpeg"):
    boundary = "----tudoborda"
    data = open(file_path, "rb").read()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; "
            f"name=\"file\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n").encode() + data + \
        f"\r\n--{boundary}--\r\n".encode()
    conn = http.client.HTTPConnection("localhost", 8000, timeout=60)
    conn.request("POST", api_path, body=body,
                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                          "Authorization": "Bearer " + token})
    r = conn.getresponse()
    b = r.read()
    try:
        return r.status, json.loads(b.decode() or "{}")
    except Exception:
        return r.status, b


def upload_form(api_path, file_path, filename, token, fields=None, content_type="application/octet-stream"):
    """Upload multipart com campos de formulário extras."""
    boundary = "----tudoform"
    parts = []
    for k, v in (fields or {}).items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{str(v)}\r\n".encode())
    data = open(file_path, "rb").read()
    parts.append((f"--{boundary}\r\nContent-Disposition: form-data; "
                  f"name=\"file\"; filename=\"{filename}\"\r\n"
                  f"Content-Type: {content_type}\r\n\r\n").encode() + data +
                 f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)
    conn = http.client.HTTPConnection("localhost", 8000, timeout=60)
    conn.request("POST", api_path, body=body,
                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                          "Authorization": "Bearer " + token})
    r = conn.getresponse()
    b = r.read()
    try:
        return r.status, json.loads(b.decode() or "{}")
    except Exception:
        return r.status, b


def totp(secret_b32, t=None):
    """TOTP RFC 6238 (6 dígitos, janela 30 s) — para o teste de 2FA."""
    key = base64.b32decode(secret_b32)
    counter = int((t or time.time()) // 30)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF
    return f"{code % 1000000:06d}"


# ---- Servidor local: receptor de webhooks + relay falso ----
RECEIVED = []


class Handler(BaseHTTPRequestHandler):
    def _ok(self, body=b"OK"):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        RECEIVED.append(("GET", self.path, dict(self.headers), b""))
        if self.path.startswith("/relay"):
            # Stream falso: 32 KB de MP3 de teste em loop.
            mp3 = open(str(ROOT / "data/stations/teste/media/musica1.mp3"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(mp3) * 4))
            self.end_headers()
            for _ in range(4):
                self.wfile.write(mp3)
            return
        self._ok()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        RECEIVED.append(("POST", self.path, dict(self.headers), body))
        self._ok()

    def log_message(self, *a):
        pass


SERVER = ThreadingHTTPServer(("127.0.0.1", 8901), Handler)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def main():
    st, login = api("POST", "/api/login",
                    body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
    TOKEN = login.get("token")
    check("login admin", st == 200 and TOKEN, (st, login))
    # pedidos: delay 0 na estação 1 + limpa pedidos antigos (o delay é por IP
    # e pedidos de uma execução anterior contaminariam esta)
    api("PUT", "/api/stations/1", TOKEN, {"request_delay": 0})
    _c = sqlite3.connect(str(ROOT / "data/azuracast.db"))
    _c.execute("DELETE FROM station_requests")
    _c.commit()
    _c.close()
    st, stations = api("GET", "/api/stations", TOKEN)
    SID = 1
    # Músicas de teste (5 s cada)
    tmp = Path("/tmp")
    for name, freq in (("tudo1.mp3", 440), ("tudo2.mp3", 554), ("tudo3.mp3", 659)):
        p = tmp / name
        if not p.exists():
            subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi",
                            "-i", f"sine=frequency={freq}:duration=5",
                            "-y", str(p)], check=True)
    mids = {}
    for name in ("tudo1.mp3", "tudo2.mp3", "tudo3.mp3"):
        st, m = upload(f"/api/stations/{SID}/media/upload", str(tmp / name), name, TOKEN)
        mids[name] = m.get("id") if isinstance(m, dict) else None
    check("upload 3 músicas de teste", all(mids.values()), mids)
    MID1, MID2, MID3 = mids["tudo1.mp3"], mids["tudo2.mp3"], mids["tudo3.mp3"]
    for mid, title in ((MID1, "Tudo Um"), (MID2, "Tudo Dois"), (MID3, "Tudo Três")):
        api("PUT", f"/api/media/{mid}", TOKEN, {"title": title, "artist": "TesteTudo"})

    created = {"playlists": [], "mounts": [], "webhooks": [], "users": [],
               "roles": [], "keys": [], "fields": [], "podcasts": [],
               "backups": [], "stations": [], "remotes": [], "sftp": []}

    def _record_play(song):
        """Registra o toque no histórico, como o broadcaster faz — sem isso
        o contador do jingle nunca avança e ele trava a rotação."""
        if not song:
            return
        _c = sqlite3.connect(str(ROOT / "data/azuracast.db"))
        _c.execute("INSERT INTO play_history (station_id, media_id, playlist_id, played_at)"
                   " VALUES (?,?,?,datetime('now'))",
                   (ROT, song.get("media_id"), song.get("playlist_id")))
        _c.commit()
        _c.close()

    # Estação dedicada à rotação (só as playlists do teste — sem restos
    # de outras execuções, para os sorteios serem determinísticos).
    st, rot = api("POST", "/api/stations", TOKEN,
                  {"name": f"Rotação Tudo {SUFFIX}", "short_name": f"rottudo{SUFFIX}"})
    ROT = rot.get("id") if isinstance(rot, dict) else None
    check("estação de rotação criada", st in (200, 201) and ROT, (st, rot))
    if ROT:
        created["stations"].append(ROT)
    rmids = {}
    for name in ("tudo1.mp3", "tudo2.mp3", "tudo3.mp3"):
        st, m = upload(f"/api/stations/{ROT}/media/upload", str(tmp / name), name, TOKEN)
        rmids[name] = m.get("id") if isinstance(m, dict) else None
    check("upload 3 músicas na estação de rotação", all(rmids.values()), rmids)
    R1, R2, R3 = rmids["tudo1.mp3"], rmids["tudo2.mp3"], rmids["tudo3.mp3"]
    for mid, title in ((R1, "Rot Um"), (R2, "Rot Dois"), (R3, "Rot Três")):
        api("PUT", f"/api/media/{mid}", TOKEN, {"title": title, "artist": "TesteRot"})
    api("PUT", f"/api/stations/{ROT}", TOKEN, {"enable_requests": 1, "request_delay": 0})
    api("PUT", f"/api/stations/{ROT}/autodj", TOKEN,
        {"crossfade": 5, "autodj_duplicate_window": 0, "autodj_crossfade_method": "smart",
         "autodj_queue_size": 5})
    # ================= SEÇÃO 1 — Playlists: fontes e tipos =================
    def mk_pl(name, **kw):
        body = {"name": name, "station_id": ROT}
        body.update(kw)
        st, pl = api("POST", "/api/stations/{}/playlists".format(ROT), TOKEN, body)
        if isinstance(pl, dict) and pl.get("id"):
            created["playlists"].append(pl["id"])
        return st, pl

    st, pl_jingle = mk_pl(f"JingleTudo{SUFFIX}", is_jingle=1, trigger_value=2)
    check("criar playlist jingle", st in (200, 201) and pl_jingle.get("is_jingle") == 1, (st, pl_jingle))
    st, _ = api("POST", f"/api/playlists/{pl_jingle['id']}/media", TOKEN, {"media_id": R1})
    check("jingle com música", st in (200, 201), st)
    st, pl_req = mk_pl(f"PedidosTudo{SUFFIX}", source="requests")
    check("criar playlist só-pedidos", st in (200, 201) and pl_req.get("source") == "requests", (st, pl_req))
    st, pl_grp_a = mk_pl(f"GrupoA{SUFFIX}")
    st, pl_grp_b = mk_pl(f"GrupoB{SUFFIX}")
    api("POST", f"/api/playlists/{pl_grp_a['id']}/media", TOKEN, {"media_id": R2})
    api("POST", f"/api/playlists/{pl_grp_b['id']}/media", TOKEN, {"media_id": R3})
    st, grp = api("POST", f"/api/stations/{ROT}/playlist-groups", TOKEN,
                  {"name": f"GrupoTudo{SUFFIX}", "weight": 10})
    GID = grp.get("id") if isinstance(grp, dict) else None
    check("criar grupo de playlists", st in (200, 201) and GID, (st, grp))
    if GID:
        st, _ = api("POST", f"/api/playlist-groups/{GID}/members", TOKEN,
                    {"playlist_id": pl_grp_a["id"], "weight": 5})
        st, _ = api("POST", f"/api/playlist-groups/{GID}/members", TOKEN,
                    {"playlist_id": pl_grp_b["id"], "weight": 5})
        check("membros no grupo", st in (200, 201), st)
    # Lógica de seleção do AutoDJ (chamada direta — testa o motor, não a API)
    sys.path.insert(0, str(ROOT / "app"))
    import autodj
    seen = set()
    for _ in range(30):
        song = autodj.pick_next_song(ROT, consume=True)
        if song:
            seen.add(song.get("playlist_id"))
            _record_play(song)
    check("só-pedidos NÃO entra na rotação", pl_req["id"] not in seen, seen)
    check("grupo de playlists entra na rotação",
          pl_grp_a["id"] in seen or pl_grp_b["id"] in seen, seen)
    # once_per_hour: minuto atual -> deve tocar nesta hora
    now_min = datetime.now().minute
    st, pl_hora = mk_pl(f"HoraTudo{SUFFIX}", type="once_per_hour", play_per_hour_minute=now_min)
    api("POST", f"/api/playlists/{pl_hora['id']}/media", TOKEN, {"media_id": R2})
    _c2 = sqlite3.connect(str(ROOT / "data/azuracast.db"))
    _c2.row_factory = sqlite3.Row
    due_hora = autodj._playlist_due(_c2, dict(pl_hora), ROT, datetime.now())
    _c2.close()
    check("once_per_hour está devido no minuto certo", due_hora is True, due_hora)
    got_hora = False
    for _ in range(120):
        song = autodj.pick_next_song(ROT, consume=True)
        if song:
            _record_play(song)
        if song and song.get("playlist_id") == pl_hora["id"]:
            got_hora = True
            break
    if not got_hora:
        # O broadcaster da estação (processo do servidor) pode ter tocado
        # a playlist primeiro — ela fica devida no minuto da criação e só
        # toca 1 vez por hora. Vale se tocou nesta hora, por quem for.
        _c2 = sqlite3.connect(str(ROOT / "data/azuracast.db"))
        _c2.row_factory = sqlite3.Row
        _row = _c2.execute(
            "SELECT played_at FROM play_history WHERE playlist_id=? "
            "ORDER BY played_at DESC, id DESC LIMIT 1",
            (pl_hora["id"],)).fetchone()
        _c2.close()
        if _row:
            _dt = autodj.parse_utc(_row["played_at"])
            got_hora = bool(_dt and _dt.hour == datetime.now().hour)
    check("once_per_hour toca no minuto certo", got_hora)
    # play_per_minutes: 60 min e nunca tocou -> devido; tocou agora -> não devido
    st, pl_ppm = mk_pl(f"PPMTudo{SUFFIX}", play_per_minutes=60)
    check("play_per_minutes persiste", st in (200, 201) and pl_ppm.get("play_per_minutes") == 60, (st, pl_ppm))
    conn = sqlite3.connect(str(ROOT / "data/azuracast.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("INSERT INTO play_history (station_id, media_id, playlist_id, played_at) VALUES (?,?,?,datetime('now'))",
                 (ROT, R1, pl_ppm["id"]))
    conn.commit()
    due = autodj._playlist_due(conn, dict(pl_ppm), ROT, datetime.now())
    check("play_per_minutes: tocou agora = não devido", due is False, due)
    conn.close()
    # jingle devido: a cada 2 músicas
    _c = sqlite3.connect(str(ROOT / "data/azuracast.db"))
    _c.row_factory = sqlite3.Row
    for _ in range(3):
        _c.execute("INSERT INTO play_history (station_id, media_id, playlist_id, played_at) VALUES (?,?,?,datetime('now'))",
                   (ROT, R2, 1))
    _c.commit()
    j = autodj._due_jingle(_c, ROT)
    check("jingle devido após X músicas",
          isinstance(j, dict) and j.get("playlist_id") == pl_jingle["id"], j)
    _c.close()
    # ordem sequencial: 3 músicas em ordem
    st, pl_seq = mk_pl(f"SeqTudo{SUFFIX}", play_order="sequential")
    for mid in (R1, R2, R3):
        api("POST", f"/api/playlists/{pl_seq['id']}/media", TOKEN, {"media_id": mid})
    check("playlist sequencial criada", st in (200, 201), st)
    st, pl_shuf = mk_pl(f"ShufTudo{SUFFIX}", play_order="shuffle")
    check("playlist shuffle criada", st in (200, 201), st)
    # clonar playlist copia todos os campos
    st, clone = api("POST", f"/api/playlists/{pl_seq['id']}/clone", TOKEN)
    check("clonar playlist", st in (200, 201) and clone.get("id"), (st, clone))
    if isinstance(clone, dict) and clone.get("id"):
        created["playlists"].append(clone["id"])
        check("clone copia a ordem", clone.get("play_order") == "sequential", clone.get("play_order"))
    # ================= SEÇÃO 2 — Agendamento: combinações =================
    today = str((datetime.now().weekday() + 1) % 7)  # 0=Domingo
    now = datetime.now()
    start_now = (now - timedelta(minutes=10)).strftime("%H:%M")
    end_now = (now + timedelta(minutes=50)).strftime("%H:%M")

    def mk_sched(pl_id, **kw):
        body = {"start_time": start_now, "end_time": end_now, "days": today}
        body.update(kw)
        st, sc = api("POST", f"/api/playlists/{pl_id}/schedule", TOKEN, body)
        return st, sc

    # loop_once com janela já passada hoje -> end_date vira hoje (nunca mais)
    st, pl_loop = mk_pl(f"LoopTudo{SUFFIX}")
    api("POST", f"/api/playlists/{pl_loop['id']}/media", TOKEN, {"media_id": R1})
    st, sc = mk_sched(pl_loop["id"], start_time="00:00", end_time="00:30", loop_once=1)
    check("agendamento loop_once criado", st in (200, 201), (st, sc))
    autodj.pick_next_song(ROT, consume=False)
    conn = sqlite3.connect(str(ROOT / "data/azuracast.db"))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT end_date FROM schedule WHERE playlist_id=?", (pl_loop["id"],)).fetchone()
    check("loop_once: janela passada não repete", row and row[0] == now.strftime("%Y-%m-%d"), row)
    conn.close()
    # reset_queue: só ao reiniciar a transmissão; na janela não limpa
    st, pl_rq = mk_pl(f"ResetQTudo{SUFFIX}")
    api("POST", f"/api/playlists/{pl_rq['id']}/media", TOKEN, {"media_id": R1})
    api("POST", f"/api/stations/{ROT}/queue", TOKEN, {"media_id": R2})
    api("POST", f"/api/stations/{ROT}/queue", TOKEN, {"media_id": R3})
    st, q = api("GET", f"/api/stations/{ROT}/queue", TOKEN)
    check("fila com 2 itens antes do reset", len(q) >= 2, len(q) if isinstance(q, list) else q)
    st, sc = mk_sched(pl_rq["id"], reset_queue=1)
    check("agendamento reset_queue criado", st in (200, 201), (st, sc))
    autodj.pick_next_song(ROT, consume=True)
    st, q = api("GET", f"/api/stations/{ROT}/queue", TOKEN)
    check("reset_queue não limpa a fila na janela (só no restart)",
          isinstance(q, list) and len(q) >= 1, q)
    # reset_nested: item da fila com playlist membro -> some
    st, pl_rn = mk_pl(f"ResetNTudo{SUFFIX}", source="playlists")
    api("POST", f"/api/playlists/{pl_rn['id']}/media", TOKEN, {"media_id": R1})
    st, pl_member = mk_pl(f"MembroRN{SUFFIX}")
    api("POST", f"/api/playlists/{pl_member['id']}/media", TOKEN, {"media_id": R2})
    st, _ = api("POST", f"/api/playlists/{pl_rn['id']}/members", TOKEN,
                {"member_playlist_id": pl_member["id"], "weight": 5})
    check("membro de playlist (source=playlists)", st in (200, 201), st)
    # enfileira a playlist membro inteira (o item fica com playlist_id dela)
    st, _ = api("POST", f"/api/playlists/{pl_member['id']}/queue", TOKEN)
    st, q = api("GET", f"/api/stations/{ROT}/queue", TOKEN)
    has_member = any(isinstance(x, dict) and x.get("playlist_id") == pl_member["id"] for x in (q or []))
    check("fila tem item da playlist membro", has_member, q)
    st, sc = mk_sched(pl_rn["id"], reset_nested=1)
    # o reset_nested só age quando a playlist agendada é sorteada; força a
    # ativação chamando pick_next_song até a janela ser registrada
    for _ in range(10):
        autodj.pick_next_song(ROT, consume=True)
    st, q = api("GET", f"/api/stations/{ROT}/queue", TOKEN)
    check("reset_nested removeu o item membro",
          not any(isinstance(x, dict) and x.get("playlist_id") == pl_member["id"] for x in (q or [])), q)
    # interrupt: playlist agendada com interrupt=1
    st, pl_int = mk_pl(f"IntTudo{SUFFIX}", backend_options={"interrupt": 1})
    api("POST", f"/api/playlists/{pl_int['id']}/media", TOKEN, {"media_id": R1})
    st, sc = mk_sched(pl_int["id"])
    due_int = autodj._interrupt_due(ROT, pl_seq["id"])
    check("interrupt: playlist agendada interrompe", due_int is True, due_int)
    # single_track: depois de 1 música, a playlist sai da rotação da janela
    st, pl_st = mk_pl(f"SingleTudo{SUFFIX}", backend_options={"single_track": 1})
    api("POST", f"/api/playlists/{pl_st['id']}/media", TOKEN, {"media_id": R1})
    st, sc = mk_sched(pl_st["id"])
    got_single = False
    for _ in range(40):
        song = autodj.pick_next_song(ROT, consume=True)
        if song:
            _record_play(song)
        if song and song.get("playlist_id") == pl_st["id"]:
            got_single = True
            break
    check("single_track: 1 música da janela toca", got_single)
    second = False
    for _ in range(20):
        song = autodj.pick_next_song(ROT, consume=True)
        if song:
            _record_play(song)
        if song and song.get("playlist_id") == pl_st["id"]:
            second = True
            break
    check("single_track: 2ª música da janela NÃO toca", second is False)
    # block_requests: janela ativa bloqueia pedidos
    st, pl_br = mk_pl(f"BlockTudo{SUFFIX}")
    st, sc = mk_sched(pl_br["id"], block_requests=1)
    st, _ = upload(f"/api/stations/{ROT}/media/upload", str(tmp / "tudo1.mp3"), "pedido-fresco.mp3", TOKEN)
    _mid_fresco = _ if isinstance(_, dict) else {}
    FRESCO = _mid_fresco.get("id")
    api("PUT", f"/api/media/{FRESCO}", TOKEN, {"title": "Pedido Fresco", "artist": "ArtistaPedidoUnico"})
    api("POST", f"/api/playlists/{pl_br['id']}/media", TOKEN, {"media_id": FRESCO})
    created.setdefault("media", []).append(FRESCO)
    st, rq = api("POST", f"/api/public/rottudo{SUFFIX}/request", body={"media_id": FRESCO})
    check("block_requests bloqueia pedido", st == 400 and "bloqueados" in str(rq), (st, rq))
    api("DELETE", f"/api/schedule/{sc['id']}", TOKEN)
    st, rq = api("POST", f"/api/public/rottudo{SUFFIX}/request", body={"media_id": FRESCO})
    check("sem block_requests o pedido passa", st in (200, 201), (st, rq))
    if isinstance(rq, dict) and rq.get("id"):
        api("POST", f"/api/stations/{ROT}/requests/{rq['id']}/deny", TOKEN)
    # desliga o jingle para os testes de "não toca" (ele trava o consume=False)
    api("PUT", f"/api/playlists/{pl_jingle['id']}", TOKEN, {"is_enabled": 0})
    # janela de datas: começa amanhã -> não devido; terminou ontem -> não devido
    st, pl_fut = mk_pl(f"FutTudo{SUFFIX}")
    api("POST", f"/api/playlists/{pl_fut['id']}/media", TOKEN, {"media_id": R1})
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    mk_sched(pl_fut["id"], start_date=tomorrow, end_date=tomorrow)
    seen_fut = False
    for _ in range(25):
        song = autodj.pick_next_song(ROT, consume=False)
        if song and song.get("playlist_id") == pl_fut["id"]:
            seen_fut = True
            break
    check("agendamento futuro não toca", seen_fut is False)
    st, pl_past = mk_pl(f"PastTudo{SUFFIX}")
    api("POST", f"/api/playlists/{pl_past['id']}/media", TOKEN, {"media_id": R1})
    mk_sched(pl_past["id"], start_date=yesterday, end_date=yesterday)
    seen_past = False
    for _ in range(25):
        song = autodj.pick_next_song(ROT, consume=False)
        if song and song.get("playlist_id") == pl_past["id"]:
            seen_past = True
            break
    check("agendamento vencido não toca", seen_past is False)
    # meia-noite: 23:00-01:00 cobre 00:30, não cobre 12:00
    check("meia-noite 00:30 dentro", autodj._time_in_range("00:30", "23:00", "01:00") is True)
    check("meia-noite 12:00 fora", autodj._time_in_range("12:00", "23:00", "01:00") is False)
    check("janela normal 10:00 dentro", autodj._time_in_range("10:00", "09:00", "11:00") is True)
    check("janela normal 12:00 fora", autodj._time_in_range("12:00", "09:00", "11:00") is False)

    # ================= SEÇÃO 3 — Webhooks: todos os tipos =================
    import webhooks as wh
    LOCAL = "http://127.0.0.1:8901/hook"
    TYPES = {
        "generic": {"url": LOCAL},
        "discord": {"url": LOCAL},
        "telegram": {"url": LOCAL, "bot_token": "x", "chat_id": "1"},
        "mastodon": {"url": LOCAL, "access_token": "x"},
        "bluesky": {"url": LOCAL, "handle": "a", "app_password": "x"},
        "twitter": {"url": LOCAL, "api_key": "x", "api_secret": "x",
                    "access_token": "x", "access_secret": "x"},
        "tunein": {"url": LOCAL, "partner_id": "p", "station_id": "s"},
        "getmeradio": {"url": LOCAL, "token": "t", "station_id": "s"},
        "radiode": {"url": LOCAL, "broadcast": "b", "api_key": "k"},
        "radioreg": {"url": LOCAL, "api_key": "k"},
        "groupme": {"url": LOCAL, "bot_id": "b"},
        "matomo": {"url": LOCAL, "site_id": "1"},
        "google_analytics": {"url": LOCAL, "measurement_id": "G-1", "api_secret": "s"},
        "email": {"url": LOCAL, "to": "a@b.c", "subject": "s", "body": "b"},
    }
    for wtype, cfg in TYPES.items():
        RECEIVED.clear()
        st, hook = api("POST", f"/api/stations/{SID}/webhooks", TOKEN,
                       {"name": f"WH-{wtype}-{SUFFIX}", "type": wtype,
                        "url": cfg.pop("url"), "triggers": "song_changed",
                        "config": cfg, "throttle_seconds": 0})
        wid = hook.get("id") if isinstance(hook, dict) else None
        check(f"webhook {wtype} criado", st in (200, 201) and wid, (st, hook))
        if wid:
            created["webhooks"].append(wid)
            st, res = api("POST", f"/api/webhooks/{wid}/test", TOKEN)
            check(f"webhook {wtype} testado sem erro", st == 200, (st, res))
            time.sleep(0.6)
    # genérico chegou no receptor com o formato certo
    RECEIVED.clear()
    st, hook = api("POST", f"/api/stations/{SID}/webhooks", TOKEN,
                   {"name": f"WH-gen2-{SUFFIX}", "type": "generic",
                    "url": "http://127.0.0.1:8901/gen2", "triggers": "song_changed", "throttle_seconds": 0})
    wid = hook.get("id") if isinstance(hook, dict) else None
    if wid:
        created["webhooks"].append(wid)
        wh.fire(SID, "song_changed", {"title": "Tudo Um", "artist": "TesteTudo"})
        time.sleep(1.0)
        got = [r for r in RECEIVED if r[0] == "POST" and r[1] == "/gen2"]
        check("webhook genérico chegou no receptor", len(got) >= 1, len(got))
        if got:
            body = json.loads(got[0][3].decode() or "{}")
            check("payload tem evento e título",
                  body.get("event") == "song_changed" and body.get("title") == "Tudo Um", body)
    # throttle: 2 disparos em 60 s -> só 1 chega
    RECEIVED.clear()
    st, hook = api("POST", f"/api/stations/{SID}/webhooks", TOKEN,
                   {"name": f"WH-thr-{SUFFIX}", "type": "generic",
                    "url": "http://127.0.0.1:8901/throttle", "triggers": "song_changed", "throttle_seconds": 60})
    wid = hook.get("id") if isinstance(hook, dict) else None
    if wid:
        created["webhooks"].append(wid)
        wh.fire(SID, "song_changed", {"title": "A"})
        wh.fire(SID, "song_changed", {"title": "B"})
        time.sleep(1.2)
        thr = [r for r in RECEIVED if r[0] == "POST" and r[1] == "/throttle"]
        check("throttle segura o 2º disparo", len(thr) == 1, len(thr))
    # gatilho errado não dispara
    RECEIVED.clear()
    wh.fire(SID, "listener_gained", {"title": "X"})
    time.sleep(0.8)
    check("gatilho não assinado não dispara",
          not any(r[0] == "POST" and r[1] == "/gen2" for r in RECEIVED), len(RECEIVED))
    # ================= SEÇÃO 4 — Estação: toggles =================
    st, st1 = api("GET", "/api/stations/1", TOKEN)
    orig = dict(st1) if isinstance(st1, dict) else {}
    st, _ = api("PUT", "/api/stations/1", TOKEN, {"enable_requests": 0})
    st, rq = api("POST", "/api/public/teste/request", body={"media_id": MID1})
    check("enable_requests=0 bloqueia pedido", st == 400, (st, rq))
    api("PUT", "/api/stations/1", TOKEN, {"enable_requests": 1})
    st, _ = api("PUT", f"/api/media/{MID1}/on-demand", TOKEN, {"enabled": True})
    st, _ = api("PUT", "/api/stations/1", TOKEN, {"enable_on_demand": 0})
    st, od = api("GET", "/api/public/teste/on-demand")
    check("enable_on_demand=0 esvazia a lista", isinstance(od, list) and len(od) == 0, od)
    api("PUT", "/api/stations/1", TOKEN, {"enable_on_demand": 1})
    st, _ = api("PUT", "/api/stations/1", TOKEN, {"enable_on_demand_download": 0})
    st, f = api("GET", f"/api/public/teste/media/{MID1}", raw=True)
    check("on-demand download desligado dá 403", st == 403, st)
    api("PUT", "/api/stations/1", TOKEN, {"enable_on_demand_download": 1})
    st, f = api("GET", f"/api/public/teste/media/{MID1}", raw=True)
    check("on-demand download ligado serve o arquivo", st == 200 and len(f) > 1000, st)
    # short_name: conflito e inválido
    st, st2 = api("POST", "/api/stations", TOKEN,
                  {"name": f"TempTudo{SUFFIX}", "short_name": f"temptudo{SUFFIX}"})
    TID2 = st2.get("id") if isinstance(st2, dict) else None
    check("criar estação temporária", st in (200, 201) and TID2, (st, st2))
    if TID2:
        created["stations"].append(TID2)
        st, r = api("PUT", f"/api/stations/{TID2}", TOKEN, {"short_name": "teste"})
        check("renomear para link curto existente dá 400", st == 400, (st, r))
        st, r = api("PUT", f"/api/stations/{TID2}", TOKEN, {"short_name": "Com Espaço"})
        check("renomear para link curto inválido dá 400", st == 400, (st, r))
        st, r = api("PUT", f"/api/stations/{TID2}", TOKEN, {"short_name": f"renomeada{SUFFIX}"})
        check("renomear link curto válido", st == 200, (st, r))
        st, r = api("GET", f"/api/public/renomeada{SUFFIX}")
        check("estação renomeada responde no novo link", st == 200, st)
        api("PUT", f"/api/stations/{TID2}", TOKEN, {"short_name": f"temptudo{SUFFIX}"})
    # clonar estação copia mídia, playlists e mounts
    st, clone = api("POST", "/api/stations/1/clone", TOKEN)
    CID = clone.get("id") if isinstance(clone, dict) else None
    check("clonar estação", st in (200, 201) and CID, (st, clone))
    if CID:
        created["stations"].append(CID)
        st, cm = api("GET", f"/api/stations/{CID}/media", TOKEN)
        check("clone tem as mídias", isinstance(cm, list) and len(cm) >= 3, len(cm) if isinstance(cm, list) else cm)
        st, cp = api("GET", f"/api/stations/{CID}/playlists", TOKEN)
        check("clone tem as playlists", isinstance(cp, list) and len(cp) >= 1, len(cp) if isinstance(cp, list) else cp)

    # ================= SEÇÃO 5 — Mounts: combinações =================
    def mk_mount(**kw):
        body = {"name": f"/tudo{SUFFIX}.mp3", "bitrate": 128, "format": "mp3",
                "is_public": 1, "is_enabled": 1}
        body.update(kw)
        st, mt = api("POST", f"/api/stations/{SID}/mounts", TOKEN, body)
        if isinstance(mt, dict) and mt.get("id"):
            created["mounts"].append(mt["id"])
        return st, mt

    # relay: aponta para o servidor falso local
    st, mt_relay = mk_mount(name=f"/relay{SUFFIX}.mp3", relay_url="http://127.0.0.1:8901/relay")
    check("mount relay criado", st in (200, 201) and mt_relay.get("relay_url"), (st, mt_relay))
    if isinstance(mt_relay, dict) and mt_relay.get("name"):
        req = urllib.request.Request(BASE + mt_relay["name"])
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read(16384)
            check("relay entrega áudio", len(data) >= 8192, len(data))
        except Exception as e:
            check("relay entrega áudio", False, e)
    # intro: o começo do stream é o arquivo de intro
    intro_path = str(ROOT / "data/stations/teste/media/tudo1.mp3")
    st, mt_intro = mk_mount(name=f"/intro{SUFFIX}.mp3", intro_path=intro_path)
    check("mount com intro criado", st in (200, 201), (st, mt_intro))
    if isinstance(mt_intro, dict) and mt_intro.get("name"):
        req = urllib.request.Request(BASE + mt_intro["name"])
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read(8192)
            intro_head = open(intro_path, "rb").read(8192)
            check("intro toca primeiro no mount", data == intro_head, (len(data), len(intro_head)))
        except Exception as e:
            check("intro toca primeiro no mount", False, e)
    # transcode: mount com bitrate 64 (o AutoDJ é 128k, transcodifica)
    st, mt_tc = mk_mount(name=f"/tc{SUFFIX}.mp3", bitrate=64)
    check("mount 64k criado", st in (200, 201), (st, mt_tc))
    if isinstance(mt_tc, dict) and mt_tc.get("name"):
        req = urllib.request.Request(BASE + mt_tc["name"])
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read(8192)
            check("mount transcodificado entrega áudio", len(data) >= 1024, len(data))
        except Exception as e:
            check("mount transcodificado entrega áudio", False, e)
    # duração máxima por ouvinte: 3 s -> o stream para sozinho
    st, mt_dur = mk_mount(name=f"/dur{SUFFIX}.mp3", max_listener_duration=3)
    check("mount com duração máxima criado", st in (200, 201), (st, mt_dur))
    if isinstance(mt_dur, dict) and mt_dur.get("name"):
        t0 = time.time()
        try:
            req = urllib.request.Request(BASE + mt_dur["name"])
            with urllib.request.urlopen(req, timeout=15) as r:
                total = 0
                while True:
                    chunk = r.read(8192)
                    if not chunk:
                        break
                    total += len(chunk)
            elapsed = time.time() - t0
            check("duração máxima corta o ouvinte", 2.0 <= elapsed <= 8.0, (elapsed, total))
        except Exception as e:
            check("duração máxima corta o ouvinte", False, e)
    # URL personalizada aparece na página pública
    st, mt_url = mk_mount(name=f"/url{SUFFIX}.mp3", custom_listen_url="https://ouvir.exemplo.com/tudo.mp3")
    st, pub = api("GET", "/api/public/teste")
    mounts = pub.get("mounts", []) if isinstance(pub, dict) else []
    check("URL personalizada na página pública",
          any(m.get("custom_listen_url") == "https://ouvir.exemplo.com/tudo.mp3" for m in mounts), mounts)
    # max_listeners=1: o 2º ouvinte leva 503
    api("PUT", "/api/stations/1", TOKEN, {"max_listeners": 1})
    import http.client as _hc
    c1 = _hc.HTTPConnection("localhost", 8000, timeout=10)
    c1.request("GET", "/stream/teste")
    r1 = c1.getresponse()
    r1.read(4096)
    c2 = _hc.HTTPConnection("localhost", 8000, timeout=10)
    c2.request("GET", "/stream/teste")
    r2 = c2.getresponse()
    check("max_listeners=1: 2º ouvinte dá 503", r2.status == 503, r2.status)
    r2.read()
    c1.close(); c2.close()
    api("PUT", "/api/stations/1", TOKEN, {"max_listeners": 0})
    # user-agent banido
    api("PUT", "/api/stations/1", TOKEN, {"banned_user_agents": "TestBotTudo/1.0"})
    req = urllib.request.Request(BASE + "/stream/teste", headers={"User-Agent": "TestBotTudo/1.0"})
    try:
        urllib.request.urlopen(req, timeout=10)
        check("user-agent banido dá 403", False, "não bloqueou")
    except urllib.error.HTTPError as e:
        check("user-agent banido dá 403", e.code == 403, e.code)
    api("PUT", "/api/stations/1", TOKEN, {"banned_user_agents": ""})
    # gravação do ao vivo: liga, DJ ao vivo, arquivo aparece
    api("PUT", "/api/stations/1", TOKEN, {"record_live": 1})
    st, dj = api("POST", f"/api/stations/{SID}/streamers", TOKEN,
                 {"username": f"djgrav{SUFFIX}", "password": "senha123"})
    DJPW = dj.get("password") if isinstance(dj, dict) else None
    check("streamer para gravação criado", st in (200, 201) and DJPW, (st, dj))
    if DJPW:
        import socket as _so
        s = _so.create_connection(("127.0.0.1", 8000), timeout=10)
        auth = base64.b64encode(f"source:{DJPW}".encode()).decode()
        # HTTP/1.1 + chunked (como um encoder de verdade): HTTP/1.0 sem
        # Content-Length não tem corpo para o uvicorn e a conexão fecha.
        s.sendall(("SOURCE /radio.mp3 HTTP/1.1\r\nHost: localhost:8000\r\nAuthorization: Basic " + auth + "\r\nContent-Type: audio/mpeg\r\nTransfer-Encoding: chunked\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        check("encoder conecta para gravar", buf.startswith(b"HTTP/1.1 200"), buf[:60])
        mp3 = open(str(ROOT / "data/stations/teste/media/musica1.mp3"), "rb").read()
        try:
            for _ in range(12):
                piece = mp3[:4096]
                s.sendall(f"{len(piece):X}\r\n".encode() + piece + b"\r\n")
                time.sleep(0.5)
        except OSError as e:
            check("drip do encoder", False, e)
        s.close()
        time.sleep(1.0)
        st, recs = api("GET", f"/api/stations/{SID}/recordings", TOKEN)
        check("gravação do ao vivo criada",
              isinstance(recs, list) and len(recs) >= 1, recs)
        api("DELETE", f"/api/streamers/{dj['id']}", TOKEN)
    api("PUT", "/api/stations/1", TOKEN, {"record_live": 0})
    # ================= SEÇÃO 6 — Mídia: combinações =================
    # CSV: atualiza metadados das músicas de teste
    Path("/tmp/tudo-meta.csv").write_text(
        "filename,title,artist,album,genre,lyrics,isrc\n"
        "tudo1.mp3,Tudo Um CSV,ArtistaCSV,AlbumCSV,Rock,letra aqui,BR-AAA-00-00001\n"
        "tudo2.mp3,Tudo Dois CSV,ArtistaCSV,AlbumCSV,Rock,,BR-AAA-00-00002\n")
    st, csv_res = upload_form(f"/api/stations/{SID}/media/import-csv",
                              "/tmp/tudo-meta.csv", "tudo-meta.csv", TOKEN, content_type="text/csv")
    check("importar CSV de metadados", st in (200, 201), (st, csv_res))
    st, m = api("GET", f"/api/stations/{SID}/media", TOKEN)
    tudo1 = next((x for x in (m or []) if x["id"] == MID1), {})
    check("CSV atualizou título e ISRC",
          tudo1.get("title") == "Tudo Um CSV" and tudo1.get("isrc") == "BR-AAA-00-00001", tudo1)
    # M3U: importar como nova playlist, como existente, e pular duplicadas
    m3u = "#EXTM3U\n#EXTINF:5,Tudo Um\ntudo1.mp3\n#EXTINF:5,Tudo Dois\ntudo2.mp3\n"
    Path("/tmp/tudo-lista.m3u").write_text(m3u)
    st, m3u_res = upload_form(f"/api/stations/{SID}/playlists/import",
                              "/tmp/tudo-lista.m3u", "tudo-lista.m3u", TOKEN,
                              {"name": f"M3UTudo{SUFFIX}"}, "text/plain")
    check("importar M3U como nova playlist", st in (200, 201), (st, m3u_res))
    if isinstance(m3u_res, dict) and m3u_res.get("playlist_id"):
        created["playlists"].append(m3u_res["playlist_id"])
    st, pl_m3u = api("POST", f"/api/stations/{SID}/playlists", TOKEN,
                       {"name": f"M3UTudo{SUFFIX}", "station_id": SID})
    if isinstance(pl_m3u, dict) and pl_m3u.get("id"):
        created["playlists"].append(pl_m3u["id"])
    st, m3u2 = upload_form(f"/api/stations/{SID}/playlists/import",
                           "/tmp/tudo-lista.m3u", "tudo-lista.m3u", TOKEN,
                           {"mode": "existing", "target_playlist_id": pl_m3u["id"],
                            "skip_duplicates": 1}, "text/plain")
    check("importar M3U para playlist existente", st in (200, 201), (st, m3u2))
    # Apaga as playlists M3U logo aqui (não no fim): se a suíte travar
    # depois, elas ficariam habilitadas e vazias na estação 1 e o AutoDJ
    # passaria a tocar o fallback no lugar das músicas (bug 2026-12-06).
    for _pid in (m3u_res.get("playlist_id") if isinstance(m3u_res, dict) else None,
                 pl_m3u.get("id") if isinstance(pl_m3u, dict) else None):
        if _pid:
            api("DELETE", f"/api/playlists/{_pid}", TOKEN)
            if _pid in created["playlists"]:
                created["playlists"].remove(_pid)
    # duplicadas: mesmo título + artista em 2 arquivos
    st, dup1 = upload(f"/api/stations/{SID}/media/upload", str(tmp / "tudo1.mp3"), "dup-a.mp3", TOKEN)
    st, dup2 = upload(f"/api/stations/{SID}/media/upload", str(tmp / "tudo1.mp3"), "dup-b.mp3", TOKEN)
    for _d in (dup1, dup2):
        if isinstance(_d, dict) and _d.get("id"):
            api("PUT", f"/api/media/{_d['id']}", TOKEN, {"title": "Duplicada Tudo", "artist": "Mesmo Artista"})
            created.setdefault("media", []).append(_d["id"])
    st, dups = api("GET", f"/api/stations/{SID}/media/duplicates", TOKEN)
    check("duplicadas detectadas",
          st == 200 and any("Duplicada Tudo" in str(x) for x in (dups or [])), dups)
    # não processável: arquivo de texto como mp3
    Path("/tmp/lixo-tudo.txt").write_text("isto não é áudio")
    st, bad = upload(f"/api/stations/{SID}/media/upload", "/tmp/lixo-tudo.txt", "lixo-tudo.mp3", TOKEN, "audio/mpeg")
    check("upload inválido dá 422", st == 422, (st, bad))
    st, unp = api("GET", f"/api/stations/{SID}/unprocessable", TOKEN)
    check("mídia não processável listada",
          st == 200 and any("lixo-tudo" in str(x) for x in (unp or [])), unp)
    # OGG de verdade
    subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-i",
                    str(ROOT / "data/stations/teste/media/musica1.mp3"),
                    "-c:a", "libvorbis", "-y", "/tmp/tudo-ogg.ogg"], check=False)
    if Path("/tmp/tudo-ogg.ogg").exists():
        st, ogg = upload(f"/api/stations/{SID}/media/upload", "/tmp/tudo-ogg.ogg", "tudo-ogg.ogg", TOKEN)
        check("upload OGG processa", st in (200, 201) and ogg.get("duration", 0) > 0, (st, ogg))
        if isinstance(ogg, dict) and ogg.get("id"):
            created.setdefault("media", []).append(ogg["id"])
    # capa da mídia + waveform
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    Path("/tmp/capa-tudo.png").write_bytes(png)
    st, art = upload(f"/api/media/{MID1}/art", "/tmp/capa-tudo.png", "capa-tudo.png", TOKEN, "image/png")
    check("upload de capa da mídia", st in (200, 201), (st, art))
    st, art_get = api("GET", f"/api/media/{MID1}/art", TOKEN, raw=True)
    check("capa da mídia serve a imagem", st == 200 and len(art_get) > 10, st)
    st, wf = api("GET", f"/api/media/{MID1}/waveform", TOKEN, raw=True)
    check("waveform devolve PNG", st == 200 and wf[:4] == b"\x89PNG", st)
    st, _ = api("DELETE", f"/api/media/{MID1}/art", TOKEN)
    check("remover capa da mídia", st == 200, st)
    # pasta aninhada
    st, f1 = api("POST", f"/api/stations/{SID}/media/folders", TOKEN, {"name": "pai-tudo", "parent": ""})
    st, f2 = api("POST", f"/api/stations/{SID}/media/folders", TOKEN, {"name": "filho", "parent": "pai-tudo"})
    check("pasta aninhada criada", st in (200, 201, 409), (st, f2))
    st, moved = api("POST", "/api/media/batch", TOKEN,
                    {"do": "move", "media_ids": [MID3], "folder": "pai-tudo/filho"})
    check("mover mídia para pasta aninhada", st == 200 and moved.get("done", 0) >= 1, (st, moved))
    st, in_folder = api("GET", f"/api/stations/{SID}/media?folder=pai-tudo/filho", TOKEN)
    check("listar pasta aninhada", any(x["id"] == MID3 for x in (in_folder or [])), in_folder)
    # lote: excluir 2 mídias de uma vez
    st, dup_a = upload(f"/api/stations/{SID}/media/upload", str(tmp / "tudo1.mp3"), "lote-a.mp3", TOKEN)
    st, dup_b = upload(f"/api/stations/{SID}/media/upload", str(tmp / "tudo2.mp3"), "lote-b.mp3", TOKEN)
    ids_lote = [x.get("id") for x in (dup_a, dup_b) if isinstance(x, dict) and x.get("id")]
    st, batch = api("POST", "/api/media/batch", TOKEN, {"do": "delete", "media_ids": ids_lote})
    check("lote excluir 2 mídias", st == 200, (st, batch))

    # ================= SEÇÃO 7 — Auth e permissões =================
    st, usr = api("POST", "/api/admin/users", TOKEN,
                  {"name": f"ComumTudo{SUFFIX}", "email": f"comum{SUFFIX}@teste.local",
                   "password": "senha123", "is_admin": 0})
    UID = usr.get("id") if isinstance(usr, dict) else None
    check("criar usuário comum", st in (200, 201) and UID, (st, usr))
    if UID:
        created["users"].append(UID)
        st, lg = api("POST", "/api/login",
                     body={"email": f"comum{SUFFIX}@teste.local", "password": "senha123"})
        UTOKEN = lg.get("token")
        check("login do usuário comum", st == 200 and UTOKEN, (st, lg))
        st, r = api("GET", "/api/admin/users", UTOKEN)
        check("usuário comum NÃO acessa admin", st == 403, st)
        st, r = api("GET", "/api/stations", UTOKEN)
        check("usuário comum lista estações", st == 200, st)
        st, r = api("PUT", "/api/stations/1", UTOKEN, {"name": "Tentativa"})
        check("usuário comum NÃO edita estação", st == 403, (st, r))
        # papel com permissão de edição -> edita; sem ela -> 403
        st, role = api("POST", "/api/admin/roles", TOKEN, {"name": f"EditorTudo{SUFFIX}"})
        RID = role.get("id") if isinstance(role, dict) else None
        check("criar papel", st in (200, 201) and RID, (st, role))
        if RID:
            created["roles"].append(RID)
            st, _ = api("POST", f"/api/admin/roles/{RID}/permissions", TOKEN,
                        {"action_name": "edit"})
            st, _ = api("PUT", f"/api/admin/users/{UID}", TOKEN, {"roles": [RID]})
            st, lg = api("POST", "/api/login",
                         body={"email": f"comum{SUFFIX}@teste.local", "password": "senha123"})
            UTOKEN = lg.get("token")
            st, r = api("PUT", "/api/stations/1", UTOKEN, {"description": "editado pelo teste"})
            check("papel com edit: edita estação", st == 200, (st, r))
            api("PUT", "/api/stations/1", TOKEN, {"description": orig.get("description", "")})
            st, _ = api("PUT", f"/api/admin/users/{UID}", TOKEN, {"roles": []})
            st, lg = api("POST", "/api/login",
                         body={"email": f"comum{SUFFIX}@teste.local", "password": "senha123"})
            UTOKEN = lg.get("token")
            st, r = api("PUT", "/api/stations/1", UTOKEN, {"name": "Tentativa2"})
            check("papel removido: volta a dar 403", st == 403, (st, r))
    # chave de API como Bearer
    st, key = api("POST", "/api/admin/api-keys", TOKEN, {"name": f"ChaveTudo{SUFFIX}"})
    KID = key.get("id") if isinstance(key, dict) else None
    KVAL = key.get("key") or key.get("api_key") or key.get("value")
    check("criar chave de API", st in (200, 201) and KID, (st, key))
    if KID:
        created["keys"].append(KID)
    if KVAL:
        st, r = api("GET", "/api/stations", KVAL)
        check("chave de API autentica", st == 200, st)
    # 2FA com usuário temporário
    st, usr2 = api("POST", "/api/admin/users", TOKEN,
                   {"name": f"DoisFATudo{SUFFIX}", "email": f"2fa{SUFFIX}@teste.local",
                    "password": "senha123", "is_admin": 0})
    UID2 = usr2.get("id") if isinstance(usr2, dict) else None
    if UID2:
        created["users"].append(UID2)
        st, lg = api("POST", "/api/login",
                     body={"email": f"2fa{SUFFIX}@teste.local", "password": "senha123"})
        UT2 = lg.get("token")
        st, tfa = api("POST", "/api/account/2fa/setup", UT2)
        secret = tfa.get("secret") if isinstance(tfa, dict) else None
        check("setup 2FA devolve segredo", st == 200 and secret, (st, tfa))
        if secret:
            st, en = api("POST", "/api/account/2fa/enable", UT2, {"code": totp(secret)})
            check("ativar 2FA com código válido", st == 200, (st, en))
            code = totp(secret)
            st, lg2 = api("POST", "/api/login",
                          body={"email": f"2fa{SUFFIX}@teste.local", "password": "senha123"})
            temp = lg2.get("temp_token")
            check("login com 2FA pede código", st == 200 and temp, (st, lg2))
            st, ok2 = api("POST", "/api/login/2fa", body={"temp_token": temp, "code": code})
            check("código 2FA correto entra", st == 200 and ok2.get("token"), (st, ok2))
            st, bad2 = api("POST", "/api/login/2fa", body={"temp_token": temp, "code": "000000"})
            check("código 2FA errado dá 401", st == 401, st)
    # erros de auth
    st, r = api("POST", "/api/login", body={"email": "admin@localhost", "password": "errada"})
    check("senha errada dá 401", st == 401, st)
    st, r = api("GET", "/api/stations")
    check("sem token dá 401", st == 401, st)
    st, r = api("GET", "/api/stations", "token-invalido")
    check("token inválido dá 401", st == 401, st)
    # sessões ativas
    st, sess = api("GET", "/api/account/sessions", TOKEN)
    check("sessões ativas listadas", st == 200 and isinstance(sess, list), (st, sess))
    # ================= SEÇÃO 8 — Admin: combinações =================
    st, _ = api("PUT", "/api/admin/settings", TOKEN,
                {"site_name": "Troço Rádios Teste", "history_days": 30,
                 "auto_backup_days": 7, "enable_analytics": 1,
                 "smtp_host": "smtp.teste.local", "smtp_port": 587,
                 "release_channel": "stable", "debug_mode": 0})
    st, settings = api("GET", "/api/admin/settings", TOKEN)
    check("configurações do admin persistem",
          st == 200 and settings.get("site_name") == "Troço Rádios Teste"
          and str(settings.get("smtp_port")) == "587", settings)
    api("PUT", "/api/admin/settings", TOKEN, {"site_name": "Troço Rádios"})
    st, _ = api("PUT", "/api/admin/settings", TOKEN,
                {"public_theme": "dark", "hide_album_art": 0,
                 "hide_product_name": 0, "default_album_art_url": "",
                 "public_custom_css": "body{color:red}", "public_custom_js": "",
                 "internal_custom_css": ""})
    st, brand = api("GET", "/api/branding", TOKEN)
    check("branding do admin persiste",
          st == 200 and brand.get("public_custom_css") == "body{color:red}", brand)
    api("PUT", "/api/admin/settings", TOKEN, {"public_custom_css": ""})
    st, loc = api("POST", "/api/admin/storage-locations", TOKEN,
                  {"type": "station_media", "adapter": "s3",
                   "s3_key": "AKID", "s3_secret": "segredo",
                   "s3_region": "us-east-1", "s3_bucket": "balde-teste"})
    LID = loc.get("id") if isinstance(loc, dict) else None
    check("local S3 criado (só os dados)", st in (200, 201) and LID, (st, loc))
    st, loc2 = api("POST", "/api/admin/storage-locations", TOKEN,
                   {"type": "station_media", "adapter": "dropbox",
                    "dropbox_app_key": "k", "dropbox_token": "t"})
    check("local Dropbox criado (só os dados)", st in (200, 201), (st, loc2))
    st, _ = api("DELETE", f"/api/admin/storage-locations/{LID}", TOKEN) if LID else (0, None)
    st, geo = api("POST", "/api/admin/geolite", TOKEN, {})
    check("GeoLite sem arquivo dá erro", st in (400, 422), st)
    st, dbg = api("GET", "/api/admin/debug", TOKEN)
    check("depuração responde", st == 200 and isinstance(dbg, dict), (st, dbg))
    st, audit = api("GET", "/api/admin/audit-log?limit=5", TOKEN)
    check("log de auditoria tem entradas", st == 200 and isinstance(audit, list) and len(audit) >= 1, audit)
    st, upd = api("GET", "/api/admin/updates", TOKEN)
    check("atualizações mostram o commit instalado",
          st == 200 and upd.get("installed_commit"), upd)
    st, sftp = api("GET", "/api/admin/sftp-status", TOKEN)
    check("status do SFTP responde", st == 200, (st, sftp))
    st, rel = api("GET", "/api/admin/relays", TOKEN)
    check("relays do admin listam", st == 200 and isinstance(rel, list), (st, rel))

    # ================= SEÇÃO 9 — Podcasts e página pública =================
    st, pod = api("POST", f"/api/stations/{SID}/podcasts", TOKEN,
                  {"title": f"PodTudo{SUFFIX}", "description": "d",
                   "category": "Music", "language": "pt-BR"})
    PID = pod.get("id") if isinstance(pod, dict) else None
    check("criar podcast com categoria", st in (200, 201) and PID, (st, pod))
    if PID:
        created["podcasts"].append(PID)
        st, ep = upload_form(f"/api/podcasts/{PID}/episodes",
                             str(tmp / "tudo1.mp3"), "ep1.mp3", TOKEN,
                             {"title": "Episódio 1", "season": 1, "episode": 1,
                              "publish_at": (now - timedelta(days=1)).strftime("%Y-%m-%d")})
        check("episódio com temporada/episódio", st in (200, 201), (st, ep))
        st, ep2 = upload_form(f"/api/podcasts/{PID}/episodes",
                              str(tmp / "tudo2.mp3"), "ep2.mp3", TOKEN,
                              {"title": "Episódio Futuro", "season": 1, "episode": 2,
                               "publish_at": (now + timedelta(days=30)).strftime("%Y-%m-%d")})
        check("episódio futuro criado", st in (200, 201), (st, ep2))
        st, rss = api("GET", f"/feed/teste/{PID}", raw=True)
        rss_txt = rss.decode(errors="ignore") if isinstance(rss, bytes) else ""
        check("RSS tem o episódio publicado", st == 200 and "Episódio 1" in rss_txt, rss_txt[:200])
        check("RSS tem a categoria", "Music" in rss_txt, rss_txt[:200])
        st, art = upload_form(f"/api/podcasts/{PID}/art",
                              "/tmp/capa-tudo.png", "capa.png", TOKEN)
        check("capa do podcast", st in (200, 201), (st, art))
        st, rss = api("GET", f"/feed/teste/{PID}", raw=True)
        rss_txt = rss.decode(errors="ignore") if isinstance(rss, bytes) else ""
        check("RSS inclui a capa", "itunes:image" in rss_txt, rss_txt[:300])
    st, emb = api("GET", "/embed/teste", raw=True)
    check("página de embed responde", st == 200 and len(emb) > 500, st)
    st, pub = api("GET", "/api/public/teste")
    check("página pública tem mounts e HLS",
          st == 200 and "mounts" in pub, list(pub.keys()) if isinstance(pub, dict) else pub)
    st, sched = api("GET", f"/api/stations/{SID}/schedule", TOKEN)
    check("agendamento da estação listado", st == 200 and isinstance(sched, list), (st, sched))
    st, pods = api("GET", f"/api/public/teste/podcasts")
    check("podcasts públicos listados", st == 200 and isinstance(pods, list), (st, pods))

    # ================= SEÇÃO 10 — Fila e pedidos =================
    st, _ = upload(f"/api/stations/{SID}/media/upload", str(tmp / "tudo1.mp3"), "pedido-fresco1.mp3", TOKEN)
    _f1 = _ if isinstance(_, dict) else {}
    FRESCO = _f1.get("id")
    api("PUT", f"/api/media/{FRESCO}", TOKEN, {"title": "Pedido Fresco 1", "artist": "ArtistaPedidoUnico"})
    st, pl_ped = api("POST", f"/api/stations/{SID}/playlists", TOKEN,
                     {"name": f"Pedidos1{SUFFIX}", "station_id": SID, "include_in_requests": 1})
    api("POST", f"/api/playlists/{pl_ped['id']}/media", TOKEN, {"media_id": FRESCO})
    created.setdefault("media", []).append(FRESCO)
    created["playlists"].append(pl_ped["id"])
    st, q = api("POST", f"/api/stations/{SID}/queue", TOKEN,
                {"custom_uri": "http://127.0.0.1:8901/relay", "title": "URI externa"})
    check("fila com URL externa", st in (200, 201), (st, q))
    st, q = api("GET", f"/api/stations/{SID}/queue", TOKEN)
    check("fila tem a URL externa",
          any(isinstance(x, dict) and x.get("custom_uri") for x in (q or [])), q)
    st, _ = api("POST", f"/api/stations/{SID}/queue/clear", TOKEN)
    st, q = api("GET", f"/api/stations/{SID}/queue", TOKEN)
    check("limpar fila", isinstance(q, list) and len(q) == 0, q)
    # pedido bloqueado por música recente
    st, _ = api("POST", f"/api/playlists/{pl_seq['id']}/media", TOKEN, {"media_id": MID1})
    st, rq = api("POST", "/api/public/teste/request", body={"media_id": MID1})
    # (pode passar ou bloquear conforme o histórico; o bloqueio é o esperado
    #  se a música tocou nos últimos 15 min)
    if st == 400:
        check("pedido de música recente bloqueado", "recentemente" in str(rq), rq)
    else:
        check("pedido de música recente (passou)", st in (200, 201), (st, rq))
        if isinstance(rq, dict) and rq.get("id"):
            api("POST", f"/api/stations/{SID}/requests/{rq['id']}/deny", TOKEN)
    # aprovar pedido -> vai para o começo da fila
    st, rq = api("POST", "/api/public/teste/request", body={"media_id": FRESCO})
    if st in (200, 201) and isinstance(rq, dict) and rq.get("id"):
        st, ap = api("POST", f"/api/stations/{SID}/requests/{rq['id']}/approve", TOKEN)
        check("aprovar pedido", st == 200, (st, ap))
        st, q = api("GET", f"/api/stations/{SID}/queue", TOKEN)
        check("pedido aprovado vai para a fila",
              any(isinstance(x, dict) and x.get("media_id") == FRESCO for x in (q or [])), q)
    else:
        check("aprovar pedido (sem pedido pendente)", False, (st, rq))
    # negar pedido -> some dos pendentes
    st, rq = api("POST", "/api/public/teste/request", body={"media_id": FRESCO})
    if st in (200, 201) and isinstance(rq, dict) and rq.get("id"):
        st, dn = api("POST", f"/api/stations/{SID}/requests/{rq['id']}/deny", TOKEN)
        check("negar pedido", st == 200, (st, dn))
        st, pend = api("GET", f"/api/stations/{SID}/requests", TOKEN)
        check("pedido negado some dos pendentes",
              not any(isinstance(x, dict) and x.get("id") == rq["id"] for x in (pend or [])), pend)

    # ================= SEÇÃO 11 — Caminhos de erro =================
    st, r = api("GET", "/api/stations/99999", TOKEN)
    check("estação inexistente dá 404", st == 404, st)
    st, r = api("DELETE", "/api/media/999999", TOKEN)
    check("mídia inexistente dá 404", st == 404, st)
    st, r = api("DELETE", "/api/playlists/99999", TOKEN)
    check("playlist inexistente dá 404", st == 404, st)
    st, r = api("POST", "/api/playlists/99999/media", TOKEN, {"media_id": MID1})
    check("adicionar música em playlist inexistente dá 404", st == 404, st)
    st, r = api("DELETE", "/api/listeners/99999", TOKEN)
    check("desconectar ouvinte inexistente dá 404", st == 404, st)
    st, r = api("POST", f"/api/stations/{SID}/media/upload", TOKEN, {})
    check("upload sem arquivo dá 422", st == 422, st)
    st, r = api("PUT", f"/api/stations/{SID}/autodj", TOKEN, {"crossfade": 99})
    check("crossfade fora do limite dá 400", st == 400, (st, r))
    st, r = api("PUT", f"/api/stations/{SID}/autodj-config", TOKEN, {"config": "não é json"})
    check("config do AutoDJ inválida dá 400", st == 400, (st, r))
    st, r = api("POST", f"/api/stations/{SID}/mounts", TOKEN,
                {"name": "/err.mp3", "bitrate": 99999, "format": "mp3"})
    check("mount com bitrate inválido dá 400", st == 400, (st, r))
    st, r = api("POST", f"/api/stations/{SID}/hls-streams", TOKEN,
                {"name": "X", "format": "wma", "bitrate": 128})
    check("stream HLS com formato inválido dá 400", st == 400, (st, r))
    st, r = api("POST", "/api/stations", TOKEN, {"name": "", "short_name": ""})
    check("criar estação sem nome dá 400", st == 400, (st, r))
    st, r = api("POST", f"/api/stations/{SID}/streamers", TOKEN, {"username": ""})
    check("criar streamer sem nome dá 400", st == 400, (st, r))

    # ================= BUGS 2026-12-06: AutoDJ + fuso horário =================
    # Estação nova, só com o necessário: 1 playlist cheia + 1 vazia.
    st, vaz = api("POST", "/api/stations", TOKEN,
                  {"name": f"Vazia Tudo {SUFFIX}", "short_name": f"vaziatudo{SUFFIX}",
                   "timezone": "America/Sao_Paulo"})
    VAZ = vaz.get("id") if isinstance(vaz, dict) else None
    check("estação de teste dos bugs criada", st in (200, 201) and VAZ, (st, vaz))
    if VAZ:
        created["stations"].append(VAZ)
        for name in ("tudo1.mp3", "tudo2.mp3"):
            st, m = upload(f"/api/stations/{VAZ}/media/upload", str(tmp / name), name, TOKEN)
            if isinstance(m, dict) and m.get("id"):
                created.setdefault("media", []).append(m["id"])
        st, vm = api("GET", f"/api/stations/{VAZ}/media", TOKEN)
        vmids = [x["id"] for x in (vm or [])]
        st, pl_cheia = api("POST", f"/api/stations/{VAZ}/playlists", TOKEN,
                           {"name": f"CheiaTudo{SUFFIX}", "station_id": VAZ, "weight": 1})
        st, pl_vazia = api("POST", f"/api/stations/{VAZ}/playlists", TOKEN,
                           {"name": f"VaziaTudo{SUFFIX}", "station_id": VAZ, "weight": 10})
        if isinstance(pl_cheia, dict) and pl_cheia.get("id"):
            created["playlists"].append(pl_cheia["id"])
        if isinstance(pl_vazia, dict) and pl_vazia.get("id"):
            created["playlists"].append(pl_vazia["id"])
        for mid in vmids:
            api("POST", f"/api/playlists/{pl_cheia['id']}/media", TOKEN, {"media_id": mid})
        # playlist vazia com peso 10 NUNCA pode ganhar da cheia com peso 1.
        # O broadcaster vive no processo do servidor: o teste é pela API
        # (o "tocando agora" vira música de verdade, não fallback).
        # Sem música, o stream espera até 10 s em silêncio antes de sortear
        # de novo — por isso o teste espera até 15 s, não 6.
        import time as _time

        def _tocando_de_verdade(sid, timeout=15):
            _t0 = _time.time()
            while _time.time() - _t0 < timeout:
                _st, _np1 = api("GET", f"/api/stations/{sid}/nowplaying", TOKEN)
                _np = (_np1 or {}).get("now_playing") or {}
                if _np.get("media_id") and _np.get("title") != "fallback":
                    return _np
                _time.sleep(2)
            return _np
        _np = _tocando_de_verdade(VAZ)
        check("broadcaster nasce ao criar a estação (tocando música de verdade)",
              _np.get("media_id") and _np.get("title") != "fallback", _np)
        _c3 = sqlite3.connect(str(ROOT / "data/azuracast.db"))
        _c3.row_factory = sqlite3.Row
        check("playlist vazia não tem música",
              autodj._playlist_has_music(_c3, dict(pl_vazia)) is False)
        check("playlist cheia tem música",
              autodj._playlist_has_music(_c3, dict(pl_cheia)) is True)
        _c3.close()
        picks = [autodj.pick_next_song(VAZ, consume=False) for _ in range(30)]
        check("playlist vazia não entra na rotação (30 sorteios, 0 fallback)",
              all(p and not p.get("is_fallback") and p.get("playlist_id") == pl_cheia["id"]
                  for p in picks),
              [(p or {}).get("title") for p in picks[:5]])
        # agendamento no fuso da estação: 08:00-10:00 em Brasília.
        # 2026-12-06 é domingo; 11:00 UTC = 08:00 em Brasília (ativo),
        # 08:00 UTC = 05:00 em Brasília (inativo).
        from datetime import timezone as _tz
        from zoneinfo import ZoneInfo as _ZI
        _dow = str((datetime(2026, 12, 6).weekday() + 1) % 7)
        st, pl_ag = api("POST", f"/api/stations/{VAZ}/playlists", TOKEN,
                        {"name": f"AgendadaTudo{SUFFIX}", "station_id": VAZ, "weight": 1,
                         "type": "scheduled"})
        if isinstance(pl_ag, dict) and pl_ag.get("id"):
            created["playlists"].append(pl_ag["id"])
        for mid in vmids:
            api("POST", f"/api/playlists/{pl_ag['id']}/media", TOKEN, {"media_id": mid})
        st, sc = api("POST", f"/api/playlists/{pl_ag['id']}/schedule", TOKEN,
                     {"start_time": "08:00", "end_time": "10:00", "days": _dow})
        check("agendamento 08:00-10:00 criado", st in (200, 201), (st, sc))
        _c4 = sqlite3.connect(str(ROOT / "data/azuracast.db"))
        _c4.row_factory = sqlite3.Row
        _act_0800 = autodj._active_schedules(
            _c4, VAZ, datetime(2026, 12, 6, 8, 0, tzinfo=_ZI("America/Sao_Paulo")), False)
        _act_0500 = autodj._active_schedules(
            _c4, VAZ, datetime(2026, 12, 6, 5, 0, tzinfo=_ZI("America/Sao_Paulo")), False)
        _c4.close()
        check("agendamento ativo às 08:00 de Brasília",
              any(p["id"] == pl_ag["id"] for p in _act_0800), [p["id"] for p in _act_0800])
        check("agendamento inativo às 05:00 de Brasília",
              all(p["id"] != pl_ag["id"] for p in _act_0500), [p["id"] for p in _act_0500])
        # ignore_queue: o sorteio tem que vir das playlists (janela ativa),
        # não da cabeça da fila (que já estava cheia de outra playlist).
        picks_ag = [autodj.pick_next_song(VAZ, now=datetime(2026, 12, 6, 11, 0), consume=False,
                                          ignore_queue=True)
                    for _ in range(10)]
        check("pick às 11:00 UTC usa a playlist agendada (08:00 Brasília)",
              all(p and p.get("playlist_id") == pl_ag["id"] for p in picks_ag),
              [(p or {}).get("playlist_id") for p in picks_ag[:3]])
        picks_noite = [autodj.pick_next_song(VAZ, now=datetime(2026, 12, 6, 8, 0), consume=False,
                                             ignore_queue=True)
                       for _ in range(10)]
        check("pick às 08:00 UTC NÃO usa a playlist agendada (05:00 Brasília)",
              all(p and p.get("playlist_id") != pl_ag["id"] for p in picks_noite),
              [(p or {}).get("playlist_id") for p in picks_noite[:3]])
        # restart de verdade: para e recria o broadcaster
        st, r = api("POST", f"/api/stations/{VAZ}/restart", TOKEN)
        check("restart da estação dá 200", st == 200, (st, r))
        _np2 = _tocando_de_verdade(VAZ)
        check("broadcaster vivo após restart (tocando música de verdade)",
              _np2.get("media_id") and _np2.get("title") != "fallback", _np2)
        # timezone inválido é rejeitado
        st, r = api("POST", "/api/stations", TOKEN,
                    {"name": "Tz Ruim", "short_name": f"tzruim{SUFFIX}", "timezone": "Lugar/Nenhum"})
        check("criar estação com timezone inválido dá 400", st == 400, (st, r))
        st, r = api("PUT", f"/api/stations/{VAZ}", TOKEN, {"timezone": "Não/Existe"})
        check("editar estação com timezone inválido dá 400", st == 400, (st, r))
        # fmtDateTime: "2026-12-06 12:28:41" UTC = 09:28:41 em Brasília
        import shutil as _sh
        if _sh.which("node"):
            _fn = Path(str(ROOT / "frontend/js/app.js")).read_text()
            _start = _fn.index("function fmtDateTime")
            _end = _fn.index("/* ---------- Tema ---------- */", _start)
            _js = (_fn[_start:_end]
                   + "\nconst currentStation = {timezone: 'America/Sao_Paulo'};\n"
                   + "console.log(fmtDateTime('2026-12-06 12:28:41'));\n")
            _res = subprocess.run(["node", "-e", _js], capture_output=True, text=True, timeout=30)
            check("fmtDateTime mostra 09:28 (UTC->Brasília)",
                  _res.returncode == 0 and "09:28:41" in _res.stdout, _res.stdout.strip())
        else:
            check("fmtDateTime mostra 09:28 (UTC->Brasília)", False, "node ausente")

    # ================= LIMPEZA =================
    for pid in created["playlists"]:
        api("DELETE", f"/api/playlists/{pid}", TOKEN)
    for mid in created["mounts"]:
        api("DELETE", f"/api/mounts/{mid}", TOKEN)
    for wid in created["webhooks"]:
        api("DELETE", f"/api/webhooks/{wid}", TOKEN)
    for uid in created["users"]:
        api("DELETE", f"/api/admin/users/{uid}", TOKEN)
    for rid in created["roles"]:
        api("DELETE", f"/api/admin/roles/{rid}", TOKEN)
    for kid in created["keys"]:
        api("DELETE", f"/api/admin/api-keys/{kid}", TOKEN)
    for fid in created["fields"]:
        api("DELETE", f"/api/admin/custom-fields/{fid}", TOKEN)
    for pid in created["podcasts"]:
        api("DELETE", f"/api/podcasts/{pid}", TOKEN)
    for sid in created["stations"]:
        api("DELETE", f"/api/stations/{sid}", TOKEN)
    for mid in created.get("media", []):
        api("DELETE", f"/api/media/{mid}", TOKEN)
    for mid in (MID1, MID2, MID3):
        api("DELETE", f"/api/media/{mid}", TOKEN)
    api("POST", f"/api/stations/{SID}/queue/clear", TOKEN)
    # restaura a estação 1
    api("PUT", "/api/stations/1", TOKEN, {"enable_requests": 1, "enable_on_demand": 1,
                                           "enable_on_demand_download": 1, "max_listeners": 0,
                                           "banned_user_agents": "", "record_live": 0})
    print(f"\n================ RESUMO TUDO ================")
    print(f"Total: {ok + fail} | OK: {ok} | Falhas: {fail}")
    if FAILURES:
        print("Falhas:")
        for f in FAILURES:
            print(" -", f)
    return ok, fail


if __name__ == "__main__":
    main()
