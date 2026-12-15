from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import threading
import time

from bs4 import BeautifulSoup
from flask import Flask, jsonify, request
import requests
import urllib3

try:
    import firebase_admin
    from firebase_admin import credentials, firestore, messaging
except ImportError:
    firebase_admin = None
    credentials = None
    firestore = None
    messaging = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# --- CONFIGURACIÓN DE CACHÉ (1 HORA) Y TIMEOUTS ---
CACHE_TTL_SECONDS = 3600             # 1 hora (24 lecturas/día a fuentes externas)
BACKGROUND_INTERVAL_SECONDS = 3600   # Refresco automático cada 1 hora
BCV_TIMEOUT = 3
API_TIMEOUT = 4
VET_TZ = timezone(timedelta(hours=-4))  # Hora oficial de Venezuela (UTC-4)

_session = requests.Session()
_session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
})

_cache_lock = threading.Lock()
_refresh_lock = threading.Lock()
_firestore_lock = threading.Lock()
_cache_data: dict | None = None
_cache_timestamp = 0.0
_historial_cache: dict[str, dict] = {}   # "YYYY-MM-DD" -> registro diario
_historial_timestamp = 0.0
_is_refreshing = False
_background_started = False
_firestore_db = None
_firestore_init_done = False


# --- CONEXIÓN OPCIONAL A CLOUD FIRESTORE (ADMIN SDK) ---
def obtener_firestore():
    """
    Inicializa Firebase Admin SDK si existe la variable de entorno
    FIREBASE_SERVICE_ACCOUNT_JSON (JSON completo de la Service Account)
    o GOOGLE_APPLICATION_CREDENTIALS (ruta al archivo).
    Si no está configurada, el servidor sigue funcionando sin error.
    """
    global _firestore_db, _firestore_init_done
    if _firestore_init_done:
        return _firestore_db

    with _firestore_lock:
        if _firestore_init_done:
            return _firestore_db
        _firestore_init_done = True
        if firebase_admin is None:
            logger.info("firebase-admin no instalado; persistencia Firestore desactivada.")
            return None

        try:
            if not firebase_admin._apps:
                raw_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
                cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
                if raw_json:
                    cred = credentials.Certificate(json.loads(raw_json))
                    firebase_admin.initialize_app(cred)
                elif cred_path and os.path.exists(cred_path):
                    cred = credentials.Certificate(cred_path)
                    firebase_admin.initialize_app(cred)
                else:
                    logger.info("Sin credenciales FIREBASE_SERVICE_ACCOUNT_JSON; solo modo memoria.")
                    return None

            _firestore_db = firestore.client()
            logger.info("Conectado a Cloud Firestore correctamente.")
        except Exception as e:
            logger.warning("No se pudo inicializar Firestore Admin SDK: %s", e)
            _firestore_db = None

    return _firestore_db


# --- FUENTES EXTERNAS ---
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


def _parsear_numero_bcv(texto: str) -> float:
    limpio = texto.strip().replace(" ", "")
    if "," in limpio and "." in limpio:
        # Formato venezolano/español: "1.009,71079197" -> "1009.71079197"
        limpio = limpio.replace(".", "").replace(",", ".")
    elif "," in limpio:
        limpio = limpio.replace(",", ".")
    return float(limpio)


def obtener_tasas_bcv() -> dict:
    resultados = {"dolar": 0.0, "euro": 0.0}
    try:
        response = _session.get("https://www.bcv.org.ve", verify=False, timeout=BCV_TIMEOUT)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")

        div_dolar = soup.find("div", {"id": "dolar"})
        if div_dolar and div_dolar.find("strong"):
            resultados["dolar"] = _parsear_numero_bcv(div_dolar.find("strong").text)

        div_euro = soup.find("div", {"id": "euro"})
        if div_euro and div_euro.find("strong"):
            resultados["euro"] = _parsear_numero_bcv(div_euro.find("strong").text)
    except Exception as e:
        logger.warning("Error raspando BCV directo: %s", e)
    return resultados


def obtener_ultimo_dolarapi_historico(moneda_path: str) -> tuple[float, str | None]:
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

    if tasas_bcv["dolar"] > 0:
        tasa_oficial, fuente_oficial = tasas_bcv["dolar"], "BCV"
    elif hist_usd > 0:
        tasa_oficial, fuente_oficial = hist_usd, "BCV (DolarApi)"
    elif chitty["dolar"] > 0:
        tasa_oficial, fuente_oficial = chitty["dolar"], "BCV (Mirror)"
    else:
        oficial_hoy = obtener_dolarapi_actual("dolares", "oficial")
        if oficial_hoy > 0:
            tasa_oficial, fuente_oficial = oficial_hoy, "DolarApi"
        elif previo and previo.get("oficial", 0.0) > 0:
            tasa_oficial = previo["oficial"]
            fuente_oficial = previo.get("fuente_oficial", "Cache")
        else:
            tasa_oficial, fuente_oficial = 0.0, "Error"

    if tasas_bcv["euro"] > 0:
        tasa_euro, fuente_euro = tasas_bcv["euro"], "BCV"
    elif hist_eur > 0:
        tasa_euro, fuente_euro = hist_eur, "BCV (DolarApi)"
    elif chitty["euro"] > 0:
        tasa_euro, fuente_euro = chitty["euro"], "BCV (Mirror)"
    else:
        euro_hoy = obtener_dolarapi_actual("euros", "oficial")
        if euro_hoy > 0:
            tasa_euro, fuente_euro = euro_hoy, "DolarApi"
        else:
            factor = obtener_factor_eur_usd()
            if factor > 0 and tasa_oficial > 0:
                tasa_euro, fuente_euro = tasa_oficial * factor, "Calculado (EUR/USD)"
            elif previo and previo.get("euro", 0.0) > 0:
                tasa_euro = previo["euro"]
                fuente_euro = previo.get("fuente_euro", "Cache")
            else:
                tasa_euro, fuente_euro = 0.0, "Error"

    if promedio_buy > 0 and promedio_sell > 0:
        tasa_paralela, fuente_usdt = (promedio_buy + promedio_sell) / 2, "Binance P2P"
    elif promedio_buy > 0:
        tasa_paralela, fuente_usdt = promedio_buy, "Binance P2P"
    elif promedio_sell > 0:
        tasa_paralela, fuente_usdt = promedio_sell, "Binance P2P"
    else:
        paralelo_api = obtener_dolarapi_actual("dolares", "paralelo")
        if paralelo_api > 0:
            tasa_paralela, fuente_usdt = paralelo_api, "DolarApi (Respaldo)"
        elif previo and previo.get("paralelo", 0.0) > 0:
            tasa_paralela = previo["paralelo"]
            fuente_usdt = previo.get("fuente", "Cache")
        else:
            tasa_paralela, fuente_usdt = 0.0, "Error"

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


def _notificar_cambio_bcv_fcm(anterior_oficial: float, nuevos: dict) -> None:
    """Envía push automático al tema 'tasas_bcv' solo cuando cambia la tasa oficial del BCV."""
    if messaging is None or obtener_firestore() is None:
        return
    nuevo_bcv = float(nuevos.get("oficial") or 0.0)
    nuevo_eur = float(nuevos.get("euro") or 0.0)
    if anterior_oficial <= 0 or nuevo_bcv <= 0 or abs(nuevo_bcv - anterior_oficial) < 0.0001:
        return

    try:
        fecha_bcv = str(nuevos.get("fecha_bcv") or "")
        sufijo_fecha = f" ({fecha_bcv[8:10]}/{fecha_bcv[5:7]})" if len(fecha_bcv) == 10 else ""
        titulo = f"📢 Nueva tasa BCV{sufijo_fecha}"
        cuerpo = f"Dólar: {nuevo_bcv:,.2f} Bs"
        if nuevo_eur > 0:
            cuerpo += f"  |  Euro: {nuevo_eur:,.2f} Bs"

        msg = messaging.Message(
            notification=messaging.Notification(title=titulo, body=cuerpo),
            data={
                "oficial": str(nuevo_bcv),
                "euro": str(nuevo_eur),
                "fecha_bcv": fecha_bcv,
            },
            topic="tasas_bcv",
        )
        msg_id = messaging.send(msg)
        logger.info("Notificación FCM enviada a tasas_bcv (%s): %s -> %s", msg_id, titulo, cuerpo)
    except Exception as e:
        logger.warning("Error enviando notificación FCM: %s", e)


# --- PERSISTENCIA MENSUAL (1 DOC POR MES EN FIRESTORE) + PROMEDIO DIARIO P2P ---
def _actualizar_registro_diario_y_firestore(nuevos: dict) -> None:
    hoy_vet = datetime.now(VET_TZ).strftime("%Y-%m-%d")
    mes_id = hoy_vet[:7]  # "YYYY-MM"
    db = obtener_firestore()

    # Detectar tasa oficial previa desde Firestore para evitar notificaciones duplicadas al reiniciar
    anterior_oficial = 0.0
    if db is not None:
        try:
            latest_doc = db.collection("tasas_actuales").document("latest").get(timeout=10.0)
            if latest_doc.exists:
                anterior_oficial = float((latest_doc.to_dict() or {}).get("oficial") or 0.0)
        except Exception as e:
            logger.warning("No se pudo leer tasas_actuales/latest previo: %s", e)

    # Cargar registro existente del día (memoria o Firestore mensual)
    with _cache_lock:
        existente = dict(_historial_cache.get(hoy_vet, {}))

    if not existente and db is not None:
        try:
            doc = db.collection("historial_mensual").document(mes_id).get(timeout=10.0)
            if doc.exists:
                dias = (doc.to_dict() or {}).get("dias") or {}
                if hoy_vet in dias and isinstance(dias[hoy_vet], dict):
                    existente = dict(dias[hoy_vet])
        except Exception as e:
            logger.warning("Error leyendo historial_mensual/%s: %s", mes_id, e)

    p2p_nuevo = float(nuevos.get("paralelo") or 0.0)
    muestras_prev = int(existente.get("paralelo_muestras") or 0)
    prom_prev = float(existente.get("paralelo_prom") or 0.0)
    min_prev = float(existente.get("paralelo_min") or 0.0)
    max_prev = float(existente.get("paralelo_max") or 0.0)

    if p2p_nuevo > 0:
        nuevas_muestras = muestras_prev + 1
        nuevo_prom = ((prom_prev * muestras_prev) + p2p_nuevo) / nuevas_muestras if muestras_prev > 0 else p2p_nuevo
        nuevo_min = min(min_prev, p2p_nuevo) if min_prev > 0 else p2p_nuevo
        nuevo_max = max(max_prev, p2p_nuevo) if max_prev > 0 else p2p_nuevo
    else:
        nuevas_muestras, nuevo_prom, nuevo_min, nuevo_max = muestras_prev, prom_prev, min_prev, max_prev

    registro_dia = {
        "fecha": hoy_vet,
        "oficial": float(nuevos.get("oficial") or existente.get("oficial") or 0.0),
        "euro": float(nuevos.get("euro") or existente.get("euro") or 0.0),
        "paralelo_prom": round(nuevo_prom, 4),
        "paralelo_min": round(nuevo_min, 4),
        "paralelo_max": round(nuevo_max, 4),
        "paralelo_muestras": nuevas_muestras,
    }

    with _cache_lock:
        _historial_cache[hoy_vet] = registro_dia

    if db is not None:
        try:
            db.collection("tasas_actuales").document("latest").set(nuevos, timeout=10.0)
            db.collection("historial_mensual").document(mes_id).set(
                {
                    "mes": mes_id,
                    "actualizado_en": nuevos["actualizado_en"],
                    "dias": {hoy_vet: registro_dia},
                },
                merge=True,
                timeout=10.0,
            )
            logger.info("Guardado en Firestore: historial_mensual/%s (%s, %d muestras P2P)",
                        mes_id, hoy_vet, nuevas_muestras)
            _notificar_cambio_bcv_fcm(anterior_oficial, nuevos)
        except Exception as e:
            logger.warning("Error escribiendo en Firestore: %s", e)


def _cargar_historial_desde_firestore_si_necesario() -> dict[str, dict]:
    global _historial_timestamp
    with _cache_lock:
        if _historial_cache and (time.monotonic() - _historial_timestamp) < CACHE_TTL_SECONDS:
            return dict(_historial_cache)

    db = obtener_firestore()
    combinado: dict[str, dict] = {}
    if db is not None:
        try:
            # Solo lee los últimos 6 documentos mensuales (6 lecturas por hora en TOTAL)
            docs = (
                db.collection("historial_mensual")
                .order_by("mes", direction=firestore.Query.DESCENDING)
                .limit(6)
                .stream(timeout=10.0)
            )
            for doc in docs:
                dias = (doc.to_dict() or {}).get("dias") or {}
                for fecha, info in dias.items():
                    if isinstance(info, dict):
                        combinado[fecha] = {
                            "fecha": fecha,
                            "oficial": float(info.get("oficial") or 0.0),
                            "euro": float(info.get("euro") or 0.0),
                            "paralelo_prom": float(info.get("paralelo_prom") or 0.0),
                            "paralelo_min": float(info.get("paralelo_min") or 0.0),
                            "paralelo_max": float(info.get("paralelo_max") or 0.0),
                            "paralelo_muestras": int(info.get("paralelo_muestras") or 0),
                        }
        except Exception as e:
            logger.warning("Error leyendo historial_mensual de Firestore: %s", e)

    with _cache_lock:
        _historial_cache.update(combinado)
        _historial_timestamp = time.monotonic()
        return dict(_historial_cache)


def refrescar_cache_sync(force: bool = False) -> dict:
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
            _actualizar_registro_diario_y_firestore(nuevos)
            logger.info(
                "Caché 1h actualizado: oficial=%.4f (%s), euro=%.4f (%s), paralelo=%.4f (%s)",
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
        "cache_ttl_seg": CACHE_TTL_SECONDS,
        "firestore_activo": _firestore_db is not None,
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


@app.route("/historial")
def historial():
    """Devuelve el historial diario cacheado (con promedio/mín/máx de Binance P2P) sin gastar lecturas de Firestore."""
    asegurar_worker_iniciado()
    dias_dict = _cargar_historial_desde_firestore_si_necesario()
    ordenados = sorted(dias_dict.values(), key=lambda d: d["fecha"], reverse=True)
    return jsonify({
        "total": len(ordenados),
        "dias": ordenados,
    })


asegurar_worker_iniciado()

if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0", port=5000)
