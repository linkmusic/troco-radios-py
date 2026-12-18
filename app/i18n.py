"""Idiomas da interface: todos os do AzuraCast oficial (20).

O frontend Vue (baseado no AzuraCast oficial) já traz as traduções
en_US/es_ES/pt_BR no bundle; este módulo só decide QUAL locale vai
nos globals da página (login, painel e páginas públicas).

Ordem de escolha:
1. preferência salva do usuário (painel, quando logado);
2. ``?lang=`` na URL (en, es, pt, en_US, es-ES...);
3. cookie ``troco_locale`` (gravado ao escolher no login);
4. ``Accept-Language`` do navegador;
5. ``TROCO_LOCALE`` no ambiente (idioma padrão da instância);
6. pt_BR.
"""

from __future__ import annotations

import os

# Todos os idiomas do AzuraCast oficial presentes no bundle Vue,
# mais o en_US (idioma-fonte das strings, sem arquivo de tradução).
SUPPORTED_LOCALES = {
    "pt_BR": "Português (Brasil)",
    "pt_PT": "Português (Portugal)",
    "en_US": "English",
    "es_ES": "Español",
    "de_DE": "Deutsch",
    "fr_FR": "Français",
    "it_IT": "Italiano",
    "nl_NL": "Nederlands",
    "pl_PL": "Polski",
    "cs_CZ": "Čeština",
    "el_GR": "Ελληνικά",
    "hu_HU": "Magyar",
    "nb_NO": "Norsk bokmål",
    "sv_SE": "Svenska",
    "tr_TR": "Türkçe",
    "ru_RU": "Русский",
    "uk_UA": "Українська",
    "ja_JP": "日本語",
    "ko_KR": "한국어",
    "zh_CN": "中文（简体）",
}

_LOCALE_PARTS = {
    code: (code.split("_")[0], code.replace("_", "-"))
    for code in SUPPORTED_LOCALES
}

# Atalhos: "en" -> en_US, "pt" -> pt_BR, "de" -> de_DE etc.
_ALIASES = {}
for _code in SUPPORTED_LOCALES:
    _ALIASES[_code.lower().replace("_", "-")] = _code
    _ALIASES.setdefault(_code.split("_")[0], _code)
_ALIASES["pt"] = "pt_BR"
_ALIASES["en"] = "en_US"
_ALIASES["es"] = "es_ES"
_ALIASES["no"] = "nb_NO"
_ALIASES["zh"] = "zh_CN"

COOKIE_NAME = "troco_locale"

# Textos do servidor fora do Vue (login, títulos, erros do login).
# PT/EN/ES traduzidos; os demais idiomas usam o inglês aqui
# (a interface Vue em si vem traduzida do bundle oficial).
MESSAGES = {
    "pt_BR": {
        "panel_description": "Painel da rádio",
        "login_invalid": "E-mail ou senha inválidos.",
        "login_blocked": ("Muitas tentativas de login. "
                          "Aguarde alguns minutos e tente de novo."),
        "login_2fa_required": ("Esta conta usa autenticação em dois "
                               "fatores. Entre com e-mail, senha e o "
                               "código do aplicativo autenticador."),
        "login_link_invalid": "Link de login inválido ou expirado.",
        "close": "Fechar",
        "history": "Histórico",
        "ondemand": "Sob demanda",
        "schedule": "Programação",
        "requests": "Pedidos",
    },
    "en_US": {
        "panel_description": "Radio panel",
        "login_invalid": "Invalid email or password.",
        "login_blocked": ("Too many login attempts. "
                          "Wait a few minutes and try again."),
        "login_2fa_required": ("This account uses two-factor "
                               "authentication. Sign in with your email, "
                               "password and the code from your "
                               "authenticator app."),
        "login_link_invalid": "Invalid or expired login link.",
        "close": "Close",
        "history": "History",
        "ondemand": "On demand",
        "schedule": "Schedule",
        "requests": "Requests",
    },
    "es_ES": {
        "panel_description": "Panel de la radio",
        "login_invalid": "Correo o contraseña no válidos.",
        "login_blocked": ("Demasiados intentos de inicio de sesión. "
                          "Espera unos minutos e inténtalo de nuevo."),
        "login_2fa_required": ("Esta cuenta usa autenticación en dos "
                               "factores. Inicia sesión con tu correo, "
                               "contraseña y el código de la aplicación "
                               "de autenticación."),
        "login_link_invalid": "Enlace de inicio de sesión no válido o caducado.",
        "close": "Cerrar",
        "history": "Historial",
        "ondemand": "A la carta",
        "schedule": "Programación",
        "requests": "Peticiones",
    },
}


def normalize_locale(value) -> str | None:
    if not value:
        return None
    key = str(value).strip().lower().replace("_", "-")
    if key in _ALIASES:
        return _ALIASES[key]
    short = key.split("-", 1)[0]
    return _ALIASES.get(short)


def default_locale() -> str:
    return (normalize_locale(os.environ.get("TROCO_LOCALE"))
            or normalize_locale(os.environ.get("AZURACAST_LOCALE"))
            or "pt_BR")


def locale_from_accept_language(header: str | None) -> str | None:
    if not header:
        return None
    candidates = []
    for part in header.split(","):
        bits = part.strip().split(";")
        tag = bits[0].strip()
        quality = 1.0
        for param in bits[1:]:
            param = param.strip()
            if param.startswith("q="):
                try:
                    quality = float(param[2:])
                except ValueError:
                    quality = 0.0
        locale = normalize_locale(tag)
        if locale and quality > 0:
            candidates.append((quality, locale))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_locale(request=None, user_locale=None) -> str:
    """Locale efetivo da página (ver ordem no topo do módulo)."""
    locale = normalize_locale(user_locale)
    if locale:
        return locale
    if request is not None:
        try:
            locale = normalize_locale(request.query_params.get("lang"))
        except Exception:
            locale = None
        if locale:
            return locale
        locale = normalize_locale(request.cookies.get(COOKIE_NAME))
        if locale:
            return locale
        locale = locale_from_accept_language(
            request.headers.get("accept-language"))
        if locale:
            return locale
    return default_locale()


def locale_globals(locale: str) -> dict:
    locale = normalize_locale(locale) or default_locale()
    short, dashes = _LOCALE_PARTS[locale]
    return {"locale": locale, "localeShort": short,
            "localeWithDashes": dashes}


def html_lang(locale: str) -> str:
    return _LOCALE_PARTS[normalize_locale(locale) or default_locale()][1]


def translate(locale: str, key: str) -> str:
    locale = normalize_locale(locale) or default_locale()
    if locale.startswith("pt"):
        locale = "pt_BR"
    return (MESSAGES.get(locale, {}).get(key)
            or MESSAGES["en_US"][key])
