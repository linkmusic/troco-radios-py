"""Autenticação: senhas, tokens de API e permissões.

O AzuraCast usa papéis (roles) com permissões globais e por estação.
Aqui: usuário admin + papéis simples + chaves de API por usuário.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time

from fastapi import Cookie, Header, HTTPException

from database import get_conn


_PBKDF2_ITERATIONS = 600_000


def hash_password(password: str) -> str:
    # Formato novo guarda as iterações (pbkdf2$<iter>$<salt>$<digest>),
    # para poder subir o custo depois sem invalidar senhas antigas.
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), _PBKDF2_ITERATIONS)
    return f"pbkdf2${_PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    # Senha importada do AzuraCast oficial (argon2id): cliente entra com
    # a mesma senha de sempre, sem precisar redefinir.
    if stored and stored.startswith("$argon2"):
        try:
            from argon2 import PasswordHasher
            from argon2.exceptions import VerificationError
            try:
                return PasswordHasher().verify(stored, password)
            except VerificationError:
                return False
        except ImportError:
            return False
    if not stored:
        return False
    parts = stored.split("$")
    try:
        if parts[0] == "pbkdf2" and len(parts) == 4:
            iterations, salt, digest = int(parts[1]), parts[2], parts[3]
            if not 1 <= iterations <= 5_000_000:
                return False
        elif len(parts) == 2:  # formato antigo: <salt>$<digest>, 100k
            iterations, salt, digest = 100_000, parts[0], parts[1]
        else:
            return False
    except (ValueError, IndexError):
        return False
    check = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), iterations)
    return hmac.compare_digest(check.hex(), digest)


# ---------- TOTP (autenticação em dois fatores, RFC 6238) ----------
def totp_new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_code(secret: str, timestamp: int, digits: int = 6, period: int = 30) -> str:
    padded = secret + "=" * ((8 - len(secret) % 8) % 8)
    key = base64.b32decode(padded)
    counter = int(timestamp // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def totp_verify(secret: str, code: str, window: int = 1) -> bool:
    code = (code or "").strip()
    if len(code) != 6 or not code.isdigit() or not secret:
        return False
    now = int(time.time())
    for i in range(-window, window + 1):
        if hmac.compare_digest(_totp_code(secret, now + i * 30), code):
            return True
    return False


# ---------- Chaves de API e sessões (tabela api_keys) ----------
# A coluna api_keys.key guarda SOMENTE o hash sha256 do token
# ("sha256:<hex>"), nunca o token em texto puro: vazamento do banco
# não entrega chave/sessão utilizável. O token em claro só existe na
# resposta da criação (mostrado uma vez) e no cookie/Bearer de quem usa.
# A autenticação hasheia o token apresentado e compara com o guardado,
# então migrar uma linha antiga (texto puro -> hash do mesmo token)
# NAO invalida quem já usa aquela chave/sessão.
# Sessoes de login moram na mesma tabela: name='login' (painel antigo)
# e name='oficial' (cookie do frontend Vue). Sao tratadas como sessão,
# não como chave de API (não listam nem apagam pela tela de chaves).
API_KEY_HASH_PREFIX = "sha256:"
SESSION_KEY_NAMES = ("login", "oficial", "login-token")
# Sessão de login expira em 30 dias (chave de API do usuário, não).
SESSION_TTL_SECONDS = 30 * 86400
# Teto de sessões "oficial" vivas por usuário (ver get_or_create_api_token).
_MAX_SESSIONS_PER_NAME = 5


def hash_api_key(token: str) -> str:
    """Forma guardada no banco para um token apresentado."""
    return API_KEY_HASH_PREFIX + hashlib.sha256(
        (token or "").encode()).hexdigest()


def _is_hashed_key(stored) -> bool:
    return bool(stored) and str(stored).startswith(API_KEY_HASH_PREFIX)


def _ensure_api_keys_expiry(conn) -> None:
    """Coluna expires_at + sessões antigas ganham prazo de 30 dias
    da criação; as já vencidas são apagadas."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(api_keys)")}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE api_keys ADD COLUMN expires_at INTEGER")
    marks = ",".join("?" * len(SESSION_KEY_NAMES))
    conn.execute(
        "UPDATE api_keys SET expires_at="
        " CAST(strftime('%s', created_at) AS INTEGER) + ?"
        f" WHERE expires_at IS NULL AND name IN ({marks})"
        " AND created_at IS NOT NULL",
        (SESSION_TTL_SECONDS, *SESSION_KEY_NAMES))
    conn.execute(
        "UPDATE api_keys SET expires_at=? WHERE expires_at IS NULL"
        f" AND name IN ({marks})",
        (int(time.time()) + SESSION_TTL_SECONDS, *SESSION_KEY_NAMES))
    conn.execute(
        f"DELETE FROM api_keys WHERE name IN ({marks})"
        " AND expires_at IS NOT NULL AND expires_at <= ?",
        (*SESSION_KEY_NAMES, int(time.time())))
    conn.commit()


def create_api_token_record(user_id: int, name: str = "login") -> dict:
    """Cria token novo, guarda só o hash e devolve id + token em claro.

    O token em claro sai daqui uma única vez (resposta da criação ou
    cookie de login); depois não há como recuperá-lo do banco.
    """
    token = secrets.token_urlsafe(32)
    expires_at = (int(time.time()) + SESSION_TTL_SECONDS
                  if name in SESSION_KEY_NAMES else None)
    conn = get_conn()
    try:
        _ensure_api_keys_expiry(conn)
        cur = conn.execute(
            "INSERT INTO api_keys (user_id, key, name, expires_at)"
            " VALUES (?,?,?,?)",
            (user_id, hash_api_key(token), name, expires_at),
        )
        key_id = cur.lastrowid
        conn.commit()
        row = conn.execute(
            "SELECT created_at FROM api_keys WHERE id=?",
            (key_id,)).fetchone()
    finally:
        conn.close()
    return {"id": key_id, "key": token,
            "created_at": row["created_at"] if row else None}


def create_api_token(user_id: int, name: str = "login") -> str:
    return create_api_token_record(user_id, name)["key"]


def get_or_create_api_token(user_id: int, name: str = "login") -> str:
    """Emite um token de sessão novo para (usuário, nome).

    Antes reusava o token guardado no banco; com o hash isso e
    impossível (o texto puro não existe mais no banco). Cada login
    oficial emite uma sessão nova e as anteriores CONTINUAM validas
    (outro navegador/dispositivo não é deslogado), com teto de
    _MAX_SESSIONS_PER_NAME sessões vivas por usuário+nome: as mais
    antigas além do teto sao apagadas, para não voltar o acúmulo de
    dezenas de chaves "oficial" visto em 2026-12-10.
    """
    record = create_api_token_record(user_id, name)
    conn = get_conn()
    try:
        conn.execute(
            "DELETE FROM api_keys WHERE user_id=? AND name=? AND id NOT IN"
            " (SELECT id FROM api_keys WHERE user_id=? AND name=?"
            "  ORDER BY id DESC LIMIT ?)",
            (user_id, name, user_id, name, _MAX_SESSIONS_PER_NAME),
        )
        conn.commit()
    finally:
        conn.close()
    return record["key"]


def revoke_api_token(token: str) -> None:
    if not token:
        return
    conn = get_conn()
    try:
        # Hash do apresentado; o texto puro só casa linha legada ainda
        # não migrada. Token apresentado comecando com o prefixo do
        # hash nunca casa direto (senão o hash vazado viraria chave).
        if _is_hashed_key(token):
            conn.execute("DELETE FROM api_keys WHERE key=?",
                         (hash_api_key(token),))
        else:
            conn.execute(
                "DELETE FROM api_keys WHERE key IN (?,?)",
                (hash_api_key(token), token))
        conn.commit()
    finally:
        conn.close()


def migrate_api_keys_to_hash(conn=None) -> int:
    """Hasheia no lugar toda linha legada em texto puro. Idempotente.

    Quem usa a chave/sessão atual não percebe: o token apresentado
    hasheia para exatamente o valor guardado. Devolve quantas linhas
    foram migradas. Roda no startup (app/main.py).
    """
    own = conn is None
    if own:
        conn = get_conn()
    migrated = 0
    try:
        rows = conn.execute(
            "SELECT id, key FROM api_keys WHERE key NOT LIKE ?",
            (API_KEY_HASH_PREFIX + "%",)).fetchall()
        for row in rows:
            try:
                conn.execute(
                    "UPDATE api_keys SET key=? WHERE id=?",
                    (hash_api_key(row["key"]), row["id"]))
                migrated += 1
            except Exception:
                # Ja existe linha com o hash deste mesmo token (UNIQUE):
                # a linha em texto puro e duplicada, sai fora.
                conn.execute("DELETE FROM api_keys WHERE id=?",
                             (row["id"],))
        conn.commit()
    finally:
        if own:
            conn.close()
    return migrated


# Campos que NUNCA podem sair numa resposta nem circular no dict do
# usuário autenticado: qualquer endpoint que devolva `user` (ou parte
# dele) vazava o hash da senha e o segredo do 2FA.
SENSITIVE_USER_FIELDS = ("password_hash", "totp_secret", "password",
                         "auth_password", "api_key", "key",
                         "totp_pending_secret", "_session_expires_at")


def sanitize_user(user):
    """Cópia do usuário sem segredos (hash de senha, segredo TOTP).

    Quem precisa saber se há 2FA configurado usa `has_totp_secret`
    (bool), sem o segredo em si.
    """
    if not user:
        return user
    out = dict(user)
    out["has_totp_secret"] = bool(out.get("totp_secret"))
    for field in SENSITIVE_USER_FIELDS:
        out.pop(field, None)
    return out


def get_user_by_token(token: str):
    if not token:
        return None
    conn = get_conn()
    try:
        _ensure_api_keys_expiry(conn)
        row = conn.execute(
            "SELECT u.*, k.id AS _api_key_id, k.key AS _stored_key,"
            " k.expires_at AS _session_expires_at"
            " FROM users u JOIN api_keys k ON k.user_id = u.id"
            " WHERE k.key=?",
            (hash_api_key(token),),
        ).fetchone()
        if row is None and not _is_hashed_key(token):
            # Linha legada em texto puro (banco anterior a migracao ou
            # restaurado): aceita uma vez e já grava o hash no lugar.
            # Apresentar o próprio hash guardado NAO autentica: token
            # com prefixo de hash só casa pelo hash dele, nunca direto.
            row = conn.execute(
                "SELECT u.*, k.id AS _api_key_id, k.key AS _stored_key,"
                " k.expires_at AS _session_expires_at"
                " FROM users u JOIN api_keys k ON k.user_id = u.id"
                " WHERE k.key=?",
                (token,),
            ).fetchone()
            if row is not None:
                try:
                    conn.execute(
                        "UPDATE api_keys SET key=? WHERE id=?",
                        (hash_api_key(token), row["_api_key_id"]))
                    conn.commit()
                except Exception:
                    pass
    finally:
        conn.close()
    if not row:
        return None
    if row["_session_expires_at"] is not None and             int(row["_session_expires_at"]) <= int(time.time()):
        conn = get_conn()
        conn.execute("DELETE FROM api_keys WHERE id=?",
                     (row["_api_key_id"],))
        conn.commit()
        conn.close()
        return None
    user = dict(row)
    user.pop("_session_expires_at", None)
    user.pop("_api_key_id", None)
    user.pop("_stored_key", None)
    return sanitize_user(user)


def get_current_user(authorization: str = Header(default=""),
                     azura_token: str = Cookie(default=""),
                     x_api_key: str = Header(default="",
                                             alias="X-API-Key")):
    # O frontend oficial (Vue) usa cookie de sessão; a API oficial usa
    # o cabeçalho X-API-Key com a chave gerada no painel. Aceita os
    # três (antes X-API-Key era ignorado e a chave "não funcionava").
    token = ""
    if authorization.startswith("Bearer "):
        token = authorization[7:]
    elif x_api_key:
        token = x_api_key.strip()
    elif azura_token:
        token = azura_token
    if not token:
        raise HTTPException(401, "Token de acesso obrigatório")
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(401, "Token inválido")
    return user


def require_admin(authorization: str = Header(default=""),
                  azura_token: str = Cookie(default=""),
                  x_api_key: str = Header(default="",
                                          alias="X-API-Key")):
    current = get_current_user(authorization, azura_token, x_api_key)
    if not current.get("is_admin"):
        raise HTTPException(403, "Acesso restrito ao administrador")
    return current


# ---------- Permissões granulares (papéis do AzuraCast oficial) ----------
# Fonte única dos nomes oficiais: oficial.py e as outras frentes devem
# importar daqui em vez de duplicar listas ou reimplementar a checagem.
GLOBAL_PERMISSIONS = [
    "administer all", "view administration", "view system logs",
    "administer settings", "administer api keys", "administer stations",
    "administer custom fields", "administer backups",
    "administer storage locations",
]
STATION_PERMISSIONS = [
    "administer all", "view station management", "view station reports",
    "view station logs", "manage station profile",
    "manage station broadcasting", "manage station streamers",
    "manage station mounts", "manage station remotes",
    "manage station media", "delete station media",
    "manage station automation",
    "manage station podcasts",
]

# Apelidos curtos por recurso/ação -> nome(s) oficial(is) que liberam.
# "edit"/"broadcast"/"view" mantêm a semântica que routes.user_can já
# tinha, para as outras frentes trocarem a implementação sem mudar o
# comportamento; os demais são granulares (um recurso só).
PERMISSION_ALIASES = {
    "view": ("view station management",),
    "view_station": ("view station management",),
    "reports": ("view station reports",),
    "logs": ("view station logs",),
    "profile": ("manage station profile",),
    "broadcasting": ("manage station broadcasting",),
    "streamers": ("manage station streamers",),
    "mounts": ("manage station mounts",),
    "remotes": ("manage station remotes",),
    "media": ("manage station media",),
    "media_delete": ("delete station media",),
    "delete_media": ("delete station media",),
    "automation": ("manage station automation",),
    "podcasts": ("manage station podcasts",),
    "broadcast": ("manage station broadcasting",),
    # Sem "edit" genérico: cada recurso exige sua permissão oficial.
    "admin": ("administer all",),
    "administration": ("view administration",),
    "system_logs": ("view system logs",),
    "settings": ("administer settings",),
    "api_keys": ("administer api keys",),
    "stations_admin": ("administer stations",),
    "custom_fields": ("administer custom fields",),
    "backups": ("administer backups",),
    "storage_locations": ("administer storage locations",),
}


def user_role_ids(user) -> list:
    """Papéis do usuário: o principal (users.role_id) + user_roles."""
    if not user:
        return []
    role_ids = [user["role_id"]] if user.get("role_id") else []
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT role_id FROM user_roles WHERE user_id=?",
            (user["id"],)).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    for r in rows:
        if r["role_id"] not in role_ids:
            role_ids.append(r["role_id"])
    return role_ids


def _role_permission_rows(user):
    role_ids = user_role_ids(user)
    if not role_ids:
        return []
    conn = get_conn()
    try:
        marks = ",".join("?" * len(role_ids))
        return conn.execute(
            "SELECT station_id, action_name FROM role_permissions"
            f" WHERE role_id IN ({marks})", role_ids).fetchall()
    except Exception:
        return []
    finally:
        conn.close()


def user_permissions(user) -> dict:
    """Permissões no formato do frontend oficial:
    {"global": [...], "station": [{"id": sid, "permissions": [...]}]}.

    Admin (is_admin ou "administer all" global) recebe tudo, em todas
    as estações. Permissão de estação gravada sem station_id NÃO vira
    global nem libera todas as estações (era o vazamento: uma linha
    "manage station media" com station_id NULL contava para qualquer
    estação em routes.user_can e aparecia como global no menu).
    """
    if not user:
        return {"global": [], "station": []}
    rows = _role_permission_rows(user)
    global_perms = []
    station_perms = {}
    for r in rows:
        action = r["action_name"]
        if r["station_id"] is None:
            if action in GLOBAL_PERMISSIONS and action not in global_perms:
                global_perms.append(action)
        else:
            perms = station_perms.setdefault(r["station_id"], [])
            if action not in perms:
                perms.append(action)
    if user.get("is_admin") or "administer all" in global_perms:
        conn = get_conn()
        try:
            stations = conn.execute(
                "SELECT id FROM stations ORDER BY name").fetchall()
        finally:
            conn.close()
        return {"global": list(GLOBAL_PERMISSIONS),
                "station": [{"id": s["id"],
                             "permissions": list(STATION_PERMISSIONS)}
                            for s in stations]}
    return {"global": global_perms,
            "station": [{"id": sid, "permissions": perms}
                        for sid, perms in sorted(station_perms.items())]}


def _wanted_actions(action: str):
    """(nomes oficiais aceitos, é o "edit" genérico?)"""
    action = (action or "").strip()
    if action == "edit":
        return (), False  # genérico não libera nada (granular oficial)
    if action in PERMISSION_ALIASES:
        return PERMISSION_ALIASES[action], False
    return (action,), False  # nome oficial (ou desconhecido: nega)


def user_can(user, station_id=None, action=None, *, resource=None) -> bool:
    """True se o usuário pode `action` (na estação `station_id`).

    Uso: user_can(user, station_id, "media") / "manage station media" /
    "edit" / "broadcast" / "view"; global: user_can(user, None,
    "administer backups") ou user_can(user, action="backups").
    `resource=` é sinônimo de `action=`. Admin pode tudo; "administer
    all" global também. Permissão de estação só vale para a estação
    dela (station_id NULL em permissão de estação não libera nada).
    """
    action = action or resource or ""
    if not user or not action:
        return False
    if user.get("is_admin"):
        return True
    wanted, generic_edit = _wanted_actions(action)
    for r in _role_permission_rows(user):
        name, sid = r["action_name"], r["station_id"]
        if sid is None and name == "administer all":
            return True
        if station_id is None:
            # Checagem global: só linhas globais (station_id NULL) de
            # permissão global.
            if sid is not None or name not in GLOBAL_PERMISSIONS:
                continue
        else:
            # Checagem por estação: linha daquela estação, ou linha
            # global de permissão global (ex.: administer stations).
            if sid is not None and int(sid) != int(station_id):
                continue
            if sid is None and name not in GLOBAL_PERMISSIONS:
                continue
        if generic_edit:
            if name.startswith("manage station ") or \
                    name == "administer all":
                return True
        elif name in wanted:
            return True
    return False


def user_can_view_station(user, station_id) -> bool:
    """Ver a estação: admin ou 'view station management' nela."""
    if not user:
        return False
    if user.get("is_admin"):
        return True
    for r in _role_permission_rows(user):
        if r["station_id"] is None and r["action_name"] == "administer all":
            return True
        if r["station_id"] is not None and \
                int(r["station_id"]) == int(station_id) and \
                r["action_name"] == "view station management":
            return True
    return False


def require_permission(action: str, station_id=None):
    """Dependência FastAPI: exige `action` (na estação da rota, se
    houver station_id no caminho, ou no `station_id` fixo dado).

        @router.get("/api/stations/{station_id}/media",
                    dependencies=[Depends(require_permission("media"))])
    """
    from fastapi import Depends, Request

    def _check(request: Request,
               user: dict = Depends(get_current_user)):
        sid = station_id
        if sid is None and "station_id" in request.path_params:
            try:
                sid = int(request.path_params["station_id"])
            except (TypeError, ValueError):
                sid = None
        if not user_can(user, sid, action):
            raise HTTPException(403, "Sem permissão para esta ação")
        return user

    return _check
