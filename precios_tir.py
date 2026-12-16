"""Precio y TIR de las ONs durante la rueda de BYMA. Sin dependencias: solo Python 3.

Lee:
  insumos/bonos.csv   que bonos valuar: ticker, moneda, convencion de dias
                      (y la TIR de la ultima corrida diaria, para comparar)
  insumos/flujos.csv  el calendario de pagos de cada bono (% del nominal)
Escribe:
  precios_tir.json    ticker, precio, TIR, hora y fuente

Precios: BYMA Open Data (un pedido por segundo, con reintentos). Si BYMA falla,
data912. La cuenta es la misma del proyecto fast-finance (etapas/medidas.py):
  - precio = lo operado hoy en la rueda continua, en el plazo (T+0 o T+1) con
    mas volumen, promedio ponderado por volumen (SENEBI solo si la rueda no opero)
  - TIR efectiva anual por biseccion, descontando desde el dia de liquidacion
    con la convencion de dias del bono (30/360, actual/360 o actual/365)

Filtros (2026-12-16), para no publicar TIR absurdas:
  - menos de VOL_MIN nominales operados en ese plazo: no se calcula TIR
    (estado "poco volumen"); la pagina deja la TIR de la diaria
  - TIR negativa (el precio es mayor que todo lo que resta pagar) o mayor a
    TIR_TECHO: no se publica (estado "precio mayor a lo que resta pagar" o
    "TIR fuera de rango"); el valor calculado queda en "tir_descartada"

Uso:  python precios_tir.py            (solo hace algo de 11 a 17:10, lun a vie)
      python precios_tir.py --forzar   (a cualquier hora, para probar)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
import time as _t
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

AQUI = Path(__file__).resolve().parent
BA = timezone(timedelta(hours=-3))
ABRE, CIERRA = time(11, 0), time(17, 10)

BYMA = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free"
PANELES = {  # panel -> ruta (los de ONs del proyecto)
    "ONS": "/negociable-obligations",
    "SENEBI": "/senebi-obligaciones-negociables",
    "VERDE": "/green-bond",
    "SOCIAL": "/social-bond",
    "SUSTENTABLE": "/sustainability-bond",
    "VINCULADO": "/linked-bond",
}
CABECERAS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://open.bymadata.com.ar",
    "Referer": "https://open.bymadata.com.ar/",
    "Options": "renta-fija",
}
RITMO = 1.0              # segundos entre pedidos a BYMA
DATA912 = "https://data912.com/live/arg_corp"
TIR_MIN, TIR_MAX, TIR_ITERS = -0.99, 10.0, 200
PX_MIN, PX_MAX = 20.0, 200.0
# Menos de 1.000 nominales (unos US$ 1.000) es una o dos boletas chicas: el 16/12
# VSCJD opero 1 nominal a 93,87 (TIR 35 %) y CS51D 507 nominales a 105 en T+0.
VOL_MIN = 1000.0
TIR_TECHO = 0.30         # mas de 30 % en una ON en dolares: revisar, no publicar


# --- red -----------------------------------------------------------------------

_ultimo = 0.0


def _pedir(url: str, cuerpo: dict | None = None, cabeceras=None, intentos: int = 4):
    global _ultimo
    for i in range(1, intentos + 1):
        espera = RITMO - (_t.monotonic() - _ultimo)
        if espera > 0:
            _t.sleep(espera)
        _ultimo = _t.monotonic()
        try:
            datos = json.dumps(cuerpo).encode() if cuerpo is not None else None
            req = urllib.request.Request(url, data=datos, headers=cabeceras or {},
                                         method="POST" if datos else "GET")
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # red, 5xx, formato
            if i == intentos:
                raise
            print(f"  intento {i} fallo ({e}); reintento", file=sys.stderr)
            _t.sleep(2.0 ** i)


def panel(ruta: str) -> list[dict]:
    filas, pag = [], 1
    while True:
        cuerpo = {"Content-Type": "application/json", "excludeZeroPxAndQty": False,
                  "T0": True, "T1": True, "T2": True, "page_number": pag, "page_size": 5000}
        r = _pedir(BYMA + ruta, cuerpo, CABECERAS)
        if isinstance(r, list):
            return r
        filas.extend(r.get("data") or [])
        total = int((r.get("content") or {}).get("page_count") or 1)
        if pag >= total or not r.get("data"):
            return filas
        pag += 1


def _n(v) -> float:
    try:
        x = float(v)
        return 0.0 if x != x else x
    except (TypeError, ValueError):
        return 0.0


def precios_byma() -> dict:
    """{(simbolo, moneda): {px, vol, plazo}} — el precio_operado() de la diaria."""
    grupos: dict = {}
    for nombre, ruta in PANELES.items():
        for f in panel(ruta):
            vol, vwap = _n(f.get("volume")), _n(f.get("vwap"))
            if vol <= 0 or vwap <= 0:
                continue
            cierre = _n(f.get("closingPrice"))
            sim = str(f.get("symbol") or "").split(".")[0].strip().upper()
            clave = (sim, str(f.get("denominationCcy") or ""))
            grupos.setdefault(clave, []).append({
                "senebi": nombre == "SENEBI", "vol": vol,
                "px": cierre if cierre > 0 else vwap,
                # el codigo de BYMA es plazo + 1 (1 = contado inmediato, 2 = 24 hs)
                "plazo": max(int(_n(f.get("settlementType"))) - 1, 0)})
    out = {}
    for clave, g0 in grupos.items():
        rueda = [x for x in g0 if not x["senebi"]]
        g = rueda or g0
        # Un solo plazo, el de mas volumen: promediar T+0 con T+1 mezcla dos
        # fechas de liquidacion (CS51D el 16/12: 507 a 105 en T+0 y 218 a 102,95 en T+1).
        por_plazo: dict = {}
        for x in g:
            por_plazo.setdefault(x["plazo"], []).append(x)
        plazo, g = max(por_plazo.items(), key=lambda kv: (sum(x["vol"] for x in kv[1]), kv[0]))
        vol = sum(x["vol"] for x in g)
        out[clave] = {
            "px": sum(x["px"] * x["vol"] for x in g) / vol, "vol": vol,
            "plazo": plazo, "senebi": not rueda}
    return out


def precios_data912() -> dict:
    """Respaldo: ultimo precio por simbolo (no informa plazo: se toma T+1)."""
    out = {}
    for x in _pedir(DATA912, cabeceras={"User-Agent": "finlab-precios"}):
        px, vol = _n(x.get("c")), _n(x.get("v"))
        if px > 0 and vol > 0:
            out[str(x["symbol"]).upper()] = {"px": px, "vol": vol, "plazo": 1}
    return out


# --- la cuenta (copiada de fast-finance/etapas/medidas.py) -----------------------

def _dias_30_360(d1: date, d2: date) -> int:
    dd1, dd2 = d1.day, d2.day
    if dd1 == 31:
        dd1 = 30
    if dd2 == 31 and dd1 == 30:
        dd2 = 30
    return 360 * (d2.year - d1.year) + 30 * (d2.month - d1.month) + (dd2 - dd1)


def anios(desde: date, hasta: date, convencion: str) -> float:
    if convencion == "30/360":
        return _dias_30_360(desde, hasta) / 360.0
    if convencion == "actual/360":
        return (hasta - desde).days / 360.0
    return (hasta - desde).days / 365.0


def fecha_liquidacion(dia: date, plazo: int) -> date:
    f = dia
    for _ in range(max(int(plazo), 0)):
        f += timedelta(days=1)
        while f.weekday() >= 5:
            f += timedelta(days=1)
    return f


def _vp(flujo, r: float, liq: date, conv: str) -> float:
    total = 0.0
    for f, m in flujo:
        d = (1.0 + r) ** anios(liq, f, conv)
        if d == 0.0:
            return float("inf") if m > 0 else float("-inf")
        total += m / d
    return total


def tir(flujo, precio: float, liq: date, conv: str):
    """(TIR efectiva anual, motivo). Iguala el valor presente al precio sucio."""
    if not flujo or all(m == 0 for _, m in flujo):
        return None, "flujo sin montos"
    if not precio or precio <= 0:
        return None, "sin precio"
    f = lambda r: _vp(flujo, r, liq, conv) - precio  # noqa: E731
    a, b = TIR_MIN, TIR_MAX
    fa, fb = f(a), f(b)
    if fa == 0:
        return a, ""
    if fb == 0:
        return b, ""
    if fa * fb > 0:
        return None, "TIR sin solucion"
    for _ in range(TIR_ITERS):
        m = (a + b) / 2.0
        fm = f(m)
        if fm == 0:
            return m, ""
        if fa * fm < 0:
            b = m
        else:
            a, fa = m, fm
    return (a + b) / 2.0, ""


# --- armado -------------------------------------------------------------------

def leer(dir_insumos: Path):
    with open(dir_insumos / "bonos.csv", encoding="utf-8") as fh:
        bonos = list(csv.DictReader(fh))
    flujos: dict = {}
    with open(dir_insumos / "flujos.csv", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            flujos.setdefault(r["isin"], []).append(
                (date.fromisoformat(r["fecha_pago"]),
                 _n(r["interes_pct"]) + _n(r["amortizacion_pct"])))
    return bonos, flujos


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def calcular(bonos, flujos, precios, fuente: str, hoy: date) -> list[dict]:
    filas = []
    for b in bonos:
        sim, mon = b["ticker"], b["moneda"]
        p = precios.get(sim if fuente == "data912" else (sim, mon))
        fila = {"isin": b["isin"], "ticker": sim, "moneda": mon,
                "precio": None, "tir": None,
                "tir_diaria": _num(b.get("tir_diaria")),
                "fecha_diaria": b.get("fecha_diaria") or None,
                "estado": "sin operar hoy"}
        if p:
            liq = fecha_liquidacion(hoy, p["plazo"])
            flujo = sorted((f, m) for f, m in flujos.get(b["isin"], []) if f > liq)
            px = round(p["px"], 4)
            fila.update(precio=px, plazo=f"T+{p['plazo']}", volumen=round(p["vol"], 2))
            if not (PX_MIN <= px <= PX_MAX):
                fila["estado"] = "precio fuera de escala"
            elif p["vol"] < VOL_MIN:
                fila["estado"] = "poco volumen"
            else:
                v, motivo = tir(flujo, px, liq, b["convencion_dias"])
                v = None if v is None else round(v, 6)
                if v is not None and v < 0:
                    fila.update(tir_descartada=v, estado="precio mayor a lo que resta pagar")
                elif v is not None and v > TIR_TECHO:
                    fila.update(tir_descartada=v, estado="TIR fuera de rango")
                else:
                    fila["tir"] = v
                    fila["estado"] = motivo or "calculada"
        filas.append(fila)
    return filas


def escribir(ruta: Path, datos: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=ruta.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(datos, fh, ensure_ascii=False, indent=0)
    os.chmod(tmp, 0o644)
    os.replace(tmp, ruta)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Precio y TIR de ONs durante la rueda")
    ap.add_argument("--insumos", type=Path, default=AQUI / "insumos")
    ap.add_argument("--salida", type=Path, default=AQUI / "precios_tir.json")
    ap.add_argument("--fuente", choices=("auto", "byma", "data912"), default="auto")
    ap.add_argument("--forzar", action="store_true", help="correr fuera de horario")
    a = ap.parse_args(argv)

    ahora = datetime.now(BA)
    if not a.forzar and (ahora.weekday() >= 5 or not ABRE <= ahora.time() <= CIERRA):
        print(f"{ahora:%a %H:%M}: no hay rueda, no hago nada")
        return 0

    bonos, flujos = leer(a.insumos)
    precios, fuente = {}, ""
    if a.fuente in ("auto", "byma"):
        try:
            precios, fuente = precios_byma(), "BYMA"
        except Exception as e:
            print(f"BYMA fallo: {e}", file=sys.stderr)
    if not precios and a.fuente in ("auto", "data912"):
        try:
            precios, fuente = precios_data912(), "data912"
        except Exception as e:
            print(f"data912 fallo: {e}", file=sys.stderr)
    if not precios:
        # Feriado o caida: no se pisa el JSON anterior.
        print("ninguna fuente trajo operaciones: dejo el JSON como estaba")
        return 0

    filas = calcular(bonos, flujos, precios, fuente.lower(), ahora.date())
    con = sum(1 for f in filas if f["tir"] is not None)
    escribir(a.salida, {
        "generado": ahora.isoformat(timespec="seconds"),
        "hora": ahora.strftime("%H:%M"),
        "fuente": fuente,
        "nota": ("precio operado hoy (promedio por volumen); TIR efectiva anual "
                 "con el flujo de pagos del bono. No es una recomendacion de inversion."),
        "bonos": filas,
    })
    print(f"{ahora:%H:%M} {fuente}: {con} de {len(filas)} bonos con TIR")
    return 0


if __name__ == "__main__":
    sys.exit(main())
