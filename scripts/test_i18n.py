import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Idiomas PT/EN/ES: normalização, Accept-Language e mensagens.

Uso: python3 scripts/test_i18n.py (não precisa do servidor no ar)
"""
import sys

sys.path.insert(0, str(ROOT / "app"))

from i18n import (SUPPORTED_LOCALES, locale_from_accept_language,  # noqa: E402
                  normalize_locale, resolve_locale, translate)

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name)
    else:
        fail += 1
        print("FALHOU -", name, "|", detail)


check("pt -> pt_BR", normalize_locale("pt") == "pt_BR")
check("en-US -> en_US", normalize_locale("en-US") == "en_US")
check("es_ES -> es_ES", normalize_locale("es_ES") == "es_ES")
check("fr -> fr_FR", normalize_locale("fr") == "fr_FR")
check("ar -> None", normalize_locale("ar") is None)
check("Accept-Language es primeiro",
      locale_from_accept_language("es-ES,es;q=0.9,en;q=0.8") == "es_ES")
check("Accept-Language qualidade manda",
      locale_from_accept_language("en;q=0.5,es;q=0.9") == "es_ES")
check("Accept-Language sem suporte",
      locale_from_accept_language("ar-EG,he;q=0.8") is None)
check("erro login EN",
      translate("en_US", "login_invalid") == "Invalid email or password.")
check("erro login ES", "no válidos" in translate("es_ES", "login_invalid"))
check("20 idiomas do oficial", len(SUPPORTED_LOCALES) == 20,
      str(len(SUPPORTED_LOCALES)))
check("de -> de_DE", normalize_locale("de") == "de_DE")
check("ja-JP -> ja_JP", normalize_locale("ja-JP") == "ja_JP")
check("zh -> zh_CN", normalize_locale("zh") == "zh_CN")
check("Accept-Language fr",
      locale_from_accept_language("fr-FR,fr;q=0.9") == "fr_FR")
check("padrão sem request é pt_BR ou TROCO_LOCALE",
      resolve_locale() in ("pt_BR", "en_US", "es_ES"))

from api_messages import translate_api_message as _tam  # noqa: E402
check("API EN", _tam("Estação não encontrada", "en_US") == "Station not found")
check("API ES", _tam("Sem permissão", "es_ES") == "Sin permiso")
check("API DE central", _tam("Sem permissão", "de_DE") == "Keine Berechtigung")
check("API JA central", _tam("Música não encontrada", "ja_JP") == "曲が見つかりません")
check("API padrão fuso EN",
      _tam("Fuso horário inválido: X/Y", "en_US") == "Invalid timezone: X/Y")
check("API PT intacto", _tam("Sem permissão", "pt_BR") == "Sem permissão")

print(f"\n{ok}/{ok + fail} testes de i18n passaram")
sys.exit(1 if fail else 0)
