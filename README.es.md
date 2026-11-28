# funding-arb-screener

**Tasas de financiación de futuros perpetuos de cinco exchanges en una sola
llamada — con el diferencial delta-neutral, el rendimiento anualizado y el
tiempo de equilibrio ya calculados.**

La financiación (funding) es el único pago de las criptomonedas que se repite
cada pocas horas y es fácil de perder de vista. Un par que paga 0,01 % cada
ocho horas no paga "0,01 %": paga 10,95 % al año. Y ese mismo par en otra
plataforma puede pagar 0,008 %, lo que constituye un diferencial real y
neutral al mercado que se puede mantener con dos posiciones opuestas y sin
riesgo direccional. Encontrarlo a mano significa cinco pestañas, cinco formas
de escribir el símbolo y una calculadora.

Este servidor lo hace en una petición. Pide `BTC/USDT` y recibirás cada
plataforma que lo cotiza, su tasa actual, el intervalo al que se aplica, su
equivalente anualizado, el precio de marca y el volumen de 24 horas — además de
en qué plataforma conviene vender y en cuál comprar, cuánto vale ese par de
piernas al año y cuántos periodos de financiación hacen falta solo para pagar
las comisiones.

```text
get_funding_rates("BTC/USDT")            → 5 exchanges + el mejor diferencial
scan_funding_opportunities()             → el mercado completo, ordenado
get_funding_history("BTC/USDT","bybit")  → ¿es normal, o es un apretón?
list_venues()                            → qué exchanges están respondiendo
```

- Funciona **sin clave de API**: todos los endpoints usados son públicos.
- **Una herramienta, cinco exchanges.** El exchange es un parámetro, nunca otro
  repositorio.
- **Falla con suavidad.** Un exchange caído devuelve un fallo con nombre junto a
  los datos de los que sí responden. Nunca obtienes un resultado vacío porque
  una plataforma tuvo un mal minuto.
- **Documentado en inglés, español y ruso**, incluidas las descripciones que lee
  el modelo. Se elige con `MCP_LOCALE`.

[English](README.md) · [Русский](README.ru.md)

---

## Por qué un diferencial y no solo una tasa

Una tasa de financiación por sí sola dice qué está haciendo la multitud. El
diferencial entre dos plataformas dice qué puedes *hacer*:

1. Vende el perpetuo en la plataforma con la tasa **más alta**.
2. Compra el mismo perpetuo en la plataforma con la tasa **más baja**.
3. Ambas piernas son el mismo activo, así que el movimiento del precio se
   cancela. En cada liquidación cobras en la pierna corta y pagas en la larga;
   la diferencia es tuya.

Dos números deciden si vale la pena, y este servidor devuelve ambos para cada
símbolo:

| Campo | Significado |
| --- | --- |
| `spread_annualized_pct` | El rendimiento neto si las tasas actuales se mantuvieran un año, en porcentaje. |
| `breakeven_periods` | Cuántos periodos de ventaja hacen falta para cubrir las comisiones de ida y vuelta. |
| `breakeven_days` | Lo mismo en días, usando los intervalos de ambas piernas. |
| `price_gap_bps` | Cuánto más alto es el precio de marca de la pierna corta, en puntos básicos. Positivo es bueno: vendes más caro y compras más barato. |

El punto de equilibrio asume **cuatro toques de comisión** — dos piernas,
abiertas y cerradas — a `4 × fee_bps`. El valor por defecto `fee_bps=5.5`
corresponde a una comisión de taker en cada lado; pasa la tuya.

---

## Instalación

```bash
pip install mcp-funding-arb-screener
```

O desde este repositorio:

```bash
git clone https://github.com/tordagaz-ops/funding-arb-screener
cd funding-arb-screener
python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # macOS / Linux
pip install -e ".[dev]"
```

Requiere Python 3.10+ e instala `mcp` y `httpx`. Nada más.

## Ejecución

```bash
python -m mcp_funding_arb                      # stdio, para un cliente de escritorio
MCP_TRANSPORT=http python -m mcp_funding_arb   # http en el puerto 8000
MCP_TRANSPORT=sse python -m mcp_funding_arb    # sse en el puerto 8000
```

Una configuración de cliente se ve así:

```json
{
  "mcpServers": {
    "funding-arb-screener": {
      "command": "python",
      "args": ["-m", "mcp_funding_arb"],
      "env": { "MCP_LOCALE": "es" }
    }
  }
}
```

---

## Desplegar en Render (gratis)

El repositorio incluye un Blueprint `render.yaml`, así que el servidor funciona en
una URL HTTPS pública sin clave de API, sin tarjeta y sin Docker.

1. Abre el panel de Render y pulsa **New -> Blueprint**
   (<https://dashboard.render.com/blueprints>).
2. Conecta GitHub y da a Render acceso a este repositorio.
3. Selecciona el repositorio y pulsa **Apply**. Render lee `render.yaml`:
   compila con `pip install .`, arranca con `python -m mcp_funding_arb` y comprueba
   `/health`.
4. Cuando termine la primera compilación (2-4 minutos), abre la URL que muestra
   Render: `https://funding-arb-screener.onrender.com`.

Esa página es la vista humana del servidor: enumera todas las herramientas. El
punto de entrada MCP es `https://funding-arb-screener.onrender.com/mcp` (Streamable HTTP), y una
entrada de cliente queda así:

```json
{"mcpServers": {"funding-arb-screener": {"url": "https://funding-arb-screener.onrender.com/mcp"}}}
```

`curl https://funding-arb-screener.onrender.com/health` responde con el número de herramientas, la
forma más rápida de comprobar que el despliegue está vivo.

Notas del plan gratuito: la instancia se duerme tras 15 minutos sin tráfico, así que
la siguiente petición tarda unos 50 segundos; 512 MB son suficientes. Si cambias el
nombre del servicio o añades un dominio, actualiza también `MCP_PUBLIC_HOST` en
`render.yaml`, o la comprobación de Host responderá `421`.

## Las cuatro herramientas

### `get_funding_rates`

Un símbolo, todas las plataformas que lo listan.

| Parámetro | Tipo | Por defecto | Notas |
| --- | --- | --- | --- |
| `symbol` | string | — | `BTC/USDT`, `BTCUSDT` y `btc-usdt` funcionan. |
| `venues` | lista o string | las cinco | `["bybit","okx"]` o `"bybit, okx"`. |
| `fee_bps` | número | `5.5` | Comisión de taker por pierna para el equilibrio. |

```json
{
  "symbol": "BTC/USDT",
  "venue_count": 5,
  "spread": { "short_venue": "okx", "long_venue": "gate", "spread_annualized_pct": 4.37,
              "breakeven_days": 18.4, "price_gap_bps": 0.67 },
  "venues": [
    { "venue": "okx", "funding_rate": 8.74e-05, "funding_interval_hours": 8.0,
      "annualized_pct": 9.57, "mark_price": 60816.9, "turnover_24h": 9.32e9 }
  ],
  "failed_venues": {}
}
```

Medido una tarde de septiembre, cinco plataformas respondieron `BTC/USDT` en
**1,4 segundos**: Bybit 7,42 % anual, Binance 8,73 %, OKX 9,57 %, Bitget 5,80 %,
Gate 5,20 %, para un diferencial de 4,37 % con 0,67 pb de brecha de precio y un
punto de equilibrio de 18 días.

### `scan_funding_opportunities`

El mercado completo, o una lista corta que tú nombres.

| Parámetro | Tipo | Por defecto | Notas |
| --- | --- | --- | --- |
| `symbols` | lista o string | — | Reduce el escaneo a estos pares. |
| `venues` | lista o string | las cinco | Limita la flota. |
| `min_annualized_pct` | número | `5.0` | Descarta filas por debajo de este rendimiento. |
| `min_turnover_24h` | número | `1000000` | Descarta pares ilíquidos. |
| `limit` | entero | `10` | Filas devueltas, 1–50. |
| `shortlist` | entero | `40` | Símbolos conservados tras ordenar por volumen, 2–200. |
| `sort` | string | `annualized` | `annualized`, `spread` o `turnover`. |

Medido: **1 233 símbolos en 2,5 segundos**. El escaneo ordena el libro completo
de cada plataforma por volumen de 24 horas, conserva los primeros `shortlist` y
luego pide la financiación solo de esos símbolos en las plataformas que los
listan: dos fases, sin abrir peticiones al vacío.

### `get_funding_history`

¿Esa tasa era real, o una hora de aglomeración?

| Parámetro | Tipo | Por defecto | Notas |
| --- | --- | --- | --- |
| `symbol` | string | — | |
| `venue` | string | `bybit` | Una plataforma: el historial es por exchange. |
| `points` | entero | `20` | 1–200 liquidaciones. |

Devuelve las muestras más `mean_rate`, `median_rate`, `stdev_rate`,
`positive_share`, `annualized_mean_pct` y `cumulative_pct`: lo que habrías
pagado o cobrado en la ventana y cuán fiable es el signo. Medido en una ventana
de 30 puntos de Bybit: media 2,28e-05 por 8 h (2,50 % anual), positiva el 73,3 %
de las veces.

### `list_venues`

Qué exchanges responden ahora mismo. `probe=false` devuelve la lista
configurada sin tocar la red — útil como chequeo de salud para tu propio
monitoreo. `probe=true` (por defecto) pide `BTC/USDT` a cada plataforma e
informa latencia y código de error por exchange.

---

## Modelo de fallos

Todas las herramientas devuelven un diccionario. Nada lanza excepciones al
llamador, y una respuesta parcial es preferible a ninguna:

```json
{
  "error": "no_data",
  "message": "Ningún exchange devolvió una cotización para FOO/USDT.",
  "failed_venues": { "bybit": "unknown_symbol", "okx": "timeout" }
}
```

| Código | Significado |
| --- | --- |
| `empty_symbol` | El símbolo llegó vacío. |
| `invalid_symbol` | No es un par reconocible. |
| `unknown_symbol` | Es un par válido, pero ninguna plataforma lo lista. |
| `unknown_venue` | Pediste un exchange que este servidor no cubre. |
| `too_few_venues` | Menos de dos plataformas: no hay diferencial que calcular. |
| `invalid_limit`, `invalid_number`, `invalid_sort` | Argumento incorrecto, con nombre. |
| `timeout`, `network_error` | Una plataforma no respondió en 3,5 s. |
| `upstream_rejected`, `bad_payload` | La plataforma respondió con un error o con basura. |

Los tiempos de espera son por plataforma y por intento: 3,5 s, dos intentos, con
una caché de cotizaciones de 1–5 s delante. Una llamada tiene así un techo de
unos 6 s incluso con todo en llamas, y los resultados parciales llegan dentro de
ese margen.

## Exchanges

| Plataforma | Forma del símbolo | Endpoint de financiación | Origen del intervalo |
| --- | --- | --- | --- |
| Bybit | `BTCUSDT` | `/v5/market/funding/history` | `instruments-info.fundingInterval` (minutos) |
| Binance | `BTCUSDT` | `/fapi/v1/fundingRate` | 8 h, o `fundingInfo` si se publica |
| OKX | `BTC-USDT-SWAP` | `/api/v5/public/funding-rate-history` | derivado de dos liquidaciones |
| Bitget | `BTCUSDT` | `/api/v2/mix/market/history-fund-rate` | 8 h por defecto |
| Gate.io | `BTC_USDT` | `/api/v4/futures/usdt/funding_rate` | 8 h |

Cada adaptador habla el dialecto de su plataforma: Bybit informa errores dentro
de un cuerpo HTTP 200, los números llegan como texto en casi todas partes,
Binance devuelve un objeto suelto en lugar de una lista de un elemento, y el
endpoint de cotizaciones de todo el mercado de Gate no responde nunca — por eso
Gate se consulta contrato por contrato, de cuatro en cuatro, y por eso un
escaneo de mercado le da una lista corta y no el universo entero.

### Sobre esa fila del 7 788 %

Algunas plataformas liquidan cada hora y otras cada ocho horas. Anualizar cada
pierna con su propio reloj es la forma correcta de comparar *quién paga qué al
año*, pero implica que un apretón de 1 hora en una plataforma contra una tasa de
8 horas en otra pueda producir una cifra anualizada de cinco dígitos que nadie
cobrará jamás. Lee la fila, no el ranking: `short_interval_hours` y
`long_interval_hours` siempre se devuelven, `breakeven_days` dice con qué
rapidez la ventaja se convierte en dinero, y `min_turnover_24h` mantiene fuera
los pares finos. Además, la tasa de financiación es el número más volátil de un
perpetuo; la cifra anualizada es una foto, no una promesa.

## Localización

`MCP_LOCALE` elige el idioma de los títulos, las descripciones, la documentación
de parámetros y todos los mensajes de error:

```bash
MCP_LOCALE=en python -m mcp_funding_arb
MCP_LOCALE=ru python -m mcp_funding_arb
```

`es` es el idioma de este documento; `en` es el valor por defecto y también
aquello a lo que se recurre ante un valor desconocido. Los símbolos, los nombres
de las plataformas y los campos numéricos nunca se traducen, así que un cliente
puede cambiar de idioma a mitad de conversación sin tocar su analizador.

## Pruebas

```bash
pytest                  # todo: 184 pruebas
pytest -m "not live"    # solo sin red: unidad + protocolo
pytest -m live          # solo las que hablan con exchanges reales
```

La suite tiene cinco capas, cada una con su cometido:

- **Unidad** — aritmética de financiación, el formato de cada plataforma y la
  fontanería de las dos fases del escaneo, todo con `httpx.MockTransport`. Sin
  red, sin esperas.
- **Nivel de herramienta** — las cuatro herramientas conducidas por una sesión
  MCP real, así se verifican el esquema, las anotaciones y el JSON en el cable,
  no solo el código Python.
- **Extremo a extremo** — el servidor arrancado como subproceso y consultado con
  JSON-RPC crudo por stdio, tal como lo hace un cliente real.
- **En vivo** — las cinco plataformas, marcadas para que un portátil sin
  conexión las omita en lugar de fallar.
- **Alojamiento** — `tests/test_hosting.py` cubre el puerto que asigna la plataforma, `/health`, la página de inicio y MCP por HTTP.

## Gratis, y se agradecen las donaciones

Este servidor es gratuito: todas las herramientas se pueden llamar sin pago, sin
registro y sin clave de API. Si te ahorra tiempo o dinero, puedes enviar una
donación -- llega directamente al desarrollador, sin plataforma de por medio.

| Red | Activo | Dirección |
| --- | --- | --- |
| Base | USDC / ETH | `0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637` |
| Ethereum | ETH | `0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637` |

Nada en el código depende de las donaciones: sin telemetría, sin comprobación de
licencia, sin demo que caduque. Todo el código está bajo licencia MIT.

## Licencia

MIT. Ver [LICENSE](LICENSE).
