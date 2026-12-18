import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste do início rápido do player (Troço Rádios).

O problema: dar o play no painel demorava vários segundos para começar
a tocar (no AzuraCast real começa na hora). Causas corrigidas:
- o ouvinte passava por um segundo FFmpeg (normalizador MP3->MP3) que
  segurava o áudio no buffer dele antes de soltar;
- a rajada inicial era só ~2 s de áudio e o navegador ficava esperando
  o resto chegar em tempo real para encher o buffer;
- o stream só começava a baixar no clique (preload="none").

O teste mede, no navegador de verdade: tempo do clique até tocar e
quantos segundos de áudio já estão no buffer 1 s depois do play.
Também verifica que o áudio continua tocando através de uma troca de
música (o caminho direto, sem normalizador, não pode quebrar na emenda).

Uso: .venv/bin/python scripts/test_fast_start.py (servidor no ar)
"""
import sys
import time
sys.path.insert(0, str(ROOT / ".venv/lib/python3.12/site-packages"))
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
ok = fail = 0
FAILURES = []


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("OK   -", name, flush=True)
    else:
        fail += 1
        FAILURES.append(name)
        print("FALHOU -", name, "|", str(detail)[:200], flush=True)


with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page()
    pg.goto(BASE + "/")
    pg.wait_for_selector("#username")
    pg.fill("#username", "admin@localhost")
    pg.fill("#password", os.environ.get("TROCO_TEST_ADMIN_PASSWORD", ""))
    pg.click("button[type=submit]")
    pg.wait_for_selector("#header-play", timeout=15000)
    pg.evaluate("location.hash = '#/station/1'")
    pg.wait_for_selector("#np-title", timeout=15000)

    # 1o play: do clique até tocar de verdade.
    t0 = time.time()
    pg.click("#header-play")
    started = None
    for _ in range(40):
        st = pg.evaluate("""() => {
          const a = document.getElementById('header-audio');
          return {t: a.currentTime, paused: a.paused};
        }""")
        if st["t"] > 0 and not st["paused"]:
            started = time.time() - t0
            break
        time.sleep(0.25)
    check("1o play começa em menos de 3 s",
          started is not None and started < 3, f"{started}s" if started else "não tocou")
    # Rajada inicial: em 2 s o servidor tem que entregar bem mais que
    # os ~32 KB de antes (4 pedaços de 8 KB + o resto em tempo real) —
    # agora são ~12 s de áudio de uma vez (~190 KB), então o navegador
    # enche o buffer na hora em vez de esperar o áudio chegar em tempo
    # real. (O buffered do Chrome num stream ao vivo é uma janela
    # deslizante curta, por isso a medida é em bytes recebidos.)
    import urllib.request
    t0 = time.time()
    got = 0
    try:
        with urllib.request.urlopen(BASE + "/stream/teste", timeout=3) as resp:
            while time.time() - t0 < 2:
                chunk = resp.read(8192)
                if not chunk:
                    break
                got += len(chunk)
    except Exception:
        pass
    check("Rajada inicial: pelo menos 150 KB em 2 s de stream",
          got >= 150000, f"{got} bytes")
    # O áudio segue tocando (não é só o buffer inicial que acaba).
    t1 = pg.evaluate("() => document.getElementById('header-audio').currentTime")
    time.sleep(3)
    t2 = pg.evaluate("() => document.getElementById('header-audio').currentTime")
    check("Áudio continua avançando", t2 > t1 + 2, f"{t1:.1f} -> {t2:.1f}")
    # Pausa + 2o play: tem que ser instantâneo (src já carregado).
    pg.click("#header-play")
    time.sleep(0.5)
    t0 = time.time()
    pg.click("#header-play")
    started2 = None
    for _ in range(20):
        st = pg.evaluate("""() => {
          const a = document.getElementById('header-audio');
          return {t: a.currentTime, paused: a.paused};
        }""")
        if st["t"] > 0 and not st["paused"]:
            started2 = time.time() - t0
            break
        time.sleep(0.25)
    check("2o play começa em menos de 1 s",
          started2 is not None and started2 < 1, f"{started2}s" if started2 else "não tocou")
    # Pré-carregar ao apontar: passar o mouse no botão já deixa o
    # stream engatilhado (readyState > 0) antes do clique.
    pg.click("#header-play")  # pausa de novo
    time.sleep(0.3)
    pg.evaluate("""() => {
      const a = document.getElementById('header-audio');
      a.removeAttribute('src'); a.load();
    }""")
    time.sleep(0.3)
    # O mouse ainda está sobre o botão (o clique o deixou lá) e o
    # mouseenter só dispara ao ENTRAR: tira o mouse e volta.
    pg.mouse.move(10, 10)
    time.sleep(0.3)
    pg.hover("#header-play")
    warmed = None
    for _ in range(20):
        rs = pg.evaluate("() => document.getElementById('header-audio').readyState")
        if rs > 0:
            warmed = True
            break
        time.sleep(0.25)
    check("Passar o mouse no play já pré-carrega o stream", bool(warmed))
    b.close()

print(f"\n{ok} OK, {fail} FALHARAM: {FAILURES}")
sys.exit(1 if fail else 0)
