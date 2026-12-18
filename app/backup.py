"""Backup e restore no formato do AzuraCast original.

Formato (global, não por estação):
- Arquivo `.zip` ou `.tar.gz`
- `tmp/azuracast_backup_mariadb/db.sql` — dump do banco
- `var/azuracast/stations/<nome-curto>/media/` — mídia de cada estação

O backup é gerado pelo AzuraCast original (pelo usuário) e importado aqui.
A exportação gera o mesmo layout de pastas/arquivos.

Ida-e-volta do backup PRÓPRIO (auditoria 2026-12-13): o db.sql exportado
carrega TODOS os campos que o painel guarda (estação, playlists incl.
remotas/vinhetas, mídia com metadados editados e caminho relativo com
subpasta, DJs e agenda de DJ, mounts, webhooks com config, remotos com
senhas, agendas, usuários/papéis/permissões, podcasts, SFTP, HLS, site,
configurações, campos personalizados e cotas) e a importação é
idempotente: importar o mesmo backup de novo ATUALIZA os registros
existentes (chave natural) em vez de duplicar. Antes, webhooks/remotos/
agendas/podcasts nem eram exportados, playlist remota virava playlist de
músicas, estação desativada voltava ligada, metadado editado era trocado
pela tag do arquivo, capa personalizada sumia e reimportar duplicava
playlists/DJs/permissões. Os arquivos de `troco/stations/<radio>/`
(capas, branding, gravações...) e `troco/hora_certa/` também são
restaurados — antes iam no zip e eram ignorados na volta.

ATENÇÃO: o backup contém senhas/hashes (usuários, DJs, remotos, fonte da
estação) — é arquivo sensível, só para o admin.
"""

import json
import os
import re
import sqlite3
import shutil
import tarfile
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from autodj import AUDIO_EXTS, extract_cover_art, media_dir, probe_media
from database import get_conn

BASE = Path(__file__).resolve().parent.parent
BACKUP_DIR = BASE / "data" / "backups"


def _sql_escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    # \n/\r escapados: quebra de linha literal dentro do INSERT
    # dessincronizava o parser (letra de música, descrição...).
    return "'" + (str(value).replace("\\", "\\\\").replace("'", "''")
                  .replace("\n", "\\n").replace("\r", "\\r")) + "'"


def _normalize_days(days) -> str:
    """Dias de agenda importados -> CSV ISO 1=seg..7=dom.

    Aceita lista JSON do oficial, CSV ISO e o legado do painel
    (0=dom..6=sab, so 0 vira 7). Vazio/invalido = todos os dias.
    """
    if isinstance(days, str) and days.strip().startswith("["):
        try:
            days = json.loads(days)
        except Exception:
            days = None
    if isinstance(days, (list, tuple)):
        raw = list(days)
    else:
        raw = str(days or "").split(",")
    out = []
    for part in raw:
        try:
            d = int(str(part).strip())
        except (TypeError, ValueError):
            continue
        if d == 0:
            d = 7
        if 1 <= d <= 7 and d not in out:
            out.append(d)
    return ",".join(str(d) for d in sorted(out)) or "1,2,3,4,5,6,7"


def _hhmm_value(v) -> str:
    """Horário de agenda -> 'HH:MM'. Oficial grava inteiro HHMM
    (800 = 08:00, 0 = 00:00); o painel grava texto 'HH:MM'."""
    if isinstance(v, str) and ":" in v:
        parts = v.strip().split(":")
        try:
            return "%02d:%02d" % (int(parts[0]) % 24, int(parts[1]) % 60)
        except (ValueError, IndexError):
            return "00:00"
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        return "00:00"
    return "%02d:%02d" % ((v // 100) % 24, (v % 100) % 60)


def _triggers_csv(v) -> str:
    """Triggers de webhook: oficial grava lista JSON, painel grava CSV."""
    if isinstance(v, (list, tuple)):
        return ",".join(str(x) for x in v) or "song_change"
    s = str(v or "").strip()
    if s.startswith("["):
        try:
            return ",".join(str(x) for x in json.loads(s)) or "song_change"
        except Exception:
            pass
    return s or "song_change"


def _rel_station_file(path, short):
    """Caminho guardado no banco -> relativo à pasta da estação
    (ex.: 'art/12.jpg'), para restaurar em outra máquina/pasta.
    Fora da pasta da estação, devolve só o nome do arquivo."""
    if not path:
        return ""
    p = str(path).replace("\\", "/")
    marker = f"/stations/{short}/"
    if marker in p:
        return p.split(marker, 1)[1]
    if p.startswith(f"stations/{short}/"):
        return p.split(f"stations/{short}/", 1)[1]
    return p.rsplit("/", 1)[-1]


def _media_rel_path(row, short):
    """Caminho da mídia relativo à pasta media/ da estação, COM
    subpasta. Antes exportava só o nome do arquivo: com o mesmo nome
    em pastas diferentes as ligações playlist<->música colapsavam
    (7.367 de 7.387 mídias reais estão em subpastas)."""
    p = str(row.get("path") or "").replace("\\", "/")
    marker = f"/stations/{short}/media/"
    if marker in p:
        return p.split(marker, 1)[1]
    try:
        return str(Path(p).relative_to(media_dir(short))).replace(os.sep, "/")
    except Exception:
        pass
    if "/media/" in p:
        return p.split("/media/", 1)[1]
    return row.get("filename") or p.rsplit("/", 1)[-1]


BACKUP_EXTS = (".zip", ".tgz", ".tar.gz", ".tzst")
_FORMAT_EXT = {"zip": ".zip", "tgz": ".tgz", "tzst": ".tzst"}


def _backup_settings():
    try:
        from database import get_settings
        return get_settings()
    except Exception:
        return {}


def resolve_backup_dir(storage_location=None) -> Path:
    """Pasta do backup conforme backup_storage_location/manual.

    Só local de armazenamento local (adapter local/vazio com path)
    é suportado; S3/Dropbox recusam com erro honesto em vez de
    gravar em outro lugar fingindo que foi para lá."""
    settings = _backup_settings()
    loc_id = storage_location
    if loc_id in (None, ""):
        loc_id = settings.get("backup_storage_location")
    if loc_id in (None, "", 0, "0"):
        return BACKUP_DIR
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM storage_locations WHERE id=?",
            (int(loc_id),)).fetchone()
    except Exception:
        row = None
    finally:
        conn.close()
    if row is None:
        raise ValueError("Local de armazenamento de backup não encontrado.")
    adapter = str(row["adapter"] or "local").lower()
    if adapter not in ("local", "filesystem", ""):
        raise ValueError(
            f"Backup em armazenamento {adapter} não é suportado nesta "
            "versão; escolha um local de backup local.")
    path = str(row["path"] or "").strip()
    if not path:
        return BACKUP_DIR
    return Path(path)


def backup_dirs():
    """Pasta padrão + todos os locais de backup locais cadastrados
    (backup manual pode ter ido para qualquer um deles; listar/baixar
    precisa achar o arquivo onde ele foi gravado)."""
    dirs = [BACKUP_DIR]
    try:
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT adapter, path FROM storage_locations"
                " WHERE type='backup'").fetchall()
        finally:
            conn.close()
        for row in rows:
            if str(row["adapter"] or "local").lower() not in (
                    "local", "filesystem", ""):
                continue
            path = str(row["path"] or "").strip()
            if path and Path(path) not in dirs:
                dirs.append(Path(path))
    except Exception:
        pass
    return dirs


def find_backup(name: str):
    safe = Path(str(name or "")).name
    if not safe.lower().endswith(BACKUP_EXTS):
        return None
    for folder in backup_dirs():
        path = folder / safe
        if path.is_file():
            return path
    return None


def prune_old_backups(keep_days) -> int:
    """backup_keep_copies oficial: apaga backups automáticos com mais
    de N dias (0 = nunca apaga). Só arquivos troco_radios_backup_*."""
    try:
        days = int(keep_days or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        return 0
    import time as _time
    cutoff = _time.time() - days * 86400
    removed = 0
    for folder in backup_dirs():
        if not folder.exists():
            continue
        for path in folder.glob("troco_radios_backup_*"):
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
    return removed


def record_backup_result(output: str):
    """backup_last_run/backup_last_output p/ a tela de Backups."""
    import time as _time
    try:
        conn = get_conn()
        for key, value in (("backup_last_run", str(int(_time.time()))),
                           ("backup_last_output", str(output)[:4000])):
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))
        conn.commit()
        conn.close()
        from database import clear_settings_cache
        clear_settings_cache()
    except Exception:
        pass


class _BackupArchive:
    """Escritor zip/tgz/tzst com a mesma interface (streaming)."""

    def __init__(self, part: Path, fmt: str):
        self.part = part
        self.fmt = fmt
        self.zf = None
        self.tf = None
        self.proc = None

    def __enter__(self):
        if self.fmt == "zip":
            self.zf = zipfile.ZipFile(
                self.part, "w", zipfile.ZIP_DEFLATED)
        elif self.fmt == "tgz":
            self.tf = tarfile.open(self.part, "w:gz")
        elif self.fmt == "tzst":
            import subprocess
            zstd = shutil.which("zstd")
            if not zstd:
                raise ValueError(
                    "Formato ZStd indisponível: binário zstd não "
                    "encontrado no servidor. Use Zip ou TarGz.")
            self.proc = subprocess.Popen(
                [zstd, "-q", "-f", "-o", str(self.part)],
                stdin=subprocess.PIPE)
            self.tf = tarfile.open(fileobj=self.proc.stdin, mode="w|")
        else:
            raise ValueError(f"Formato de backup inválido: {self.fmt}")
        return self

    def add_file(self, src: Path, arc: str):
        if self.zf is not None:
            compress = (zipfile.ZIP_STORED
                        if src.suffix.lower() in AUDIO_EXTS
                        else zipfile.ZIP_DEFLATED)
            self.zf.write(src, arc, compress_type=compress)
        else:
            self.tf.add(src, arcname=arc, recursive=False)

    def __exit__(self, exc_type, exc, tb):
        if self.zf is not None:
            self.zf.close()
        if self.tf is not None:
            self.tf.close()
        if self.proc is not None:
            if self.proc.stdin:
                try:
                    self.proc.stdin.close()
                except Exception:
                    pass
            code = self.proc.wait()
            if exc_type is None and code != 0:
                raise ValueError("Falha ao comprimir backup com zstd.")
        return False


def export_backup(exclude_media=None, storage_location=None,
                  filename=None, backup_format=None) -> Path:
    """Gera um backup no formato do AzuraCast e retorna o caminho do .zip.

    Streaming de verdade: cada arquivo vai direto da origem para o
    zip (zf.write le em pedacos), SEM copytree para /tmp antes.
    Midia uma vez (layout oficial), troco/stations sem a pasta media/
    (so capas/branding/gravacoes/etc.), db.sql gerado em fluxo e o
    snapshot SQLite num arquivo temporario pequeno (so o banco),
    apagado ao fim. Audio ja comprimido entra STORED (deflate so
    gastava CPU); texto/banco entram DEFLATED. Falha no meio nao
    deixa zip parcial com nome final: escreve .part e renomeia.
    """
    from database import connect_sqlite, setting_bool

    settings = _backup_settings()
    if exclude_media is None:
        exclude_media = setting_bool(
            settings, "backup_exclude_media", False)
    fmt = str(backup_format or settings.get("backup_format")
              or "zip").strip().lower()
    if filename:
        safe_name = Path(str(filename)).name
        lower = safe_name.lower()
        for cand, ext in _FORMAT_EXT.items():
            if lower.endswith(ext):
                fmt = cand
                break
        else:
            if lower.endswith(".tar.gz"):
                fmt = "tgz"
            else:
                safe_name += _FORMAT_EXT.get(fmt, ".zip")
    else:
        safe_name = None
    if fmt not in _FORMAT_EXT:
        raise ValueError(f"Formato de backup inválido: {fmt}")
    dest_dir = resolve_backup_dir(storage_location)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / (safe_name
                      or f"troco_radios_backup_{stamp}{_FORMAT_EXT[fmt]}")
    part = dest_dir / f".{out.name}.part"
    seen = set()

    def _add_file(zf, src: Path, arc: str):
        arc = arc.replace(os.sep, "/")
        if arc in seen or not src.is_file():
            return
        seen.add(arc)
        zf.add_file(src, arc)

    def _add_tree(zf, src_root: Path, arc_root: str, skip_top=()):
        if not src_root.exists():
            return
        for dirpath, dirnames, filenames in os.walk(src_root):
            dirnames.sort()
            rel_dir = Path(dirpath).relative_to(src_root)
            if rel_dir == Path("."):
                dirnames[:] = [d for d in dirnames if d not in skip_top]
            for name in sorted(filenames):
                src = Path(dirpath) / name
                arc = f"{arc_root}/{(rel_dir / name).as_posix()}"
                _add_file(zf, src, arc)

    conn = get_conn()
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}

        def rows_of(table):
            if table not in tables:
                return [], []
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
            return cols, rows

        stations = rows_of("stations")[1]
        short_by_id = {st["id"]: st["short_name"] for st in stations}

        def dump(table, cols, rows):
            yield ("CREATE TABLE IF NOT EXISTS `%s` (%s);\n" % (
                table, ", ".join("`%s` TEXT" % c for c in cols)))
            for r in rows:
                yield ("INSERT INTO `%s` (%s) VALUES (%s);\n" % (
                    table, ", ".join("`%s`" % c for c in cols),
                    ", ".join(_sql_escape(r.get(c)) for c in cols)))

        def dump_table(out_name, src_table, rename=None, drop=(),
                       transform=None):
            """Exporta a tabela inteira (todas as colunas), com
            renomeações para os nomes que o importador/oficial usa."""
            rename = rename or {}
            cols, rows = rows_of(src_table)
            if not cols:
                return
            out_cols = [rename.get(c, c) for c in cols if c not in drop]
            out_rows = []
            for r in rows:
                nr = {rename.get(c, c): r.get(c) for c in cols
                      if c not in drop}
                if transform:
                    transform(nr, r)
                out_rows.append(nr)
            yield from dump(out_name, out_cols, out_rows)

        def db_sql_lines():
            yield "-- AzuraCast (Python) backup\n"
            yield "-- Gerado em " + stamp + "\n\n"
            # Estação inteira (menos ids de local de armazenamento e
            # caminhos da máquina, que são refeitos na restauração).
            yield from dump_table(
                "station", "stations",
                drop=("media_storage_location_id",
                      "recordings_storage_location_id",
                      "podcasts_storage_location_id",
                      "radio_base_dir", "queue_cleared_until",
                      "created_at"),
                transform=lambda nr, r: nr.update(
                    fallback_path=_rel_station_file(
                        r.get("fallback_path"), r["short_name"])
                    if r.get("fallback_path") else ""))
            yield from dump_table("station_playlist_folder",
                                  "playlist_folders")
            # Playlist inteira: source/remote_url/is_jingle/is_enabled/
            # trigger/play_order... (antes só nome/tipo/peso: relay
            # virava playlist de músicas ligada).
            yield from dump_table("station_playlist", "playlists")
            # Mídia com metadados editados + caminho relativo completo.
            def _media_tx(nr, r):
                short = short_by_id.get(r.get("station_id"), "")
                nr["path"] = _media_rel_path(r, short)
                nr["art_file"] = _rel_station_file(r.get("art_path"), short)
            mcols, mrows = rows_of("media")
            if mcols:
                out_cols = [("length" if c == "duration" else c)
                            for c in mcols if c not in ("created_at",)]
                out_cols.append("art_file")
                out_rows = []
                for r in mrows:
                    nr = {("length" if c == "duration" else c): r.get(c)
                          for c in mcols if c != "created_at"}
                    _media_tx(nr, r)
                    out_rows.append(nr)
                yield from dump("station_media", out_cols, out_rows)
            yield from dump(
                "station_playlist_media",
                ["id", "playlist_id", "media_id", "weight"],
                [dict(r) for r in conn.execute(
                    "SELECT rowid AS id, playlist_id, media_id,"
                    " position AS weight FROM playlist_media")])
            yield from dump_table(
                "station_streamer", "streamers",
                rename={"username": "streamer_username",
                        "password_hash": "streamer_password",
                        "is_enabled": "is_active"},
                transform=lambda nr, r: nr.update(
                    art_path=_rel_station_file(
                        r.get("art_path"),
                        short_by_id.get(r.get("station_id"), ""))))
            yield from dump_table("station_streamer_schedule",
                                  "streamer_schedule")
            yield from dump_table(
                "station_mount", "mount_points",
                rename={"format": "mount_format",
                        "bitrate": "mount_bitrate"},
                transform=lambda nr, r: nr.update(
                    intro_path=_rel_station_file(
                        r.get("intro_path"),
                        short_by_id.get(r.get("station_id"), ""))
                    if r.get("intro_path") else ""))
            # Webhooks (com config), remotos (com senhas) e agendas:
            # antes NÃO eram exportados e sumiam na restauração.
            yield from dump_table("station_webhook", "webhooks",
                                  rename={"url": "webhook_url"})
            yield from dump_table("station_remote", "station_remotes")
            yield from dump_table("station_schedule", "schedule")
            yield from dump_table(
                "users", "users",
                rename={"password_hash": "auth_password"})
            yield from dump_table("role", "roles")
            yield from dump_table("role_permissions", "role_permissions")
            yield from dump_table("user_has_role", "user_roles")
            yield from dump_table(
                "podcast", "podcasts", drop=("created_at",),
                transform=lambda nr, r: nr.update(
                    art_path=_rel_station_file(
                        r.get("art_path"),
                        short_by_id.get(r.get("station_id"), ""))))
            yield from dump_table("podcast_episode", "podcast_episodes",
                                  drop=("created_at",))
            # Extras do painel (sem equivalente oficial).
            yield from dump_table("troco_sftp_user", "sftp_users",
                                  drop=("created_at",))
            yield from dump_table("troco_hls_stream", "station_hls_streams")
            yield from dump_table("troco_setting", "settings")
            yield from dump_table("troco_station_site", "station_site")
            yield from dump_table("troco_custom_field", "custom_fields")
            yield from dump_table("troco_media_custom_field",
                                  "media_custom_fields")
            yield from dump_table("troco_playlist_group", "playlist_groups")
            yield from dump_table("troco_playlist_member",
                                  "playlist_members")
            yield from dump_table("troco_playlist_group_member",
                                  "playlist_group_members")
            # Cota de cada local da estação (mídia/gravações/podcasts).
            if "storage_locations" in tables:
                quota_rows = []
                locs = {r["id"]: dict(r) for r in conn.execute(
                    "SELECT * FROM storage_locations")}
                for st in stations:
                    for col, stype in (
                            ("media_storage_location_id", "station_media"),
                            ("recordings_storage_location_id",
                             "station_recordings"),
                            ("podcasts_storage_location_id",
                             "station_podcasts")):
                        loc = locs.get(st.get(col))
                        if loc and loc.get("quota_bytes") is not None:
                            quota_rows.append({
                                "station_id": st["id"], "type": stype,
                                "quota_bytes": loc["quota_bytes"]})
                yield from dump("troco_station_quota",
                                ["station_id", "type", "quota_bytes"],
                                quota_rows)

        db_tmp = None
        sql_tmp = None
        try:
            with _BackupArchive(part, fmt) as zf:
                fd, sql_name = tempfile.mkstemp(
                    prefix="troco-db-sql-", suffix=".sql",
                    dir=str(dest_dir))
                sql_tmp = Path(sql_name)
                with os.fdopen(fd, "wb") as fh:
                    for line in db_sql_lines():
                        fh.write(line.encode("utf-8"))
                _add_file(zf, sql_tmp,
                          "tmp/azuracast_backup_mariadb/db.sql")
                for st in stations:
                    short = st["short_name"]
                    if not exclude_media:
                        _add_tree(
                            zf, media_dir(short),
                            f"var/azuracast/stations/{short}/media")
                    _add_tree(
                        zf, BASE / "data" / "stations" / short,
                        f"troco/stations/{short}",
                        skip_top=("media", "hls"))
                db_src = BASE / "data" / "azuracast.db"
                if db_src.exists():
                    fd, tmp_name = tempfile.mkstemp(
                        prefix="troco-db-", suffix=".db",
                        dir=str(dest_dir))
                    os.close(fd)
                    db_tmp = Path(tmp_name)
                    src_conn = connect_sqlite(db_src)
                    dst_conn = connect_sqlite(db_tmp)
                    try:
                        with dst_conn:
                            src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                        src_conn.close()
                    _add_file(zf, db_tmp, "troco/azuracast.db")
                _add_tree(zf, BASE / "data" / "hora_certa",
                          "troco/hora_certa")
            part.replace(out)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        finally:
            if sql_tmp is not None:
                sql_tmp.unlink(missing_ok=True)
            if db_tmp is not None:
                db_tmp.unlink(missing_ok=True)
                Path(str(db_tmp) + "-wal").unlink(missing_ok=True)
                Path(str(db_tmp) + "-shm").unlink(missing_ok=True)
        return out
    finally:
        conn.close()

def _parse_sql_values(text: str):
    """Extrai as tuplas VALUES (...) de um INSERT, respeitando aspas simples."""
    tuples = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "(":
            depth = 0
            buf = []
            in_str = False
            j = i
            while j < n:
                ch = text[j]
                if in_str:
                    buf.append(ch)
                    if ch == "\\" and j + 1 < n:
                        # Escape do MySQL (\', \\, \n): nao fecha a string.
                        # Sem isto, titulo/letra com apostrofo dessincronizava
                        # o parser e milhares de midias/ligacoes sumiam.
                        buf.append(text[j + 1])
                        j += 1
                    elif ch == "'":
                        if j + 1 < n and text[j + 1] == "'":
                            buf.append("'")
                            j += 1
                        else:
                            in_str = False
                else:
                    if ch == "'":
                        in_str = True
                        buf.append(ch)
                    elif ch == "(":
                        depth += 1
                        buf.append(ch)
                    elif ch == ")":
                        depth -= 1
                        buf.append(ch)
                        if depth == 0:
                            break
                    else:
                        buf.append(ch)
                j += 1
            inner = "".join(buf)[1:-1]
            values = []
            cur = ""
            in_str = False
            k = 0
            while k < len(inner):
                ch = inner[k]
                if in_str:
                    cur += ch
                    if ch == "\\" and k + 1 < len(inner):
                        cur += inner[k + 1]
                        k += 1
                    elif ch == "'":
                        if k + 1 < len(inner) and inner[k + 1] == "'":
                            cur += "'"
                            k += 1
                        else:
                            in_str = False
                else:
                    if ch == "'":
                        in_str = True
                        cur += ch
                    elif ch == ",":
                        values.append(_sql_value(cur.strip()))
                        cur = ""
                    else:
                        cur += ch
                k += 1
            if cur.strip() != "":
                values.append(_sql_value(cur.strip()))
            tuples.append(values)
            i = j + 1
        else:
            i += 1
    return tuples


def _sql_value(raw: str):
    raw = raw.strip()
    if raw.upper() == "NULL":
        return None
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        body = raw[1:-1].replace("''", "'")
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "\r",
                      "t": "\t", "0": "\0"}.get(m.group(1), m.group(1)),
                      body)
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


_OFFICIAL_TABLES = {
    "station_playlist": "station_playlists",
    "station_mount": "station_mounts",
    "station_streamer": "station_streamers",
    "station_webhook": "station_webhooks",
    "station_remote": "station_remotes",
    "station_schedule": "station_schedules",
}


def _table_columns(db_sql: str, table: str):
    """Ordem das colunas pelo CREATE TABLE do dump oficial."""
    m = re.search(r"CREATE TABLE\s+`?" + re.escape(table) +
                  r"`?\s*\((.*?)\)\s*ENGINE", db_sql, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    cols = re.findall(r"^\s*`(\w+)`", m.group(1), re.MULTILINE)
    if len(cols) <= 1 and "," in m.group(1):
        # CREATE TABLE numa linha só (dump não-mysqldump): colunas são
        # os `nomes` no início ou logo depois de vírgula, fora de
        # PRIMARY KEY/KEY/UNIQUE/CONSTRAINT.
        body = re.sub(r"\b(?:PRIMARY KEY|UNIQUE KEY|KEY|INDEX|CONSTRAINT"
                      r"|FOREIGN KEY)\b[^,]*", "", m.group(1),
                      flags=re.IGNORECASE)
        cols = re.findall(r"(?:^|,)\s*`(\w+)`", body)
    return cols or None


def _parse_inserts(db_sql: str, table: str):
    """Retorna lista de dicts (coluna -> valor) dos INSERTs de uma tabela.

    Aceita o dump do AzuraCast oficial (tabelas no plural, INSERT sem
    lista de colunas — a ordem vem do CREATE TABLE) e o export do
    próprio painel (singular, com colunas)."""
    candidates = [table]
    if table in _OFFICIAL_TABLES:
        candidates.append(_OFFICIAL_TABLES[table])
    rows = []
    for candidate in candidates:
        pattern = re.compile(
            r"INSERT INTO\s+`?" + re.escape(candidate) + r"`?\s*"
            r"(?:\(([^)]+)\)\s*)?VALUES\s*(.+?);\s*(?=\n(?:INSERT INTO|CREATE TABLE|DROP TABLE|UNLOCK|/\*|--|$))",
            re.IGNORECASE | re.DOTALL,
        )
        schema_cols = _table_columns(db_sql, candidate)
        for match in pattern.finditer(db_sql):
            cols_raw, values_raw = match.group(1), match.group(2)
            cols = None
            if cols_raw:
                cols = [c.strip().strip("`").strip('"')
                        for c in cols_raw.split(",")]
            elif schema_cols:
                cols = schema_cols
            for values in _parse_sql_values(values_raw):
                if cols and len(cols) == len(values):
                    rows.append(dict(zip(cols, values)))
                else:
                    rows.append({i: v for i, v in enumerate(values)})
        if rows:
            break
    return rows


def _clean_title(title, artist):
    """Titulo derivado de nome de arquivo (lasgo_-_surrender) vira
    artista + titulo legiveis."""
    t=(title or "").strip()
    if "_" not in t:
        return title, artist
    def clean(x):
        x=re.sub(r"\(mp3_\d+k\)","",x,flags=re.I)
        x=re.sub(r"\s+"," ",x.replace("_"," ").replace("-"," - ")).strip(" -")
        return " ".join(w if w.isupper() and len(w)>1 else w.capitalize() for w in x.split(" "))
    if "_-_" in t:
        left,right=t.split("_-_",1)
        if not artist and not left.strip().isdigit():
            artist=clean(left); t=right
            if "_-_" in t and t.split("_-_")[0].strip().isdigit():
                t="_-_".join(t.split("_-_")[1:])
        elif left.strip().isdigit():
            t=right
    return clean(t), artist


# Campos da estação que a restauração aplica quando vêm no backup
# (próprio ou oficial). Fora da lista: ids de local de armazenamento,
# radio_base_dir e outros caminhos da máquina de origem.
_STATION_FIELDS = (
    "name", "description", "genre", "site_url", "timezone", "is_enabled",
    "enable_requests", "request_delay", "request_threshold",
    "requests_only_via_playlists", "crossfade",
    "autodj_duplicate_window", "autodj_artist_duplicate_window",
    "hls_segments_overhead", "live_broadcast_text", "station_config",
    "autodj_config", "hls_enabled", "enable_public_pages",
    "enable_on_demand", "enable_on_demand_download", "max_listeners",
    "source_password", "admin_password", "banned_ips",
    "banned_user_agents", "banned_countries", "hls_segment_duration",
    "hls_segments", "hls_show_in_player", "record_live", "record_format",
    "record_bitrate", "enable_public_api", "recent_songs_count",
    "autodj_crossfade_method", "autodj_manual", "autodj_queue_size",
    "autodj_avoid_artist_duplicates", "branding_offline_text",
    "branding_background_url", "branding_default_album_art_url",
    "branding_public_custom_css", "branding_public_custom_js",
    "max_bitrate", "max_mounts", "max_hls_streams", "enable_streamers",
    "disconnect_deactivate_streamer", "dj_mount_point", "dj_buffer",
    "hls_is_default", "allowed_ips", "enable_auto_cue",
    "enable_replaygain_metadata", "audio_processing_method",
    "crossfade_smart_high", "crossfade_smart_medium",
    "crossfade_smart_margin",
)


def import_backup(archive: Path, only_station: str = None,
                  import_users: bool = True) -> dict:
    """Importa um backup do AzuraCast (.zip ou .tar.gz). Retorna resumo.

    Idempotente: registro que já existe (mesma chave natural) é
    ATUALIZADO com os valores do backup, não duplicado — importar o
    mesmo backup duas vezes não dobra playlists/DJs/webhooks/agendas.
    Permissão de estação cuja estação não veio no backup é PULADA
    (antes virava permissão global). Mounts só são substituídos
    depois de validar as linhas do backup (antes apagava tudo e, se
    a linha era inválida, a estação ficava sem stream).
    """
    tmp = Path(tempfile.mkdtemp())
    try:
        name = archive.name.lower()
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(tmp)
        elif name.endswith((".tar.gz", ".tgz")):
            with tarfile.open(archive, "r:gz") as tf:
                try:
                    tf.extractall(tmp, filter="data")
                except TypeError:
                    tf.extractall(tmp)
        elif name.endswith(".tzst"):
            import subprocess
            zstd = shutil.which("zstd")
            if not zstd:
                raise ValueError(
                    "Backup .tzst: binário zstd não encontrado no servidor.")
            proc = subprocess.Popen(
                [zstd, "-d", "-q", "-c", str(archive)],
                stdout=subprocess.PIPE)
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    try:
                        tf.extractall(tmp, filter="data")
                    except TypeError:
                        tf.extractall(tmp)
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.wait() != 0:
                    raise ValueError("Backup .tzst inválido ou corrompido.")
        else:
            raise ValueError(
                "Formato de backup não suportado (use .zip, .tar.gz ou .tzst)")

        db_files = list(tmp.rglob("db.sql"))
        if not db_files:
            raise ValueError("db.sql não encontrado dentro do backup")
        db_sql = db_files[0].read_text(encoding="utf-8", errors="ignore")
        # Backup do próprio painel (tem o snapshot troco/azuracast.db
        # ou as tabelas troco_*): preserva valores exatos (ex.: buffer
        # remoto). Backup oficial segue as regras do projeto (buffer
        # remoto = 10, cotas 20/1/1 GB).
        own_backup = ((tmp / "troco" / "azuracast.db").exists()
                      or "troco_setting" in db_sql
                      or "troco_station_quota" in db_sql)

        # Backup próprio traz o snapshot troco/azuracast.db: ele é a
        # fonte completa (e resgata backup ANTIGO, cujo db.sql não
        # tinha webhooks/remotos/agendas nem subpasta da mídia — o
        # snapshot sempre teve tudo). Sem snapshot legível, vale o
        # db.sql (backup oficial ou próprio novo).
        _snapshot = {}

        def _load_snapshot():
            snap = tmp / "troco" / "azuracast.db"
            if not snap.exists():
                return
            try:
                sc = sqlite3.connect(
                    f"file:{snap}?mode=ro", uri=True, timeout=10)
                sc.row_factory = sqlite3.Row
                stables = {r[0] for r in sc.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}

                def srows(table):
                    if table not in stables:
                        return []
                    return [dict(r) for r in
                            sc.execute(f"SELECT * FROM {table}")]

                stations_s = srows("stations")
                if not stations_s:
                    sc.close()
                    return
                short_s = {s["id"]: s["short_name"] for s in stations_s}
                _snapshot["station"] = stations_s
                _snapshot["station_playlist_folder"] = \
                    srows("playlist_folders")
                _snapshot["station_playlist"] = srows("playlists")
                media_s = []
                for r in srows("media"):
                    short = short_s.get(r.get("station_id"), "")
                    r = dict(r)
                    r["path"] = _media_rel_path(r, short)
                    r["length"] = r.get("duration")
                    r["art_file"] = _rel_station_file(
                        r.get("art_path"), short)
                    media_s.append(r)
                _snapshot["station_media"] = media_s
                if "playlist_media" in stables:
                    _snapshot["station_playlist_media"] = [
                        dict(r) for r in sc.execute(
                            "SELECT rowid AS id, playlist_id, media_id,"
                            " position AS weight FROM playlist_media")]
                _snapshot["station_streamer"] = [
                    {**r, "streamer_username": r.get("username"),
                     "streamer_password": r.get("password_hash"),
                     "is_active": r.get("is_enabled")}
                    for r in srows("streamers")]
                _snapshot["station_streamer_schedule"] = \
                    srows("streamer_schedule")
                _snapshot["station_mount"] = [
                    {**r, "mount_format": r.get("format"),
                     "mount_bitrate": r.get("bitrate")}
                    for r in srows("mount_points")]
                _snapshot["station_webhook"] = [
                    {**r, "webhook_url": r.get("url")}
                    for r in srows("webhooks")]
                _snapshot["station_remote"] = srows("station_remotes")
                _snapshot["station_schedule"] = srows("schedule")
                _snapshot["users"] = [
                    {**r, "auth_password": r.get("password_hash")}
                    for r in srows("users")]
                _snapshot["role"] = srows("roles")
                _snapshot["role_permissions"] = \
                    srows("role_permissions")
                _snapshot["user_has_role"] = srows("user_roles")
                _snapshot["podcast"] = srows("podcasts")
                _snapshot["podcast_episode"] = srows("podcast_episodes")
                _snapshot["troco_sftp_user"] = srows("sftp_users")
                _snapshot["troco_hls_stream"] = \
                    srows("station_hls_streams")
                _snapshot["troco_setting"] = srows("settings")
                _snapshot["troco_station_site"] = srows("station_site")
                _snapshot["troco_custom_field"] = srows("custom_fields")
                _snapshot["troco_media_custom_field"] = \
                    srows("media_custom_fields")
                _snapshot["troco_playlist_group"] = \
                    srows("playlist_groups")
                _snapshot["troco_playlist_member"] = \
                    srows("playlist_members")
                _snapshot["troco_playlist_group_member"] = \
                    srows("playlist_group_members")
                locs = {r["id"]: r for r in srows("storage_locations")}
                quota_rows = []
                for st in stations_s:
                    for col, stype in (
                            ("media_storage_location_id", "station_media"),
                            ("recordings_storage_location_id",
                             "station_recordings"),
                            ("podcasts_storage_location_id",
                             "station_podcasts")):
                        loc = locs.get(st.get(col))
                        if loc and loc.get("quota_bytes") is not None:
                            quota_rows.append({
                                "station_id": st["id"], "type": stype,
                                "quota_bytes": loc["quota_bytes"]})
                _snapshot["troco_station_quota"] = quota_rows
                sc.close()
            except Exception:
                _snapshot.clear()

        _load_snapshot()
        _parsed = {}

        def rows(table):
            if _snapshot.get(table):
                return _snapshot[table]
            if table not in _parsed:
                _parsed[table] = _parse_inserts(db_sql, table)
            return _parsed[table]

        conn = get_conn()
        _cols_cache = {}

        def table_cols(table):
            if table not in _cols_cache:
                _cols_cache[table] = {r[1] for r in conn.execute(
                    f"PRAGMA table_info({table})")}
            return _cols_cache[table]

        def save(table, existing_id, values):
            """Insere ou atualiza filtrando colunas que existem.
            Retorna (id, criou?)."""
            cols = table_cols(table)
            vals = {k: v for k, v in values.items() if k in cols}
            if existing_id:
                if vals:
                    conn.execute(
                        f"UPDATE {table} SET "
                        + ", ".join(f"{k}=?" for k in vals)
                        + " WHERE id=?",
                        (*vals.values(), existing_id))
                return existing_id, False
            cur = conn.execute(
                f"INSERT INTO {table} ({', '.join(vals)})"
                f" VALUES ({', '.join('?' * len(vals))})",
                tuple(vals.values()))
            return cur.lastrowid, True

        def match_one(table, where, params, used):
            """Primeiro registro existente com a chave natural ainda
            não consumido nesta importação (homônimos casam na ordem,
            sem duplicar nem colapsar)."""
            for r in conn.execute(
                    f"SELECT id FROM {table} WHERE {where} ORDER BY id",
                    params).fetchall():
                if r["id"] not in used:
                    used.add(r["id"])
                    return r["id"]
            return None

        def count(summary, key, created):
            if created:
                summary[key] = summary.get(key, 0) + 1
            else:
                summary[key + "_updated"] = \
                    summary.get(key + "_updated", 0) + 1

        summary = {"stations": 0, "playlists": 0, "media": 0}
        old_to_new_station = {}
        new_station_ids = set()
        short_by_new_id = {}

        # ---- Estações ----
        for row in rows("station"):
            sname = row.get("name", row.get(1, ""))
            short = row.get("short_name", row.get(2, ""))
            if not short:
                continue
            if only_station and short != only_station:
                continue
            values = {}
            for field in _STATION_FIELDS:
                if row.get(field) is not None:
                    values[field] = row[field]
            values.setdefault("name", sname or short)
            values.setdefault("description",
                              row.get("description", row.get(3, "")) or "")
            values.setdefault("genre", row.get("genre") or "")
            if not values.get("site_url") and row.get("url"):
                values["site_url"] = row["url"]
            values["timezone"] = (row.get("timezone")
                                  or row.get(10) or "America/Sao_Paulo")
            # Tipo de frontend/backend que o painel não roda não entra
            # (oficial pode vir 'shoutcast'; aqui é Icecast/Liquidsoap).
            if row.get("frontend_type") in ("icecast", "none", "remote"):
                values["frontend_type"] = row["frontend_type"]
            if row.get("backend_type") in ("liquidsoap", "none"):
                values["backend_type"] = row["backend_type"]
            if row.get("fallback_path"):
                fb = _rel_station_file(row["fallback_path"], short)
                dest = BASE / "data" / "stations" / short / fb
                values["fallback_path"] = str(dest)
            existing = conn.execute(
                "SELECT id FROM stations WHERE short_name=?",
                (short,)).fetchone()
            if existing:
                sid, created = save("stations", existing["id"], values)
            else:
                values["short_name"] = short
                sid, created = save("stations", None, values)
                new_station_ids.add(sid)
            count(summary, "stations", created)
            # Porta do DJ: preserva a do backup se estiver livre (ou
            # já for desta estação); senão próxima livre a partir de
            # 8001 — duas estações na mesma porta quebram o encoder.
            if row.get("dj_port"):
                try:
                    wanted = int(row["dj_port"])
                except (TypeError, ValueError):
                    wanted = None
                if wanted:
                    taken = {r[0] for r in conn.execute(
                        "SELECT dj_port FROM stations WHERE id<>?",
                        (sid,)) if r[0]}
                    if wanted not in taken:
                        conn.execute(
                            "UPDATE stations SET dj_port=? WHERE id=?",
                            (wanted, sid))
                    else:
                        nxt = 8001
                        while nxt in taken:
                            nxt += 1
                        conn.execute(
                            "UPDATE stations SET dj_port=? WHERE id=?",
                            (nxt, sid))
            old_id = row.get("id", row.get(0))
            if old_id is not None:
                old_to_new_station[old_id] = sid
            short_by_new_id[sid] = short
        conn.commit()

        # ---- Pastas de playlist ----
        old_to_new_folder = {}
        for row in rows("station_playlist_folder"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid or not row.get("name"):
                continue
            existing = conn.execute(
                "SELECT id FROM playlist_folders"
                " WHERE station_id=? AND name=?",
                (sid, row["name"])).fetchone()
            fid, _ = save("playlist_folders",
                          existing["id"] if existing else None,
                          {"station_id": sid, "name": row["name"]})
            if row.get("id") is not None:
                old_to_new_folder[row["id"]] = fid
        conn.commit()

        # ---- Playlists (todos os campos; sem duplicar) ----
        old_to_new_playlist = {}
        _used_playlists = set()
        for row in rows("station_playlist"):
            sid = old_to_new_station.get(row.get("station_id", row.get(1)))
            pname = row.get("name", row.get(2, ""))
            if not sid or not pname:
                continue

            def _int(key, default=0):
                v = row.get(key)
                try:
                    return int(v) if v is not None else default
                except (TypeError, ValueError):
                    return default

            values = {
                "station_id": sid, "name": pname,
                "type": row.get("type", row.get(3, "default")) or "default",
                "weight": _int("weight", 3) or 3,
                # Oficial: play_per_songs (once_per_x_songs) /
                # play_per_minutes; trigger_value é nome do backup
                # próprio. Sem isto Apoio/VHT/Chamadas importavam
                # NULL e o motor inventava 10.
                "trigger_value": (_int("trigger_value")
                                  or _int("play_per_songs")),
                "is_enabled": 1 if row.get("is_enabled", 1) else 0,
                "include_in_requests":
                    1 if row.get("include_in_requests") else 0,
                "avoid_duplicates":
                    1 if row.get("avoid_duplicates", 1) else 0,
                "play_order": (row.get("play_order")
                               or row.get("playback_order")
                               or "shuffle"),
                "is_jingle": 1 if row.get("is_jingle") else 0,
                "play_per_hour_minute": _int("play_per_hour_minute"),
                "source": row.get("source") or "songs",
                "remote_url": (row.get("remote_url") or "").strip(),
                "remote_type": row.get("remote_type") or "stream",
                # Buffer remoto: backup próprio preserva; oficial = 10
                # (regra do projeto).
                "remote_buffer": (_int("remote_buffer", 10)
                                  if own_backup else 10),
                "play_per_minutes": _int("play_per_minutes"),
                "description": row.get("description") or "",
                "include_in_on_demand":
                    1 if row.get("include_in_on_demand") else 0,
                "keep_queue": 1 if (row.get("keep_queue")
                                    or row.get("preserve_queue_on_restart")) else 0,
                "backend_options": row.get("backend_options") or "{}",
                "is_time_announcement":
                    1 if row.get("is_time_announcement") else 0,
                "time_format": row.get("time_format") or "completo",
                "time_custom": row.get("time_custom") or "",
                "folder_id": old_to_new_folder.get(row.get("folder_id")),
            }
            existing_id = match_one(
                "playlists", "station_id=? AND name=?",
                (sid, pname), _used_playlists)
            pid, created = save("playlists", existing_id, values)
            _used_playlists.add(pid)
            count(summary, "playlists", created)
            if row.get("id", row.get(0)) is not None:
                old_to_new_playlist[row.get("id", row.get(0))] = pid
        conn.commit()

        # ---- DJs ----
        summary["streamers"] = 0
        old_to_new_streamer = {}
        for row in rows("station_streamer"):
            sid = old_to_new_station.get(row.get("station_id"))
            username = (row.get("streamer_username")
                        or row.get("username") or "")
            if not sid or not username:
                continue
            short = short_by_new_id.get(sid, "")
            art = row.get("art_path") or ""
            values = {
                "station_id": sid, "username": username,
                "password_hash": (row.get("streamer_password")
                                  or row.get("password") or ""),
                "display_name": row.get("display_name") or "",
                "is_enabled": 1 if row.get("is_active", 1) else 0,
                "enforce_schedule":
                    1 if row.get("enforce_schedule") else 0,
                "comments": row.get("comments") or "",
                "art_path": (str(BASE / "data" / "stations" / short
                                 / _rel_station_file(art, short))
                             if art else ""),
                "reactivate_at": row.get("reactivate_at") or "",
            }
            existing = conn.execute(
                "SELECT id FROM streamers"
                " WHERE station_id=? AND username=?",
                (sid, username)).fetchone()
            dj_id, created = save(
                "streamers", existing["id"] if existing else None, values)
            count(summary, "streamers", created)
            if row.get("id") is not None:
                old_to_new_streamer[row["id"]] = dj_id
        conn.commit()

        # ---- Mounts: valida ANTES de apagar/substituir ----
        summary["mounts"] = 0
        mount_rows = rows("station_mount")
        valid_mounts = {}
        for row in mount_rows:
            sid = old_to_new_station.get(row.get("station_id"))
            mname = (row.get("name") or "").strip()
            if not sid or not mname:
                continue
            try:
                bitrate = int(row.get("mount_bitrate")
                              or row.get("autodj_bitrate") or 128)
            except (TypeError, ValueError):
                continue
            if bitrate <= 0:
                continue
            valid_mounts.setdefault(sid, []).append((row, mname, bitrate))
        for sid, items in valid_mounts.items():
            short = short_by_new_id.get(sid, "")
            keep_ids = set()
            for row, mname, bitrate in items:
                intro = row.get("intro_path") or ""
                values = {
                    "station_id": sid, "name": mname,
                    "format": (row.get("mount_format")
                               or row.get("autodj_format") or "mp3"),
                    "bitrate": bitrate,
                    "is_default": 1 if row.get("is_default") else 0,
                    "is_enabled": 1 if row.get("is_enabled", 1) else 0,
                    "display_name": row.get("display_name") or "",
                    "is_public": 1 if row.get("is_public") else 0,
                    # Visibilidade nas páginas públicas é campo
                    # próprio (padrão oficial: visível). Sem importar,
                    # o mount caía no padrão da migração e sumia do
                    # player/dashboard (listen_url null, play morto).
                    "is_visible_on_public_pages":
                        1 if row.get("is_visible_on_public_pages", 1)
                        else 0,
                    "relay_url": row.get("relay_url") or "",
                    "fallback_mount": row.get("fallback_mount") or "",
                    "intro_path": (str(BASE / "data" / "stations" / short
                                       / _rel_station_file(intro, short))
                                   if intro else ""),
                    "custom_listen_url":
                        row.get("custom_listen_url") or "",
                    "max_listener_duration":
                        row.get("max_listener_duration") or 0,
                    "enable_autodj":
                        1 if row.get("enable_autodj", 1) else 0,
                }
                existing = conn.execute(
                    "SELECT id FROM mount_points"
                    " WHERE station_id=? AND name=?",
                    (sid, mname)).fetchone()
                mid, created = save(
                    "mount_points",
                    existing["id"] if existing else None, values)
                keep_ids.add(mid)
                count(summary, "mounts", created)
            # Só agora remove mounts que não estão no backup (URL
            # /listen/<radio>/<mount> igual à do backup). Se nenhuma
            # linha era válida, valid_mounts não tem a estação e os
            # mounts atuais ficam intactos.
            for r in conn.execute(
                    "SELECT id FROM mount_points WHERE station_id=?",
                    (sid,)).fetchall():
                if r["id"] not in keep_ids:
                    conn.execute(
                        "DELETE FROM mount_points WHERE id=?", (r["id"],))
        # Estação nova (ou sem nenhum mount) e sem mount no backup:
        # mount automático para não ficar sem stream.
        for sid in old_to_new_station.values():
            if sid in valid_mounts:
                continue
            has = conn.execute(
                "SELECT COUNT(*) FROM mount_points WHERE station_id=?",
                (sid,)).fetchone()[0]
            if not has:
                conn.execute(
                    "INSERT INTO mount_points (station_id, name, format,"
                    " bitrate, is_default) VALUES (?,?,?,?,1)",
                    (sid, "/radio.mp3", "mp3", 128))
        conn.commit()

        # ---- Usuários, papéis e permissões ----
        summary["users"] = 0
        old_to_new_role = {}
        _skip_users = bool(only_station) or not import_users
        for row in ([] if _skip_users else rows("role")):
            if not row.get("name"):
                continue
            existing = conn.execute(
                "SELECT id FROM roles WHERE name=?",
                (row["name"],)).fetchone()
            values = {"name": row["name"]}
            if row.get("permissions") is not None:
                values["permissions"] = row["permissions"]
            rid, _ = save("roles", existing["id"] if existing else None,
                          values)
            if row.get("id") is not None:
                old_to_new_role[row["id"]] = rid
        old_to_new_user = {}
        for row in ([] if _skip_users else rows("users")):
            if not row.get("email"):
                continue
            values = {
                "email": row["email"],
                "password_hash": (row.get("auth_password")
                                  or row.get("password") or ""),
                "name": row.get("name") or "",
            }
            if row.get("is_admin") is not None:
                values["is_admin"] = 1 if row["is_admin"] else 0
            if row.get("totp_secret") is not None:
                values["totp_secret"] = row["totp_secret"] or ""
                values["totp_enabled"] = \
                    1 if row.get("totp_enabled") else 0
            existing = conn.execute(
                "SELECT id FROM users WHERE email=?",
                (row["email"],)).fetchone()
            uid, created = save(
                "users", existing["id"] if existing else None, values)
            count(summary, "users", created)
            if row.get("id") is not None:
                old_to_new_user[row["id"]] = uid
        summary["permissions_skipped"] = 0
        for row in ([] if _skip_users else rows("role_permissions")):
            rid = old_to_new_role.get(row.get("role_id"))
            if not rid or not row.get("action_name"):
                continue
            if row.get("station_id") is None:
                sid = None  # global de verdade (veio NULL no backup)
            else:
                sid = old_to_new_station.get(row["station_id"])
                if sid is None:
                    # Permissão de estação que não veio no backup:
                    # PULA. Antes entrava com station_id NULL e virava
                    # permissão global (acesso a todas as rádios).
                    summary["permissions_skipped"] += 1
                    continue
            exists = conn.execute(
                "SELECT id FROM role_permissions WHERE role_id=?"
                " AND action_name=? AND station_id IS ?",
                (rid, row["action_name"], sid)).fetchone()
            if not exists:
                conn.execute(
                    "INSERT INTO role_permissions (role_id, station_id,"
                    " action_name) VALUES (?,?,?)",
                    (rid, sid, row["action_name"]))
        for row in ([] if _skip_users else rows("user_has_role")):
            uid = old_to_new_user.get(row.get("user_id"))
            rid = old_to_new_role.get(row.get("role_id"))
            if uid and rid:
                conn.execute(
                    "INSERT OR IGNORE INTO user_roles (user_id, role_id)"
                    " VALUES (?,?)", (uid, rid))
        if not _skip_users:
            conn.execute(
                "UPDATE users SET role_id = (SELECT ur.role_id"
                " FROM user_roles ur WHERE ur.user_id = users.id"
                " ORDER BY ur.role_id LIMIT 1)"
                " WHERE role_id IS NULL AND EXISTS (SELECT 1"
                " FROM user_roles ur WHERE ur.user_id = users.id)")
            conn.execute(
                "UPDATE users SET is_admin=1 WHERE id IN ("
                " SELECT ur.user_id FROM user_roles ur"
                " JOIN role_permissions rp ON rp.role_id=ur.role_id"
                " WHERE rp.action_name='administer all'"
                " AND rp.station_id IS NULL)")
        conn.commit()

        # ---- Arquivos do backup próprio (capas, branding, gravações,
        # podcasts da estação, Hora Certa) ----
        summary["files_restored"] = 0

        def _restore_tree(src_root, dest_root):
            if not src_root.exists():
                return
            for src in sorted(src_root.rglob("*")):
                if not src.is_file():
                    continue
                rel = src.relative_to(src_root)
                if ".." in rel.parts:
                    continue
                dest = dest_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                summary["files_restored"] += 1

        troco_root = tmp / "troco" / "stations"
        if troco_root.exists():
            for station_dir in troco_root.iterdir():
                if not station_dir.is_dir():
                    continue
                short = station_dir.name
                if only_station and short != only_station:
                    continue
                if short not in short_by_new_id.values():
                    continue
                _restore_tree(station_dir,
                              BASE / "data" / "stations" / short)
        if not only_station:
            _restore_tree(tmp / "troco" / "hora_certa",
                          BASE / "data" / "hora_certa")

        # ---- Logos/fundos oficiais (uploads/<apelido>/...) ----
        summary["logos"] = 0
        _uploads = tmp / "var" / "azuracast" / "storage" / "uploads"
        if _uploads.exists():
            for _udir in _uploads.iterdir():
                if not _udir.is_dir() or _udir.name == "browser_icon":
                    continue
                if only_station and _udir.name != only_station:
                    continue
                _row = conn.execute(
                    "SELECT id FROM stations WHERE short_name=?",
                    (_udir.name,)).fetchone()
                if not _row:
                    continue
                for _kind, _col in (("album_art",
                                     "branding_default_album_art_url"),
                                     ("background",
                                      "branding_background_url")):
                    for _ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                        _src = _udir / f"{_kind}{_ext}"
                        if _src.exists():
                            _dest_dir = (BASE / "data" / "stations"
                                         / _udir.name / "branding")
                            _dest_dir.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(_src, _dest_dir / f"{_kind}{_ext}")
                            conn.execute(
                                f"UPDATE stations SET {_col}=? WHERE id=?",
                                (f"/api/station/{_row['id']}/custom_assets/"
                                 f"{_kind}/file", _row["id"]))
                            summary["logos"] += 1
                            break
            conn.commit()

        # ---- Cotas de armazenamento ----
        if own_backup:
            try:
                from database import station_storage_location_id
            except Exception:
                station_storage_location_id = None
            for row in rows("troco_station_quota"):
                sid = old_to_new_station.get(row.get("station_id"))
                if not sid or not station_storage_location_id:
                    continue
                short = short_by_new_id.get(sid, "")
                try:
                    loc_id = station_storage_location_id(
                        conn, row["type"], short)
                    conn.execute(
                        "UPDATE storage_locations SET quota_bytes=?"
                        " WHERE id=?", (row["quota_bytes"], loc_id))
                    col = {"station_media": "media_storage_location_id",
                           "station_recordings":
                               "recordings_storage_location_id",
                           "station_podcasts":
                               "podcasts_storage_location_id"}.get(
                                   row["type"])
                    if col:
                        conn.execute(
                            f"UPDATE stations SET {col}=? WHERE id=?",
                            (loc_id, sid))
                except Exception:
                    pass
            conn.commit()
        else:
            # Oficial: cota do projeto (mídia 20 GB, gravações e
            # podcasts 1 GB), mesmo o backup vindo sem limite.
            _station_loc = {}
            for _srow in rows("station"):
                _nsid = old_to_new_station.get(_srow.get("id"))
                _row = conn.execute(
                    "SELECT short_name FROM stations WHERE id=?",
                    (_nsid,)).fetchone() if _nsid else None
                if _row:
                    for _key, _type in (
                            ("media_storage_location_id", "station_media"),
                            ("recordings_storage_location_id",
                             "station_recordings"),
                            ("podcasts_storage_location_id",
                             "station_podcasts")):
                        if _srow.get(_key) is not None:
                            _station_loc[_srow[_key]] = \
                                (_row["short_name"], _type)
            for _lrow in rows("storage_location"):
                _info = _station_loc.get(_lrow.get("id"))
                if not _info:
                    continue
                _short, _type = _info
                conn.execute(
                    "UPDATE storage_locations SET quota_bytes=?"
                    " WHERE type=? AND path LIKE ?",
                    ((20 if _type == "station_media" else 1) * 1024 ** 3,
                     _type, f"%/data/stations/{_short}%"))
            conn.commit()

        # ---- Webhooks (com config) ----
        summary["webhooks"] = 0
        _used_hooks = set()
        for row in rows("station_webhook"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid:
                continue
            config = row.get("config") or "{}"
            if isinstance(config, (dict, list)):
                config = json.dumps(config)
            url = row.get("webhook_url") or row.get("url") or ""
            if not url:
                # Oficial guarda a URL dentro do config JSON.
                try:
                    cfg = json.loads(config)
                    url = (cfg.get("webhook_url") or cfg.get("url")
                           or "")
                except Exception:
                    pass
            values = {
                "station_id": sid, "name": row.get("name") or "",
                "type": row.get("type") or "generic", "url": url,
                "triggers": _triggers_csv(row.get("triggers")),
                "is_enabled": 1 if row.get("is_enabled", 1) else 0,
                "config": config,
                "throttle_seconds": row.get("throttle_seconds") or 0,
            }
            existing_id = match_one(
                "webhooks", "station_id=? AND name=? AND type=?",
                (sid, values["name"], values["type"]), _used_hooks)
            hid, created = save("webhooks", existing_id, values)
            _used_hooks.add(hid)
            count(summary, "webhooks", created)
        conn.commit()

        # ---- Remotos (com senhas) ----
        summary["remotes"] = 0
        _used_remotes = set()
        for row in rows("station_remote"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid:
                continue
            values = {
                "station_id": sid,
                "type": row.get("type") or "icecast",
                "display_name": row.get("display_name") or "",
                "url": row.get("url") or "",
                "mount": row.get("mount") or "",
                "custom_listen_url": row.get("custom_listen_url") or "",
                "admin_password": row.get("admin_password") or "",
                "is_visible_on_public_pages":
                    1 if row.get("is_visible_on_public_pages", 1) else 0,
                "enable_autodj": 1 if row.get("enable_autodj") else 0,
                "autodj_format": row.get("autodj_format") or "mp3",
                "autodj_bitrate": row.get("autodj_bitrate") or 128,
                "source_port": row.get("source_port"),
                "source_mount": row.get("source_mount") or "",
                "source_username": row.get("source_username") or "",
                "source_password": row.get("source_password") or "",
                "is_public": 1 if row.get("is_public") else 0,
                "is_editable": 1 if row.get("is_editable", 1) else 0,
            }
            existing_id = match_one(
                "station_remotes",
                "station_id=? AND display_name=? AND url=? AND mount=?",
                (sid, values["display_name"], values["url"],
                 values["mount"]), _used_remotes)
            rid, created = save("station_remotes", existing_id, values)
            _used_remotes.add(rid)
            count(summary, "remotes", created)
        conn.commit()

        # ---- Podcasts e episódios ----
        summary["podcasts"] = 0
        old_to_new_podcast = {}
        _used_podcasts = set()
        for row in rows("podcast"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid:
                continue
            short = short_by_new_id.get(sid, "")
            art = row.get("art_path") or ""
            values = {
                "station_id": sid, "title": row.get("title") or "",
                "description": row.get("description") or "",
                "link": row.get("link") or "",
                "language": row.get("language") or "pt-BR",
                "author": row.get("author") or "",
                "email": row.get("email") or "",
                "explicit": 1 if row.get("explicit") else 0,
                "is_enabled": 1 if row.get("is_enabled", 1) else 0,
                "source": row.get("source") or "manual",
                "playlist_id": old_to_new_playlist.get(
                    row.get("playlist_id")),
                "category": row.get("category") or "",
                "art_path": (str(BASE / "data" / "stations" / short
                                 / _rel_station_file(art, short))
                             if art else ""),
            }
            existing_id = match_one(
                "podcasts", "station_id=? AND title=?",
                (sid, values["title"]), _used_podcasts)
            pod_id, created = save("podcasts", existing_id, values)
            _used_podcasts.add(pod_id)
            count(summary, "podcasts", created)
            if row.get("id") is not None:
                old_to_new_podcast[row["id"]] = pod_id
        summary["episodes"] = 0
        _used_episodes = set()
        for row in rows("podcast_episode"):
            pod_id = old_to_new_podcast.get(row.get("podcast_id"))
            if not pod_id:
                continue
            values = {
                "podcast_id": pod_id, "title": row.get("title") or "",
                "description": row.get("description") or "",
                "link": row.get("link") or "",
                "explicit": 1 if row.get("explicit") else 0,
                "publish_at": row.get("publish_at"),
                "season_number": row.get("season_number"),
                "episode_number": row.get("episode_number"),
                "media_path": row.get("media_path") or "",
                "media_filename": row.get("media_filename") or "",
                "duration": row.get("duration") or 0,
            }
            existing_id = match_one(
                "podcast_episodes",
                "podcast_id=? AND title=? AND season_number IS ?"
                " AND episode_number IS ?",
                (pod_id, values["title"], values["season_number"],
                 values["episode_number"]), _used_episodes)
            ep_id, created = save("podcast_episodes", existing_id, values)
            _used_episodes.add(ep_id)
            count(summary, "episodes", created)
        conn.commit()

        # ---- Agendas de playlist e de DJ ----
        summary["schedules"] = 0
        for row in rows("station_schedule"):
            start = _hhmm_value(row.get("start_time"))
            end = _hhmm_value(row.get("end_time"))
            if row.get("streamer_id") and not row.get("playlist_id"):
                # Agenda de DJ do oficial: dias ISO -> formato do
                # painel (0=dom..6=sab), uma linha por dia.
                dj_id = old_to_new_streamer.get(row["streamer_id"])
                if not dj_id:
                    continue
                for day in _normalize_days(row.get("days")).split(","):
                    dow = 0 if int(day) == 7 else int(day)
                    exists = conn.execute(
                        "SELECT id FROM streamer_schedule"
                        " WHERE streamer_id=? AND day_of_week=?"
                        " AND start_time=? AND end_time=?",
                        (dj_id, dow, start, end)).fetchone()
                    if not exists:
                        conn.execute(
                            "INSERT INTO streamer_schedule (streamer_id,"
                            " day_of_week, start_time, end_time)"
                            " VALUES (?,?,?,?)",
                            (dj_id, dow, start, end))
                        summary["schedules"] += 1
                continue
            pid = old_to_new_playlist.get(row.get("playlist_id"))
            sid = old_to_new_station.get(row.get("station_id"))
            if not pid:
                continue
            if not sid:
                r = conn.execute(
                    "SELECT station_id FROM playlists WHERE id=?",
                    (pid,)).fetchone()
                sid = r["station_id"] if r else None
            if not sid:
                continue
            values = {
                "playlist_id": pid, "station_id": sid,
                "start_time": start, "end_time": end,
                "days": _normalize_days(row.get("days")),
                "start_date": row.get("start_date") or "",
                "end_date": row.get("end_date") or "",
                "loop_once": 1 if row.get("loop_once") else 0,
                "block_requests": 1 if row.get("block_requests") else 0,
                "reset_queue": 1 if row.get("reset_queue") else 0,
                "reset_nested": 1 if row.get("reset_nested") else 0,
            }
            existing = conn.execute(
                "SELECT id FROM schedule WHERE playlist_id=?"
                " AND station_id=? AND start_time=? AND end_time=?"
                " AND days=?",
                (pid, sid, start, end, values["days"])).fetchone()
            _, created = save(
                "schedule", existing["id"] if existing else None, values)
            count(summary, "schedules", created)
        # Agenda de DJ do backup próprio.
        for row in rows("station_streamer_schedule"):
            dj_id = old_to_new_streamer.get(row.get("streamer_id"))
            if not dj_id:
                continue
            values = {
                "streamer_id": dj_id,
                "day_of_week": row.get("day_of_week"),
                "start_time": _hhmm_value(row.get("start_time")),
                "end_time": _hhmm_value(row.get("end_time")),
                "start_date": row.get("start_date"),
                "end_date": row.get("end_date"),
            }
            existing = conn.execute(
                "SELECT id FROM streamer_schedule WHERE streamer_id=?"
                " AND day_of_week=? AND start_time=? AND end_time=?",
                (dj_id, values["day_of_week"], values["start_time"],
                 values["end_time"])).fetchone()
            _, created = save(
                "streamer_schedule",
                existing["id"] if existing else None, values)
            count(summary, "schedules", created)
        conn.commit()

        # ---- Extras do painel: SFTP, HLS, site, configurações,
        # campos personalizados, grupos de playlist ----
        for row in rows("troco_sftp_user"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid or not row.get("username"):
                continue
            existing = conn.execute(
                "SELECT id FROM sftp_users"
                " WHERE station_id=? AND username=?",
                (sid, row["username"])).fetchone()
            save("sftp_users", existing["id"] if existing else None, {
                "station_id": sid, "username": row["username"],
                "password_hash": row.get("password_hash") or ""})
        for row in rows("troco_hls_stream"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid or not row.get("name"):
                continue
            existing = conn.execute(
                "SELECT id FROM station_hls_streams"
                " WHERE station_id=? AND name=?",
                (sid, row["name"])).fetchone()
            save("station_hls_streams",
                 existing["id"] if existing else None, {
                     "station_id": sid, "name": row["name"],
                     "format": row.get("format") or "aac",
                     "bitrate": row.get("bitrate") or 128})
        for row in rows("troco_station_site"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid:
                continue
            values = {k: v for k, v in row.items()
                      if k != "station_id" and isinstance(k, str)}
            values["station_id"] = sid
            existing = conn.execute(
                "SELECT station_id FROM station_site WHERE station_id=?",
                (sid,)).fetchone()
            if existing:
                cols = table_cols("station_site")
                vals = {k: v for k, v in values.items()
                        if k in cols and k != "station_id"}
                if vals:
                    conn.execute(
                        "UPDATE station_site SET "
                        + ", ".join(f"{k}=?" for k in vals)
                        + " WHERE station_id=?",
                        (*vals.values(), sid))
            else:
                save("station_site", None, values)
        if not only_station:
            for row in rows("troco_setting"):
                if row.get("key"):
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?,?)"
                        " ON CONFLICT(key) DO UPDATE SET"
                        " value=excluded.value",
                        (row["key"], row.get("value")))
        old_to_new_field = {}
        for row in rows("troco_custom_field"):
            if not row.get("short_name"):
                continue
            existing = conn.execute(
                "SELECT id FROM custom_fields WHERE short_name=?",
                (row["short_name"],)).fetchone()
            fid, _ = save(
                "custom_fields", existing["id"] if existing else None, {
                    "name": row.get("name") or "",
                    "short_name": row["short_name"],
                    "auto_assign": row.get("auto_assign") or ""})
            if row.get("id") is not None:
                old_to_new_field[row["id"]] = fid
        old_to_new_group = {}
        _used_groups = set()
        for row in rows("troco_playlist_group"):
            sid = old_to_new_station.get(row.get("station_id"))
            if not sid or not row.get("name"):
                continue
            existing_id = match_one(
                "playlist_groups", "station_id=? AND name=?",
                (sid, row["name"]), _used_groups)
            gid, _ = save("playlist_groups", existing_id, {
                "station_id": sid, "name": row["name"],
                "weight": row.get("weight") or 3,
                "is_enabled": 1 if row.get("is_enabled", 1) else 0,
                "position": row.get("position") or 0})
            _used_groups.add(gid)
            if row.get("id") is not None:
                old_to_new_group[row["id"]] = gid
        for row in rows("troco_playlist_member"):
            pid = old_to_new_playlist.get(row.get("playlist_id"))
            mid = old_to_new_playlist.get(row.get("member_playlist_id"))
            if pid and mid:
                conn.execute(
                    "INSERT INTO playlist_members (playlist_id,"
                    " member_playlist_id, weight) VALUES (?,?,?)"
                    " ON CONFLICT(playlist_id, member_playlist_id)"
                    " DO UPDATE SET weight=excluded.weight",
                    (pid, mid, row.get("weight") or 3))
        for row in rows("troco_playlist_group_member"):
            gid = old_to_new_group.get(row.get("group_id"))
            pid = old_to_new_playlist.get(row.get("playlist_id"))
            if gid and pid:
                conn.execute(
                    "INSERT INTO playlist_group_members (group_id,"
                    " playlist_id, weight) VALUES (?,?,?)"
                    " ON CONFLICT(group_id, playlist_id)"
                    " DO UPDATE SET weight=excluded.weight",
                    (gid, pid, row.get("weight") or 3))
        conn.commit()

        # ---- Mídia: metadados do backup + arquivos ----
        # Mapa (estação nova, caminho relativo) -> linha do backup, e
        # id antigo -> (estação, caminho relativo) para as ligações.
        media_meta = {}
        old_media_path = {}
        _loc_to_station = {}
        for _srow in rows("station"):
            _loc = _srow.get("media_storage_location_id")
            _nsid = old_to_new_station.get(_srow.get("id"))
            if _loc is not None and _nsid:
                _loc_to_station[_loc] = _nsid
        for row in rows("station_media"):
            if not row.get("path"):
                continue
            sid = (old_to_new_station.get(row.get("station_id"))
                   or _loc_to_station.get(row.get("storage_location_id")))
            rel = str(row["path"]).replace("\\", "/").lstrip("/")
            if sid:
                media_meta[(sid, rel)] = row
            if row.get("id") is not None:
                old_media_path[row["id"]] = (sid, rel)

        old_to_new_media = {}
        stations_root = tmp / "var" / "azuracast" / "stations"
        if stations_root.exists():
            for station_dir in sorted(stations_root.iterdir()):
                short = station_dir.name
                if only_station and short != only_station:
                    continue
                row = conn.execute(
                    "SELECT id FROM stations WHERE short_name=?",
                    (short,)).fetchone()
                if not row:
                    continue
                sid = row["id"]
                media_src = station_dir / "media"
                if not media_src.exists():
                    continue
                dest_dir = media_dir(short)
                files = [p for p in sorted(media_src.rglob("*"))
                         if p.is_file()]
                # Backup antigo (só nome do arquivo): casa pelo nome
                # quando ele é único na estação.
                by_name = {}
                for p in files:
                    if ".albumart" not in p.parts:
                        by_name.setdefault(p.name, []).append(p)
                for src in files:
                    if ".albumart" in src.parts:
                        art_dest = (BASE / "data" / "stations" / short
                                    / "art" / src.name)
                        art_dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, art_dest)
                        continue
                    if src.suffix.lower() not in AUDIO_EXTS:
                        continue
                    rel = src.relative_to(media_src).as_posix()
                    dest = dest_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
                    meta_row = media_meta.get((sid, rel))
                    if meta_row is None:
                        # caminho sem subpasta (backup antigo/oficial
                        # com path diferente): nome único casa.
                        cand = media_meta.get((sid, src.name))
                        if cand is not None and \
                                len(by_name.get(src.name, [])) == 1:
                            meta_row = cand
                    existing = conn.execute(
                        "SELECT id, art_path FROM media"
                        " WHERE station_id=? AND path=?",
                        (sid, str(dest))).fetchone()
                    if meta_row is not None and \
                            (meta_row.get("title") is not None):
                        # Metadado editado no painel manda; tag do
                        # arquivo só entra se o backup não tem.
                        values = {
                            "station_id": sid, "path": str(dest),
                            "filename": dest.name,
                            "title": meta_row.get("title") or "",
                            "artist": meta_row.get("artist") or "",
                            "album": meta_row.get("album") or "",
                            "duration": meta_row.get("length")
                            or meta_row.get("duration") or 0,
                            "size": dest.stat().st_size,
                            "genre": meta_row.get("genre") or "",
                            "lyrics": meta_row.get("lyrics") or "",
                            "isrc": meta_row.get("isrc") or "",
                            "cue_in": meta_row.get("cue_in") or 0,
                            "cue_out": meta_row.get("cue_out") or 0,
                            "fade_in": meta_row.get("fade_in") or 0,
                            "fade_out": meta_row.get("fade_out") or 0,
                            "amplify": meta_row.get("amplify") or 0,
                            "length_override":
                                meta_row.get("length_override") or 0,
                            "is_on_demand":
                                1 if meta_row.get("is_on_demand") else 0,
                            "auto_cue": meta_row.get("auto_cue") or "",
                            "replaygain":
                                meta_row.get("replaygain") or "",
                            "mean_volume": meta_row.get("mean_volume"),
                            "max_volume": meta_row.get("max_volume"),
                        }
                        if not values["duration"]:
                            values["duration"] = \
                                probe_media(dest)["duration"]
                    else:
                        meta = probe_media(dest)
                        values = {
                            "station_id": sid, "path": str(dest),
                            "filename": dest.name,
                            "title": _clean_title(meta["title"],
                                                  meta["artist"])[0],
                            "artist": _clean_title(meta["title"],
                                                   meta["artist"])[1],
                            "album": meta["album"],
                            "duration": meta["duration"],
                            "size": dest.stat().st_size,
                        }
                    media_id, created = save(
                        "media", existing["id"] if existing else None,
                        values)
                    count(summary, "media", created)
                    if meta_row is not None and \
                            meta_row.get("id") is not None:
                        old_to_new_media[meta_row["id"]] = media_id
                    # Capa: 1) arquivo restaurado do backup próprio
                    # (capa personalizada), 2) capa já existente,
                    # 3) capa embutida no áudio.
                    art_set = False
                    art_file = (meta_row or {}).get("art_file") or ""
                    if art_file:
                        cand = (BASE / "data" / "stations" / short
                                / art_file)
                        if not cand.exists():
                            cand = (BASE / "data" / "stations" / short
                                    / "art" / Path(art_file).name)
                        if cand.exists():
                            conn.execute(
                                "UPDATE media SET art_path=? WHERE id=?",
                                (str(cand), media_id))
                            art_set = True
                            summary["covers"] = \
                                summary.get("covers", 0) + 1
                    if not art_set and existing and \
                            existing["art_path"] and \
                            Path(existing["art_path"]).exists():
                        art_set = True
                    if not art_set:
                        try:
                            _art_dir = (BASE / "data" / "stations"
                                        / short / "art")
                            _art_dir.mkdir(parents=True, exist_ok=True)
                            _art_out = _art_dir / f"{media_id}.jpg"
                            if extract_cover_art(dest, _art_out):
                                conn.execute(
                                    "UPDATE media SET art_path=?"
                                    " WHERE id=?",
                                    (str(_art_out), media_id))
                                summary["covers"] = \
                                    summary.get("covers", 0) + 1
                        except Exception:
                            pass
                conn.commit()

        # ---- Ligações música <-> playlist ----
        summary["playlist_media"] = 0
        for row in rows("station_playlist_media"):
            pid = old_to_new_playlist.get(row.get("playlist_id"))
            if not pid:
                continue
            media_id = old_to_new_media.get(row.get("media_id"))
            if not media_id:
                info = old_media_path.get(row.get("media_id"))
                if not info:
                    continue
                sid, rel = info
                if not sid:
                    continue
                # Caminho relativo inteiro (com subpasta); só pelo
                # nome, duplicados em pastas diferentes colapsavam.
                r = next((x for x in conn.execute(
                    "SELECT id, path FROM media"
                    " WHERE station_id=? AND filename=?",
                    (sid, rel.split("/")[-1])).fetchall()
                    if x["path"].replace("\\", "/")
                    .endswith("/media/" + rel)), None)
                if not r:
                    _cands = conn.execute(
                        "SELECT id FROM media"
                        " WHERE station_id=? AND filename=?",
                        (sid, rel.split("/")[-1])).fetchall()
                    r = _cands[0] if len(_cands) == 1 else None
                if not r:
                    continue
                media_id = r["id"]
            cur = conn.execute(
                "INSERT INTO playlist_media (playlist_id, media_id,"
                " position) VALUES (?,?,?)"
                " ON CONFLICT(playlist_id, media_id)"
                " DO UPDATE SET position=excluded.position",
                (pid, media_id, row.get("weight") or 0))
            summary["playlist_media"] += cur.rowcount
        # Campos personalizados da mídia.
        for row in rows("troco_media_custom_field"):
            media_id = old_to_new_media.get(row.get("media_id"))
            field_id = old_to_new_field.get(row.get("field_id"))
            if media_id and field_id:
                conn.execute(
                    "INSERT INTO media_custom_fields (media_id, field_id,"
                    " value) VALUES (?,?,?)"
                    " ON CONFLICT(media_id, field_id)"
                    " DO UPDATE SET value=excluded.value",
                    (media_id, field_id, row.get("value") or ""))
        conn.commit()
        conn.close()
        return summary
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def list_backups():
    rows = {}
    for folder in backup_dirs():
        folder.mkdir(parents=True, exist_ok=True)
        for path in folder.iterdir():
            if not path.is_file():
                continue
            if not path.name.lower().endswith(BACKUP_EXTS):
                continue
            item = {"name": path.name, "size": path.stat().st_size,
                    "mtime": int(path.stat().st_mtime)}
            old = rows.get(path.name)
            if old is None or item["mtime"] > old["mtime"]:
                rows[path.name] = item
    return sorted(rows.values(), key=lambda b: b["name"], reverse=True)
