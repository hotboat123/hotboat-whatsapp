"""Comparativa de ventas acumuladas (semana / mes / año) para el digest diario.

Para cada período (semana en curso, mes en curso, año en curso) se calcula
la venta acumulada "a la fecha" (desde el inicio del período hasta hoy) y se
compara contra:

  - año anterior:  la misma ventana de fechas, un año atrás (también "a la
                    fecha", así que es una comparación de manzanas con
                    manzanas sin importar en qué día del período estemos).
  - budget:        meta fija = año anterior × 1.20 (pedido explícito de
                    Tomás: "deberíamos dar un 20% de las ventas con respecto
                    al año pasado"). No se guarda en ningún lado, se calcula
                    siempre al vuelo a partir del año anterior.
  - forecast:      predicción editable. Si Tomás ya cargó un valor manual
                    para la semana/mes/año actual (vía la pestaña Forecast de
                    Finanzas, que ya existe), se usa ese valor prorrateado a
                    "lo que tocaría tener a esta altura del período". Si no
                    hay valor manual, se calcula un default a partir de datos
                    históricos: año anterior × una tendencia reciente (venta
                    de los últimos 30 días vs los mismos 30 días del año
                    pasado, acotada entre 0.5x y 2x para que un día raro no
                    dispare la proyección).

Nada de esto toca boletas/IVA/comisiones -- es solo para el panorama del
digest, con números gruesos (ingreso_total menos descuentos manuales).
"""
import json
import logging
from datetime import date, timedelta
from typing import Dict, Optional

from app.db.connection import get_connection
from app.booking.operator_settings import get_setting, set_setting

logger = logging.getLogger(__name__)

CONFIRMED_STATUSES = ('confirmed', 'paid', 'aprobado')
BUDGET_GROWTH = 1.20  # +20% sobre el año anterior, pedido explícito de Tomás

_PLAN_SETTING_KEY = "financial_plan"
_YEAR_FORECAST_KEY = "year_forecast"
_WEEK_FORECAST_KEY = "week_forecast"
_MONTH_FORECAST_KEY = "month_forecast"


def _load_plan() -> Dict:
    raw = get_setting(_PLAN_SETTING_KEY, "")
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def save_year_forecast(year_key: str, amount: float) -> None:
    """Guarda el forecast manual de ventas para un año completo (ej. "2026").
    Mismo almacenamiento (setting financial_plan) que ya usan week_forecast
    y month_forecast en la pestaña Forecast de Finanzas."""
    plan = _load_plan()
    plan.setdefault(_YEAR_FORECAST_KEY, {})[year_key] = int(amount or 0)
    set_setting(_PLAN_SETTING_KEY, json.dumps(plan))


_IVA_FACTOR = 1.19  # mismo _strip_iva_from_pnl_days() que usa el P&L de Finanzas


def _revenue_sum(d_from: date, d_to: date) -> float:
    """Venta neta de IVA, mismo criterio que el P&L de Finanzas
    (_build_pnl_days + _strip_iva_from_pnl_days): ingreso_total de las
    reservas menos descuentos manuales, MÁS gift cards redimidas en el
    rango (reconocidas en el P&L el día que se usó el paseo, no el día
    que se compró la gift card -- ver _get_gift_cards_pnl_range), todo
    dividido por 1.19."""
    if d_from > d_to:
        return 0.0
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(ingreso_total, 0), COALESCE(descuentos, '[]'::jsonb)
                FROM all_appointments
                WHERE fecha BETWEEN %s AND %s AND status = ANY(%s)
                """,
                (d_from, d_to, list(CONFIRMED_STATUSES)),
            )
            rows = cur.fetchall()
    total = 0.0
    for gross, desc_raw in rows:
        gross = float(gross or 0)
        try:
            items = desc_raw if isinstance(desc_raw, list) else json.loads(desc_raw or "[]")
            desc = sum(float(d.get("amount") or 0) for d in items if isinstance(d, dict))
        except Exception:
            desc = 0.0
        total += max(0.0, gross - min(max(0.0, desc), gross))

    try:
        from app.booking.financial_router import _get_gift_cards_pnl_range
        total += sum(gc["amount"] for gc in _get_gift_cards_pnl_range(d_from, d_to))
    except Exception:
        logger.exception("sales_comparison: no se pudo sumar gift cards redimidas")

    return total / _IVA_FACTOR


def _shift_back_year(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        # 29 de febrero -> 28 en el año anterior (no bisiesto)
        return d.replace(year=d.year - 1, day=28)


def _period_start(kind: str, today: date) -> date:
    if kind == "week":
        return today - timedelta(days=today.weekday())  # lunes de esta semana
    if kind == "month":
        return today.replace(day=1)
    return today.replace(month=1, day=1)


def _trend_multiplier(today: date) -> float:
    """Tendencia reciente: venta de los últimos 60 días vs los mismos 60 días
    del año pasado. Se probaron varias ventanas con datos reales: 14 días
    queda demasiado ruidosa (una reserva grande la dispara), 30 días
    subestima el crecimiento real (quedaba muy por debajo del crecimiento
    acumulado del año), 60-90 días es el punto donde se estabiliza y queda
    cerca del crecimiento interanual real. Acotada [0.5, 3.0] -- HotBoat
    viene creciendo muy rápido, un tope de 2.0x se quedaba corto."""
    t_this = _revenue_sum(today - timedelta(days=59), today)
    ly_end = _shift_back_year(today)
    t_last = _revenue_sum(ly_end - timedelta(days=59), ly_end)
    if t_last > 0:
        return max(0.5, min(3.0, t_this / t_last))
    return 1.0


def _manual_forecast_full_period(kind: str, today: date, plan: Dict) -> Optional[float]:
    """Forecast manual cargado para el período COMPLETO (semana/mes/año
    actual), tal como lo ingresa Tomás en la pestaña Forecast -- ahí se
    carga en bruto (mismo criterio que "actual_income" del forecast-table),
    así que se divide por el mismo factor de IVA para que calce con el
    resto de esta tabla, que es neta de IVA."""
    if kind == "week":
        iso = today.isocalendar()
        key = f"{iso.year}-W{iso.week:02d}"
        val = plan.get(_WEEK_FORECAST_KEY, {}).get(key)
    elif kind == "month":
        key = f"{today.year:04d}-{today.month:02d}"
        val = plan.get(_MONTH_FORECAST_KEY, {}).get(key)
    else:
        key = str(today.year)
        val = plan.get(_YEAR_FORECAST_KEY, {}).get(key)
    return float(val) / _IVA_FACTOR if val is not None else None


def _period_fraction_elapsed(kind: str, today: date) -> float:
    start = _period_start(kind, today)
    elapsed_days = (today - start).days + 1
    if kind == "week":
        total_days = 7
    elif kind == "month":
        if today.month == 12:
            next_month = date(today.year + 1, 1, 1)
        else:
            next_month = date(today.year, today.month + 1, 1)
        total_days = (next_month - start).days
    else:
        next_year = date(today.year + 1, 1, 1)
        total_days = (next_year - start).days
    return max(0.0, min(1.0, elapsed_days / total_days))


_LABELS = {"week": "Semana", "month": "Mes", "year": "Año"}


def get_sales_comparison(today: Optional[date] = None) -> Dict[str, Dict]:
    today = today or date.today()
    plan = _load_plan()
    trend = _trend_multiplier(today)
    out: Dict[str, Dict] = {}
    for kind in ("week", "month", "year"):
        start = _period_start(kind, today)
        actual = _revenue_sum(start, today)
        ly_start, ly_end = _shift_back_year(start), _shift_back_year(today)
        last_year = _revenue_sum(ly_start, ly_end)
        budget = last_year * BUDGET_GROWTH if last_year > 0 else None

        manual_full = _manual_forecast_full_period(kind, today, plan)
        if manual_full is not None:
            forecast = manual_full * _period_fraction_elapsed(kind, today)
            forecast_is_manual = True
        elif last_year > 0:
            forecast = last_year * trend
            forecast_is_manual = False
        else:
            forecast = None
            forecast_is_manual = False

        out[kind] = {
            "label": _LABELS[kind],
            "actual": round(actual),
            "last_year": round(last_year) if last_year else 0,
            "budget": round(budget) if budget is not None else None,
            "forecast": round(forecast) if forecast is not None else None,
            "forecast_is_manual": forecast_is_manual,
        }
    return out
