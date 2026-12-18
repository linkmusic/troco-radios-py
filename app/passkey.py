"""Passkeys (WebAuthn) — chaves de acesso sem senha.

Fluxo (igual ao do AzuraCast original):
- registrar: o navegador cria a credencial (impressão digital, PIN, chave
  de segurança) e o servidor guarda só o id + a chave pública;
- entrar: o navegador assina um desafio e o servidor confere a assinatura.

O desafio fica guardado no banco por 10 minutos (como o 2FA), nunca no
cliente. rp_id/origin saem dos cabeçalhos da requisição, então funciona
tanto no localhost quanto atrás de proxy (onde o host é o da URL pública).
"""

import base64
import secrets

from database import get_conn

CHALLENGE_TTL_MINUTES = 10


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    data = data.strip()
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def rp_from_request(request) -> tuple[str, str]:
    """(rp_id, origin) a partir dos cabeçalhos da requisição."""
    host_header = request.headers.get("host", "localhost")
    rp_id = host_header.split(":")[0]
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return rp_id, f"{proto}://{host_header}"


def store_challenge(challenge: bytes, purpose: str, user_id: int = None,
                    email: str = "") -> str:
    token = _b64url(challenge)
    conn = get_conn()
    conn.execute(
        "DELETE FROM webauthn_challenges WHERE created_at < datetime('now',"
        f" '-{CHALLENGE_TTL_MINUTES} minutes')")
    conn.execute(
        "INSERT INTO webauthn_challenges (challenge, user_id, email, purpose)"
        " VALUES (?,?,?,?)", (token, user_id, email, purpose))
    conn.commit()
    conn.close()
    return token


def take_challenge(token: str, purpose: str):
    """Consome o desafio (só vale uma vez) e devolve (bytes, user_id, email)."""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM webauthn_challenges WHERE challenge=? AND purpose=?"
        " AND created_at >= datetime('now',"
        f" '-{CHALLENGE_TTL_MINUTES} minutes')",
        (token, purpose)).fetchone()
    if row:
        conn.execute("DELETE FROM webauthn_challenges WHERE challenge=?",
                     (token,))
        conn.commit()
    conn.close()
    if not row:
        return None, None, None
    return _b64url_decode(row["challenge"]), row["user_id"], row["email"]


def new_challenge() -> bytes:
    return secrets.token_bytes(32)
