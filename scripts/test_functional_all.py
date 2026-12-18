import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste funcional de verdade do painel Troço Rádios: cada função é
executada e o resultado é conferido (não só abrir a aba).
Roda com: .venv/bin/python scripts/test_functional_all.py
"""
import glob
import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

BASE = "http://localhost:8000"
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("OK  " if ok else "FALHOU"), "-", name, ("| " + str(detail)[:160] if detail else ""), flush=True)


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
        with urllib.request.urlopen(r, timeout=20) as resp:
            out = resp.read()
            return resp.status, (out if raw else json.loads(out.decode() or "null"))
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            return e.code, json.loads(out.decode() or "null")
        except Exception:
            return e.code, out


def upload(path, token, filename, data, field="file", extra=None):
    boundary = "----testboundary1234"
    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\nContent-Type: audio/mpeg\r\n\r\n".encode() + data + b"\r\n")
    for k, v in (extra or {}).items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    r = urllib.request.Request(BASE + path, data=body, method="POST",
                               headers={"Authorization": "Bearer " + token,
                                        "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]


# ---------- setup ----------
subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                "-f", "mp3", "/tmp/func1.mp3", "-y"], capture_output=True)
subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi", "-i", "sine=frequency=550:duration=5",
                "-f", "mp3", "/tmp/func2.mp3", "-y"], capture_output=True)
subprocess.run(["/usr/bin/ffmpeg", "-f", "lavfi", "-i", "sine=frequency=660:duration=5",
                "-f", "mp3", "/tmp/func3.mp3", "-y"], capture_output=True)
MP3_1 = open("/tmp/func1.mp3", "rb").read()
MP3_2 = open("/tmp/func2.mp3", "rb").read()
MP3_3 = open("/tmp/func3.mp3", "rb").read()

st, login = req("POST", "/api/login", body={"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")})
TOKEN = login["token"]
check("Login admin", st == 200)
st, stations = req("GET", "/api/stations", TOKEN)
SID = 1
check("Estação Rádio Teste existe", any(s["id"] == 1 for s in stations))

# ---------- MÍDIA ----------
st, up = upload(f"/api/stations/{SID}/media/upload", TOKEN, "func1.mp3", MP3_1)
MID1 = up.get("id") if isinstance(up, dict) else None
check("Upload de mídia", st in (200, 201) and MID1, f"status={st} id={MID1}")
st, media = req("GET", f"/api/stations/{SID}/media", TOKEN)
check("Mídia aparece na lista", any(m["id"] == MID1 for m in media))
st, m = req("PUT", f"/api/media/{MID1}", TOKEN, {"title": "Func Um", "artist": "Teste",
                                                 "amplify": 3, "fade_in": 1, "cue_in": 1,
                                                 "length_override": 4})
check("Editar mídia + áudio avançado", st == 200 and m.get("title") == "Func Um" and m.get("amplify") == 3, str(m)[:100])
st, m = req("PUT", f"/api/media/{MID1}/on-demand", TOKEN, {"enabled": True})
check("Marcar sob demanda", st == 200 and m.get("is_on_demand") == 1)
st, od = req("GET", "/api/public/teste/on-demand")
check("Sob demanda aparece na página pública", any(x["id"] == MID1 for x in od))
st, dl = req("GET", f"/api/media/{MID1}/download", TOKEN, raw=True)
check("Baixar mídia", st == 200 and len(dl) > 1000, f"{len(dl)} bytes")
st, m = req("PUT", f"/api/media/{MID1}", TOKEN, {"filename": "func1-renomeada.mp3"})
check("Renomear arquivo no disco", st == 200 and m.get("filename") == "func1-renomeada.mp3")
st, up2 = upload(f"/api/stations/{SID}/media/upload", TOKEN, "func2.mp3", MP3_2)
MID2 = up2.get("id") if isinstance(up2, dict) else None
check("Upload segunda mídia", st in (200, 201) and MID2)
st, folder = req("POST", f"/api/stations/{SID}/media/folders", TOKEN, {"name": "teste-func", "parent": ""})
check("Criar pasta de mídia", st in (200, 201, 409), str(folder)[:100])
st, moved = req("POST", "/api/media/batch", TOKEN, {"do": "move", "media_ids": [MID2], "folder": "teste-func"})
check("Mover mídia para pasta", st == 200 and moved.get("done", 0) >= 1, str(moved)[:100])
st, in_folder = req("GET", f"/api/stations/{SID}/media?folder=teste-func", TOKEN)
check("Listar pasta com a mídia", any(x["id"] == MID2 for x in in_folder))
st, batch = req("POST", "/api/media/batch", TOKEN, {"do": "queue", "media_ids": [MID1]})
check("Lote: colocar na fila", st == 200 and batch.get("done", 0) >= 1, str(batch)[:100])
st, q = req("GET", f"/api/stations/{SID}/queue", TOKEN)
check("Fila tem o item", any(x.get("media_id") == MID1 for x in q))
st, dup = req("GET", f"/api/stations/{SID}/media/duplicates", TOKEN)
check("Músicas duplicadas (endpoint)", st == 200)
st, unas = req("GET", f"/api/stations/{SID}/media/unassigned", TOKEN)
check("Arquivos sem atribuição (endpoint)", st == 200)

# ---------- PLAYLISTS ----------
st, pl = req("POST", f"/api/stations/{SID}/playlists", TOKEN, {"name": "Func Pl", "type": "default", "weight": 3, "include_in_requests": 1})
PLID = pl.get("id") if isinstance(pl, dict) else None
check("Criar playlist", st in (200, 201) and PLID, f"status={st}")
st, added = req("POST", f"/api/playlists/{PLID}/media", TOKEN, {"media_id": MID1})
check("Adicionar música à playlist", st in (200, 201), str(added)[:100])
st, added2 = req("POST", f"/api/playlists/{PLID}/media", TOKEN, {"media_id": MID2})
check("Adicionar segunda música", st in (200, 201))
st, exp = req("GET", f"/api/playlists/{PLID}/export", TOKEN, raw=True)
check("Exportar M3U", st == 200 and b"#EXTINF" in exp, f"{len(exp)} bytes")
st, clone = req("POST", f"/api/playlists/{PLID}/clone", TOKEN)
CLONEID = clone.get("id") if isinstance(clone, dict) else None
check("Clonar playlist", st in (200, 201) and CLONEID and "cópia" in (clone.get("name") or ""))
st, mv = req("POST", f"/api/playlists/{PLID}/media/{MID1}/move", TOKEN, {"direction": "down"})
check("Mover música na playlist", st == 200, str(mv)[:100])
st, imp = upload(f"/api/stations/{SID}/playlists/import", TOKEN, "teste.m3u",
                 b"#EXTM3U\n#EXTINF:5,Func Um\nfunc1-renomeada.mp3\n#EXTINF:5,Func Dois\nfunc2.mp3\n")
IMP_PLID = imp.get("playlist", {}).get("id") if isinstance(imp, dict) else None
check("Importar M3U", st in (200, 201) and isinstance(imp, dict) and imp.get("added", 0) >= 1, str(imp)[:120])
st, shuf = req("POST", f"/api/playlists/{PLID}/reshuffle", TOKEN)
check("Embaralhar playlist", st == 200)
st, tog = req("PUT", f"/api/playlists/{PLID}", TOKEN, {"is_enabled": 0})
check("Desativar playlist", st == 200 and tog.get("is_enabled") == 0)
st, tog = req("PUT", f"/api/playlists/{PLID}", TOKEN, {"is_enabled": 1, "source": "remote_url",
                                                       "remote_url": "http://localhost:8000/stream/teste",
                                                       "remote_type": "stream"})
check("Playlist vira URL remota", st == 200 and tog.get("source") == "remote_url")
st, tog = req("PUT", f"/api/playlists/{PLID}", TOKEN, {"source": "songs"})
check("Playlist volta a músicas", st == 200 and tog.get("source") == "songs")
st, emp = req("POST", f"/api/playlists/{CLONEID}/empty", TOKEN)
check("Esvaziar playlist clonada", st == 200)
st, _ = req("DELETE", f"/api/playlists/{CLONEID}", TOKEN)
check("Excluir playlist clonada", st == 200)

# ---------- AGENDAMENTO ----------
st, sch = req("POST", f"/api/playlists/{PLID}/schedule", TOKEN,
              {"days": "0,1,2,3,4,5,6", "start_time": "00:00", "end_time": "23:59"})
SCHID = sch.get("id") if isinstance(sch, dict) else None
check("Criar agendamento", st in (200, 201) and SCHID, f"status={st} {str(sch)[:100]}")
st, lst = req("GET", f"/api/stations/{SID}/schedule", TOKEN)
check("Agendamento listado", any(x["id"] == SCHID for x in lst))
st, _ = req("DELETE", f"/api/schedule/{SCHID}", TOKEN)
check("Excluir agendamento", st == 200)

# ---------- STREAMERS ----------
st, dj = req("POST", f"/api/stations/{SID}/streamers", TOKEN,
             {"username": "djfunc", "password": "senha123", "display_name": "DJ Func", "comments": "teste func"})
DJID = dj.get("id") if isinstance(dj, dict) else None
check("Criar streamer", st in (200, 201) and DJID and dj.get("password") == "senha123", f"status={st}")
st, dj2 = req("PUT", f"/api/streamers/{DJID}", TOKEN, {"comments": "editado func", "display_name": "DJ Func 2"})
check("Editar streamer", st == 200 and dj2.get("comments") == "editado func")
art_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend", "img", "generic_song.webp")
st, art = upload(f"/api/streamers/{DJID}/art", TOKEN, "foto.webp", open(art_path, "rb").read())
check("Foto do DJ", st == 200 and "art_url" in (art if isinstance(art, dict) else {}), str(art)[:100])
st, _ = req("GET", f"/api/public/teste/streamer-art/{DJID}", TOKEN, raw=True)
check("Foto pública do DJ", st == 200)
st, pw = req("POST", f"/api/streamers/{DJID}/reset-password", TOKEN, {})
check("Nova senha do streamer", st == 200 and pw.get("password"))
st, win = req("POST", f"/api/streamers/{DJID}/schedule", TOKEN,
              {"day_of_week": 5, "start_time": "18:00", "end_time": "22:00"})
WINID = win.get("id") if isinstance(win, dict) else None
check("Janela na agenda do DJ", st in (200, 201) and WINID)
st, enf = req("PUT", f"/api/streamers/{DJID}/enforce-schedule", TOKEN, {"enforce": True})
check("Cumprir agenda do DJ", st == 200)
st, _ = req("DELETE", f"/api/streamers/schedule/{WINID}", TOKEN)
check("Remover janela da agenda", st == 200)
st, _ = req("PUT", f"/api/streamers/{DJID}/enforce-schedule", TOKEN, {"enforce": False})

# ---------- MOUNTS ----------
st, mt = req("POST", f"/api/stations/{SID}/mounts", TOKEN,
             {"name": "/func.mp3", "display_name": "Func", "format": "mp3", "bitrate": 192,
              "is_public": 1, "relay_url": "http://relay.exemplo.com/radio", "fallback_mount": "/radio.mp3"})
MTID = mt.get("id") if isinstance(mt, dict) else None
check("Criar mount com campos novos", st in (200, 201) and MTID and mt.get("display_name") == "Func", f"status={st}")
st, mt2 = req("PUT", f"/api/mounts/{MTID}", TOKEN, {"is_default": 1, "bitrate": 256})
check("Editar mount e virar padrão", st == 200 and mt2.get("is_default") == 1 and mt2.get("bitrate") == 256)
st, mounts = req("GET", f"/api/stations/{SID}/mounts", TOKEN)
check("Só um mount padrão", sum(1 for x in mounts if x.get("is_default")) == 1)
st, _ = req("DELETE", f"/api/mounts/{MTID}", TOKEN)
check("Excluir mount", st == 200)

# ---------- HLS ----------
st, hls = req("POST", f"/api/stations/{SID}/hls", TOKEN, {"enabled": False})
check("Desligar HLS", st == 200)
time.sleep(2)
st, _ = req("GET", "/hls/teste/stream.m3u8", TOKEN, raw=True)
check("HLS desligado dá 503", st == 503, f"status={st}")
st, hls = req("POST", f"/api/stations/{SID}/hls", TOKEN, {"enabled": True})
check("Ligar HLS", st == 200)
for _ in range(10):
    st, m3u = req("GET", "/hls/teste/stream.m3u8", TOKEN, raw=True)
    if st == 200:
        break
    time.sleep(2)
check("HLS ligado serve playlist", st == 200 and b"#EXTM3U" in m3u, f"status={st}")

# ---------- WEBHOOKS (com receptor local) ----------
recv_code = '''
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8", errors="ignore")
        with open("/tmp/wh_func.jsonl", "a") as f:
            f.write(body + "\\n")
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", 8902), H).serve_forever()
'''
open("/tmp/wh_func_recv.py", "w").write(recv_code)
if os.path.exists("/tmp/wh_func.jsonl"):
    os.remove("/tmp/wh_func.jsonl")
recv = subprocess.Popen([sys.executable, "/tmp/wh_func_recv.py"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1)
try:
    st, wh = req("POST", f"/api/stations/{SID}/webhooks", TOKEN,
                 {"name": "Func Hook", "type": "generic", "url": "http://127.0.0.1:8902/hook",
                  "triggers": "song_changed,listener_gained,listener_lost", "is_enabled": 1})
    WHID = wh.get("id") if isinstance(wh, dict) else None
    check("Criar webhook com gatilhos", st in (200, 201) and WHID, f"status={st}")
    st, tst = req("POST", f"/api/webhooks/{WHID}/test", TOKEN)
    check("Botão Testar webhook", st == 200 and tst.get("ok") is True, str(tst)[:100])
    # ouvinte entra e sai ANTES de editar os gatilhos (listener_gained/lost ainda ativos)
    subprocess.run(["curl", "-s", "--max-time", "4", BASE + "/stream/teste", "-o", "/dev/null"],
                   capture_output=True)
    time.sleep(2)
    events = []
    if os.path.exists("/tmp/wh_func.jsonl"):
        events = [json.loads(l)["event"] for l in open("/tmp/wh_func.jsonl")]
    check("Webhook: ouvinte entrou/saiu chegou", "listener_gained" in events and "listener_lost" in events, str(events))
    st, wh2 = req("PUT", f"/api/webhooks/{WHID}", TOKEN, {"triggers": "song_changed"})
    check("Editar gatilhos do webhook", st == 200 and wh2.get("triggers") == "song_changed")
    st, _ = req("DELETE", f"/api/webhooks/{WHID}", TOKEN)
    check("Excluir webhook", st == 200)
finally:
    recv.terminate()

# ---------- SFTP ----------
st, sf = req("POST", f"/api/stations/{SID}/sftp", TOKEN, {"username": "sftpfunc", "password": "senha123"})
SFID = sf.get("id") if isinstance(sf, dict) else None
check("Criar usuário SFTP", st in (200, 201) and SFID, f"status={st}")
st, _ = req("DELETE", f"/api/sftp/{SFID}", TOKEN)
check("Excluir usuário SFTP", st == 200)

# ---------- PODCASTS ----------
st, pod = req("POST", f"/api/stations/{SID}/podcasts", TOKEN, {"title": "Func Pod", "description": "teste"})
PODID = pod.get("id") if isinstance(pod, dict) else None
check("Criar podcast", st in (200, 201) and PODID, f"status={st}")
st, ep = upload(f"/api/podcasts/{PODID}/episodes", TOKEN, "ep1.mp3", MP3_1,
                extra={"title": "Episódio 1", "description": "primeiro"})
EPID = ep.get("id") if isinstance(ep, dict) else None
check("Upload de episódio", st in (200, 201) and EPID, f"status={st} {str(ep)[:120]}")
st, rss = req("GET", f"/feed/teste/{PODID}", TOKEN, raw=True)
check("Feed RSS do podcast", st == 200 and b"Epis" in rss, f"status={st} {len(rss)} bytes")
st, _ = req("DELETE", f"/api/podcasts/{PODID}", TOKEN)
check("Excluir podcast", st == 200)

# ---------- FILA / PEDIDOS ----------
st, _ = req("POST", f"/api/stations/{SID}/queue", TOKEN, {"media_id": MID1})
st, qadd = req("POST", f"/api/stations/{SID}/queue", TOKEN, {"media_id": MID2})
check("Adicionar à fila", st in (200, 201), str(qadd)[:100])
st, q = req("GET", f"/api/stations/{SID}/queue", TOKEN)
mine = [x["id"] for x in q if x.get("media_id") in (MID1, MID2)]
check("Fila lista os dois itens", len(mine) >= 2, str(mine))
if len(mine) >= 2:
    order = [x["id"] for x in q]
    order.reverse()
    st, _ = req("POST", f"/api/stations/{SID}/queue/reorder", TOKEN, {"order": order})
    st, q2 = req("GET", f"/api/stations/{SID}/queue", TOKEN)
    mine2 = [x["id"] for x in q2 if x.get("media_id") in (MID1, MID2)]
    check("Reordenar fila", st == 200 and mine2 == list(reversed(mine)), f"{mine} -> {mine2}")
QID = next((x["id"] for x in q if x.get("media_id") == MID2), None)
check("Fila lista o item", QID is not None)
if QID:
    st, _ = req("DELETE", f"/api/queue/{QID}", TOKEN)
    check("Remover item da fila", st == 200)
st, reqable = req("GET", "/api/public/teste/requests?q=Func")
check("Músicas pedíveis (público)", st == 200 and isinstance(reqable, list))
# música nova, que ainda não tocou (o pedido é bloqueado se tocou nos últimos 15 min)
st, up3 = upload(f"/api/stations/{SID}/media/upload", TOKEN, "func3.mp3", MP3_3)
MID3 = up3.get("id") if isinstance(up3, dict) else None
check("Upload terceira mídia (para o pedido)", st in (200, 201) and MID3)
st, _ = req("PUT", f"/api/media/{MID3}", TOKEN, {"title": "Func Três", "artist": "Teste3"})
st, _ = req("POST", f"/api/playlists/{PLID}/media", TOKEN, {"media_id": MID3})
st, rq = req("POST", "/api/public/teste/request", body={"media_id": MID3})
check("Pedir música (público)", st in (200, 201), str(rq)[:120])
st, pend = req("GET", f"/api/stations/{SID}/requests", TOKEN)
PENDID = next((x["id"] for x in pend if x.get("track_id") == MID3 and not x.get("played_at")), None)
check("Pedido aparece para aprovar", PENDID is not None)
if PENDID:
    st, _ = req("POST", f"/api/stations/{SID}/requests/{PENDID}/approve", TOKEN)
    check("Aprovar pedido", st == 200)
st, pend2 = req("GET", f"/api/stations/{SID}/requests", TOKEN)
check("Pedido aprovado sumiu dos pendentes",
      not any(x["id"] == PENDID and not x.get("played_at") for x in pend2))

# ---------- RELAYS / FALLBACK ----------
st, rem = req("POST", f"/api/stations/{SID}/remotes", TOKEN,
              {"type": "icecast", "display_name": "Relay Func", "url": "http://outra.com:8000/radio", "mount": "/radio"})
REMID = rem.get("id") if isinstance(rem, dict) else None
check("Criar relay remoto", st in (200, 201) and REMID, f"status={st}")
st, allrel = req("GET", "/api/admin/relays", TOKEN)
check("Relay aparece no admin", any(x["id"] == REMID for x in allrel))
st, _ = req("DELETE", f"/api/remotes/{REMID}", TOKEN)
check("Excluir relay", st == 200)
st, fb = upload(f"/api/stations/{SID}/fallback", TOKEN, "fallback.mp3", MP3_1)
check("Upload de fallback", st in (200, 201), str(fb)[:120])

# ---------- RELATÓRIOS / LOGS / STATS ----------
st, stats = req("GET", f"/api/stations/{SID}/stats", TOKEN)
check("Estatísticas", st == 200 and "top_songs" in stats and "hourly" in stats, str(list(stats.keys())))
st, lst = req("GET", f"/api/stations/{SID}/listeners", TOKEN)
check("Lista de ouvintes", st == 200 and isinstance(lst, list))
st, hist = req("GET", f"/api/stations/{SID}/history?limit=5", TOKEN)
check("Histórico de reprodução", st == 200 and isinstance(hist, list))
st, sx = req("GET", f"/api/stations/{SID}/reports/soundexchange?days=30", TOKEN)
check("SoundExchange JSON", st == 200 and isinstance(sx, list))
st, sxcsv = req("GET", f"/api/stations/{SID}/reports/soundexchange?days=30&format=csv", TOKEN, raw=True)
check("SoundExchange CSV", st == 200 and len(sxcsv) > 0, f"{len(sxcsv)} bytes")
st, np = req("GET", f"/api/stations/{SID}/nowplaying", TOKEN)
check("Tocando agora", st == 200 and (np.get("now_playing") or {}).get("title"), str(np.get("now_playing"))[:100])
check("Tocando a seguir", st == 200 and bool(np.get("playing_next")))

# ---------- CONFIGURAÇÕES / BRANDING / RESTART ----------
st, upd = req("PUT", f"/api/stations/{SID}", TOKEN, {"enable_public_pages": 0})
check("Desligar página pública", st == 200 and upd.get("enable_public_pages") == 0)
st, _ = req("GET", "/api/public/teste", TOKEN, raw=True)
check("Página pública desligada dá 404", st == 404, f"status={st}")
st, upd = req("PUT", f"/api/stations/{SID}", TOKEN, {"enable_public_pages": 1})
check("Religar página pública", st == 200 and upd.get("enable_public_pages") == 1)
st, brand = req("GET", "/api/branding")
check("Branding público", st == 200 and "site_name" in brand)
st, adm = req("GET", "/api/admin/settings", TOKEN)
check("Configurações do admin", st == 200)
st, rst = req("POST", f"/api/stations/{SID}/restart", TOKEN)
check("Reiniciar transmissão", st == 200, str(rst)[:100])
np2 = {}
for _ in range(8):
    time.sleep(2)
    st, np2 = req("GET", f"/api/stations/{SID}/nowplaying", TOKEN)
    if st == 200 and (np2.get("now_playing") or {}).get("title"):
        break
check("Rádio voltou após restart", st == 200 and bool((np2.get("now_playing") or {}).get("title")))

# ---------- ADMIN ----------
st, usr = req("POST", "/api/admin/users", TOKEN, {"email": "func@teste.local", "name": "Func", "password": "senha123"})
UID = usr.get("id") if isinstance(usr, dict) else None
check("Criar usuário admin", st in (200, 201) and UID, f"status={st}")
st, role = req("POST", "/api/admin/roles", TOKEN, {"name": f"FuncRole-{int(time.time())}"})
RID = role.get("id") if isinstance(role, dict) else None
check("Criar função", st in (200, 201) and RID)
st, key = req("POST", "/api/admin/api-keys", TOKEN, {"user_id": UID, "name": "FuncKey"})
check("Criar chave de API", st in (200, 201) and key.get("id"), f"status={st}")
st, cf = req("POST", "/api/admin/custom-fields", TOKEN, {"name": "Func Campo", "short_name": "func_campo"})
CFID = cf.get("id") if isinstance(cf, dict) else None
check("Criar campo personalizado", st in (200, 201) and CFID)
st, sl = req("POST", "/api/admin/storage-locations", TOKEN, {"type": "local", "adapter": "local", "path": "/tmp"})
SLID = sl.get("id") if isinstance(sl, dict) else None
check("Criar local de armazenamento", st in (200, 201) and SLID)
st, bk = req("POST", "/api/admin/backup", TOKEN)
check("Criar backup", st == 200 and bk.get("file"), str(bk)[:100])
if bk.get("file"):
    st2, bkl = req("GET", "/api/admin/backups", TOKEN)
    listed = any(b.get("file") == bk["file"] or b.get("name") == bk["file"] for b in bkl) if isinstance(bkl, list) else False
    files = glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "data", "backups", bk["file"]))
    check("Arquivo de backup existe", listed or len(files) > 0, f"listed={listed} files={files}")
st, logs = req("GET", "/api/admin/logs?lines=5", TOKEN)
check("Logs do sistema", st == 200 and isinstance(logs, list) and len(logs) > 0, f"{len(logs)} linhas")
st, dbg = req("GET", "/api/admin/debug", TOKEN)
check("Depuração", st == 200 and "python" in dbg)
st, upd2 = req("GET", "/api/admin/updates", TOKEN)
check("Atualizações", st == 200)
st, geo = req("GET", "/api/admin/geolite", TOKEN)
check("Status GeoLite", st == 200 and "installed" in geo)
st, audit = req("GET", "/api/admin/audit-log?limit=5", TOKEN)
check("Log de auditoria", st == 200 and isinstance(audit, list))
if UID:
    req("DELETE", f"/api/admin/users/{UID}", TOKEN)
if CFID:
    req("DELETE", f"/api/admin/custom-fields/{CFID}", TOKEN)
if SLID:
    req("DELETE", f"/api/admin/storage-locations/{SLID}", TOKEN)

# ---------- CLONAR ESTAÇÃO ----------
st, cl = req("POST", f"/api/stations/{SID}/clone", TOKEN)
CLSID = cl.get("id") if isinstance(cl, dict) else None
check("Clonar estação", st in (200, 201) and CLSID and "cópia" in (cl.get("name") or ""), f"status={st}")
if CLSID:
    st, _ = req("DELETE", f"/api/stations/{CLSID}", TOKEN)
    check("Excluir estação clonada", st == 200)

# ---------- STREAM AO VIVO / FONTE ----------
st, dj = req("POST", f"/api/stations/{SID}/streamers", TOKEN,
             {"username": "djlive", "password": "live123", "display_name": "DJ Live"})
DJLIVEID = dj.get("id") if isinstance(dj, dict) else None
import base64
import http.client
import socket
import threading
def source_put(user, pw):
    c = http.client.HTTPConnection("localhost", 8000, timeout=10)
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    c.request("PUT", "/source/teste", body=b"\x00" * 100,
              headers={"Authorization": "Basic " + auth, "Content-Type": "audio/mpeg"})
    r = c.getresponse()
    code = r.status
    c.close()
    return code
def live_drip(user, pw):
    """Abre o PUT /source e fica pingando áudio por alguns segundos,
    como um encoder de verdade (BUTT/Mixxx). Devolve (código, socket, stop)."""
    s = socket.create_connection(("localhost", 8000), timeout=10)
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    s.sendall(("PUT /source/teste HTTP/1.1\r\nHost: localhost:8000\r\n"
               f"Authorization: Basic {auth}\r\nContent-Type: audio/mpeg\r\n"
               "Transfer-Encoding: chunked\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            break
        buf += chunk
    code = int(buf.split(b" ", 2)[1]) if buf.startswith(b"HTTP/") else 0
    stop = threading.Event()
    def drip():
        data = MP3_1 * 8
        i = 0
        while not stop.is_set():
            piece = data[i:i + 4096]
            if not piece:
                i = 0
                continue
            try:
                s.sendall(f"{len(piece):X}\r\n".encode() + piece + b"\r\n")
            except OSError:
                break
            i += 4096
            stop.wait(0.5)
    threading.Thread(target=drip, daemon=True).start()
    return code, s, stop
check("Fonte com senha errada dá 401", source_put("djlive", "errada") == 401)
code, live_sock, live_stop = live_drip("djlive", "live123")
check("Fonte com senha certa dá 200", code == 200, f"status={code}")
time.sleep(3)
st, npl = req("GET", f"/api/stations/{SID}/nowplaying", TOKEN)
check("Ao vivo aparece no tocando agora",
      (npl.get("now_playing") or {}).get("title") == "Ao vivo", str(npl.get("now_playing"))[:100])
live_stop.set()
live_sock.close()
subprocess.run(["curl", "-s", "--max-time", "3", BASE + "/stream/teste", "-o", "/tmp/func_stream.mp3"],
               capture_output=True)
sz = os.path.getsize("/tmp/func_stream.mp3") if os.path.exists("/tmp/func_stream.mp3") else 0
check("Stream entrega áudio", sz > 5000, f"{sz} bytes em 3s")

# ---------- LIMPEZA ----------
if DJLIVEID:
    req("DELETE", f"/api/streamers/{DJLIVEID}", TOKEN)
if DJID:
    req("DELETE", f"/api/streamers/{DJID}", TOKEN)
req("POST", "/api/media/batch", TOKEN, {"do": "delete", "media_ids": [MID1, MID2, MID3]})
req("DELETE", f"/api/playlists/{PLID}", TOKEN)
if IMP_PLID:
    req("DELETE", f"/api/playlists/{IMP_PLID}", TOKEN)
st, media2 = req("GET", f"/api/stations/{SID}/media", TOKEN)
check("Mídias de teste removidas", not any(m["id"] in (MID1, MID2, MID3) for m in media2))
try:
    os.rmdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data",
                          "stations", "teste", "media", "teste-func"))
except OSError:
    pass

fails = [r for r in results if not r[1]]
print("\n================ RESUMO FUNCIONAL ================", flush=True)
print(f"Total: {len(results)} | OK: {len(results) - len(fails)} | Falhas: {len(fails)}", flush=True)
for n, _, d in fails:
    print(" - FALHOU:", n, "|", d, flush=True)
