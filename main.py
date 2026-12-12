from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import threading
import time

from bs4 import BeautifulSoup
from flask import Flask, jsonify, request
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# --- CONFIGURACIÓN DE CACHÉ Y TIMEOUTS ---
CACHE_TTL_SECONDS = 180          # Refrescar cada 3 minutos
BACKGROUND_INTERVAL_SECONDS = 180
BCV_TIMEOUT = 5                  # Antes 10s (causaba 10s de espera cuando BCV no respondía)
API_TIMEOUT = 4

_session = requests.Session()
_session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
})

_cache_lock = threading.Lock()
_refresh_lock = threading.Lock()
_cache_data = None
_cache_timestamp = 0.0
_is_refreshing = False
_background_started = False


# --- FUNCIÓN 1: BINANCE (P2P / PARALELO) ---
def consultar_binance(tipo_orden: str) -> float:
    try:
        url = "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
        payload = {
            "asset": "USDT",
            "fiat": "VES",
            "merchantCheck": False,
            "page": 1,
            "publisherType": None,
            "rows": 20,  # 20 anuncios representativos es mucho más rápido que 100
            "tradeType": tipo_orden,
            "transAmount": "500",
        }
        response = _session.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=API_TIMEOUT,
        )
        response.raise_for_status()
        anuncios = response.json().get("data") or []
        if not anuncios:
            return 0.0

        precios = [float(a["adv"]["price"]) for a in anuncios if a.get("adv", {}).get("price")]
        return sum(precios) / len(precios) if precios else 0.0
    except Exception as e:
        logger.warning("Error consultando Binance (%s): %s", tipo_orden, e)
        return 0.0


# --- FUNCIÓN 2: SCRAPING BCV (DÓLAR Y EURO JUNTOS) ---
def obtener_tasas_bcv() -> dict:
    resultados = {"dolar": 0.0, "euro": 0.0}
    try:
        response = _session.get("https://www.bcv.org.ve", verify=False, timeout=BCV_TIMEOUT)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")

        div_dolar = soup.find("div", {"id": "dolar"})
        if div_dolar and div_dolar.find("strong"):
            texto = div_dolar.find("strong").text.strip()
            resultados["dolar"] = float(texto.replace(",", "."))

        div_euro = soup.find("div", {"id": "euro"})
        if div_euro and div_euro.find("strong"):
            texto = div_euro.find("strong").text.strip()
            resultados["euro"] = float(texto.replace(",", "."))
    except Exception as e:
        logger.warning("Error raspando BCV: %s", e)
    return resultados


def obtener_dolarapi(tipo: str) -> float:
    try:
        resp = _session.get(f"https://ve.dolarapi.com/v1/dolares/{tipo}", timeout=API_TIMEOUT)
        resp.raise_for_status()
        return float(resp.json().get("promedio", 0.0))
    except Exception as e:
        logger.warning("Error consultando DolarApi (%s): %s", tipo, e)
        return 0.0


def obtener_factor_eur_usd() -> float:
    try:
        resp = _session.get("https://open.er-api.com/v6/latest/EUR", timeout=API_TIMEOUT)
        resp.raise_for_status()
        return float(resp.json()["rates"]["USD"])
    except Exception as e:
        logger.warning("Error consultando factor EUR/USD: %s", e)
        return 0.0


def calcular_tasas_en_vivo(previo: dict | None = None) -> dict:
    """Consulta todas las fuentes en paralelo con timeouts cortos y conserva valores previos ante fallos."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_bcv = pool.submit(obtener_tasas_bcv)
        f_buy = pool.submit(consultar_binance, "BUY")
        f_sell = pool.submit(consultar_binance, "SELL")
        f_oficial_api = pool.submit(obtener_dolarapi, "oficial")

        tasas_bcv = f_bcv.result()
        promedio_buy = f_buy.result()
        promedio_sell = f_sell.result()
        oficial_api = f_oficial_api.result()

    # A. Dólar Oficial: BCV > DolarApi > último valor válido en caché
    oficial_bcv = tasas_bcv["dolar"]
    if oficial_bcv > 0:
        tasa_oficial = oficial_bcv
        fuente_oficial = "BCV"
    elif oficial_api > 0:
        tasa_oficial = oficial_api
        fuente_oficial = "DolarApi"
    elif previo and previo.get("oficial", 0.0) > 0:
        tasa_oficial = previo["oficial"]
        fuente_oficial = previo.get("fuente_oficial", "Cache")
    else:
        tasa_oficial = 0.0
        fuente_oficial = "Error"

    # B. Dólar Paralelo: Binance BUY/SELL > DolarApi paralelo > último valor válido
    if promedio_buy > 0 and promedio_sell > 0:
        tasa_paralela = (promedio_buy + promedio_sell) / 2
        fuente_usdt = "Binance P2P"
    elif promedio_buy > 0:
        tasa_paralela = promedio_buy
        fuente_usdt = "Binance P2P"
    elif promedio_sell > 0:
        tasa_paralela = promedio_sell
        fuente_usdt = "Binance P2P"
    else:
        paralelo_api = obtener_dolarapi("paralelo")
        if paralelo_api > 0:
            tasa_paralela = paralelo_api
            fuente_usdt = "DolarApi (Respaldo)"
        elif previo and previo.get("paralelo", 0.0) > 0:
            tasa_paralela = previo["paralelo"]
            fuente_usdt = previo.get("fuente", "Cache")
        else:
            tasa_paralela = 0.0
            fuente_usdt = "Error"

    # C. Euro: BCV > cálculo con factor EUR/USD > último valor válido
    euro_bcv = tasas_bcv["euro"]
    if euro_bcv > 0:
        tasa_euro = euro_bcv
        fuente_euro = "BCV"
    else:
        factor = obtener_factor_eur_usd()
        if factor > 0 and tasa_oficial > 0:
            tasa_euro = tasa_oficial * factor
            fuente_euro = "Calculado (EUR/USD)"
        elif previo and previo.get("euro", 0.0) > 0:
            tasa_euro = previo["euro"]
            fuente_euro = previo.get("fuente_euro", "Cache")
        else:
            tasa_euro = 0.0
            fuente_euro = "Error"

    return {
        "oficial": tasa_oficial,
        "paralelo": tasa_paralela,
        "euro": tasa_euro,
        "fuente": fuente_usdt,
        "fuente_oficial": fuente_oficial,
        "fuente_euro": fuente_euro,
        "actualizado_en": datetime.now(timezone.utc).isoformat(),
    }


def refrescar_cache_sync(force: bool = False) -> dict:
    """Refresca el caché de forma segura evitando múltiples descargas simultáneas."""
    global _cache_data, _cache_timestamp, _is_refreshing
    with _refresh_lock:
        with _cache_lock:
            if (
                not force
                and _cache_data is not None
                and (time.monotonic() - _cache_timestamp) < CACHE_TTL_SECONDS
            ):
                return dict(_cache_data)
            previo = dict(_cache_data) if _cache_data else None

        _is_refreshing = True
        try:
            nuevos = calcular_tasas_en_vivo(previo)
            with _cache_lock:
                _cache_data = nuevos
                _cache_timestamp = time.monotonic()
            logger.info(
                "Caché actualizado: oficial=%.2f, paralelo=%.2f, euro=%.2f",
                nuevos["oficial"],
                nuevos["paralelo"],
                nuevos["euro"],
            )
            return nuevos
        finally:
            _is_refreshing = False


def disparar_refresco_async() -> None:
    """Lanza un refresco en segundo plano si no hay uno corriendo."""
    if _is_refreshing:
        return
    threading.Thread(target=refrescar_cache_sync, daemon=True).start()


def _loop_refresco_periodico() -> None:
    primera = True
    while True:
        try:
            refrescar_cache_sync(force=not primera)
            primera = False
        except Exception as e:
            logger.exception("Error en refresco periódico: %s", e)
        time.sleep(BACKGROUND_INTERVAL_SECONDS)


def asegurar_worker_iniciado() -> None:
    global _background_started
    if _background_started:
        return
    with _cache_lock:
        if not _background_started:
            _background_started = True
            threading.Thread(target=_loop_refresco_periodico, daemon=True).start()


@app.route("/")
@app.route("/health")
def health():
    asegurar_worker_iniciado()
    with _cache_lock:
        edad = round(time.monotonic() - _cache_timestamp, 1) if _cache_data else None
    return jsonify({
        "status": "ok",
        "cache_listo": _cache_data is not None,
        "cache_edad_seg": edad,
    })


@app.route("/tasas")
def tasas():
    asegurar_worker_iniciado()
    force = request.args.get("force") == "1"

    with _cache_lock:
        datos = dict(_cache_data) if _cache_data else None
        edad = (time.monotonic() - _cache_timestamp) if _cache_data else None

    if datos and not force:
        if edad is not None and edad >= CACHE_TTL_SECONDS:
            disparar_refresco_async()
        datos["cache_edad_seg"] = round(edad, 1) if edad is not None else 0.0
        return jsonify(datos)

    # Primera llamada en frío (o ?force=1): calcula en paralelo (máx ~5s) y cachea
    nuevos = refrescar_cache_sync(force=force)
    respuesta = dict(nuevos)
    respuesta["cache_edad_seg"] = 0.0
    return jsonify(respuesta)


# Precalentar caché al arrancar Gunicorn
asegurar_worker_iniciado()

if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0", port=5000)
