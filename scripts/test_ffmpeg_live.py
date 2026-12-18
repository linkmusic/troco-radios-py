import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Transmissão ao vivo com um programa de verdade (FFmpeg como encoder
Icecast, mesmo protocolo SOURCE do BUTT/Mixxx): cria um DJ temporário,
transmite para a porta 8001, confere que o painel entra ao vivo e volta
ao AutoDJ ao desconectar, e apaga o DJ temporário.

Uso: .venv/bin/python scripts/test_ffmpeg_live.py (servidor no ar)
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = "http://localhost:8000"
ok = fail = 0
FAILURES = []
FF = None
DJ_ID = None
TOKEN = None


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name, flush=True)
    else:
        fail += 1
        FAILURES.append(name)
        print("FALHOU -", name, "|", str(detail)[:300], flush=True)


def req(method, path, body=None):
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, headers=headers,
                               method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


def nowplaying():
    st, body = req("GET", "/api/nowplaying/teste")
    return json.loads(body) if st == 200 else {}


def cleanup():
    global FF
    if FF is not None:
        FF.terminate()
        try:
            FF.wait(timeout=5)
        except subprocess.TimeoutExpired:
            FF.kill()
        FF = None
    if DJ_ID:
        req("DELETE", f"/api/station/1/streamer/{DJ_ID}")


try:
    data = json.dumps({"email": "admin@localhost",
                       "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode()
    r = urllib.request.Request(
        BASE + "/api/login", data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(r, timeout=20) as resp:
        TOKEN = json.loads(resp.read())["token"]

    # DJ temporário com senha conhecida.
    st, body = req("POST", "/api/station/1/streamers", {
        "streamer_username": "ffmpegbot",
        "streamer_password": "TempDj123!",
        "display_name": "Teste FFmpeg",
        "is_active": True,
    })
    dj = json.loads(body) if st in (200, 201) else {}
    DJ_ID = dj.get("id")
    check("DJ temporário criado", st in (200, 201) and DJ_ID,
          (st, body[:200]))
    pw = dj.get("streamer_password") or "TempDj123!"

    # Senha errada tem que ser recusada (401) antes do teste bom.
    bad = subprocess.run(
        ["ffmpeg", "-v", "error", "-re", "-t", "3",
         "-i", "data/stations/teste/media/musica1.mp3",
         "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3",
         f"icecast://ffmpegbot:errada@127.0.0.1:8001/radio.mp3"],
        capture_output=True, text=True, timeout=30)
    check("Senha errada: encoder não conecta",
          bad.returncode != 0, bad.stderr[-200:])

    # Transmissão de verdade com o FFmpeg (loop do mp3).
    FF = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-re", "-stream_loop", "-1",
         "-i", "data/stations/teste/media/musica1.mp3",
         "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3",
         f"icecast://ffmpegbot:{pw}@127.0.0.1:8001/radio.mp3"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    live = False
    for _ in range(12):
        time.sleep(1)
        np = nowplaying()
        live = bool((np.get("live") or {}).get("is_live"))
        if live:
            break
    check("FFmpeg ao vivo: painel mostra DJ ao vivo", live,
          json.dumps(nowplaying().get("live"))[:200])
    st, body = req("GET", "/api/station/1/streamers")
    streamers = json.loads(body) if st == 200 else {}
    rows = streamers.get("rows") or streamers if isinstance(streamers, dict) else streamers
    mine = [s for s in (rows if isinstance(rows, list) else [])
            if s.get("streamer_username") == "ffmpegbot"]
    check("DJ temporário aparece na lista de DJs", len(mine) == 1, mine)

    # Desconectar pelo painel tem que DERRUBAR o encoder: antes o socket
    # ficava aberto e o ao vivo voltava sozinho ~10 s depois, quando
    # acabava o bloqueio de chunks.
    st, body = req("POST", "/api/station/1/backend/disconnect")
    check("Botão Desconectar: endpoint responde",
          st == 200, (st, body[:150]))
    try:
        FF.wait(timeout=8)
        ff_exited = True
    except subprocess.TimeoutExpired:
        ff_exited = False
    check("Desconectar derruba a conexão do encoder", ff_exited,
          "o FFmpeg continua rodando")
    if not ff_exited:
        FF.terminate()
        try:
            FF.wait(timeout=5)
        except subprocess.TimeoutExpired:
            FF.kill()
    FF = None
    back = False
    for _ in range(12):
        time.sleep(1)
        np = nowplaying()
        if not (np.get("live") or {}).get("is_live"):
            back = True
            break
    check("Ao desconectar, volta ao AutoDJ", back,
          json.dumps(nowplaying().get("live"))[:200])
    # Espera passar a janela de 10 s do bloqueio: o ao vivo NÃO pode
    # voltar sozinho com o encoder já desconectado.
    time.sleep(11)
    check("Ao vivo não volta sozinho depois de desconectar",
          not (nowplaying().get("live") or {}).get("is_live"),
          json.dumps(nowplaying().get("live"))[:200])
finally:
    cleanup()

# DJ temporário não pode ficar no banco.
st, body = req("GET", "/api/station/1/streamers")
streamers = json.loads(body) if st == 200 else {}
rows = streamers.get("rows") or []
check("DJ temporário apagado", not any(
    s.get("streamer_username") == "ffmpegbot" for s in rows), rows)

print()
if fail:
    print(f"{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)
print(f"{ok} OK, 0 FALHARAM")
