"""
Leads and contacts management
"""
import logging
import random
import re
from typing import Optional, List, Dict
from datetime import datetime
from zoneinfo import ZoneInfo

from app.db.connection import get_connection

# Chilean timezone
CHILE_TZ = ZoneInfo("America/Santiago")

logger = logging.getLogger(__name__)

_ad_col_cached: bool | None = None

def _ad_source_col_exists(cur) -> bool:
    """Check (once, then cache) whether whatsapp_leads.ad_source column exists."""
    global _ad_col_cached
    if _ad_col_cached is not None:
        return _ad_col_cached
    cur.execute("""
        SELECT 1 FROM information_schema.columns
        WHERE table_name='whatsapp_leads' AND column_name='ad_source'
    """)
    _ad_col_cached = cur.fetchone() is not None
    return _ad_col_cached


_lang_col_ensured: bool = False

def _ensure_lang_col(cur) -> None:
    """Add preferred_language column if not present (runs once per process)."""
    global _lang_col_ensured
    if _lang_col_ensured:
        return
    cur.execute(
        "ALTER TABLE whatsapp_leads ADD COLUMN IF NOT EXISTS preferred_language TEXT"
    )
    _lang_col_ensured = True


_variant_col_ensured: bool = False

def _ensure_variant_col(cur) -> None:
    """Add bot_variant column if not present (runs once per process)."""
    global _variant_col_ensured
    if _variant_col_ensured:
        return
    cur.execute(
        "ALTER TABLE whatsapp_leads ADD COLUMN IF NOT EXISTS bot_variant TEXT"
    )
    _variant_col_ensured = True


_popeye_col_ensured: bool = False

def _ensure_popeye_col(cur) -> None:
    """Add popeye_until column if not present (runs once per process).
    Historical: used to back a "Hola Popeye" escape hatch that let the bot
    answer even while bot_enabled was FALSE for a lead — removed 2026-11-09
    because it could reactivate the bot without an operator's knowledge
    whenever a customer merely mentioned "popeye" mid-conversation. Column
    kept only so existing rows/queries referencing it don't break; nothing
    writes to it anymore."""
    global _popeye_col_ensured
    if _popeye_col_ensured:
        return
    cur.execute(
        "ALTER TABLE whatsapp_leads ADD COLUMN IF NOT EXISTS popeye_until TIMESTAMPTZ"
    )
    _popeye_col_ensured = True


_quality_col_ensured: bool = False

def _ensure_quality_col(cur) -> None:
    """Add quality_rating column if not present (runs once per process).
    Manual 1-5 rating an operator assigns per conversation to track how well
    the bot handled it — NULL means "not rated yet" (kept distinct from a
    real low score of 1)."""
    global _quality_col_ensured
    if _quality_col_ensured:
        return
    cur.execute(
        "ALTER TABLE whatsapp_leads ADD COLUMN IF NOT EXISTS quality_rating SMALLINT"
    )
    _quality_col_ensured = True


def _pick_active_variant(cur) -> tuple[Optional[str], bool]:
    """Pick one currently-active A/B variant for a brand-new lead, or
    (None, False) if no experiment is running (bot_ab_variants table
    missing or empty is a normal, expected state — most of the time
    there's no test active).

    A smooth weighted round-robin (the nginx load-balancer algorithm),
    replacing the plain weighted-random coin flip 2026-11 at the owner's
    explicit request: "que se vayan turnando según los pesos" (rotate by
    weight, not randomly) and "que no salga la misma dos veces seguidas"
    (never the same variant twice in a row). Each eligible variant carries
    a running `rr_current_weight` counter (persisted in bot_ab_variants);
    every pick bumps every eligible variant's counter by its own `weight`,
    the highest counter wins, and the winner's counter then drops by the
    sum of all eligible weights. Over many picks this converges to exactly
    each variant's weight/total share — same guarantee the old random pick
    had — but as a predictable rotation instead of chance, and a variant
    whose "turn" would repeat the immediately-previous pick is skipped in
    favor of the next-highest counter (its own counter is left untouched,
    so it's simply first in line again next time, not penalized for being
    skipped).

    This is NOT "whoever is furthest behind their all-time count/weight
    ratio" (that was the original 2026-07-23 design, replaced 2026-08-12):
    with variants created at very different times — e.g. "control" had
    ~180 leads before "tom"/"esteban" (created later) had any — a catch-up
    algorithm makes the newer variants absorb ~100% of new leads for a long
    time to close that historical gap, which reads as "control gets
    nothing" even though weights are equal. The rr_current_weight counters
    only ever look forward from whenever they were last reset (e.g. by
    changing a weight), never at the lifetime total.

    Returns (variant_key, is_human) — is_human lets the caller set
    bot_enabled=FALSE on the new lead right away when the picked variant
    is a "un humano contesta" variant (Tomás, Esteban, ...), so nothing
    auto-replies before an operator gets to it. See bot_ab_variants.is_human
    in app/booking/bot_config_router.py.

    Any variant — human or automated (Control, IA1, ...) — currently
    outside its own configured working hours is excluded from the pick.
    Human variants got this first (2026-08-13: a lead got assigned to
    Esteban while he was off-shift and just sat there unanswered); widened
    the same day to bots too, so e.g. an experimental AI variant can be
    scoped to specific hours the same way a person's shift is. A variant
    with NO schedule set (both hours NULL — the default for every variant
    until someone sets one, which is how Control/IA1/Saludo2 normally sit)
    is always eligible regardless of this filter, so this can't repeat the
    2026-08-12 bug where EVERY variant was filtered including ones that
    should have been unrestricted, starving Control whenever Tom or Esteban
    was on shift — that bug was in how the filter applied the schedule, not
    in applying it to every variant. If filtering leaves zero candidates
    (e.g. every active variant currently off-shift), falls back to the
    unfiltered list rather than leaving a lead unassigned."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.bot.variant_overrides import hour_in_schedule
    from app.booking.operator_settings import get_setting, set_setting

    try:
        cur.execute(
            "SELECT variant_key, weight, is_human, schedule_start_hour, schedule_end_hour, "
            "COALESCE(rr_current_weight, 0) "
            "FROM bot_ab_variants WHERE is_active = TRUE"
        )
        variants = cur.fetchall()
    except Exception:
        return None, False
    if not variants:
        return None, False

    if len(variants) == 1:
        return variants[0][0], bool(variants[0][2])

    now_hour = datetime.now(ZoneInfo("America/Santiago")).hour
    eligible = [
        v for v in variants
        if v[3] is None or v[4] is None or hour_in_schedule(now_hour, v[3], v[4])
    ]
    if not eligible:
        eligible = variants

    if len(eligible) == 1:
        return eligible[0][0], bool(eligible[0][2])

    total_weight = sum((w or 1) for _, w, _, _, _, _ in eligible)
    bumped = [
        {"key": key, "is_human": is_human, "cw": (cw or 0) + (w or 1)}
        for key, w, is_human, _, _, cw in eligible
    ]
    bumped.sort(key=lambda b: b["cw"], reverse=True)

    last_key = get_setting("ab_last_picked_variant", "")
    pick = bumped[0]
    if pick["key"] == last_key and len(bumped) > 1:
        pick = bumped[1]

    for b in bumped:
        new_cw = b["cw"] - total_weight if b["key"] == pick["key"] else b["cw"]
        cur.execute(
            "UPDATE bot_ab_variants SET rr_current_weight=%s WHERE variant_key=%s",
            (new_cw, b["key"]),
        )
    set_setting("ab_last_picked_variant", pick["key"])
    return pick["key"], bool(pick["is_human"])


def save_lead_language(phone_number: str, language: str) -> None:
    """Persist the user's preferred language to the DB (synchronous)."""
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                _ensure_lang_col(cur)
                cur.execute(
                    "UPDATE whatsapp_leads SET preferred_language = %s, updated_at = NOW() WHERE phone_number = %s",
                    (language, phone_number),
                )
                conn.commit()
    except Exception as e:
        logger.warning(f"save_lead_language failed: {e}")


async def get_or_create_lead(phone_number: str, customer_name: str = None) -> Dict:
    """
    Get or create a lead in the database
    
    Args:
        phone_number: Contact phone number
        customer_name: Contact name
    
    Returns:
        Lead dictionary
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                _ensure_lang_col(cur)
                _ensure_variant_col(cur)
                _ensure_popeye_col(cur)
                _ensure_quality_col(cur)
                try:
                    cur.execute("""
                        SELECT
                            id, phone_number, customer_name, lead_status,
                            notes, tags, created_at, updated_at, last_interaction_at, bot_enabled,
                            unread_count, last_read_at, priority, ad_source,
                            ad_platform, ad_media_type, ad_creative_url, ad_ctwa_clid, ad_audience,
                            preferred_language, bot_variant, popeye_until, quality_rating
                        FROM whatsapp_leads
                        WHERE phone_number = %s
                    """, (phone_number,))
                except Exception:
                    conn.rollback()  # psycopg3: reset aborted transaction before fallback
                    cur.execute("""
                        SELECT
                            id, phone_number, customer_name, lead_status,
                            notes, tags, created_at, updated_at, last_interaction_at, bot_enabled,
                            unread_count, last_read_at, priority
                        FROM whatsapp_leads
                        WHERE phone_number = %s
                    """, (phone_number,))

                row = cur.fetchone()

                if row:
                    # Update last interaction
                    cur.execute("""
                        UPDATE whatsapp_leads
                        SET last_interaction_at = NOW(),
                            updated_at = NOW()
                        WHERE phone_number = %s
                    """, (phone_number,))

                    if customer_name and customer_name != row[2]:
                        # Update name if different
                        cur.execute("""
                            UPDATE whatsapp_leads
                            SET customer_name = %s, updated_at = NOW()
                            WHERE phone_number = %s
                        """, (customer_name, phone_number))

                    conn.commit()

                    return {
                        "id": row[0],
                        "phone_number": row[1],
                        "customer_name": row[2],
                        "lead_status": row[3],
                        "notes": row[4],
                        "tags": row[5] if row[5] else [],
                        "created_at": row[6].isoformat() if row[6] else None,
                        "updated_at": row[7].isoformat() if row[7] else None,
                        "last_interaction_at": row[8].isoformat() if row[8] else None,
                        "bot_enabled": row[9] if len(row) > 9 else True,
                        "unread_count": row[10] if len(row) > 10 else 0,
                        "last_read_at": row[11].isoformat() if len(row) > 11 and row[11] else None,
                        "priority": row[12] if len(row) > 12 else 0,
                        "ad_source": row[13] if len(row) > 13 else None,
                        "ad_platform": row[14] if len(row) > 14 else None,
                        "ad_media_type": row[15] if len(row) > 15 else None,
                        "ad_creative_url": row[16] if len(row) > 16 else None,
                        "ad_ctwa_clid": row[17] if len(row) > 17 else None,
                        "ad_audience": row[18] if len(row) > 18 else None,
                        "preferred_language": row[19] if len(row) > 19 else None,
                        "bot_variant": row[20] if len(row) > 20 else None,
                        "popeye_until": row[21].isoformat() if len(row) > 21 and row[21] else None,
                        "quality_rating": row[22] if len(row) > 22 and row[22] else 0,
                    }
                else:
                    # Create new lead — randomly assign an active A/B variant
                    # (if any experiment is running) so it sticks for the
                    # whole conversation. If that variant is "un humano
                    # contesta" (is_human), start with bot_enabled=FALSE right
                    # away — reuses the existing per-lead bot_enabled gate
                    # (checked in webhook.py) instead of a parallel one, so
                    # nothing auto-replies before an operator gets to it.
                    variant_key, variant_is_human = _pick_active_variant(cur)
                    initial_bot_enabled = not variant_is_human

                    # Mensaje de bienvenida (solo variantes is_human) — un
                    # cliente nuevo asignado a Tomás/Esteban/etc no recibe
                    # NINGUNA respuesta automática después de esto (ver
                    # bot_enabled=FALSE arriba), así que sin este mensaje no
                    # tendría ninguna señal de que alguien lo va a atender.
                    # Se resuelve UNA vez acá, al crear el lead — no en
                    # webhook.py, para que quede pegado al único momento en
                    # que "es un lead nuevo" es verdad; toda relectura
                    # posterior de este mismo teléfono entra por la rama
                    # `if row:` de arriba, que no trae welcome_message.
                    welcome_message = None
                    if variant_is_human and variant_key:
                        try:
                            cur.execute(
                                "SELECT label, welcome_message FROM bot_ab_variants WHERE variant_key = %s",
                                (variant_key,),
                            )
                            v_row = cur.fetchone()
                            if v_row:
                                v_label, v_custom_msg = v_row
                                from app.bot.variant_overrides import default_welcome_message
                                welcome_message = (v_custom_msg or "").strip() or default_welcome_message(v_label or variant_key)
                        except Exception:
                            logger.warning(f"Could not resolve welcome_message for variant {variant_key}")
                            # A failed query leaves the transaction aborted
                            # until rolled back — without this, the INSERT
                            # right below would fail too (e.g. on a DB that
                            # hasn't run the welcome_message migration yet).
                            conn.rollback()

                    cur.execute("""
                        INSERT INTO whatsapp_leads
                        (phone_number, customer_name, lead_status, last_interaction_at, created_at, updated_at, bot_variant, bot_enabled)
                        VALUES (%s, %s, 'unknown', NOW(), NOW(), NOW(), %s, %s)
                        RETURNING id
                    """, (phone_number, customer_name, variant_key, initial_bot_enabled))

                    lead_id = cur.fetchone()[0]
                    conn.commit()

                    return {
                        "id": lead_id,
                        "phone_number": phone_number,
                        "customer_name": customer_name,
                        "lead_status": "unknown",
                        "notes": None,
                        "tags": [],
                        "created_at": datetime.now(CHILE_TZ).isoformat(),
                        "updated_at": datetime.now(CHILE_TZ).isoformat(),
                        "last_interaction_at": datetime.now(CHILE_TZ).isoformat(),
                        "bot_enabled": initial_bot_enabled,
                        "unread_count": 0,
                        "last_read_at": None,
                        "priority": 0,
                        "bot_variant": variant_key,
                        "welcome_message": welcome_message,
                        "quality_rating": 0,
                    }
    
    except Exception as e:
        logger.error(f"Error getting/creating lead: {e}")
        import traceback
        traceback.print_exc()
        return None


async def update_lead_status(phone_number: str, lead_status: str, notes: str = None) -> bool:
    """
    Update lead classification status
    
    Args:
        phone_number: Contact phone number
        lead_status: 'potential_client', 'bad_lead', 'customer', 'unknown'
        notes: Optional notes about the lead
    
    Returns:
        True if successful
    """
    try:
        valid_statuses = ['potential_client', 'bad_lead', 'customer', 'unknown']
        if lead_status not in valid_statuses:
            logger.error(f"Invalid lead status: {lead_status}")
            return False
        
        with get_connection() as conn:
            with conn.cursor() as cur:
                if notes:
                    cur.execute("""
                        UPDATE whatsapp_leads
                        SET lead_status = %s, notes = %s, updated_at = NOW()
                        WHERE phone_number = %s
                    """, (lead_status, notes, phone_number))
                else:
                    cur.execute("""
                        UPDATE whatsapp_leads
                        SET lead_status = %s, updated_at = NOW()
                        WHERE phone_number = %s
                    """, (lead_status, phone_number))
                
                conn.commit()
                return True
    
    except Exception as e:
        logger.error(f"Error updating lead status: {e}")
        return False


async def set_bot_variant_for_lead(phone_number: str, variant_key: Optional[str]) -> bool:
    """
    Manually pin a specific lead's conversation to an A/B variant (or clear
    it back to the plain rule-based bot with variant_key=None) — an admin
    override from the chat UI, independent of the random/weighted
    assignment new leads get in get_or_create_lead()/_pick_active_variant().
    Deliberately does NOT check bot_ab_variants.is_active here: an admin
    picking a specific variant for one conversation is an explicit choice,
    not a new random assignment, so even a paused/inactive variant (e.g.
    one still being drafted) is a valid manual pick.

    Also clears bot_conversation_state for this phone: ConversationManager
    restores a lead's *persisted* conversation state on every message
    before it would ever re-read whatsapp_leads.bot_variant fresh (see
    get_conversation()'s docstring), so without this the admin's change
    would silently not take effect on an already-ongoing conversation
    until that persisted state naturally expired. This does mean any
    in-flight step (e.g. "waiting for a date") resets — an admin switching
    which bot answers someone is a deliberate handoff, a clean restart for
    it is the expected behavior, not a bug.
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                _ensure_variant_col(cur)
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET bot_variant = %s, updated_at = NOW()
                    WHERE phone_number = %s
                """, (variant_key, phone_number))
                if cur.rowcount == 0:
                    # No lead row yet for this phone (e.g. picked before their
                    # first-ever message) — the admin UI only offers this for
                    # conversations already on screen, so this shouldn't
                    # happen in practice, but silently "succeeding" here would
                    # let get_or_create_lead()'s normal random assignment
                    # overwrite the pick as soon as the lead is created.
                    conn.rollback()
                    logger.warning(f"set_bot_variant_for_lead: no lead found for {phone_number}")
                    return False
                try:
                    cur.execute("DELETE FROM bot_conversation_state WHERE phone_number = %s", (phone_number,))
                except Exception:
                    pass  # table may not exist yet on a fresh environment
                conn.commit()
                return True
    except Exception as e:
        logger.error(f"Error setting bot variant for lead {phone_number}: {e}")
        return False


async def toggle_bot_for_lead(phone_number: str, bot_enabled: bool) -> bool:
    """
    Enable or disable automatic bot responses for a specific lead
    
    Args:
        phone_number: Contact phone number
        bot_enabled: True to enable bot, False to disable
    
    Returns:
        True if successful
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET bot_enabled = %s, updated_at = NOW()
                    WHERE phone_number = %s
                """, (bot_enabled, phone_number))
                
                conn.commit()
                logger.info(f"Bot {'enabled' if bot_enabled else 'disabled'} for {phone_number}")
                return True
    
    except Exception as e:
        logger.error(f"Error toggling bot for lead: {e}")
        return False


async def get_leads_by_status(lead_status: Optional[str] = None, limit: int = 50) -> List[Dict]:
    """
    Get leads filtered by status
    
    Args:
        lead_status: Filter by status (None = all)
        limit: Maximum number of leads to return
    
    Returns:
        List of leads
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                ad_col = "ad_source" if _ad_source_col_exists(cur) else "NULL::text AS ad_source"
                if lead_status:
                    cur.execute(f"""
                        SELECT
                            id, phone_number, customer_name, lead_status,
                            notes, tags, created_at, updated_at, last_interaction_at, bot_enabled,
                            unread_count, last_read_at, priority,
                            {ad_col}
                        FROM whatsapp_leads
                        WHERE lead_status = %s
                        ORDER BY last_interaction_at DESC NULLS LAST
                        LIMIT %s
                    """, (lead_status, limit))
                else:
                    cur.execute(f"""
                        SELECT
                            id, phone_number, customer_name, lead_status,
                            notes, tags, created_at, updated_at, last_interaction_at, bot_enabled,
                            unread_count, last_read_at, priority,
                            {ad_col}
                        FROM whatsapp_leads
                        ORDER BY last_interaction_at DESC NULLS LAST
                        LIMIT %s
                    """, (limit,))
                
                results = cur.fetchall()
                
                leads = []
                for row in results:
                    leads.append({
                        "id": row[0],
                        "phone_number": row[1],
                        "customer_name": row[2],
                        "lead_status": row[3],
                        "notes": row[4],
                        "tags": row[5] if row[5] else [],
                        "created_at": row[6].isoformat() if row[6] else None,
                        "updated_at": row[7].isoformat() if row[7] else None,
                        "last_interaction_at": row[8].isoformat() if row[8] else None,
                        "bot_enabled": row[9] if len(row) > 9 else True,
                        "unread_count": row[10] if len(row) > 10 else 0,
                        "last_read_at": row[11].isoformat() if len(row) > 11 and row[11] else None,
                        "priority": row[12] if len(row) > 12 else 0,
                        "ad_source": row[13] if len(row) > 13 else None,
                    })
                
                return leads
    
    except Exception as e:
        logger.error(f"Error getting leads: {e}")
        return []


async def get_conversation_history(
    phone_number: str,
    limit: int = 50,
    before: Optional[datetime] = None,
    return_has_more: bool = False
) -> List[Dict]:
    """
    Get conversation history for a specific phone number
    
    Args:
        phone_number: Contact phone number
        limit: Maximum number of messages to return
    
    Returns:
        List of conversation messages in chronological order
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                fetch_limit = limit + 1 if return_has_more else limit
                params = [phone_number]
                before_clause = ""
                if before:
                    before_clause = " AND created_at < %s"
                    params.append(before)
                
                params.append(fetch_limit)
                cur.execute(f"""
                    SELECT
                        id,
                        message_text,
                        response_text,
                        message_type,
                        direction,
                        created_at,
                        message_id,
                        outgoing_message_id,
                        quoted_wamid
                    FROM whatsapp_conversations
                    WHERE phone_number = %s
                    {before_clause}
                    ORDER BY created_at DESC
                    LIMIT %s
                """, tuple(params))
                
                rows = cur.fetchall()
                has_more = False
                if return_has_more and len(rows) > limit:
                    has_more = True
                    rows = rows[:limit]
                
                # We fetched newest first; reverse to chronological order
                results = list(reversed(rows))
                
                history = []
                for row in results:
                    message_text = row[1]  # User's message (if any)
                    response_text = row[2]  # Bot's response (or media URL when image)
                    message_type = row[3] if row[3] else 'text'
                    direction = row[4] if row[4] else 'incoming'
                    timestamp = row[5]
                    row_message_id = row[6]
                    row_outgoing_message_id = row[7]
                    row_quoted_wamid = row[8]
                    # message_id holds the INCOMING side's own wamid on a row with
                    # both message_text and response_text (normal bot auto-reply);
                    # on an admin/bot-only outgoing row (no message_text) it IS the
                    # outgoing wamid directly — see save_conversation/_resolve_quoted_message.
                    incoming_wamid = row_message_id if message_text else None
                    outgoing_wamid = row_outgoing_message_id or (row_message_id if not message_text else None)
                    # quoted_wamid is set by whichever side actually replied-to
                    # something on this row — the customer (message_text side)
                    # or the admin sending a standalone reply (response_text-only
                    # side, no message_text) — never both, see save_conversation.
                    incoming_quoted_wamid = row_quoted_wamid if message_text else None
                    outgoing_quoted_wamid = row_quoted_wamid if not message_text else None

                    # Convert UTC to Chilean timezone
                    if timestamp:
                        if timestamp.tzinfo is None:
                            # If naive datetime, assume it's UTC
                            timestamp = timestamp.replace(tzinfo=ZoneInfo("UTC"))
                        # Convert to Chilean time
                        timestamp = timestamp.astimezone(CHILE_TZ)
                        timestamp = timestamp.isoformat()
                    else:
                        timestamp = None
                    
                    if message_type == "image" or message_type == "audio":
                        # For images and audio, store a single entry with media_url and caption
                        media_url = response_text or message_text or ""
                        caption = message_text if message_text and message_text != media_url else ""
                        history.append({
                            "id": f"{row[0]}",
                            "message_text": caption,
                            "response_text": media_url,
                            "direction": direction,
                            "message_type": message_type,
                            "timestamp": timestamp,
                            "media_url": media_url,
                            "wamid": row_message_id,
                            "_quoted_wamid_raw": row_quoted_wamid
                        })
                    else:
                        # Add incoming message (from customer)
                        if message_text:
                            history.append({
                                "id": f"{row[0]}_in",
                                "message_text": message_text,
                                "direction": "incoming",
                                "message_type": message_type,
                                "timestamp": timestamp,
                                "wamid": incoming_wamid,
                                "_quoted_wamid_raw": incoming_quoted_wamid
                            })

                        # Add outgoing message (bot's response)
                        if response_text:
                            history.append({
                                "id": f"{row[0]}_out",
                                "message_text": response_text,
                                "direction": "outgoing",
                                "message_type": message_type,
                                "timestamp": timestamp,
                                "wamid": outgoing_wamid,
                                "_quoted_wamid_raw": outgoing_quoted_wamid
                            })

                # Resolve each message's quoted_wamid (if any) to the quoted
                # message's own text, so the panel can show a WhatsApp-style
                # quoted preview — one extra query covering every quote on
                # this page instead of one lookup per message.
                quoted_ids = list({
                    h["_quoted_wamid_raw"] for h in history if h.get("_quoted_wamid_raw")
                })
                quoted_preview_by_id = {}
                if quoted_ids:
                    cur.execute("""
                        SELECT message_id, outgoing_message_id, message_text, response_text
                        FROM whatsapp_conversations
                        WHERE phone_number = %s
                          AND (message_id = ANY(%s) OR outgoing_message_id = ANY(%s))
                    """, (phone_number, quoted_ids, quoted_ids))
                    for qrow in cur.fetchall():
                        q_text = (qrow[2] or qrow[3] or "").strip()
                        if not q_text:
                            continue
                        if qrow[0] in quoted_ids:
                            quoted_preview_by_id[qrow[0]] = q_text[:300]
                        if qrow[1] in quoted_ids:
                            quoted_preview_by_id[qrow[1]] = q_text[:300]
                for h in history:
                    raw = h.pop("_quoted_wamid_raw", None)
                    if raw and raw in quoted_preview_by_id:
                        h["quoted_preview"] = quoted_preview_by_id[raw]

                if return_has_more:
                    next_cursor = history[0]["timestamp"] if history else None
                    return history, has_more, next_cursor
                return history
    
    except Exception as e:
        logger.error(f"Error getting conversation history: {e}")
        if return_has_more:
            return [], False, None
        return []


async def import_conversation_batch(
    conversations: List[Dict],
    phone_number: str,
    customer_name: str = None
) -> int:
    """
    Import a batch of conversations for a contact
    
    Args:
        conversations: List of conversation dicts with 'message', 'response', 'timestamp', 'direction'
        phone_number: Contact phone number
        customer_name: Contact name
    
    Returns:
        Number of conversations imported
    """
    try:
        # First ensure lead exists
        await get_or_create_lead(phone_number, customer_name)
        
        imported_count = 0
        with get_connection() as conn:
            with conn.cursor() as cur:
                for conv in conversations:
                    message_text = conv.get('message', '')
                    response_text = conv.get('response', '')
                    timestamp = conv.get('timestamp')
                    direction = conv.get('direction', 'incoming')
                    message_id = conv.get('message_id')
                    
                    if not message_text and not response_text:
                        continue
                    
                    # Check if already exists (by message_id if available)
                    if message_id:
                        cur.execute("""
                            SELECT id FROM whatsapp_conversations 
                            WHERE message_id = %s
                        """, (message_id,))
                        if cur.fetchone():
                            continue  # Skip duplicates
                    
                    # Insert conversation
                    if timestamp:
                        cur.execute("""
                            INSERT INTO whatsapp_conversations 
                            (phone_number, customer_name, message_text, response_text, 
                             message_type, direction, message_id, created_at, imported)
                            VALUES (%s, %s, %s, %s, 'text', %s, %s, %s, TRUE)
                        """, (phone_number, customer_name, message_text, response_text, 
                              direction, message_id, timestamp))
                    else:
                        cur.execute("""
                            INSERT INTO whatsapp_conversations 
                            (phone_number, customer_name, message_text, response_text, 
                             message_type, direction, message_id, imported)
                            VALUES (%s, %s, %s, %s, 'text', %s, %s, TRUE)
                        """, (phone_number, customer_name, message_text, response_text, 
                              direction, message_id))
                    
                    imported_count += 1
                
                conn.commit()
                
                # Update lead's last interaction
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET last_interaction_at = (
                        SELECT MAX(created_at) FROM whatsapp_conversations 
                        WHERE phone_number = %s
                    ),
                    updated_at = NOW()
                    WHERE phone_number = %s
                """, (phone_number, phone_number))
                conn.commit()
        
        logger.info(f"Imported {imported_count} conversations for {phone_number}")
        return imported_count
    
    except Exception as e:
        logger.error(f"Error importing conversations: {e}")
        import traceback
        traceback.print_exc()
        return 0


async def increment_unread_count(phone_number: str) -> bool:
    """
    Increment the unread message counter for a lead
    Called when a new incoming message arrives
    
    Args:
        phone_number: Contact phone number
    
    Returns:
        True if successful
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET unread_count = COALESCE(unread_count, 0) + 1,
                        updated_at = NOW()
                    WHERE phone_number = %s
                """, (phone_number,))
                
                conn.commit()
                logger.info(f"Incremented unread count for {phone_number}")
                return True
    
    except Exception as e:
        logger.error(f"Error incrementing unread count: {e}")
        return False


async def mark_conversation_as_read(phone_number: str) -> bool:
    """
    Mark a conversation as read (reset unread counter)
    Called when admin opens the conversation in Kia-Ai
    
    Args:
        phone_number: Contact phone number
    
    Returns:
        True if successful
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET unread_count = 0,
                        last_read_at = NOW(),
                        updated_at = NOW()
                    WHERE phone_number = %s
                """, (phone_number,))
                
                conn.commit()
                logger.info(f"Marked conversation as read for {phone_number}")
                return True
    
    except Exception as e:
        logger.error(f"Error marking conversation as read: {e}")
        return False


async def update_lead_priority(phone_number: str, priority: int) -> bool:
    """
    Update conversation priority level
    
    Args:
        phone_number: Contact phone number
        priority: Priority level (0 = none, 1 = high, 2 = medium, 3 = low,
                  4 = "Ya reservó")

    Returns:
        True if successful
    """
    try:
        # Validate priority value
        # 0 = none, 1 = high, 2 = medium, 3 = low, 4 = "Ya reservó" (displayed as "0")
        if priority not in [0, 1, 2, 3, 4]:
            logger.error(f"Invalid priority value: {priority}")
            return False
        
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET priority = %s,
                        updated_at = NOW()
                    WHERE phone_number = %s
                """, (priority, phone_number))
                
                conn.commit()
                logger.info(f"Updated priority to {priority} for {phone_number}")
                return True

    except Exception as e:
        logger.error(f"Error updating priority: {e}")
        return False


async def update_lead_quality_rating(phone_number: str, quality_rating: int) -> bool:
    """
    Update the manual 1-5 quality rating an operator gives a bot conversation.

    Args:
        phone_number: Contact phone number
        quality_rating: 0 = sin calificar (stored as NULL), 1-5 = rating (5 = best)

    Returns:
        True if successful
    """
    try:
        if quality_rating not in [0, 1, 2, 3, 4, 5]:
            logger.error(f"Invalid quality_rating value: {quality_rating}")
            return False

        db_value = quality_rating if quality_rating else None

        with get_connection() as conn:
            with conn.cursor() as cur:
                _ensure_quality_col(cur)
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET quality_rating = %s,
                        updated_at = NOW()
                    WHERE phone_number = %s
                """, (db_value, phone_number))

                conn.commit()
                logger.info(f"Updated quality_rating to {quality_rating} for {phone_number}")
                return True

    except Exception as e:
        logger.error(f"Error updating quality_rating: {e}")
        return False


_ad_name_cache: dict[str, str] = {}


async def _fetch_meta_ad_name(source_id: str) -> str | None:
    """Call Meta Graph API to resolve the ad name from its numeric source_id."""
    if source_id in _ad_name_cache:
        return _ad_name_cache[source_id]
    try:
        import httpx
        from app.config import get_settings
        s = get_settings()
        token = s.meta_marketing_token or s.whatsapp_api_token
        url = f"https://graph.facebook.com/v18.0/{source_id}"
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(url, params={"fields": "name", "access_token": token})
        if resp.status_code == 200:
            name = resp.json().get("name", "").strip()
            if name:
                _ad_name_cache[source_id] = name
                logger.info(f"Meta ad name resolved: {source_id} → {name}")
                return name
        else:
            logger.warning(f"Meta ad name lookup failed for {source_id}: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        logger.warning(f"Meta ad name lookup error for {source_id}: {e}")
    return None


async def save_lead_ad_source(phone_number: str, referral: dict) -> str | None:
    """
    Persist the ad referral on first contact. Only writes once — never overwrites.
    Returns the human-readable ad label, or None if nothing to save.

    Resolves the real ad name from Meta Ads Manager via Graph API (source_id).
    Falls back to referral.headline if the API call fails.
    Also stores platform (instagram/facebook), media_type, creative_url, ctwa_clid.
    """
    if not referral:
        return None

    source_id = str(referral.get("source_id") or "").strip()
    label = None
    if source_id:
        label = await _fetch_meta_ad_name(source_id)
    if not label:
        label = (referral.get("headline") or source_id or "").strip()
    if not label:
        return None

    # Derive platform and audience from source_url (contains UTM params)
    source_url_raw = referral.get("source_url") or ""
    source_url = source_url_raw.lower()
    if "instagram" in source_url:
        platform = "instagram"
    elif source_url:
        platform = "facebook"
    else:
        platform = None

    # Parse utm_content (audience) from source_url
    audience = None
    if source_url_raw:
        try:
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(source_url_raw).query)
            raw_audience = (qs.get("utm_content") or qs.get("utm_audience") or [None])[0]
            if raw_audience:
                audience = raw_audience.replace("-", " ").replace("_", " ").title()
        except Exception:
            pass

    media_type    = referral.get("media_type") or None        # "image" | "video"
    creative_url  = (referral.get("image_url") or referral.get("video_url") or None)
    ctwa_clid     = referral.get("ctwa_clid") or None

    try:
        import json as _json
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    ALTER TABLE whatsapp_leads
                    ADD COLUMN IF NOT EXISTS ad_source TEXT,
                    ADD COLUMN IF NOT EXISTS ad_referral JSONB,
                    ADD COLUMN IF NOT EXISTS ad_platform TEXT,
                    ADD COLUMN IF NOT EXISTS ad_media_type TEXT,
                    ADD COLUMN IF NOT EXISTS ad_creative_url TEXT,
                    ADD COLUMN IF NOT EXISTS ad_ctwa_clid TEXT,
                    ADD COLUMN IF NOT EXISTS ad_audience TEXT
                """)
                global _ad_col_cached
                _ad_col_cached = True
                cur.execute("""
                    UPDATE whatsapp_leads
                    SET ad_source      = %s,
                        ad_referral    = %s,
                        ad_platform    = %s,
                        ad_media_type  = %s,
                        ad_creative_url = %s,
                        ad_ctwa_clid   = %s,
                        ad_audience    = %s,
                        updated_at     = NOW()
                    WHERE phone_number = %s
                """, (label, _json.dumps(referral), platform, media_type,
                      creative_url, ctwa_clid, audience, phone_number))
                rowcount = cur.rowcount
            conn.commit()
        if rowcount == 0:
            logger.warning(f"Ad source NOT saved for {phone_number} (rowcount=0, lead not found?): {label}")
        else:
            logger.info(f"Ad source saved for {phone_number}: {label} | platform={platform} | audience={audience}")
        return label
    except Exception as e:
        logger.warning(f"Could not save ad source for {phone_number}: {e}")
        return None


async def get_lead_ad_source(phone_number: str) -> str | None:
    """Return the stored ad_source label for a lead, or None."""
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT ad_source FROM whatsapp_leads WHERE phone_number = %s",
                    (phone_number,)
                )
                row = cur.fetchone()
                return row[0] if row else None
    except Exception:
        return None


async def migrate_ad_sources() -> dict:
    """
    One-time migration: for all leads that have ad_referral JSON stored,
    call the Meta Graph API to resolve the real ad name and overwrite ad_source.
    Returns a summary dict with counts.
    """
    import json as _json
    updated = 0
    skipped = 0
    errors = 0
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT phone_number, ad_referral
                    FROM whatsapp_leads
                    WHERE ad_referral IS NOT NULL
                """)
                rows = cur.fetchall()

        for phone, referral_raw in rows:
            try:
                referral = referral_raw if isinstance(referral_raw, dict) else _json.loads(referral_raw)
                source_id = str(referral.get("source_id") or "").strip()
                if not source_id:
                    skipped += 1
                    continue
                name = await _fetch_meta_ad_name(source_id)
                if not name:
                    skipped += 1
                    continue
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE whatsapp_leads SET ad_source = %s WHERE phone_number = %s",
                            (name, phone)
                        )
                    conn.commit()
                logger.info(f"Migrated ad_source for {phone}: {name}")
                updated += 1
            except Exception as e:
                logger.warning(f"migrate_ad_sources error for {phone}: {e}")
                errors += 1
    except Exception as e:
        logger.error(f"migrate_ad_sources DB error: {e}")
        errors += 1

    return {"updated": updated, "skipped": skipped, "errors": errors}


def get_crm_summary_for_phone(phone_number: str) -> Optional[Dict]:
    """Look up this phone in contacts_crm (hotboat-email-marketing-spec's table —
    same shared Postgres, read directly rather than over HTTP) to tell Kia-Ai
    whether this person has more history than just this WhatsApp conversation
    (an actual booking, or direct-web activity), and if so where to link out to.

    Every WhatsApp lead already gets a contacts_crm row via that app's crm_sync,
    so merely existing isn't "history" — has_history requires an extra signal
    beyond being a bare lead.
    """
    phone = (phone_number or "").strip()
    if not phone:
        return None
    # contacts_crm.phone is normalized E.164 (always has a leading '+'), but
    # WhatsApp delivers phone numbers without one — try both so the lookup
    # still matches regardless of which format arrived here.
    digits = re.sub(r"[^\d]", "", phone)
    candidates = {phone, digits}
    if digits:
        candidates.add(f"+{digits}")
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, linked_contact_id, veces_hotboat,
                           link_clicked, link_viewed_prices, link_selected_date
                    FROM contacts_crm
                    WHERE phone = ANY(%s)
                    LIMIT 1
                    """,
                    (list(candidates),),
                )
                row = cur.fetchone()
    except Exception as e:
        logger.debug(f"get_crm_summary_for_phone skipped: {e}")
        return None

    if not row:
        return None

    (contacts_crm_id, linked_contact_id, veces_hotboat,
     link_clicked, link_viewed_prices, link_selected_date) = row
    veces_hotboat = veces_hotboat or 0

    # Escala unica de actividad web, de menos a mas — link_clicked/viewed_prices/
    # selected_date ya vienen unificados por crm_sync (cubren tanto links de
    # WhatsApp como visitas directas), asi que esto calza con lo que muestra
    # "Links de Seguimiento" en Configuracion, no solo la clasificacion nueva.
    if veces_hotboat > 0:
        web_activity_label = "✅ Pagó"
    elif link_selected_date:
        web_activity_label = "🗓️ Eligió fecha"
    elif link_viewed_prices:
        web_activity_label = "💲 Vio precios"
    elif link_clicked:
        web_activity_label = "🔗 Clic en link"
    else:
        web_activity_label = None

    has_history = bool(veces_hotboat > 0 or web_activity_label)
    return {
        "has_history": has_history,
        "contacts_crm_id": contacts_crm_id,
        "linked_contact_id": linked_contact_id,
        "web_activity_label": web_activity_label,
        "veces_hotboat": veces_hotboat,
    }


