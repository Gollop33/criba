#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CRIBA · Agente Mercado Livre (agente_ml.py)
===========================================
Cosecha ofertas tech y de alta demanda en Mercado Libre:
  - Fuente 1: API oficial ML (/sites/MLB/search con o sin ml_api_token)
  - Fuente 2 (respaldo): Scraping directo de ofertas y categorías
  - Categorías: monitores, ssd, ram, placa de video, teclado, mouse, headset,
               notebook, echo dot, freidora, aspirador

REGLA DE ORO:
  - Todo link sale SIEMPRE con tag: #D[A:ja20250119201346]
  - Solo productos con descuento >= 15%
  - Guarda en achados_ml.json (máx 40, expira_em +36h)
"""
import json, os, random, re, time, unicodedata, sys, io
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests
from bs4 import BeautifulSoup

# UTF-8 fix for Windows console
if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

BASE = Path(__file__).parent
OUTPUT_FILE = BASE / "achados_ml.json"
CONFIG_FILE = BASE / "config_afiliados.json"
LOG_DIR = BASE / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / "ejecucion.log"
PW_PROFILE_DIR = Path(os.environ.get("ML_PLAYWRIGHT_DIR", str(BASE / ".ml_playwright_profile")))
PW_STATE_FILE = Path(os.environ.get("ML_PLAYWRIGHT_STATE", str(BASE / ".ml_playwright_state.json")))


def _cargar_env_local():
    """Carga claves faltantes desde .env local sin pisar variables del entorno."""
    env_path = BASE / ".env"
    if not env_path.exists():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k and k not in os.environ and v:
                os.environ[k] = v
    except Exception:
        pass


_cargar_env_local()

ML_TAG = "#D[A:ja20250119201346]"

# Enlaces de ANUNCIO de Mercado Livre: contadores de clic que no llevan al
# producto. Se descartan en el origen (ver comentario en cosechar_scraping).
PATRON_ANUNCIO = re.compile(
    r"(click\d*\.mercadolivre|/mclics/|click\.mercadolivre|/gz/|/jms/)", re.IGNORECASE)
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

# ─── COOKIE DE SESIÓN: imprescindible desde el 2026-10-06 ─────────────────────
# CAUSA RAÍZ del "Scraping ML: 0 ofertas" (el bot pasó de 400 achados/día a 0):
# Mercado Livre dejó de servir la página de ofertas a peticiones anónimas.
# Sin cookie responde 200 pero con una cáscara de 41 KB que solo ejecuta
#   window.location.href = '/gz/account-verification/error'
# y no trae ni un solo producto (poly-card = 0).
#
# Medido el 2026-10-07 desde el PC del usuario:
#   sin cookie -> 41 KB, 0 poly-card, 0 precios
#   con cookie -> 509 KB, 214 poly-card, 121 precios   ✅
#
# La cookie es la misma que ya usa gerador_melila.py (ML_PORTAL_COOKIE). Es la
# sesión del usuario en el portal, así que caduca: si vuelve el 0, hay que
# renovarla (CONFIGURAR_ML.bat / REAUTORIZAR_ML.bat).
ML_PORTAL_COOKIE = os.environ.get("ML_PORTAL_COOKIE", "").strip()
UA_SESION = dict(UA)
if ML_PORTAL_COOKIE:
    UA_SESION["Cookie"] = ML_PORTAL_COOKIE

# ─── Parámetros de cosecha (configurables sin tocar código) ───────────────────
# ML_LIMIT      cuántos resultados pedir por término (la API de ML admite 50)
# ML_DESC_MIN   descuento mínimo para aceptar una oferta
# Con ~96 términos x 50 resultados = ~4800 candidatos, de los que tras el filtro
# de descuento y la deduplicación salen varios cientos de ofertas.
ML_LIMIT = int(os.environ.get("ML_LIMIT", "50"))
ML_DESC_MIN = float(os.environ.get("ML_DESC_MIN", "10"))
# Tope de ofertas guardadas. Antes era 40 FIJO: el scraper cosechaba 565
# ofertas y el sistema entero acababa publicando con 40. Es el cuello de
# botella que impedía llegar a 150 posts/día.
ML_MAX_ACHADOS = int(os.environ.get("ML_MAX_ACHADOS", "400"))

# ─── Categorías de Mercado Livre (LA fuente real de volumen) ──────────────────
# Cada URL de categoría devuelve ~90 ofertas reales. Antes solo había 3 y de ahí
# salían las 40 ofertas de ML de todo el sistema. Los IDs son los estándar de
# ML Brasil; los que no devuelvan nada simplemente se ignoran solos.
ML_CATEGORIAS = [
    ("Informática", "https://www.mercadolivre.com.br/ofertas?category=MLB1648"),
    ("Eletrônicos", "https://www.mercadolivre.com.br/ofertas?category=MLB1000"),
    ("Eletrodomésticos", "https://www.mercadolivre.com.br/ofertas?category=MLB1574"),
    ("Celulares e Telefones", "https://www.mercadolivre.com.br/ofertas?category=MLB1051"),
    ("Esportes e Fitness", "https://www.mercadolivre.com.br/ofertas?category=MLB1276"),
    ("Ferramentas", "https://www.mercadolivre.com.br/ofertas?category=MLB1403"),
    ("Beleza e Cuidado Pessoal", "https://www.mercadolivre.com.br/ofertas?category=MLB1747"),
    ("Acessórios para Veículos", "https://www.mercadolivre.com.br/ofertas?category=MLB1132"),
    ("Animais", "https://www.mercadolivre.com.br/ofertas?category=MLB1071"),
    ("Saúde", "https://www.mercadolivre.com.br/ofertas?category=MLB1955"),
    ("Brinquedos e Hobbies", "https://www.mercadolivre.com.br/ofertas?category=MLB1384"),
    ("Construção", "https://www.mercadolivre.com.br/ofertas?category=MLB1499"),
    # Ofertas generales: la que más rinde porque mezcla categorías.
    ("Ofertas Gerais", "https://www.mercadolivre.com.br/ofertas"),
]
# Medido el 2026-09-25: 15 de 16 categorías devuelven ~30-48 ofertas cada una,
# 656 ofertas en bruto (antes el sistema entero producía 40 de ML).
# Se quitaron: "Bebês" (MLB1459, devolvía 0) y dos IDs que estaban repetidos
# (Casa=Mismas que Eletrodomésticos, Indústria=Igual que Construção).

CATEGORIAS_BUSQUEDA = [
    # ── Tecnología ───────────────────────────────────────────────────────────
    ("Smartphones Samsung", "smartphone samsung"),
    ("iPhone", "iphone"),
    ("Xiaomi", "xiaomi redmi"),
    ("Smart TV", "smart tv 4k"),
    ("Notebooks", "notebook"),
    ("Notebook Gamer", "notebook gamer"),
    ("Tablets", "tablet"),
    ("Caixa de Som Bluetooth", "caixa de som bluetooth"),
    ("Fones Bluetooth", "fone de ouvido bluetooth"),
    ("Ar Condicionado", "ar condicionado inverter"),
    ("Echo Dot Alexa", "echo dot alexa"),
    ("Câmeras de Segurança", "camera de seguranca wifi"),
    ("Projetores", "projetor portatil"),
    # Setup Gamer & Informática
    ("Cadeiras Gamer", "cadeira gamer"),
    ("Cadeiras Escritório", "cadeira escritorio ergonomica"),
    ("Mesas Gamer", "mesa gamer"),
    ("Monitores Gamer", "monitor gamer"),
    ("Monitores 144Hz", "monitor 144hz"),
    ("SSDs NVMe", "ssd nvme"),
    ("HDs Externos", "hd externo"),
    ("Placas de Video", "placa de video"),
    ("Processadores", "processador ryzen"),
    ("Memoria RAM", "memoria ram"),
    ("Placas Mãe", "placa mae"),
    ("Fontes ATX", "fonte atx"),
    ("Gabinetes", "gabinete gamer"),
    ("Water Coolers", "water cooler"),
    ("Teclados Gamer", "teclado gamer"),
    ("Teclados Mecânicos", "teclado mecanico"),
    ("Mouses Gamer", "mouse gamer"),
    ("Mouses Sem Fio", "mouse sem fio"),
    ("Headsets Gamer", "headset gamer"),
    ("Microfones", "microfone condensador"),
    ("Webcams", "webcam full hd"),
    ("Mousepads", "mousepad grande"),
    ("Impressoras", "impressora multifuncional"),
    ("Roteadores", "roteador wifi"),
    ("Pendrives e Cartões", "cartao de memoria 128gb"),
    # Consolas
    ("PlayStation", "playstation 5"),
    ("Xbox", "xbox series"),
    ("Nintendo Switch", "nintendo switch"),
    ("Controles", "controle sem fio"),
    # ── Casa, Limpieza y Cozinha ─────────────────────────────────────────────
    ("Air Fryer", "air fryer fritadeira"),
    ("Fritadeiras Elétricas", "fritadeira eletrica"),
    ("Aspiradores Verticais", "aspirador vertical robo"),
    ("Robô Aspirador", "robo aspirador"),
    ("Liquidificadores", "liquidificador"),
    ("Cafeteiras", "cafeteira expresso"),
    ("Panelas", "jogo de panelas"),
    ("Panelas de Pressão", "panela de pressao"),
    ("Jogos de Pratos", "jogo de pratos"),
    ("Utensílios de Cozinha", "utensilios de cozinha"),
    ("Ventiladores", "ventilador"),
    ("Climatizadores", "climatizador"),
    ("Umidificadores", "umidificador"),
    ("Ferros de Passar", "ferro de passar roupa"),
    ("Máquinas de Lavar", "maquina de lavar"),
    ("Amaciantes", "amaciante"),
    ("Sabão em Pó", "sabao em po"),
    ("Detergentes", "detergente"),
    ("Papel Higiênico", "papel higienico"),
    ("Papel Toalha", "papel toalha"),
    ("Jogos de Cama", "jogo de cama"),
    ("Toalhas de Banho", "jogo de toalhas"),
    ("Travesseiros", "travesseiro"),
    ("Colchões", "colchao"),
    ("Organizadores", "organizador de cozinha"),
    # ── Salud, Belleza y Suplementos ─────────────────────────────────────────
    ("Perfumes Masculinos", "perfume masculino"),
    ("Perfumes Femininos", "perfume feminino"),
    ("Creatina", "creatina"),
    ("Whey Protein", "whey protein"),
    ("Pré-Treino", "pre treino"),
    ("Multivitamínicos", "multivitaminico"),
    ("Colágeno", "colageno"),
    ("Escovas de Dente Elétricas", "escova de dente eletrica"),
    ("Barbeadores", "barbeador eletrico"),
    ("Secadores de Cabelo", "secador de cabelo"),
    ("Pranchas de Cabelo", "prancha de cabelo"),
    # ── Bebé, Pet, Herramientas, Auto, Fitness ───────────────────────────────
    ("Fraldas", "fralda"),
    ("Mamadeiras", "mamadeira"),
    ("Cadeirinhas Bebé", "cadeirinha de bebe"),
    ("Ração para Cães", "racao cachorro"),
    ("Ração para Gatos", "racao gato"),
    ("Comedouros Pet", "comedouro bebedouro pet"),
    ("Furadeiras", "furadeira"),
    ("Parafusadeiras", "parafusadeira"),
    ("Caixas de Ferramentas", "caixa de ferramentas"),
    ("Compressores de Ar", "compressor de ar"),
    ("Lavadoras de Alta Pressão", "lavadora de alta pressao"),
    ("Acessórios Automotivos", "acessorio automotivo carro"),
    ("Halteres", "halter anilha"),
    ("Bicicletas", "bicicleta"),
    ("Tênis Esportivos", "tenis corrida"),
    ("Mochilas", "mochila"),
    ("Relógios Casio", "relogio casio"),
    ("Smartwatches", "smartwatch"),
]


def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [AGENTE-ML] {msg}\n")
    except Exception:
        pass
    print(f"  [Agente ML] {msg}")

def normalizar(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()

def slug_id(nombre):
    s = normalizar(nombre)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return f"ml-{s[:45]}" if s else f"ml-{int(time.time())}"

def aplicar_tag(url):
    if not url:
        return ""
    u = url.split("#")[0]
    return f"{u}{ML_TAG}"

def cargar_token_ml():
    # 1. Variable de entorno (GitHub Secrets: ML_ACCESS_TOKEN). Es la vía real
    #    en el runner: el token OAuth llega por aquí, no por un archivo local
    #    (el runner no tiene config_afiliados.json con el token).
    tok = os.environ.get("ML_ACCESS_TOKEN", "").strip()
    if tok and not tok.startswith("PON_"):
        return tok
    # 2. Archivo de config local (respaldo para desarrollo en el PC).
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            tok = cfg.get("ml_api_token") or cfg.get("mercadolivre", {}).get("api_token")
            if tok and isinstance(tok, str) and not tok.startswith("PON_"):
                return tok.strip()
        except Exception:
            pass
    return None


def _estructura_cookie(cookie_str=None):
    """Estructura de ML_PORTAL_COOKIE para diagnóstico: número de cookies,
    sus nombres y la longitud total. NUNCA registra los valores (son secretos)."""
    c = ML_PORTAL_COOKIE if cookie_str is None else cookie_str
    if not c:
        return "0 cookies, 0 chars (sin cookie)"
    partes = [p.strip() for p in c.split(";") if "=" in p]
    nombres = [p.split("=", 1)[0].strip() for p in partes]
    return f"{len(partes)} cookies, {len(c)} chars | {', '.join(nombres)}"


def parsear_cookies_ml(cookie_str):
    """Convierte el string `k=v; k2=v2` en lista de cookies para Playwright."""
    salida = []
    if not cookie_str:
        return salida
    for parte in cookie_str.split(";"):
        if "=" not in parte:
            continue
        nombre, valor = parte.split("=", 1)
        nombre = nombre.strip()
        valor = valor.strip()
        if not nombre:
            continue
        salida.append({
            "name": nombre,
            "value": valor,
            "domain": ".mercadolivre.com.br",
            "path": "/",
            "secure": True,
        })
    return salida


def _es_bloqueo_ml(url="", titulo="", html=""):
    """Detecta muros de verificación/CAPTCHA de Mercado Livre sin intentar evadirlos."""
    u = (url or "").lower()
    t = (titulo or "").lower()
    if "/captcha/wall" in u or "/gz/account-verification" in u or "web-risk-verification" in u:
        return True
    if "segurança" in t and "mercado livre" in t:
        return True
    if html and ("abuse-captcha" in html or "captcha_site_key" in html):
        return True
    return False

# ─── FUENTE 1: API OFICIAL MERCADO LIBRE ───────────────────────────────────────

def cosechar_api(token=None):
    items = []
    fallos_403 = 0
    log("Consultando API oficial de Mercado Libre...")
    headers = dict(UA)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    # Antes: limit=15 y umbral de descuento 15% -> 20 terminos x 15 = 300
    # candidatos, de los que pasaban ~40. Ahora hay ~96 terminos y pedimos 50
    # por termino (el maximo que permite la API de ML), y el umbral baja a 10%
    # porque un 10% real sigue siendo una oferta digna y el usuario quiere
    # volumen ("caro o barato, solo que ganemos").
    limite = ML_LIMIT
    desc_min = ML_DESC_MIN

    token_renovado = False

    for cat_nombre, query in CATEGORIAS_BUSQUEDA:
        url = (f"https://api.mercadolibre.com/sites/MLB/search?"
               f"q={requests.utils.quote(query)}&limit={limite}")
        try:
            r = requests.get(url, headers=headers, timeout=10)
            if r.status_code == 401 and not token_renovado:
                log("API ML responde 401 (token vencido). Renovando con ML_REFRESH_TOKEN...")
                try:
                    from obtener_token_ml import renovar
                    if renovar() == 0:
                        nuevo = cargar_token_ml()
                        if nuevo:
                            token = nuevo
                            headers["Authorization"] = f"Bearer {token}"
                            token_renovado = True
                            r = requests.get(url, headers=headers, timeout=10)
                            log(f"  Token renovado; reintento de '{cat_nombre}': HTTP {r.status_code}")
                except Exception as e:
                    log(f"  Renovación automática falló: {e}")
            # Desde 2025 la API publica de ML responde 403 sin token de
            # desarrollador. Antes se hacían las ~96 peticiones igual, todas
            # fallando en silencio. Ahora se detecta y se corta: el scraping de
            # /ofertas es el que aporta las ofertas de verdad.
            if r.status_code == 403:
                fallos_403 += 1
                if fallos_403 >= 2:
                    log("API ML responde 403 (necesita token de desarrollador). "
                        "Se omite esta fuente y se usa solo el scraping.")
                    break
                continue
            if r.status_code != 200:
                continue
            data = r.json()
            results = data.get("results", [])
            for res in results:
                p_act = res.get("price")
                p_ant = res.get("original_price")
                if not p_act:
                    continue

                desc_pct = 0
                if p_ant and p_ant > p_act:
                    desc_pct = round((p_ant - p_act) / p_ant * 100, 1)

                if desc_pct < ML_DESC_MIN:
                    continue

                titulo = res.get("title", "")
                permalink = res.get("permalink", "")
                thumb = res.get("thumbnail", "")
                if thumb and thumb.startswith("http://"):
                    thumb = "https://" + thumb[7:]

                # ── Parcelas y envío gratis ───────────────────────────────
                # Van en la MISMA respuesta de la API que ya descargamos, así
                # que no cuesta ni una petición extra. En Brasil son los dos
                # mayores disparadores de conversión después del precio: mucha
                # gente decide por "cuánto me sale al mes" y por el flete.
                inst = res.get("installments") or {}
                cuotas = inst.get("quantity")
                cuota_valor = inst.get("amount")
                sin_interes = (inst.get("rate") == 0) if inst else None
                envio_gratis = bool((res.get("shipping") or {}).get("free_shipping"))

                items.append({
                    "id": slug_id(titulo),
                    "nombre": titulo,
                    "precio": float(p_act),
                    "precio_anterior": float(p_ant),
                    "desc_pct": desc_pct,
                    "imagen": thumb,
                    "url": aplicar_tag(permalink),
                    "loja": "Mercado Livre",
                    "categoria": cat_nombre,
                    "fuente": "ML API Oficial",
                    "cuotas": cuotas,
                    "cuota_valor": cuota_valor,
                    "cuotas_sin_interes": sin_interes,
                    "envio_gratis": envio_gratis,
                    # Señal de ventas: la lee gerar_fila_posts.py (piso VENTAS_MIN)
                    "ventas": res.get("sold_quantity") or 0,
                })
        except Exception as e:
            continue

    log(f"API ML: {len(items)} ofertas obtenidas")
    return items

# ─── FUENTE 2: SCRAPING DE RESPALDO (OFERTAS & CATEGORÍAS) ────────────────────

def _parsear_html_ofertas(html, cat_nombre):
    """Extrae ofertas válidas y promos reales desde HTML de /ofertas de ML."""
    soup = BeautifulSoup(html, "html.parser")
    polys = soup.select(".poly-card")
    if not polys:
        return [], 0, False

    promos_por_producto = _extraer_promos_ml(html)
    items = []
    anuncios_descartados = 0

    for card in polys:
        t_el = card.select_one(".poly-component__title")
        if not t_el:
            continue
        titulo = t_el.get_text(strip=True)

        link_el = card.select_one("a")
        if not link_el or not link_el.get("href"):
            continue
        url_raw = link_el["href"].split("?")[0].split("#")[0]

        if PATRON_ANUNCIO.search(url_raw):
            anuncios_descartados += 1
            continue

        img_el = card.select_one("img")
        imagen = img_el.get("src") or img_el.get("data-src") if img_el else None

        curr_el = card.select_one(".poly-price__current .andes-money-amount__fraction")
        curr_cents = card.select_one(".poly-price__current .andes-money-amount__cents")
        prev_el = card.select_one(".poly-price__label s .andes-money-amount__fraction")
        prev_cents = card.select_one(".poly-price__label s .andes-money-amount__cents")

        if not curr_el or not prev_el:
            continue

        def parse_val(frac, cent):
            try:
                f = frac.get_text(strip=True).replace(".", "")
                c = cent.get_text(strip=True) if cent else "00"
                return float(f"{f}.{c}")
            except Exception:
                return None

        p_act = parse_val(curr_el, curr_cents)
        p_ant = parse_val(prev_el, prev_cents)

        if not p_act or not p_ant or p_ant <= p_act:
            continue

        desc_pct = round((p_ant - p_act) / p_ant * 100, 1)
        if desc_pct < ML_DESC_MIN:
            continue

        txt_card = card.get_text(" ", strip=True).lower()
        cuotas = None
        m_cuotas = re.search(r"(\d{1,2})\s*x\s*(?:de\s*)?r\$", txt_card)
        if m_cuotas:
            try:
                cuotas = int(m_cuotas.group(1))
            except ValueError:
                cuotas = None
        sin_interes = True if "sem juros" in txt_card else None
        envio_gratis = ("frete gr" in txt_card and "tis" in txt_card) or \
                       ("frete grátis" in txt_card) or ("frete gratis" in txt_card)

        pid = None
        m_prod = re.search(r"/p/(MLB\d+)", url_raw)
        if m_prod:
            pid = m_prod.group(1)
        info = promos_por_producto.get(pid, {}) if pid else {}

        cupon_ml = info.get("precio_cupon") if info.get("cupon") else None
        pix_desc = ""
        precio_pix = info.get("precio_pix") if info.get("pix") else None
        pix_pct = info.get("pix_pct")
        if precio_pix and pix_pct and pix_pct >= 1:
            pix_desc = f"{pix_pct:.0f}% OFF"
            try:
                precio_pix = round(float(precio_pix), 2)
            except (TypeError, ValueError):
                precio_pix = None
        else:
            precio_pix = None
            pix_pct = None

        items.append({
            "id": slug_id(titulo),
            "nombre": titulo,
            "precio": p_act,
            "precio_anterior": p_ant,
            "desc_pct": desc_pct,
            "imagen": imagen,
            "url": aplicar_tag(url_raw),
            "loja": "Mercado Livre",
            "categoria": cat_nombre,
            "fuente": "ML Ofertas Web",
            "cuotas": cuotas,
            "cuotas_sin_interes": sin_interes,
            "envio_gratis": envio_gratis,
            "pix": pix_desc,
            "ml_tiene_cupon": bool(info.get("cupon")),
            "ml_precio_cupon": cupon_ml,
            "ml_tiene_pix": bool(info.get("pix")),
            "ml_precio_pix": precio_pix,
            "ml_precio_normal": info.get("precio_normal"),
            "ml_pix_pct": pix_pct,
        })

    return items, anuncios_descartados, True


def _navegar_con_backoff(page, url, cat_nombre, max_intentos=None, base_delay=None, sleep_fn=None):
    """
    Carga una URL en Playwright con reintentos y backoff exponencial ante fallos
    transitorios (timeout, red, HTTP 429/5xx). Se detiene de inmediato ante
    muros CAPTCHA/verificación de cuenta sin intentar evadirlos.

    Devuelve (estado, html):
      estado in {"ok", "bloqueo_captcha", "sin_cards", "error"}
    """
    if max_intentos is None:
        max_intentos = int(os.environ.get("ML_PW_REINTENTOS", "3"))
    if base_delay is None:
        base_delay = float(os.environ.get("ML_PW_BACKOFF_BASE", "2.0"))
    dormir = sleep_fn or time.sleep

    for intento in range(max_intentos):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp is not None else 200
            if status in (429,) or status >= 500:
                raise RuntimeError(f"HTTP {status}")
            try:
                page.wait_for_selector(".poly-card", timeout=7000)
            except Exception:
                pass
            final_url = getattr(page, "url", "") or ""
            titulo = page.title() if callable(getattr(page, "title", None)) else ""
            html = page.content()
            if _es_bloqueo_ml(final_url, titulo, html):
                log(f"    [{cat_nombre}] bloqueo CAPTCHA/verificación en {final_url[:90]}")
                return "bloqueo_captcha", html
            if 'poly-card' not in html:
                return "sin_cards", html
            return "ok", html
        except Exception as e:
            if intento + 1 >= max_intentos:
                log(f"    [{cat_nombre}] falló tras {max_intentos} intentos ({type(e).__name__}: {str(e)[:80]})")
                return "error", ""
            espera = base_delay * (2 ** intento) + random.uniform(0.1, 0.7)
            log(f"    [{cat_nombre}] intento {intento + 1}/{max_intentos} ({type(e).__name__}); reintento en {espera:.1f}s")
            dormir(espera)
    return "error", ""


def _guardar_estado_playwright(ctx):
    """Persiste cookies de sesión en PW_STATE_FILE (sin escribir secretos al log)."""
    try:
        PW_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cookies = ctx.cookies(["https://www.mercadolivre.com.br"])
        PW_STATE_FILE.write_text(
            json.dumps({"cookies": cookies, "actualizado": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def _cargar_cookies_en_contexto(ctx):
    """Inyecta cookies guardadas en PW_STATE_FILE y/o ML_PORTAL_COOKIE."""
    cargadas = []
    if PW_STATE_FILE.exists():
        try:
            data = json.loads(PW_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("cookies"), list):
                cargadas.extend(data["cookies"])
        except Exception:
            pass
    if ML_PORTAL_COOKIE:
        cargadas.extend(parsear_cookies_ml(ML_PORTAL_COOKIE))
    if cargadas:
        try:
            ctx.add_cookies(cargadas)
        except Exception as e:
            log(f"  Aviso al inyectar cookies en Playwright: {type(e).__name__}")
    return len(cargadas)


def cosechar_playwright(headless=None, playwright_factory=None):
    """
    Cosecha ofertas de Mercado Livre con Playwright usando sesión persistente
    (.ml_playwright_profile), manejo de cookies y reintentos con backoff.

    Devuelve (items, estado) donde estado in {"ok", "bloqueo_captcha", "sin_playwright", "sin_sesion"}.
    """
    if os.environ.get("ML_USAR_PLAYWRIGHT", "1").strip().lower() in ("0", "false", "no"):
        return [], "desactivado"

    if playwright_factory is None:
        try:
            from playwright.sync_api import sync_playwright
            playwright_factory = sync_playwright
        except ImportError:
            log("  [Playwright] librería no instalada; se usa respaldo requests.")
            return [], "sin_playwright"

    if headless is None:
        headless = os.environ.get("ML_HEADLESS", "1").strip().lower() not in ("0", "false", "no")

    PW_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    log("Consultando ofertas de Mercado Livre con Playwright (sesión persistente)...")
    log(f"  [COOKIE-ESTRUCTURA] {_estructura_cookie()}")

    items = []
    anuncios_descartados = 0
    sin_sesion = 0
    bloqueado_captcha = False

    with playwright_factory() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PW_PROFILE_DIR),
            headless=headless,
            locale="pt-BR",
            user_agent=UA["User-Agent"],
            viewport={"width": 1366, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            n_cookies = _cargar_cookies_en_contexto(ctx)
            log(f"  [Playwright] perfil={PW_PROFILE_DIR.name} | cookies inyectadas={n_cookies} | headless={headless}")
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            for cat_nombre, url in ML_CATEGORIAS:
                estado, html = _navegar_con_backoff(page, url, cat_nombre)
                if estado == "bloqueo_captcha":
                    bloqueado_captcha = True
                    break
                if estado != "ok":
                    sin_sesion += 1
                    continue
                nuevos, anu, con_polys = _parsear_html_ofertas(html, cat_nombre)
                anuncios_descartados += anu
                if not con_polys:
                    sin_sesion += 1
                    continue
                for it in nuevos:
                    it["fuente"] = "ML Ofertas Playwright"
                items.extend(nuevos)
                time.sleep(random.uniform(0.8, 1.8))

            if items or not bloqueado_captcha:
                _guardar_estado_playwright(ctx)
        finally:
            ctx.close()

    if bloqueado_captcha:
        log("  [BLOQUEO ML] Mercado Livre devolvió muro de verificación/CAPTCHA (/captcha/wall o /account-verification). "
            "Ejecuta 'python agente_ml.py --login' en un navegador visible o renueva ML_PORTAL_COOKIE.")
        return [], "bloqueo_captcha"

    log(f"Playwright ML: {len(items)} ofertas obtenidas"
        + (f" | {sin_sesion} categoría(s) sin tarjetas" if sin_sesion else "")
        + (f" | {anuncios_descartados} enlaces de ANUNCIO descartados" if anuncios_descartados else ""))
    return items, ("ok" if items else "sin_sesion")


def iniciar_sesion_ml():
    """Abre Chromium visible con perfil persistente para iniciar sesión/verificar en ML."""
    from playwright.sync_api import sync_playwright
    PW_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PW_PROFILE_DIR),
            headless=False,
            locale="pt-BR",
            user_agent=UA["User-Agent"],
            viewport={"width": 1366, "height": 900},
        )
        _cargar_cookies_en_contexto(ctx)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.mercadolivre.com.br/ofertas?category=MLB1648", wait_until="domcontentloaded")
        print("\nInicia sesión / completa la verificación en la ventana abierta y pulsa ENTER aquí...")
        input()
        _guardar_estado_playwright(ctx)
        ctx.close()
    print(f"Sesión guardada en {PW_PROFILE_DIR} y {PW_STATE_FILE}.")


def cosechar_scraping():
    items = []
    sin_sesion = 0
    anuncios_descartados = 0
    log("Consultando scraping de ofertas en Mercado Livre..."
        + ("" if ML_PORTAL_COOKIE else " [AVISO: sin cookie de sesión]"))
    log(f"  [COOKIE-ESTRUCTURA] {_estructura_cookie()}")

    scrape_targets = list(ML_CATEGORIAS)
    if os.environ.get("ML_USAR_BUSQUEDA", "").strip().lower() in ("1", "true", "si", "sí"):
        for cat_nombre, query in CATEGORIAS_BUSQUEDA:
            scrape_targets.append(
                (cat_nombre,
                 f"https://www.mercadolivre.com.br/ofertas?q={requests.utils.quote(query)}")
            )

    for cat_nombre, url in scrape_targets:
        try:
            time.sleep(1.5)
            r = requests.get(url, headers=UA_SESION, timeout=20)
            if r.status_code != 200:
                log(f"    [{cat_nombre}] HTTP {r.status_code}: se salta")
                continue
            if _es_bloqueo_ml(r.url, html=r.text):
                sin_sesion += 1
                continue
            nuevos, anu, con_polys = _parsear_html_ofertas(r.text, cat_nombre)
            anuncios_descartados += anu
            if not con_polys:
                sin_sesion += 1
                continue
            items.extend(nuevos)
        except Exception:
            continue

    if not items:
        if not ML_PORTAL_COOKIE:
            log("  [DIAGNÓSTICO] ML_PORTAL_COOKIE no está configurada. Sin esa cookie "
                "Mercado Livre devuelve una página vacía (la API oficial ML_ACCESS_TOKEN "
                "es el respaldo).")
        elif sin_sesion:
            log(f"  [DIAGNÓSTICO] {sin_sesion} categoría(s) devolvieron la cáscara anti-bot. "
                "La API oficial (ML_ACCESS_TOKEN) es el respaldo. Si tampoco cubre, renueva "
                "ML_PORTAL_COOKIE: exporta las cookies del navegador, actualízala en .env y "
                "súbela con 'python subir_secrets.py' (GH_PAT).")
        else:
            log("  [DIAGNÓSTICO] ML respondió páginas con contenido pero 0 ofertas "
                "pasaron el filtro: revisa ML_DESC_MIN o los selectores .poly-card.")

    log(f"Scraping ML: {len(items)} ofertas obtenidas"
        + (f" | {sin_sesion} categoría(s) sin sesión" if sin_sesion else "")
        + (f" | {anuncios_descartados} enlaces de ANUNCIO descartados" if anuncios_descartados else ""))
    return items

# ─── PROMOCIONES REALES POR PRODUCTO ─────────────────────────────────────────

def _extraer_promos_ml(html):
    """
    Saca, POR PRODUCTO, los TRES precios que Mercado Livre publica.

    DESCUBRIMIENTO (a partir de una captura del usuario de la ficha de una TV):
    la ficha de un producto muestra tres precios distintos:

        R$ 1.859,98  em 10x        <- precio normal
        R$ 1.673,98  no Pix        <- precio con descuento Pix
        R$ 1.628,98  com Cupom     <- precio con cupón aplicado

    Y los tres están también en el JSON de la tarjeta:

        "installments":{...,"values":[{"key":"price_total",
                                      "price":{"value":1859.98}}]}   <- NORMAL
        "tracks":{"price":{"promotions":[{"campaigns":[{"type":"PIX"}],...}],
                           "price":1673.98}}                          <- CON PIX
        "promotions":[{"type":"coupon",
                       "values":[{"price":{"value":1628.98}}]}]       <- CUPÓN

    Por qué importa: el descuento Pix se buscaba en el TEXTO de la tarjeta, que
    solo dice "no Pix" sin porcentaje, así que nunca se encontraba y el bot
    acabó inventándolo. En realidad el porcentaje sale de comparar los dos
    precios. Medido sobre una página: 25 productos con campaña Pix y
    EXACTAMENTE 25 con tracks.price < price_total. La correlación es perfecta,
    así que la diferencia ES el descuento Pix (5%, 7%, 8%, 10%, 18%, 20%).

    Devuelve {producto_id: {cupon, precio_cupon, pix, precio_pix,
                            precio_normal, pix_pct}}
    """
    salida = {}
    marcas = [m.start() for m in re.finditer(
        r'"metadata"\s*:\s*\{\s*"id"\s*:\s*"(MLB\d+)"', html)]
    if not marcas:
        return salida
    marcas.append(len(html))
    for i in range(len(marcas) - 1):
        trozo = html[marcas[i]:marcas[i + 1]]
        m_prod = re.search(r'"product_id"\s*:\s*"(MLB\d+)"', trozo)
        if not m_prod:
            continue
        pid = m_prod.group(1)
        info = {"cupon": False, "precio_cupon": None, "pix": False,
                "precio_pix": None, "precio_normal": None, "pix_pct": None}

        # ── CUPÓN ───────────────────────────────────────────────────────────
        m_cup = re.search(r'"type"\s*:\s*"coupon"', trozo)
        if m_cup:
            info["cupon"] = True
            cola = trozo[m_cup.start():m_cup.start() + 400]
            mp = re.search(r'"price"\s*:\s*\{\s*"value"\s*:\s*([\d.]+)', cola)
            if mp:
                info["precio_cupon"] = mp.group(1)

        # ── PRECIO NORMAL (el del plan de cuotas) ───────────────────────────
        m_tot = re.search(r'"price_total"\s*,\s*"type"\s*:\s*"price"\s*,\s*'
                          r'"price"\s*:\s*\{\s*"value"\s*:\s*([\d.]+)', trozo)
        if m_tot:
            info["precio_normal"] = m_tot.group(1)

        # ── PRECIO CON PIX (y el % que resulta de compararlo) ───────────────
        m_pix = re.search(r'"type"\s*:\s*"PIX"', trozo)
        if m_pix:
            info["pix"] = True
            cola = trozo[m_pix.start():m_pix.start() + 260]
            mp = re.search(r'"price"\s*:\s*([\d.]+)', cola)
            if mp:
                info["precio_pix"] = mp.group(1)
                if info["precio_normal"]:
                    try:
                        pn = float(info["precio_normal"])
                        pp = float(mp.group(1))
                        if 0 < pp < pn:
                            info["pix_pct"] = round((1 - pp / pn) * 100, 1)
                    except (TypeError, ValueError):
                        pass

        previo = salida.get(pid)
        if not previo or (info["cupon"] and not previo["cupon"]) or \
                (info["pix"] and not previo["pix"]):
            salida[pid] = info
    return salida


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    if "--login" in sys.argv:
        iniciar_sesion_ml()
        return

    print("=" * 60)
    print("  CRIBA · AGENTE MERCADO LIVRE")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Tag obligatorio: {ML_TAG}")
    print("=" * 60)

    token = cargar_token_ml()
    items_api = []
    if token:
        items_api = cosechar_api(token)

    items_pw, estado_pw = cosechar_playwright()
    items_scrape = items_pw
    if estado_pw in ("sin_playwright", "desactivado") or (
        not items_pw and estado_pw not in ("bloqueo_captcha",)
    ):
        items_scrape = cosechar_scraping()
    todos = items_api + items_scrape

    ahora_dt = datetime.now(timezone.utc)
    ahora_iso = ahora_dt.isoformat(timespec="seconds")
    expira_iso = (ahora_dt + timedelta(hours=36)).isoformat(timespec="seconds")

    # Deduplicar y ordenar
    try:
        from precio_util import freno_precio
    except ImportError:
        freno_precio = None

    vistos = set()
    filtrados = []
    for it in todos:
        it["encontrado_em"] = agora_iso = ahora_iso
        it["expira_em"] = expira_iso
        # Garantía estricta de tag
        if ML_TAG not in it["url"]:
            it["url"] = aplicar_tag(it["url"])

        if freno_precio:
            chk = freno_precio(
                it.get("precio"),
                titulo=it.get("nombre", ""),
                fuente=it.get("fuente") or "Mercado Livre",
                precio_crudo=it.get("precio"),
                precio_anterior=it.get("precio_anterior"),
            )
            if not chk["ok"]:
                continue
            it["precio"] = chk["precio"]
            it["precio_anterior"] = chk["precio_anterior"]

        clave = normalizar(it["nombre"])[:32]
        # El umbral estaba FIJO en 15% aquí aunque la cosecha ya usaba
        # ML_DESC_MIN (10%). Y el tope de 40 era el verdadero cuello de botella:
        # el scraper cosechaba 565 ofertas y guardaba 40.
        if clave and clave not in vistos and it["desc_pct"] >= ML_DESC_MIN:
            vistos.add(clave)
            filtrados.append(it)

    filtrados.sort(key=lambda x: x["desc_pct"], reverse=True)
    seleccionados = filtrados[:ML_MAX_ACHADOS]

    resultado = {
        "actualizado": ahora_iso,
        "total": len(seleccionados),
        "tienda": "Mercado Livre",
        "tag": ML_TAG,
        "achados": seleccionados
    }

    OUTPUT_FILE.write_text(json.dumps(resultado, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Guardados {len(seleccionados)} achados en {OUTPUT_FILE.name}")
    print(f"\n[OK] Agente ML finalizado: {len(seleccionados)} ofertas guardadas en {OUTPUT_FILE.name}")

if __name__ == "__main__":
    main()
