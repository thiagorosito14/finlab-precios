# finlab-precios

Precio y TIR de las obligaciones negociables (ONs) durante la rueda de BYMA,
cada 15 minutos, gratis, con GitHub Actions.

**El resultado:** [`precios_tir.json`](precios_tir.json). Se lee desde cualquier página:

    https://raw.githubusercontent.com/thiagorosito14/finlab-precios/main/precios_tir.json

Por cada bono: `ticker`, `precio`, `tir` (efectiva anual, 0.065 = 6,5 %),
`tir_diaria` (la de la última corrida diaria, para comparar), `estado`
(`calculada`, `sin operar hoy`, `poco volumen`, `precio mayor a lo que resta pagar`,
`TIR fuera de rango`) y, arriba, `hora` y `fuente`.

**Filtros (desde el 16/12/2026).** Para no mostrar TIR absurdas:

- Se toma un solo plazo (T+0 o T+1), el de más volumen, en vez de mezclarlos.
- Con menos de 1.000 nominales operados (unos US$ 1.000) no se calcula TIR: es una o
  dos boletas chicas y el precio puede estar 5 puntos corrido. La página deja la diaria.
- Si la TIR da negativa (el precio es mayor que todo lo que resta pagar) o más de 30 %,
  no se publica; el número queda en `tir_descartada` para revisarlo.

## Cómo funciona

1. GitHub corre `precios_tir.py` cada 15 min, de lunes a viernes de 11 a 17
   (`.github/workflows/precios.yml`).
2. El script baja lo operado hoy de BYMA Open Data (si BYMA falla, de data912),
   calcula la TIR de cada bono con su calendario de pagos y guarda el JSON.
3. El workflow hace commit del JSON en este repo.

No necesita claves ni instalar nada: solo Python 3.

## Los insumos (`insumos/`)

- `bonos.csv`: qué bonos, en qué línea (ticker y moneda) y con qué convención de días.
- `flujos.csv`: el calendario de pagos de cada bono (interés y amortización, en % del nominal).

Salen del proyecto fast-finance (términos leídos de documentos públicos de la
CNV). Cuando cambien (bonos nuevos, otro calendario), se reemplazan estos dos archivos.

## Probar a mano

    python precios_tir.py --forzar

O en GitHub: pestaña **Actions** → **precios** → **Run workflow**.

No es una recomendación de inversión.
