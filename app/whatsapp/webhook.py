"""
WhatsApp webhook handler
"""
import asyncio
import logging
import os
import re
import unicodedata
from datetime import datetime
from typing import Dict, Any, Optional

from app.whatsapp.client import whatsapp_client
from app.db.queries import save_conversation
from app.db.leads import increment_unread_count

logger = logging.getLogger(__name__)

# ── Menu follow-up: send nudge if user doesn't reply within FOLLOWUP_DELAY_S ──
# Backed by Postgres (not an in-memory dict + asyncio.Task) so scheduling and
# cancellation both work correctly across replicas — the message that
# schedules a follow-up and the reply that should cancel it can land on
# different processes, which an in-memory dict has no way to know about.
FOLLOWUP_DELAY_S = 120  # 2 minutes
FOLLOWUP_MSG_1 = "¿Todo bien? 😊"
FOLLOWUP_MSG_2 = "¿Quieres que te ayude con algo? 🙌"

# ── 24h check-in survey: WhatsApp's customer-service window closes 24h after
# the lead's last message, after which only a paid template can reach them —
# so we send one last free-text check-in right before it closes. Same
# Postgres-backed scheduling pattern as the follow-up above, but the window
# resets on EVERY inbound message (any message pushes due_at forward — see
# _schedule_csat_survey), and the reply (a bare "1".."5" rating for Popeye,
# "7" to call Capitán Tomás, or "8" to be put in touch with the tercerized
# experiences vendor) is handled in conversation.py's priority chain
# (PRIORITY -1), since only that chain has FAQ/notify access.
CSAT_SURVEY_DELAY_S = 23 * 3600 + 50 * 60  # 23h50m — just under the 24h window
CSAT_SURVEY_MSG_1 = (
    "Antes de que se cierre esta conversación... 🦜\n\n"
    "¿Pude resolver todas tus dudas? Cuéntame cómo lo hice calificándome del "
    "*1* al *5* ⭐ (1 = mal, 5 = excelente)"
)
CSAT_SURVEY_MSG_2 = (
    "Si no fue así, escribe 7 📞 y el Capitán Tomás te hablará en cuanto pueda.\n\n"
    "🌋 Ya conociste Pucón con la Experiencia HotBoat. ¿Y desde el cráter de un volcán?\n\n"
    "Escribe 8 y te conectamos con Diego, experto en actividades de calidad en Pucón. Te "
    "arma la salida en privado y con guías certificados:\n\n"
    "🌋 Subida al cráter del Villarrica, el volcán más activo de Chile\n"
    "🔦 Cavernas volcánicas, se hacen incluso con lluvia\n"
    "🚣 Rafting en el Trancura, desde 8 años\n"
    "🚴 Bici, trekking y termas\n\n"
    "Cuéntale qué te gustaría hacer y te propone el plan.\n\n"
    "Y si quieres reservar o tienes otra consulta, visita: "
    "https://hotboat.cl 🌐"
)

# ── Outgoing message ID cache ─────────────────────────────────────────────────
# Maps wamid (outgoing) → message text so that when a customer uses WhatsApp's
# "reply to" feature we can resolve which bot message they're citing.
# Kept in insertion order; capped at 2 000 entries (~a few days of messages).
_outgoing_wamid: dict[str, str] = {}
_OUTGOING_WAMID_MAX = 2000

# ── Incoming message dedup ────────────────────────────────────────────────────
# Meta redelivers the same webhook event when our handler doesn't ack fast
# enough (or just as at-least-once delivery). Without this guard, every
# redelivery re-sends push notifications, re-runs the bot, and can send a
# duplicate WhatsApp reply to the real customer. Checked before anything else
# runs for a given message_id.
#
# Backed by Postgres (not an in-memory dict) so it works correctly with
# multiple uvicorn replicas — a redelivered webhook can land on a different
# process than the one that handled the original, and an in-memory dict on
# that process would have no idea it was already seen.


def _ensure_dedup_table() -> None:
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS incoming_message_dedup (
                        message_id TEXT PRIMARY KEY,
                        seen_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
            conn.commit()
    except Exception as e:
        logger.warning(f"incoming_message_dedup table setup failed: {e}")


def _is_duplicate_incoming(message_id: Optional[str]) -> bool:
    """Atomically claims message_id via INSERT ... ON CONFLICT DO NOTHING.
    Returns True (duplicate) only when another process already claimed it
    first — the DB, not process memory, is the single source of truth.
    Fails open (returns False) on any DB error: a rare double-process is far
    better than silently dropping a real customer message."""
    if not message_id:
        return False
    import random
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO incoming_message_dedup (message_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (message_id,),
                )
                inserted = cur.rowcount > 0
                # Opportunistic cleanup — Meta's redelivery window is minutes,
                # not days, so 24h of history is generous. ~1% of calls avoids
                # needing a dedicated scheduler for such a small table.
                if random.random() < 0.01:
                    cur.execute(
                        "DELETE FROM incoming_message_dedup WHERE seen_at < NOW() - INTERVAL '24 hours'"
                    )
            conn.commit()
        return not inserted
    except Exception as e:
        logger.warning(f"dedup check failed for {message_id}: {e}")
        return False


def _is_admin_number(phone: str) -> bool:
    """True when an incoming message's sender is an admin WhatsApp number —
    either the owner's own number (ADMIN_PHONE — same env var
    content_router.py already uses to address outgoing admin notifications,
    comparing digits only so a "+56 9..." vs "56912345678" formatting
    mismatch doesn't matter; supports a comma-separated list), or any
    other staff member's number registered with a `phone` on their
    admin_users entry (see admin_router.py:admin_name_for_phone — lets
    Esteban, Néstor, etc. send gasto photos from their own numbers)."""
    digits = lambda s: "".join(c for c in (s or "") if c.isdigit())
    target = digits(phone)
    if not target:
        return False
    admins = os.getenv("ADMIN_PHONE", "56974950762").split(",")
    if any(digits(a) == target for a in admins):
        return True
    try:
        from app.booking.admin_router import admin_name_for_phone
        return admin_name_for_phone(phone) is not None
    except Exception:
        return False


async def _handle_admin_gasto_photo(from_number: str, local_image_path: str, caption: str) -> bool:
    """The owner sending Popeye a receipt photo runs it through the same
    AI-scan pipeline as the 🧾 Gastos tab in the admin panel (see
    gastos_router.py) — but doesn't save it yet. The scan result is held as
    a pending confirmation (gastos_router.save_pending_gasto) and a summary
    is sent back; the next text reply from this same number is handled by
    _handle_admin_gasto_reply() below, which confirms, edits, or cancels it.
    Always returns True (admin-photo intent either way) so the caller skips
    the normal customer bot flow for this message."""
    import base64
    try:
        from app.booking.gastos_router import scan_receipt, ScanRequest, save_pending_gasto, get_categoria_by_id

        with open(local_image_path, "rb") as f:
            imagen_base64 = base64.b64encode(f.read()).decode()

        scan = await scan_receipt(ScanRequest(imagen_base64=imagen_base64, mime_type="image/jpeg"), x_admin_key="")
        cat1 = get_categoria_by_id(scan.get("categoria1_id"))
        cat2 = get_categoria_by_id(scan.get("categoria2_id"))
        comercio = scan.get("comercio") or ""

        try:
            from app.booking.admin_router import admin_name_for_phone
            creado_por = admin_name_for_phone(from_number) or "Admin"
        except Exception:
            creado_por = "Admin"

        payload = {
            "fecha": scan.get("fecha") or datetime.now().date().isoformat(),
            "monto": scan.get("monto") or 0,
            "comercio": comercio,
            "descripcion": caption or comercio,
            "origen": "Banco Estado",
            "caption": caption or "",
            "creado_por": creado_por,
            "categoria1_id": cat1["id"] if cat1 else None,
            "categoria1_nombre": cat1["nombre"] if cat1 else "",
            "categoria2_id": cat2["id"] if cat2 else None,
            "categoria2_nombre": cat2["nombre"] if cat2 else "",
            "tipo_documento": "factura",
            "items": scan.get("items") or [],
            "imagen_base64": imagen_base64,
            "imagen_mime": "image/jpeg",
        }
        save_pending_gasto(from_number, payload)
        await whatsapp_client.send_text_message(from_number, _pending_gasto_summary_text(payload))
        return True
    except Exception as e:
        logger.error(f"_handle_admin_gasto_photo failed: {e}")
        try:
            await whatsapp_client.send_text_message(
                from_number, "⚠️ No pude leer la boleta automáticamente. Agrégala a mano en el panel de Gastos."
            )
        except Exception:
            pass
        return True  # still admin-photo intent — don't fall through to the customer bot flow


def _fecha_display(iso_fecha: str) -> str:
    """YYYY-MM-DD -> DD-MM-YYYY for display (Chilean convention); falls back
    to the raw value if it's not in the expected shape."""
    try:
        return datetime.strptime(iso_fecha, "%Y-%m-%d").strftime("%d-%m-%Y")
    except (ValueError, TypeError):
        return iso_fecha or ""


def _parse_fecha_input(raw: str) -> Optional[str]:
    """DD-MM-YYYY, DD/MM/YYYY, or already-ISO YYYY-MM-DD -> ISO. None if it
    doesn't parse as any of those — explicit day-first, same reasoning as
    sheets_sync._parse_sheet_date (a human typing a Chilean date, not a
    machine writing ISO, is the common case here)."""
    raw = (raw or "").strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _pending_gasto_summary_text(payload: dict) -> str:
    monto_fmt = f"${(payload.get('monto') or 0):,.0f}".replace(",", ".")
    comercio = payload.get("comercio") or ""
    descripcion = payload.get("descripcion") or ""
    origen = payload.get("origen") or "(sin origen)"
    cat1 = payload.get("categoria1_nombre") or "(sin categoría)"
    cat2 = payload.get("categoria2_nombre") or ""
    cat_line = cat1 + (f" > {cat2}" if cat2 else "")
    tipo = "Factura" if payload.get("tipo_documento") == "factura" else "Boleta"
    items = payload.get("items") or []
    lines = [
        "📸 Vi esto en la boleta:",
        f"💰 {monto_fmt}" + (f" — {comercio}" if comercio else ""),
        f"📅 Fecha: {_fecha_display(payload.get('fecha', ''))}",
        f"📝 Descripción: {descripcion}",
        f"🏦 Origen: {origen}",
        f"🗂️ Categoría: {cat_line}",
        f"📄 Tipo: {tipo}",
    ]
    creado_por = payload.get("creado_por") or ""
    if creado_por and creado_por != "Admin":
        lines.append(f"👤 Subido por: {creado_por}")
    if len(items) > 1:
        lines.append(f"🧾 {len(items)} ítems detectados (misma categoría para todos) — esto se agrega a Flujo de Caja, una fila por ítem:")
        for it in items:
            desc = it.get("descripcion") or "(sin descripción)"
            monto_it = it.get("monto") or 0
            cantidad_it = it.get("cantidad") or 1
            monto_it_fmt = f"${monto_it:,.0f}".replace(",", ".")
            qty_suffix = f" ({cantidad_it:g} un.)" if cantidad_it and cantidad_it != 1 else ""
            lines.append(f"  • {desc}{qty_suffix} — {monto_it_fmt}")
    lines += [
        "",
        "Responde:",
        "✅ *ok* para agregarlo así",
        "📅 *fecha: DD-MM-YYYY* para cambiar la fecha",
        "📝 *desc: <texto>* para cambiar la descripción",
        "🏦 *origen: <banco/cuenta>* para cambiar el origen",
        "🗂️ *cat: <categoría>* para cambiar la categoría (ej: cat: Mantenimiento)",
        "🗂️ *cat2: <subcategoría>* para la subcategoría",
        "📄 *boleta* o *factura* para el tipo de documento",
        "❌ *cancelar* para descartar",
    ]
    return "\n".join(lines)


_PENDING_GASTO_CONFIRM_WORDS = {"ok", "si", "sí", "dale", "listo", "confirmar", "agregar", "agregalo", "agrégalo"}
_PENDING_GASTO_CANCEL_WORDS = {"cancelar", "no", "descartar", "cancela"}


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


# One free-form message can edit several fields at once (e.g. "Descripción
# adaptador para motor. Categoría inversión, cat2 hb3. Boleta") — split on
# sentence-ish punctuation and match each piece against these keyword
# prefixes (colon optional, accents optional). Order matters: "categoria2"/
# "cat2" checked before the bare "categoria"/"cat" pattern, even though \b
# already stops "cat" from matching inside "cat2" — keeping them ordered
# here is just belt-and-suspenders against a future edit to the patterns.
_GASTO_FIELD_PATTERNS = [
    ("tipo_documento", re.compile(r"^(boleta|factura)$")),
    ("categoria2", re.compile(r"^(cat\s*2|categoria\s*2|subcategoria)\b[:\s]*")),
    ("categoria1", re.compile(r"^(cat|categoria)\b[:\s]*")),
    ("fecha", re.compile(r"^fecha\b[:\s]*")),
    ("descripcion", re.compile(r"^(descripcion|desc)\b[:\s]*")),
    ("origen", re.compile(r"^origen\b[:\s]*")),
]


def _parse_gasto_edit_segment(segment: str):
    """One comma/period-delimited chunk of a reply -> (field, value), or
    None if it doesn't start with any recognized keyword. Matching is done
    on an accent-stripped, lowercased copy so "Categoría"/"categoria" both
    work, but the VALUE is sliced from the original (accents intact) at the
    same offset — accent-stripping never changes character count for
    Spanish's vowels/ñ, so the offsets line up."""
    original = segment.strip()
    if not original:
        return None
    norm = _strip_accents(original).lower()
    for field, pattern in _GASTO_FIELD_PATTERNS:
        m = pattern.match(norm)
        if not m:
            continue
        if field == "tipo_documento":
            return ("tipo_documento", m.group(1))
        value = original[m.end():].strip(" :")
        if not value:
            continue
        return (field, value)
    return None


async def _apply_gasto_edits(from_number: str, payload: dict, edits: dict) -> list:
    """Applies a {field: value} batch (already deduped, last-one-wins per
    field) to `payload` in a fixed order — categoria1 before categoria2, so
    a "cat2" in the same message resolves against the just-updated parent.
    Returns a list of human-readable error strings for anything that didn't
    resolve (unknown category name, unparseable date); payload is mutated
    and saved for whatever DID apply."""
    from app.booking.gastos_router import save_pending_gasto, resolve_category_by_name, resolve_origen_by_name

    errors = []

    if "tipo_documento" in edits:
        payload["tipo_documento"] = edits["tipo_documento"]

    if "fecha" in edits:
        parsed = _parse_fecha_input(edits["fecha"])
        if parsed:
            payload["fecha"] = parsed
        else:
            errors.append(f'🤔 No entendí la fecha "{edits["fecha"]}". Probá con DD-MM-YYYY.')

    if "descripcion" in edits:
        payload["descripcion"] = edits["descripcion"]

    if "origen" in edits:
        payload["origen"] = resolve_origen_by_name(edits["origen"]) or edits["origen"]

    if "categoria1" in edits:
        match = resolve_category_by_name(edits["categoria1"], nivel=1)
        if match:
            payload["categoria1_id"] = match["id"]
            payload["categoria1_nombre"] = match["nombre"]
            payload["categoria2_id"] = None
            payload["categoria2_nombre"] = ""
        else:
            errors.append(f'🤔 No encontré la categoría "{edits["categoria1"]}".')

    if "categoria2" in edits:
        match = resolve_category_by_name(edits["categoria2"], nivel=2, parent_id=payload.get("categoria1_id")) \
            or resolve_category_by_name(edits["categoria2"], nivel=2)
        if match:
            payload["categoria2_id"] = match["id"]
            payload["categoria2_nombre"] = match["nombre"]
        else:
            errors.append(f'🤔 No encontré la subcategoría "{edits["categoria2"]}".')

    save_pending_gasto(from_number, payload)
    return errors


async def _finalize_pending_gasto(from_number: str, payload: dict) -> None:
    from app.booking.gastos_router import _create_gasto_internal, GastoCreate, GastoItemIn
    from app.booking.gastos_router import clear_pending_gasto as _clear_pending

    monto = payload.get("monto") or 0
    comercio = payload.get("comercio") or ""
    cat1_nombre = payload.get("categoria1_nombre") or ""
    cat2_nombre = payload.get("categoria2_nombre") or ""
    raw_items = payload.get("items") or []
    # Whatever category was confirmed applies to every line item, same as
    # the admin panel's "cascade to items" behavior — per-item overrides
    # still need the panel, this flow only edits the whole-receipt category.
    items = [
        GastoItemIn(
            descripcion=it.get("descripcion") or comercio,
            monto=it.get("monto") or 0,
            cantidad=it.get("cantidad") or 1,
            categoria_1=cat1_nombre,
            categoria_2=cat2_nombre,
        )
        for it in raw_items
        if it.get("descripcion")
    ]

    body = GastoCreate(
        fecha=payload.get("fecha") or datetime.now().date().isoformat(),
        monto=monto, descripcion=payload.get("descripcion") or comercio, comercio=comercio,
        imagen_base64=payload.get("imagen_base64", ""), imagen_mime=payload.get("imagen_mime", "image/jpeg"),
        categoria1_id=payload.get("categoria1_id"), categoria2_id=payload.get("categoria2_id"),
        tipo_documento=payload.get("tipo_documento") or "factura",
        origen=payload.get("origen") or "",
        notas="Agregado desde WhatsApp", items=items,
    )
    creado_por = payload.get("creado_por") or "Admin"
    res = await _create_gasto_internal(body, creado_por)
    _clear_pending(from_number)

    monto_fmt = f"${monto:,.0f}".replace(",", ".")
    reply = f"✅ Gasto agregado: {monto_fmt}"
    if comercio:
        reply += f" — {comercio}"
    if payload.get("origen"):
        reply += f"\n🏦 {payload['origen']}"
    if cat1_nombre:
        reply += f"\n🗂️ {cat1_nombre}" + (f" > {cat2_nombre}" if cat2_nombre else "")
    if len(items) > 1:
        reply += f"\n🧾 {len(items)} ítems detectados"
    reply += "\nRevisalo en el panel (🧾 Gastos) para ajustar más detalles."
    await whatsapp_client.send_text_message(from_number, reply)
    logger.info(f"📸 Gasto confirmado desde WhatsApp (admin): id={res.get('id')} monto={monto} comercio={comercio}")


async def _handle_admin_gasto_reply(from_number: str, text_body: str) -> bool:
    """A text reply from a number with a pending gasto confirmation (see
    _handle_admin_gasto_photo). "ok"/"cancelar" (or equivalents) act on the
    whole message; anything else is split on . , ; / newlines and each
    piece is matched against a field keyword (fecha/desc/origen/cat/cat2/
    boleta/factura — see _parse_gasto_edit_segment), so ONE reply can edit
    several fields at once, e.g. "Descripción X. Categoría Y, cat2 Z.
    Boleta". Returns False (nothing to do) when there's no pending gasto for
    this number, or it expired — the caller falls through to whatever
    normally handles this number."""
    from app.booking.gastos_router import get_pending_gasto
    from app.booking.gastos_router import clear_pending_gasto as _clear_pending

    payload = get_pending_gasto(from_number)
    if not payload:
        return False

    text = (text_body or "").strip()
    text_lower = text.lower()

    if text_lower in _PENDING_GASTO_CONFIRM_WORDS:
        await _finalize_pending_gasto(from_number, payload)
        return True

    if text_lower in _PENDING_GASTO_CANCEL_WORDS:
        _clear_pending(from_number)
        await whatsapp_client.send_text_message(from_number, "❌ Gasto descartado.")
        return True

    edits = {}
    for segment in re.split(r"[.,;\n]+", text):
        parsed = _parse_gasto_edit_segment(segment)
        if parsed:
            edits[parsed[0]] = parsed[1]  # last occurrence of a field wins

    if not edits:
        await whatsapp_client.send_text_message(
            from_number, "🤔 No entendí eso.\n\n" + _pending_gasto_summary_text(payload)
        )
        return True

    errors = await _apply_gasto_edits(from_number, payload, edits)
    reply = ("\n".join(errors) + "\n\n" if errors else "") + _pending_gasto_summary_text(payload)
    await whatsapp_client.send_text_message(from_number, reply)
    return True


# ── Per-number custom persona ────────────────────────────────────────────
# A phone number can get its own AI persona instead of the HotBoat sales
# bot. Personas (prompt + numbers) are managed in the admin panel's Chatbot
# tab — see app/bot/personas.py. The prompt is the ENTIRE system prompt for
# those numbers: no HotBoat business info, no booking SAFETY_FOOTER gets
# appended. Changes apply within ~30 s, no restart needed.


def _get_custom_prompt_for_number(phone: str) -> Optional[str]:
    """Persona prompt for this number, managed in the admin panel's Chatbot
    tab (app/bot/personas.py). Legacy <digits>.txt files are imported into
    the DB once, so the DB is the only source of truth now."""
    from app.bot.personas import get_persona_prompt_for_number
    return get_persona_prompt_for_number(phone)


async def _handle_custom_number_chat(from_number: str, text_body: str, custom_prompt: str, contact_name: str) -> None:
    """Answers with a plain AI chat using `custom_prompt` as the full system
    prompt — no cart, no availability, no menu, none of the deterministic
    HotBoat booking bot. Keeps its own short text-only history from
    whatsapp_conversations so it's a real back-and-forth, not single-shot."""
    from app.bot.ai_handler import AIHandler
    from app.db.leads import get_conversation_history

    try:
        history_raw = await get_conversation_history(from_number, limit=10)
        history = [
            {"role": "user" if h["direction"] == "incoming" else "assistant", "content": h["message_text"]}
            for h in history_raw
            if h.get("message_type") == "text" and h.get("message_text")
        ]

        handler = AIHandler()
        handler.system_prompt = custom_prompt  # full override of the system prompt (no HotBoat footer)

        reply = await handler.generate_response(text_body, history, contact_name)
        if reply == handler._fallback_response():
            # generate_response() never raises — on any AI failure (quota,
            # network, bad key) it silently returns AIHandler's hardcoded
            # HotBoat sales menu, which would be nonsense coming from a
            # custom persona. Treat it as a real failure here instead.
            raise RuntimeError("AI call failed (got the default HotBoat fallback menu)")
        await whatsapp_client.send_text_message(from_number, reply)
        await save_conversation(
            phone_number=from_number,
            customer_name=contact_name,
            message_text=text_body,
            response_text=reply,
            message_type="text",
            direction="incoming",
        )
    except Exception as e:
        logger.error(f"_handle_custom_number_chat failed for {from_number}: {e}")
        try:
            await whatsapp_client.send_text_message(from_number, "⚠️ No pude responder ahora, intenta de nuevo.")
        except Exception:
            pass


async def _send_welcome_message_if_new(lead: Optional[dict], phone_number: str, contact_name: str) -> None:
    """Send the assigned human variant's one-time welcome message, if this
    lead was JUST created with one (see get_or_create_lead in
    app/db/leads.py — welcome_message is only ever present in its return
    value for a brand-new lead assigned an is_human variant; any later
    lookup of the same phone goes through the "existing lead" branch,
    which never sets it). Called right after get_or_create_lead(), before
    the bot_enabled gate below — so it's the very first thing a customer
    sees when they land on a person instead of the automated bot."""
    welcome_message = (lead or {}).get("welcome_message")
    if not welcome_message:
        return
    try:
        result = await whatsapp_client.send_text_message(phone_number, welcome_message)
        wamid = (result or {}).get("messages", [{}])[0].get("id", "")
        await save_conversation(
            phone_number=phone_number,
            customer_name=contact_name,
            message_text="",
            response_text=welcome_message,
            message_type="text",
            message_id=wamid or None,
            direction="outgoing",
            bot_variant=lead.get("bot_variant"),
        )
    except Exception as e:
        logger.warning(f"Could not send welcome message to {phone_number}: {e}")


def _register_outgoing(result: dict, text: str, conversation_manager=None, phone: str = "") -> str:
    """Store the outgoing wamid returned by Meta's API and patch the in-memory
    conversation history so _resolve_quoted_message can find it by ID fast,
    within this same process. Returns the wamid (or "" if none), so callers
    can also pass it as outgoing_message_id to save_conversation — that DB
    column is what makes the quote resolvable from a different Railway
    replica than the one that sent the message, or after this process
    restarts (the in-memory cache here alone does not survive either)."""
    wamid = ""
    try:
        wamid = (result or {}).get("messages", [{}])[0].get("id", "")
        if not wamid:
            return ""
        _outgoing_wamid[wamid] = text
        if len(_outgoing_wamid) > _OUTGOING_WAMID_MAX:
            oldest = next(iter(_outgoing_wamid))
            del _outgoing_wamid[oldest]
        # Also patch the last assistant message in the in-memory conversation
        # so future history searches also find it.
        if conversation_manager and phone:
            conv = conversation_manager.conversations.get(phone, {})
            msgs = conv.get("messages", [])
            for m in reversed(msgs):
                if m.get("role") == "assistant" and not m.get("message_id"):
                    m["message_id"] = wamid
                    break
    except Exception:
        pass
    return wamid


def _ensure_followup_table() -> None:
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS pending_followups (
                        phone_number TEXT PRIMARY KEY,
                        contact_name TEXT,
                        due_at       TIMESTAMPTZ NOT NULL,
                        cancelled    BOOLEAN NOT NULL DEFAULT FALSE,
                        sent_at      TIMESTAMPTZ
                    )
                """)
            conn.commit()
    except Exception as e:
        logger.warning(f"pending_followups table setup failed: {e}")


def _ensure_csat_survey_table() -> None:
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS pending_csat_surveys (
                        phone_number TEXT PRIMARY KEY,
                        contact_name TEXT,
                        due_at       TIMESTAMPTZ NOT NULL,
                        sent_at      TIMESTAMPTZ,
                        responded_at TIMESTAMPTZ
                    )
                """)
            conn.commit()
    except Exception as e:
        logger.warning(f"pending_csat_surveys table setup failed: {e}")


def _schedule_csat_survey(phone_number: str, contact_name: str) -> None:
    """Push this phone's 24h check-in survey CSAT_SURVEY_DELAY_S into the
    future and clear sent_at/responded_at — called on every inbound text
    message (see the call sites below), mirroring how WhatsApp itself resets
    the real 24h customer-service window on each customer message. Must only
    be called AFTER conversation_manager.process_message() has already
    checked whether THIS message was itself a reply to a still-pending
    survey (PRIORITY -1 in conversation.py) — calling it earlier would wipe
    sent_at/responded_at before that check runs, and the reply would never
    be recognized as one."""
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pending_csat_surveys (phone_number, contact_name, due_at, sent_at, responded_at)
                    VALUES (%s, %s, NOW() + (%s || ' seconds')::interval, NULL, NULL)
                    ON CONFLICT (phone_number) DO UPDATE SET
                        contact_name = EXCLUDED.contact_name,
                        due_at       = EXCLUDED.due_at,
                        sent_at      = NULL,
                        responded_at = NULL
                    """,
                    (phone_number, contact_name, CSAT_SURVEY_DELAY_S),
                )
            conn.commit()
    except Exception as e:
        logger.warning(f"schedule_csat_survey failed for {phone_number}: {e}")


async def run_csat_survey_scheduler() -> None:
    """Periodic job (same advisory-lock-gated pattern as the other
    schedulers): sends the 24h check-in survey to any phone whose window is
    due and not already sent, as a two-bubble nudge like the menu follow-up.

    Claims due rows with an atomic UPDATE ... RETURNING instead of a SELECT
    followed by a separate UPDATE after sending. The old two-step version let
    a row sit "claimed in memory but still sent_at IS NULL in the DB" for the
    whole duration of the WhatsApp send (two API calls + a 1.5s gap) — if the
    scheduler-lock briefly changed hands between replicas, or the later
    UPDATE failed, the next poll (or the newly-locked replica) would select
    the same row again and resend the survey. Marking sent_at in the same
    query as the SELECT closes that window: Postgres guarantees only one
    concurrent claim of a given row can see it with sent_at IS NULL, so a
    row can never be sent twice regardless of what happens afterward."""
    from app.db.connection import get_connection
    while True:
        try:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE pending_csat_surveys
                        SET sent_at = NOW()
                        WHERE sent_at IS NULL AND due_at <= NOW()
                        RETURNING phone_number, contact_name
                    """)
                    due = cur.fetchall()
                conn.commit()

            for phone_number, contact_name in due:
                try:
                    logger.info(f"🦜 Sending 24h check-in survey to {phone_number}")
                    await whatsapp_client.send_text_message(phone_number, CSAT_SURVEY_MSG_1)
                    await asyncio.sleep(1.5)
                    await whatsapp_client.send_text_message(phone_number, CSAT_SURVEY_MSG_2)
                    for msg in (CSAT_SURVEY_MSG_1, CSAT_SURVEY_MSG_2):
                        try:
                            await save_conversation(
                                phone_number=phone_number,
                                customer_name=contact_name,
                                message_text="",
                                response_text=msg,
                                message_type="text",
                                direction="outgoing",
                            )
                        except Exception:
                            pass
                except Exception as e:
                    # Already claimed (sent_at set) even on failure — a
                    # permanently-failing send (bad number, etc.) shouldn't
                    # retry forever, same philosophy as the follow-up nudge.
                    logger.error(f"Error sending csat survey to {phone_number}: {e}")
        except Exception as e:
            logger.warning(f"csat_survey_scheduler error: {e}")
        await asyncio.sleep(60)


def _cancel_followup(phone_number: str) -> None:
    """Cancel any pending follow-up for this user (they replied)."""
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_followups SET cancelled=TRUE WHERE phone_number=%s AND sent_at IS NULL",
                    (phone_number,),
                )
            conn.commit()
    except Exception as e:
        logger.warning(f"cancel_followup failed for {phone_number}: {e}")


def _schedule_followup(phone_number: str, contact_name: str) -> None:
    """Schedule a menu follow-up ~FOLLOWUP_DELAY_S from now, replacing any
    existing one for this phone. A periodic job (run_followup_nudge_scheduler,
    gated by the scheduler advisory lock so only one replica runs it) sends
    it — nothing here schedules an in-process timer."""
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pending_followups (phone_number, contact_name, due_at, cancelled, sent_at)
                    VALUES (%s, %s, NOW() + (%s || ' seconds')::interval, FALSE, NULL)
                    ON CONFLICT (phone_number) DO UPDATE SET
                        contact_name = EXCLUDED.contact_name,
                        due_at       = EXCLUDED.due_at,
                        cancelled    = FALSE,
                        sent_at      = NULL
                    """,
                    (phone_number, contact_name, FOLLOWUP_DELAY_S),
                )
            conn.commit()
    except Exception as e:
        logger.warning(f"schedule_followup failed for {phone_number}: {e}")


async def run_followup_nudge_scheduler() -> None:
    """Periodic job replacing the old in-memory 5-min-style debounce: polls
    pending_followups for rows that are due, not cancelled, and not yet sent,
    sends the two-message nudge, and marks them sent. Runs on whichever
    process holds the scheduler advisory lock (see try_acquire_scheduler_lock
    in app/db/connection.py) — same pattern as the visitor-session closer."""
    from app.db.connection import get_connection
    while True:
        try:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT phone_number, contact_name FROM pending_followups
                        WHERE NOT cancelled AND sent_at IS NULL AND due_at <= NOW()
                    """)
                    due = cur.fetchall()

            for phone_number, contact_name in due:
                try:
                    logger.info(f"⏰ Sending menu follow-up to {phone_number}")
                    await whatsapp_client.send_text_message(phone_number, FOLLOWUP_MSG_1)
                    await asyncio.sleep(1.5)
                    await whatsapp_client.send_text_message(phone_number, FOLLOWUP_MSG_2)
                    for msg in (FOLLOWUP_MSG_1, FOLLOWUP_MSG_2):
                        try:
                            await save_conversation(
                                phone_number=phone_number,
                                customer_name=contact_name,
                                message_text="",
                                response_text=msg,
                                message_type="text",
                                direction="outgoing",
                            )
                        except Exception:
                            pass
                except Exception as e:
                    logger.error(f"Error sending follow-up to {phone_number}: {e}")
                finally:
                    # Mark done either way — a permanently-failing send (bad
                    # number, etc.) shouldn't retry forever.
                    try:
                        with get_connection() as conn:
                            with conn.cursor() as cur:
                                cur.execute(
                                    "UPDATE pending_followups SET sent_at=NOW() WHERE phone_number=%s",
                                    (phone_number,),
                                )
                            conn.commit()
                    except Exception as e:
                        logger.warning(f"failed to mark follow-up sent for {phone_number}: {e}")
        except Exception as e:
            logger.warning(f"followup_nudge_scheduler error: {e}")
        await asyncio.sleep(15)


# ── Unanswered-message alert: notify an operator when a customer's message
# has gone UNANSWERED_ALERT_MINUTES with no reply from anyone ────────────────
# Unlike the follow-up nudge above (a customer-facing "still there?" message,
# scheduled only after the bot's own menu reply), this is an OPERATOR alert —
# it never messages the customer, just tells whoever's responsible that
# something needs attention. Deliberately NOT scoped to bot_enabled=FALSE
# (human-answered) leads only: an automated lead stuck silent for 2+ min is
# itself a bug worth catching too — same class of silent failure the
# AI-quota-exhaustion alert in ai_handler.py exists to catch (a try/except
# deep in process_message() swallowing an error before any reply goes out
# looks identical to "normal processing" from the outside).
#
# IMPORTANT: "latest row has direction='incoming'" is NOT the same as
# "unanswered" — the normal auto-reply path (webhook.py's save_conversation
# calls after conversation_manager.process_message()) writes ONE row per
# customer turn with direction='incoming' AND response_text already filled
# with the bot's reply; direction only records where the row originated,
# not whether it got a reply. Found 2026-08-13: this fired a false alert on
# a lead the bot answered instantly, because the query checked direction
# alone. The real "still needs a reply" signal is response_text being
# empty (true for the bot_enabled=FALSE save-only path, and for a bot
# reply that silently failed) — always check both.
UNANSWERED_ALERT_MINUTES = 2
# Upper bound so a first deploy (or a scheduler that was down for a while)
# doesn't dredge up months-old abandoned conversations and fire one alert per
# each of them all at once — found 2026-08-12 verifying this on Staging: the
# very first run fired 117 alerts, several for conversations last touched in
# March/April. Only genuinely recent silence is worth paging someone about.
UNANSWERED_ALERT_MAX_AGE_HOURS = 24


def _ensure_unanswered_alerts_table() -> None:
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS unanswered_alerts (
                        phone_number     TEXT PRIMARY KEY,
                        last_incoming_at TIMESTAMPTZ NOT NULL,
                        alerted_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
            conn.commit()
    except Exception as e:
        logger.warning(f"unanswered_alerts table setup failed: {e}")


async def run_unanswered_alert_scheduler() -> None:
    """Periodic job (same advisory-lock-gated pattern as the other
    schedulers): finds conversations whose LATEST message is incoming and
    older than UNANSWERED_ALERT_MINUTES, and sends one alert per still-
    unanswered message — deduped via unanswered_alerts.last_incoming_at, so
    the same silence doesn't re-alert every tick. No explicit "cancel" step
    like the follow-up nudge needs: once someone replies, the conversation's
    latest message stops being 'incoming' and it simply drops out of the
    query below on the next tick. If the customer later sends a NEW message
    that also goes unanswered, last_incoming_at no longer matches and it
    alerts again."""
    from app.db.connection import get_connection
    from app.bot.variant_overrides import get_label_for_variant, is_variant_in_hours
    from app.notifications import push_notifier
    while True:
        try:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT latest.phone_number, latest.customer_name, latest.created_at,
                               latest.message_text, l.bot_variant
                        FROM (
                            SELECT DISTINCT ON (phone_number)
                                phone_number, customer_name, created_at, message_text,
                                response_text, direction
                            FROM whatsapp_conversations
                            ORDER BY phone_number, created_at DESC
                        ) latest
                        LEFT JOIN whatsapp_leads l ON l.phone_number = latest.phone_number
                        LEFT JOIN unanswered_alerts ua ON ua.phone_number = latest.phone_number
                        WHERE latest.direction = 'incoming'
                          AND (latest.response_text IS NULL OR latest.response_text = '')
                          AND latest.created_at <= NOW() - (%s || ' minutes')::interval
                          AND latest.created_at >= NOW() - (%s || ' hours')::interval
                          AND (ua.last_incoming_at IS NULL OR ua.last_incoming_at != latest.created_at)
                    """, (UNANSWERED_ALERT_MINUTES, UNANSWERED_ALERT_MAX_AGE_HOURS))
                    stale = cur.fetchall()

            for phone_number, contact_name, created_at, message_text, bot_variant in stale:
                # Outside the assigned variant's working hours (if it has
                # one), still mark it alerted below — so it doesn't get
                # reconsidered every 30s all night — but don't actually page
                # anyone; the ❗ badge in the conversations list already
                # shows it regardless of hours, this only gates the push.
                if is_variant_in_hours(bot_variant):
                    try:
                        variant_label = get_label_for_variant(bot_variant)
                        who = f"{variant_label}: " if variant_label else ""
                        preview = (message_text or "")[:100]
                        await push_notifier.send_notification(
                            title=f"⚠️ Sin responder hace {UNANSWERED_ALERT_MINUTES}+ min",
                            body=f'{who}{contact_name or phone_number} — "{preview}"',
                            data={"type": "unanswered_alert", "phone": phone_number},
                            priority="high",
                        )
                    except Exception as e:
                        logger.warning(f"Could not send unanswered alert for {phone_number}: {e}")
                try:
                    with get_connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute("""
                                INSERT INTO unanswered_alerts (phone_number, last_incoming_at, alerted_at)
                                VALUES (%s, %s, NOW())
                                ON CONFLICT (phone_number) DO UPDATE SET
                                    last_incoming_at = EXCLUDED.last_incoming_at,
                                    alerted_at = NOW()
                            """, (phone_number, created_at))
                        conn.commit()
                except Exception as e:
                    logger.warning(f"failed to record unanswered alert for {phone_number}: {e}")
        except Exception as e:
            logger.warning(f"unanswered_alert_scheduler error: {e}")
        await asyncio.sleep(30)


def _resolve_quoted_message(message: dict, conversation_manager, from_number: str) -> Optional[str]:
    """
    If the incoming message is a WhatsApp reply-to (quoted), return the text
    of the message being quoted so the bot can use it as extra context.

    Meta sends a 'context' object with the ID of the cited message.
    We look it up first in the in-memory conversation history (fast), then
    fall back to the saved conversation messages (covers older messages).
    """
    ctx = message.get("context")
    if not ctx:
        return None
    quoted_id = ctx.get("id")
    if not quoted_id:
        return None

    # 1. Outgoing-message cache (captures bot responses in the current process)
    if quoted_id in _outgoing_wamid:
        return _outgoing_wamid[quoted_id][:500]

    # 2. In-memory conversation history (bot responses patched with wamid,
    #    and incoming messages saved with their original wamid)
    conv = conversation_manager.conversations.get(from_number, {})
    for msg in reversed(conv.get("messages", [])):
        if msg.get("message_id") == quoted_id:
            text = msg.get("content") or msg.get("message_text") or ""
            return text[:500] if text else None

    # 3. DB fallback — covers messages from a previous process (this replica
    #    restarted, or the webhook carrying the quote landed on a different
    #    one of Railway's 4 replicas than the one that sent the message).
    #    message_id holds the INCOMING customer wamid; outgoing_message_id
    #    holds the bot's own wamid when it was saved via save_conversation's
    #    outgoing_message_id param — checking both covers either side.
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT message_text, response_text FROM whatsapp_conversations "
                    "WHERE message_id=%s OR outgoing_message_id=%s LIMIT 1",
                    (quoted_id, quoted_id),
                )
                row = cur.fetchone()
                if row:
                    text = (row[0] or row[1] or "").strip()
                    return text[:500] if text else None
    except Exception as e:
        logger.warning(f"Could not resolve quoted message {quoted_id}: {e}")

    return None


def verify_webhook(mode: Optional[str], token: Optional[str], expected_token: str) -> bool:
    """
    Verify webhook subscription request from Meta
    
    Args:
        mode: Should be "subscribe"
        token: Verification token from Meta
        expected_token: Our verification token
    
    Returns:
        True if verification successful
    """
    if mode == "subscribe" and token == expected_token:
        return True
    return False


async def handle_webhook(body: Dict[str, Any], conversation_manager) -> Dict[str, Any]:
    """
    Process incoming webhook from WhatsApp
    
    Args:
        body: Webhook payload from Meta
        conversation_manager: ConversationManager instance
    
    Returns:
        Processing result
    """
    try:
        # WhatsApp sends data in this structure
        if body.get("object") != "whatsapp_business_account":
            logger.warning(f"Unexpected webhook object: {body.get('object')}")
            return {"status": "ignored"}
        
        entries = body.get("entry", [])
        
        for entry in entries:
            changes = entry.get("changes", [])
            
            for change in changes:
                value = change.get("value", {})
                
                # Check if there are messages
                messages = value.get("messages", [])
                
                for message in messages:
                    await process_message(message, value, conversation_manager)
        
        return {"status": "processed"}
        
    except Exception as e:
        logger.error(f"Error handling webhook: {e}")
        import traceback
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


async def process_message(message: Dict[str, Any], value: Dict[str, Any], conversation_manager):
    """
    Process a single message
    
    Args:
        message: Message data
        value: Value data from webhook
        conversation_manager: ConversationManager instance
    """
    try:
        # Extract message info
        message_id = message.get("id")
        from_number = message.get("from")  # Sender's phone number
        message_type = message.get("type")
        timestamp = message.get("timestamp")
        
        # Extract contact info
        contacts = value.get("contacts", [])
        contact_name = contacts[0].get("profile", {}).get("name", "Usuario") if contacts else "Usuario"

        # Meta may redeliver the same webhook event (e.g. if we ack slowly) —
        # bail out before mark-as-read / push notification / bot processing.
        if _is_duplicate_incoming(message_id):
            logger.info(f"⏭️ Duplicate webhook delivery for message_id {message_id}, ignoring")
            return

        logger.info(f"📩 New message from {contact_name} ({from_number}): type={message_type}")

        # Mark as read
        try:
            await whatsapp_client.mark_as_read(message_id)
        except Exception as e:
            logger.warning(f"Could not mark message as read: {e}")
        
        # Handle different message types
        if message_type == "text":
            text_body = message.get("text", {}).get("body", "")
            logger.info(f"💬 Message text: {text_body}")

            # A reply to a pending gasto confirmation (see
            # _handle_admin_gasto_photo) takes priority over everything else
            # for this number — it's a direct continuation of a message they
            # just sent, not a new conversation.
            if await _handle_admin_gasto_reply(from_number, text_body):
                return

            # Number with its own AI persona (see app/bot/personas.py) → plain
            # AI chat, skip the entire HotBoat sales/booking flow below.
            custom_prompt = _get_custom_prompt_for_number(from_number)
            if custom_prompt:
                await _handle_custom_number_chat(from_number, text_body, custom_prompt, contact_name)
                return

            # Resolve quoted/replied-to message text so the bot knows which
            # specific bot message the user is replying to.
            quoted_text = _resolve_quoted_message(message, conversation_manager, from_number)
            quoted_id = (message.get("context") or {}).get("id")
            if quoted_text:
                logger.info(f"↩️ Reply to quoted message: {quoted_text[:80]}")

            # Ensure lead exists before saving ad referral
            from app.db.leads import get_or_create_lead
            lead = await get_or_create_lead(from_number, contact_name)
            await _send_welcome_message_if_new(lead, from_number, contact_name)

            # Save ad referral now that the lead row is guaranteed to exist
            referral = message.get("referral")
            ad_source = None
            if referral:
                logger.info(f"📢 Ad referral detected: {referral}")
                try:
                    from app.db.leads import save_lead_ad_source
                    ad_source = await save_lead_ad_source(from_number, referral)
                    # Report Lead conversion to Meta Conversions API
                    try:
                        from app.meta.conversions import fire_lead_event
                        await fire_lead_event(
                            phone_number=from_number,
                            ctwa_clid=referral.get("ctwa_clid"),
                            ad_name=ad_source,
                        )
                    except Exception as capi_err:
                        logger.warning(f"Meta CAPI Lead event failed: {capi_err}")
                except Exception as ref_err:
                    logger.warning(f"Could not save ad referral: {ref_err}")

            # Send push notification for incoming messages (replaces email) —
            # skipped outside the assigned variant's working hours, if it has
            # one set (see is_variant_in_hours). The message is still saved
            # and the bot_enabled gate below still runs unchanged either way
            # — this only silences the page to an operator.
            try:
                from app.notifications import push_notifier
                from app.bot.variant_overrides import get_label_for_variant, is_variant_in_hours
                _lead_variant = lead.get("bot_variant") if lead else None
                if is_variant_in_hours(_lead_variant):
                    await push_notifier.send_new_message_notification(
                        contact_name=contact_name,
                        phone_number=from_number,
                        message_preview=text_body,
                        ad_source=ad_source,
                        variant_label=get_label_for_variant(_lead_variant),
                    )
            except Exception as push_error:
                logger.warning(f"Could not send push notification: {push_error}")
            bot_enabled = lead.get("bot_enabled", True) if lead else True

            if not bot_enabled:
                logger.info(f"🤐 Bot disabled for {from_number}, saving message but not responding")
                # Save incoming message only, no bot response
                try:
                    await save_conversation(
                        phone_number=from_number,
                        customer_name=contact_name,
                        message_text=text_body,
                        response_text="",
                        message_type="text",
                        message_id=message_id,
                        direction="incoming",
                        bot_variant=lead.get("bot_variant") if lead else None,
                        quoted_wamid=quoted_id or None,
                    )
                    # Increment unread counter for incoming message
                    await increment_unread_count(from_number)
                except Exception as e:
                    logger.warning(f"Could not save conversation: {e}")
                return  # Exit early, no bot response

            # Cancel any pending follow-up — user is replying
            _cancel_followup(from_number)

            # Process the message with conversation manager
            try:
                response = await conversation_manager.process_message(
                    from_number=from_number,
                    message_text=text_body,
                    contact_name=contact_name,
                    message_id=message_id,
                    quoted_text=quoted_text,
                    lead_bot_variant=lead.get("bot_variant") if lead else None,
                )
            except Exception as e:
                logger.error(f"Error in conversation_manager.process_message: {e}")
                import traceback
                traceback.print_exc()
                # Send error message to user
                response = "🥬 ¡Ahoy, grumete! ⚓ Disculpa, estoy teniendo problemas técnicos. ¿Podrías intentar de nuevo en un momento?"

            # Check if the bot just sent the welcome menu → schedule a follow-up.
            # This flag is transient (conversation_manager.pending_followup_requests,
            # not conversation["metadata"]) precisely so it never gets persisted —
            # see the comment on that attribute for why it used to cause the nudge
            # to reschedule itself on every single reply.
            if from_number in conversation_manager.pending_followup_requests:
                conversation_manager.pending_followup_requests.discard(from_number)
                _schedule_followup(from_number, contact_name)
                logger.info(f"⏰ Follow-up scheduled for {from_number} in {FOLLOWUP_DELAY_S}s")

            # Reset the 24h check-in survey window — must run AFTER
            # process_message (see _schedule_csat_survey's docstring for why).
            _schedule_csat_survey(from_number, contact_name)

            response_text = None
            manual_handover_only = False
            _bot_wamid = None  # Meta's wamid for whichever message below becomes
            # response_text — lets a later customer reply-to (quote) resolve
            # back to it, see _register_outgoing/_resolve_quoted_message.

            # Send response (handle both text and accommodations with images)
            if isinstance(response, dict) and response.get("type") == "manual_override":
                logger.info(f"Manual handover active for {from_number}; skipping bot reply")
                manual_handover_only = True
            elif isinstance(response, dict) and response.get("type") == "accommodations_pdf":
                # Send accommodations images instead of PDF
                logger.info("Sending accommodations response with images")
                
                # First send the text introduction
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                # Then send all images from alojamientos folder
                from app.utils.media_handler import get_alojamientos_images
                image_paths = get_alojamientos_images()
                
                if image_paths:
                    for idx, image_path in enumerate(image_paths, 1):
                        try:
                            logger.info(f"Uploading alojamiento image {idx}/{len(image_paths)}: {image_path}")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")
                            
                            if media_id:
                                # Only add caption to the first image
                                caption = "📄 Información completa de alojamientos" if idx == 1 else None
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption
                                )
                                logger.info(f"✅ Alojamiento image {idx} sent successfully")
                            else:
                                logger.error(f"❌ Could not upload alojamiento image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending alojamiento image {idx}: {e}")
                else:
                    logger.warning("❌ No alojamiento images found")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. Por favor escribe 'alojamiento' y te envío la información por texto."
                    )
                
                # Store text response for database
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "experiences_pdf":
                logger.info("Sending experiences response (PDF opcional + imágenes)")
                
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                from app.utils.media_handler import (
                    get_experiences_delivery_items,
                    get_experiences_pdf_path,
                    guess_image_mime,
                )
                
                pdf_path = get_experiences_pdf_path()
                if pdf_path:
                    try:
                        media_id_pdf = await whatsapp_client.upload_media(pdf_path, mime_type="application/pdf")
                        if media_id_pdf:
                            await whatsapp_client.send_document_message(
                                to=from_number,
                                media_id=media_id_pdf,
                                filename="Experiencias_Pucon_HotBoat.pdf",
                                caption="📄 Resumen PDF — Rafting, Cabalgata y Navegación",
                            )
                            logger.info("✅ Experiences PDF sent")
                    except Exception as e:
                        logger.error(f"❌ Error sending experiences PDF: {e}")
                
                delivery = get_experiences_delivery_items()
                if delivery:
                    for idx, (image_path, caption) in enumerate(delivery, 1):
                        try:
                            mime = guess_image_mime(image_path)
                            logger.info(f"Uploading experience image {idx}/{len(delivery)}: {image_path} ({mime})")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type=mime)
                            if media_id:
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption,
                                )
                                logger.info(f"✅ Experience image {idx} sent")
                            else:
                                logger.error(f"❌ Could not upload experience image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending experience image {idx}: {e}")
                elif not pdf_path:
                    logger.warning("❌ No experience images or PDF")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. Por favor escribe 'experiencias' y te envío la información por texto."
                    )
                
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "package_pdf":
                # Send package images (one or more per pack)
                logger.info(f"Sending package images: {response.get('pdf_name')}")
                
                # First send the text introduction
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                # Then send all images from the pack folder
                from app.utils.media_handler import get_pack_images
                # Convert image name to folder name (e.g., "pack_romantico.jpg" -> "pack_romantico")
                image_name = response.get("pdf_name", "pack_romantico.jpg")
                pack_name = image_name.replace(".jpg", "").replace(".pdf", "")
                image_paths = get_pack_images(pack_name)
                
                if image_paths:
                    for idx, image_path in enumerate(image_paths, 1):
                        try:
                            logger.info(f"Uploading pack image {idx}/{len(image_paths)}: {image_path}")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")
                            
                            if media_id:
                                # Only add caption to the first image
                                caption = "📦 Información completa del pack" if idx == 1 else None
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption
                                )
                                logger.info(f"✅ Pack image {idx} sent successfully")
                            else:
                                logger.error(f"❌ Could not upload pack image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending pack image {idx}: {e}")
                else:
                    logger.warning(f"❌ No pack images found for: {pack_name}")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. El Capitán Tomás te contactará con la información."
                    )
                
                # Store text response for database
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "image_with_text":
                # Send single image with text (for packs summary)
                logger.info("Sending image with text response")
                
                image_path = response.get("image_path")
                text = response.get("text")
                caption = response.get("caption")
                
                if image_path and os.path.exists(image_path):
                    try:
                        # Upload and send image
                        logger.info(f"Uploading image: {image_path}")
                        media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")
                        
                        if media_id:
                            await whatsapp_client.send_image_message(
                                to=from_number,
                                media_id=media_id,
                                caption=caption
                            )
                            logger.info("✅ Image sent successfully")
                        else:
                            logger.error("❌ Could not upload image")
                    except Exception as e:
                        logger.error(f"❌ Error sending image: {e}")
                
                # Then send the text
                await whatsapp_client.send_text_message(from_number, text)
                
                # Store text response for database
                response_text = text
            elif isinstance(response, dict) and response.get("type") == "accommodations":
                # Send accommodations with images
                logger.info("Sending accommodations response with images")
                
                # First send the text introduction
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                # Then send images with captions
                import asyncio
                for item in response["images"]:
                    if item["type"] == "text":
                        await whatsapp_client.send_text_message(from_number, item["content"])
                    elif item["type"] == "image":
                        caption = item.get("caption", "")
                        image_path = item.get("image_path")
                        image_url = item.get("image_url")
                        
                        # Try to send using local file first (more reliable)
                        if image_path and image_path.startswith("http"):
                            # It's a URL, not a path
                            image_path = None
                        
                        sent = False
                        if image_path:
                            try:
                                # Upload to WhatsApp and send
                                logger.info(f"Uploading image from local path: {image_path}")
                                media_id = await whatsapp_client.upload_media(image_path)
                                if media_id:
                                    await whatsapp_client.send_image_message(
                                        from_number,
                                        media_id=media_id,
                                        caption=caption
                                    )
                                    sent = True
                                    logger.info(f"✅ Image sent successfully using media_id")
                            except Exception as e:
                                logger.warning(f"Failed to send image via upload: {e}, trying URL fallback")
                        
                        # Fallback to URL if local upload failed or not available
                        if not sent and image_url and not image_url.startswith("https://example.com"):
                            try:
                                await whatsapp_client.send_image_message(
                                    from_number,
                                    image_url=image_url,
                                    caption=caption
                                )
                                sent = True
                                logger.info(f"✅ Image sent successfully using URL")
                            except Exception as e:
                                logger.warning(f"Failed to send image via URL: {e}")
                        
                        # If both failed, send caption as text
                        if not sent:
                            logger.warning("Could not send image, sending caption as text")
                            await whatsapp_client.send_text_message(from_number, caption)
                        
                        # Small delay between images to avoid rate limiting
                        await asyncio.sleep(0.5)
                
                # Store text response for database
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "sequence":
                # Send each message separately with a delay, saving each one to DB individually
                import asyncio
                messages = response.get("messages", [])
                delay = response.get("delay", 1.5)
                for i, msg in enumerate(messages):
                    if i > 0:
                        await asyncio.sleep(delay)
                    _seq_result = await whatsapp_client.send_text_message(from_number, msg)
                    _seq_wamid = _register_outgoing(_seq_result, msg, conversation_manager, from_number)
                    try:
                        await save_conversation(
                            phone_number=from_number,
                            customer_name=contact_name,
                            message_text=text_body if i == 0 else "",
                            response_text=msg,
                            message_type="text",
                            message_id=message_id if i == 0 else None,
                            direction="incoming",
                            bot_variant=lead.get("bot_variant") if lead else None,
                            outgoing_message_id=_seq_wamid or None,
                            quoted_wamid=(quoted_id if i == 0 else None) or None,
                        )
                    except Exception as e:
                        logger.warning(f"Could not save sequence message {i}: {e}")
                await increment_unread_count(from_number)
                response_text = None  # Already saved above, skip the default save block
            elif response:
                # Regular text response — capture the wamid Meta returns so
                # the customer can "reply to" this message and the bot will
                # know which message is being cited.
                _send_result = await whatsapp_client.send_text_message(from_number, response)
                _bot_wamid = _register_outgoing(_send_result, str(response), conversation_manager, from_number)
                response_text = response

            # Save conversation to database when we either responded or explicitly skipped due to manual handover
            if response_text is not None or manual_handover_only:
                try:
                    text_to_save = response_text if response_text is not None else ""
                    await save_conversation(
                        phone_number=from_number,
                        customer_name=contact_name,
                        message_text=text_body,
                        response_text=text_to_save,
                        message_type=message_type,
                        message_id=message_id,
                        direction="incoming",
                        bot_variant=lead.get("bot_variant") if lead else None,
                        outgoing_message_id=_bot_wamid or None,
                        quoted_wamid=quoted_id or None,
                    )
                    # Increment unread counter for incoming message
                    await increment_unread_count(from_number)
                except Exception as e:
                    logger.warning(f"Could not save conversation: {e}")

        elif message_type == "interactive":
            # Handle button/list responses
            interactive = message.get("interactive", {})
            button_reply = interactive.get("button_reply", {})
            list_reply = interactive.get("list_reply", {})
            
            logger.info(f"🔘 Interactive message: button={button_reply}, list={list_reply}")
            
            # Send push for interactive (button/list) responses — skipped
            # outside the assigned variant's working hours (see
            # is_variant_in_hours in the text-message handler above).
            reply_text = (button_reply.get("title") or list_reply.get("title") or "Respuesta interactiva")
            try:
                from app.notifications import push_notifier
                from app.bot.variant_overrides import get_label_for_variant, is_variant_in_hours
                from app.db.leads import get_or_create_lead
                interactive_lead = await get_or_create_lead(from_number, contact_name)
                _interactive_variant = interactive_lead.get("bot_variant") if interactive_lead else None
                if is_variant_in_hours(_interactive_variant):
                    await push_notifier.send_new_message_notification(
                        contact_name=contact_name,
                        phone_number=from_number,
                        message_preview=reply_text,
                        variant_label=get_label_for_variant(_interactive_variant),
                    )
            except Exception as push_error:
                logger.warning(f"Could not send push for interactive: {push_error}")
            
            # TODO: Handle interactive responses
            await whatsapp_client.send_text_message(
                from_number,
                "Gracias por tu respuesta. Estamos procesando tu solicitud."
            )
        
        elif message_type == "image":
            _cancel_followup(from_number)
            image_obj = message.get("image", {}) or {}
            caption = (image_obj.get("caption") or "").strip()
            media_id = image_obj.get("id")
            logger.info(f"🖼️ Image message received (media_id={media_id}) caption='{caption}'")

            # Resolve quoted/replied-to message text — same as the text handler
            # above, so replying to a bot message with an image also works.
            quoted_text = _resolve_quoted_message(message, conversation_manager, from_number)
            quoted_id = (message.get("context") or {}).get("id")
            if quoted_text:
                logger.info(f"↩️ Reply to quoted message (image): {quoted_text[:80]}")
            media_url = None
            local_image_path = None
            
            try:
                if media_id:
                    # Try to download and save the image locally
                    from app.utils.media_handler import get_received_media_path
                    local_image_path = get_received_media_path(media_id)
                    download_success = await whatsapp_client.download_media(media_id, local_image_path)
                    if download_success:
                        logger.info(f"✅ Image downloaded and saved: {local_image_path}")
                    else:
                        local_image_path = None
                    
                    # Also get the URL for fallback
                    media_url = await whatsapp_client.get_media_url(media_id)
                    logger.info(f"Media URL fetched for {media_id}: {bool(media_url)}")
            except Exception as e:
                logger.warning(f"Could not fetch/download media for {media_id}: {e}")
            
            display_url = None
            if local_image_path:
                # Use API endpoint, not local path (frontend can't access local: prefix)
                display_url = f"/api/media/{media_id}"
            elif media_id:
                display_url = f"/api/media/{media_id}"
            elif media_url:
                display_url = media_url
            
            text_body = caption if caption else "[Imagen sin texto]"

            # Owner sending a receipt photo on his own number → straight to
            # Gastos (Gemini scan + save), no customer-facing flow at all
            # (no push/email notification, no conversation_manager, no
            # booking-image replies) — this channel is a utility shortcut,
            # not a real conversation.
            if local_image_path and _is_admin_number(from_number):
                await _handle_admin_gasto_photo(from_number, local_image_path, caption)
                return

            # Fetched here (not further down like before) so the push
            # notification below can be labeled with the lead's bot_variant
            # too — same lead row the bot_enabled check further down reuses.
            from app.db.leads import get_or_create_lead
            lead = await get_or_create_lead(from_number, contact_name)
            await _send_welcome_message_if_new(lead, from_number, contact_name)

            # Send push notification for incoming images (like text messages)
            # — skipped outside the assigned variant's working hours.
            try:
                from app.notifications import push_notifier
                from app.bot.variant_overrides import get_label_for_variant, is_variant_in_hours
                _image_variant = lead.get("bot_variant") if lead else None
                if is_variant_in_hours(_image_variant):
                    preview = caption[:80] if caption else "📷 Imagen"
                    await push_notifier.send_new_message_notification(
                        contact_name=contact_name,
                        phone_number=from_number,
                        message_preview=preview,
                        variant_label=get_label_for_variant(_image_variant),
                    )
            except Exception as push_error:
                logger.warning(f"Could not send push notification for image: {push_error}")

            # ALWAYS send email notification for incoming images (even if bot is disabled)
            try:
                await conversation_manager._send_incoming_message_email(
                    contact_name=contact_name,
                    phone_number=from_number,
                    message_text=f"🖼️ [Imagen] {text_body}",
                    message_id=message_id
                )
            except Exception as email_error:
                logger.warning(f"Could not send email notification for image: {email_error}")

            # Check if bot is enabled for this user
            bot_enabled = lead.get("bot_enabled", True) if lead else True

            if not bot_enabled:
                logger.info(f"🤐 Bot disabled for {from_number}, saving image but not responding")
                try:
                    if display_url:
                        await save_conversation(
                            phone_number=from_number,
                            customer_name=contact_name,
                            message_text=text_body,
                            response_text=display_url,
                            message_type="image",
                            message_id=message_id,
                            direction="incoming",
                            bot_variant=lead.get("bot_variant") if lead else None,
                            quoted_wamid=quoted_id or None,
                        )
                        # Increment unread counter for incoming image
                        await increment_unread_count(from_number)
                except Exception as e:
                    logger.warning(f"Could not save image conversation: {e}")
                return  # Exit early, no bot response

            try:
                response = await conversation_manager.process_message(
                    from_number=from_number,
                    message_text=text_body,
                    contact_name=contact_name,
                    message_id=message_id,
                    quoted_text=quoted_text,
                    lead_bot_variant=lead.get("bot_variant") if lead else None,
                )
            except Exception as e:
                logger.error(f"Error in conversation_manager.process_message for image: {e}")
                import traceback
                traceback.print_exc()
                response = "📸 ¡Recibimos tu imagen! Gracias 🙌"

            response_text = None
            manual_handover_only = False
            _bot_wamid = None

            if isinstance(response, dict) and response.get("type") == "manual_override":
                logger.info(f"Manual handover active for {from_number}; skipping bot reply (image)")
                manual_handover_only = True
            elif isinstance(response, dict) and response.get("type") == "accommodations_pdf":
                # Send accommodations PDF (triggered by image message)
                logger.info("Sending accommodations response with PDF (triggered by image message)")
                
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                from app.utils.media_handler import get_accommodations_pdf_path
                pdf_path = get_accommodations_pdf_path()
                
                if pdf_path:
                    try:
                        logger.info(f"Uploading PDF from: {pdf_path}")
                        media_id = await whatsapp_client.upload_media(pdf_path, mime_type="application/pdf")
                        
                        if media_id:
                            await whatsapp_client.send_document_message(
                                to=from_number,
                                media_id=media_id,
                                filename="Alojamientos_Pucon_HotBoat.pdf",
                                caption="📄 Información completa de alojamientos"
                            )
                            logger.info("✅ PDF sent successfully")
                    except Exception as e:
                        logger.error(f"❌ Error sending PDF: {e}")
                
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "experiences_pdf":
                logger.info("Sending experiences response (PDF opcional + imágenes) (triggered by image message)")

                await whatsapp_client.send_text_message(from_number, response["text"])

                from app.utils.media_handler import (
                    get_experiences_delivery_items,
                    get_experiences_pdf_path,
                    guess_image_mime,
                )

                pdf_path = get_experiences_pdf_path()
                if pdf_path:
                    try:
                        media_id_pdf = await whatsapp_client.upload_media(pdf_path, mime_type="application/pdf")
                        if media_id_pdf:
                            await whatsapp_client.send_document_message(
                                to=from_number,
                                media_id=media_id_pdf,
                                filename="Experiencias_Pucon_HotBoat.pdf",
                                caption="📄 Resumen PDF — Rafting, Cabalgata y Navegación",
                            )
                            logger.info("✅ Experiences PDF sent")
                    except Exception as e:
                        logger.error(f"❌ Error sending experiences PDF: {e}")

                delivery = get_experiences_delivery_items()
                if delivery:
                    for idx, (image_path, caption) in enumerate(delivery, 1):
                        try:
                            mime = guess_image_mime(image_path)
                            logger.info(f"Uploading experience image {idx}/{len(delivery)}: {image_path} ({mime})")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type=mime)
                            if media_id:
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption,
                                )
                                logger.info(f"✅ Experience image {idx} sent")
                            else:
                                logger.error(f"❌ Could not upload experience image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending experience image {idx}: {e}")
                elif not pdf_path:
                    logger.warning("❌ No experience images or PDF")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. Por favor escribe 'experiencias' y te envío la información por texto."
                    )

                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "package_pdf":
                logger.info(f"Sending package images (triggered by image message): {response.get('pdf_name')}")

                await whatsapp_client.send_text_message(from_number, response["text"])

                from app.utils.media_handler import get_pack_images
                image_name = response.get("pdf_name", "pack_romantico.jpg")
                pack_name = image_name.replace(".jpg", "").replace(".pdf", "")
                image_paths = get_pack_images(pack_name)

                if image_paths:
                    for idx, image_path in enumerate(image_paths, 1):
                        try:
                            logger.info(f"Uploading pack image {idx}/{len(image_paths)}: {image_path}")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")

                            if media_id:
                                caption = "📦 Información completa del pack" if idx == 1 else None
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption
                                )
                                logger.info(f"✅ Pack image {idx} sent successfully")
                            else:
                                logger.error(f"❌ Could not upload pack image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending pack image {idx}: {e}")
                else:
                    logger.warning(f"❌ No pack images found for: {pack_name}")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. El Capitán Tomás te contactará con la información."
                    )

                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "image_with_text":
                logger.info("Sending image with text response (triggered by image message)")

                image_path = response.get("image_path")
                text = response.get("text")
                caption = response.get("caption")

                if image_path and os.path.exists(image_path):
                    try:
                        logger.info(f"Uploading image: {image_path}")
                        media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")

                        if media_id:
                            await whatsapp_client.send_image_message(
                                to=from_number,
                                media_id=media_id,
                                caption=caption
                            )
                            logger.info("✅ Image sent successfully")
                        else:
                            logger.error("❌ Could not upload image")
                    except Exception as e:
                        logger.error(f"❌ Error sending image: {e}")

                await whatsapp_client.send_text_message(from_number, text)

                response_text = text
            elif isinstance(response, dict) and response.get("type") == "accommodations":
                logger.info("Sending accommodations response with images (triggered by image message)")
                
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                import asyncio
                for item in response["images"]:
                    if item["type"] == "text":
                        await whatsapp_client.send_text_message(from_number, item["content"])
                    elif item["type"] == "image":
                        caption = item.get("caption", "")
                        image_path = item.get("image_path")
                        image_url = item.get("image_url")
                        
                        # Try to send using local file first (more reliable)
                        if image_path and image_path.startswith("http"):
                            # It's a URL, not a path
                            image_path = None
                        
                        sent = False
                        if image_path:
                            try:
                                # Upload to WhatsApp and send
                                logger.info(f"Uploading image from local path: {image_path}")
                                media_id = await whatsapp_client.upload_media(image_path)
                                if media_id:
                                    await whatsapp_client.send_image_message(
                                        from_number,
                                        media_id=media_id,
                                        caption=caption
                                    )
                                    sent = True
                                    logger.info(f"✅ Image sent successfully using media_id")
                            except Exception as e:
                                logger.warning(f"Failed to send image via upload: {e}, trying URL fallback")
                        
                        # Fallback to URL if local upload failed or not available
                        if not sent and image_url and not image_url.startswith("https://example.com"):
                            try:
                                await whatsapp_client.send_image_message(
                                    from_number,
                                    image_url=image_url,
                                    caption=caption
                                )
                                sent = True
                                logger.info(f"✅ Image sent successfully using URL")
                            except Exception as e:
                                logger.warning(f"Failed to send image via URL: {e}")
                        
                        # If both failed, send caption as text
                        if not sent:
                            logger.warning("Could not send image, sending caption as text")
                            await whatsapp_client.send_text_message(from_number, caption)
                        
                        await asyncio.sleep(0.5)
                
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "sequence":
                messages = response.get("messages", [])
                delay = response.get("delay", 1.5)
                for i, msg in enumerate(messages):
                    if i > 0:
                        await asyncio.sleep(delay)
                    _seq_result = await whatsapp_client.send_text_message(from_number, msg)
                    _seq_wamid = _register_outgoing(_seq_result, msg, conversation_manager, from_number)
                    try:
                        await save_conversation(
                            phone_number=from_number,
                            customer_name=contact_name,
                            message_text=text_body if i == 0 else "",
                            response_text=msg,
                            message_type="image" if i == 0 else "text",
                            message_id=message_id if i == 0 else None,
                            quoted_wamid=(quoted_id if i == 0 else None) or None,
                            direction="incoming",
                            bot_variant=lead.get("bot_variant") if lead else None,
                            outgoing_message_id=_seq_wamid or None,
                        )
                    except Exception as e:
                        logger.warning(f"Could not save sequence message {i}: {e}")
                await increment_unread_count(from_number)
                response_text = None
            elif response:
                _send_result = await whatsapp_client.send_text_message(from_number, response)
                _bot_wamid = _register_outgoing(_send_result, str(response), conversation_manager, from_number)
                response_text = response

            if response_text is not None or manual_handover_only:
                try:
                    text_to_save = response_text if response_text is not None else ""
                    if display_url:
                        # response_text column is repurposed here to hold the
                        # CUSTOMER's media URL (see get_conversation_history),
                        # not the bot's reply — so the bot's own wamid must
                        # NOT be attached to this row, or a later quote of the
                        # bot's text would resolve to this image URL instead.
                        text_to_save = display_url
                        _bot_wamid = None
                    await save_conversation(
                        phone_number=from_number,
                        customer_name=contact_name,
                        message_text=text_body,
                        response_text=text_to_save,
                        message_type="image",
                        message_id=message_id,
                        direction="incoming",
                        bot_variant=lead.get("bot_variant") if lead else None,
                        outgoing_message_id=_bot_wamid or None,
                        quoted_wamid=quoted_id or None,
                    )
                    # Increment unread counter for incoming image
                    await increment_unread_count(from_number)
                except Exception as e:
                    logger.warning(f"Could not save image conversation: {e}")
        
        elif message_type == "audio":
            _cancel_followup(from_number)
            audio_obj = message.get("audio", {}) or {}
            media_id = audio_obj.get("id")
            mime_type = audio_obj.get("mime_type", "audio/ogg")
            logger.info(f"🎤 Audio message received (media_id={media_id}) mime_type='{mime_type}'")

            # Resolve quoted/replied-to message text — same as the text handler
            # above, so replying to a bot message with a voice note also works.
            quoted_text = _resolve_quoted_message(message, conversation_manager, from_number)
            quoted_id = (message.get("context") or {}).get("id")
            if quoted_text:
                logger.info(f"↩️ Reply to quoted message (audio): {quoted_text[:80]}")

            media_url = None
            local_audio_path = None
            
            try:
                if media_id:
                    # Try to download and save the audio locally
                    from app.utils.media_handler import get_received_media_path
                    
                    # Determine extension from mime_type
                    extension = "ogg"  # Default for WhatsApp
                    if "mp3" in mime_type:
                        extension = "mp3"
                    elif "mp4" in mime_type or "m4a" in mime_type:
                        extension = "m4a"
                    elif "wav" in mime_type:
                        extension = "wav"
                    
                    local_audio_path = get_received_media_path(media_id, extension=extension, media_type="audio")
                    download_success = await whatsapp_client.download_media(media_id, local_audio_path)
                    if download_success:
                        logger.info(f"✅ Audio downloaded and saved: {local_audio_path}")
                    else:
                        local_audio_path = None
                    
                    # Also get the URL for fallback
                    media_url = await whatsapp_client.get_media_url(media_id)
                    logger.info(f"Media URL fetched for audio {media_id}: {bool(media_url)}")
            except Exception as e:
                logger.warning(f"Could not fetch/download audio for {media_id}: {e}")
            
            display_url = None
            if local_audio_path:
                display_url = f"/api/media/{media_id}"
            elif media_id:
                display_url = f"/api/media/{media_id}"
            elif media_url:
                display_url = media_url

            # Speech-to-text: lets the bot actually read what was said
            # instead of only acknowledging "recibimos tu audio" — see
            # app/bot/audio_transcription.py. Falls back to the old static
            # placeholders on any failure (no speech, API outage, etc.), so
            # a transcription outage degrades to exactly today's behavior.
            transcribed_text = None
            if local_audio_path:
                from app.bot.audio_transcription import transcribe_audio
                transcribed_text = await transcribe_audio(local_audio_path)
                if transcribed_text:
                    logger.info(f"🎤📝 Audio transcribed: {transcribed_text[:200]}")
                else:
                    logger.info("🎤 Audio transcription returned nothing usable; falling back to placeholder")

            text_body = transcribed_text or "[Audio recibido]"

            # Fetched here (not further down like before) so the push
            # notification below can be labeled with the lead's bot_variant
            # too — same lead row the bot_enabled check further down reuses.
            from app.db.leads import get_or_create_lead
            lead = await get_or_create_lead(from_number, contact_name)
            await _send_welcome_message_if_new(lead, from_number, contact_name)

            # Send push notification for incoming audio (like text messages)
            # — skipped outside the assigned variant's working hours.
            try:
                from app.notifications import push_notifier
                from app.bot.variant_overrides import get_label_for_variant, is_variant_in_hours
                _audio_variant = lead.get("bot_variant") if lead else None
                if is_variant_in_hours(_audio_variant):
                    _audio_preview = f"🎤 {transcribed_text[:60]}" if transcribed_text else "🎤 Audio"
                    await push_notifier.send_new_message_notification(
                        contact_name=contact_name,
                        phone_number=from_number,
                        message_preview=_audio_preview,
                        variant_label=get_label_for_variant(_audio_variant),
                    )
            except Exception as push_error:
                logger.warning(f"Could not send push notification for audio: {push_error}")

            # ALWAYS send email notification for incoming audios (even if bot is disabled)
            try:
                await conversation_manager._send_incoming_message_email(
                    contact_name=contact_name,
                    phone_number=from_number,
                    message_text=f"🎤 {text_body}",
                    message_id=message_id
                )
            except Exception as email_error:
                logger.warning(f"Could not send email notification for audio: {email_error}")

            # Check if bot is enabled for this user
            bot_enabled = lead.get("bot_enabled", True) if lead else True

            if not bot_enabled:
                logger.info(f"🤐 Bot disabled for {from_number}, saving audio but not responding")
                try:
                    if display_url:
                        await save_conversation(
                            phone_number=from_number,
                            customer_name=contact_name,
                            message_text=text_body,
                            response_text=display_url,
                            message_type="audio",
                            message_id=message_id,
                            direction="incoming",
                            bot_variant=lead.get("bot_variant") if lead else None,
                            quoted_wamid=quoted_id or None,
                        )
                        # Increment unread counter for incoming audio
                        await increment_unread_count(from_number)
                except Exception as e:
                    logger.warning(f"Could not save audio conversation: {e}")
                return  # Exit early, no bot response

            # Process the audio message — feed the real transcript through
            # the normal bot pipeline (FAQ/flows/AI fallback) exactly like a
            # typed message, so Popeye can actually answer what was asked
            # instead of only acknowledging the audio. Falls back to the old
            # placeholder when transcription failed (see transcribed_text).
            try:
                response = await conversation_manager.process_message(
                    from_number=from_number,
                    message_text=transcribed_text or "[El usuario envió un audio]",
                    contact_name=contact_name,
                    message_id=message_id,
                    quoted_text=quoted_text,
                    lead_bot_variant=lead.get("bot_variant") if lead else None,
                )
            except Exception as e:
                logger.error(f"Error in conversation_manager.process_message for audio: {e}")
                import traceback
                traceback.print_exc()
                response = "🎤 ¡Recibimos tu audio! Gracias por tu mensaje 🙌"

            response_text = None
            manual_handover_only = False
            _bot_wamid = None

            if isinstance(response, dict) and response.get("type") == "manual_override":
                logger.info(f"Manual handover active for {from_number}; skipping bot reply (audio)")
                manual_handover_only = True
            elif isinstance(response, dict) and response.get("type") == "accommodations_pdf":
                # Send accommodations PDF (triggered by audio message)
                logger.info("Sending accommodations response with PDF (triggered by audio message)")
                
                await whatsapp_client.send_text_message(from_number, response["text"])
                
                from app.utils.media_handler import get_accommodations_pdf_path
                pdf_path = get_accommodations_pdf_path()
                
                if pdf_path:
                    try:
                        logger.info(f"Uploading PDF from: {pdf_path}")
                        media_id = await whatsapp_client.upload_media(pdf_path, mime_type="application/pdf")
                        
                        if media_id:
                            await whatsapp_client.send_document_message(
                                to=from_number,
                                media_id=media_id,
                                filename="Alojamientos_Pucon_HotBoat.pdf",
                                caption="📄 Información completa de alojamientos"
                            )
                            logger.info("✅ PDF sent successfully")
                    except Exception as e:
                        logger.error(f"❌ Error sending PDF: {e}")
                
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "experiences_pdf":
                logger.info("Sending experiences response (PDF opcional + imágenes) (triggered by audio message)")

                await whatsapp_client.send_text_message(from_number, response["text"])

                from app.utils.media_handler import (
                    get_experiences_delivery_items,
                    get_experiences_pdf_path,
                    guess_image_mime,
                )

                pdf_path = get_experiences_pdf_path()
                if pdf_path:
                    try:
                        media_id_pdf = await whatsapp_client.upload_media(pdf_path, mime_type="application/pdf")
                        if media_id_pdf:
                            await whatsapp_client.send_document_message(
                                to=from_number,
                                media_id=media_id_pdf,
                                filename="Experiencias_Pucon_HotBoat.pdf",
                                caption="📄 Resumen PDF — Rafting, Cabalgata y Navegación",
                            )
                            logger.info("✅ Experiences PDF sent")
                    except Exception as e:
                        logger.error(f"❌ Error sending experiences PDF: {e}")

                delivery = get_experiences_delivery_items()
                if delivery:
                    for idx, (image_path, caption) in enumerate(delivery, 1):
                        try:
                            mime = guess_image_mime(image_path)
                            logger.info(f"Uploading experience image {idx}/{len(delivery)}: {image_path} ({mime})")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type=mime)
                            if media_id:
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption,
                                )
                                logger.info(f"✅ Experience image {idx} sent")
                            else:
                                logger.error(f"❌ Could not upload experience image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending experience image {idx}: {e}")
                elif not pdf_path:
                    logger.warning("❌ No experience images or PDF")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. Por favor escribe 'experiencias' y te envío la información por texto."
                    )

                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "package_pdf":
                logger.info(f"Sending package images (triggered by audio message): {response.get('pdf_name')}")

                await whatsapp_client.send_text_message(from_number, response["text"])

                from app.utils.media_handler import get_pack_images
                image_name = response.get("pdf_name", "pack_romantico.jpg")
                pack_name = image_name.replace(".jpg", "").replace(".pdf", "")
                image_paths = get_pack_images(pack_name)

                if image_paths:
                    for idx, image_path in enumerate(image_paths, 1):
                        try:
                            logger.info(f"Uploading pack image {idx}/{len(image_paths)}: {image_path}")
                            media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")

                            if media_id:
                                caption = "📦 Información completa del pack" if idx == 1 else None
                                await whatsapp_client.send_image_message(
                                    to=from_number,
                                    media_id=media_id,
                                    caption=caption
                                )
                                logger.info(f"✅ Pack image {idx} sent successfully")
                            else:
                                logger.error(f"❌ Could not upload pack image {idx}")
                        except Exception as e:
                            logger.error(f"❌ Error sending pack image {idx}: {e}")
                else:
                    logger.warning(f"❌ No pack images found for: {pack_name}")
                    await whatsapp_client.send_text_message(
                        from_number,
                        "⚠️ Lo siento, las imágenes no están disponibles en este momento. El Capitán Tomás te contactará con la información."
                    )

                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "image_with_text":
                logger.info("Sending image with text response (triggered by audio message)")

                image_path = response.get("image_path")
                text = response.get("text")
                caption = response.get("caption")

                if image_path and os.path.exists(image_path):
                    try:
                        logger.info(f"Uploading image: {image_path}")
                        media_id = await whatsapp_client.upload_media(image_path, mime_type="image/jpeg")

                        if media_id:
                            await whatsapp_client.send_image_message(
                                to=from_number,
                                media_id=media_id,
                                caption=caption
                            )
                            logger.info("✅ Image sent successfully")
                        else:
                            logger.error("❌ Could not upload image")
                    except Exception as e:
                        logger.error(f"❌ Error sending image: {e}")

                await whatsapp_client.send_text_message(from_number, text)

                response_text = text
            elif isinstance(response, dict) and response.get("type") == "accommodations":
                logger.info("Sending accommodations response with images (triggered by audio message)")

                await whatsapp_client.send_text_message(from_number, response["text"])

                import asyncio
                for item in response["images"]:
                    if item["type"] == "text":
                        await whatsapp_client.send_text_message(from_number, item["content"])
                    elif item["type"] == "image":
                        caption = item.get("caption", "")
                        image_path = item.get("image_path")
                        image_url = item.get("image_url")
                        
                        if image_path and image_path.startswith("http"):
                            image_path = None
                        
                        sent = False
                        if image_path:
                            try:
                                logger.info(f"Uploading image from local path: {image_path}")
                                media_id = await whatsapp_client.upload_media(image_path)
                                if media_id:
                                    await whatsapp_client.send_image_message(
                                        from_number,
                                        media_id=media_id,
                                        caption=caption
                                    )
                                    sent = True
                                    logger.info(f"✅ Image sent successfully using media_id")
                            except Exception as e:
                                logger.warning(f"Failed to send image via upload: {e}, trying URL fallback")
                        
                        if not sent and image_url and not image_url.startswith("https://example.com"):
                            try:
                                await whatsapp_client.send_image_message(
                                    from_number,
                                    image_url=image_url,
                                    caption=caption
                                )
                                sent = True
                                logger.info(f"✅ Image sent successfully using URL")
                            except Exception as e:
                                logger.warning(f"Failed to send image via URL: {e}")
                        
                        if not sent:
                            logger.warning("Could not send image, sending caption as text")
                            await whatsapp_client.send_text_message(from_number, caption)
                        
                        await asyncio.sleep(0.5)
                
                response_text = response["text"]
            elif isinstance(response, dict) and response.get("type") == "sequence":
                messages = response.get("messages", [])
                delay = response.get("delay", 1.5)
                for i, msg in enumerate(messages):
                    if i > 0:
                        await asyncio.sleep(delay)
                    _seq_result = await whatsapp_client.send_text_message(from_number, msg)
                    _seq_wamid = _register_outgoing(_seq_result, msg, conversation_manager, from_number)
                    try:
                        await save_conversation(
                            phone_number=from_number,
                            customer_name=contact_name,
                            message_text=text_body if i == 0 else "",
                            response_text=msg,
                            message_type="audio" if i == 0 else "text",
                            message_id=message_id if i == 0 else None,
                            direction="incoming",
                            bot_variant=lead.get("bot_variant") if lead else None,
                            outgoing_message_id=_seq_wamid or None,
                            quoted_wamid=(quoted_id if i == 0 else None) or None,
                        )
                    except Exception as e:
                        logger.warning(f"Could not save sequence message {i}: {e}")
                await increment_unread_count(from_number)
                response_text = None
            elif response:
                _send_result = await whatsapp_client.send_text_message(from_number, response)
                _bot_wamid = _register_outgoing(_send_result, str(response), conversation_manager, from_number)
                response_text = response

            if response_text is not None or manual_handover_only:
                try:
                    text_to_save = response_text if response_text is not None else ""
                    if display_url:
                        # response_text column holds the CUSTOMER's media URL
                        # here (see get_conversation_history) — don't attach
                        # the bot's wamid to it, see the image handler above.
                        text_to_save = display_url
                        _bot_wamid = None
                    await save_conversation(
                        phone_number=from_number,
                        customer_name=contact_name,
                        message_text=text_body,
                        response_text=text_to_save,
                        message_type="audio",
                        message_id=message_id,
                        direction="incoming",
                        bot_variant=lead.get("bot_variant") if lead else None,
                        outgoing_message_id=_bot_wamid or None,
                        quoted_wamid=quoted_id or None,
                    )
                    # Increment unread counter for incoming audio
                    await increment_unread_count(from_number)
                except Exception as e:
                    logger.warning(f"Could not save audio conversation: {e}")
        
        else:
            logger.info(f"ℹ️ Unsupported message type: {message_type}")
            await whatsapp_client.send_text_message(
                from_number,
                "Disculpa, solo puedo procesar mensajes de texto, imágenes y audios por ahora. ¿En qué puedo ayudarte?"
            )
    
    except Exception as e:
        logger.error(f"Error processing message: {e}")
        import traceback
        traceback.print_exc()








