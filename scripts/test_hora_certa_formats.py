import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste dos formatos da hora certa (Troço Rádios).

Cobre: o formato ZaraRadio (arquivos HRSxx/MINxx, HRSxx_O na hora em
ponto), o formato Curto, o formato Personalizado com modelo próprio e
a validação de ficha desconhecida; a geração da voz do formato
ZaraRadio (108 partes) e a composição em cada formato.

Uso: .venv/bin/python scripts/test_hora_certa_formats.py (servidor no ar)
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

BASE = "http://localhost:8000"
ok = fail = 0
FAILURES = []


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name, flush=True)
    else:
        fail += 1
        FAILURES.append(name)
        print("FALHOU -", name, "|", str(detail)[:200], flush=True)


def req(method, path, token=None, body=None, raw=False):
    data = None
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=120) as resp:
            out = resp.read()
            return resp.status, (out if raw else json.loads(out.decode() or "null"))
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            return e.code, json.loads(out.decode() or "null")
        except Exception:
            return e.code, out


def upload(path, token, filename, data):
    boundary = "----testboundary1234"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\nContent-Type: audio/mpeg\r\n\r\n").encode() \
        + data + b"\r\n" + f"--{boundary}--\r\n".encode()
    r = urllib.request.Request(BASE + path, data=body, method="POST",
                               headers={"Authorization": "Bearer " + token,
                                        "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]


st, login = req("POST", "/api/login",
                body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login.get("token") if isinstance(login, dict) else None
check("Login admin", st == 200 and bool(TOKEN))
if not TOKEN:
    print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
    sys.exit(1)

SHORT = "fmt" + str(int(time.time()) % 100000)
st, station = req("POST", "/api/stations", TOKEN,
                  {"name": "Formatos Teste", "short_name": SHORT})
SID = station.get("id") if isinstance(station, dict) else None
check("Estação de teste criada", st in (200, 201) and SID, station)

st, setup = req("POST", f"/api/stations/{SID}/hora-certa/setup", TOKEN)
PLID = setup.get("id") if isinstance(setup, dict) else None
check("Playlist Hora Certa criada", st in (200, 201) and PLID, setup)

st, status = req("GET", f"/api/stations/{SID}/hora-certa/status", TOKEN)
check("Formato padrão é completo (66 partes)",
      st == 200 and status.get("time_format") == "completo"
      and status.get("parts_total") == 66
      and len(status.get("formats") or []) == 4, status)

# Formato inválido -> 400.
st, bad = req("PUT", f"/api/playlists/{PLID}", TOKEN,
              {"time_format": "inexistente"})
check("Formato inválido -> 400", st == 400, bad)
# Modelo personalizado com ficha desconhecida -> 400.
st, bad = req("PUT", f"/api/playlists/{PLID}", TOKEN,
              {"time_format": "custom", "time_custom": "São {X} horas"})
check("Ficha desconhecida no modelo -> 400", st == 400, bad)

# --- ZaraRadio ---
st, upd = req("PUT", f"/api/playlists/{PLID}", TOKEN,
              {"time_format": "zararadio"})
check("Trocar para ZaraRadio",
      st == 200 and upd.get("time_format") == "zararadio", upd)
st, status = req("GET", f"/api/stations/{SID}/hora-certa/status", TOKEN)
check("ZaraRadio tem 108 partes (24 HRS + 24 HRS_O + 60 MIN)",
      st == 200 and status.get("parts_total") == 108, status)
t0 = time.time()
st, voice = req("POST", f"/api/stations/{SID}/hora-certa/voice", TOKEN)
elapsed = time.time() - t0
created = voice.get("created") if isinstance(voice, dict) else None
check("Voz ZaraRadio gerada sem falhas",
      st == 200 and isinstance(created, list) and len(created) == 108
      and not voice.get("failed"), voice)
print(f"   (geração ZaraRadio levou {elapsed:.1f}s)")
check("Geração cabe no timeout do painel (30 s)", elapsed < 30, elapsed)

from hora_certa import compose_hora_certa
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 14, 30))
check("ZaraRadio 14:30 fala 'São 14 horas e 30 minutos'",
      bool(song) and song.get("artist") == "São 14 horas e 30 minutos", song)
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 14, 0))
check("ZaraRadio 14:00 fala 'São 14 horas em ponto'",
      bool(song) and song.get("artist") == "São 14 horas em ponto", song)
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 1, 5))
check("ZaraRadio 01:05 fala 'É 1 hora e 5 minutos'",
      bool(song) and song.get("artist") == "É 1 hora e 5 minutos", song)

# --- Curto ---
st, upd = req("PUT", f"/api/playlists/{PLID}", TOKEN,
              {"time_format": "curto"})
check("Trocar para Curto",
      st == 200 and upd.get("time_format") == "curto", upd)
st, status = req("GET", f"/api/stations/{SID}/hora-certa/status", TOKEN)
check("Curto tem 61 partes (60 números + e)",
      st == 200 and status.get("parts_total") == 61, status)
st, voice = req("POST", f"/api/stations/{SID}/hora-certa/voice", TOKEN)
created = voice.get("created") if isinstance(voice, dict) else None
check("Voz do Curto gerada sem falhas",
      st == 200 and isinstance(created, list) and len(created) == 61
      and not voice.get("failed"), voice)
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 14, 30))
check("Curto 14:30 fala '14 e 30'",
      bool(song) and song.get("artist") == "14 e 30", song)

# --- Personalizado ---
# O modelo usa {hora}/{minuto} para o singular/plural sair certo
# ("1 hora e 1 minuto"); com "horas"/"minutos" escrito direto, a
# palavra não mudaria. A voz gera também as palavras literais.
st, upd = req("PUT", f"/api/playlists/{PLID}", TOKEN,
              {"time_format": "custom",
               "time_custom": "Agora são {H} {hora} e {M} {minuto}"})
check("Trocar para Personalizado",
      st == 200 and upd.get("time_format") == "custom", upd)
# O modelo traz palavras literais (agora, são, horas, minutos): gerar a
# voz do formato atual antes de compor, como faz o botão do painel.
st, voice = req("POST", f"/api/stations/{SID}/hora-certa/voice", TOKEN)
check("Voz do Personalizado gerada sem falhas",
      st == 200 and not voice.get("failed"), voice)
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 14, 30))
check("Personalizado 14:30 fala o modelo",
      bool(song) and song.get("artist") == "Agora são 14 horas e 30 minutos", song)
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 1, 1))
check("Personalizado 01:01 acerta singular",
      bool(song) and song.get("artist") == "Agora são 1 hora e 1 minuto", song)

# --- Voltar ao Completo ---
st, upd = req("PUT", f"/api/playlists/{PLID}", TOKEN,
              {"time_format": "completo"})
# O completo precisa de agora-sao/horas/minutos, que nenhum formato
# anterior gerou: gerar a voz antes de compor.
st, voice = req("POST", f"/api/stations/{SID}/hora-certa/voice", TOKEN)
check("Voz do Completo gerada sem falhas",
      st == 200 and not voice.get("failed"), voice)
song = compose_hora_certa(SID, now=datetime(2026, 12, 8, 14, 30))
check("Completo 14:30 fala 'Agora são 14 horas e 30 minutos'",
      bool(song) and song.get("artist") == "Agora são 14 horas e 30 minutos", song)

st, _ = req("DELETE", f"/api/stations/{SID}", TOKEN)
check("Estação de teste removida", st in (200, 204))

# --- Voz própria no formato ZaraRadio (vale o nome do arquivo) ---
SHORT2 = "voz" + str(int(time.time()) % 100000)
st, station2 = req("POST", "/api/stations", TOKEN,
                   {"name": "Voz Própria Teste", "short_name": SHORT2})
SID2 = station2.get("id") if isinstance(station2, dict) else None
check("Estação de voz própria criada", st in (200, 201) and SID2, station2)
st, setup2 = req("POST", f"/api/stations/{SID2}/hora-certa/setup", TOKEN)
PLID2 = setup2.get("id") if isinstance(setup2, dict) else None
check("Playlist Hora Certa da voz própria criada",
      st in (200, 201) and PLID2, setup2)
st, upd = req("PUT", f"/api/playlists/{PLID2}", TOKEN,
              {"time_format": "zararadio"})
check("Voz própria no formato ZaraRadio", st == 200, upd)
# Dois arquivos com o nome certo mas o título (tag) errado: só o nome
# do arquivo deve bastar para casar HRS14 e MIN30.
for fname, title in (("HRS14.mp3", "Qualquer Coisa"),
                     ("MIN30.mp3", "Outra Coisa")):
    fpath = f"/tmp/{fname}"
    subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=2",
                    "-metadata", f"title={title}",
                    "-f", "mp3", fpath, "-y"], capture_output=True)
    data = open(fpath, "rb").read()
    st, up = upload(f"/api/stations/{SID2}/media/upload", TOKEN, fname, data)
    mid = up.get("id") if isinstance(up, dict) else None
    check(f"Upload {fname} (título '{title}')",
          st in (200, 201) and mid, up)
    check(f"Título lido é '{title}' (não o nome do arquivo)",
          isinstance(up, dict) and up.get("title") == title, up)
    st, _ = req("POST", f"/api/playlists/{PLID2}/media", TOKEN,
                {"media_id": mid})
    check(f"{fname} na playlist Hora Certa", st in (200, 201))
song = compose_hora_certa(SID2, now=datetime(2026, 12, 8, 14, 30))
check("Voz própria 14:30 fala 'São 14 horas e 30 minutos'",
      bool(song) and song.get("artist") == "São 14 horas e 30 minutos", song)
st, _ = req("DELETE", f"/api/stations/{SID2}", TOKEN)
check("Estação de voz própria removida", st in (200, 204))

print(f"\nTotal: {ok + fail} | OK: {ok} | Falhas: {fail}")
if FAILURES:
    print("Falharam:", FAILURES)
sys.exit(1 if fail else 0)
