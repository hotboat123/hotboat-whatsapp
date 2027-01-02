"""Two consolidated admin digest emails (morning + evening) that replace
what used to be 6 separate daily emails scattered across 08:00, 09:00 (x2),
18:00, 21:00 (x2) and 22:00 Santiago time. T&C signatures are deliberately
NOT part of either digest — the owner wants those as their own separate
per-booking emails at 09:00 (see _run_signature_summary_scheduler in
main.py). Each section below reuses the same data-fetching function the
old standalone email used (no query duplication) and renders a compact
fragment; a section that has nothing to show simply returns None so the
digest shrinks instead of padding itself with empty tables. One section
failing (DB hiccup, missing Meta Ads data, etc.) is swallowed and logged
so it never takes the rest of the digest down with it."""
import logging
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

CHILE_TZ = ZoneInfo("America/Santiago")
_FALLBACK_TO = "hotboatnotification@gmail.com"


def _recipients(settings) -> list:
    raw = (getattr(settings, "notification_emails", "") or "").strip()
    if raw:
        return [e.strip() for e in raw.split(",") if e.strip()]
    return [_FALLBACK_TO]


def _from_addr(settings) -> str:
    return (
        (getattr(settings, "resend_from_confirmations", "") or "").strip()
        or (getattr(settings, "email_from", "") or "").strip()
        or "onboarding@resend.dev"
    )


def _fmt_clp(v) -> str:
    try:
        return f"${int(float(v or 0)):,}".replace(",", ".")
    except Exception:
        return "$0"


def _fmt_hora(v) -> str:
    return str(v or "")[:5]


def _section(icon: str, title: str, body_html: str, note: str = "") -> str:
    note_html = f'<p style="margin:6px 0 0;color:#64748b;font-size:12px">{note}</p>' if note else ""
    return f"""
<tr><td style="padding:0 24px 22px">
  <div style="background:#131c2e;border-radius:12px;border:1px solid #1e2d45;padding:18px 20px">
    <h3 style="margin:0 0 12px;color:#f1f5f9;font-size:15px;font-weight:700">{icon} {title}</h3>
    {body_html}
    {note_html}
  </div>
</td></tr>"""


def _simple_table(headers: list, rows: list) -> str:
    th = "".join(f'<th style="padding:6px 8px;text-align:left;color:#64748b;font-size:10px;text-transform:uppercase;border-bottom:1px solid #1e2d45">{h}</th>' for h in headers)
    trs = "".join(
        "<tr>" + "".join(f'<td style="padding:7px 8px;border-bottom:1px solid #1e2d45;color:#e2e8f0;font-size:13px">{c}</td>' for c in r) + "</tr>"
        for r in rows
    )
    return f'<table width="100%" cellspacing="0" style="border-collapse:collapse"><tr>{th}</tr>{trs}</table>'


def _digest_wrapper(title: str, subtitle: str, sections_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#0b1120;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#0b1120;padding:24px 0">
<tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:620px">
<tr><td style="padding:4px 24px 20px">
  <h1 style="margin:0;color:#f8fafc;font-size:20px;font-weight:800">{title}</h1>
  <p style="margin:4px 0 0;color:#64748b;font-size:13px">{subtitle}</p>
</td></tr>
{sections_html}
<tr><td style="padding:4px 24px 20px;text-align:center;color:#475569;font-size:11px">
  HotBoat Chile · resumen automático
</td></tr>
</table>
</td></tr></table>
</body></html>"""


# ── Morning sections ──────────────────────────────────────────────────────────

def _pagos_summary(pagos) -> str:
    if not pagos:
        return "sin pagos registrados"
    parts = []
    for p in pagos:
        if not isinstance(p, dict):
            continue
        monto = _fmt_clp(p.get("amount"))
        metodo = (p.get("method") or "-").strip()
        estado = (p.get("status") or "-").strip()
        parts.append(f"{monto} vía {metodo} ({estado})")
    return "; ".join(parts) if parts else "sin pagos registrados"


def _build_today_bookings_section(today: date) -> Optional[str]:
    from app.db.connection import get_connection
    from app.booking.booking_email import _extras_summary_html
    from app.booking.db import get_confirmed_repeat_contacts, is_repeat_customer
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT nombre_cliente, hora, num_personas, ingreso_total, telefono,
                           extras_json, observaciones, COALESCE(pagos, '[]'::jsonb) AS pagos, email
                    FROM all_appointments
                    WHERE fecha = %s AND status = 'confirmed'
                    ORDER BY hora ASC NULLS LAST
                """, (today.isoformat(),))
                rows = cur.fetchall()
        repeat_phones, repeat_emails = get_confirmed_repeat_contacts()
        n = len(rows)
        total_pax = sum(int(r[2] or 0) for r in rows)
        total_rev = sum(float(r[3] or 0) for r in rows)
        summary = f'<p style="margin:0 0 10px;color:#94a3b8;font-size:13px">{n} reserva(s) · {total_pax} personas · {_fmt_clp(total_rev)}</p>'
        if not rows:
            body = summary + '<p style="color:#94a3b8;font-size:13px;margin:0">😴 No hay reservas para hoy.</p>'
        else:
            table_rows = [
                [_fmt_hora(r[1]),
                 ("🔁 " if is_repeat_customer(r[4], r[8], repeat_phones, repeat_emails) else "") + (r[0] or "-"),
                 r[2] or "-", _fmt_clp(r[3]), r[4] or "-",
                 _extras_summary_html(r[5]) or "-"]
                for r in rows
            ]
            body = summary + _simple_table(["Hora", "Cliente", "Pax", "Total", "Teléfono", "Detalle"], table_rows)
            if any(is_repeat_customer(r[4], r[8], repeat_phones, repeat_emails) for r in rows):
                body += '<p style="margin:6px 0 0;color:#fbbf24;font-size:11px">🔁 = cliente recurrente (tiene otra reserva confirmada)</p>'

            detail_items = ""
            for r in rows:
                nombre, hora, extras_json, obs, pagos, email = r[0], r[1], r[5], r[6], r[7], r[8]
                extras_html = _extras_summary_html(extras_json)
                obs_html = f'<div style="margin-top:2px;color:#fbbf24">📝 {obs}</div>' if obs else ""
                repeat_html = (
                    '<div style="margin-top:2px;color:#f5c842;font-size:12px;font-weight:700">🔁 Cliente recurrente</div>'
                    if is_repeat_customer(r[4], email, repeat_phones, repeat_emails) else ""
                )
                detail_items += f"""
                <div style="padding:10px 0;border-bottom:1px solid #1e2d45">
                  <div style="color:#f1f5f9;font-size:13px;font-weight:700">{_fmt_hora(hora)} · {nombre or "-"}</div>
                  {repeat_html}
                  <div style="margin-top:3px;color:#94a3b8;font-size:12px">💳 {_pagos_summary(pagos)}</div>
                  {f'<div style="margin-top:3px">{extras_html}</div>' if extras_html else ""}
                  {obs_html}
                </div>"""
            body += f"""
            <div style="margin-top:14px">
              <p style="margin:0 0 4px;color:#64748b;font-size:11px;text-transform:uppercase;letter-spacing:.04em">Detalle de pagos y extras</p>
              {detail_items}
            </div>"""
        return _section("📅", f"Reservas de hoy ({today.strftime('%d/%m')})", body)
    except Exception as e:
        logger.error("daily_digest: today_bookings section failed: %s", e)
        return None


def _build_yesterday_section(yesterday: date) -> Optional[str]:
    from app.db.connection import get_connection
    weekday_es = {"Monday": "Lunes", "Tuesday": "Martes", "Wednesday": "Miércoles",
                  "Thursday": "Jueves", "Friday": "Viernes", "Saturday": "Sábado", "Sunday": "Domingo"}
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT nombre_cliente, hora, num_personas, ingreso_total,
                           ciudad_origen, como_supieron
                    FROM all_appointments
                    WHERE fecha = %s AND status = 'confirmed'
                    ORDER BY hora ASC NULLS LAST
                """, (yesterday.isoformat(),))
                rows = cur.fetchall()
        n = len(rows)
        total_pax = sum(int(r[2] or 0) for r in rows)
        total_rev = sum(float(r[3] or 0) for r in rows)
        n_alerts = sum(1 for r in rows if not r[4] or not r[5])
        summary = f'<p style="margin:0 0 10px;color:#94a3b8;font-size:13px">{n} reserva(s) · {total_pax} personas · {_fmt_clp(total_rev)}</p>'
        alert_html = (
            f'<p style="margin:0 0 10px;color:#f87171;font-size:13px;font-weight:700">🚨 {n_alerts} con datos incompletos (ciudad/cómo nos conoció)</p>'
            if n_alerts else ""
        )
        if not rows:
            body = summary + '<p style="color:#94a3b8;font-size:13px;margin:0">Sin reservas el día anterior.</p>'
        else:
            table_rows = [[_fmt_hora(r[1]), r[0] or "-", r[2] or "-", _fmt_clp(r[3])] for r in rows]
            body = summary + alert_html + _simple_table(["Hora", "Cliente", "Pax", "Total"], table_rows)
        weekday_name = weekday_es.get(yesterday.strftime("%A"), yesterday.strftime("%A"))
        return _section("📋", f"Resumen de ayer ({weekday_name} {yesterday.strftime('%d/%m')})", body)
    except Exception as e:
        logger.error("daily_digest: yesterday section failed: %s", e)
        return None


def _build_weekly_section(today: date) -> Optional[str]:
    """Only meaningful on Mondays (mirrors the old send_weekly_summary_email
    schedule) — caller decides whether to include it."""
    from app.db.connection import get_connection
    week_end = today - timedelta(days=1)
    week_start = today - timedelta(days=7)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT COUNT(*), COALESCE(SUM(NULLIF(num_personas,'')::integer),0), COALESCE(SUM(ingreso_total),0)
                    FROM all_appointments
                    WHERE fecha BETWEEN %s AND %s AND status = 'confirmed'
                """, (week_start, week_end))
                n, pax, rev = cur.fetchone()
        body = f'<p style="margin:0;color:#94a3b8;font-size:13px">{n} reserva(s) · {pax} personas · {_fmt_clp(rev)} en la semana</p>'
        return _section("📆", f"Semana {week_start.strftime('%d/%m')}–{week_end.strftime('%d/%m')}", body)
    except Exception as e:
        logger.error("daily_digest: weekly section failed: %s", e)
        return None


def _build_marketing_section(yesterday: date) -> Optional[str]:
    from app.db.connection import get_connection
    from app.meta.daily_report import generate_report
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                report = generate_report(cur, yesterday)
        return _section("📊", "Resultados de marketing (Meta Ads, ayer)", report["html"])
    except Exception as e:
        logger.error("daily_digest: marketing section failed: %s", e)
        return None


def _build_low_stock_section() -> Optional[str]:
    from app.db.connection import get_connection
    from app.booking.stock_router import _check_low_stock
    try:
        with get_connection() as conn:
            alerts = _check_low_stock(conn)
        if not alerts:
            body = '<p style="margin:0;color:#94a3b8;font-size:13px">✅ Todo el stock está sobre el mínimo.</p>'
            return _section("📦", "Stock", body)
        table_rows = [[a["name"], f"{a['current_stock']} {a['unit']}", f"{a['min_stock']} {a['unit']}"] for a in alerts]
        body = _simple_table(["Producto", "Stock actual", "Mínimo"], table_rows)
        return _section("⚠️", f"Stock bajo mínimo ({len(alerts)})", body)
    except Exception as e:
        logger.error("daily_digest: low_stock section failed: %s", e)
        return None


def _build_tabla_shortfall_section() -> Optional[str]:
    from app.booking.stock_router import check_and_alert_tabla_ingredients
    try:
        result = check_and_alert_tabla_ingredients(send_email_alert=False)
        shortfalls = result.get("shortfalls") or []
        if not shortfalls:
            return None
        table_rows = [[s["ingredient"], f"{s['current']} {s['unit']}", f"{s['needed']} {s['unit']}", f"-{s['falta']} {s['unit']}"] for s in shortfalls]
        body = _simple_table(["Ingrediente", "Stock", "Necesario", "Falta"], table_rows)
        return _section("🥗", "Ingredientes insuficientes para tablas de hoy", body,
                        note=f"{result.get('bookings_with_tabla', 0)} reserva(s) con tabla hoy")
    except Exception as e:
        logger.error("daily_digest: tabla_shortfall section failed: %s", e)
        return None


# ── Evening sections ──────────────────────────────────────────────────────────

def _build_transportista_section(tomorrow: date) -> Optional[str]:
    from app.booking.transporte_notifications import get_bookings_needing_transportista
    try:
        bookings = get_bookings_needing_transportista(tomorrow)
        if not bookings:
            return None
        table_rows = [[b.get("nombre_cliente") or "-", _fmt_hora(b.get("hora")), b.get("telefono") or "-"] for b in bookings]
        body = _simple_table(["Cliente", "Hora", "Teléfono"], table_rows)
        return _section("🚐", f"Falta transportista — mañana ({tomorrow.strftime('%d/%m')})", body)
    except Exception as e:
        logger.error("daily_digest: transportista section failed: %s", e)
        return None


def _build_tabla_missing_section(tomorrow: date) -> Optional[str]:
    from app.booking.tabla_router import get_bookings_missing_tabla_selection
    try:
        bookings = get_bookings_missing_tabla_selection(tomorrow)
        if not bookings:
            return None
        table_rows = [[b.get("nombre_cliente") or "-", _fmt_hora(b.get("hora")), b.get("telefono") or "-"] for b in bookings]
        body = _simple_table(["Cliente", "Hora", "Teléfono"], table_rows)
        return _section("🧺", f"Falta elegir tabla — mañana ({tomorrow.strftime('%d/%m')})", body,
                         note="El cliente todavía no terminó de elegir los ingredientes de su tabla.")
    except Exception as e:
        logger.error("daily_digest: tabla_missing section failed: %s", e)
        return None


def _build_pending_video_section() -> Optional[str]:
    from app.booking.post_visit_check_email import get_bookings_with_pending_video
    try:
        bookings = get_bookings_with_pending_video(lookback_days=7)
        if not bookings:
            return None
        table_rows = [[b.get("customer_name") or "-", str(b.get("fecha") or "")[:10], _fmt_hora(b.get("hora")), b.get("booking_ref") or "-"] for b in bookings]
        body = _simple_table(["Cliente", "Fecha", "Hora", "Ref"], table_rows)
        return _section("🎥", f"Videos pendientes de enviar ({len(bookings)})", body)
    except Exception as e:
        logger.error("daily_digest: pending_video section failed: %s", e)
        return None


def _build_whatsapp_digest_section(today: date) -> Optional[str]:
    from app.whatsapp.daily_digest import _conversations_for_day, _phones_with_confirmed_booking, _classify_with_llm, _EXCLUDED_LEAD_STATUSES, _wa_link, _popeye_link
    try:
        conversations = _conversations_for_day(today)
        open_phones = [p for p, c in conversations.items() if c.get("lead_status") not in _EXCLUDED_LEAD_STATUSES and c["turns"]]
        booked = _phones_with_confirmed_booking(open_phones)
        candidates = [conversations[p] for p in open_phones if p not in booked]
        if not candidates:
            return None
        flagged = _classify_with_llm(candidates)
        if not flagged:
            return None
        by_phone = {c["phone"]: c for c in candidates}
        rows_html = ""
        for f in flagged:
            c = by_phone.get(f.get("phone"))
            if not c:
                continue
            urgency = f.get("urgency")
            badge_bg, badge_color, badge_txt = ("#3b1118", "#f87171", "🔥 alta") if urgency == "alta" else ("#3a2a0f", "#fbbf24", "🟡 media")
            rows_html += f"""
            <div style="border-bottom:1px solid #1e2d45;padding:10px 0">
              <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
                <strong style="color:#f1f5f9;font-size:14px">{c.get('name') or 'Sin nombre'}</strong>
                <span style="background:{badge_bg};color:{badge_color};border-radius:12px;padding:2px 10px;font-size:11px;font-weight:700">{badge_txt}</span>
              </div>
              <div style="color:#94a3b8;font-size:13px;margin-bottom:6px">{f.get('reason') or '-'}</div>
              <a href="{_popeye_link(f.get('phone'))}" style="color:#38bdf8;font-size:12px;margin-right:12px">🦜 Popeye</a>
              <a href="{_wa_link(f.get('phone'))}" style="color:#38bdf8;font-size:12px">💬 WhatsApp</a>
            </div>"""
        return _section("📲", f"WhatsApp cerca de cerrar ({len(flagged)})", rows_html,
                         note=f"{len(candidates)} conversación(es) sin reserva revisadas")
    except Exception as e:
        logger.error("daily_digest: whatsapp section failed: %s", e)
        return None


def _pct_vs_actual(actual: float, ref: Optional[float]) -> Optional[float]:
    if not ref:
        return None
    return (actual / ref - 1) * 100


def _pct_badge(pct: Optional[float]) -> str:
    if pct is None:
        return '<span style="color:#475569;font-size:10px">—</span>'
    color = "#4ade80" if pct >= 0 else "#f87171"
    arrow = "▲" if pct >= 0 else "▼"
    return f'<span style="color:{color};font-size:10px;font-weight:700">{arrow} {abs(pct):.0f}%</span>'


def _build_sales_comparison_section() -> Optional[str]:
    """Venta acumulada de semana/mes/año vs. año anterior, budget (año
    anterior +20%) y forecast (editable en Finanzas → Forecast; si no hay
    valor manual se estima con la tendencia reciente). Pedido de Tomás."""
    from app.booking.sales_comparison import get_sales_comparison
    try:
        data = get_sales_comparison()
    except Exception as e:
        logger.error("daily_digest: sales_comparison section failed: %s", e)
        return None

    kinds = ["week", "month", "year"]
    rows = [("actual", "Actual", False), ("last_year", "Año anterior", True),
            ("budget", "Budget", True), ("forecast", "Forecast", True)]

    header = '<th style="padding:6px 8px;text-align:left;color:#64748b;font-size:10px;text-transform:uppercase;border-bottom:1px solid #1e2d45">&nbsp;</th>'
    header += "".join(
        f'<th style="padding:6px 8px;text-align:right;color:#64748b;font-size:10px;text-transform:uppercase;border-bottom:1px solid #1e2d45">{data[k]["label"]}</th>'
        for k in kinds
    )

    body_rows = []
    for field, label, show_pct in rows:
        label_extra = " ✏️" if field == "forecast" and any(data[k].get("forecast_is_manual") for k in kinds) else ""
        cells = []
        for k in kinds:
            val = data[k].get(field)
            amt_html = _fmt_clp(val) if val is not None else "—"
            pct_html = ""
            if show_pct:
                pct = _pct_vs_actual(data[k]["actual"], val)
                pct_html = f'<br>{_pct_badge(pct)}'
            weight = "700" if field == "actual" else "500"
            cells.append(
                f'<td style="padding:7px 8px;text-align:right;border-bottom:1px solid #1e2d45;'
                f'color:#e2e8f0;font-size:13px;font-weight:{weight}">{amt_html}{pct_html}</td>'
            )
        body_rows.append(
            f'<tr><td style="padding:7px 8px;border-bottom:1px solid #1e2d45;color:#94a3b8;font-size:12px">{label}{label_extra}</td>{"".join(cells)}</tr>'
        )

    table = f'<table width="100%" cellspacing="0" style="border-collapse:collapse"><tr>{header}</tr>{"".join(body_rows)}</table>'
    note = ("% = cuánto está Actual arriba/abajo de esa fila. Budget = año anterior +20%. "
            "Forecast editable en Finanzas → Forecast (✏️ = ya tiene un valor cargado a mano).")
    return _section("📊", "Ventas acumuladas", table, note=note)


def _pct_used_badge(pct: Optional[float]) -> str:
    if pct is None:
        return '<span style="color:#475569;font-size:10px">—</span>'
    color = "#f87171" if pct >= 100 else "#4ade80"
    return f'<span style="color:{color};font-size:10px;font-weight:700">{pct:.0f}% usado</span>'


def _build_marketing_comparison_section() -> Optional[str]:
    """Gasto acumulado de la semana/mes en Meta y Google Ads vs. el
    presupuesto mensual cargado en Finanzas → Budget (prorrateado a "lo que
    toca gastado a esta altura del período"). Pedido de Tomás."""
    from app.booking.marketing_comparison import get_marketing_comparison
    try:
        data = get_marketing_comparison()
    except Exception as e:
        logger.error("daily_digest: marketing_comparison section failed: %s", e)
        return None

    kinds = ["day", "week", "month"]
    rows = [("meta_actual", "meta_last_year", "meta_budget", "📘 Meta"),
            ("google_actual", "google_last_year", "google_budget", "🔴 Google"),
            ("total_actual", "total_last_year", "total_budget", "Σ Total")]

    header = '<th style="padding:6px 8px;text-align:left;color:#64748b;font-size:10px;text-transform:uppercase;border-bottom:1px solid #1e2d45">&nbsp;</th>'
    header += "".join(
        f'<th style="padding:6px 8px;text-align:right;color:#64748b;font-size:10px;text-transform:uppercase;border-bottom:1px solid #1e2d45">{data[k]["label"]}</th>'
        for k in kinds
    )

    body_rows = []
    for actual_field, ly_field, budget_field, label in rows:
        actual_cells, ly_cells, budget_cells = [], [], []
        for k in kinds:
            actual_val = data[k].get(actual_field)
            ly_val = data[k].get(ly_field)
            budget_val = data[k].get(budget_field)
            actual_cells.append(
                f'<td style="padding:7px 8px;text-align:right;border-bottom:1px solid #1e2d45;'
                f'color:#e2e8f0;font-size:13px;font-weight:700">{_fmt_clp(actual_val)}</td>'
            )
            ly_pct = _pct_vs_actual(actual_val, ly_val)
            ly_cells.append(
                f'<td style="padding:7px 8px;text-align:right;border-bottom:1px solid #1e2d45;'
                f'color:#94a3b8;font-size:12px">{_fmt_clp(ly_val)}<br>{_pct_badge(ly_pct)}</td>'
            )
            pct = (actual_val / budget_val * 100) if budget_val else None
            budget_html = f'{_fmt_clp(budget_val)}<br>{_pct_used_badge(pct)}' if budget_val is not None else '—'
            budget_cells.append(
                f'<td style="padding:7px 8px;text-align:right;border-bottom:1px solid #1e2d45;'
                f'color:#94a3b8;font-size:12px">{budget_html}</td>'
            )
        body_rows.append(
            f'<tr><td style="padding:7px 8px;color:#e2e8f0;font-size:12px;font-weight:700">{label}</td>{"".join(actual_cells)}</tr>'
        )
        body_rows.append(
            f'<tr><td style="padding:7px 8px;color:#64748b;font-size:11px;padding-left:16px">año anterior</td>{"".join(ly_cells)}</tr>'
        )
        body_rows.append(
            f'<tr><td style="padding:7px 8px;border-bottom:1px solid #1e2d45;color:#64748b;font-size:11px;padding-left:16px">presupuesto</td>{"".join(budget_cells)}</tr>'
        )

    table = f'<table width="100%" cellspacing="0" style="border-collapse:collapse"><tr>{header}</tr>{"".join(body_rows)}</table>'
    note = ("% en \"año anterior\" = cuánto está Actual arriba/abajo de ese gasto. "
            "Presupuesto = el de Finanzas → Budget para este mes, prorrateado a los días corridos "
            "(día/semana: tasa derivada del mes). Sin presupuesto cargado → \"—\".")
    return _section("📣", "Marketing (Meta + Google)", table, note=note)


# ── Senders ────────────────────────────────────────────────────────────────────

def send_morning_digest_email() -> dict:
    from app.config import get_settings
    from app.email.send_email import send_email

    settings = get_settings()
    # Chile-aware — date.today() usa el reloj del servidor (UTC en Railway),
    # que a las horas en que corre este scheduler ya puede estar en el día
    # siguiente al de Chile (ver el mismo bug en send_evening_digest_email).
    today = datetime.now(CHILE_TZ).date()
    yesterday = today - timedelta(days=1)

    builders = [
        _build_today_bookings_section(today),
        _build_sales_comparison_section(),
        _build_marketing_comparison_section(),
        _build_yesterday_section(yesterday),
        _build_pending_video_section(),
        _build_marketing_section(yesterday),
        _build_low_stock_section(),
        _build_tabla_shortfall_section(),
    ]
    if today.weekday() == 0:  # Monday
        builders.insert(5, _build_weekly_section(today))

    sections = [s for s in builders if s]
    html = _digest_wrapper(
        "☀️ Resumen de la mañana",
        f"{today.strftime('%d/%m/%Y')} · HotBoat",
        "".join(sections),
    )
    result = send_email(
        to=_recipients(settings), subject=f"☀️ HotBoat — resumen de la mañana {today.strftime('%d/%m')}",
        html=html, from_address=_from_addr(settings), trigger="morning_digest",
    )
    out = {"sent": result.get("sent"), "sections": len(sections)}
    if result.get("sent"):
        logger.info("morning_digest: sent (%d sections)", len(sections))
    else:
        out["reason"] = result.get("reason")
        logger.error("morning_digest: send error: %s", result.get("reason"))
    return out


def send_evening_digest_email() -> dict:
    from app.config import get_settings
    from app.email.send_email import send_email

    settings = get_settings()
    # Chile-aware — este scheduler corre a las 21:00 Chile, que ya es
    # 00:00 UTC del día siguiente: date.today() (reloj del servidor, UTC en
    # Railway) devolvía el día de mañana de Chile como si fuera "hoy", así
    # que transportista/tabla/whatsapp miraban un día más adelante de lo
    # debido y casi siempre salían vacíos (video pendiente no se vio
    # afectado porque ya calculaba su propia fecha Chile-aware aparte).
    today = datetime.now(CHILE_TZ).date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    sections = [s for s in [
        _build_today_bookings_section(today),
        _build_sales_comparison_section(),
        _build_marketing_comparison_section(),
        _build_whatsapp_digest_section(today),
        _build_pending_video_section(),
        _build_transportista_section(tomorrow),
        _build_tabla_missing_section(tomorrow),
        _build_marketing_section(yesterday),
        _build_low_stock_section(),
    ] if s]

    html = _digest_wrapper(
        "🌙 Resumen de la noche",
        f"{today.strftime('%d/%m/%Y')} · HotBoat",
        "".join(sections),
    )
    result = send_email(
        to=_recipients(settings), subject=f"🌙 HotBoat — resumen de la noche {today.strftime('%d/%m')}",
        html=html, from_address=_from_addr(settings), trigger="evening_digest",
    )
    out = {"sent": result.get("sent"), "sections": len(sections)}
    if result.get("sent"):
        logger.info("evening_digest: sent (%d sections)", len(sections))
    else:
        out["reason"] = result.get("reason")
        logger.error("evening_digest: send error: %s", result.get("reason"))
    return out
