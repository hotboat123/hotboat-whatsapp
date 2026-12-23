"""Tipo de cambio USD/CLP para estimar saldos de reservas con pagos en dólares.

Usa el "dólar observado" que publica el Banco Central de Chile vía la API
pública mindicador.cl (gratuita, sin API key). El valor se cachea en memoria
por unas horas -- el dólar observado se fija una vez al día, no hace falta
consultarlo en cada request -- y si la API no responde se devuelve el último
valor conocido marcado como no-live, o un valor de respaldo si nunca se pudo
consultar.

Este tipo de cambio es solo para fines operativos (mostrar un saldo pendiente
aproximado). No debe usarse para calcular IVA o boletas: esas son pagos
documentados que ya quedaron fijados en CLP al momento de pagar.
"""
import logging
import time
from typing import Dict, Optional

import httpx

logger = logging.getLogger(__name__)

_CACHE: Dict[str, Optional[float]] = {"rate": None, "date": None, "fetched_at": 0.0}
_CACHE_TTL_SECONDS = 6 * 3600
_FALLBACK_RATE = 950.0


def get_usd_clp_rate() -> Dict:
    """Devuelve {"rate": float, "date": "YYYY-MM-DD"|None, "live": bool}.

    "live" es False cuando el valor viene del cache vencido o del respaldo
    fijo (mindicador.cl no respondió) -- quien llama debe avisar que el
    valor podría estar desactualizado.
    """
    now = time.time()
    if _CACHE["rate"] is not None and (now - _CACHE["fetched_at"]) < _CACHE_TTL_SECONDS:
        return {"rate": _CACHE["rate"], "date": _CACHE["date"], "live": True}

    try:
        resp = httpx.get("https://mindicador.cl/api/dolar", timeout=5)
        resp.raise_for_status()
        data = resp.json()
        serie = data.get("serie") or []
        if serie:
            valor = float(serie[0]["valor"])
            fecha = str(serie[0]["fecha"])[:10]
            _CACHE.update({"rate": valor, "date": fecha, "fetched_at": now})
            return {"rate": valor, "date": fecha, "live": True}
    except Exception as e:
        logger.warning("No se pudo obtener el dólar observado de mindicador.cl: %s", e)

    if _CACHE["rate"] is not None:
        return {"rate": _CACHE["rate"], "date": _CACHE["date"], "live": False}
    return {"rate": _FALLBACK_RATE, "date": None, "live": False}
