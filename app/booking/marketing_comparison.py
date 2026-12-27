"""Comparativa de gasto en marketing (Meta + Google) acumulado de la semana
y el mes en curso, contra el presupuesto mensual que ya existe en Finanzas
→ Budget (financial_budget.marketing_budget / google_ads_budget).

El presupuesto mensual se prorratea a "lo que toca gastado a esta altura
del período" (misma idea que el prorrateo del forecast de ventas en
sales_comparison.py) para que la comparación sea justa en cualquier día
del mes, no solo al cierre. Para la semana se deriva primero una tasa
semanal típica del presupuesto mensual (presupuesto × 7 / días del mes,
mismo criterio que ya usa `_week_budget_fallback` en el forecast-table de
Finanzas) y después se prorratea igual a los días corridos de la semana.

Los montos de marketing_costs_daily y google_ads_performance ya vienen
netos de IVA (ver el comentario de _strip_iva_from_pnl_days en
financial_router.py), así que acá no se les aplica ningún ajuste de IVA.
"""
import calendar
import logging
from datetime import date, timedelta
from typing import Dict, Optional

logger = logging.getLogger(__name__)


def _period_start(kind: str, today: date) -> date:
    if kind == "day":
        return today
    if kind == "week":
        return today - timedelta(days=today.weekday())
    return today.replace(day=1)


def _spend_sum(fetcher, d_from: date, d_to: date) -> float:
    if d_from > d_to:
        return 0.0
    try:
        rows = fetcher(d_from, d_to)
    except Exception:
        logger.exception("marketing_comparison: fetch de gasto falló")
        return 0.0
    return sum(float(r.get("amount") or 0) for r in rows)


def _shift_back_year(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


_LABELS = {"day": "Día", "week": "Semana", "month": "Mes"}


def get_marketing_comparison(today: Optional[date] = None) -> Dict[str, Dict]:
    today = today or date.today()
    from app.booking.financial_router import (
        _get_marketing_costs_range,
        _get_google_ads_costs_range,
        _get_budget,
    )

    budget = _get_budget(today.year, today.month)
    meta_month_budget = float(budget.get("marketing_budget") or 0)
    google_month_budget = float(budget.get("google_ads_budget") or 0)
    days_in_month = calendar.monthrange(today.year, today.month)[1]

    out: Dict[str, Dict] = {}
    for kind in ("day", "week", "month"):
        start = _period_start(kind, today)
        elapsed = (today - start).days + 1
        total_days = 1 if kind == "day" else (7 if kind == "week" else days_in_month)
        frac = max(0.0, min(1.0, elapsed / total_days))

        if kind == "day":
            meta_full = (meta_month_budget / days_in_month) if days_in_month else 0.0
            google_full = (google_month_budget / days_in_month) if days_in_month else 0.0
        elif kind == "week":
            meta_full = (meta_month_budget * 7 / days_in_month) if days_in_month else 0.0
            google_full = (google_month_budget * 7 / days_in_month) if days_in_month else 0.0
        else:
            meta_full = meta_month_budget
            google_full = google_month_budget

        meta_actual = _spend_sum(_get_marketing_costs_range, start, today)
        google_actual = _spend_sum(_get_google_ads_costs_range, start, today)
        meta_budget = (meta_full * frac) if meta_full > 0 else None
        google_budget = (google_full * frac) if google_full > 0 else None

        ly_start, ly_end = _shift_back_year(start), _shift_back_year(today)
        meta_last_year = _spend_sum(_get_marketing_costs_range, ly_start, ly_end)
        google_last_year = _spend_sum(_get_google_ads_costs_range, ly_start, ly_end)

        out[kind] = {
            "label": _LABELS[kind],
            "meta_actual": round(meta_actual),
            "meta_last_year": round(meta_last_year),
            "meta_budget": round(meta_budget) if meta_budget is not None else None,
            "google_actual": round(google_actual),
            "google_last_year": round(google_last_year),
            "google_budget": round(google_budget) if google_budget is not None else None,
            "total_actual": round(meta_actual + google_actual),
            "total_last_year": round(meta_last_year + google_last_year),
            "total_budget": (
                round((meta_budget or 0) + (google_budget or 0))
                if (meta_budget is not None or google_budget is not None) else None
            ),
        }
    return out
