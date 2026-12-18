"""Assets do painel.

O bundle Vue (frontend/vite_dist/) e as imagens de marca
(frontend/img/) já vêm no repositório; nada é baixado na
inicialização. ensure_assets() é mantido como no-op para
compatibilidade com a importação em main.py.
"""


def ensure_assets() -> None:
    return None
