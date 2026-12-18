import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Idiomas PT/EN/ES: normalização, Accept-Language e mensagens.

Uso: python3 scripts/test_i18n.py (não precisa do servidor no ar)
"""
import sys

sys.path.insert(0, str(ROOT / "app"))

from i18n import (locale_from_accept_language, normalize_locale,  # noqa: E402
                  resolve_locale, translate)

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
check("fr -> None", normalize_locale("fr") is None)
check("Accept-Language es primeiro",
      locale_from_accept_language("es-ES,es;q=0.9,en;q=0.8") == "es_ES")
check("Accept-Language qualidade manda",
      locale_from_accept_language("en;q=0.5,es;q=0.9") == "es_ES")
check("Accept-Language sem suporte",
      locale_from_accept_language("fr-FR,de;q=0.8") is None)
check("erro login EN",
      translate("en_US", "login_invalid") == "Invalid email or password.")
check("erro login ES", "no válidos" in translate("es_ES", "login_invalid"))
check("padrão sem request é pt_BR ou TROCO_LOCALE",
      resolve_locale() in ("pt_BR", "en_US", "es_ES"))

print(f"\n{ok}/{ok + fail} testes de i18n passaram")
sys.exit(1 if fail else 0)
