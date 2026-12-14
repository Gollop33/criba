#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CRIBA · Parser de precios + freno de precio absurdo (precio_util.py)
====================================================================
Protege el catálogo y las publicaciones contra errores de escala (×100) y
precios imposibles antes de guardar en JSON o publicar en WhatsApp/web.

Incidente raíz (10–14/12/2026):
  - Amazon entregó cards con `<span class="a-price-decimal"></span>` vacío,
    generando textos como `"R$1.89900"` / `"R$2.52966"` / `"R$10.99900"`, y
    parsers que hacían `replace(".", "").replace(",", ".")` borraban el punto
    y producían precios ×100 (R$ 189.900, R$ 252.966, R$ 399.900, R$ 1.099.900).

Regla del freno:
  - Si un precio supera el techo razonable del nicho, NO se publica ni se
    guarda: se descarta y se registra en `logs/precios_bloqueados.jsonl` con
    título, precio crudo y fuente. Nunca se inventa ni se adivina un precio.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).parent
LOG_BLOQUEADOS = BASE / "logs" / "precios_bloqueados.jsonl"

# Techos razonables por nicho (en R$).
# Justificación: el producto legítimo más caro del catálogo actual ronda
# ~R$ 10.999 (portátil gamer / iPhone Pro). Un techo de R$ 15.000 para
# electrónica/iPhone/geral deja ~36% de margen legítimo y bloquea cualquier
# error ×100 desde ~R$ 150 en adelante, además de listings absurdos (ej. R$ 54.999).
# Para perfumes, el techo de R$ 2.500 cubre fragancias importadas de nicho.
PRECIO_TECHO_DEFAULT = float(os.environ.get("PRECIO_TECHO_MAX", "15000"))
PRECIO_MINIMO = float(os.environ.get("PRECIO_MINIMO", "1"))

TECHOS_NICHO = {
    "perfumes": float(os.environ.get("PRECIO_TECHO_PERFUMES", "2500")),
    "electronica": PRECIO_TECHO_DEFAULT,
    "iphone": PRECIO_TECHO_DEFAULT,
    "geral": PRECIO_TECHO_DEFAULT,
}

_NUM = re.compile(r"\d[\d.,\s]*")
_RE_PERFUME = re.compile(
    r"\b(?:perfume|eau de parfum|eau de toilette|parfum|colônia|colonia|"
    r"desodorante colônia|body splash|malbec|lily|essencial|kaiak)\b",
    re.I,
)
_RE_NO_PERFUME = re.compile(
    r"\b(?:suavizante|amaciante|sabão|sabao|detergente|limpador|difusor|"
    r"vela|velas|ração|racao)\b",
    re.I,
)


def detectar_nicho_precio(titulo: str = "", nicho: str | None = None) -> str:
    """Determina el nicho aplicable para elegir el techo de precio."""
    if nicho and nicho in TECHOS_NICHO:
        return nicho
    t = titulo or ""
    if _RE_PERFUME.search(t) and not _RE_NO_PERFUME.search(t):
        return "perfumes"
    return "geral"


def techo_para_nicho(titulo: str = "", nicho: str | None = None) -> tuple[str, float]:
    """Devuelve (nicho_efectivo, techo_en_reais)."""
    n = detectar_nicho_precio(titulo, nicho)
    return n, TECHOS_NICHO.get(n, PRECIO_TECHO_DEFAULT)


def formatear_brl(valor: float) -> str:
    """Formatea un float como moneda brasileña sin espacios: R$2.529,66."""
    entero, dec = f"{float(valor):.2f}".split(".")
    entero_pts = f"{int(entero):,}".replace(",", ".")
    return f"R${entero_pts},{dec}"


def _limpiar_numero(texto) -> str:
    """Extrae el primer grupo numérico (dígitos, puntos y comas)."""
    if texto is None:
        return ""
    if isinstance(texto, (int, float)):
        return str(texto)
    m = _NUM.search(str(texto))
    if not m:
        return ""
    return m.group(0).strip().replace(" ", "").rstrip(".,")


def parsear_precio(texto, centavos: bool = False) -> float | None:
    """
    Convierte un precio de Amazon/ML/Shopee a float en reales (BRL).

    Soporta:
      - Formato brasileño:        "R$ 2.529,66" -> 2529.66, "1.234" -> 1234.0
      - Punto decimal:            "R$2529.66"   -> 2529.66
      - Bug HTML Amazon BR
        (a-price-decimal vacío):  "R$1.89900"   -> 1899.00, "R$10.99900" -> 10999.00
      - Centavos puros (6+ díg.): "252966"      -> 2529.66, "1099900"    -> 10999.00
      - Centavos explícitos:      parsear_precio(99900, centavos=True) -> 999.00
    """
    if texto is None or isinstance(texto, bool):
        return None
    if isinstance(texto, (int, float)):
        val = float(texto)
        if val <= 0:
            return None
        return round(val / 100.0, 2) if centavos else round(val, 2)

    s = _limpiar_numero(texto)
    if not s:
        return None

    tiene_coma = "," in s
    tiene_punto = "." in s

    if tiene_coma and tiene_punto:
        # El último separador define el decimal.
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif tiene_coma:
        partes = s.split(",")
        if len(partes) == 2 and 1 <= len(partes[1]) <= 2:
            s = s.replace(",", ".")
        elif len(partes) == 2 and len(partes[1]) == 5 and partes[0].isdigit():
            # Caso raro "1,89900" -> miles + 2 centavos
            s = f"{partes[0]}{partes[1][:3]}.{partes[1][3:]}"
        else:
            s = s.replace(",", "")
    elif tiene_punto:
        partes = s.split(".")
        if len(partes) == 2:
            entero, frac = partes
            if 1 <= len(frac) <= 2 and len(entero) >= 1:
                s = f"{entero}.{frac}"
            elif len(frac) == 5 and 1 <= len(entero) <= 3:
                # Amazon BR con <span class="a-price-decimal"></span> vacío:
                # "1.89900" -> 1899.00, "10.99900" -> 10999.00, "2.52966" -> 2529.66
                s = f"{entero}{frac[:3]}.{frac[3:]}"
            else:
                s = s.replace(".", "")
        else:
            if 1 <= len(partes[-1]) <= 2:
                s = "".join(partes[:-1]) + "." + partes[-1]
            elif len(partes[-1]) == 5 and all(len(p) == 3 for p in partes[1:-1]):
                s = "".join(partes[:-1]) + partes[-1][:3] + "." + partes[-1][3:]
            else:
                s = s.replace(".", "")
    else:
        # Solo dígitos sin separador: 6+ dígitos (ej. 252966, 399900, 189900, 1099900)
        # representan centavos; si centavos=True también convierte enteros menores.
        if s.isdigit() and (centavos or len(s) >= 6):
            return round(int(s) / 100.0, 2)

    try:
        valor = float(s)
    except (TypeError, ValueError):
        return None
    if valor <= 0:
        return None
    if centavos and not tiene_coma and not tiene_punto:
        valor = valor / 100.0
    return round(valor, 2)


def extraer_precio_elemento(el) -> tuple[float | None, str]:
    """
    Extrae (precio_float, texto_crudo) desde un tag BeautifulSoup de Amazon.
    Prioriza `.a-price-whole` + `.a-price-fraction` para evitar el bug cuando
    `<span class="a-price-decimal"></span>` viene vacío y `a-offscreen`
    concatena reales + centavos sin coma (p.ej. `R$99900` o `R$1.89900`).
    """
    if el is None:
        return None, ""
    raw = el.get_text(" ", strip=True)
    whole_el = el.select_one(".a-price-whole")
    frac_el = el.select_one(".a-price-fraction")
    if whole_el and frac_el:
        w_digits = re.sub(r"\D", "", whole_el.get_text())
        f_digits = re.sub(r"\D", "", frac_el.get_text())
        if w_digits and len(f_digits) == 2:
            try:
                return round(float(f"{w_digits}.{f_digits}"), 2), raw
            except ValueError:
                pass
    off_el = el.select_one(".a-offscreen")
    if off_el:
        off_raw = off_el.get_text(" ", strip=True)
        val = parsear_precio(off_raw)
        if val is not None:
            return val, off_raw
    return parsear_precio(raw), raw


def registrar_precio_bloqueado(
    titulo: str,
    precio_crudo,
    fuente: str,
    motivo: str,
    precio_parseado: float | None = None,
    nicho: str = "geral",
    techo: float = PRECIO_TECHO_DEFAULT,
    log_path: Path | None = None,
) -> None:
    """Registra una oferta bloqueada por precio absurdo en logs/precios_bloqueados.jsonl."""
    destino = log_path or LOG_BLOQUEADOS
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "titulo": str(titulo or "")[:160],
        "precio_crudo": str(precio_crudo),
        "precio_parseado": precio_parseado,
        "fuente": str(fuente or ""),
        "nicho": nicho,
        "techo": techo,
        "motivo": motivo,
    }
    try:
        destino.parent.mkdir(parents=True, exist_ok=True)
        with open(destino, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    print(
        f"  ⛔ [FRENO PRECIO] BLOQUEADO: '{entry['titulo'][:48]}' | "
        f"precio_crudo={entry['precio_crudo']} | fuente={entry['fuente']} | {motivo}"
    )


def freno_precio(
    precio,
    titulo: str = "",
    fuente: str = "",
    precio_crudo=None,
    precio_anterior=None,
    nicho: str | None = None,
    registrar: bool = True,
    log_path: Path | None = None,
) -> dict:
    """
    Valida que un precio esté dentro de los límites razonables del nicho antes
    de guardar o publicar. Nunca modifica/inventa precios: si supera el techo
    o no es interpretable, bloquea la oferta (`ok=False`) y la registra en el log.
    """
    nicho_eff, techo = techo_para_nicho(titulo, nicho)
    raw = precio if precio_crudo is None else precio_crudo
    p = parsear_precio(precio)

    if p is None:
        motivo = "precio ilegible o nulo"
        if registrar:
            registrar_precio_bloqueado(titulo, raw, fuente, motivo, None, nicho_eff, techo, log_path)
        return {"ok": False, "precio": None, "precio_anterior": None,
                "motivo": motivo, "nicho": nicho_eff, "techo": techo}

    if p < PRECIO_MINIMO:
        motivo = f"precio por debajo del mínimo (R$ {p:.2f} < R$ {PRECIO_MINIMO:.2f})"
        if registrar:
            registrar_precio_bloqueado(titulo, raw, fuente, motivo, p, nicho_eff, techo, log_path)
        return {"ok": False, "precio": None, "precio_anterior": None,
                "motivo": motivo, "nicho": nicho_eff, "techo": techo}

    if p > techo:
        motivo = f"supera techo nicho '{nicho_eff}' (R$ {p:,.2f} > R$ {techo:,.2f})"
        if registrar:
            registrar_precio_bloqueado(titulo, raw, fuente, motivo, p, nicho_eff, techo, log_path)
        return {"ok": False, "precio": None, "precio_anterior": None,
                "motivo": motivo, "nicho": nicho_eff, "techo": techo}

    a = parsear_precio(precio_anterior) if precio_anterior is not None else None
    if a is not None and (a <= p or a > techo * 1.5):
        a = None

    return {
        "ok": True,
        "precio": round(p, 2),
        "precio_anterior": round(a, 2) if a is not None else None,
        "motivo": "ok",
        "nicho": nicho_eff,
        "techo": techo,
    }


if __name__ == "__main__":
    casos = [
        ("252966", 2529.66, "R$2.529,66"),
        ("399900", 3999.00, "R$3.999,00"),
        ("189900", 1899.00, "R$1.899,00"),
        ("1099900", 10999.00, "R$10.999,00"),
        ("R$1.89900", 1899.00, "R$1.899,00"),
        ("R$ 2.529,66", 2529.66, "R$2.529,66"),
        ("R$2529.66", 2529.66, "R$2.529,66"),
    ]
    for entrada, esperado_val, esperado_fmt in casos:
        val = parsear_precio(entrada)
        fmt = formatear_brl(val) if val is not None else "None"
        assert val == esperado_val and fmt == esperado_fmt, f"{entrada} -> {val} ({fmt})"
        print(f"  OK {entrada:12s} -> {fmt}")
