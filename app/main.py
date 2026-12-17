"""
FastAPI main application - Updated 2026-03-08
"""
from fastapi import FastAPI, Request, Response, HTTPException, Query, UploadFile, Form, Header
from fastapi.responses import JSONResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager
import asyncio
import logging
import httpx

from app.booking.router import router as booking_router
from app.booking.router import _run_visitor_session_closer_scheduler
from app.whatsapp.webhook import (
    run_followup_nudge_scheduler, run_unanswered_alert_scheduler, UNANSWERED_ALERT_MINUTES,
    run_csat_survey_scheduler,
)
from app.booking.admin_router import admin_router
from app.booking.content_router import content_router
from app.booking.signatures_router import signatures_router
from app.booking.stock_router import stock_router
from app.booking.financial_router import financial_router
from app.booking.bot_config_router import bot_config_router, _ensure_tables as _ensure_bot_tables, seed_defaults as seed_bot_defaults
from app.booking.gastos_router import gastos_router, _ensure_tables as _ensure_gastos_tables
from app.booking.flujo_caja_router import flujo_caja_router, _ensure_tables as _ensure_flujo_caja_tables
from app.booking.remuneraciones_router import remuneraciones_router, _ensure_tables as _ensure_remuneraciones_tables
from app.booking.tabla_router import tabla_router, _ensure_tabla_table, _seed_tabla_products, _ensure_catalog_table, _seed_catalog_defaults
from app.booking.reserva_router import reserva_router
from app.booking.link_tracking_router import link_tracking_router
from app.booking.gift_cards_router import gift_cards_router
from app.booking.gyg_router import gyg_router
from app.email.ses_webhook import ses_webhook_router
from app.meta_pixel import apply_meta_pixel_placeholder, is_meta_pixel_enabled
from app.tiktok_pixel import apply_tiktok_pixel_placeholder
from app.gtm import apply_gtm_placeholders
from app.config import get_settings
from app.booking.operator_settings import get_setting as _get_operator_setting
from app.whatsapp.webhook import handle_webhook, verify_webhook
from app.whatsapp.client import whatsapp_client
from app.bot.conversation import ConversationManager
from app.db.queries import get_recent_conversations, get_appointments_between_dates, save_conversation, search_conversations_by_phone, search_messages_in_all_conversations_sync
from app.db.leads import (
    get_or_create_lead, 
    update_lead_status, 
    get_leads_by_status,
    get_conversation_history,
    import_conversation_batch,
    mark_conversation_as_read,
    update_lead_priority,
    update_lead_quality_rating
)
from app.notifications import push_notifier
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pydantic import BaseModel
from typing import List, Optional, Dict

# Chilean timezone
CHILE_TZ = ZoneInfo("America/Santiago")
import os
import re

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Reduce httpx logging noise (403 errors from expired media)
logging.getLogger("httpx").setLevel(logging.WARNING)

# ── In-memory log buffer (last 500 lines, queryable via /api/admin/logs) ──────
from app.log_buffer import install as _install_log_buffer
_install_log_buffer()

# Get settings
settings = get_settings()
if is_meta_pixel_enabled(settings.meta_pixel_id):
    logger.info(
        "Meta Pixel: enabled — HTML pages will include the base code (booking, pagar, chat, firma)."
    )
else:
    import os

    present = [
        k
        for k in ("META_PIXEL_ID", "FACEBOOK_PIXEL_ID", "FB_PIXEL_ID")
        if (os.environ.get(k) or "").strip() != ""
    ]
    if not present:
        msg = (
            "Meta Pixel: disabled — no META_PIXEL_ID / FACEBOOK_PIXEL_ID / FB_PIXEL_ID in "
            "this service's environment (check Railway → correct service + redeploy)."
        )
    else:
        msg = (
            "Meta Pixel: disabled — env var(s) set (%s) but value is not a usable numeric "
            "Pixel ID (copy only the digits from Events Manager; save + redeploy)."
            % ", ".join(present)
        )
    if settings.is_production:
        logger.warning(msg)
    else:
        logger.info(msg)

# ── Session auth ──────────────────────────────────────────────────────────────
import hmac as _hmac, hashlib as _hashlib, secrets as _secrets, time as _time

_SESSION_SECRET: str = ""

def _get_secret() -> str:
    """Return the HMAC secret used to sign/verify login session cookies.

    Must be identical across every replica, or a session created by
    whichever replica handled /api/auth/login fails to verify on any other
    replica that serves the next request — the observed symptom was being
    asked to log in again on almost every navigation once numReplicas > 1.
    settings.session_secret (env var) is preferred; if unset, fall back to
    a value persisted in Postgres (shared by all replicas) instead of a
    fresh random secret per-process, which is what silently broke this.
    """
    global _SESSION_SECRET
    if _SESSION_SECRET:
        return _SESSION_SECRET
    if settings.session_secret:
        _SESSION_SECRET = settings.session_secret
        return _SESSION_SECRET
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS app_secrets (
                        key   TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                """)
                cur.execute("SELECT value FROM app_secrets WHERE key = 'session_secret'")
                row = cur.fetchone()
                if not row:
                    cur.execute(
                        "INSERT INTO app_secrets (key, value) VALUES ('session_secret', %s) "
                        "ON CONFLICT (key) DO NOTHING",
                        (_secrets.token_hex(32),),
                    )
                    conn.commit()
                    cur.execute("SELECT value FROM app_secrets WHERE key = 'session_secret'")
                    row = cur.fetchone()
                _SESSION_SECRET = row[0]
    except Exception as e:
        logger.error(f"Could not load/persist shared session secret from DB: {e}")
        _SESSION_SECRET = _secrets.token_hex(32)
    return _SESSION_SECRET

def _make_session_token(username: str, variant_key: str = "") -> str:
    ts = str(int(_time.time()))
    # variant_key (optional): the bot_ab_variants row this session is
    # linked to, if the login went through /api/admin/chat-login and the
    # matched admin_users entry has one set — see that endpoint. Empty
    # string (not omitted) so the payload always has a stable 3-part shape
    # for new tokens; the plain username/password login at /api/auth/login
    # never sets this, same as before this existed.
    payload = f"{username}:{variant_key}:{ts}"
    sig = _hmac.new(_get_secret().encode(), payload.encode(), _hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"

def _verify_session_token(token: str) -> bool:
    try:
        parts = token.rsplit(":", 1)
        if len(parts) != 2:
            return False
        payload, sig = parts
        expected = _hmac.new(_get_secret().encode(), payload.encode(), _hashlib.sha256).hexdigest()
        return _hmac.compare_digest(sig, expected)
    except Exception:
        return False

def _get_auth_cookie(request: Request) -> str | None:
    return request.cookies.get("kia_auth")

def _is_authenticated(request: Request) -> bool:
    token = _get_auth_cookie(request)
    return bool(token and _verify_session_token(token))

def _get_session_admin_user_name(request: Request) -> str | None:
    """Real admin_users.name this /chat session belongs to, decoded from the
    kia_auth cookie (see POST /api/admin/chat-login, which now signs in the
    matched admin_user's actual name instead of the generic "admin"
    literal). None for the plain shared /api/auth/login (2-part payload),
    the master-key path, or when no admin_users are configured at all (in
    every one of those cases there's no real per-person identity to scope
    anything to). Mirrors _get_session_variant_key below. Used by the
    custom-quick-replies endpoints so each operator's /chat quick-reply bar
    only ever shows their own snippets."""
    token = _get_auth_cookie(request)
    if not token or not _verify_session_token(token):
        return None
    try:
        payload = token.rsplit(":", 1)[0]
        parts = payload.split(":")
        if len(parts) == 3 and parts[0] and parts[0] != "admin":
            return parts[0]
    except Exception:
        pass
    return None


def _get_session_variant_key(request: Request) -> str | None:
    """Decode the operator's linked bot_ab_variants.variant_key out of an
    already-verified kia_auth cookie, or None if there isn't one — either
    because this session came from the plain shared /api/auth/login (no
    variant slot in its 2-part payload) or the matched admin_users entry
    just doesn't have variant_key set. Used by /api/send-message to know
    who's actually sending a manual reply, so it can reassign the
    conversation and stamp the message for real per-person conversion
    attribution (see whatsapp_conversations.bot_variant)."""
    token = _get_auth_cookie(request)
    if not token or not _verify_session_token(token):
        return None
    try:
        payload = token.rsplit(":", 1)[0]
        parts = payload.split(":")
        if len(parts) == 3 and parts[1]:
            return parts[1]
    except Exception:
        pass
    return None

# ── Pending-payment cleanup (DEFINED BUT NOT SCHEDULED — see
# _acquire_lock_and_start_schedulers below) ──────────────────────────────────
# Used to run every 2 min so an unpaid web booking would flip to 'cancelled'
# after PENDING_PAYMENT_STALE_MINUTES, specifically to free the slot it was
# holding. As of 2026-12, get_booked_slots() never lets 'pending_payment'
# block the slot in the first place (owner's request — a real buyer
# shouldn't get locked out by someone else's abandoned checkout), so that
# reason is gone, and the owner wants these rows to stay visibly
# 'pending_payment' indefinitely so he can find and manually resolve them
# later rather than have them silently disappear into 'cancelled'. Left
# defined (not deleted) in case a longer-horizon cleanup is wanted later —
# hotboat-email-marketing-spec's "abandoned cart" automation
# (automation_engine.py::_check_abandoned_booking) still reads
# WHERE status='pending_payment' rows 5+ min old on its own, independent of
# this function ever running.
PENDING_PAYMENT_STALE_MINUTES = 10

def _do_pending_payment_cleanup():
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE all_appointments
                    SET status = 'cancelled', updated_at = NOW()
                    WHERE source = 'hotboat_web'
                      AND status = 'pending_payment'
                      AND created_at < NOW() - (INTERVAL '1 minute' * %s)
                """, (PENDING_PAYMENT_STALE_MINUTES,))
                updated = cur.rowcount
                conn.commit()
        if updated:
            logger.info(f"🗑️ Pending-payment cleanup: {updated} reserva(s) sin pagar marcadas como canceladas (> {PENDING_PAYMENT_STALE_MINUTES} min)")
    except Exception as e:
        logger.error(f"Pending-payment cleanup error: {e}")


async def _run_pending_payment_cleanup_scheduler():
    """Sweep every 2 min so a booking is cancelled within ~10-12 min of creation."""
    await asyncio.sleep(30)  # short delay after startup
    while True:
        await asyncio.to_thread(_do_pending_payment_cleanup)
        await asyncio.sleep(120)


async def _run_gyg_sync_scheduler():
    """GetYourGuide: release expired reservation holds and push availability
    changes (see app/booking/gyg_sync.py). No-op until GYG credentials exist."""
    await asyncio.sleep(60)
    while True:
        try:
            from app.booking.gyg_sync import sync_availability_once
            await sync_availability_once()
        except Exception as e:
            logger.error(f"GYG sync error: {e}")
        await asyncio.sleep(120)


async def _run_email_sweeps_scheduler():
    """Run the follow-up email sweep every 30 min (DB flags ensure idempotency)."""
    await asyncio.sleep(120)  # brief delay after startup
    while True:
        try:
            from app.booking.booking_email import run_followup_email_sweep
            try:
                result = await asyncio.to_thread(run_followup_email_sweep)
                if result.get("sent", 0) or result.get("errors"):
                    logger.info("📧 followup email sweep: %s", result)
            except Exception as _se:
                logger.error("Email sweep followup error: %s", _se)
        except Exception as _fe:
            logger.error("Email sweeps scheduler error: %s", _fe)
        await asyncio.sleep(1800)  # re-check every 30 minutes


async def _run_daily_summary_scheduler():
    """Every morning at 08:00 Santiago time, send the day's booking summary to the operator."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta, time as dtime
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 8  # 08:00 Santiago

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("📅 Daily summary scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.booking.booking_email import send_daily_summary_email
            result = await asyncio.to_thread(send_daily_summary_email)
            logger.info("📅 Daily summary: %s", result)
        except Exception as _e:
            logger.error("Daily summary scheduler error: %s", _e)
        await asyncio.sleep(60)  # safety gap to avoid double-fire


async def _run_signature_summary_scheduler():
    """Every morning at 09:00 Santiago, send T&C signature summary for today's bookings."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 9  # 09:00 Santiago

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("✍️ Signature summary scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.booking.signatures_email import run_daily_signature_summary_sweep
            result = await asyncio.to_thread(run_daily_signature_summary_sweep)
            logger.info("✍️ Signature summary sweep: %s", result)
        except Exception as _e:
            logger.error("Signature summary scheduler error: %s", _e)
        await asyncio.sleep(60)


async def _run_whatsapp_daily_digest_scheduler():
    """Every day at 21:00 Santiago: review today's WhatsApp conversations
    that haven't turned into a booking yet, and email the operator which
    ones look close to closing so none go cold overnight."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 21  # 21:00 Santiago

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("📲 WhatsApp daily digest scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.whatsapp.daily_digest import run_whatsapp_daily_digest
            result = await asyncio.to_thread(run_whatsapp_daily_digest)
            logger.info("📲 WhatsApp daily digest: %s", result)
        except Exception as _e:
            logger.error("WhatsApp daily digest scheduler error: %s", _e)
        await asyncio.sleep(60)  # safety gap to avoid double-fire


async def _run_daily_meta_report_scheduler():
    """Every morning at 09:00 Santiago: email the Meta Ads report for
    yesterday (spend/CPC/conversion funnel) — see app/meta/daily_report.py,
    a Python port of hotboat-intelligence-dashboard's
    scripts/daily_meta_report.js. Recipients: settings.notification_emails."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 9  # 09:00 Santiago

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("📊 Daily Meta report scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.meta.daily_report import send_daily_meta_report
            await asyncio.to_thread(send_daily_meta_report)
        except Exception as _e:
            logger.error("Daily Meta report scheduler error: %s", _e)
        await asyncio.sleep(60)  # safety gap to avoid double-fire


async def _run_pre_booking_notif_scheduler():
    """Every 10 min: check for bookings starting in ~60 min and notify admin."""
    POLL_SECONDS = 600  # 10 minutes
    # Small initial delay so startup traffic settles before first check
    await asyncio.sleep(30)
    while True:
        try:
            from app.booking.signatures_email import run_pre_booking_notif_sweep
            result = await asyncio.to_thread(run_pre_booking_notif_sweep)
            if result.get("sent"):
                logger.info("⏰ Pre-booking notif sweep: %s", result)
        except Exception as _e:
            logger.error("Pre-booking notif scheduler error: %s", _e)
        await asyncio.sleep(POLL_SECONDS)


async def _run_signature_check_scheduler():
    """Every 10 min: check for bookings starting in ~60 min and notify admin
    whether/how many passengers have signed the T&C (separate email from the
    general pre-booking notif above)."""
    POLL_SECONDS = 600  # 10 minutes
    await asyncio.sleep(35)
    while True:
        try:
            from app.booking.signatures_email import run_signature_check_sweep
            result = await asyncio.to_thread(run_signature_check_sweep)
            if result.get("sent"):
                logger.info("✍️ Signature check sweep: %s", result)
        except Exception as _e:
            logger.error("Signature check scheduler error: %s", _e)
        await asyncio.sleep(POLL_SECONDS)


async def _run_post_visit_check_scheduler():
    """Every 10 min: check for bookings that started ~3h ago (1h after a 2h
    experience ends) and notify admin which post-visit summary fields
    (payment/method, attendance, origin, how they heard, group type) are
    still missing on the reservation."""
    POLL_SECONDS = 600  # 10 minutes
    await asyncio.sleep(40)
    while True:
        try:
            from app.booking.post_visit_check_email import run_post_visit_check_sweep
            result = await asyncio.to_thread(run_post_visit_check_sweep)
            if result.get("sent"):
                logger.info("📋 Post-visit check sweep: %s", result)
        except Exception as _e:
            logger.error("Post-visit check scheduler error: %s", _e)
        await asyncio.sleep(POLL_SECONDS)


async def _run_post_visit_check_reminder_scheduler():
    """Every 10 min: for bookings that already got the first post-visit
    check email and started ~5h ago (3h after a 2h experience ends), resend
    it as a reminder — only if the summary is still incomplete."""
    POLL_SECONDS = 600  # 10 minutes
    await asyncio.sleep(42)
    while True:
        try:
            from app.booking.post_visit_check_email import run_post_visit_check_reminder_sweep
            result = await asyncio.to_thread(run_post_visit_check_reminder_sweep)
            if result.get("sent") or result.get("skipped"):
                logger.info("🔁 Post-visit check reminder sweep: %s", result)
        except Exception as _e:
            logger.error("Post-visit check reminder scheduler error: %s", _e)
        await asyncio.sleep(POLL_SECONDS)


async def _run_gift_card_abandoned_sweep_scheduler():
    """Every 2 min: notify admin about gift-card purchases still unpaid
    after GIFT_CARD_ABANDONED_MINUTES (the "dejó el carrito" equivalent for
    gift cards — see gift_card_notifications.py)."""
    POLL_SECONDS = 120  # 2 minutes, so a 5-min-old cart is caught promptly
    await asyncio.sleep(45)
    while True:
        try:
            from app.booking.gift_card_notifications import run_gift_card_abandoned_sweep
            result = await asyncio.to_thread(run_gift_card_abandoned_sweep)
            if result.get("sent"):
                logger.info("🎁 Gift card abandoned-cart sweep: %s", result)
        except Exception as _e:
            logger.error("Gift card abandoned-cart scheduler error: %s", _e)
        await asyncio.sleep(POLL_SECONDS)


async def _run_yesterday_weekly_scheduler():
    """Every morning at 09:00 Santiago: send yesterday's bookings summary.
    On Mondays also send the weekly summary."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 9  # 09:00 Santiago

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("📬 Yesterday/weekly notif scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.booking.booking_email import send_yesterday_summary_email, send_weekly_summary_email
            today = datetime.now(CHILE_TZ)
            result_daily = await asyncio.to_thread(send_yesterday_summary_email)
            logger.info("📬 Yesterday summary: %s", result_daily)
            if today.weekday() == 0:  # Monday
                result_weekly = await asyncio.to_thread(send_weekly_summary_email)
                logger.info("📆 Weekly summary: %s", result_weekly)
        except Exception as _e:
            logger.error("Yesterday/weekly summary scheduler error: %s", _e)
        await asyncio.sleep(60)


async def _run_pending_video_reminder_scheduler():
    """Every night at 22:00 Santiago: email the admin every booking whose
    video_estado is still blank ("pendiente de marcar"), however old —
    repeats every night until each one is marked resolved."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 22  # 22:00 Santiago

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("🎥 Pending video reminder scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.booking.post_visit_check_email import run_pending_video_daily_sweep
            result = await asyncio.to_thread(run_pending_video_daily_sweep)
            logger.info("🎥 Pending video reminder sweep: %s", result)
        except Exception as _e:
            logger.error("Pending video reminder scheduler error: %s", _e)
        await asyncio.sleep(60)


async def _run_transportista_reminder_scheduler():
    """Every evening at 18:00 Santiago: check tomorrow's bookings for a
    transport/traslado extra with nobody assigned to drive it yet, and email
    the admin so it doesn't get noticed the morning of (or not at all)."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timedelta
    CHILE_TZ = ZoneInfo("America/Santiago")
    SEND_HOUR = 18  # 18:00 Santiago, the evening before

    while True:
        now = datetime.now(CHILE_TZ)
        target = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_secs = (target - now).total_seconds()
        logger.info("🚐 Transportista reminder scheduled in %.0f min (at %s Santiago)", wait_secs / 60, target.strftime("%H:%M %d/%m"))
        await asyncio.sleep(wait_secs)
        try:
            from app.booking.transporte_notifications import run_transportista_reminder_sweep
            result = await asyncio.to_thread(run_transportista_reminder_sweep)
            logger.info("🚐 Transportista reminder sweep: %s", result)
        except Exception as _e:
            logger.error("Transportista reminder scheduler error: %s", _e)
        await asyncio.sleep(60)


async def _run_flujo_caja_sheets_sync_scheduler():
    """Reconcile flujo_caja_movimientos with the Google Sheet every 60s —
    pulls manual Sheet edits into the DB, pushes DB-side changes that
    haven't reached the Sheet yet. No-ops (see sheets_sync._get_sheet)
    until GOOGLE_SERVICE_ACCOUNT_JSON is configured."""
    await asyncio.sleep(45)  # brief delay after startup
    while True:
        try:
            from app.booking.sheets_sync import sync_once
            result = await asyncio.to_thread(sync_once)
            if result.get("pulled") or result.get("pushed"):
                logger.info(f"📊 Flujo de Caja sheet sync: {result}")
        except Exception as e:
            logger.error(f"Flujo de Caja sheet sync error: {e}")
        await asyncio.sleep(60)


async def _run_remuneraciones_sheets_sync_scheduler():
    """Reconcile the Sistema de Remuneraciones (Mensual/Semanal/Diario) with
    its Google Sheet tabs every 90s — pulls manual Gas/Leña edits into the
    DB, pushes freshly computed totals. No-ops (see
    remuneraciones_sheets_sync._get_spreadsheet) until
    GOOGLE_SERVICE_ACCOUNT_JSON is configured. Staggered start so it
    doesn't compete with the Flujo de Caja sheet sync on boot."""
    await asyncio.sleep(70)
    while True:
        try:
            from app.booking.remuneraciones_sheets_sync import sync_once
            result = await asyncio.to_thread(sync_once)
            if result.get("pulled") or result.get("pushed"):
                logger.info(f"📊 Remuneraciones sheet sync: {result}")
        except Exception as e:
            logger.error(f"Remuneraciones sheet sync error: {e}")
        await asyncio.sleep(90)


async def _run_finanzas_movimientos_sync_scheduler():
    """Re-ingest Tomás's real finance ledger ("Finanzas_HotBoat_5" →
    "Movimientos") every 5 min — read-only, truncate + bulk insert into
    finanzas_movimientos (see finanzas_movimientos_sync.py). No-ops until
    GOOGLE_SERVICE_ACCOUNT_JSON/GOOGLE_FINANZAS_SHEET_ID are configured."""
    await asyncio.sleep(50)
    while True:
        try:
            from app.booking.finanzas_movimientos_sync import sync_once
            result = await asyncio.to_thread(sync_once)
            if result.get("rows") is not None:
                logger.info(f"📒 Finanzas movimientos sync: {result}")
        except Exception as e:
            logger.error(f"Finanzas movimientos sync error: {e}")
        await asyncio.sleep(300)


async def _run_remuneraciones_pagos_recalcular_scheduler():
    """Recalcula (backfill) los ledgers de pago/vesting por trabajador
    (trimestral Manager/Assistant Manager, mensual Vendedor/Ayudante) cada
    6 horas — idempotente, ver remuneraciones_router._recalcular_pagos().
    No urgente (los períodos cierran mensual/trimestralmente), así que no
    necesita correr más seguido."""
    await asyncio.sleep(90)
    while True:
        try:
            from app.booking.remuneraciones_router import _recalcular_pagos
            result = await asyncio.to_thread(_recalcular_pagos)
            logger.info(f"💰 Remuneraciones pagos/vesting recalculado: {result}")
        except Exception as e:
            logger.error(f"Remuneraciones pagos/vesting recalcular error: {e}")
        await asyncio.sleep(6 * 3600)


async def _run_stock_consume_scheduler():
    """
    Stock scheduler (Santiago time):
      • Every 15 min: consume stock for reservations that have already FINISHED
        (date + time + trip duration in the past), so a tabla is discounted
        shortly after that customer's reservation ends.
      • 09:00 and 21:00: send low-stock alert email if any product is below
        its minimum — twice a day avoids the inbox getting flooded every 15 min.
      • Once daily at 09:00: also check today's tabla ingredient shortfalls.
    Also runs once 45 s after startup to catch anything missed.
    """
    from zoneinfo import ZoneInfo
    from datetime import datetime
    CHILE_TZ = ZoneInfo("America/Santiago")

    CONSUME_INTERVAL_SECONDS = 15 * 60
    # Track the last (date, hour) pair for which each alert was sent
    # so it fires at most once per window, even if the loop drifts.
    last_morning_date = None   # 09:00 window
    last_evening_date = None   # 21:00 window

    # ── startup pass ──────────────────────────────────────────────────────────
    await asyncio.sleep(45)
    try:
        from app.booking.stock_router import auto_consume_past_bookings
        result = await asyncio.to_thread(auto_consume_past_bookings)
        logger.info("📦 Stock auto-consume (startup): %s", result)
    except Exception as _e:
        logger.warning("Stock auto-consume startup skipped: %s", _e)

    # ── periodic loop ─────────────────────────────────────────────────────────
    while True:
        # Consume finished reservations
        try:
            from app.booking.stock_router import auto_consume_past_bookings, _send_low_stock_alert
            result = await asyncio.to_thread(auto_consume_past_bookings)
            logger.info("📦 Stock auto-consume: %s", result)
        except Exception as _e:
            logger.error("Stock auto-consume scheduler error: %s", _e)
            result = {}

        now = datetime.now(CHILE_TZ)
        today = now.date()

        # ── Low-stock alert: 09:00 and 21:00 only ─────────────────────────────
        is_morning = now.hour == 9  and last_morning_date != today
        is_evening = now.hour == 21 and last_evening_date != today
        if is_morning or is_evening:
            low_alerts = result.get("low_stock_alerts", [])
            if low_alerts:
                try:
                    await asyncio.to_thread(_send_low_stock_alert, low_alerts)
                    logger.info("📧 Low-stock alert sent (%d productos) at %02d:xx",
                                len(low_alerts), now.hour)
                except Exception as _e:
                    logger.error("Low-stock alert send failed: %s", _e)
            if is_morning:
                last_morning_date = today
            if is_evening:
                last_evening_date = today

        # ── Morning tabla ingredient shortfall: 09:00 only ────────────────────
        if is_morning:
            try:
                from app.booking.stock_router import check_and_alert_tabla_ingredients
                await asyncio.to_thread(check_and_alert_tabla_ingredients)
            except Exception as _e:
                logger.error("Tabla ingredient check error: %s", _e)

        await asyncio.sleep(CONSUME_INTERVAL_SECONDS)


def _ensure_web_push_table():
    """Create web_push_subscriptions table if it doesn't exist."""
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                        id           SERIAL PRIMARY KEY,
                        endpoint     TEXT UNIQUE NOT NULL,
                        p256dh       TEXT NOT NULL,
                        auth         TEXT NOT NULL,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                conn.commit()
        logger.info("✅ web_push_subscriptions table ready")
    except Exception as e:
        logger.warning(f"web_push_subscriptions table setup failed: {e}")


def _ensure_vendor_push_table():
    """Create vendor_push_subscriptions table if it doesn't exist. Separate
    from web_push_subscriptions (which broadcasts "new message" alerts to
    every registered device) so a vendor's device (e.g. Diego, tercerized
    experiences) only ever gets the targeted notifications sent via
    push_notifier.send_notification_to_vendor, never the general broadcast."""
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS vendor_push_subscriptions (
                        id              SERIAL PRIMARY KEY,
                        admin_user_name TEXT NOT NULL,
                        endpoint        TEXT UNIQUE NOT NULL,
                        p256dh          TEXT NOT NULL,
                        auth            TEXT NOT NULL,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_used_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                conn.commit()
        logger.info("✅ vendor_push_subscriptions table ready")
    except Exception as e:
        logger.warning(f"vendor_push_subscriptions table setup failed: {e}")


_EXTRAS_SEED = [
    # (extra_name_lower, display_name, precio_venta, costo, icon, sort_order)
    ("tabla_4_personas",  "Tabla de Picoteo Grande (4 personas)",     25000,  0, "🍇",  1),
    ("tabla_2_personas",  "Tabla de Picoteo",                         25000,  0, "🍇",  2),
    ("jugo_natural",      "Jugo Natural 1L (piña o naranja)",         10000,  0, "🥤",  3),
    ("lata_bebida",       "Lata Bebida (Coca-Cola o Fanta)",           2900,  0, "🥤",  4),
    ("agua_mineral",      "Agua Mineral 1.5L",                         2500,  0, "💧",  5),
    ("helado",            "Helado Individual",                          3500,  0, "🍦",  6),
    ("modo_romantico",    "Modo Romántico (pétalos + decoración)",    25000,  0, "🌹",  7),
    ("velas_led",         "Velas LED Decorativas",                    10000,  0, "🕯️",  8),
    ("letras_luminosas",  "Letras Luminosas 'Te Amo' / 'Love'",       15000,  0, "✨",  9),
    ("pack_velas_letras", "Pack Nocturno Completo (velas + letras)",  20000,  0, "🌙", 10),
    ("video_15_seg",      "Video Personalizado 15s",                  30000,  0, "🎥", 11),
    ("video_1_min",       "Video Personalizado 60s",                  40000,  0, "🎥", 12),
    ("transporte",        "Transporte Ida y Vuelta desde Pucón",      50000,  0, "🚐", 13),
    ("toalla_normal",     "Toalla Normal",                             9000,  0, "🧻", 14),
    ("toalla_poncho",     "Toalla Poncho",                            10000,  0, "🧻", 15),
    ("chalas",            "Chalas de Ducha",                          10000,  0, "🩴", 16),
    ("reserva_flex",      "Reserva FLEX (+10%)",                          0,  0, "🔄", 17),
]


def _seed_extras_visibility():
    """Populate the extras catalog (stock_products, slug column) with the
    canonical list if still empty — only relevant on a fresh install, since
    production already has this data (merged in from the old extras_visibility
    table). Seeded rows have no physical inventory (current_stock=NULL)."""
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM stock_products WHERE slug IS NOT NULL")
                if cur.fetchone()[0] > 0:
                    return  # already seeded
                for (key, name, price, cost, icon, sort) in _EXTRAS_SEED:
                    cur.execute("""
                        INSERT INTO stock_products
                            (name, category, unit, current_stock, min_stock, cost_per_unit,
                             notes, is_active, consumption_qty, slug, precio_venta, icon,
                             sort_order, show_in_booking)
                        VALUES (%s, 'Extras (sin stock)', 'unidad', NULL, 0, %s,
                                '', TRUE, 1, %s, %s, %s, %s, TRUE)
                        ON CONFLICT (slug) DO NOTHING
                    """, (name, cost, key, price, icon, sort))
                conn.commit()
        logger.info("✅ extras catalog seeded with %d items", len(_EXTRAS_SEED))
    except Exception as e:
        logger.warning("extras catalog seed failed: %s", e)


_CLOTHING_FLAT_SEED = [
    # (slug, name, cost, price, icon, sort, stock)
    # Polera Blanca — S/M/L/XL
    ("polera_blanca_s",          "Polera Blanca S",          4141,  17990, "👕", 30, 2),
    ("polera_blanca_m",          "Polera Blanca M",          4141,  17990, "👕", 31, 3),
    ("polera_blanca_l",          "Polera Blanca L",          4141,  17990, "👕", 32, 3),
    ("polera_blanca_xl",         "Polera Blanca XL",         4141,  17990, "👕", 33, 2),
    # Polera Negra
    ("polera_negra_s",           "Polera Negra S",           4141,  17990, "👕", 34, 2),
    ("polera_negra_m",           "Polera Negra M",           4141,  17990, "👕", 35, 4),
    ("polera_negra_l",           "Polera Negra L",           4141,  17990, "👕", 36, 4),
    ("polera_negra_xl",          "Polera Negra XL",          4141,  17990, "👕", 37, 2),
    # Polera Verde
    ("polera_verde_s",           "Polera Verde S",           4141,  17990, "👕", 38, 1),
    ("polera_verde_m",           "Polera Verde M",           4141,  17990, "👕", 39, 2),
    ("polera_verde_l",           "Polera Verde L",           4141,  17990, "👕", 40, 2),
    ("polera_verde_xl",          "Polera Verde XL",          4141,  17990, "👕", 41, 1),
    # Polerón Negro
    ("poleron_negro_s",          "Polerón Negro S",          8841,  29990, "🧥", 42, 1),
    ("poleron_negro_m",          "Polerón Negro M",          8841,  29990, "🧥", 43, 2),
    ("poleron_negro_l",          "Polerón Negro L",          8841,  29990, "🧥", 44, 2),
    ("poleron_negro_xl",         "Polerón Negro XL",         8841,  29990, "🧥", 45, 1),
    # Polerón Azul Marino
    ("poleron_azul_marino_s",    "Polerón Azul Marino S",    8841,  29990, "🧥", 46, 1),
    ("poleron_azul_marino_m",    "Polerón Azul Marino M",    8841,  29990, "🧥", 47, 2),
    ("poleron_azul_marino_l",    "Polerón Azul Marino L",    8841,  29990, "🧥", 48, 2),
    ("poleron_azul_marino_xl",   "Polerón Azul Marino XL",   8841,  29990, "🧥", 49, 1),
    # Polerón Grueso Negro
    ("poleron_grueso_negro_s",   "Polerón Grueso Negro S",   12841, 34990, "🧥", 50, 0),
    ("poleron_grueso_negro_m",   "Polerón Grueso Negro M",   12841, 34990, "🧥", 51, 3),
    ("poleron_grueso_negro_l",   "Polerón Grueso Negro L",   12841, 34990, "🧥", 52, 3),
    ("poleron_grueso_negro_xl",  "Polerón Grueso Negro XL",  12841, 34990, "🧥", 53, 0),
    # Gorros — sin talla
    ("gorro_verde",              "Gorro Verde",              4304,  14990, "🧢", 54, 8),
    ("gorro_blanco",             "Gorro Blanco",             4304,  14990, "🧢", 55, 8),
    ("gorro_negro",              "Gorro Negro",              4304,  14990, "🧢", 56, 8),
]

# Slugs usados en intentos anteriores de seed (para limpiar si existen)
_CLOTHING_LEGACY_SLUGS = [
    "polera_blanca", "polera_negra", "polera_verde",
    "poleron_negro", "poleron_azul_marino", "poleron_grueso_negro",
    "gorro_verde", "gorro_blanco", "gorro_negro",
]


def _seed_clothing_products():
    """Un producto/extra independiente por cada talla/color + gorros sin talla —
    only relevant on a fresh install, since production already has this data."""
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                # Already seeded correctly → nothing to do
                cur.execute("SELECT COUNT(*) FROM stock_products WHERE slug = 'polera_blanca_s'")
                if cur.fetchone()[0] > 0:
                    return

                # Limpiar intentos anteriores (slug sin talla o con variantes)
                all_old = _CLOTHING_LEGACY_SLUGS + [r[0] for r in _CLOTHING_FLAT_SEED]
                cur.execute(
                    "DELETE FROM stock_products WHERE slug = ANY(%s)",
                    (all_old,),
                )

                for (slug, name, cost, price, icon, sort, stock) in _CLOTHING_FLAT_SEED:
                    cur.execute(
                        """
                        INSERT INTO stock_products
                            (name, category, unit, current_stock, min_stock, cost_per_unit,
                             notes, is_active, consumption_qty, slug, precio_venta, icon,
                             sort_order, show_in_booking)
                        VALUES (%s, 'Ropa', 'unidad', %s, 0, %s,
                                '', TRUE, 1, %s, %s, %s, %s, FALSE)
                        ON CONFLICT (slug) DO NOTHING
                        """,
                        (name, stock, cost, slug, price, icon, sort),
                    )

                conn.commit()
        logger.info("✅ Clothing products seeded (%d extras)", len(_CLOTHING_FLAT_SEED))
    except Exception as e:
        logger.warning("Clothing products seed failed: %s", e)


_PACKS_CATALOG_SEED = [
    {
        "slug": "termas-angostura",
        "name": "Pack Termas Angostura",
        "icon": "♨️",
        "description": (
            "¿Te animas a una pausa?\n\n"
            "Escápate a una cabaña rodeada de bosque nativo, donde el tiempo se detiene. "
            "Durante dos noches disfrutarás de desayuno, almuerzo y cena en el restaurante "
            "del complejo, y de acceso ilimitado a las piscinas de aguas termales al aire libre.\n\n"
            "Y como broche de oro: la experiencia única e inigualable del HotBoat — una tinaja "
            "flotante que navega en medio de la laguna, rodeada de volcanes y bosque nativo. "
            "Una sensación que no encontrarás en ningún otro lugar del mundo."
        ),
        "personas": "2 personas",
        "price_from": 399990,
        "cost_from": 0,
        "includes": [
            "2 noches en Cabaña exclusiva Termas Angostura",
            "Acceso ilimitado a Termas Angostura",
            "Pensión completa (desayuno, almuerzo y cena)",
            "Paseo en HotBoat (2 personas)",
        ],
        "display_order": 4,
    },
]


def _seed_packs_catalog():
    """Insert canonical packs that don't yet exist in DB (ON CONFLICT DO NOTHING)."""
    import json as _json
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                for p in _PACKS_CATALOG_SEED:
                    cur.execute(
                        """
                        INSERT INTO packs
                          (slug, name, icon, description, personas,
                           price_from, cost_from, includes,
                           is_active, display_order)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s)
                        ON CONFLICT (slug) DO NOTHING
                        """,
                        (
                            p["slug"], p["name"], p["icon"], p["description"],
                            p["personas"], p["price_from"], p["cost_from"],
                            _json.dumps(p["includes"], ensure_ascii=False),
                            p["display_order"],
                        ),
                    )
        logger.info("✅ Packs catalog seeded")
    except Exception as _e:
        logger.warning(f"Pack catalog seed skipped: {_e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start background tasks on startup, cancel on shutdown."""
    from app.whatsapp.webhook import (
        _ensure_dedup_table, _ensure_followup_table, _ensure_unanswered_alerts_table,
        _ensure_csat_survey_table,
    )
    from app.bot.conversation import ensure_conversation_state_table, ensure_csat_responses_table
    _ensure_dedup_table()
    _ensure_followup_table()
    _ensure_unanswered_alerts_table()
    _ensure_csat_survey_table()
    ensure_conversation_state_table()
    ensure_csat_responses_table()
    _ensure_web_push_table()
    _ensure_vendor_push_table()
    from app.booking.stock_router import _ensure_tables as _ensure_stock_tables
    _ensure_stock_tables()
    _seed_extras_visibility()
    _seed_clothing_products()
    _seed_packs_catalog()
    try:
        from app.bot.cart import CartManager
        CartManager.refresh_prices_from_db()
    except Exception as _e:
        logger.warning(f"Cart price refresh skipped: {_e}")
    try:
        from app.booking.db import load_prices_from_db
        load_prices_from_db()
    except Exception as _e:
        logger.warning(f"Booking prices refresh skipped: {_e}")
    try:
        from app.booking.operator_settings import seed_email_workflow_defaults
        seed_email_workflow_defaults()
    except Exception as _e:
        logger.warning(f"Email workflow seed skipped: {_e}")
    # Apply any missing DB columns (idempotent migrations)
    try:
        from app.booking.db import ensure_db_columns
        ensure_db_columns()
        logger.info("✅ DB columns ensured (customer_language, pre_booking_notif_sent_at, extra_images)")
    except Exception as _e:
        logger.warning(f"ensure_db_columns skipped: {_e}")
    # Ensure signatures table exists
    try:
        from app.booking.db import ensure_signatures_table
        ensure_signatures_table()
    except Exception as _e:
        logger.warning(f"ensure_signatures_table skipped: {_e}")
    # Ensure conversion-funnel analytics views exist
    try:
        from app.booking.db import ensure_analytics_views
        ensure_analytics_views()
    except Exception as _e:
        logger.warning(f"ensure_analytics_views skipped: {_e}")
    # Ensure direct-web visitor identity tables exist (session/visitor_id -> phone)
    try:
        from app.booking.db import ensure_visitor_identity_tables
        ensure_visitor_identity_tables()
    except Exception as _e:
        logger.warning(f"ensure_visitor_identity_tables skipped: {_e}")
    # Ensure dynamic-pricing audit columns exist (dp_multiplier, dp_factors)
    try:
        from app.booking.db import ensure_dynamic_pricing_columns
        ensure_dynamic_pricing_columns()
    except Exception as _e:
        logger.warning(f"ensure_dynamic_pricing_columns skipped: {_e}")
    # Ensure alojamientos table exists (self-heals if accidentally dropped —
    # its absence previously broke /api/content/alojamientos with an
    # uncaught 500, which cascaded into menu-visibility never loading)
    try:
        from app.booking.db import ensure_alojamientos_table
        ensure_alojamientos_table()
    except Exception as _e:
        logger.warning(f"ensure_alojamientos_table skipped: {_e}")
    try:
        _ensure_bot_tables()
        seed_bot_defaults()
    except Exception as _e:
        logger.warning(f"bot config setup skipped: {_e}")
    try:
        _ensure_gastos_tables()
    except Exception as _e:
        logger.warning(f"gastos tables setup skipped: {_e}")
    try:
        _ensure_flujo_caja_tables()
    except Exception as _e:
        logger.warning(f"flujo_caja tables setup skipped: {_e}")
    try:
        _ensure_remuneraciones_tables()
    except Exception as _e:
        logger.warning(f"remuneraciones tables setup skipped: {_e}")
    try:
        from app.booking.finanzas_movimientos_sync import _ensure_tables as _ensure_finanzas_tables
        _ensure_finanzas_tables()
    except Exception as _e:
        logger.warning(f"finanzas_movimientos tables setup skipped: {_e}")
    try:
        from app.bot.ai_usage import _ensure_tables as _ensure_ai_usage_tables
        _ensure_ai_usage_tables()
    except Exception as _e:
        logger.warning(f"ai_usage table setup skipped: {_e}")
    try:
        _ensure_tabla_table()
        _seed_tabla_products()
        _ensure_catalog_table()
        _seed_catalog_defaults()
    except Exception as _e:
        logger.warning(f"tabla table setup skipped: {_e}")

    # With multiple workers/replicas, each is a separate process sharing the
    # same DB — without this lock, every one of them would start its own
    # copy of the schedulers below and every automated email/WhatsApp
    # message would go out once per process. Only the process that wins the
    # advisory lock runs them; the rest just serve requests.
    from app.db.connection import try_acquire_scheduler_lock
    scheduler_tasks: list = []

    async def _acquire_lock_and_start_schedulers():
        # Retry instead of a single attempt: during a rolling deploy the new
        # process can start while the outgoing container's connection (and
        # its lock) hasn't closed yet. A one-shot check that loses that race
        # used to mean this process ran with zero schedulers — pending-payment
        # cleanup, daily summaries, follow-up nudges, all of it — for its
        # entire lifetime, until the next deploy happened to win the race.
        warned = False
        while not try_acquire_scheduler_lock():
            if not warned:
                logger.info("⏭️ Otro worker/réplica tiene el lock de schedulers — reintentando cada 30s hasta obtenerlo")
                warned = True
            await asyncio.sleep(30)

        scheduler_tasks.extend([
            # _run_pending_payment_cleanup_scheduler() deliberately NOT
            # started anymore (2026-12, owner's request): it used to flip an
            # unpaid web booking to 'cancelled' after
            # PENDING_PAYMENT_STALE_MINUTES specifically to free the slot —
            # now that get_booked_slots() never lets 'pending_payment' block
            # the slot in the first place (see its docstring), that reason is
            # gone. The owner wants these rows to stay visibly
            # 'pending_payment' indefinitely so he can find and manually
            # confirm (or cancel) them later from the admin panel, instead of
            # them silently flipping to 'cancelled' on their own.
            asyncio.create_task(_run_gyg_sync_scheduler()),
            asyncio.create_task(_run_email_sweeps_scheduler()),
            asyncio.create_task(_run_daily_summary_scheduler()),
            asyncio.create_task(_run_signature_summary_scheduler()),
            asyncio.create_task(_run_daily_meta_report_scheduler()),
            asyncio.create_task(_run_whatsapp_daily_digest_scheduler()),
            asyncio.create_task(_run_pre_booking_notif_scheduler()),
            asyncio.create_task(_run_signature_check_scheduler()),
            asyncio.create_task(_run_post_visit_check_scheduler()),
            asyncio.create_task(_run_post_visit_check_reminder_scheduler()),
            asyncio.create_task(_run_gift_card_abandoned_sweep_scheduler()),
            asyncio.create_task(_run_yesterday_weekly_scheduler()),
            asyncio.create_task(_run_transportista_reminder_scheduler()),
            asyncio.create_task(_run_pending_video_reminder_scheduler()),
            asyncio.create_task(_run_stock_consume_scheduler()),
            asyncio.create_task(_run_visitor_session_closer_scheduler()),
            asyncio.create_task(run_followup_nudge_scheduler()),
            asyncio.create_task(run_unanswered_alert_scheduler()),
            asyncio.create_task(run_csat_survey_scheduler()),
            asyncio.create_task(_run_flujo_caja_sheets_sync_scheduler()),
            asyncio.create_task(_run_remuneraciones_sheets_sync_scheduler()),
            asyncio.create_task(_run_finanzas_movimientos_sync_scheduler()),
            asyncio.create_task(_run_remuneraciones_pagos_recalcular_scheduler()),
        ])
        logger.info("📧 Email sweeps scheduler iniciado (followup, cada 30 min)")
        logger.info("📅 Daily summary scheduler iniciado (08:00 Santiago)")
        logger.info("✍️ Signature summary scheduler iniciado (09:00 Santiago)")
        logger.info("📊 Daily Meta report scheduler iniciado (09:00 Santiago)")
        logger.info("📲 WhatsApp daily digest scheduler iniciado (21:00 Santiago, conversaciones por cerrar)")
        logger.info("⏰ Pre-booking notif scheduler iniciado (cada 10 min, 60 min antes)")
        logger.info("✍️ Signature check scheduler iniciado (cada 10 min, 60 min antes)")
        logger.info("📋 Post-visit check scheduler iniciado (cada 10 min, 3h después del inicio)")
        logger.info("🔁 Post-visit check reminder scheduler iniciado (cada 10 min, 5h después del inicio, solo si falta algo)")
        logger.info("🎁 Gift card abandoned-cart scheduler iniciado (cada 2 min, 5 min sin pagar)")
        logger.info("📬 Yesterday/weekly notif scheduler iniciado (09:00 Santiago, lunes también semanal)")
        logger.info("🚐 Transportista reminder scheduler iniciado (18:00 Santiago, reservas de mañana sin asignar)")
        logger.info("🎥 Pending video reminder scheduler iniciado (22:00 Santiago, todos los días hasta marcar)")
        logger.info("💬 Follow-up nudge scheduler iniciado (cada 15s, envía a los 2 min sin respuesta)")
        logger.info(f"⚠️ Unanswered-alert scheduler iniciado (cada 30s, alerta al operador a los {UNANSWERED_ALERT_MINUTES} min sin respuesta)")
        logger.info("🦜 CSAT survey scheduler iniciado (cada 60s, envía a las 23h50m sin mensajes)")
        logger.info("📊 Flujo de Caja sheet sync scheduler iniciado (cada 60s)")
        logger.info("📊 Remuneraciones sheet sync scheduler iniciado (cada 90s)")
        logger.info("📒 Finanzas movimientos sync scheduler iniciado (cada 5 min)")
        logger.info("💰 Remuneraciones pagos/vesting recalculo scheduler iniciado (cada 6h)")
        logger.info("🌐 Visitor session closer iniciado (cada 2 min, cierra sesiones tras 5 min de inactividad)")

    lock_task = asyncio.create_task(_acquire_lock_and_start_schedulers())

    yield

    lock_task.cancel()
    try:
        await lock_task
    except asyncio.CancelledError:
        pass
    for task in scheduler_tasks:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if scheduler_tasks:
        logger.info("🛑 Background tasks detenidos")


# Create FastAPI app
app = FastAPI(
    title="HotBoat WhatsApp Bot",
    description="Bot de WhatsApp para Hot Boat Chile",
    version="1.0.0",
    lifespan=lifespan,
)

# Add middleware to prevent caching of static files
@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    # /api/* and /booking* serve config the admin edits constantly (precios,
    # toggles de menu, disponibilidad) — if a CDN/proxy in front of the
    # custom domain caches these, admin changes never show up on the live
    # site until that cache happens to expire. Force no-store everywhere
    # dynamic, same as the existing /static/ rule below.
    if path.startswith("/static/") or path.startswith("/api/") or path.startswith("/booking"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Mount static files for Kia-Ai interface
static_dir = os.path.join(os.path.dirname(__file__), "static")
logger.info(f"📁 Static directory expected at: {static_dir}")
if os.path.exists(static_dir):
    logger.info(f"✅ Static directory found with files: {os.listdir(static_dir)}")
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
else:
    logger.warning("⚠️ Static directory not found – Kia-Ai UI will not be served.")

# Serve media files (images, PDFs, docs) for booking platform
media_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "media")
if os.path.exists(media_dir):
    app.mount("/media", StaticFiles(directory=media_dir), name="media")
    logger.info("✅ Media directory mounted at /media")

# Initialize conversation manager
conversation_manager = ConversationManager()
app.include_router(booking_router)
app.include_router(admin_router)
app.include_router(content_router)
app.include_router(signatures_router)
app.include_router(stock_router)
app.include_router(financial_router)
app.include_router(bot_config_router)
app.include_router(gastos_router)
app.include_router(flujo_caja_router)
app.include_router(remuneraciones_router)
app.include_router(tabla_router)
app.include_router(reserva_router)
app.include_router(link_tracking_router)
app.include_router(gift_cards_router)
app.include_router(gyg_router)
app.include_router(ses_webhook_router)


# index.html pins app.js/styles.css/mobile-fix.css to hardcoded ?v=... cache
# -busting strings that someone has to remember to bump by hand on every
# change — confirmed stale (mobile-fix.css hadn't moved since January) and
# the reason a browser tab that cached an old build never picks up a new
# deploy without a hard refresh. Replaced with one value computed at process
# start, so every deploy (new process) invalidates all three automatically —
# no more manual bumping, and no more "why doesn't my change show up".
_ASSET_VERSION = datetime.utcnow().strftime("%Y%m%d%H%M%S")


def _serve_chat_html() -> HTMLResponse:
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    index_path = os.path.join(static_dir, "index.html")
    with open(index_path, "r", encoding="utf-8") as f:
        body = apply_meta_pixel_placeholder(f.read(), settings.meta_pixel_id)
        body = apply_tiktok_pixel_placeholder(body, settings.tiktok_pixel_id)
        body = apply_gtm_placeholders(body, settings.gtm_container_id)
    body = re.sub(r'\?v=[^"]*', f"?v={_ASSET_VERSION}", body)
    return HTMLResponse(content=body)

def _serve_login_html(next_url: str = "/") -> HTMLResponse:
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=f"/login?next={next_url}", status_code=302)

@app.get("/login", response_class=HTMLResponse)
async def login_page():
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    login_path = os.path.join(static_dir, "login.html")
    with open(login_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())

class LoginRequest(BaseModel):
    username: str
    password: str
    next: str = "/"

@app.post("/api/auth/login")
async def auth_login(req: LoginRequest):
    if req.username == settings.chat_username and req.password == settings.chat_password:
        token = _make_session_token(req.username)
        redirect = req.next if req.next.startswith("/") else "/"
        response = JSONResponse({"redirect": redirect})
        response.set_cookie(
            key="kia_auth",
            value=token,
            max_age=60 * 60 * 24 * 30,  # 30 days
            httponly=True,
            samesite="lax",
            secure=settings.is_production,
        )
        return response
    raise HTTPException(status_code=401, detail="Credenciales incorrectas")

@app.get("/logout")
async def logout():
    from fastapi.responses import RedirectResponse
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie("kia_auth")
    return response

@app.post("/api/admin/chat-login")
async def admin_chat_login(x_admin_key: str = Header("")):
    """Sets kia_auth cookie when called with a valid admin key (for WhatsApp
    iframe). If the key matches a specific admin_users entry with a
    variant_key linked (e.g. "tom", "esteban" — set via the admin panel's
    user editor), that gets signed into the session token so
    /api/send-message later knows exactly which operator is sending a
    reply, not just "some admin" — see _make_session_token/
    _get_session_variant_key above. The matched entry's own name (not the
    generic "admin" literal) is signed in too, independent of whether it
    has a variant_key, so _get_session_admin_user_name can scope
    custom-quick-replies to the actual logged-in operator even when they
    have no bot persona (e.g. a tercerized-experiences vendor)."""
    import json as _json
    from app.booking.admin_router import verify_admin_key
    master_key = os.environ.get("ADMIN_MASTER_KEY", "")
    matched_variant_key = ""
    session_username = "admin"
    if master_key and x_admin_key == master_key:
        valid = True
    else:
        raw = _get_operator_setting("admin_users") or "[]"
        users = _json.loads(raw)
        if not users:
            valid = True
        else:
            # verify_admin_key checks the bcrypt hash (or migrates a
            # not-yet-hashed legacy entry in place) — same helper the
            # booking-admin login uses, see its docstring in admin_router.py.
            user = verify_admin_key(x_admin_key, users)
            valid = user is not None
            if user:
                matched_variant_key = user.get("variant_key") or ""
                # ":" would break the colon-delimited token payload; names
                # aren't expected to contain one, but strip just in case.
                name = (user.get("name") or "").strip().replace(":", "")
                if name:
                    session_username = name
    if not valid:
        raise HTTPException(status_code=401)
    token = _make_session_token(session_username, matched_variant_key)
    response = JSONResponse({"ok": True})
    response.set_cookie(key="kia_auth", value=token, max_age=60*60*24*30,
                        httponly=True, samesite="lax", secure=settings.is_production)
    return response

@app.get("/", response_class=HTMLResponse)
async def root():
    """Admin panel — auth handled client-side via x-admin-key"""
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    path = os.path.join(static_dir, "admin-bookings.html")
    with open(path, encoding="utf-8") as f:
        return HTMLResponse(f.read())

@app.get("/admin", response_class=HTMLResponse)
async def admin_redirect():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/", status_code=302)

@app.get("/chat", response_class=HTMLResponse)
async def chat_ui(request: Request):
    """Serve WhatsApp chat interface"""
    if not _is_authenticated(request):
        return _serve_login_html("/chat")
    return _serve_chat_html()


@app.get("/pagar", response_class=HTMLResponse)
async def pago_page():
    """Serve branded payment landing page"""
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    path = os.path.join(static_dir, "pagar.html")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            content = apply_meta_pixel_placeholder(f.read(), settings.meta_pixel_id)
            content = apply_tiktok_pixel_placeholder(content, settings.tiktok_pixel_id)
            content = apply_gtm_placeholders(content, settings.gtm_container_id)
        return HTMLResponse(content=content)
    return HTMLResponse("<h1>Página no encontrada</h1>", status_code=404)


@app.get("/api/pago/order/{order_id}")
async def pago_order_proxy(order_id: int):
    """
    Proxy that fetches order details from WooCommerce and returns
    friendly data for the /pagar page.
    """
    try:
        from app.payment.woocommerce import get_order, WOO_URL
        data = await get_order(order_id)
        # Extract HotBoat-specific meta
        meta_map = {m["key"]: m["value"] for m in data.get("meta_data", [])}
        fee_lines = data.get("fee_lines", [])
        # Parse fecha / personas from fee_line name e.g.
        # "Reserva HotBoat – 4 personas (2026-05-31)"
        import re
        fee_name = fee_lines[0]["name"] if fee_lines else ""
        match_p = re.search(r'(\d+)\s*persona', fee_name)
        match_f = re.search(r'\((\d{4}-\d{2}-\d{2})\)', fee_name)
        extras_names = [fl["name"] for fl in fee_lines[1:]] if len(fee_lines) > 1 else []
        return {
            "order_id":   order_id,
            "status":     data.get("status"),
            "total":      data.get("total"),
            "payment_url": data.get("payment_url") or
                f"{WOO_URL}/checkout/order-pay/{order_id}/?pay_for_order=true&key={data.get('order_key','')}",
            "billing":    data.get("billing", {}),
            "fee_lines":  [{"name": fl["name"], "total": fl.get("total","0")} for fl in fee_lines],
            "meta": {
                "fecha":    match_f.group(1) if match_f else meta_map.get("hotboat_fecha",""),
                "personas": match_p.group(1) if match_p else "",
                "extras":   ", ".join(extras_names) if extras_names else "",
                "hora":     meta_map.get("hotboat_hora",""),
            },
        }
    except Exception as e:
        logger.warning(f"pago_order_proxy error for order {order_id}: {e}")
        return {}


@app.get("/sw.js")
async def serve_service_worker():
    """Serve service worker at root scope for full-app push notification support."""
    from fastapi.responses import FileResponse
    sw_path = os.path.join(os.path.dirname(__file__), "static", "sw.js")
    return FileResponse(sw_path, media_type="application/javascript", headers={
        "Service-Worker-Allowed": "/",
        "Cache-Control": "no-cache",
    })


@app.get("/manifest.json")
async def serve_manifest():
    """Serve PWA manifest at root."""
    from fastapi.responses import FileResponse
    manifest_path = os.path.join(os.path.dirname(__file__), "static", "manifest.json")
    return FileResponse(manifest_path, media_type="application/manifest+json")


class PushSubscribeRequest(BaseModel):
    endpoint: str
    keys: dict  # { p256dh: str, auth: str }


@app.post("/api/push/subscribe")
async def push_subscribe(request: PushSubscribeRequest, x_admin_key: str = Header("")):
    """Register a Web Push subscription.

    If x-admin-key resolves to an admin_user with is_vendor=True (e.g.
    Diego, tercerized experiences), the subscription is stored separately
    in vendor_push_subscriptions instead of the general broadcast table —
    so that device only ever receives targeted notifications
    (push_notifier.send_notification_to_vendor), never the "new message"
    broadcast every other registered device gets."""
    from app.notifications import push_notifier
    logger.info("📲 Push subscribe request — endpoint: %s...", request.endpoint[:60])

    if x_admin_key:
        from app.booking.admin_router import _get_admin_users, verify_admin_key
        user = verify_admin_key(x_admin_key, _get_admin_users())
        if user and user.get("is_vendor") and user.get("name"):
            ok = await push_notifier.register_vendor_subscription(
                admin_user_name=user["name"],
                endpoint=request.endpoint,
                p256dh=request.keys.get("p256dh", ""),
                auth=request.keys.get("auth", ""),
            )
            logger.info("📲 Vendor push subscribe result for %s: %s", user["name"], "OK" if ok else "FAILED")
            return {"status": "ok" if ok else "error"}

    ok = await push_notifier.register_subscription(
        endpoint=request.endpoint,
        p256dh=request.keys.get("p256dh", ""),
        auth=request.keys.get("auth", ""),
    )
    logger.info("📲 Push subscribe result: %s", "OK" if ok else "FAILED")
    return {"status": "ok" if ok else "error"}


@app.delete("/api/push/subscribe")
async def push_unsubscribe(request: Request):
    """Remove a Web Push subscription."""
    from app.notifications import push_notifier
    data = await request.json()
    ok = await push_notifier.unregister_subscription(data.get("endpoint", ""))
    return {"status": "ok" if ok else "error"}


@app.get("/api/push/vapid-public-key")
async def get_vapid_public_key():
    """Return the VAPID public key so the frontend can subscribe."""
    return {"publicKey": settings.vapid_public_key or ""}


@app.get("/api/push/test")
@app.post("/api/push/test")
async def push_test():
    """Send a test push notification — GET or POST for easy browser testing."""
    from app.notifications import push_notifier as _pn
    subs = await _pn._get_subscriptions()
    if not subs:
        return {"sent": False, "subscriptions": 0, "error": "No subscriptions registered"}
    errors = []
    sent = 0
    from app.notifications.push_notifier import _send_web_push_sync_verbose
    for sub in subs:
        try:
            def _try_send(s=sub):
                return _send_web_push_sync_verbose(
                    s,
                    {"title": "🔔 Notificación de prueba", "body": "Si ves esto, ¡funcionan! ✅", "phone": None},
                    _pn._private_key,
                )
            ok = await asyncio.to_thread(_try_send)
            if ok:
                sent += 1
        except Exception as e:
            errors.append({"endpoint": sub.get("endpoint", "")[:50], "error": str(e)})
    return {"sent": sent > 0, "subscriptions": len(subs), "sent_count": sent, "errors": errors}


@app.get("/api/push/debug")
async def push_debug():
    """Diagnose Web Push configuration."""
    # Check pywebpush
    try:
        import pywebpush  # noqa
        pw_ok = True
        pw_version = getattr(pywebpush, "__version__", "installed")
    except ImportError as e:
        pw_ok = False
        pw_version = str(e)

    # Check subscriptions
    try:
        from app.notifications import push_notifier as _pn
        subs = await _pn._get_subscriptions()
        sub_count = len(subs)
        sub_sample = subs[0]["endpoint"][:60] + "..." if subs else None
    except Exception as e:
        sub_count = -1
        sub_sample = str(e)

    return {
        "vapid_private_key_set": bool(settings.vapid_private_key),
        "vapid_public_key_set": bool(settings.vapid_public_key),
        "pywebpush_installed": pw_ok,
        "pywebpush_version": pw_version,
        "subscriptions_count": sub_count,
        "subscription_endpoint_sample": sub_sample,
        "notifier_enabled": bool(settings.vapid_private_key),
    }


@app.get("/health")
async def health():
    """Detailed health check"""
    environment_status = "🚀 PRODUCTION" if settings.is_production else "🧪 STAGING" if settings.is_staging else "💻 DEVELOPMENT"
    return {
        "status": "healthy",
        "environment": settings.environment,
        "environment_status": environment_status,
        "bot_name": settings.bot_name,
        "database": "connected",  # TODO: Add real DB check
        "whatsapp_api": "configured"
    }


@app.get("/webhook")
async def webhook_verify(request: Request):
    """
    Webhook verification endpoint for WhatsApp
    Meta will call this to verify the webhook
    """
    try:
        # Get query parameters
        mode = request.query_params.get("hub.mode")
        token = request.query_params.get("hub.verify_token")
        challenge = request.query_params.get("hub.challenge")
        
        logger.info(f"Webhook verification request: mode={mode}, token={'***' if token else None}")
        
        # Verify the request
        if verify_webhook(mode, token, settings.whatsapp_verify_token):
            logger.info("✅ Webhook verified successfully")
            return Response(content=challenge, media_type="text/plain")
        else:
            logger.warning("❌ Webhook verification failed")
            raise HTTPException(status_code=403, detail="Verification failed")
            
    except Exception as e:
        logger.error(f"Error in webhook verification: {e}")
        raise HTTPException(status_code=500, detail=str(e))


async def _process_webhook_in_background(body: dict):
    try:
        await handle_webhook(body, conversation_manager)
    except Exception as e:
        logger.error(f"Error processing webhook in background: {e}")
        import traceback
        traceback.print_exc()


@app.post("/webhook")
async def webhook_receive(request: Request):
    """
    Webhook endpoint to receive WhatsApp messages

    Acks Meta immediately and processes the payload in the background.
    Meta retries (re-delivering the same event) whenever this endpoint is
    slow to respond — awaiting the full handler here (bot logic, DB writes,
    push notifications) made that timeout easy to hit and caused duplicate
    notifications/replies on every retry.
    """
    try:
        # Get the request body
        body = await request.json()

        logger.info(f"📩 Received webhook: {body}")

        asyncio.create_task(_process_webhook_in_background(body))

        # WhatsApp expects a 200 OK response quickly
        return JSONResponse(content={"status": "ok"}, status_code=200)

    except Exception as e:
        logger.error(f"Error processing webhook: {e}")
        # Still return 200 to WhatsApp to avoid retries
        return JSONResponse(content={"status": "error", "message": str(e)}, status_code=200)


@app.get("/conversations")
async def list_conversations(limit: int = 50):
    """List recent conversations (for admin dashboard)"""
    try:
        conversations = await get_recent_conversations(limit=limit)
        return {
            "conversations": conversations,
            "total": len(conversations)
        }
    except Exception as e:
        logger.error(f"Error listing conversations: {e}")
        return {
            "conversations": [],
            "total": 0,
            "error": str(e)
        }


@app.get("/appointments")
async def list_appointments(days_ahead: int = 30):
    """List appointments for the next N days"""
    try:
        start_date = datetime.now(CHILE_TZ)
        end_date = start_date + timedelta(days=days_ahead)
        appointments = await get_appointments_between_dates(start_date, end_date)
        return {
            "appointments": appointments,
            "total": len(appointments),
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat()
        }
    except Exception as e:
        logger.error(f"Error listing appointments: {e}")
        return {
            "appointments": [],
            "total": 0,
            "error": str(e)
        }


# Leads Management Endpoints

@app.get("/leads")
async def list_leads(lead_status: Optional[str] = None, limit: int = 50):
    """List leads, optionally filtered by status"""
    try:
        leads = await get_leads_by_status(lead_status=lead_status, limit=limit)
        return {
            "leads": leads,
            "total": len(leads),
            "filter": lead_status if lead_status else "all"
        }
    except Exception as e:
        logger.error(f"Error listing leads: {e}")
        return {
            "leads": [],
            "total": 0,
            "error": str(e)
        }


@app.get("/leads/{phone_number}")
async def get_lead_info(phone_number: str):
    """Get lead information and conversation history"""
    try:
        lead = await get_or_create_lead(phone_number)
        history = await get_conversation_history(phone_number, limit=100)
        
        return {
            "lead": lead,
            "conversation_count": len(history),
            "recent_messages": history[-10:] if history else []  # Last 10 messages
        }
    except Exception as e:
        logger.error(f"Error getting lead info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class LeadStatusUpdate(BaseModel):
    lead_status: str  # 'potential_client', 'bad_lead', 'customer', 'unknown'
    notes: Optional[str] = None


@app.put("/leads/{phone_number}/status")
async def update_lead(phone_number: str, update: LeadStatusUpdate):
    """Update lead classification status"""
    try:
        success = await update_lead_status(
            phone_number=phone_number,
            lead_status=update.lead_status,
            notes=update.notes
        )
        
        if success:
            return {
                "status": "updated",
                "phone_number": phone_number,
                "lead_status": update.lead_status
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to update lead status")
    except Exception as e:
        logger.error(f"Error updating lead status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class BotToggleUpdate(BaseModel):
    bot_enabled: bool


@app.put("/leads/{phone_number}/bot-toggle")
async def toggle_bot_for_lead_endpoint(phone_number: str, update: BotToggleUpdate):
    """Enable or disable automatic bot responses for a specific lead"""
    try:
        from app.db.leads import toggle_bot_for_lead
        
        success = await toggle_bot_for_lead(
            phone_number=phone_number,
            bot_enabled=update.bot_enabled
        )
        
        if success:
            return {
                "status": "updated",
                "phone_number": phone_number,
                "bot_enabled": update.bot_enabled,
                "message": f"Bot {'enabled' if update.bot_enabled else 'disabled'} for {phone_number}"
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to toggle bot for lead")
    except Exception as e:
        logger.error(f"Error toggling bot for lead: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class BotVariantUpdate(BaseModel):
    variant_key: Optional[str] = None  # None/"" = plain rule-based bot, no A/B variant


@app.put("/leads/{phone_number}/bot-variant")
async def set_bot_variant_for_lead_endpoint(phone_number: str, update: BotVariantUpdate):
    """Manually pin which configured 'bot' (plain Popeye, a message-override
    variant, one with a live-AI model attached, etc.) answers this specific
    conversation — an admin override from the chat UI, independent of the
    random assignment new leads get."""
    try:
        from app.db.leads import set_bot_variant_for_lead

        variant_key = (update.variant_key or "").strip() or None
        success = await set_bot_variant_for_lead(phone_number=phone_number, variant_key=variant_key)

        if success:
            # set_bot_variant_for_lead() already deletes the persisted
            # bot_conversation_state row, but that alone only guarantees a
            # fresh re-read on a replica where this phone ISN'T already
            # sitting in conversation_manager.conversations (in-memory,
            # per-process). This admin action is meant to take effect on the
            # very next message, so patch THIS process's copy directly too —
            # closes the gap for the (by far most common) case where the
            # same replica that serves the admin panel also serves this
            # customer's WhatsApp messages. A different replica handling the
            # next message will still fall through correctly because the
            # persisted state was deleted.
            cached = conversation_manager.conversations.get(phone_number)
            if cached:
                cached.setdefault("metadata", {})["bot_variant"] = variant_key

            return {"status": "updated", "phone_number": phone_number, "bot_variant": variant_key}
        raise HTTPException(status_code=400, detail="Failed to set bot variant for lead")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error setting bot variant for lead: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/conversations/{phone_number}/mark-read")
async def mark_conversation_read(phone_number: str):
    """Mark a conversation as read (reset unread counter)"""
    try:
        success = await mark_conversation_as_read(phone_number)
        
        if success:
            return {
                "status": "success",
                "phone_number": phone_number,
                "message": "Conversation marked as read"
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to mark conversation as read")
    except Exception as e:
        logger.error(f"Error marking conversation as read: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class PriorityUpdate(BaseModel):
    priority: int  # 0 = none, 1 = high, 2 = medium, 3 = low, 4 = "Ya reservó"


@app.put("/api/conversations/{phone_number}/priority")
async def update_conversation_priority(phone_number: str, update: PriorityUpdate):
    """Update conversation priority level"""
    try:
        success = await update_lead_priority(
            phone_number=phone_number,
            priority=update.priority
        )
        
        if success:
            return {
                "status": "success",
                "phone_number": phone_number,
                "priority": update.priority,
                "message": f"Priority updated to {update.priority}"
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to update priority")
    except Exception as e:
        logger.error(f"Error updating priority: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class QualityRatingUpdate(BaseModel):
    quality: int  # 0 = sin calificar, 1-5 = calificación manual de la conversación (5 = mejor)


@app.put("/api/conversations/{phone_number}/quality")
async def update_conversation_quality(phone_number: str, update: QualityRatingUpdate):
    """Update the manual 1-5 quality rating for a conversation's bot handling"""
    try:
        success = await update_lead_quality_rating(
            phone_number=phone_number,
            quality_rating=update.quality
        )

        if success:
            return {
                "status": "success",
                "phone_number": phone_number,
                "quality": update.quality,
                "message": f"Quality rating updated to {update.quality}"
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to update quality rating")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating quality rating: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _get_bot_response_content(response_key: str, lang: str = "es") -> Optional[str]:
    """Return bot response content from DB for the given key and language, or None if not set."""
    try:
        from app.db.connection import get_connection
        col = {"es": "content_es", "en": "content_en", "pt": "content_pt"}.get(lang, "content_es")
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {col}, content_es FROM bot_responses WHERE response_key = %s", (response_key,))
                row = cur.fetchone()
        if row:
            return row[0] or row[1]  # fallback to es if requested lang is empty
    except Exception:
        pass
    return None


class QuickReplyRequest(BaseModel):
    menu_option: int
    translate_to: Optional[str] = None  # "en", "pt", "fr" or None


def _translate_text(text: str, target_lang: str) -> str:
    """Translate text using Groq LLM (synchronous helper for quick-reply flow)."""
    lang_names = {"en": "English", "pt": "Portuguese (Brazilian)", "fr": "French", "es": "Spanish"}
    lang_name = lang_names.get(target_lang)
    if not lang_name:
        return text
    try:
        from openai import OpenAI as _OAI
        client = _OAI(api_key=settings.groq_api_key, base_url="https://api.groq.com/openai/v1")
        resp = client.chat.completions.create(
            model="openai/gpt-oss-120b",  # llama-3.3-70b-versatile was removed from Groq's catalog (see app/bot/ai_handler.py)
            messages=[
                {"role": "system", "content": (
                    f"You are a translator. Translate the user's message to {lang_name}. "
                    "Keep every emoji exactly where it appears (don't remove, add, or move them), "
                    "and keep line breaks and any URLs/links unchanged. "
                    "Return ONLY the translated text, no explanations, no quotes."
                )},
                {"role": "user", "content": text},
            ],
            max_tokens=1024,
            temperature=0.1,
            reasoning_effort="low",  # gpt-oss spends part of max_tokens on a hidden reasoning trace — keep it small so it doesn't eat the translation (see ai_handler.py)
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.warning(f"Translation error (falling back to original): {e}")
        return text


@app.post("/api/conversations/{phone_number}/quick-reply")
async def send_quick_reply(phone_number: str, request: QuickReplyRequest):
    """Send automatic menu response to conversation"""
    try:
        from app.bot.faq import FAQHandler
        from app.bot.translations import get_text
        
        # Use the GLOBAL conversation_manager so metadata persists for the webhook
        conv_manager = conversation_manager
        faq_handler = FAQHandler()
        
        # Get lead info first (without updating name)
        lead = await get_or_create_lead(phone_number)
        customer_name = lead.get('customer_name', phone_number)
        
        # Get or create conversation with the correct customer name
        conversation = await conv_manager.get_conversation(phone_number, customer_name)
        language = conversation.get("metadata", {}).get("language", "es")

        # Determine response based on menu option
        response_text = ""
        menu_option = request.menu_option
        tgt_lang = (request.translate_to or "").strip().lower() or None

        async def _send(msg: str) -> None:
            """Translate (if requested) then send a WhatsApp text message."""
            out = await asyncio.to_thread(_translate_text, msg.strip(), tgt_lang) if tgt_lang else msg.strip()
            await whatsapp_client.send_text_message(to=phone_number, message=out)
            await save_conversation(phone_number=phone_number, customer_name=customer_name,
                                    message_text="", response_text=out,
                                    message_type="text", direction="outgoing")
            conversation["messages"].append({"role": "assistant", "content": out,
                                             "timestamp": datetime.now(CHILE_TZ).isoformat()})

        if menu_option == 0:
            # Saludo de Tomás — secuencia de 4 mensajes con pequeño delay entre cada uno
            first_name = customer_name.split()[0] if customer_name else customer_name
            sequence = [
                f"Hola {first_name}! 👋",
                "Cómo estas?",
                "soy Tomás de Hotboat, soy humano 🙂",
                "Cualquier duda aquí estamos para ayudar 🙌",
            ]
            for i, msg in enumerate(sequence):
                if i > 0:
                    await asyncio.sleep(1.5)
                await _send(msg)
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            return {"status": "success", "phone_number": phone_number,
                    "menu_option": menu_option,
                    "message_sent": f"Secuencia de {len(sequence)} mensajes enviada",
                    "whatsapp_response": {}}
        elif menu_option == 1:
            # Disponibilidad y horarios
            response_text = conv_manager._ask_for_reservation_date(conversation, language)
        elif menu_option == 2:
            # Precios por persona — usa lo configurado en "Configuración de
            # Respuestas" (bot_responses); "Precios Dinámicos" ya no interviene.
            response_text = faq_handler.get_response(
                "precio", language, phone=phone_number, customer_name=customer_name
            ) or _get_bot_response_content("precio", language)
        elif menu_option == 3:
            # Características del HotBoat
            response_text = _get_bot_response_content("caracteristicas", language) or faq_handler.get_response("caracteristicas", language)
        elif menu_option == 4:
            # Extras y promociones
            conversation["metadata"]["awaiting_extra_selection"] = True
            response_text = faq_handler.get_response("extras", language)
        elif menu_option == 5:
            # Ubicación y reseñas
            response_text = _get_bot_response_content("ubicación", language) or faq_handler.get_response("ubicación", language)
        elif menu_option == 6:
            # Alojamientos — equivale al flujo menú 6
            from app.utils.media_handler import get_alojamientos_images
            text_intro = get_text("accommodations_only_intro", language)
            await whatsapp_client.send_text_message(to=phone_number, message=text_intro)
            await save_conversation(
                phone_number=phone_number, customer_name=customer_name,
                message_text="", response_text=text_intro,
                message_type="text", direction="outgoing"
            )
            conversation["messages"].append({
                "role": "assistant", "content": text_intro,
                "timestamp": datetime.now(CHILE_TZ).isoformat()
            })
            image_paths = get_alojamientos_images()
            for idx, image_path in enumerate(image_paths, 1):
                try:
                    media_id_img = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")
                    if media_id_img:
                        caption = "📄 Información completa de alojamientos" if idx == 1 else None
                        await whatsapp_client.send_image_message(
                            to=phone_number, media_id=media_id_img, caption=caption
                        )
                        await asyncio.sleep(0.5)
                except Exception as img_err:
                    logger.warning(f"Could not send alojamiento image {idx}: {img_err}")
            conversation["metadata"]["accommodation_flow"] = {
                "step": "choosing_property", "property": None,
                "room_type": None, "guests": None,
                "checkin_date": None, "checkout_date": None,
            }
            for key in ("awaiting_packages_submenu", "experience_flow", "complete_packages_flow", "build_package_flow"):
                conversation["metadata"].pop(key, None)
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            return {
                "status": "success", "phone_number": phone_number,
                "menu_option": menu_option,
                "message_sent": f"Alojamientos: texto + {len(image_paths)} imágenes enviadas",
                "whatsapp_response": {}
            }
        elif menu_option == 8:
            # Packs Completos — equivale al flujo menú 7 → 1
            import os
            from app.utils.media_handler import PACKS_IMAGES_DIR
            pack_text = get_text("complete_packages_menu", language)
            resumen_path = os.path.join(PACKS_IMAGES_DIR, "resumen-packs.jpg")
            if os.path.exists(resumen_path):
                try:
                    media_id_img = await whatsapp_client.upload_media(resumen_path, mime_type="image/jpeg")
                    if media_id_img:
                        await whatsapp_client.send_image_message(
                            to=phone_number,
                            media_id=media_id_img,
                            caption="📦 Packs Completos HotBoat"
                        )
                        await asyncio.sleep(0.5)
                except Exception as img_err:
                    logger.warning(f"Could not send packs image: {img_err}")
            # Send the packs menu text
            await whatsapp_client.send_text_message(to=phone_number, message=pack_text)
            await save_conversation(
                phone_number=phone_number,
                customer_name=customer_name,
                message_text="",
                response_text=pack_text,
                message_type="text",
                direction="outgoing"
            )
            conversation["messages"].append({
                "role": "assistant",
                "content": pack_text,
                "timestamp": datetime.now(CHILE_TZ).isoformat()
            })
            # Set complete_packages_flow so the bot continues when user replies
            conversation["metadata"]["complete_packages_flow"] = {"step": "selecting_type"}
            # Clear any conflicting flows
            for key in ("awaiting_packages_submenu", "accommodation_flow", "experience_flow", "build_package_flow"):
                conversation["metadata"].pop(key, None)
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            return {
                "status": "success",
                "phone_number": phone_number,
                "menu_option": menu_option,
                "message_sent": "Packs Completos: imagen + texto enviados",
                "whatsapp_response": {}
            }
        elif menu_option == 10:
            # Bebestibles — opciones para celebrar (solo adultos)
            response_text = _get_bot_response_content("bebestibles", language) or (
                "🍷 *Opciones para celebrar* (solo adultos)\n\n"
                "$6.000 → Cerveza artesanal 330ml\n"
                "$15.000 → Vino reserva\n"
                "$26.000 → Champaña Riccadonna\n"
                "$20.000 → Pack de 4 cervezas artesanales"
            )
        elif menu_option == 9:
            # Alojamientos — read from bot_responses so it's editable from admin panel
            _col9 = {"en": "content_en", "pt": "content_pt"}.get(language, "content_es")
            _db9  = None
            try:
                from app.db.connection import get_connection as _gc9
                with _gc9() as _c9:
                    with _c9.cursor() as _cur9:
                        _cur9.execute(
                            f"SELECT COALESCE({_col9}, content_es) FROM bot_responses "
                            "WHERE menu_option = %s AND active = TRUE LIMIT 1",
                            (menu_option,)
                        )
                        _r9 = _cur9.fetchone()
                        if _r9 and _r9[0]:
                            _db9 = _r9[0]
            except Exception as _e9:
                logger.warning(f"alojamientos quick-reply DB lookup failed: {_e9}")
            response_text = _db9 or (
                "🏠 Para ver nuestros alojamientos disponibles y hacer tu reserva, visita nuestra página de reservas:\n\n"
                "👉 https://whatsapp.hotboat.cl/booking\n\n"
                "¡Ahí podrás ver disponibilidad, fotos y reservar directamente! ⚓"
            )
        elif menu_option == 11:
            # Traer comida o pedir aquí
            _db_comida = _get_bot_response_content("comida", language)
            sequence = [p.strip() for p in _db_comida.split("\n---\n")] if _db_comida else [
                "Pueden traer lo que quieran para comer o tomar 🍕🥗",
                "o pueden pedir aquí 🙂",
            ]
            for i, msg in enumerate(sequence):
                if i > 0:
                    await asyncio.sleep(1.5)
                await _send(msg)
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            return {"status": "success", "phone_number": phone_number,
                    "menu_option": menu_option, "message_sent": f"{len(sequence)} mensajes enviados",
                    "whatsapp_response": {}}
        elif menu_option == 12:
            # Lluvia
            _db_lluvia = _get_bot_response_content("lluvia", language)
            sequence = [p.strip() for p in _db_lluvia.split("\n---\n")] if _db_lluvia else [
                "Con lluvia la experiencia es aún mejor ☔🔥",
                "¡El HotBoat es una tina de agua caliente! La lluvia se siente increíble desde adentro 🌧️🛁",
                "Te pasamos sombreros para que no te llegue el agua en la cara todo el tiempo 🎩😄",
            ]
            for i, msg in enumerate(sequence):
                if i > 0:
                    await asyncio.sleep(1.5)
                await _send(msg)
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            return {"status": "success", "phone_number": phone_number,
                    "menu_option": menu_option, "message_sent": f"{len(sequence)} mensajes enviados",
                    "whatsapp_response": {}}
        elif menu_option == 13:
            # Niños
            _db_ninos = _get_bot_response_content("niños", language)
            sequence = [p.strip() for p in _db_ninos.split("\n---\n")] if _db_ninos else [
                "Sí!, los niños lo pasan increíble 🎉",
                "Pagan desde los 6 años, a los menores no los consideres en el número de personas de la reserva 👍",
            ]
            for i, msg in enumerate(sequence):
                if i > 0:
                    await asyncio.sleep(1.5)
                await _send(msg)
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            return {"status": "success", "phone_number": phone_number,
                    "menu_option": menu_option, "message_sent": f"{len(sequence)} mensajes enviados",
                    "whatsapp_response": {}}
        else:
            # Fallback: look up the response_key from bot_responses for this menu_option
            response_text = None
            try:
                with __import__('app.db.connection', fromlist=['get_connection']).get_connection() as _conn:
                    with _conn.cursor() as _cur:
                        _col = {"en": "content_en", "pt": "content_pt"}.get(language, "content_es")
                        _cur.execute(
                            f"SELECT COALESCE({_col}, content_es) FROM bot_responses "
                            "WHERE menu_option = %s AND active = TRUE LIMIT 1",
                            (menu_option,)
                        )
                        _row = _cur.fetchone()
                        if _row and _row[0]:
                            response_text = _row[0]
            except Exception as _e:
                logger.warning(f"Custom quick-reply DB lookup failed: {_e}")
            if not response_text:
                raise HTTPException(status_code=400, detail="Invalid menu option")
        
        # Split on --- separator to support multi-message responses, then send
        sequence = [p.strip() for p in response_text.split("\n---\n") if p.strip()]
        for i, msg in enumerate(sequence):
            if i > 0:
                await asyncio.sleep(1.5)
            await _send(msg)
        
        # Update last interaction
        conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
        
        return {
            "status": "success",
            "phone_number": phone_number,
            "menu_option": menu_option,
            "message_sent": f"{len(sequence)} mensaje(s) enviado(s)" if len(sequence) > 1 else (response_text[:100] + "..." if len(response_text) > 100 else response_text),
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending quick reply: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


# ── Per-user custom quick replies — /chat iframe surface (cookie-session
# based, see _get_session_admin_user_name) ─────────────────────────────────
# Management (add/edit/delete) is x-admin-key based, in bot_config_router.py
# — these two just read/send against whatever the logged-in /chat session's
# admin_user_name already has.

@app.get("/api/custom-quick-replies/mine")
async def get_my_custom_quick_replies(http_request: Request):
    """Used=False (plus no replies) tells app.js to keep showing the legacy
    menu_option-driven quick-reply bar unchanged — the default experience
    for anyone (including the shared/master-key login) who hasn't set up
    their own snippets yet."""
    admin_user_name = _get_session_admin_user_name(http_request)
    if not admin_user_name:
        return {"use_custom": False, "replies": []}
    from app.db.connection import get_connection
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, label, message FROM custom_quick_replies
                WHERE admin_user_name = %s ORDER BY sort_order, id
            """, (admin_user_name,))
            rows = cur.fetchall()
    if not rows:
        return {"use_custom": False, "replies": []}
    return {"use_custom": True, "replies": [{"id": r[0], "label": r[1], "message": r[2]} for r in rows]}


class CustomQuickReplySend(BaseModel):
    id: int
    translate_to: Optional[str] = None


@app.post("/api/conversations/{phone_number}/custom-quick-reply")
async def send_custom_quick_reply(phone_number: str, body: CustomQuickReplySend, http_request: Request):
    admin_user_name = _get_session_admin_user_name(http_request)
    if not admin_user_name:
        raise HTTPException(401, "Sesión no identificada")
    from app.db.connection import get_connection
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT message, marks_csat_sent FROM custom_quick_replies WHERE id = %s AND admin_user_name = %s",
                (body.id, admin_user_name),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Respuesta rápida no encontrada")
    message, marks_csat_sent = row

    lead = await get_or_create_lead(phone_number)
    customer_name = lead.get('customer_name', phone_number)
    first_name = customer_name.split()[0] if customer_name else customer_name
    tgt_lang = (body.translate_to or "").strip().lower() or None
    conversation = await conversation_manager.get_conversation(phone_number, customer_name)

    # "\n---\n" splits the snippet into a sequence of separate WhatsApp
    # messages (same convention as the legacy menu_option quick-replies), and
    # "{first_name}" is substituted with the lead's first name, same as the
    # legacy hardcoded "Tomás" greeting.
    sequence = [p.strip().replace("{first_name}", first_name) for p in message.split("\n---\n") if p.strip()]
    sent = []
    for i, part in enumerate(sequence):
        if i > 0:
            await asyncio.sleep(1.5)
        out = await asyncio.to_thread(_translate_text, part, tgt_lang) if tgt_lang else part
        await whatsapp_client.send_text_message(to=phone_number, message=out)
        await save_conversation(phone_number=phone_number, customer_name=customer_name,
                                message_text="", response_text=out,
                                message_type="text", direction="outgoing")
        conversation["messages"].append({"role": "assistant", "content": out,
                                         "timestamp": datetime.now(CHILE_TZ).isoformat()})
        sent.append(out)
    conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()

    if marks_csat_sent:
        # This snippet IS the 24h check-in survey (sent manually, early) — mark
        # it sent in pending_csat_surveys so run_csat_survey_scheduler() doesn't
        # also send it automatically later for this same window. Upsert because
        # a row may not exist yet (schedule_csat_survey only runs on the
        # inbound-message path).
        try:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO pending_csat_surveys (phone_number, contact_name, due_at, sent_at, responded_at)
                        VALUES (%s, %s, NOW(), NOW(), NULL)
                        ON CONFLICT (phone_number) DO UPDATE SET sent_at = NOW()
                    """, (phone_number, customer_name))
                conn.commit()
        except Exception as e:
            logger.warning(f"Could not mark csat survey as sent for {phone_number}: {e}")

    return {
        "status": "success", "phone_number": phone_number,
        "message_sent": f"{len(sent)} mensaje(s) enviado(s)" if len(sent) > 1 else (sent[0] if sent else ""),
    }


# ============================================================================
# PUSH NOTIFICATIONS ENDPOINTS
# ============================================================================

class PushTokenRegister(BaseModel):
    token: str  # Expo push token
    device_info: Optional[Dict] = None


class PushTokenUnregister(BaseModel):
    token: str


class PushTestNotification(BaseModel):
    title: str
    body: str


@app.post("/api/push/register")
async def register_push_token(request: PushTokenRegister):
    """Register a device for push notifications"""
    try:
        success = await push_notifier.register_push_token(
            token=request.token,
            device_info=request.device_info
        )
        
        if success:
            return {
                "status": "success",
                "message": "Push token registered successfully"
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to register push token")
            
    except Exception as e:
        logger.error(f"Error registering push token: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/push/unregister")
async def unregister_push_token(request: PushTokenUnregister):
    """Unregister a device from push notifications"""
    try:
        success = await push_notifier.unregister_push_token(token=request.token)
        
        if success:
            return {
                "status": "success",
                "message": "Push token unregistered successfully"
            }
        else:
            raise HTTPException(status_code=400, detail="Failed to unregister push token")
            
    except Exception as e:
        logger.error(f"Error unregistering push token: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/push/test")
async def send_test_notification(request: PushTestNotification):
    """Send a test push notification to all registered devices"""
    try:
        success = await push_notifier.send_notification(
            title=request.title,
            body=request.body,
            priority="high"
        )
        
        if success:
            return {
                "status": "success",
                "message": "Test notification sent"
            }
        else:
            return {
                "status": "warning",
                "message": "No devices registered or notification failed"
            }
            
    except Exception as e:
        logger.error(f"Error sending test notification: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/push/status")
async def push_status(x_admin_key: str = Header(...)):
    """Return registered push tokens with diagnostic info"""
    settings = get_settings()
    if x_admin_key != settings.admin_api_key:
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT token, device_info, created_at, last_used_at
                    FROM push_tokens
                    ORDER BY last_used_at DESC
                """)
                rows = cur.fetchall()
                tokens = []
                for row in rows:
                    token, device_info, created_at, last_used_at = row
                    short = token[-12:] if token else "?"
                    tokens.append({
                        "token_suffix": f"...{short}",
                        "device_info": device_info,
                        "created_at": created_at.isoformat() if created_at else None,
                        "last_used_at": last_used_at.isoformat() if last_used_at else None,
                        "active": last_used_at is not None and (
                            (datetime.now() - last_used_at.replace(tzinfo=None)).days < 90
                        )
                    })
                return {"total": len(tokens), "tokens": tokens}
    except Exception as e:
        logger.error(f"Error getting push status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/push/web-status")
async def push_web_status(x_admin_key: str = Header(...)):
    """Return registered Web Push subscriptions with diagnostic info."""
    settings = get_settings()
    if x_admin_key != settings.admin_api_key:
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT endpoint, created_at, last_used_at
                    FROM web_push_subscriptions
                    ORDER BY last_used_at DESC NULLS LAST
                """)
                rows = cur.fetchall()
                subs = []
                for endpoint, created_at, last_used_at in rows:
                    short = endpoint[-30:] if endpoint else "?"
                    active = last_used_at is not None and (
                        (datetime.now() - last_used_at.replace(tzinfo=None)).days < 90
                    )
                    subs.append({
                        "endpoint_suffix": f"...{short}",
                        "created_at": created_at.isoformat() if created_at else None,
                        "last_used_at": last_used_at.isoformat() if last_used_at else None,
                        "active": active,
                    })
        return {"total": len(subs), "subscriptions": subs}
    except Exception as e:
        logger.error(f"Error getting web push status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# MESSAGE REACTIONS ENDPOINT
# ============================================================================

class MessageReaction(BaseModel):
    emoji: str
    phone_number: str


@app.post("/api/messages/{message_id}/react")
async def react_to_message(message_id: int, reaction: MessageReaction):
    """Send a reaction to a WhatsApp message"""
    try:
        logger.info(f"📨 Received reaction request: message_id={message_id}, emoji={reaction.emoji}, phone={reaction.phone_number}")
        
        from app.db.connection import get_connection
        from app.whatsapp.client import WhatsAppClient

        # Get the WhatsApp message ID from database
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT message_id, phone_number
                    FROM whatsapp_conversations
                    WHERE id = %s
                """, (message_id,))

                result = cur.fetchone()
                logger.info(f"🔍 Database query result: {result}")
                
                if not result:
                    logger.error(f"❌ Message {message_id} not found in database")
                    raise HTTPException(status_code=404, detail="Message not found")

                whatsapp_message_id = result[0]
                phone_number = result[1]
                
                logger.info(f"📱 WhatsApp message_id: {whatsapp_message_id}, phone: {phone_number}")

                if not whatsapp_message_id:
                    logger.error(f"❌ Message {message_id} has no WhatsApp message ID")
                    raise HTTPException(status_code=400, detail="Message does not have a WhatsApp message ID")

        # Send reaction via WhatsApp API
        client = WhatsAppClient()
        logger.info(f"📤 Sending reaction to WhatsApp API...")
        response = await client.send_reaction(
            to=reaction.phone_number,
            message_id=whatsapp_message_id,
            emoji=reaction.emoji
        )

        logger.info(f"✅ Reaction {reaction.emoji} sent to message {whatsapp_message_id}")

        return {
            "status": "success",
            "message_id": message_id,
            "whatsapp_message_id": whatsapp_message_id,
            "emoji": reaction.emoji,
            "whatsapp_response": response
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error sending reaction: {e}")
        logger.error(f"❌ Error type: {type(e).__name__}")
        logger.error(f"❌ Error details: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class ConversationImport(BaseModel):
    phone_number: str
    customer_name: Optional[str] = None
    conversations: List[dict]  # List of {message, response, timestamp, direction, message_id}


@app.post("/import/conversations")
async def import_conversations(data: ConversationImport):
    """Import existing conversation history"""
    try:
        imported_count = await import_conversation_batch(
            conversations=data.conversations,
            phone_number=data.phone_number,
            customer_name=data.customer_name
        )
        
        return {
            "status": "success",
            "phone_number": data.phone_number,
            "imported": imported_count,
            "total": len(data.conversations)
        }
    except Exception as e:
        logger.error(f"Error importing conversations: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Kia-Ai API Endpoints

@app.get("/api/conversations")
async def get_conversations_list(limit: int = Query(50, ge=1, le=1000)):
    """Get list of all conversations with latest messages"""
    try:
        conversations = await get_recent_conversations(limit=limit)
        return {
            "conversations": conversations,
            "total": len(conversations)
        }
    except Exception as e:
        logger.error(f"Error getting conversations: {e}")
        return {
            "conversations": [],
            "total": 0,
            "error": str(e)
        }


@app.get("/api/conversations/search")
async def search_conversations(q: str = Query(..., min_length=3)):
    """Search conversations by phone number (partial match). Finds conversations even if not in recent list."""
    try:
        results = await search_conversations_by_phone(q, limit=20)
        return {
            "conversations": results,
            "total": len(results)
        }
    except Exception as e:
        logger.error(f"Error searching conversations: {e}")
        return {
            "conversations": [],
            "total": 0,
            "error": str(e)
        }


@app.get("/api/conversations/search-messages")
async def search_messages(q: str = Query(..., min_length=2)):
    """Search for text across ALL messages in the database. Returns conversations that contain the search term."""
    import asyncio
    try:
        logger.info(f"Searching messages for: '{q}'")
        # Run blocking DB query in thread pool to avoid blocking event loop
        results = await asyncio.to_thread(search_messages_in_all_conversations_sync, q, 50)
        logger.info(f"Search found {len(results)} conversations")
        return {
            "conversations": results,
            "total": len(results)
        }
    except Exception as e:
        logger.error(f"Error searching messages: {e}", exc_info=True)
        return {
            "conversations": [],
            "total": 0,
            "error": str(e)
        }


# In-memory cache so we only call the LLM when there are new messages.
# phone_number -> {"key": <last msg timestamp>, "data": {...}}
_booking_ctx_ai_cache: Dict[str, dict] = {}


def _ai_extract_booking(history: list) -> dict:
    """Use Groq/llama to extract reservation date/time/people from customer messages.

    Only customer (incoming) messages are sent to avoid bot noise like price lists
    or 'Fecha: N/A' placeholders that confuse the model.
    """
    import json as _json
    from openai import OpenAI

    # Only incoming (customer) messages — they are the source of date/time/people
    customer_msgs = [
        m["message_text"].strip()
        for m in history
        if m.get("direction") == "incoming"
        and isinstance(m.get("message_text"), str)
        and m.get("message_text").strip()
    ]
    recent = customer_msgs[-20:]  # last 20 customer turns is more than enough
    if not recent:
        return {}

    transcript = "\n".join(f"- {t}" for t in recent)

    today = datetime.now(CHILE_TZ)
    weekdays_es = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    today_str = f"{today.strftime('%Y-%m-%d')} ({weekdays_es[today.weekday()]})"

    # Build next-weekday reference for the prompt so the model can resolve "miércoles" etc.
    next_days = {}
    for delta in range(1, 8):
        d = today + timedelta(days=delta)
        next_days[weekdays_es[d.weekday()]] = d.strftime("%Y-%m-%d")
    next_days_hint = ", ".join(f"{k} → {v}" for k, v in next_days.items())

    system = (
        "Eres un extractor de datos de reserva para una empresa de paseos en bote en Chile. "
        f"Hoy es {today_str}. "
        f"Próximos días de semana: {next_days_hint}. "
        "Lee los mensajes del CLIENTE (solo ellos) e identifica la fecha, hora y número de personas "
        "que quiere reservar. Usa SIEMPRE la mención MÁS RECIENTE. "
        "Resuelve fechas relativas con los datos de hoy: 'mañana', 'miércoles', 'jueves 25', etc. "
        "El número de personas es lo que el cliente menciona querer reservar (ej: 'somos 4', 'para 3'). "
        "Responde SOLO un objeto JSON con: "
        "date_iso (YYYY-MM-DD o null), date_display (texto corto en español ej '25 de junio' o null), "
        "time (HH:MM en 24h o null), people (entero o null). "
        "Si un dato no se menciona explícitamente, pon null."
    )

    try:
        client = OpenAI(
            api_key=settings.groq_api_key,
            base_url="https://api.groq.com/openai/v1",
        )
        resp = client.chat.completions.create(
            model="openai/gpt-oss-120b",  # llama-3.3-70b-versatile was removed from Groq's catalog (see app/bot/ai_handler.py)
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": f"Mensajes del cliente:\n{transcript}"},
            ],
            response_format={"type": "json_object"},
            temperature=0,
            max_tokens=150,
            reasoning_effort="low",  # gpt-oss's hidden reasoning trace would otherwise eat this tight budget and return empty JSON (see ai_handler.py)
        )
        data = _json.loads(resp.choices[0].message.content)
        return {
            "date_iso": data.get("date_iso") or None,
            "date_display": data.get("date_display") or None,
            "time": data.get("time") or None,
            "quantity": str(data["people"]) if data.get("people") else None,
        }
    except Exception as e:
        logger.warning(f"AI booking extraction failed: {e}")
        return {}


@app.get("/api/conversations/{phone_number}/booking-context")
async def get_booking_context(phone_number: str):
    """Return name/phone/email + reservation date/time/people for the chat admin panel."""
    import re as _re
    lead = await get_or_create_lead(phone_number)

    # Pull pending_reservation from conversation state — in-memory first (this
    # replica may already have it warm), else the shared DB-persisted state
    # (another replica handled this customer's messages).
    pending: dict = {}
    conv_state = conversation_manager.conversations.get(phone_number)
    if not conv_state:
        conv_state = await conversation_manager._load_persisted_conversation_state(phone_number)
    if conv_state:
        meta = conv_state.get("metadata", {})
        pending = meta.get("pending_reservation") or {}

    history = await get_conversation_history(phone_number, limit=80)

    # Email via cheap regex (reliable)
    email = ""
    email_rx = _re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
    for msg in reversed(history):
        text = msg.get("message_text", "") or ""
        if isinstance(text, str):
            m = email_rx.search(text)
            if m:
                email = m.group(0)
                break

    # Date/time/people via AI (handles natural language), cached by last message
    last_key = history[-1].get("timestamp") if history else None
    cached = _booking_ctx_ai_cache.get(phone_number)
    if cached and cached.get("key") == last_key:
        ai_data = cached["data"]
    else:
        ai_data = await asyncio.to_thread(_ai_extract_booking, history)
        _booking_ctx_ai_cache[phone_number] = {"key": last_key, "data": ai_data}

    # Live pending_reservation takes priority; AI fills the rest
    date_display = pending.get("date") or ai_data.get("date_display")
    time_val = pending.get("time") or ai_data.get("time")
    quantity = pending.get("quantity") or ai_data.get("quantity")
    date_iso = (pending.get("date_obj_iso") or "")[:10] or ai_data.get("date_iso")

    return {
        "name": lead.get("customer_name", ""),
        "phone": phone_number,
        "email": email,
        "date_display": date_display,
        "date_iso": date_iso,
        "time": time_val,
        "quantity": quantity,
    }


@app.get("/api/conversations/{phone_number}")
async def get_conversation_detail(
    phone_number: str,
    limit: int = Query(50, ge=1, le=500),
    before: Optional[str] = None
):
    """Get full conversation history for a specific phone number with optional pagination"""
    try:
        lead = await get_or_create_lead(phone_number)

        from app.db.leads import get_crm_summary_for_phone
        crm_summary = get_crm_summary_for_phone(phone_number)

        before_dt = None
        if before:
            try:
                before_dt = datetime.fromisoformat(before)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid 'before' timestamp format.")
        
        messages_result = await get_conversation_history(
            phone_number,
            limit=limit,
            before=before_dt,
            return_has_more=True
        )
        
        if isinstance(messages_result, tuple):
            messages, has_more, next_cursor = messages_result
        else:
            messages = messages_result
            has_more = False
            next_cursor = None
        
        return {
            "lead": lead,
            "crm_summary": crm_summary,
            "messages": messages,
            "total_messages": len(messages),
            "has_more": has_more,
            "next_cursor": next_cursor
        }
    except Exception as e:
        logger.error(f"Error getting conversation detail: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/conversations/{phone_number}")
async def delete_conversation_history(phone_number: str):
    """Permanently delete all stored WhatsApp messages for a phone number.
    Used from the admin chat UI to clear test/personal conversations."""
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM whatsapp_conversations WHERE phone_number = %s", (phone_number,))
                deleted = cur.rowcount
            conn.commit()
        return {"ok": True, "deleted": deleted}
    except Exception as e:
        logger.error(f"Error deleting conversation history for {phone_number}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class TranslateRequest(BaseModel):
    text: str
    target_lang: str  # "en", "pt", "fr"


@app.post("/api/translate")
async def translate_message(request: TranslateRequest):
    """Translate text using Groq LLM."""
    lang_names = {
        "en": "English",
        "pt": "Portuguese (Brazilian)",
        "fr": "French",
        "es": "Spanish",
    }
    lang_name = lang_names.get(request.target_lang)
    if not lang_name:
        raise HTTPException(status_code=400, detail="target_lang must be en, pt, fr or es")
    translated = await asyncio.to_thread(_translate_text, request.text, request.target_lang)
    return {"translated": translated, "target_lang": request.target_lang}


class SendMessageRequest(BaseModel):
    to: str  # Phone number with country code (no +)
    message: Optional[str] = None
    type: str = "text"  # "text" or "image"
    image_url: Optional[str] = None
    caption: Optional[str] = None


def _claim_conversation_if_operator_reply(http_request: Request, lead: dict | None, phone_number: str) -> str | None:
    """Who's actually sending this reply, per the session cookie (see
    _get_session_variant_key + POST /api/admin/chat-login above) — None for
    the plain shared chat login, or when the logged-in admin_users entry
    has no variant_key linked. When it IS a human-answered variant (Tomás,
    Esteban, ...) different from whoever the lead is currently pinned to,
    this is exactly the "someone else took over the conversation" moment:
    reassign the lead for real (not just cosmetically) so the next incoming
    message routes to the right person's notifications too — mutates
    lead["bot_variant"] in place so the caller's own save_conversation stamp
    picks up the new value. Returns the resolved sender_variant_key (or
    None) either way, for the caller to stamp onto its outgoing message —
    see whatsapp_conversations.bot_variant, which conversion analytics will
    read instead of whatsapp_leads.bot_variant's current-only value."""
    sender_variant_key = _get_session_variant_key(http_request)
    if sender_variant_key and lead and sender_variant_key != lead.get("bot_variant"):
        try:
            from app.db.connection import get_connection as _get_conn_sync
            with _get_conn_sync() as _conn:
                with _conn.cursor() as _cur:
                    _cur.execute(
                        "SELECT is_human FROM bot_ab_variants WHERE variant_key = %s",
                        (sender_variant_key,),
                    )
                    _row = _cur.fetchone()
                    if _row and _row[0]:
                        _previous_variant = lead.get("bot_variant")
                        _cur.execute(
                            "UPDATE whatsapp_leads SET bot_variant = %s, bot_enabled = FALSE, updated_at = NOW() "
                            "WHERE phone_number = %s",
                            (sender_variant_key, phone_number),
                        )
                        _conn.commit()
                        lead["bot_variant"] = sender_variant_key
                        logger.info(
                            f"👤 {sender_variant_key} tomó la conversación de {phone_number} "
                            f"(antes: {_previous_variant})"
                        )
        except Exception as reassign_error:
            logger.warning(f"Could not reassign {phone_number} to {sender_variant_key}: {reassign_error}")
    return sender_variant_key


@app.post("/api/send-message")
async def send_custom_message(request: SendMessageRequest, http_request: Request):
    """Send a custom WhatsApp message through Kia-Ai"""
    try:
        # Validate inputs
        if not request.to:
            raise HTTPException(status_code=400, detail="Phone number is required")
        
        is_image = (request.type or "text").lower() == "image" or bool(request.image_url)
        
        if is_image:
            if not request.image_url:
                raise HTTPException(status_code=400, detail="image_url is required for image messages")
            if request.message and len(request.message) > 4096:
                raise HTTPException(status_code=400, detail="Caption too long (max 4096 characters)")
        else:
            if not request.message:
                raise HTTPException(status_code=400, detail="Message is required for text messages")
            if len(request.message) > 4096:
                raise HTTPException(status_code=400, detail="Message too long (max 4096 characters)")
        
        # Preload lead info (used for logging and manual handover activation)
        lead = None
        try:
            lead = await get_or_create_lead(request.to)
        except Exception as lead_error:
            logger.error(f"Error loading lead before send: {lead_error}")
            # Continue even if lead lookup fails

        sender_variant_key = _claim_conversation_if_operator_reply(http_request, lead, request.to)

        message_id = ""
        result = {}
        message_type = "text"
        
        if is_image:
            caption = request.caption or request.message or ""
            result = await whatsapp_client.send_image_message(request.to, request.image_url, caption=caption or None)
            message_id = result.get('messages', [{}])[0].get('id', '')
            message_type = "image"
        else:
            # WhatsApp acepta el texto libre con 200 OK aunque el cliente esté
            # fuera de la ventana de 24h — el rechazo real ('re-engagement')
            # llega recién después por un webhook de estado async, cuando ya
            # creemos que se entregó. No confiamos en la respuesta síncrona:
            # chequeamos primero en nuestra propia DB si escribió de verdad.
            from app.db.queries import has_recent_inbound_message
            _window_blocked = not await has_recent_inbound_message(request.to)
            result = None
            if not _window_blocked:
                try:
                    result = await whatsapp_client.send_text_message(request.to, request.message)
                except httpx.HTTPStatusError as _wae:
                    from app.whatsapp.reservation_template import is_24h_window_error
                    if not is_24h_window_error(_wae):
                        raise
                    _window_blocked = True
            if _window_blocked:
                import os as _os
                _tmpl = (_os.getenv("WA_REENGAGE_TEMPLATE", "") or "").strip()
                if _tmpl:
                    # La plantilla "contactar_cliente_por_reserva" necesita datos de LA
                    # reserva del cliente (nombre, fecha, hora) + el booking_ref para el
                    # botón dinámico (/mireserva/{ref}). Los buscamos por su teléfono.
                    from app.booking.db import get_relevant_booking_by_phone
                    from app.whatsapp.reservation_template import send_reservation_contact_template
                    _bk = get_relevant_booking_by_phone(request.to)
                    if not _bk:
                        raise HTTPException(status_code=409, detail=(
                            "No encontramos una reserva asociada a este número para "
                            "completar la plantilla de contacto — no se pudo enviar."))
                    _name = _bk["customer_name"] or (lead.get('customer_name') if lead else '') or "cliente"
                    _tr = await send_reservation_contact_template(
                        phone=request.to, booking_ref=_bk["booking_ref"], customer_name=_name,
                        booking_date=_bk["booking_date"], booking_time=_bk["booking_time"])
                    _tid = _tr.get('messages', [{}])[0].get('id', '')
                    try:
                        from app.whatsapp.reservation_template import _fmt_fecha
                        _logged_text = (
                            f"📋 Plantilla '{_tmpl}' enviada — "
                            f"Nombre: {_name} · Servicio: HotBoat · "
                            f"Fecha: {_fmt_fecha(_bk['booking_date']) if _bk['booking_date'] else ''} · "
                            f"Hora: {(_bk['booking_time'] or '')[:5]} · "
                            f"Botón: Ver mi reserva → /mireserva/{_bk['booking_ref']}"
                        )
                        await save_conversation(
                            phone_number=request.to,
                            customer_name=lead.get('customer_name', request.to) if lead else request.to,
                            message_text='',
                            response_text=_logged_text,
                            message_type='text', message_id=_tid or None, direction='outgoing',
                            bot_variant=sender_variant_key or (lead.get('bot_variant') if lead else None))
                    except Exception:
                        pass
                    return {
                        "status": "sent_template",
                        "to": request.to,
                        "message_id": _tid,
                        "note": ("El cliente no te había escrito en 24h, así que WhatsApp no permite "
                                 "texto libre. Le enviamos la plantilla de re-enganche; cuando responda "
                                 "podrás escribirle libremente."),
                    }
                raise HTTPException(status_code=409, detail=(
                    "El cliente no te ha escrito en las últimas 24 horas. WhatsApp solo permite "
                    "enviar una plantilla aprobada fuera de esa ventana (no texto libre). "
                    "Configura la variable WA_REENGAGE_TEMPLATE con el nombre de tu plantilla aprobada."))
            message_id = result.get('messages', [{}])[0].get('id', '')
            message_type = "text"
        
        # If this is the manual handover trigger, silence the bot for this conversation
        try:
            trigger_text = request.message or request.caption or ""
            if trigger_text and conversation_manager.is_manual_handover_trigger(trigger_text):
                await conversation_manager.activate_manual_handover(
                    phone_number=request.to,
                    contact_name=lead.get('customer_name', request.to) if lead else request.to
                )
                logger.info(f"Manual handover activated for {request.to} via custom message trigger")
        except Exception as handover_error:
            logger.warning(f"Could not activate manual handover for {request.to}: {handover_error}")
        
        # Log in database
        db_id = None
        try:
            db_id = await save_conversation(
                phone_number=request.to,
                customer_name=lead.get('customer_name', request.to) if lead else request.to,
                message_text=(request.caption or request.message or "") if message_type == "image" else '',
                response_text=(request.image_url or request.caption or request.message or ""),
                message_type=message_type,
                message_id=message_id or None,
                direction='outgoing',
                bot_variant=sender_variant_key or (lead.get('bot_variant') if lead else None),
            )
        except Exception as db_error:
            logger.error(f"Error storing message in DB: {db_error}")
            # Don't fail the request if DB logging fails

        # Same id format get_conversation_history() will use once this row shows
        # up in a refresh — lets Kia-Ai's optimistic bubble and the refreshed one
        # be recognized as the same message instead of showing up twice.
        frontend_id = None
        if db_id is not None:
            frontend_id = f"{db_id}_out" if message_type == "text" else f"{db_id}"

        return {
            "status": "sent",
            "to": request.to,
            "message_id": message_id,
            "frontend_id": frontend_id,
            "details": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending custom message: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to send message: {str(e)}")


@app.post("/api/upload-and-send-image")
async def upload_and_send_image(
    http_request: Request,
    image: UploadFile,
    to: str = Form(...),
    caption: Optional[str] = Form(None)
):
    """
    Upload an image file and send it via WhatsApp
    
    Args:
        image: Image file to upload
        to: Recipient phone number
        caption: Optional caption for the image
    """
    try:
        from PIL import Image as PILImage
        import tempfile
        
        # Validate inputs
        if not to:
            raise HTTPException(status_code=400, detail="Phone number is required")
        
        if not image:
            raise HTTPException(status_code=400, detail="Image file is required")
        
        # Validate file type
        if not image.content_type or not image.content_type.startswith('image/'):
            raise HTTPException(status_code=400, detail="File must be an image")
        
        # Read file contents
        contents = await image.read()
        original_size_mb = len(contents) / (1024 * 1024)
        logger.info(f"📥 Processing image {image.filename} ({original_size_mb:.2f} MB) from {to}")
        
        # Save to temporary file for processing
        with tempfile.NamedTemporaryFile(delete=False, suffix='_original') as temp_file:
            temp_file.write(contents)
            original_path = temp_file.name
        
        # Process image with Pillow to ensure WhatsApp compatibility and compress if needed
        try:
            img = PILImage.open(original_path)
            
            logger.info(f"🎨 Original image format: {img.format}, mode: {img.mode}, size: {img.size}")
            
            # Convert to RGB if needed (removes alpha channel, converts CMYK, P3, etc.)
            if img.mode not in ('RGB', 'L'):  # L is grayscale
                logger.info(f"🔄 Converting image from {img.mode} to RGB")
                # If image has transparency, paste on white background
                if img.mode in ('RGBA', 'LA', 'PA'):
                    background = PILImage.new('RGB', img.size, (255, 255, 255))
                    if img.mode == 'P':
                        img = img.convert('RGBA')
                    background.paste(img, mask=img.split()[-1] if img.mode in ('RGBA', 'LA') else None)
                    img = background
                else:
                    img = img.convert('RGB')
            
            # WhatsApp has a 5MB limit, so we need to compress intelligently
            MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB in bytes
            
            # Start with reasonable dimensions
            max_dimension = 1600
            quality = 85
            
            # If the image is huge, reduce dimensions more aggressively
            if original_size_mb > 10:
                max_dimension = 1200
                quality = 75
            elif original_size_mb > 20:
                max_dimension = 1000
                quality = 70
            
            # Resize if too large
            if img.width > max_dimension or img.height > max_dimension:
                logger.info(f"📏 Resizing image from {img.size} to fit {max_dimension}x{max_dimension}")
                img.thumbnail((max_dimension, max_dimension), PILImage.Resampling.LANCZOS)
                logger.info(f"✅ Resized to {img.size}")
            
            # Try to compress until file size is acceptable
            processed_path = tempfile.NamedTemporaryFile(delete=False, suffix='.jpg').name
            attempts = 0
            max_attempts = 5
            
            while attempts < max_attempts:
                # Save with current settings
                img.save(processed_path, 'JPEG', quality=quality, optimize=True)
                file_size = os.path.getsize(processed_path)
                file_size_mb = file_size / (1024 * 1024)
                
                logger.info(f"🔄 Attempt {attempts + 1}: quality={quality}, size={file_size_mb:.2f}MB")
                
                if file_size <= MAX_FILE_SIZE:
                    logger.info(f"✅ Image compressed successfully: {file_size_mb:.2f}MB (from {original_size_mb:.2f}MB)")
                    break
                
                # If still too large, reduce quality or dimensions
                if quality > 60:
                    quality -= 10
                else:
                    # If quality is already low, reduce dimensions
                    current_max = max(img.width, img.height)
                    new_max = int(current_max * 0.8)  # Reduce by 20%
                    logger.info(f"📏 Further reducing dimensions to {new_max}x{new_max}")
                    img.thumbnail((new_max, new_max), PILImage.Resampling.LANCZOS)
                    quality = 70  # Reset quality a bit
                
                attempts += 1
            
            # Check final size
            final_size = os.path.getsize(processed_path)
            if final_size > MAX_FILE_SIZE:
                logger.warning(f"⚠️ Image still large after compression: {final_size / (1024 * 1024):.2f}MB")
                # We'll try to send it anyway, WhatsApp will reject if truly too large
            
            # Clean up original
            os.unlink(original_path)
            
            temp_path = processed_path
            
        except Exception as img_error:
            logger.error(f"❌ Error processing image: {img_error}")
            # If processing fails, try with original
            temp_path = original_path
        
        try:
            # Upload to WhatsApp (always use image/jpeg after processing)
            logger.info(f"📤 Uploading processed image to WhatsApp...")
            media_id = await whatsapp_client.upload_media(temp_path, 'image/jpeg')
            
            if not media_id:
                raise HTTPException(status_code=500, detail="Failed to upload image to WhatsApp")
            
            logger.info(f"✅ Image uploaded successfully, media_id: {media_id}")
            
            # Send image message
            result = await whatsapp_client.send_image_message(
                to=to,
                media_id=media_id,
                caption=caption
            )
            
            message_id = result.get('messages', [{}])[0].get('id', '')
            
            # Get lead info
            lead = None
            try:
                lead = await get_or_create_lead(to)
            except Exception as lead_error:
                logger.error(f"Error loading lead: {lead_error}")

            sender_variant_key = _claim_conversation_if_operator_reply(http_request, lead, to)

            # Log in database
            db_id = None
            try:
                # Save with the media URL so it can be displayed in the interface
                media_url = f"/api/media/{media_id}"
                db_id = await save_conversation(
                    phone_number=to,
                    customer_name=lead.get('customer_name', to) if lead else to,
                    message_text=caption or '',
                    response_text=media_url,
                    message_type="image",
                    message_id=message_id or None,
                    direction='outgoing',
                    bot_variant=sender_variant_key or (lead.get('bot_variant') if lead else None),
                )
            except Exception as db_error:
                logger.error(f"Error storing message in DB: {db_error}")

            return {
                "status": "sent",
                "to": to,
                "message_id": message_id,
                "frontend_id": f"{db_id}" if db_id is not None else None,
                "media_id": media_id,
                "media_url": media_url,
                "details": result
            }
            
        finally:
            # Clean up temporary file
            try:
                os.unlink(temp_path)
            except Exception:
                pass
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading and sending image: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to send image: {str(e)}")


def _convert_to_whatsapp_audio(input_path: str, output_path: str) -> bool:
    """Convert any browser audio (webm/mp4/etc) to AAC/M4A for WhatsApp delivery.
    AAC in MP4 container is universally supported by WhatsApp on all devices.
    """
    try:
        import subprocess
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-y", "-i", input_path,
             "-c:a", "aac", "-b:a", "64k", "-ac", "1",
             "-movflags", "+faststart", output_path],
            capture_output=True, timeout=30
        )
        if result.returncode != 0:
            logger.warning(f"ffmpeg conversion stderr: {result.stderr.decode(errors='replace')}")
            return False
        return True
    except Exception as e:
        logger.warning(f"Audio conversion failed: {e}")
        return False


@app.post("/api/upload-and-send-audio")
async def upload_and_send_audio(
    audio: UploadFile,
    to: str = Form(...)
):
    """
    Upload an audio file and send it via WhatsApp
    
    Args:
        audio: Audio file to upload
        to: Recipient phone number
    """
    try:
        import tempfile
        import shutil
        
        # Validate inputs
        if not to:
            raise HTTPException(status_code=400, detail="Phone number is required")
        
        if not audio:
            raise HTTPException(status_code=400, detail="Audio file is required")
        
        # Validate file type (accept audio files)
        if not audio.content_type or not audio.content_type.startswith('audio/'):
            # Also accept webm video (often used for audio recording)
            if not (audio.content_type and 'webm' in audio.content_type):
                raise HTTPException(status_code=400, detail="File must be an audio file")
        
        # Read file contents
        contents = await audio.read()
        file_size_mb = len(contents) / (1024 * 1024)
        ct = audio.content_type or ""
        logger.info(f"📥 Processing audio {audio.filename!r} type={ct!r} ({file_size_mb:.2f} MB) → {to}")

        # Detect original format from content-type
        if "webm" in ct:
            orig_suffix = ".webm"
        elif "mp4" in ct or "m4a" in ct:
            orig_suffix = ".mp4"
        elif "mpeg" in ct or "mp3" in ct:
            orig_suffix = ".mp3"
        elif "wav" in ct:
            orig_suffix = ".wav"
        elif "amr" in ct:
            orig_suffix = ".amr"
        else:
            orig_suffix = ".bin"

        with tempfile.NamedTemporaryFile(delete=False, suffix=orig_suffix) as temp_file:
            temp_file.write(contents)
            temp_path = temp_file.name

        original_temp_path = temp_path
        upload_path = temp_path
        converted_path = None
        try:
            # Always convert to AAC/M4A — the most universally supported
            # format for WhatsApp audio across all devices and API versions.
            # AMR is kept as-is (WhatsApp native voice format, no conversion needed).
            if "amr" in ct:
                mime_type = "audio/amr"
                extension = "amr"
            else:
                converted_path = temp_path + "_wa.m4a"
                if _convert_to_whatsapp_audio(original_temp_path, converted_path):
                    upload_path = converted_path
                    mime_type = "audio/mp4"
                    extension = "m4a"
                    logger.info(f"✅ Converted {orig_suffix}→m4a/aac for WhatsApp delivery")
                else:
                    # Fallback: send original and hope WhatsApp transcodes it
                    logger.warning(f"⚠️ Conversion failed — uploading original {orig_suffix} as-is")
                    mime_type = "audio/mp4" if "mp4" in ct or "m4a" in ct else (
                        "audio/mpeg" if "mpeg" in ct or "mp3" in ct else "audio/ogg"
                    )
                    extension = orig_suffix.lstrip(".")

            # Upload to WhatsApp
            logger.info(f"📤 Uploading audio to WhatsApp (MIME: {mime_type}, size: {os.path.getsize(upload_path)} bytes)...")
            media_id = await whatsapp_client.upload_media(upload_path, mime_type)
            
            if not media_id:
                raise HTTPException(status_code=500, detail="Failed to upload audio to WhatsApp")
            
            logger.info(f"✅ Audio uploaded successfully, media_id: {media_id}")
            
            # Save audio permanently to media/audio directory
            audio_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "media", "audio")
            os.makedirs(audio_dir, exist_ok=True)
            
            timestamp = datetime.now(CHILE_TZ).strftime("%Y%m%d_%H%M%S")
            permanent_filename = f"{media_id}_{timestamp}.{extension}"
            permanent_path = os.path.join(audio_dir, permanent_filename)
            
            # Copy the temporary file to permanent location
            shutil.copy2(upload_path, permanent_path)
            logger.info(f"💾 Audio saved locally: {permanent_path}")
            
            # Send audio message
            result = await whatsapp_client.send_audio_message(
                to=to,
                media_id=media_id
            )

            # Surface any application-level errors WhatsApp may embed in a 200 response
            if "error" in result:
                err = result["error"]
                logger.error(f"❌ WhatsApp send error: code={err.get('code')} msg={err.get('message')}")
                raise HTTPException(status_code=502, detail=f"WhatsApp error: {err.get('message')}")

            message_id = result.get('messages', [{}])[0].get('id', '')
            logger.info(f"✅ WhatsApp audio queued, message_id={message_id!r}")
            
            # Get lead info
            lead = None
            try:
                lead = await get_or_create_lead(to)
            except Exception as lead_error:
                logger.error(f"Error loading lead: {lead_error}")
            
            # Log in database with media_id so it can be served from local storage
            db_id = None
            try:
                media_url = f"/api/media/{media_id}"
                db_id = await save_conversation(
                    phone_number=to,
                    customer_name=lead.get('customer_name', to) if lead else to,
                    message_text='[Audio]',
                    response_text=media_url,
                    message_type="audio",
                    message_id=message_id or None,
                    direction='outgoing'
                )
            except Exception as db_error:
                logger.error(f"Error storing audio message in DB: {db_error}")

            return {
                "status": "sent",
                "to": to,
                "message_id": message_id,
                "frontend_id": f"{db_id}" if db_id is not None else None,
                "media_id": media_id,
                "media_url": media_url,
                "details": result
            }
            
        finally:
            for path in set(filter(None, [original_temp_path, converted_path])):
                try:
                    os.unlink(path)
                except Exception:
                    pass

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading and sending audio: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to send audio: {str(e)}")


@app.get("/api/media/{media_id}")
async def proxy_media(media_id: str):
    """
    Serve media file from local storage or proxy from WhatsApp.
    Priority: Local file > Download from WhatsApp > Direct proxy
    """
    if not media_id:
        raise HTTPException(status_code=400, detail="media_id is required")
    
    try:
        from pathlib import Path
        from fastapi.responses import FileResponse
        
        # Get absolute path to media directories
        base_dir = Path(__file__).parent.parent  # Go up to project root
        media_received_dir = base_dir / "media" / "received"
        media_audio_dir = base_dir / "media" / "audio"
        
        logger.debug(f"Looking for media {media_id} in media directories")
        
        # Content type mapping
        content_type_map = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".mp4": "video/mp4",
            ".ogg": "audio/ogg",
            ".oga": "audio/ogg",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".wav": "audio/wav",
            ".aac": "audio/aac",
            ".webm": "audio/webm",
        }
        
        # Try to find the file in received directory first, then audio directory
        for media_dir in [media_received_dir, media_audio_dir]:
            if media_dir.exists():
                # Look for files that start with the media_id
                for file_path in media_dir.glob(f"{media_id}_*.*"):
                    if file_path.is_file():
                        logger.info(f"✅ Serving media from local file: {file_path}")
                        
                        # Determine content type from extension
                        ext = file_path.suffix.lower()
                        content_type = content_type_map.get(ext, "application/octet-stream")
                        
                        # Log serving audio files
                        if ext in [".ogg", ".mp3", ".m4a", ".wav", ".webm"]:
                            logger.info(f"🎤 Serving audio file: {file_path.name}, type: {content_type}")
                        
                        # Return the file with headers for audio playback
                        return FileResponse(
                            path=str(file_path),
                            media_type=content_type,
                            filename=file_path.name,
                            headers={
                                "Accept-Ranges": "bytes",
                                "Cache-Control": "no-cache"
                            }
                        )
            else:
                logger.warning(f"Media directory does not exist: {media_dir}")
                # Create it
                media_dir.mkdir(parents=True, exist_ok=True)
        
        # If not found locally, try to download it from WhatsApp first
        logger.debug(f"📥 Media not found locally, attempting to download from WhatsApp: {media_id}")
        from app.utils.media_handler import get_received_media_path
        local_path = get_received_media_path(media_id)
        
        download_success = await whatsapp_client.download_media(media_id, local_path)
        if download_success and os.path.exists(local_path):
            logger.info(f"✅ Media downloaded successfully, serving from: {local_path}")
            
            # Determine content type
            ext = Path(local_path).suffix.lower()
            content_type_map = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".mp4": "video/mp4",
                ".ogg": "audio/ogg",
                ".oga": "audio/ogg",
                ".mp3": "audio/mpeg",
                ".m4a": "audio/mp4",
                ".wav": "audio/wav",
                ".aac": "audio/aac",
                ".webm": "audio/webm",
            }
            content_type = content_type_map.get(ext, "application/octet-stream")
            
            # Log serving audio files
            if ext in [".ogg", ".mp3", ".m4a", ".wav", ".webm"]:
                logger.info(f"🎤 Serving downloaded audio file: {os.path.basename(local_path)}, type: {content_type}")
            
            return FileResponse(
                path=local_path,
                media_type=content_type,
                filename=os.path.basename(local_path),
                headers={
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-cache"
                }
            )
        
        # Last resort: try to proxy directly from WhatsApp (legacy behavior)
        logger.debug(f"Attempting direct proxy from WhatsApp for media: {media_id}")
        media_url = await whatsapp_client.get_media_url(media_id)
        if not media_url:
            logger.debug(f"Media URL not available for {media_id} (likely expired)")
            raise HTTPException(status_code=404, detail="Media not found - URL unavailable")
        
        logger.info(f"Attempting to proxy from: {media_url[:100]}...")
        async with httpx.AsyncClient() as client:
            resp = await client.get(media_url, timeout=30)
            if resp.status_code != 200:
                logger.error(f"❌ Failed to fetch media {media_id}: HTTP {resp.status_code}")
                raise HTTPException(status_code=404, detail=f"Media fetch failed: HTTP {resp.status_code}")
            
            content_type = resp.headers.get("content-type", "application/octet-stream")
            logger.info(f"✅ Successfully proxied media from WhatsApp")
            return StreamingResponse(iter([resp.content]), media_type=content_type)
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error serving media {media_id}: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Error fetching media: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.environment == "development"
    )








