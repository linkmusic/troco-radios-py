"""Banco de dados SQLite da versão leve do AzuraCast.

O original usa MariaDB; aqui usamos SQLite para a instalação ser leve
(um arquivo só, sem serviço de banco rodando). O importador de backup
mapeia as tabelas do dump MariaDB para estas tabelas.
"""

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "azuracast.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    short_name TEXT NOT NULL UNIQUE,
    description TEXT DEFAULT '',
    genre TEXT DEFAULT '',
    site_url TEXT DEFAULT '',
    timezone TEXT DEFAULT 'America/Sao_Paulo',
    is_enabled INTEGER DEFAULT 1,
    enable_requests INTEGER DEFAULT 1,
    request_delay INTEGER DEFAULT 5,
    request_threshold INTEGER DEFAULT 15,
    requests_only_via_playlists INTEGER DEFAULT 0,
    fallback_path TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    permissions TEXT DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT DEFAULT '',
    role_id INTEGER,
    is_admin INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL UNIQUE,
    name TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    expires_at INTEGER
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    filename TEXT NOT NULL,
    title TEXT DEFAULT '',
    artist TEXT DEFAULT '',
    album TEXT DEFAULT '',
    duration REAL DEFAULT 0,
    size INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    type TEXT DEFAULT 'default',
    weight INTEGER DEFAULT 3,
    trigger_value INTEGER DEFAULT 0,
    is_enabled INTEGER DEFAULT 1,
    include_in_requests INTEGER DEFAULT 1,
    avoid_duplicates INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS playlist_media (
    playlist_id INTEGER NOT NULL,
    media_id INTEGER NOT NULL,
    position INTEGER DEFAULT 0,
    PRIMARY KEY (playlist_id, media_id)
);

CREATE TABLE IF NOT EXISTS schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL,
    station_id INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    days TEXT DEFAULT '1,2,3,4,5,6,7',
    start_date TEXT DEFAULT '',
    end_date TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS streamers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    display_name TEXT DEFAULT '',
    is_enabled INTEGER DEFAULT 1,
    enforce_schedule INTEGER DEFAULT 0,
    comments TEXT DEFAULT '',
    art_path TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sftp_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS station_hls_streams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    format TEXT DEFAULT 'aac',
    bitrate INTEGER DEFAULT 128
);

CREATE TABLE IF NOT EXISTS mount_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    format TEXT DEFAULT 'mp3',
    bitrate INTEGER DEFAULT 128,
    is_default INTEGER DEFAULT 0,
    is_enabled INTEGER DEFAULT 1,
    display_name TEXT DEFAULT '',
    is_public INTEGER DEFAULT 0,
    relay_url TEXT DEFAULT '',
    fallback_mount TEXT DEFAULT '',
    intro_path TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS webhooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    type TEXT DEFAULT 'generic',
    url TEXT NOT NULL,
    triggers TEXT DEFAULT 'song_change',
    is_enabled INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS streamer_broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    streamer_id INTEGER,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    recording_path TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS listeners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    ip_hash TEXT DEFAULT '',
    user_agent TEXT DEFAULT '',
    connected_at TEXT DEFAULT (datetime('now')),
    disconnected_at TEXT
);

-- Histórico agregado de ouvintes, igual à tabela `analytics` do
-- AzuraCast oficial: uma linha por estação e período ('day' ou
-- 'hour'), com média/mínimo/máximo de ouvintes simultâneos e ouvintes
-- únicos no período. É dela que o gráfico "Ouvintes por Estação" do
-- dashboard e o gráfico por período da estação leem o histórico
-- (inclusive o importado do backup oficial, source='official-import');
-- os dias/horas ainda sem linha aqui são calculados na hora das
-- sessões da tabela listeners (ver listener_daily_stats abaixo).
-- moment é UTC, 'YYYY-MM-DD HH:MM:SS' (dia: 00:00:00; hora: HH:00:00).
CREATE TABLE IF NOT EXISTS analytics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'day',
    moment TEXT NOT NULL,
    number_min INTEGER NOT NULL DEFAULT 0,
    number_max INTEGER NOT NULL DEFAULT 0,
    number_avg REAL NOT NULL DEFAULT 0,
    number_unique INTEGER,
    source TEXT NOT NULL DEFAULT 'panel',
    UNIQUE (station_id, type, moment)
);
CREATE INDEX IF NOT EXISTS idx_analytics_type_moment
    ON analytics (type, moment);

CREATE TABLE IF NOT EXISTS now_playing (
    station_id INTEGER PRIMARY KEY,
    media_id INTEGER,
    title TEXT DEFAULT '',
    artist TEXT DEFAULT '',
    started_at TEXT DEFAULT (datetime('now')),
    duration REAL DEFAULT 0,
    listeners INTEGER DEFAULT 0,
    playlist_id INTEGER
);

CREATE TABLE IF NOT EXISTS play_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    media_id INTEGER,
    playlist_id INTEGER,
    title TEXT DEFAULT '',
    artist TEXT DEFAULT '',
    played_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS station_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    media_id INTEGER,
    playlist_id INTEGER,
    request_id INTEGER,
    title TEXT DEFAULT '',
    artist TEXT DEFAULT '',
    album TEXT DEFAULT '',
    duration REAL DEFAULT 0,
    custom_uri TEXT DEFAULT '',
    sent_to_autodj INTEGER DEFAULT 0,
    is_played INTEGER DEFAULT 0,
    is_visible INTEGER DEFAULT 1,
    position INTEGER DEFAULT 0,
    timestamp_cued TEXT DEFAULT (datetime('now')),
    timestamp_played TEXT
);

CREATE TABLE IF NOT EXISTS station_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    timestamp TEXT DEFAULT (datetime('now')),
    skip_delay INTEGER DEFAULT 0,
    ip TEXT DEFAULT '',
    played_at TEXT
);

CREATE TABLE IF NOT EXISTS station_remotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    type TEXT DEFAULT 'icecast',
    display_name TEXT DEFAULT '',
    url TEXT DEFAULT '',
    mount TEXT DEFAULT '',
    custom_listen_url TEXT DEFAULT '',
    admin_password TEXT DEFAULT '',
    is_visible_on_public_pages INTEGER DEFAULT 1,
    enable_autodj INTEGER DEFAULT 0,
    autodj_format TEXT DEFAULT 'mp3',
    autodj_bitrate INTEGER DEFAULT 128,
    source_port INTEGER,
    source_mount TEXT DEFAULT '',
    source_username TEXT DEFAULT '',
    source_password TEXT DEFAULT '',
    is_public INTEGER DEFAULT 0,
    listeners_unique INTEGER DEFAULT 0,
    listeners_total INTEGER DEFAULT 0,
    is_editable INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT DEFAULT (datetime('now')),
    operation TEXT NOT NULL,
    operation_text TEXT DEFAULT '',
    class TEXT DEFAULT '',
    identifier TEXT DEFAULT '',
    target_class TEXT DEFAULT '',
    target TEXT DEFAULT '',
    changes TEXT DEFAULT '{}',
    user TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS custom_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    short_name TEXT NOT NULL UNIQUE,
    auto_assign TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS media_custom_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER NOT NULL,
    field_id INTEGER NOT NULL,
    value TEXT DEFAULT '',
    UNIQUE (media_id, field_id)
);

CREATE TABLE IF NOT EXISTS storage_locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    adapter TEXT NOT NULL DEFAULT 'local',
    path TEXT DEFAULT '',
    s3_key TEXT DEFAULT '',
    s3_secret TEXT DEFAULT '',
    s3_region TEXT DEFAULT '',
    s3_version TEXT DEFAULT '',
    s3_bucket TEXT DEFAULT '',
    s3_endpoint TEXT DEFAULT '',
    s3_path_style INTEGER DEFAULT 0,
    dropbox_app_key TEXT DEFAULT '',
    dropbox_app_secret TEXT DEFAULT '',
    dropbox_token TEXT DEFAULT '',
    dropbox_refresh_token TEXT DEFAULT '',
    sftp_host TEXT DEFAULT '',
    sftp_user TEXT DEFAULT '',
    sftp_password TEXT DEFAULT '',
    sftp_port INTEGER DEFAULT 22,
    sftp_key TEXT DEFAULT '',
    sftp_key_pass TEXT DEFAULT '',
    quota_bytes INTEGER,
    used_bytes INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_roles (
    user_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, role_id)
);

CREATE TABLE IF NOT EXISTS role_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id INTEGER NOT NULL,
    station_id INTEGER,
    action_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS twofa_pending (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    attempts INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS playlist_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS playlist_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    weight INTEGER DEFAULT 3,
    is_enabled INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS playlist_members (
    playlist_id INTEGER NOT NULL,
    member_playlist_id INTEGER NOT NULL,
    weight INTEGER DEFAULT 3,
    PRIMARY KEY (playlist_id, member_playlist_id)
);

CREATE TABLE IF NOT EXISTS playlist_group_members (
    group_id INTEGER NOT NULL,
    playlist_id INTEGER NOT NULL,
    weight INTEGER DEFAULT 3,
    PRIMARY KEY (group_id, playlist_id)
);

CREATE TABLE IF NOT EXISTS unprocessable_media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    filename TEXT NOT NULL,
    error TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS podcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    link TEXT DEFAULT '',
    language TEXT DEFAULT 'pt-BR',
    author TEXT DEFAULT '',
    email TEXT DEFAULT '',
    explicit INTEGER DEFAULT 0,
    is_enabled INTEGER DEFAULT 1,
    source TEXT DEFAULT 'manual',
    playlist_id INTEGER,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS podcast_episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    podcast_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    link TEXT DEFAULT '',
    publish_at TEXT DEFAULT (datetime('now')),
    explicit INTEGER DEFAULT 0,
    season_number INTEGER,
    episode_number INTEGER,
    media_path TEXT DEFAULT '',
    media_filename TEXT DEFAULT '',
    duration REAL DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dj_tokens (
    token TEXT PRIMARY KEY,
    station_id INTEGER NOT NULL,
    streamer_username TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS station_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS streamer_schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    streamer_id INTEGER NOT NULL,
    day_of_week INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS passkeys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT DEFAULT '',
    credential_id TEXT NOT NULL,
    public_key TEXT NOT NULL,
    sign_count INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS webauthn_challenges (
    challenge TEXT PRIMARY KEY,
    user_id INTEGER,
    email TEXT DEFAULT '',
    purpose TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS listener_geo (
    ip_prefix TEXT PRIMARY KEY,
    country_code TEXT DEFAULT '',
    country_name TEXT DEFAULT '',
    city TEXT DEFAULT '',
    region TEXT DEFAULT '',
    lat REAL,
    lon REAL,
    resolved_at TEXT DEFAULT (datetime('now'))
);

-- Site e App publicáveis por estação (Troço Rádios).
CREATE TABLE IF NOT EXISTS station_site (
    station_id INTEGER PRIMARY KEY,
    site_model TEXT DEFAULT 'site-b',
    app_model TEXT DEFAULT 'app',
    repo_url_site TEXT DEFAULT '',
    repo_url_app TEXT DEFAULT '',
    site_url TEXT DEFAULT '',
    app_url TEXT DEFAULT '',
    apk_url TEXT DEFAULT '',
    apk_filename TEXT DEFAULT '',
    apk_uploaded_at TEXT DEFAULT '',
    apk_size INTEGER DEFAULT 0,
    site_config TEXT DEFAULT '{}',
    custom_head TEXT DEFAULT '',
    custom_css TEXT DEFAULT '',
    custom_js TEXT DEFAULT '',
    last_publish_at TEXT DEFAULT '',
    last_publish_status TEXT DEFAULT '',
    last_publish_message TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS site_visits (
    station_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    country_code TEXT NOT NULL DEFAULT '',
    country_name TEXT NOT NULL DEFAULT '',
    views INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (station_id, day, country_code)
);

CREATE TABLE IF NOT EXISTS site_presence (
    session_id TEXT NOT NULL,
    station_id INTEGER NOT NULL,
    last_active INTEGER NOT NULL,
    PRIMARY KEY (session_id, station_id)
);

CREATE TABLE IF NOT EXISTS site_visit_dedupe (
    session_id TEXT NOT NULL,
    station_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (session_id, station_id, day)
);
"""


# Colunas adicionadas depois da criação inicial (bancos já existentes).
_STATION_COLUMNS = {
    "enable_requests": "INTEGER DEFAULT 1",
    "request_delay": "INTEGER DEFAULT 5",
    "request_threshold": "INTEGER DEFAULT 15",
    "requests_only_via_playlists": "INTEGER DEFAULT 0",
    "fallback_path": "TEXT DEFAULT ''",
    "crossfade": "REAL DEFAULT 0",
    "autodj_duplicate_window": "INTEGER DEFAULT 15",
    # Campos da aba Editar que o GET devolvia fixo e o PUT não salvava
    # (auditoria 2026-12-10): sem coluna, o valor sumia ao recarregar.
    "autodj_artist_duplicate_window": "INTEGER DEFAULT 0",
    "hls_segments_overhead": "INTEGER DEFAULT 2",
    "live_broadcast_text": "TEXT DEFAULT 'Transmissão ao vivo'",
    "dj_port": "INTEGER DEFAULT 8001",
    # Servico de transmissao local / AutoDJ da aba Editar: o GET devolvia
    # "icecast"/"liquidsoap" fixos e o PUT ignorava — trocar para "Nao
    # utilizar" nao salvava. station_config guarda em JSON os demais
    # campos dos formularios frontend/backend sem coluna propria.
    "frontend_type": "TEXT DEFAULT 'icecast'",
    "backend_type": "TEXT DEFAULT 'liquidsoap'",
    "station_config": "TEXT DEFAULT ''",
    "hls_enabled": "INTEGER DEFAULT 1",
    "enable_public_pages": "INTEGER DEFAULT 1",
    "enable_on_demand": "INTEGER DEFAULT 1",
    "enable_on_demand_download": "INTEGER DEFAULT 1",
    # Configurações da estação (lote de paridade — revisão 2026-12-05)
    "max_listeners": "INTEGER DEFAULT 0",
    "source_password": "TEXT DEFAULT ''",
    "admin_password": "TEXT DEFAULT ''",
    "banned_ips": "TEXT DEFAULT ''",
    "banned_user_agents": "TEXT DEFAULT ''",
    "banned_countries": "TEXT DEFAULT ''",
    "hls_segment_duration": "INTEGER DEFAULT 2",
    "hls_segments": "INTEGER DEFAULT 6",
    "hls_show_in_player": "INTEGER DEFAULT 1",
    "record_live": "INTEGER DEFAULT 0",
    "record_format": "TEXT DEFAULT 'mp3'",
    "record_bitrate": "INTEGER DEFAULT 128",
    "enable_public_api": "INTEGER DEFAULT 1",
    "recent_songs_count": "INTEGER DEFAULT 5",
    "autodj_crossfade_method": "TEXT DEFAULT 'smart'",
    "autodj_manual": "INTEGER DEFAULT 0",
    "autodj_queue_size": "INTEGER DEFAULT 5",
    # Fila limpa até (ISO UTC): depois de um "limpar" manual ou reset de
    # agendamento, o ensure_queue não reenche por um tempo. Fica no banco
    # (não só em memória) porque o teste — e o broadcaster — rodam em
    # processos diferentes e precisam ver o mesmo marcador.
    "queue_cleared_until": "TEXT DEFAULT ''",
    "autodj_avoid_artist_duplicates": "INTEGER DEFAULT 0",
    "autodj_config": "TEXT DEFAULT ''",
    # Branding da estação (lote de paridade — revisão 2026-12-05)
    "branding_offline_text": "TEXT DEFAULT ''",
    "branding_background_url": "TEXT DEFAULT ''",
    "branding_default_album_art_url": "TEXT DEFAULT ''",
    "branding_public_custom_css": "TEXT DEFAULT ''",
    # Locais de armazenamento e diretório base (2026-12-09): sem essas
    # colunas o formulário de edição da estação mostrava os campos
    # vazios (o GET devolvia "" fixo) e os selects sem opção nenhuma.
    "media_storage_location_id": "INTEGER",
    "recordings_storage_location_id": "INTEGER",
    "podcasts_storage_location_id": "INTEGER",
    "radio_base_dir": "TEXT DEFAULT ''",
    "branding_public_custom_js": "TEXT DEFAULT ''",
    "max_bitrate": "INTEGER DEFAULT 0",
    "max_mounts": "INTEGER DEFAULT 0",
    "max_hls_streams": "INTEGER DEFAULT 0",
    "enable_streamers": "INTEGER DEFAULT 1",
    "disconnect_deactivate_streamer": "INTEGER DEFAULT 0",
    "dj_mount_point": "TEXT DEFAULT ''",
    "dj_buffer": "INTEGER DEFAULT 5",
    "hls_is_default": "INTEGER DEFAULT 0",
    "allowed_ips": "TEXT DEFAULT ''",
    "enable_auto_cue": "INTEGER DEFAULT 0",
    "enable_replaygain_metadata": "INTEGER DEFAULT 0",
    "audio_processing_method": "TEXT DEFAULT ''",
    "crossfade_smart_high": "REAL DEFAULT -15",
    "crossfade_smart_medium": "REAL DEFAULT -32",
    "crossfade_smart_margin": "REAL DEFAULT 8",
    # Senhas de relay/streamer do frontend_config: o formulário tem os
    # campos, mas o PUT descartava (relay voltava sempre "" e streamer
    # voltava a senha de source) — sem coluna, salvar não persistia.
    "relay_password": "TEXT DEFAULT ''",
    "streamer_password": "TEXT DEFAULT ''",
}

_MEDIA_COLUMNS = {
    "is_on_demand": "INTEGER DEFAULT 0",
    "genre": "TEXT DEFAULT ''",
    "amplify": "REAL DEFAULT 0",
    "fade_in": "REAL DEFAULT 0",
    "fade_out": "REAL DEFAULT 0",
    "cue_in": "REAL DEFAULT 0",
    "cue_out": "REAL DEFAULT 0",
    "length_override": "REAL DEFAULT 0",
    "lyrics": "TEXT DEFAULT ''",
    "isrc": "TEXT DEFAULT ''",
    "art_path": "TEXT DEFAULT ''",
    "auto_cue": "TEXT DEFAULT ''",
    "replaygain": "TEXT DEFAULT ''",
    "mean_volume": "REAL",
    "max_volume": "REAL",
}

_USER_COLUMNS = {
    "totp_secret": "TEXT DEFAULT ''",
    "totp_enabled": "INTEGER DEFAULT 0",
    # Setup do 2FA em andamento: o segredo novo só vira o oficial
    # depois de confirmado com código (e o setup exige a senha).
    "totp_pending_secret": "TEXT DEFAULT ''",
    "totp_pending_at": "INTEGER DEFAULT 0",
    "totp_pending_attempts": "INTEGER DEFAULT 0",
}

_PLAYLIST_COLUMNS = {
    "play_order": "TEXT DEFAULT 'random'",
    "folder_id": "INTEGER",
    "is_jingle": "INTEGER DEFAULT 0",
    "is_time_announcement": "INTEGER DEFAULT 0",
    "time_format": "TEXT DEFAULT 'completo'",
    "time_custom": "TEXT DEFAULT ''",
    "play_per_hour_minute": "INTEGER DEFAULT 0",
    "source": "TEXT DEFAULT 'songs'",
    "remote_url": "TEXT DEFAULT ''",
    "remote_type": "TEXT DEFAULT 'stream'",
    "description": "TEXT DEFAULT ''",
    "include_in_on_demand": "INTEGER DEFAULT 0",
    "keep_queue": "INTEGER DEFAULT 0",
    "remote_buffer": "INTEGER DEFAULT 5",
    "backend_options": "TEXT DEFAULT '{}'",
    "play_per_minutes": "INTEGER DEFAULT 0"
}


_SCHEDULE_COLUMNS = {
    "loop_once": "INTEGER DEFAULT 0",
    "block_requests": "INTEGER DEFAULT 0",
    "reset_queue": "INTEGER DEFAULT 0",
    "reset_nested": "INTEGER DEFAULT 0",
}


_PLAYLIST_GROUP_COLUMNS = {
    "position": "INTEGER DEFAULT 0",
}

_PLAYLIST_MEMBER_COLUMNS = {
    # Oficial: membro com esta marca mantém a fila interna num
    # reset_queue_recursive do grupo pai.
    "preserve_queue_on_recursive_reset": "INTEGER DEFAULT 0",
}

_LISTENER_COLUMNS = {
    "country_code": "TEXT DEFAULT ''",
    "country_name": "TEXT DEFAULT ''",
    "city": "TEXT DEFAULT ''",
    "region": "TEXT DEFAULT ''",
    "lat": "REAL",
    "lon": "REAL",
    "stream": "TEXT DEFAULT ''",
    "kicked": "INTEGER DEFAULT 0",
    "last_seen": "TEXT",
    # '' = sessão registrada pelo próprio painel; 'official-import' =
    # sessão trazida do backup do AzuraCast oficial (import-analytics.py).
    # Permite desfazer a importação sem tocar nas sessões reais.
    "source": "TEXT DEFAULT ''",
}

# Cache de geolocalização por /24 (30 dias): cidade/estado/país.
_LISTENER_GEO_COLUMNS = {
    "city": "TEXT DEFAULT ''",
    "region": "TEXT DEFAULT ''",
    "lat": "REAL",
    "lon": "REAL",
}

_STREAMER_SCHEDULE_COLUMNS = {
    "start_date": "TEXT",
    "end_date": "TEXT",
}

_STREAMER_COLUMNS = {
    "comments": "TEXT DEFAULT ''",
    "art_path": "TEXT DEFAULT ''",
    "reactivate_at": "TEXT DEFAULT ''"
}

_WEBHOOK_COLUMNS = {
    "config": "TEXT DEFAULT '{}'",
    "throttle_seconds": "INTEGER DEFAULT 0",
}


_MOUNT_COLUMNS = {
    "display_name": "TEXT DEFAULT ''",
    "is_public": "INTEGER DEFAULT 0",
    "relay_url": "TEXT DEFAULT ''",
    "fallback_mount": "TEXT DEFAULT ''",
    "intro_path": "TEXT DEFAULT ''",
    "custom_listen_url": "TEXT DEFAULT ''",
    "max_listener_duration": "INTEGER DEFAULT 0",
    "enable_autodj": "INTEGER DEFAULT 1",
    # Separado de is_public: o formulário tem os dois interruptores e
    # só havia uma coluna — desligar "Mostrar nas páginas públicas"
    # com is_public ligado era ignorado.
    "is_visible_on_public_pages": "INTEGER DEFAULT 1",
    # Authhash (YP/Shoutcast) e config customizada do frontend do
    # mount: o formulário salva os dois, mas sem coluna o GET devolvia
    # sempre null e o valor sumia ao recarregar.
    "authhash": "TEXT DEFAULT ''",
    "frontend_config": "TEXT DEFAULT ''"
}


_PODCAST_COLUMNS = {
    "category": "TEXT DEFAULT ''",
    "art_path": "TEXT DEFAULT ''",
    "branding_config": "TEXT DEFAULT '{}'",
    "playlist_auto_publish": "INTEGER DEFAULT 0",
}

_EPISODE_COLUMNS = {
    "art_path": "TEXT DEFAULT ''",
    "playlist_media_id": "INTEGER",
}


_SITE_COLUMNS = {
    "apk_filename": "TEXT DEFAULT ''",
    "apk_uploaded_at": "TEXT DEFAULT ''",
    "apk_size": "INTEGER DEFAULT 0",
}

# Histórico: título/artista próprios quando a música tocada não é um
# arquivo local (ex.: música de um relay — sem media_id, o histórico
# ficava com o título em branco).
_HISTORY_COLUMNS = {
    "title": "TEXT DEFAULT ''",
    "artist": "TEXT DEFAULT ''",
}


def station_storage_location_id(conn, stype, short):
    """Local de armazenamento INDIVIDUAL da rádio (como no oficial):
    cada estação tem os seus, na pasta dela, cota padrão 20 GB."""
    base = DB_PATH.parent
    paths = {
        "station_media": base / "stations" / short,
        "station_recordings": base / "stations" / short / "recordings",
        "station_podcasts": base / "stations" / short / "podcasts",
    }
    path = str(paths[stype])
    Path(path).mkdir(parents=True, exist_ok=True)
    row = conn.execute(
        "SELECT id FROM storage_locations WHERE type=? AND path=?",
        (stype, path)).fetchone()
    if row:
        return row[0]
    cur = conn.execute(
        "INSERT INTO storage_locations (type, adapter, path, quota_bytes)"
        " VALUES (?,?,?,?)",
        (stype, "local", path, 20 * 1024 ** 3))
    return cur.lastrowid


def default_storage_location_id(conn, stype):
    """Id do local de armazenamento local padrão de um tipo
    (station_media / station_recordings / station_podcasts)."""
    row = conn.execute(
        "SELECT id FROM storage_locations WHERE type=? AND adapter='local'"
        " ORDER BY id LIMIT 1", (stype,)).fetchone()
    return row[0] if row else None


# Caminhos dos locais de armazenamento locais padrão: as pastas reais
# do motor leve (data/stations tem as mídias de todas as estações).
# Antes eram os caminhos do AzuraCast oficial (/var/azuracast/...), que
# não existem aqui — por isso a página mostrava sempre "0 B".
_DEFAULT_STORAGE_PATHS = {
    "station_media": str(DB_PATH.parent / "stations"),
    "station_recordings": str(DB_PATH.parent / "recordings"),
    "station_podcasts": str(DB_PATH.parent / "podcasts"),
    "backup": str(DB_PATH.parent / "backups"),
}


def _migrate(conn):
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(stations)")}
    for col, ddl in _STATION_COLUMNS.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE stations ADD COLUMN {col} {ddl}")
    # Porta do DJ única por estação (transmissor pede usuário, senha e
    # porta): quem já tem porta única mantém; duplicada/vazia ganha a
    # próxima livre a partir de 8001.
    try:
        rows = conn.execute(
            "SELECT id, dj_port FROM stations ORDER BY id").fetchall()
        used = set()
        nxt = 8001
        for sid, port in rows:
            if port and int(port) not in used:
                used.add(int(port))
                continue
            while nxt in used:
                nxt += 1
            conn.execute("UPDATE stations SET dj_port=? WHERE id=?",
                         (nxt, sid))
            used.add(nxt)
    except Exception:
        pass
    # Locais de armazenamento padrão: garante um local por tipo e
    # preenche as estações que ainda não têm os três locais definidos
    # nem o diretório base (o diretório real da estação no disco).
    for stype, path in _DEFAULT_STORAGE_PATHS.items():
        if default_storage_location_id(conn, stype) is None:
            conn.execute(
                "INSERT INTO storage_locations (type, adapter, path)"
                " VALUES (?,?,?)", (stype, "local", path))
    # Corrige locais antigos com caminho de outra máquina (ex.:
    # /var/azuracast/... do oficial ou de outro servidor) que não
    # existe nesta instalação: aponta para a pasta
    # real do tipo, senão o espaço utilizado mostra sempre "0 B".
    for stype, path in _DEFAULT_STORAGE_PATHS.items():
        Path(path).mkdir(parents=True, exist_ok=True)
    for loc_id, stype, path in conn.execute(
            "SELECT id, type, path FROM storage_locations"
            " WHERE adapter='local'").fetchall():
        new_path = _DEFAULT_STORAGE_PATHS.get(stype)
        if (new_path and path != new_path
                and not Path(str(path or "")).exists()):
            conn.execute(
                "UPDATE storage_locations SET path=? WHERE id=?",
                (new_path, loc_id))
    for sid, short in conn.execute(
            "SELECT id, short_name FROM stations").fetchall():
        row = conn.execute(
            "SELECT media_storage_location_id,"
            " recordings_storage_location_id, podcasts_storage_location_id,"
            " radio_base_dir FROM stations WHERE id=?", (sid,)).fetchone()
        if not row:
            continue
        vals = {}
        for col, stype in (
                ("media_storage_location_id", "station_media"),
                ("recordings_storage_location_id", "station_recordings"),
                ("podcasts_storage_location_id", "station_podcasts")):
            # Individual por rádio: se o local é compartilhado com
            # outra estação (ou vazio), ganha o seu próprio.
            shared = False
            if row[col] is not None:
                n = conn.execute(
                    f"SELECT COUNT(*) FROM stations WHERE {col}=?",
                    (row[col],)).fetchone()[0]
                # Compartilhado ou caminho genérico (pasta de todas):
                # cada rádio fica com o local da pasta dela.
                loc = conn.execute(
                    "SELECT path FROM storage_locations WHERE id=?",
                    (row[col],)).fetchone()
                generic = bool(loc) and str(loc[0]).rstrip("/").endswith(
                    ("data/stations", "data/recordings", "data/podcasts"))
                shared = n > 1 or generic
            if row[col] is None or shared:
                vals[col] = station_storage_location_id(conn, stype, short)
        if not row["radio_base_dir"]:
            vals["radio_base_dir"] = str(
                DB_PATH.parent / "stations" / short)
        if vals:
            conn.execute(
                f"UPDATE stations SET {', '.join(f'{k}=?' for k in vals)}"
                " WHERE id=?", (*vals.values(), sid))
    existing_users = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    for col, ddl in _USER_COLUMNS.items():
        if col not in existing_users:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
    # Sessões de login expiram (30 dias da criação); chaves de API
    # criadas pelo usuário/admin não. Ver auth.SESSION_TOKEN_NAMES.
    existing_keys = {r["name"] for r in conn.execute("PRAGMA table_info(api_keys)")}
    if "expires_at" not in existing_keys:
        conn.execute("ALTER TABLE api_keys ADD COLUMN expires_at INTEGER")
    conn.execute(
        "UPDATE api_keys SET expires_at="
        " CAST(strftime('%s', created_at) AS INTEGER) + 2592000"
        " WHERE expires_at IS NULL"
        " AND name IN ('login', 'oficial', 'login-token')"
        " AND created_at IS NOT NULL")
    conn.execute(
        "DELETE FROM api_keys"
        " WHERE name IN ('login', 'oficial', 'login-token')"
        " AND expires_at IS NOT NULL"
        " AND expires_at <= CAST(strftime('%s', 'now') AS INTEGER)")
    existing_2fa = {r["name"] for r in conn.execute("PRAGMA table_info(twofa_pending)")}
    if existing_2fa and "attempts" not in existing_2fa:
        conn.execute(
            "ALTER TABLE twofa_pending ADD COLUMN attempts INTEGER DEFAULT 0")
    existing_playlists = {r["name"] for r in conn.execute("PRAGMA table_info(playlists)")}
    for col, ddl in _PLAYLIST_COLUMNS.items():
        if col not in existing_playlists:
            conn.execute(f"ALTER TABLE playlists ADD COLUMN {col} {ddl}")
    existing_listeners = {r["name"] for r in conn.execute("PRAGMA table_info(listeners)")}
    for col, ddl in _LISTENER_COLUMNS.items():
        if col not in existing_listeners:
            conn.execute(f"ALTER TABLE listeners ADD COLUMN {col} {ddl}")
    existing_ssched = {r["name"] for r in conn.execute("PRAGMA table_info(streamer_schedule)")}
    for col, ddl in _STREAMER_SCHEDULE_COLUMNS.items():
        if col not in existing_ssched:
            conn.execute(f"ALTER TABLE streamer_schedule ADD COLUMN {col} {ddl}")
    existing_media = {r["name"] for r in conn.execute("PRAGMA table_info(media)")}
    for col, ddl in _MEDIA_COLUMNS.items():
        if col not in existing_media:
            conn.execute(f"ALTER TABLE media ADD COLUMN {col} {ddl}")
    existing_streamers = {r["name"] for r in conn.execute("PRAGMA table_info(streamers)")}
    for col, ddl in _STREAMER_COLUMNS.items():
        if col not in existing_streamers:
            conn.execute(f"ALTER TABLE streamers ADD COLUMN {col} {ddl}")
    # Playlist da música tocando (selo no Dashboard): o now_playing
    # antigo não guardava de qual playlist a música veio.
    existing_np = {r["name"] for r in conn.execute("PRAGMA table_info(now_playing)")}
    if "playlist_id" not in existing_np:
        conn.execute("ALTER TABLE now_playing ADD COLUMN playlist_id INTEGER")
    # HLS mais rápido para começar: segmentos de 6 s demoravam ~5 s
    # para encher o buffer antes de tocar. Estações antigas com o
    # padrão de 6 s passam para 2 s (só muda quem nunca ajustou).
    conn.execute(
        "UPDATE stations SET hls_segment_duration=2"
        " WHERE hls_segment_duration=6")
    conn.execute(
        "UPDATE stations SET hls_segments=6 WHERE hls_segments=10")
    existing_sched = {r["name"] for r in conn.execute("PRAGMA table_info(schedule)")}
    for col, ddl in _SCHEDULE_COLUMNS.items():
        if col not in existing_sched:
            conn.execute(f"ALTER TABLE schedule ADD COLUMN {col} {ddl}")
    existing_groups = {r["name"] for r in conn.execute("PRAGMA table_info(playlist_groups)")}
    for col, ddl in _PLAYLIST_GROUP_COLUMNS.items():
        if col not in existing_groups:
            conn.execute(f"ALTER TABLE playlist_groups ADD COLUMN {col} {ddl}")
    existing_members = {r["name"] for r in conn.execute("PRAGMA table_info(playlist_members)")}
    for col, ddl in _PLAYLIST_MEMBER_COLUMNS.items():
        if existing_members and col not in existing_members:
            conn.execute(f"ALTER TABLE playlist_members ADD COLUMN {col} {ddl}")
    existing_pod = {r["name"] for r in conn.execute("PRAGMA table_info(podcasts)")}
    for col, ddl in _PODCAST_COLUMNS.items():
        if col not in existing_pod:
            conn.execute(f"ALTER TABLE podcasts ADD COLUMN {col} {ddl}")
    existing_mounts = {r["name"] for r in conn.execute("PRAGMA table_info(mount_points)")}
    for col, ddl in _MOUNT_COLUMNS.items():
        if col not in existing_mounts:
            conn.execute(f"ALTER TABLE mount_points ADD COLUMN {col} {ddl}")
            if col == "is_visible_on_public_pages":
                # Linhas antigas: visível por padrão (oficial).
                # is_public é outra coisa (listagem no diretório
                # Icecast, quase sempre 0): copiar dele ocultava
                # todos os mounts, listen_url vinha null e o play
                # do Dashboard/player público não tocava nada.
                conn.execute(
                    "UPDATE mount_points SET is_visible_on_public_pages=1")
    existing_eps = {r["name"] for r in conn.execute("PRAGMA table_info(podcast_episodes)")}
    for col, ddl in _EPISODE_COLUMNS.items():
        if col not in existing_eps:
            conn.execute(f"ALTER TABLE podcast_episodes ADD COLUMN {col} {ddl}")
    existing_hooks = {r["name"] for r in conn.execute("PRAGMA table_info(webhooks)")}
    for col, ddl in _WEBHOOK_COLUMNS.items():
        if col not in existing_hooks:
            conn.execute(f"ALTER TABLE webhooks ADD COLUMN {col} {ddl}")
    existing_site = {r["name"] for r in conn.execute("PRAGMA table_info(station_site)")}
    for col, ddl in _SITE_COLUMNS.items():
        if col not in existing_site:
            conn.execute(f"ALTER TABLE station_site ADD COLUMN {col} {ddl}")
    existing_hist = {r["name"] for r in conn.execute("PRAGMA table_info(play_history)")}
    for col, ddl in _HISTORY_COLUMNS.items():
        if col not in existing_hist:
            conn.execute(f"ALTER TABLE play_history ADD COLUMN {col} {ddl}")
    existing_geo = {r["name"] for r in conn.execute("PRAGMA table_info(listener_geo)")}
    for col, ddl in _LISTENER_GEO_COLUMNS.items():
        if col not in existing_geo:
            conn.execute(f"ALTER TABLE listener_geo ADD COLUMN {col} {ddl}")
    # Dias da agenda em ISO (1=seg .. 7=dom). O painel antigo gravava
    # schedule.days como 0=dom,1=seg..6=sab; o oficial/importador grava
    # ISO. A conversao e so 0->7 (1..6 ja coincidem). Idempotente e
    # segura: linha ja ISO nao tem token 0 e nao e tocada; rodar de
    # novo nao muda nada (7 continua 7). streamer_schedule NAO entra:
    # la o formato gravado pelas rotas continua 0=dom..6=sab e quem le
    # (schedule.py/autodj.py) converte na leitura.
    try:
        for row in conn.execute(
                "SELECT id, days FROM schedule"
                " WHERE days LIKE '%0%'").fetchall():
            tokens = [t.strip() for t in str(row["days"] or "").split(",")]
            if "0" not in tokens:
                continue
            converted = []
            for t in tokens:
                if not t:
                    continue
                try:
                    d = int(t)
                except ValueError:
                    continue
                if d == 0:
                    d = 7
                if 1 <= d <= 7 and d not in converted:
                    converted.append(d)
            if converted:
                conn.execute(
                    "UPDATE schedule SET days=? WHERE id=?",
                    (",".join(str(d) for d in sorted(converted)), row["id"]))
    except Exception:
        pass
    # Indices das limpezas/consultas quentes do motor (fila, historico,
    # duracao zerada): sem eles a limpeza periodica varre a tabela toda.
    for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_queue_station_played"
            " ON station_queue (station_id, is_played, position)",
            "CREATE INDEX IF NOT EXISTS idx_queue_played_at"
            " ON station_queue (is_played, timestamp_played)",
            "CREATE INDEX IF NOT EXISTS idx_history_station_played"
            " ON play_history (station_id, played_at)",
            "CREATE INDEX IF NOT EXISTS idx_history_playlist"
            " ON play_history (playlist_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_media_duration"
            " ON media (duration)",
            "CREATE INDEX IF NOT EXISTS idx_schedule_playlist"
            " ON schedule (playlist_id)",
            # Consultas quentes por estação (nowplaying, sorteio,
            # interrupt, ouvintes): sem índice varriam a tabela toda
            # (media tem ~7,4 mil linhas) a cada chamada.
            "CREATE INDEX IF NOT EXISTS idx_media_station"
            " ON media (station_id, duration)",
            "CREATE INDEX IF NOT EXISTS idx_playlists_station"
            " ON playlists (station_id, is_enabled)",
            "CREATE INDEX IF NOT EXISTS idx_listeners_station_open"
            " ON listeners (station_id, disconnected_at)",
            "CREATE INDEX IF NOT EXISTS idx_mounts_station"
            " ON mount_points (station_id, is_enabled)",
            "CREATE INDEX IF NOT EXISTS idx_schedule_station"
            " ON schedule (station_id, playlist_id)"):
        try:
            conn.execute(ddl)
        except Exception:
            pass


_WAL_APPLIED = set()


def connect_sqlite(path=None, timeout=15.0):
    """Abre uma conexao SQLite ja configurada (WAL + busy_timeout).

    TODA conexao do motor passa por aqui — inclusive as diretas
    (ex.: snapshot do backup) — para nenhuma ficar sem busy_timeout
    e dar "database is locked" quando o broadcaster esta escrevendo.
    journal_mode=WAL e persistente no arquivo, mas reaplicar e barato
    e cobre banco novo/restaurado que ainda esteja em modo delete.
    """
    target = Path(path) if path is not None else DB_PATH
    # mkdir a cada conexão era syscall+stat desnecessário no caminho
    # quente (dezenas de conexões/s); só cria se não existir.
    if not target.parent.is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        # journal_mode é persistente no arquivo: reaplicar a cada
        # conexão pega lock do banco à toa. Uma vez por caminho por
        # processo basta (banco novo/restaurado entra na 1ª conexão).
        _key = str(target)
        if _key not in _WAL_APPLIED:
            conn.execute("PRAGMA journal_mode=WAL")
            _WAL_APPLIED.add(_key)
        conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Checkpoint automático menor (padrão 1000 páginas): o WAL
        # não acumula dezenas de MB entre checkpoints.
        conn.execute("PRAGMA wal_autocheckpoint=256")
    except Exception:
        pass
    return conn


def get_conn():
    return connect_sqlite(DB_PATH, timeout=15.0)


# --- Configurações do admin (settings) -----------------------------------
# Fonte única para os campos de Administração > Configurações/Marca/
# Backup terem efeito real no motor (antes vários só persistiam).
# Cache curto (3 s): nowplaying/stream consultam a cada requisição e
# não podem pagar uma consulta ao SQLite por ouvinte; salvar no painel
# limpa o cache (clear_settings_cache) e vale na hora.
import re as _re
import threading as _threading
import time as _time

_SETTINGS_CACHE = {"at": 0.0, "data": None}
_SETTINGS_LOCK = _threading.Lock()


def clear_settings_cache():
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE["at"] = 0.0
        _SETTINGS_CACHE["data"] = None


def get_settings() -> dict:
    now = _time.monotonic()
    with _SETTINGS_LOCK:
        if (_SETTINGS_CACHE["data"] is not None
                and now - _SETTINGS_CACHE["at"] < 3.0):
            return dict(_SETTINGS_CACHE["data"])
    try:
        conn = get_conn()
        try:
            data = {r[0]: r[1] for r in conn.execute(
                "SELECT key, value FROM settings")}
        finally:
            conn.close()
    except Exception:
        data = {}
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE["at"] = now
        _SETTINGS_CACHE["data"] = data
    return dict(data)


def setting_bool(settings, key, default=False) -> bool:
    """Bool de setting gravado como '1'/'0' (legado: 'True'/'False')."""
    if not settings or key not in settings or settings.get(key) in (
            None, ""):
        return default
    return str(settings[key]).strip().lower() in (
        "1", "true", "on", "yes", "sim")


def analytics_level(settings=None) -> str:
    """all | no_ip | none (campo analytics; legado enable_analytics)."""
    s = get_settings() if settings is None else settings
    level = str(s.get("analytics") or "").strip().lower()
    if level in ("all", "no_ip", "none"):
        return level
    if "enable_analytics" in s:
        return "all" if setting_bool(s, "enable_analytics", True) else "none"
    return "all"


def resolve_base_url(request=None, settings=None) -> str:
    """URL pública do painel respeitando base_url/prefer_browser_url/
    always_use_ssl (Configurações gerais).

    prefer_browser_url ligado (padrão): vale a URL que o navegador
    usou (Host/X-Forwarded-*). Desligado: vale a base_url gravada.
    Sem requisição (jobs/e-mails): base_url gravada. always_use_ssl
    força https nas URLs geradas.
    """
    s = get_settings() if settings is None else settings
    configured = str(s.get("base_url") or "").strip().rstrip("/")
    if configured and not _re.match(r"https?://[^/\s]+", configured):
        configured = ""
    prefer_browser = setting_bool(s, "prefer_browser_url", True)
    if configured and (request is None or not prefer_browser):
        url = configured
    elif request is None:
        url = configured
    else:
        headers = request.headers
        scheme = (headers.get("x-forwarded-proto")
                  or request.url.scheme or "http").split(",")[0].strip().lower()
        if scheme not in ("http", "https"):
            scheme = request.url.scheme or "http"
        fwd = (headers.get("x-forwarded-host")
               or headers.get("x-original-host") or "")
        if not fwd:
            m = _re.search(r'host="?([^";,\s]+)"?',
                           headers.get("forwarded") or "", _re.I)
            if m:
                fwd = m.group(1)
        if fwd:
            url = f"{scheme}://{fwd.split(',')[0].strip()}"
        else:
            host = request.url.hostname or ""
            port = request.url.port
            url = f"{scheme}://{host}"
            if port and ((scheme == "http" and port != 80)
                         or (scheme == "https" and port != 443)):
                url += f":{port}"
    if setting_bool(s, "always_use_ssl", False) and url.startswith("http://"):
        url = "https://" + url[len("http://"):]
        # Porta 80 explícita não serve em https.
        url = _re.sub(r":80(?=/|$)", "", url)
    return url.rstrip("/")


def client_ip_from_request(request, settings=None) -> str:
    """IP do visitante conforme ip_source (local|cloudflare|xff).

    Padrão desta instalação: cloudflare (atrás do túnel, o IP local é
    sempre o proxy e todos os ouvintes viravam um só). Quem gravar
    'local' no painel passa a usar só o IP da conexão direta.
    """
    if request is None:
        return ""
    s = get_settings() if settings is None else settings
    source = str(s.get("ip_source") or "cloudflare").strip().lower()
    headers = request.headers
    direct = request.client.host if request.client else ""
    if source == "local":
        return direct
    if source == "xff":
        return ((headers.get("x-forwarded-for") or "").split(",")[0].strip()
                or direct)
    # cloudflare (e qualquer valor desconhecido): CF-Connecting-IP,
    # depois X-Real-IP/X-Forwarded-For, por fim o IP direto.
    for name in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
        value = (headers.get(name) or "").strip()
        if value:
            return value.split(",")[0].strip()
    return direct


def url_blocked_as_local(url, settings=None, resolve_dns=False) -> bool:
    """filter_local_user_urls: URL informada pelo usuário apontando
    para a rede local/privada é recusada (SSRF contra o servidor).

    Só bloqueia http(s) para localhost/IP privado/reservado. Com
    resolve_dns, também resolve o nome (webhooks); sem ele, só o
    literal (relay/stream, para não atrasar o áudio com DNS).
    """
    s = get_settings() if settings is None else settings
    if not setting_bool(s, "filter_local_user_urls", True):
        return False
    import ipaddress
    import urllib.parse
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return True
    if parsed.scheme not in ("http", "https"):
        return True
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    candidates = [host]
    if resolve_dns:
        import socket
        try:
            candidates += [info[4][0] for info in
                           socket.getaddrinfo(host, None)]
        except Exception:
            pass
    for cand in candidates:
        try:
            addr = ipaddress.ip_address(cand)
        except ValueError:
            continue
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast
                or addr.is_unspecified):
            return True
    return False


def cleanup_queue_history(queue_days=7, history_days=None,
                          batch=5000, max_batches=20):
    """Limpeza periodica da fila tocada e do historico antigo.

    station_queue so precisa dos itens pendentes (+ tocados recentes
    p/ depuracao): tocado ha mais de `queue_days` sai. play_history
    alimenta anti-duplicata/gatilhos (minutos/horas) e relatorios
    recentes: mantem `history_days`. Apaga em lotes pequenos para
    nao segurar o lock de escrita (WAL) por muito tempo com as
    radios no ar. Retorna {"queue": n, "history": n}.
    """
    out = {"queue": 0, "history": 0}
    conn = get_conn()
    try:
        if history_days is None:
            # Vale o "Dias de histórico" do Admin (history_days);
            # antes a limpeza ignorava a configuração e usava 90.
            try:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key='history_days'"
                ).fetchone()
                history_days = int(row[0]) if row and row[0] else 90
            except Exception:
                history_days = 90
            history_days = max(1, min(history_days, 3650))
        for _ in range(max_batches):
            cur = conn.execute(
                "DELETE FROM station_queue WHERE id IN ("
                " SELECT id FROM station_queue WHERE is_played=1 AND"
                " COALESCE(timestamp_played, timestamp_cued) <"
                " datetime('now', ?) LIMIT ?)",
                (f"-{int(queue_days)} days", int(batch)))
            conn.commit()
            out["queue"] += cur.rowcount or 0
            if (cur.rowcount or 0) < batch:
                break
        for _ in range(max_batches):
            cur = conn.execute(
                "DELETE FROM play_history WHERE id IN ("
                " SELECT id FROM play_history WHERE played_at <"
                " datetime('now', ?) LIMIT ?)",
                (f"-{int(history_days)} days", int(batch)))
            conn.commit()
            out["history"] += cur.rowcount or 0
            if (cur.rowcount or 0) < batch:
                break
    finally:
        conn.close()
    return out

def log_station_event(station_id: int, kind: str, message: str):
    """Registra um evento real da estação (música, ao vivo, webhook...).
    Eventos com mais de 7 dias são apagados para o log não crescer sem fim."""
    try:
        conn = get_conn()
        conn.execute(
            "INSERT INTO station_events (station_id, kind, message)"
            " VALUES (?,?,?)", (station_id, kind, message))
        conn.execute(
            "DELETE FROM station_events WHERE created_at <"
            " datetime('now', '-7 days')")
        conn.commit()
        conn.close()
    except Exception:
        pass


def init_db():
    conn = get_conn()
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    conn.close()


# --- Histórico de ouvintes (gráficos) ---------------------------------------
# O oficial mantém a tabela `analytics` alimentada por cron (média e
# únicos por dia/hora e estação) e os gráficos leem só dela. Aqui a
# tabela guarda o histórico importado do backup oficial e os períodos
# sem linha nela (dias atuais, estações nascidas no painel) são
# calculados na hora a partir das sessões de `listeners`: média =
# segundos-ouvidos / segundos do período (período corrente: segundos
# já decorridos), únicos = ip_hash distintos que ouviram no período.
# Período com linha em analytics NUNCA soma as sessões de novo (seria
# contar o mesmo ouvinte duas vezes: as sessões importadas e o
# analytics importado descrevem o mesmo passado).

_ANALYTICS_DDL = (
    "CREATE TABLE IF NOT EXISTS analytics ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " station_id INTEGER NOT NULL,"
    " type TEXT NOT NULL DEFAULT 'day',"
    " moment TEXT NOT NULL,"
    " number_min INTEGER NOT NULL DEFAULT 0,"
    " number_max INTEGER NOT NULL DEFAULT 0,"
    " number_avg REAL NOT NULL DEFAULT 0,"
    " number_unique INTEGER,"
    " source TEXT NOT NULL DEFAULT 'panel',"
    " UNIQUE (station_id, type, moment))",
    "CREATE INDEX IF NOT EXISTS idx_analytics_type_moment"
    " ON analytics (type, moment)",
)


def ensure_analytics_table(conn):
    """Cria a tabela analytics se ainda não existir (banco anterior a
    esta versão, antes do init_db do próximo restart)."""
    for ddl in _ANALYTICS_DDL:
        conn.execute(ddl)


def _utc_ts(value):
    """'YYYY-MM-DD HH:MM:SS' (UTC, como o banco guarda) -> timestamp."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().replace("T", " ")
    if not text:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _listener_sessions(conn, station_ids, start_ts, end_ts, now_ts):
    """Sessões que cruzam [start_ts, end_ts], como (station_id, início,
    fim, ip_hash) já aparadas à janela. Sessão aberta conta até agora;
    sessão HLS aberta mas parada conta até o último last_seen."""
    if not station_ids:
        return []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(listeners)")}
    stream_col = "stream" if "stream" in cols else "'' AS stream"
    seen_col = "last_seen" if "last_seen" in cols else "NULL AS last_seen"
    from datetime import datetime, timezone
    start_text = datetime.fromtimestamp(
        start_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    end_text = datetime.fromtimestamp(
        end_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    q = ("SELECT station_id, ip_hash, connected_at, disconnected_at, "
         + stream_col + ", " + seen_col +
         " FROM listeners WHERE station_id IN (%s)"
         " AND connected_at <= ?"
         " AND (disconnected_at IS NULL OR disconnected_at >= ?)"
         % ",".join("?" * len(station_ids)))
    out = []
    for row in conn.execute(q, (*station_ids, end_text, start_text)):
        c = _utc_ts(row[2])
        if c is None:
            continue
        d = _utc_ts(row[3])
        if d is None:
            seen = _utc_ts(row[5])
            if seen is not None and str(row[4] or "").startswith("/hls/"):
                d = seen
            else:
                d = now_ts
        c = max(c, start_ts)
        d = min(max(d, c), end_ts)
        out.append((row[0], c, d, row[1] or ""))
    return out


def _period_stats(conn, station_ids, kind, start_ts, end_ts, now_ts=None,
                  tz_by_station=None):
    """{station_id: {início_do_período_ts: (média, únicos|None)}}.

    kind='day': dia NO FUSO DA ESTAÇÃO (tz_by_station; sem ele, o
    fuso gravado na estação) — antes o dia era UTC e a sessão das
    12h locais caía no rótulo do dia anterior. A linha diária do
    analytics importado traz a DATA do dia (moment 00:00 UTC) e é
    lida como essa data local. kind='hour': hora cheia (instante).
    Mistura analytics (histórico) com sessões (períodos sem
    analytics), sem dupla contagem, e completa com zero os períodos
    entre o primeiro dado e hoje."""
    import time as _time
    if now_ts is None:
        now_ts = int(_time.time())
    stats = {sid: {} for sid in station_ids}
    if not station_ids or end_ts < start_ts:
        return stats
    ensure_analytics_table(conn)
    from datetime import datetime, timedelta, timezone
    tz_by_station = dict(tz_by_station or {})
    if kind == "day" and any(sid not in tz_by_station
                             for sid in station_ids):
        try:
            for sid, tzname in conn.execute(
                    "SELECT id, timezone FROM stations WHERE id IN (%s)"
                    % ",".join("?" * len(station_ids)), station_ids):
                tz_by_station.setdefault(sid, tzname)
        except Exception:
            pass

    def _tz(sid):
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tz_by_station.get(sid)
                            or "America/Sao_Paulo")
        except Exception:
            return timezone.utc

    def _bucket(sid, ts):
        if kind != "day":
            return (ts // 3600) * 3600
        local = datetime.fromtimestamp(ts, tz=_tz(sid))
        return int(local.replace(hour=0, minute=0, second=0,
                                 microsecond=0).timestamp())

    def _next_bucket(sid, bucket):
        if kind != "day":
            return bucket + 3600
        local = datetime.fromtimestamp(bucket, tz=_tz(sid))
        return int((local + timedelta(days=1)).timestamp())

    first = {sid: _bucket(sid, start_ts) for sid in station_ids}
    last = {sid: min(_bucket(sid, end_ts), _bucket(sid, now_ts))
            for sid in station_ids}
    lo = min(first.values())
    hi = max(last.values())
    # Janela de leitura do analytics com folga de 1 dia (moment
    # diário é a data em UTC, o bucket local pode estar ±1 dia).
    first_text = datetime.fromtimestamp(
        lo - 86400, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    last_text = datetime.fromtimestamp(
        hi + 86400, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    q = ("SELECT station_id, moment, number_avg, number_unique"
         " FROM analytics WHERE type=? AND station_id IN (%s)"
         " AND moment >= ? AND moment <= ?"
         % ",".join("?" * len(station_ids)))
    for sid, moment, avg, unique in conn.execute(
            q, (kind, *station_ids, first_text, last_text)):
        ts = _utc_ts(moment)
        if ts is None:
            continue
        if kind == "day":
            # moment diário = data do dia (00:00 UTC): bucket é a
            # meia-noite LOCAL dessa data.
            day = datetime.fromtimestamp(ts, tz=timezone.utc).date()
            bucket = int(datetime(day.year, day.month, day.day,
                                  tzinfo=_tz(sid)).timestamp())
        else:
            bucket = _bucket(sid, ts)
        if first[sid] <= bucket <= last[sid]:
            stats[sid][bucket] = (round(float(avg or 0), 2),
                                  None if unique is None
                                  else int(unique))
    # Sessões: só os períodos que o analytics não cobre.
    secs = {sid: {} for sid in station_ids}
    uniq = {sid: {} for sid in station_ids}
    for sid, c, d, h in _listener_sessions(
            conn, station_ids, lo, min(end_ts, now_ts), now_ts):
        t = c
        while t < d:
            bucket = _bucket(sid, t)
            seg_end = min(d, _next_bucket(sid, bucket))
            if bucket not in stats[sid] and first[sid] <= bucket <= last[sid]:
                secs[sid][bucket] = secs[sid].get(bucket, 0) + (seg_end - t)
                if h:
                    uniq[sid].setdefault(bucket, set()).add(h)
            t = seg_end
        if c == d and c < end_ts:
            bucket = _bucket(sid, c)
            if bucket not in stats[sid] and first[sid] <= bucket <= last[sid] and h:
                uniq[sid].setdefault(bucket, set()).add(h)
                secs[sid].setdefault(bucket, 0)
    for sid in station_ids:
        for bucket, total in secs[sid].items():
            span = _next_bucket(sid, bucket) - bucket
            elapsed = min(span, max(now_ts - bucket, 1))
            stats[sid][bucket] = (round(total / elapsed, 2),
                                  len(uniq[sid].get(bucket, ())))
        if stats[sid]:
            bucket = min(stats[sid])
            while bucket <= last[sid]:
                stats[sid].setdefault(bucket, (0.0, 0))
                bucket = _next_bucket(sid, bucket)
    return stats


def listener_daily_stats(conn, station_ids, start_ts, end_ts, now_ts=None,
                         tz_by_station=None):
    """Média/únicos por dia (fuso de cada estação) — dashboard e
    gráfico 'Ouvintes por Dia' da estação."""
    return _period_stats(conn, list(station_ids), "day",
                         start_ts, end_ts, now_ts,
                         tz_by_station=tz_by_station)


def listener_hourly_stats(conn, station_id, start_ts, end_ts, now_ts=None):
    """Média/únicos por hora (UTC) de uma estação — gráfico
    'Ouvintes por Hora' da estação. Devolve só o dict da estação."""
    return _period_stats(conn, [station_id], "hour",
                         start_ts, end_ts, now_ts)[station_id]
