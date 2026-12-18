import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
import asyncio, base64, json, socket, sqlite3, time, urllib.request, urllib.error

BASE = "http://127.0.0.1:8000"
MP3 = "data/stations/teste/media/musica1.mp3"

def api(method, path, payload=None, raw=False):
    req = urllib.request.Request(BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
            return r.status, (body if raw else json.loads(body.decode()))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]

def sql(q, args=()):
    c = sqlite3.connect("data/azuracast.db")
    r = c.execute(q, args).fetchall()
    c.commit(); c.close()
    return r

def live_session(username, password, seconds=14, method="SOURCE"):
    """Simula encoder Icecast: SOURCE /radio.mp3 com Basic auth + MP3 em chunks."""
    data = open(MP3, "rb").read()
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    s = socket.create_connection(("127.0.0.1", 8000), timeout=10)
    s.sendall(f"{method} /radio.mp3 ICE/1.0\r\nAuthorization: Basic {auth}\r\nContent-Type: audio/mpeg\r\nTransfer-Encoding: chunked\r\nice-name: Teste DJ\r\n\r\n".encode())
    resp = s.recv(4096).decode("latin-1", "ignore")
    status = resp.split(" ", 2)[1] if " " in resp else "?"
    if status != "200":
        s.close()
        return status, None
    # envia o mp3 em chunks de 4KB a cada 0.4s
    i, t0 = 0, time.time()
    while time.time() - t0 < seconds:
        chunk = data[i:i + 4096]
        if not chunk:
            i = 0
            continue
        i += len(chunk)
        try:
            s.sendall(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
        except OSError:
            break
        time.sleep(0.4)
    try:
        s.sendall(b"0\r\n\r\n")
        time.sleep(0.5)
    except OSError:
        pass
    s.close()
    return status, True

async def main():
    global TOKEN
    req = urllib.request.Request(BASE + "/api/login",
        data=json.dumps({"email": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    TOKEN = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())["token"]

    # cria DJ de teste
    st, dj = api("POST", "/api/station/1/streamers", {"streamer_username": "djlive", "streamer_password": "senhaLive123", "display_name": "DJ Ao Vivo", "is_active": True})
    dj_id = dj["id"]
    print("DJ criado id:", dj_id, flush=True)
    # liga gravacao (restaura no fim)
    rec0 = sql("SELECT record_live FROM stations WHERE id=1")[0][0]
    sql("UPDATE stations SET record_live=1 WHERE id=1")
    print("record_live era:", rec0, "-> ligado para o teste", flush=True)

    # 1. senha errada -> 401
    st_wrong, _ = live_session("djlive", "senhaErrada", seconds=2)
    print("senha errada status:", st_wrong, flush=True)

    # 2. sessao 1 ao vivo
    result = {}
    async def session1():
        result["s1"] = await asyncio.to_thread(live_session, "djlive", "senhaLive123", 14)
    task = asyncio.create_task(session1())
    await asyncio.sleep(8)
    st, bc = api("GET", f"/api/station/1/streamer/{dj_id}/broadcasts")
    rows = bc.get("rows", [])
    print("DURANTE ao vivo: broadcasts:", len(rows), "started:", rows[0].get("timestampStart") if rows else None, "ended:", rows[0].get("timestampEnd") if rows else None, flush=True)
    st, np = api("GET", "/api/nowplaying/teste")
    live = np[0].get("live") if isinstance(np, list) else np.get("live")
    print("nowplaying live:", live, flush=True)
    await task
    print("sessao 1 status:", result.get("s1"), flush=True)
    await asyncio.sleep(15)  # sweeper fecha apos 10s sem chunks
    st, bc = api("GET", f"/api/station/1/streamer/{dj_id}/broadcasts")
    rows = bc.get("rows", [])
    print("APOS sessao 1: broadcasts:", len(rows), "ended:", rows[0].get("timestampEnd") if rows else None, "gravacao:", rows[0].get("recording") if rows else None, flush=True)
    bid1 = rows[0]["id"] if rows else None
    # download da gravacao
    if bid1 and rows[0].get("recording"):
        st, body = api("GET", f"/api/station/1/streamer/{dj_id}/broadcast/{bid1}/download", raw=True)
        print("download gravacao status:", st, "bytes:", len(body) if isinstance(body, bytes) else body, flush=True)

    # 3. sessao 2 (para testar o batch delete)
    await asyncio.to_thread(live_session, "djlive", "senhaLive123", 12)
    await asyncio.sleep(15)
    st, bc = api("GET", f"/api/station/1/streamer/{dj_id}/broadcasts")
    rows = bc.get("rows", [])
    print("APOS sessao 2: broadcasts:", len(rows), flush=True)
    ids = [r["id"] for r in rows]
    # DELETE individual no mais recente
    if ids:
        st, r = api("DELETE", f"/api/station/1/streamer/{dj_id}/broadcast/{ids[0]}")
        print("DELETE individual:", st, r, flush=True)
    # batch no restante
    st, bc = api("GET", f"/api/station/1/streamer/{dj_id}/broadcasts")
    rest = [r["id"] for r in bc.get("rows", [])]
    if rest:
        st, r = api("POST", f"/api/station/1/streamer/{dj_id}/broadcasts/batch", {"ids": rest})
        print("batch delete:", st, r, flush=True)
    st, bc = api("GET", f"/api/station/1/streamer/{dj_id}/broadcasts")
    print("broadcasts finais:", bc.get("total"), flush=True)

    # limpeza
    sql("UPDATE stations SET record_live=? WHERE id=1", (rec0,))
    api("DELETE", f"/api/station/1/streamer/{dj_id}")
    print("limpeza feita (DJ apagado, record_live restaurado para", rec0, ")", flush=True)

asyncio.run(main())
