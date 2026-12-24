"""Tipo de cambio USD/CLP para estimar saldos de reservas con pagos en dólares.

Intenta primero el "dólar observado" que publica el Banco Central de Chile vía
la API pública mindicador.cl (gratuita, sin API key, la fuente más exacta para
CLP). Si no responde (se vio en producción que a veces no conecta, posiblemente
por bloqueo de bots sin User-Agent de navegador) cae a open.er-api.com, una API
de tipos de cambio genérica también gratuita y sin key, como respaldo. El valor
se cachea en memoria por unas horas -- el dólar no cambia significativamente
dentro del día -- y si ninguna de las dos responde se devuelve el último valor
conocido marcado como no-live, o un valor fijo de respaldo si nunca se pudo
consultar ninguna.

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
_FALLBACK_RATE = 1000.0  # último recurso si nunca se pudo consultar ninguna fuente
_UA = "Mozilla/5.0 (compatible; HotBoatBot/1.0; +https://hotboat.cl)"


def _fetch_mindicador() -> Optional[Dict]:
    resp = httpx.get("https://mindicador.cl/api/dolar", timeout=8, headers={"User-Agent": _UA})
    resp.raise_for_status()
    serie = (resp.json() or {}).get("serie") or []
    if not serie:
        return None
    return {"rate": float(serie[0]["valor"]), "date": str(serie[0]["fecha"])[:10]}


def _fetch_erapi() -> Optional[Dict]:
    resp = httpx.get("https://open.er-api.com/v6/latest/USD", timeout=8, headers={"User-Agent": _UA})
    resp.raise_for_status()
    data = resp.json() or {}
    rate = (data.get("rates") or {}).get("CLP")
    if not rate:
        return None
    return {"rate": float(rate), "date": str(data.get("time_last_update_utc") or "")[:16]}


_SOURCES = (
    ("mindicador.cl", _fetch_mindicador),
    ("open.er-api.com", _fetch_erapi),
)


def get_usd_clp_rate() -> Dict:
    """Devuelve {"rate": float, "date": str|None, "live": bool}.

    "live" es False cuando el valor viene del cache vencido o del respaldo
    fijo (ninguna fuente respondió) -- quien llama debe avisar que el valor
    podría estar desactualizado.
    """
    now = time.time()
    if _CACHE["rate"] is not None and (now - _CACHE["fetched_at"]) < _CACHE_TTL_SECONDS:
        return {"rate": _CACHE["rate"], "date": _CACHE["date"], "live": True}

    for name, fetcher in _SOURCES:
        try:
            result = fetcher()
            if result:
                _CACHE.update({"rate": result["rate"], "date": result["date"], "fetched_at": now})
                return {"rate": result["rate"], "date": result["date"], "live": True}
        except Exception as e:
            logger.warning("No se pudo obtener el dólar desde %s: %s", name, e)

    if _CACHE["rate"] is not None:
        return {"rate": _CACHE["rate"], "date": _CACHE["date"], "live": False}
    return {"rate": _FALLBACK_RATE, "date": None, "live": False}
