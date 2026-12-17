"""Post-visit data-completeness check — sent ~1h after a booking ends (3h
after it starts, assuming a 2h experience), asking whether the operator
filled in the reservation's post-visit summary: payment/method, how many
people actually came, where they're from, how they heard about HotBoat,
what type of group it was, and whether the video was sent. These all live
on the reservation's edit modal in admin-bookings.html (fields: pagos,
num_adultos/num_ninos, ciudad_origen, como_supieron, categoria_clientes,
quien_atendio, video_estado) but nothing reminds the operator to fill
them in after the fact — this sweep does.

A second reminder (run_post_visit_check_reminder_sweep) fires ~3h after the
first one (5h after start / 3h after the experience ends) and resends the
same email, but only if the summary is still incomplete."""
import logging

logger = logging.getLogger(__name__)

ADMIN_NOTIFICATION_EMAIL = "hotboatnotification@gmail.com"
GOOGLE_REVIEW_URL = "https://maps.app.goo.gl/jVYVHRzekkmFRjEH7"
# Same link booking_email.py's existing customer-facing follow-up email uses.
TRIPADVISOR_REVIEW_URL = "https://www.tripadvisor.cl/UserReviewEdit-g294297-d33038747-HotBoat-Pucon_Araucania_Region.html"

REVIEW_PLATFORMS = {
    "google": {"label": "Google", "url": GOOGLE_REVIEW_URL, "color": "#25D366"},
    "tripadvisor": {"label": "TripAdvisor", "url": TRIPADVISOR_REVIEW_URL, "color": "#34e0a1"},
}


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
        trigger="post_visit_check",
    )
    if not result["sent"]:
        logger.warning("post_visit_check_email: send failed: %s", result["reason"])


def _fmt_date(d) -> str:
    if not d:
        return "-"
    try:
        parts = str(d).split("-")
        if len(parts) == 3:
            return f"{parts[2]}/{parts[1]}/{parts[0]}"
    except Exception:
        pass
    return str(d)


def _parse_pagos(raw) -> list:
    import json as _json
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except Exception:
            return []
    return raw if isinstance(raw, list) else []


def _check_items(booking: dict) -> list:
    """Returns [{label, ok, detail}] — one row per thing the operator should
    fill in after the visit."""
    pagos = _parse_pagos(booking.get("pagos"))
    paid_total = sum(float(p.get("amount") or 0) for p in pagos)
    has_method = any((p.get("method") or "").strip() for p in pagos if float(p.get("amount") or 0) > 0)
    owed_total = float(booking.get("ingreso_total") or 0)
    missing_amount = owed_total - paid_total
    # Same comparison as pagoBadge() in admin-bookings.html: fully ok only when
    # what's registered covers the full ingreso_total, not just "something was paid".
    pago_ok = paid_total > 0 and has_method and missing_amount <= 0

    adultos = booking.get("num_adultos")
    ninos = booking.get("num_ninos")
    asistencia_ok = bool(adultos) or bool(ninos)

    ciudad_ok = bool((booking.get("ciudad_origen") or "").strip())
    como_supo_ok = bool((booking.get("como_supieron") or "").strip())
    categoria_ok = bool((booking.get("categoria_clientes") or "").strip())
    atendio_ok = bool((booking.get("quien_atendio") or "").strip())
    video_estado = (booking.get("video_estado") or "").strip()
    video_ok = video_estado in ("no_necesario", "enviado", "enviado_editado")
    video_detail = {
        "no_necesario": "no es necesario",
        "enviado": "se enviaron los videos",
        "enviado_editado": "se enviaron los videos y el video editado",
    }.get(video_estado, "no registrado")

    if paid_total <= 0:
        pago_detail = "sin pagos registrados"
    elif missing_amount > 0:
        pago_detail = f"${paid_total:,.0f} de ${owed_total:,.0f} — faltan ${missing_amount:,.0f}".replace(",", ".")
    elif not has_method:
        pago_detail = f"${paid_total:,.0f} registrado, sin método de pago".replace(",", ".")
    else:
        pago_detail = f"${paid_total:,.0f} registrado".replace(",", ".")

    return [
        {"label": "Pago y método de pago", "ok": pago_ok, "detail": pago_detail},
        {"label": "Nº de personas que vinieron", "ok": asistencia_ok,
         "detail": f"{adultos or 0} adultos, {ninos or 0} niños" if asistencia_ok else "no registrado"},
        {"label": "Ciudad de origen", "ok": ciudad_ok, "detail": booking.get("ciudad_origen") or "no registrado"},
        {"label": "Cómo supieron de HotBoat", "ok": como_supo_ok, "detail": booking.get("como_supieron") or "no registrado"},
        {"label": "Tipo de grupo", "ok": categoria_ok, "detail": booking.get("categoria_clientes") or "no registrado"},
        {"label": "Quién los atendió", "ok": atendio_ok, "detail": booking.get("quien_atendio") or "no registrado"},
        {"label": "¿Se envió el video?", "ok": video_ok, "detail": video_detail},
    ]


def build_review_request_message(first_name: str, platform: str = "google") -> str:
    """Builds the text prefilled into both the Popeye (admin WhatsApp panel)
    and personal (wa.me) review-request buttons, so both ask for the same
    thing."""
    fn = (first_name or "").strip() or "!"
    plat = REVIEW_PLATFORMS.get(platform, REVIEW_PLATFORMS["google"])
    return (
        f"Hola {fn}! 🚤 Soy Tomás de HotBoat. Esperamos que hayan disfrutado mucho la experiencia 💛 "
        f"Si les gustó, nos ayudaría muchísimo que nos dejaran una reseña en {plat['label']} — nos sirve un montón: "
        f"{plat['url']}\n\n¡Muchas gracias!"
    )


def _review_request_buttons_html(booking: dict) -> str:
    """Review-request buttons, one pair (Popeye / personal WhatsApp) per
    platform. Nothing in the booking data tells us whether the customer
    actually enjoyed it, so these are one-tap prompts for the operator
    rather than an automated send — nothing sends on its own either way.

    - "Popeye" deep-links into the admin panel's own WhatsApp tab
      (admin-bookings.html -> the Kia-Ai /chat iframe, app.js's
      ?phone=&prefill= handling) with the message typed into the compose
      box, ready for the operator to review and hit Send themselves from
      that same business-number chat — not an automatic backend send.
    - "Personal" is a plain wa.me link, opened by hand from the operator's
      own WhatsApp app instead.
    """
    import urllib.parse
    phone = (booking.get("customer_phone") or "").replace("+", "").replace(" ", "").replace("-", "")
    if not phone:
        return ""
    first_name = (booking.get("customer_name") or "").strip().split(" ")[0]

    rows = []
    for platform, plat in REVIEW_PLATFORMS.items():
        msg = build_review_request_message(first_name, platform)
        wa_link = f"https://wa.me/{phone}?text={urllib.parse.quote(msg)}"
        popeye_link = f"https://whatsapp.hotboat.cl/?phone={urllib.parse.quote(phone)}&prefill={urllib.parse.quote(msg)}"
        rows.append(f"""
    <div style="margin-bottom:12px">
      <div style="color:#666;font-size:13px;margin-bottom:8px">🌟 Pedir reseña en {plat['label']}</div>
      <a href="{popeye_link}" style="display:inline-block;margin:0 8px 8px 0;background:{plat['color']};color:#fff;text-decoration:none;
         padding:10px 16px;border-radius:8px;font-size:13px;font-weight:700">🦜 Abrir en Popeye (app)</a>
      <a href="{wa_link}" style="display:inline-block;margin:0 8px 8px 0;background:#128C7E;color:#fff;text-decoration:none;
         padding:10px 16px;border-radius:8px;font-size:13px;font-weight:700">💬 Enviar por mi WhatsApp personal</a>
    </div>""")

    return f"""
  <div style="margin-top:20px;padding-top:16px;border-top:1px solid #eee">
    <div style="color:#999;font-size:11px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:10px">Envío manual — no sabemos si quedaron contentos</div>
    {''.join(rows)}
  </div>"""


def send_post_visit_check_notification(booking: dict, is_reminder: bool = False) -> None:
    ref = booking.get("booking_ref") or "-"
    name = booking.get("customer_name") or "-"
    bdate = _fmt_date(booking.get("booking_date"))
    btime = str(booking.get("booking_time") or "")[:5]

    items = _check_items(booking)
    missing = [it for it in items if not it["ok"]]
    complete = not missing

    rows_html = "".join(
        f"""<tr>
          <td style="padding:8px 6px;border-bottom:1px solid #eee;font-size:14px">
            {'✅' if it['ok'] else '❌'} {it['label']}
          </td>
          <td style="padding:8px 6px;border-bottom:1px solid #eee;font-size:13px;color:{'#2e7d32' if it['ok'] else '#c62828'}">
            {it['detail']}
          </td>
        </tr>"""
        for it in items
    )

    status_color = "#2e7d32" if complete else "#c62828"
    status_bg = "#e8f5e9" if complete else "#ffebee"
    status_text = "✅ Resumen completo" if complete else f"⚠️ Faltan {len(missing)} de {len(items)} campos"

    reminder_prefix = "🔁 Recordatorio — " if is_reminder else ""
    subject = f"{reminder_prefix}📋 Resumen post-reserva — {ref} ({'completo' if complete else f'{len(missing)} pendientes'})"
    html = f"""
<!DOCTYPE html>
<html lang="es">
<head><meta charset="UTF-8">
<style>
  body{{font-family:Arial,sans-serif;background:#f4f4f4;margin:0;padding:20px}}
  .card{{background:#fff;border-radius:12px;max-width:600px;margin:auto;padding:28px;box-shadow:0 2px 8px rgba(0,0,0,.1)}}
  h2{{color:#1a1a2e;margin:0 0 6px}}
  .sub{{color:#666;font-size:14px;margin-bottom:16px}}
  .status{{display:inline-block;background:{status_bg};color:{status_color};border-radius:20px;
           padding:5px 16px;font-size:13px;font-weight:700;margin-bottom:18px}}
  table{{width:100%;border-collapse:collapse}}
  th{{text-align:left;color:#999;font-size:11px;text-transform:uppercase;letter-spacing:.5px;padding:0 6px 8px}}
</style>
</head>
<body>
<div class="card">
  <h2>{'🔁 Recordatorio — ' if is_reminder else ''}📋 Resumen post-reserva</h2>
  <div class="sub">{ref} · {name} · {bdate} {btime}</div>
  <div class="status">{status_text}</div>
  <table>
    <thead><tr><th>Campo</th><th>Valor</th></tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
  {_review_request_buttons_html(booking)}
  <p style="color:#888;font-size:12px;margin-top:18px">HotBoat Chile · aviso automático {'de recordatorio, 3 horas después de terminada la experiencia' if is_reminder else '1 hora después de terminada la experiencia'}</p>
</div>
</body>
</html>
"""
    try:
        _send(ADMIN_NOTIFICATION_EMAIL, subject, html)
        logger.info("post_visit_check sent for %s (%d/%d missing, reminder=%s)", ref, len(missing), len(items), is_reminder)
    except Exception as e:
        logger.error("send_post_visit_check_notification failed for %s: %s", ref, e)


def run_post_visit_check_sweep() -> dict:
    """Check for bookings that started ~3h ago (1h after a 2h experience ends)
    and send the post-visit data-completeness email. Runs every 10 min."""
    from app.booking.db import get_bookings_for_post_visit_check, mark_post_visit_check_notif_sent

    result = {"checked": 0, "sent": 0, "errors": 0}
    try:
        bookings = get_bookings_for_post_visit_check(window_minutes=20, target_minutes_ahead=180)
        result["checked"] = len(bookings)
        for b in bookings:
            ref = b.get("booking_ref", "")
            try:
                send_post_visit_check_notification(b)
                mark_post_visit_check_notif_sent(b["id"])
                result["sent"] += 1
            except Exception as e:
                logger.error("post_visit_check sweep for %s: %s", ref, e)
                result["errors"] += 1
    except Exception as e:
        logger.error("run_post_visit_check_sweep: %s", e)
    return result


def get_bookings_with_pending_video(lookback_days: int = 7) -> list:
    """Bookings from the last `lookback_days` days (today inclusive, Chile
    time) whose video_estado is still blank/NULL — i.e. "pendiente de
    marcar" in the reservation summary. Used by the 22:00 daily sweep
    below, which keeps nagging every night until each one is marked
    'no_necesario'/'enviado'/'enviado_editado', unlike the one-shot
    ~3h/~5h post-visit checks above. Bounded to a recent window so a
    years-old booking from before this field existed never shows up —
    see the 630-row backlog this would otherwise surface, flagged when
    this sweep was first built."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from app.db.connection import get_connection

    today = datetime.now(ZoneInfo("America/Santiago")).date()
    since = today - timedelta(days=lookback_days - 1)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, source, source_id, nombre_cliente AS customer_name, fecha, hora
                FROM all_appointments
                WHERE fecha BETWEEN %s AND %s
                  AND status NOT IN ('cancelled', 'cancelada')
                  AND (video_estado IS NULL OR TRIM(video_estado) = '')
                ORDER BY fecha DESC, hora DESC NULLS LAST
            """, (since, today))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    # all_appointments has no booking_ref column — it's derived the same way
    # admin_router.py's get_reserva() does: hotboat_web bookings use their
    # source_id (HB-xxxx) directly, everything else gets a stable AA-{id}.
    for r in rows:
        if r.get("source") == "hotboat_web" and r.get("source_id"):
            r["booking_ref"] = r["source_id"]
        else:
            r["booking_ref"] = f"AA-{r['id']}"
    return rows


def send_pending_video_daily_notification(bookings: list) -> None:
    rows_html = "".join(f"""
        <tr>
          <td style="padding:8px 6px;border-bottom:1px solid #eee">{b.get('customer_name') or '-'}</td>
          <td style="padding:8px 6px;border-bottom:1px solid #eee">{_fmt_date(b.get('fecha'))}</td>
          <td style="padding:8px 6px;border-bottom:1px solid #eee">{str(b.get('hora') or '')[:5]}</td>
          <td style="padding:8px 6px;border-bottom:1px solid #eee">{b.get('booking_ref') or '-'}</td>
        </tr>""" for b in bookings)

    subject = f"🎥 {len(bookings)} video(s) pendiente(s) de enviar"
    html = f"""
<!DOCTYPE html>
<html lang="es">
<head><meta charset="UTF-8">
<style>
  body{{font-family:Arial,sans-serif;background:#f4f4f4;margin:0;padding:20px}}
  .card{{background:#fff;border-radius:12px;max-width:600px;margin:auto;padding:28px;box-shadow:0 2px 8px rgba(0,0,0,.1)}}
  h2{{color:#1a1a2e;margin:0 0 6px}}
  table{{width:100%;border-collapse:collapse;margin-top:12px}}
  th{{text-align:left;color:#999;font-size:11px;text-transform:uppercase;letter-spacing:.5px;padding:0 6px 8px}}
</style>
</head>
<body>
<div class="card">
  <h2>🎥 Videos pendientes de enviar</h2>
  <div style="color:#666;font-size:14px">Estas reservas todavía están marcadas como "pendiente de marcar" en ¿Se envió el video?:</div>
  <table>
    <thead><tr><th>Cliente</th><th>Fecha</th><th>Hora</th><th>Ref</th></tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
  <p style="color:#888;font-size:12px;margin-top:18px">HotBoat Chile · aviso automático diario 22:00 — se repite cada noche hasta que cada reserva quede marcada</p>
</div>
</body>
</html>
"""
    _send(ADMIN_NOTIFICATION_EMAIL, subject, html)


def run_pending_video_daily_sweep() -> dict:
    """Sends one consolidated email listing every booking still missing
    video_estado, however old, so none go unnoticed. No longer called by
    its own scheduler (folded into the 21:00 evening digest — see
    app/booking/daily_digest_email.py); kept for the admin panel's manual
    "send now" trigger."""
    result = {"checked": 0, "sent": 0}
    try:
        bookings = get_bookings_with_pending_video()
        result["checked"] = len(bookings)
        if bookings:
            send_pending_video_daily_notification(bookings)
            result["sent"] = 1
    except Exception as e:
        logger.error("run_pending_video_daily_sweep: %s", e)
        result["error"] = str(e)
    return result


def run_post_visit_check_reminder_sweep() -> dict:
    """Check for bookings that got the first post-visit check email and
    started ~5h ago (3h after a 2h experience ends) — resend only if the
    summary is still incomplete, since a completed one needs no reminder.
    Runs every 10 min."""
    from app.booking.db import (
        get_bookings_for_post_visit_check_reminder,
        mark_post_visit_check_reminder_sent,
    )

    result = {"checked": 0, "sent": 0, "skipped": 0, "errors": 0}
    try:
        bookings = get_bookings_for_post_visit_check_reminder(window_minutes=20, target_minutes_ahead=300)
        result["checked"] = len(bookings)
        for b in bookings:
            ref = b.get("booking_ref", "")
            try:
                items = _check_items(b)
                if any(not it["ok"] for it in items):
                    send_post_visit_check_notification(b, is_reminder=True)
                    result["sent"] += 1
                else:
                    result["skipped"] += 1
                mark_post_visit_check_reminder_sent(b["id"])
            except Exception as e:
                logger.error("post_visit_check reminder sweep for %s: %s", ref, e)
                result["errors"] += 1
    except Exception as e:
        logger.error("run_post_visit_check_reminder_sweep: %s", e)
    return result
