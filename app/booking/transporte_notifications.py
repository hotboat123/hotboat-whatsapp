"""Day-before reminder when a reservation has a transport/traslado extra but
no `transportista` assigned yet — so a driver is never missing on arrival day
just because nobody noticed the reservation needed one."""
import logging
from datetime import date, timedelta
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

from app.db.connection import get_connection

logger = logging.getLogger(__name__)

CHILE_TZ = ZoneInfo("America/Santiago")
ADMIN_NOTIFICATION_EMAIL = "hotboatnotification@gmail.com"

_TRANSPORT_HINTS = ("traslado", "transporte", "transfer")


def _send(to: str, subject: str, html: str) -> None:
    from app.config import get_settings
    from app.email.send_email import send_email

    settings = get_settings()
    from_addr = (
        getattr(settings, "resend_from_confirmations", "")
        or getattr(settings, "email_from", "")
        or "noreply@reservas.hotboat.cl"
    ).strip()

    result = send_email(
        to=to,
        subject=subject,
        html=html,
        from_address=from_addr,
        trigger="transportista_reminder",
    )
    if not result["sent"]:
        logger.warning("transporte_notifications: send failed: %s", result["reason"])


def _has_transporte_extra(extras_json: Any) -> bool:
    """Mirrors the key/name matching used by admin-bookings.html's
    defaultExtraIcon()/_reservaTieneTransporte() and content_router.py's
    icon helper — handles both the canonical {key:{...}} dict saved by the
    admin panel and the raw list/{"extras":[...]} wrapper a web/bot booking
    stores before anyone has ever opened it in the admin panel (see
    _normalize_extras_to_dict() in admin_router.py)."""
    from app.booking.admin_router import _normalize_extras_to_dict

    flat = _normalize_extras_to_dict(extras_json)
    for key, val in flat.items():
        name = (val.get("name") if isinstance(val, dict) else "") or ""
        haystack = f"{key} {name}".lower()
        if any(hint in haystack for hint in _TRANSPORT_HINTS):
            return True
    return False


def get_bookings_needing_transportista(fecha: date) -> List[Dict[str, Any]]:
    """Bookings on `fecha` that have a transport extra and no transportista
    assigned yet (blank/NULL — the column defaults to '' once created)."""
    out: List[Dict[str, Any]] = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS transportista TEXT DEFAULT ''
            """)
            conn.commit()
            cur.execute("""
                SELECT id, nombre_cliente, telefono, fecha, hora, extras_json,
                       COALESCE(transportista, '') AS transportista
                FROM all_appointments
                WHERE fecha = %s
                  AND status NOT IN ('cancelled', 'cancelada')
            """, (fecha,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        if r["transportista"].strip():
            continue
        if _has_transporte_extra(r["extras_json"]):
            out.append(r)
    return out


def send_transportista_reminder_email(bookings: List[Dict[str, Any]], fecha: date) -> None:
    fecha_fmt = fecha.strftime("%d/%m/%Y")
    rows_html = "".join(f"""
        <tr>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{b.get('nombre_cliente') or '-'}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{str(b.get('hora') or '')[:5]}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{b.get('telefono') or '-'}</td>
        </tr>""" for b in bookings)

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto">
      <h2 style="color:#c0392b">🚐 Falta asignar transportista — mañana {fecha_fmt}</h2>
      <p>Estas reservas de mañana tienen transporte contratado y todavía no tienen
      a nadie asignado para llevarlas:</p>
      <table style="border-collapse:collapse;width:100%">
        <thead>
          <tr style="background:#f5f5f5;text-align:left">
            <th style="padding:8px 12px">Cliente</th>
            <th style="padding:8px 12px">Hora</th>
            <th style="padding:8px 12px">Teléfono</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      <p style="color:#888;font-size:13px;margin-top:16px">
        Asigna a quién transporta desde el resumen de cada reserva en el panel admin.
      </p>
    </div>"""

    subject = f"🚐 Falta transportista — {len(bookings)} reserva(s) de mañana ({fecha_fmt})"
    _send(ADMIN_NOTIFICATION_EMAIL, subject, html)


def run_transportista_reminder_sweep() -> Dict[str, Any]:
    """Runs once daily (the evening before). No longer called by its own
    scheduler (folded into the 21:00 evening digest — see
    app/booking/daily_digest_email.py); kept for the admin panel's manual
    "send now" trigger."""
    from datetime import datetime
    tomorrow = (datetime.now(CHILE_TZ) + timedelta(days=1)).date()
    result: Dict[str, Any] = {"checked": tomorrow.isoformat(), "sent": 0, "missing": 0}
    try:
        bookings = get_bookings_needing_transportista(tomorrow)
        result["missing"] = len(bookings)
        if bookings:
            send_transportista_reminder_email(bookings, tomorrow)
            result["sent"] = 1
    except Exception as e:
        logger.error("run_transportista_reminder_sweep: %s", e)
        result["error"] = str(e)
    return result
