"""Logs do sistema em memória (igual à página Logs do AzuraCast).

Captura os registros do logging do Python (inclui os logs do uvicorn,
que propagam para o logger raiz) num buffer circular de 500 linhas.
"""
import logging
from collections import deque
from datetime import datetime

_BUFFER = deque(maxlen=500)
_INSTALLED = False
# Contador monotônico de linhas já anexadas: é o cursor (position) do
# visualizador de log — o buffer circular apaga as antigas, mas a posição
# nunca volta, então o cliente nunca recebe a mesma linha duas vezes.
_TOTAL = 0


class _RingHandler(logging.Handler):
    def emit(self, record):
        global _TOTAL
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        _BUFFER.append({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": msg,
        })
        _TOTAL += 1


def install_log_buffer():
    global _INSTALLED
    if _INSTALLED:
        return
    handler = _RingHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level > logging.INFO:
        root.setLevel(logging.INFO)
    # Os loggers do uvicorn não propagam para o raiz (propagate=False
    # na configuração padrão), então o handler vai direto neles também.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.addHandler(handler)
        if lg.level > logging.INFO:
            lg.setLevel(logging.INFO)
    _INSTALLED = True


def set_debug_mode(enabled: bool):
    """debug_mode (admin): DEBUG no buffer de logs do painel."""
    level = logging.DEBUG if enabled else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    for handler in root.handlers:
        if isinstance(handler, _RingHandler):
            handler.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access",
                 "azuracast"):
        lg = logging.getLogger(name)
        lg.setLevel(level)
        for handler in lg.handlers:
            if isinstance(handler, _RingHandler):
                handler.setLevel(level)


def last_log_lines(n=200):
    return list(_BUFFER)[-max(1, min(n, 500)):]


def _fmt(ln):
    return f"{ln.get('time', '')} {ln.get('message', '')}"


def log_lines_since(position, n=200):
    """Linhas do log no formato do visualizador oficial (ApiLogContents).

    position é o cursor devolvido na resposta anterior (0 na 1ª chamada):
    devolve só as linhas novas desde ele. Se o cliente ficou para trás
    além da janela do buffer (500 linhas), devolve as últimas n de novo.
    Retorna (texto, nova_position, eof). O eof é sempre False: o log está
    vivo e o painel continua pedindo a cada 2,5 s.
    """
    lines = list(_BUFFER)
    total = _TOTAL
    try:
        pos = int(position or 0)
    except (TypeError, ValueError):
        pos = 0
    n = max(1, min(int(n or 200), 500))
    if pos <= 0 or pos >= total or pos < total - len(lines):
        # 1ª chamada, cliente adiantado (reinício) ou muito atrasado:
        # recomeça com as últimas n linhas.
        tail = lines[-n:]
        return "\n".join(_fmt(ln) for ln in tail), total, False
    # Linhas novas desde pos: o buffer começa na sequência total-len+1.
    start = pos - (total - len(lines))
    tail = lines[start:]
    return "\n".join(_fmt(ln) for ln in tail), total, False
