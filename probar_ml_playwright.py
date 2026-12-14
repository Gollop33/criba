#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CRIBA · Pruebas offline de Playwright para Mercado Livre (probar_ml_playwright.py)
==================================================================================
Verifica sin tocar la red:
  1. Parseo de ML_PORTAL_COOKIE en cookies de Playwright (.mercadolivre.com.br)
  2. Detección de muros CAPTCHA / verificación de cuenta
  3. Reintentos con backoff exponencial ante fallos transitorios y parada limpia
     inmediata cuando hay muro CAPTCHA
  4. Sesión persistente + inyección/guardado de cookies con Playwright mockeado
  5. Extracción de ofertas (.poly-card) + promos reales (_extraer_promos_ml)

Uso: python probar_ml_playwright.py
"""
import io
import json
import sys
import tempfile
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import agente_ml as ml

FALLOS = []
PRUEBAS = 0


def check(nombre, condicion, detalle=""):
    global PRUEBAS
    PRUEBAS += 1
    if condicion:
        print(f"  [OK]    {nombre}")
    else:
        print(f"  [FALLO] {nombre} {detalle}")
        FALLOS.append(nombre)


HTML_OFERTAS_OK = """
<html><head><title>Ofertas do dia | Mercado Livre</title></head><body>
<script>
{"metadata":{"id":"MLB999111222"},"product_id":"MLB999111222",
"price_total","type":"price","price":{"value":2000.0},
"tracks":{"price":{"promotions":[{"campaigns":[{"type":"PIX"}]}],"price":1800.0}},
"promotions":[{"type":"coupon","values":[{"price":{"value":1750.0}}]}]}
</script>
<div class="poly-card">
  <a href="https://www.mercadolivre.com.br/monitor-gamer-27/p/MLB999111222?reco=1">
    <span class="poly-component__title">Monitor Gamer LG UltraGear 27 144Hz IPS</span>
  </a>
  <img src="https://http2.mlstatic.com/monitor.jpg" />
  <div class="poly-price__label"><s><span class="andes-money-amount__fraction">2.000</span><span class="andes-money-amount__cents">00</span></s></div>
  <div class="poly-price__current"><span class="andes-money-amount__fraction">1.500</span><span class="andes-money-amount__cents">00</span></div>
  <span>em até 10x de R$ 150,00 sem juros Frete grátis</span>
</div>
<div class="poly-card">
  <a href="https://click1.mercadolivre.com.br/mclics/clicks/external/MLB/count?id=1">
    <span class="poly-component__title">Anuncio patrocinado que no debe entrar</span>
  </a>
  <div class="poly-price__label"><s><span class="andes-money-amount__fraction">500</span></s></div>
  <div class="poly-price__current"><span class="andes-money-amount__fraction">400</span></div>
</div>
</body></html>
"""


class FakeResp:
    def __init__(self, status=200):
        self.status = status


class FakePage:
    def __init__(self, seq):
        self.seq = list(seq)
        self.url = ""
        self._title = ""
        self._html = ""
        self.calls = 0

    def goto(self, url, **kw):
        self.calls += 1
        step = self.seq.pop(0)
        if isinstance(step, Exception):
            raise step
        status, final_url, title, html = step
        self.url = final_url or url
        self._title = title
        self._html = html
        return FakeResp(status)

    def wait_for_selector(self, sel, timeout=5000):
        return None

    def title(self):
        return self._title

    def content(self):
        return self._html


def main():
    print("=" * 68)
    print("  CRIBA · PRUEBAS OFFLINE · PLAYWRIGHT MERCADO LIVRE")
    print("=" * 68)

    # 1. Cookies
    cookies = ml.parsear_cookies_ml("ssid=abc123; _d2id=xyz=789; invalid")
    check("parsear_cookies_ml extrae cookies válidas",
          len(cookies) == 2 and cookies[0]["name"] == "ssid" and cookies[1]["value"] == "xyz=789"
          and cookies[0]["domain"] == ".mercadolivre.com.br")
    check("estructura_cookie no filtra valores secretos",
          "abc123" not in ml._estructura_cookie("ssid=abc123; _d2id=xyz")
          and "2 cookies" in ml._estructura_cookie("ssid=abc123; _d2id=xyz"))

    # 2. Detección de bloqueo CAPTCHA
    check("detecta /captcha/wall", ml._es_bloqueo_ml("https://www.mercadolivre.com.br/captcha/wall/logged?tid=1"))
    check("detecta /gz/account-verification", ml._es_bloqueo_ml("https://www.mercadolivre.com.br/gz/account-verification?go=x"))
    check("no marca página normal como bloqueo", not ml._es_bloqueo_ml("https://www.mercadolivre.com.br/ofertas", "Ofertas", HTML_OFERTAS_OK))

    # 3. Backoff ante fallos transitorios -> éxito en intento 3
    dormidos = []
    pg_retry = FakePage([
        TimeoutError("timeout 1"),
        (503, "https://www.mercadolivre.com.br/ofertas", "503", ""),
        (200, "https://www.mercadolivre.com.br/ofertas", "Ofertas", HTML_OFERTAS_OK),
    ])
    est, html = ml._navegar_con_backoff(
        pg_retry, "https://www.mercadolivre.com.br/ofertas", "Informática",
        max_intentos=3, base_delay=1.0, sleep_fn=dormidos.append
    )
    check("backoff reintenta y recupera tras timeout + 503", est == "ok" and pg_retry.calls == 3)
    check("backoff aplica esperas crecientes (2 esperas)", len(dormidos) == 2 and dormidos[1] > dormidos[0])

    # 4. CAPTCHA detiene de inmediato sin reintentos inútiles
    dormidos_cap = []
    pg_cap = FakePage([
        (200, "https://www.mercadolivre.com.br/captcha/wall/logged?captcha_site_key=abc", "Segurança — Mercado Livre", "<html></html>"),
    ])
    est_cap, _ = ml._navegar_con_backoff(
        pg_cap, "https://www.mercadolivre.com.br/ofertas", "Informática",
        max_intentos=3, base_delay=1.0, sleep_fn=dormidos_cap.append
    )
    check("muro CAPTCHA detiene al primer intento", est_cap == "bloqueo_captcha" and pg_cap.calls == 1 and dormidos_cap == [])

    # 5. Parseo HTML + descarte de anuncios + tag ML
    items, anuncios, con_polys = ml._parsear_html_ofertas(HTML_OFERTAS_OK, "Informática")
    check("parsea .poly-card y descarta anuncio /mclics/",
          con_polys and len(items) == 1 and anuncios == 1)
    check("producto trae precio, cuotas, envío gratis y tag ML",
          items[0]["precio"] == 1500.0 and items[0]["precio_anterior"] == 2000.0
          and items[0]["desc_pct"] == 25.0 and items[0]["cuotas"] == 10
          and items[0]["envio_gratis"] is True and ml.ML_TAG in items[0]["url"])

    # 6. Sesión persistente + estado de cookies mockeado
    with tempfile.TemporaryDirectory() as tmpd:
        tmp = Path(tmpd)
        old_prof, old_state, old_cats, old_cook = ml.PW_PROFILE_DIR, ml.PW_STATE_FILE, ml.ML_CATEGORIAS, ml.ML_PORTAL_COOKIE
        ml.PW_PROFILE_DIR = tmp / "perfil"
        ml.PW_STATE_FILE = tmp / "state.json"
        ml.ML_CATEGORIAS = [("Informática", "https://www.mercadolivre.com.br/ofertas?category=MLB1648")]
        ml.ML_PORTAL_COOKIE = "ssid=mock_cookie_ok"
        try:
            class FakeCtx:
                def __init__(self):
                    self.added = []
                    self.pages = [FakePage([(200, "https://www.mercadolivre.com.br/ofertas?category=MLB1648", "Ofertas", HTML_OFERTAS_OK)])]
                    self.closed = False
                def add_cookies(self, c):
                    self.added.extend(c)
                def cookies(self, urls=None):
                    return [{"name": "ssid", "value": "refreshed", "domain": ".mercadolivre.com.br", "path": "/"}]
                def close(self):
                    self.closed = True

            ctx_inst = FakeCtx()

            class FakeChromium:
                def __init__(self):
                    self.user_data_dir = None
                def launch_persistent_context(self, user_data_dir, **kw):
                    self.user_data_dir = user_data_dir
                    return ctx_inst

            class FakePW:
                def __init__(self):
                    self.chromium = FakeChromium()
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            items_pw, estado_pw = ml.cosechar_playwright(headless=True, playwright_factory=FakePW)
            state_saved = json.loads(ml.PW_STATE_FILE.read_text(encoding="utf-8"))
            check("cosechar_playwright devuelve ofertas con sesión persistente",
                  estado_pw == "ok" and len(items_pw) == 1 and items_pw[0]["fuente"] == "ML Ofertas Playwright")
            check("inyecta cookies y persiste estado al cerrar",
                  len(ctx_inst.added) >= 1 and ctx_inst.closed and state_saved["cookies"][0]["value"] == "refreshed")
        finally:
            ml.PW_PROFILE_DIR, ml.PW_STATE_FILE, ml.ML_CATEGORIAS, ml.ML_PORTAL_COOKIE = old_prof, old_state, old_cats, old_cook

    print("-" * 68)
    print(f"  {PRUEBAS - len(FALLOS)}/{PRUEBAS} pruebas OK")
    if FALLOS:
        print(f"  FALLARON: {', '.join(FALLOS)}")
        return 1
    print("  [OK] Todo correcto.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
