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
BCV_TIMEOUT = 3                  # Timeout corto porque bcv.org.ve suele bloquear IPs de la nube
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
            "rows": 20,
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


# --- FUNCIÓN 2: SCRAPING DIRECTO BCV (DÓLAR Y EURO) ---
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
        logger.warning("Error raspando BCV directo: %s", e)
    return resultados


# --- FUNCIÓN 3: ÚLTIMA TASA PUBLICADA POR BCV (INCLUYE PRÓXIMO DÍA HÁBIL) ---
def obtener_ultimo_dolarapi_historico(moneda_path: str) -> tuple[float, str | None]:
    """
    Lee /v1/historicos/{dolares|euros}/oficial y toma la entrada con la fecha más reciente.
    A diferencia de /v1/dolares/oficial, este endpoint ya incluye la nueva tasa publicada
    por el BCV en la tarde para el siguiente día hábil.
    """
    try:
        url = f"https://ve.dolarapi.com/v1/historicos/{moneda_path}/oficial"
        resp = _session.get(url, timeout=API_TIMEOUT)
        resp.raise_for_status()
        registros = resp.json()
        if not isinstance(registros, list) or not registros:
            return 0.0, None
        validos = [r for r in registros if r.get("promedio") and r.get("fecha")]
        if not validos:
            return 0.0, None
        ultimo = max(validos, key=lambda r: str(r["fecha"]))
        return float(ultimo["promedio"]), str(ultimo["fecha"])
    except Exception as e:
        logger.warning("Error consultando DolarApi histórico (%s): %s", moneda_path, e)
        return 0.0, None


def obtener_chitty_bcv() -> dict:
    """Respaldo rápido en GitHub Pages con las últimas tasas USD y EUR publicadas por BCV."""
    resultados = {"dolar": 0.0, "euro": 0.0}
    try:
        resp = _session.get(
            "https://chitty400.github.io/chitty-bcv-api/latest.json",
            timeout=API_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        tasas = data.get("tasas") or {}
        resultados["dolar"] = float(tasas.get("usd") or data.get("tasa_bcv") or 0.0)
        resultados["euro"] = float(tasas.get("eur") or 0.0)
    except Exception as e:
        logger.warning("Error consultando chitty-bcv-api: %s", e)
    return resultados


def obtener_dolarapi_actual(moneda_path: str, tipo: str) -> float:
    try:
        url = f"https://ve.dolarapi.com/v1/{moneda_path}/{tipo}"
        resp = _session.get(url, timeout=API_TIMEOUT)
        resp.raise_for_status()
        return float(resp.json().get("promedio", 0.0))
    except Exception as e:
        logger.warning("Error consultando DolarApi (%s/%s): %s", moneda_path, tipo, e)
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
    with ThreadPoolExecutor(max_workers=6) as pool:
        f_bcv = pool.submit(obtener_tasas_bcv)
        f_hist_usd = pool.submit(obtener_ultimo_dolarapi_historico, "dolares")
        f_hist_eur = pool.submit(obtener_ultimo_dolarapi_historico, "euros")
        f_chitty = pool.submit(obtener_chitty_bcv)
        f_buy = pool.submit(consultar_binance, "BUY")
        f_sell = pool.submit(consultar_binance, "SELL")

        tasas_bcv = f_bcv.result()
        hist_usd, fecha_usd = f_hist_usd.result()
        hist_eur, fecha_eur = f_hist_eur.result()
        chitty = f_chitty.result()
        promedio_buy = f_buy.result()
        promedio_sell = f_sell.result()

    # A. Dólar Oficial: BCV directo > DolarApi histórico (última publicada) > chitty-bcv > DolarApi hoy > caché
    if tasas_bcv["dolar"] > 0:
        tasa_oficial = tasas_bcv["dolar"]
        fuente_oficial = "BCV"
    elif hist_usd > 0:
        tasa_oficial = hist_usd
        fuente_oficial = "BCV (DolarApi)"
    elif chitty["dolar"] > 0:
        tasa_oficial = chitty["dolar"]
        fuente_oficial = "BCV (Mirror)"
    else:
        oficial_hoy = obtener_dolarapi_actual("dolares", "oficial")
        if oficial_hoy > 0:
            tasa_oficial = oficial_hoy
            fuente_oficial = "DolarApi"
        elif previo and previo.get("oficial", 0.0) > 0:
            tasa_oficial = previo["oficial"]
            fuente_oficial = previo.get("fuente_oficial", "Cache")
        else:
            tasa_oficial = 0.0
            fuente_oficial = "Error"

    # B. Euro Oficial: BCV directo > DolarApi histórico euro > chitty-bcv > DolarApi hoy > cálculo EUR/USD > caché
    if tasas_bcv["euro"] > 0:
        tasa_euro = tasas_bcv["euro"]
        fuente_euro = "BCV"
    elif hist_eur > 0:
        tasa_euro = hist_eur
        fuente_euro = "BCV (DolarApi)"
    elif chitty["euro"] > 0:
        tasa_euro = chitty["euro"]
        fuente_euro = "BCV (Mirror)"
    else:
        euro_hoy = obtener_dolarapi_actual("euros", "oficial")
        if euro_hoy > 0:
            tasa_euro = euro_hoy
            fuente_euro = "DolarApi"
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

    # C. Dólar Paralelo: Binance BUY/SELL > DolarApi paralelo > último valor válido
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
        paralelo_api = obtener_dolarapi_actual("dolares", "paralelo")
        if paralelo_api > 0:
            tasa_paralela = paralelo_api
            fuente_usdt = "DolarApi (Respaldo)"
        elif previo and previo.get("paralelo", 0.0) > 0:
            tasa_paralela = previo["paralelo"]
            fuente_usdt = previo.get("fuente", "Cache")
        else:
            tasa_paralela = 0.0
            fuente_usdt = "Error"

    return {
        "oficial": tasa_oficial,
        "paralelo": tasa_paralela,
        "euro": tasa_euro,
        "fuente": fuente_usdt,
        "fuente_oficial": fuente_oficial,
        "fuente_euro": fuente_euro,
        "fecha_bcv": fecha_usd or fecha_eur,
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
                "Caché actualizado: oficial=%.4f (%s), euro=%.4f (%s), paralelo=%.4f (%s)",
                nuevos["oficial"],
                nuevos["fuente_oficial"],
                nuevos["euro"],
                nuevos["fuente_euro"],
                nuevos["paralelo"],
                nuevos["fuente"],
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

    nuevos = refrescar_cache_sync(force=force)
    respuesta = dict(nuevos)
    respuesta["cache_edad_seg"] = 0.0
    return jsonify(respuesta)


# Precalentar caché al arrancar Gunicorn
asegurar_worker_iniciado()

if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0", port=5000)
