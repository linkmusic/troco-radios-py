"""Servidor SFTP de verdade (AzuraCast: porta 2022).

Cada usuário SFTP (tabela `sftp_users`) fica restrito ("chroot") à pasta de
mídia da sua estação (`data/stations/<short>/media/`) e se autentica com a
senha cadastrada no painel. Arquivos enviados por SFTP entram na mídia da
estação automaticamente (como o AzuraCast faz ao detectar arquivos novos).

Roda numa thread separada a partir do startup do main.py. Se o paramiko não
estiver instalado ou a porta estiver ocupada, o servidor só avisa no log e
o painel continua funcionando sem SFTP.
"""

import os
import socket
import stat
import threading
import time
import uuid
from pathlib import Path

try:
    import paramiko
    from paramiko import SFTPAttributes, SFTPServer, SFTPServerInterface
    from paramiko.sftp import SFTP_OK
    from paramiko import ServerInterface, Transport
    HAS_PARAMIKO = True
except Exception:
    # Sem paramiko o módulo ainda importa: os nomes abaixo viram
    # substitutos neutros para as classes herdarem sem NameError, e
    # start_sftp_server avisa em vez de quebrar o startup (foi o que
    # acontece quando o venv não tem paramiko instalado).
    # Os métodos que usam esses nomes só rodam com o servidor no ar,
    # o que exige paramiko — nunca são chamados sem ele.
    import types
    paramiko = types.SimpleNamespace(
        SFTPHandle=object,
        RSAKey=None,
        AUTH_FAILED=0,
        AUTH_SUCCESSFUL=1,
        OPEN_SUCCEEDED=0,
        OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED=1,
    )
    SFTPAttributes = SFTPServer = SFTPServerInterface = object
    SFTP_OK = 0
    ServerInterface = Transport = object
    HAS_PARAMIKO = False

from database import get_conn

BASE = Path(__file__).resolve().parent.parent
DATA_DIR = BASE / "data"
HOST_KEY_FILE = DATA_DIR / "sftp_host_key"
DEFAULT_PORT = 2022

_running = {"running": False, "port": DEFAULT_PORT, "error": ""}


def status():
    return dict(_running)


def _find_sftp_user(username: str):
    """Busca o usuário SFTP pelo nome (único no painel por estação)."""
    conn = get_conn()
    row = conn.execute(
        "SELECT su.*, s.short_name FROM sftp_users su"
        " JOIN stations s ON s.id = su.station_id"
        " WHERE su.username=? ORDER BY su.id LIMIT 1",
        (username,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _import_uploaded(short_name: str, rel_path: str):
    """Importa um arquivo enviado por SFTP para a tabela de mídia."""
    from autodj import AUDIO_EXTS, media_dir, probe_media
    path = media_dir(short_name) / rel_path
    if path.suffix.lower() not in AUDIO_EXTS or not path.exists():
        return
    conn = get_conn()
    try:
        station = conn.execute(
            "SELECT id FROM stations WHERE short_name=?",
            (short_name,)).fetchone()
        if not station:
            return
        meta = probe_media(path)
        if not meta.get("ok"):
            return
        exists = conn.execute(
            "SELECT id FROM media WHERE station_id=? AND filename=?",
            (station["id"], rel_path)).fetchone()
        if exists:
            # Re-upload validado por cima: atualiza tamanho/duração/
            # metadados da MESMA linha (antes ficavam os valores velhos).
            conn.execute(
                "UPDATE media SET path=?, title=?, artist=?, album=?,"
                " genre=?, duration=?, size=? WHERE id=?",
                (str(path), meta.get("title") or path.stem,
                 meta.get("artist", ""), meta.get("album", ""),
                 meta.get("genre", ""), meta.get("duration", 0),
                 path.stat().st_size, exists["id"]))
            conn.commit()
            return
        conn.execute(
            "INSERT INTO media (station_id, path, filename, title, artist,"
            " album, genre, duration, size) VALUES (?,?,?,?,?,?,?,?,?)",
            (station["id"], str(path), rel_path,
             meta.get("title") or path.stem, meta.get("artist", ""),
             meta.get("album", ""), meta.get("genre", ""),
             meta.get("duration", 0), path.stat().st_size))
        conn.commit()
        try:
            from autodj import auto_assign_folder_playlist
            auto_assign_folder_playlist(station["id"], conn.execute(
                "SELECT id FROM media WHERE station_id=? AND filename=?",
                (station["id"], rel_path)).fetchone()[0], path)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        conn.close()


def _media_rows_for(short_name: str, rel_path: str):
    """(conn, station_id, [media_id]) da midia deste arquivo, ou Nones."""
    conn = get_conn()
    station = conn.execute(
        "SELECT id FROM stations WHERE short_name=?",
        (short_name,)).fetchone()
    if not station:
        conn.close()
        return None, None, []
    rel = rel_path.lstrip("/")
    abs_path = str(media_dir_path(short_name) / rel)
    rows = conn.execute(
        "SELECT id, filename, path FROM media WHERE station_id=?"
        " AND (filename=? OR filename=? OR path=?)",
        (station["id"], rel, Path(rel).name, abs_path)).fetchall()
    # filename do painel e so o nome (sem pasta): confirma pelo fim
    # do path para nao apagar homonimo de outra subpasta.
    ids = [r["id"] for r in rows
           if r["filename"] == rel or r["path"] == abs_path
           or str(r["path"] or "").endswith("/" + rel)]
    return conn, station["id"], ids


def media_dir_path(short_name: str):
    from autodj import media_dir
    return media_dir(short_name)


def _remove_uploaded(short_name: str, rel_path: str):
    """Arquivo apagado no SFTP sai do banco junto.

    Antes so o arquivo sumia: a midia continuava no painel/playlists
    e a fila tentava tocar arquivo inexistente. Remove a midia, os
    vinculos de playlist e itens pendentes da fila; historico fica
    (com media_id anulado, titulo/artista preservados).
    """
    try:
        conn, _sid, ids = _media_rows_for(short_name, rel_path)
    except Exception:
        return
    if conn is None:
        return
    try:
        for mid in ids:
            conn.execute(
                "DELETE FROM playlist_media WHERE media_id=?", (mid,))
            conn.execute(
                "DELETE FROM station_queue WHERE media_id=?"
                " AND is_played=0", (mid,))
            conn.execute(
                "UPDATE station_queue SET media_id=NULL WHERE media_id=?",
                (mid,))
            conn.execute(
                "UPDATE play_history SET media_id=NULL WHERE media_id=?",
                (mid,))
            conn.execute(
                "UPDATE now_playing SET media_id=NULL WHERE media_id=?",
                (mid,))
            conn.execute("DELETE FROM media WHERE id=?", (mid,))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def _rename_uploaded(short_name: str, old_rel: str, new_rel: str):
    """Renomear no SFTP atualiza filename/path da midia no banco."""
    try:
        conn, _sid, ids = _media_rows_for(short_name, old_rel)
    except Exception:
        return
    if conn is None:
        return
    try:
        new_rel = new_rel.lstrip("/")
        new_abs = str(media_dir_path(short_name) / new_rel)
        for mid in ids:
            conn.execute(
                "UPDATE media SET filename=?, path=? WHERE id=?",
                (new_rel, new_abs, mid))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


class _SFTPServerInterface(SFTPServerInterface):
    def __init__(self, server, *args, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.root = Path(server.root)
        self.short_name = server.short_name
        self.station_id = getattr(server, "station_id", None)

    def _real(self, path: str) -> Path:
        """Resolve o caminho SFTP dentro da raiz (sem sair dela)."""
        p = (self.root / path.lstrip("/")).resolve()
        if p != self.root and self.root not in p.parents:
            raise IOError("fora da pasta da estação")
        return p

    def list_folder(self, path):
        out = []
        for p in sorted(self._real(path).iterdir()):
            attr = SFTPAttributes.from_stat(p.stat())
            attr.filename = p.name
            out.append(attr)
        return out

    def stat(self, path):
        return SFTPAttributes.from_stat(self._real(path).stat())

    def lstat(self, path):
        return SFTPAttributes.from_stat(self._real(path).lstat())

    def _station(self):
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM stations WHERE short_name=?",
                (self.short_name,)).fetchone()
            return dict(row) if row else {}
        finally:
            conn.close()

    def open(self, path, flags, attr):
        # `flags` aqui já são os os.O_* do sistema: o paramiko converte as
        # flags do protocolo (SSH_FXF_*) antes de chamar este método
        # (SFTPServer._convert_pflags). NÃO usar as constantes SSH_FXF_*.
        real = self._real(path)
        real.parent.mkdir(parents=True, exist_ok=True)
        writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND
                                | os.O_CREAT | os.O_TRUNC))
        if not writing:
            return _SFTPHandle(real.open("rb"), self, path)
        # Escrita vai p/ temporário na mesma pasta e só troca o destino
        # no fechamento, depois de validar extensão/tamanho/cota/áudio:
        # upload inválido ou acima da cota NÃO destrói o arquivo atual
        # (antes o "wb" truncava o existente na abertura).
        from autodj import AUDIO_EXTS, folder_used_bytes, quota_for_station
        if real.suffix.lower() not in AUDIO_EXTS:
            raise IOError("formato não aceito (envie áudio)")
        station = self._station()
        append = bool(flags & os.O_APPEND) and real.exists()
        tmp = real.parent / f".sftp-upload-{uuid.uuid4().hex}{real.suffix.lower()}"
        if append:
            import shutil as _shutil
            _shutil.copy2(real, tmp)
            f = tmp.open("r+b")
            f.seek(0, os.SEEK_END)
        else:
            f = tmp.open("w+b")
        handle = _SFTPHandle(f, self, path)
        handle._tmp = tmp
        handle._real = real
        handle._station = station
        handle._used = folder_used_bytes(self.root)
        handle._old_size = real.stat().st_size if real.exists() else 0
        handle._quota = quota_for_station(station, "station_media")
        return handle

    def remove(self, path):
        real = self._real(path)
        try:
            real.unlink()
        except FileNotFoundError:
            pass  # ja sumiu do disco: limpa o banco mesmo assim
        _remove_uploaded(self.short_name, path.lstrip("/"))
        return SFTP_OK

    def rename(self, oldpath, newpath):
        src, dst = self._real(oldpath), self._real(newpath)
        if dst.exists() and src != dst:
            from autodj import AUDIO_EXTS, probe_media
            if src.suffix.lower() in AUDIO_EXTS \
                    and not probe_media(src).get("ok"):
                raise IOError("arquivo inválido não sobrescreve o existente")
        src.rename(dst)
        _rename_uploaded(self.short_name, oldpath.lstrip("/"),
                         newpath.lstrip("/"))
        return SFTP_OK

    def mkdir(self, path, attr):
        self._real(path).mkdir(parents=True, exist_ok=True)
        return SFTP_OK

    def rmdir(self, path):
        self._real(path).rmdir()
        return SFTP_OK


class _SFTPHandle(paramiko.SFTPHandle):
    def __init__(self, f, iface, path):
        super().__init__(flags=0)
        self._f = f
        self._iface = iface
        self._path = path
        self._wrote = False
        self._tmp = None
        self._real = None
        self._failed = False

    def read(self, offset, length):
        self._f.seek(offset)
        return self._f.read(length)

    def write(self, offset, data):
        # O retorno de write() é o código de status SFTP (0 = OK) — não o
        # número de bytes, senão o cliente recebe "Failure"/"Unknown".
        if self._tmp is not None:
            from autodj import max_upload_bytes
            projected = max(offset + len(data),
                            self._tmp.stat().st_size if self._tmp.exists() else 0)
            if projected > max_upload_bytes() or \
                    self._used - self._old_size + projected > self._quota:
                # Acima do limite/cota: recusa o pedaço e descarta o
                # temporário no fechamento (existente intacto).
                self._failed = True
                raise IOError("cota de armazenamento da estação atingida")
        self._f.seek(offset)
        self._wrote = True
        self._f.write(data)
        return SFTP_OK

    def stat(self):
        return SFTPAttributes.from_stat(os.fstat(self._f.fileno()))

    def close(self):
        try:
            self._f.close()
        finally:
            if self._tmp is None:
                return
            if self._failed or not self._wrote:
                self._tmp.unlink(missing_ok=True)
                return
            # Valida (extensão/tamanho/cota/áudio) e só então troca.
            from autodj import UploadRejected, finalize_audio_upload
            try:
                finalize_audio_upload(
                    self._station, self._real, self._tmp,
                    self._iface.root, kind="station_media")
            except UploadRejected:
                self._tmp.unlink(missing_ok=True)
                return
            _import_uploaded(self._iface.short_name,
                             self._path.lstrip("/"))


class _SSHServer(ServerInterface):
    def __init__(self):
        self.root = ""
        self.short_name = ""
        self.station_id = None

    def check_auth_password(self, username, password):
        from auth import verify_password
        user = _find_sftp_user(username)
        if not user:
            return paramiko.AUTH_FAILED
        if not verify_password(password, user["password_hash"]):
            return paramiko.AUTH_FAILED
        self.short_name = user["short_name"]
        self.station_id = user.get("station_id")
        from autodj import media_dir
        self.root = str(media_dir(self.short_name))
        return paramiko.AUTH_SUCCESSFUL

    def check_auth_publickey(self, username, key):
        # Chaves públicas cadastradas no usuário SFTP (campo
        # "SSH Public Keys" do modal; antes era ignorado e só senha
        # entrava). Compara o blob da chave apresentada.
        user = _find_sftp_user(username)
        if not user:
            return paramiko.AUTH_FAILED
        stored = str(user.get("public_keys") or "")
        if not stored.strip():
            return paramiko.AUTH_FAILED
        import base64 as _b64
        presented = _b64.b64encode(key.asbytes()).decode()
        for line in stored.splitlines():
            parts = line.strip().split()
            blob = parts[1] if len(parts) >= 2 else (parts[0] if parts else "")
            if blob and blob == presented:
                self.short_name = user["short_name"]
                self.station_id = user.get("station_id")
                from autodj import media_dir
                self.root = str(media_dir(self.short_name))
                return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def get_allowed_auths(self, username):
        return "publickey,password"


def _serve_forever(port: int):
    """Loop principal do servidor SFTP (uma thread por conexão)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if HOST_KEY_FILE.exists():
        host_key = paramiko.RSAKey(filename=str(HOST_KEY_FILE))
    else:
        host_key = paramiko.RSAKey.generate(2048)
        host_key.write_private_key_file(str(HOST_KEY_FILE))
    # Tenta o bind por até 60 s: no restart, o processo antigo pode
    # demorar para soltar a porta, e desistir na primeira tentativa
    # deixava o SFTP morto até o próximo restart (mesmo caso da 8001,
    # visto 2026-12-09).
    import time as _time
    sock = None
    for _attempt in range(30):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
            sock.listen(50)
            break
        except OSError as e:
            try:
                sock.close()
            except Exception:
                pass
            sock = None
            if _attempt == 0:
                print(f"SFTP: porta {port} ocupada, tentando de novo "
                      f"por 60 s ({e})")
            _time.sleep(2)
    if sock is None:
        print(f"AVISO: SFTP não iniciou: porta {port} ocupada após 60 s")
        return
    _running["running"] = True
    _running["port"] = port
    print(f"SFTP ouvindo na porta {port} (pasta de mídia de cada estação)")
    while True:
        try:
            client, _addr = sock.accept()
        except OSError:
            break
        threading.Thread(target=_handle_client,
                         args=(client, host_key), daemon=True).start()


def _handle_client(client, host_key):
    try:
        transport = Transport(client)
        transport.add_server_key(host_key)
        server = _SSHServer()
        transport.set_subsystem_handler(
            "sftp", SFTPServer, _SFTPServerInterface)
        transport.start_server(server=server)
        chan = transport.accept(30)
        while chan is not None and transport.is_active():
            time.sleep(0.5)
    except Exception:
        import traceback
        traceback.print_exc()
    finally:
        try:
            client.close()
        except Exception:
            pass


def start_sftp_server(port: int = DEFAULT_PORT):
    """Inicia o SFTP numa thread daemon. Não trava o startup se falhar."""
    if not HAS_PARAMIKO:
        _running["error"] = "paramiko não instalado (pip install paramiko)"
        print("AVISO: SFTP desligado —", _running["error"])
        return
    if port <= 0:
        _running["error"] = "porta SFTP inválida"
        return
    try:
        threading.Thread(target=_serve_forever, args=(port,),
                         daemon=True).start()
    except OSError as e:
        _running["error"] = f"não foi possível ouvir na porta {port}: {e}"
        print("AVISO: SFTP desligado —", _running["error"])
