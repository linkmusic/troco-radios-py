"""Localiza os binários ffmpeg/ffprobe usados pelo app.

Ordem de procura:
1) ffmpeg/ffprobe do sistema (ex.: `sudo apt-get install -y ffmpeg`) —
   o jeito mais rápido, sem baixar nada;
2) binários estáticos do pacote `static-ffmpeg` (está no
   requirements.txt): baixados uma só vez na primeira necessidade e
   guardados em cache.

Sem nenhum dos dois, as funções devolvem None e o resto do app degrada
com elegância: upload aceito sem metadados, transmissão em espera até o
ffmpeg existir, WebDJ recusado. Nada quebra por falta do binário.
"""

import shutil

_cache = None


def _resolve():
    global _cache
    if _cache is not None:
        return _cache
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        try:
            from static_ffmpeg import run as _sfrun
            s_ffmpeg, s_ffprobe = \
                _sfrun.get_or_fetch_platform_executables_else_raise()
            ffmpeg = ffmpeg or s_ffmpeg
            ffprobe = ffprobe or s_ffprobe
        except Exception:
            pass
    _cache = (ffmpeg, ffprobe)
    return _cache


def get_ffmpeg():
    """Caminho do ffmpeg, ou None se não houver nenhum disponível."""
    return _resolve()[0]


def get_ffprobe():
    """Caminho do ffprobe, ou None se não houver nenhum disponível."""
    return _resolve()[1]


# ---------- Colheita de processos filhos (anti-zumbi) ----------
# Todo Popen do motor (ffmpeg de faixa/relay/par, normalizador, HLS,
# silencio) e registrado aqui. kill() sem wait() deixava o filho como
# zumbi ate o processo pai morrer; com 17 radios trocando de faixa o
# tempo todo, os zumbis acumulavam. Um vigia leve colhe (poll =
# waitpid especifico, sem roubar filho de subprocess.run alheio) os
# registrados que ja terminaram, e terminate_and_reap mata+espera.
import threading as _threading
import time as _time

_TRACKED = set()
_TRACKED_LOCK = _threading.Lock()
_REAPER_STARTED = False


def register_process(proc):
    """Registra um Popen para colheita; devolve o proprio proc."""
    global _REAPER_STARTED
    if proc is None:
        return proc
    with _TRACKED_LOCK:
        _TRACKED.add(proc)
        start = not _REAPER_STARTED
        _REAPER_STARTED = True
    if start:
        _threading.Thread(target=_reaper_loop, daemon=True,
                          name="ffmpeg-reaper").start()
    return proc


def reap_children():
    """Colhe os filhos registrados ja terminados. Retorna quantos."""
    reaped = 0
    with _TRACKED_LOCK:
        procs = list(_TRACKED)
    for proc in procs:
        try:
            if proc.poll() is not None:  # poll faz o waitpid do filho
                reaped += 1
                with _TRACKED_LOCK:
                    _TRACKED.discard(proc)
        except Exception:
            with _TRACKED_LOCK:
                _TRACKED.discard(proc)
    return reaped


def _reaper_loop():
    while True:
        _time.sleep(5)
        try:
            reap_children()
        except Exception:
            pass


def terminate_and_reap(proc, timeout=3.0):
    """Mata (se vivo) e ESPERA o filho: nada de zumbi.

    Fecha os pipes depois de matar/esperar.
    Se nao morrer no prazo, fica registrado e o vigia colhe depois.
    """
    if proc is None:
        return
    register_process(proc)
    # Mata ANTES de fechar os pipes: fechar o stdout com outra thread
    # bloqueada no read() pode travar esperando o lock do buffer.
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=timeout)
    except Exception:
        pass
    for stream in (getattr(proc, "stdin", None),
                   getattr(proc, "stdout", None),
                   getattr(proc, "stderr", None)):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass
    try:
        if proc.poll() is not None:
            with _TRACKED_LOCK:
                _TRACKED.discard(proc)
    except Exception:
        pass
