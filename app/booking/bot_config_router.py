"""
Bot configuration router — CRUD for chatbot messages and keywords.
"""
import logging
from typing import Optional, List
from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel

logger = logging.getLogger(__name__)

bot_config_router = APIRouter(prefix="/api/admin/bot", tags=["bot-config"])


def _check_auth(key: str):
    pass  # Auth disabled (same as admin_router)


# ── Pydantic models ───────────────────────────────────────────────────────────

class ResponseUpdate(BaseModel):
    content_es: Optional[str] = None
    content_en: Optional[str] = None
    content_pt: Optional[str] = None
    menu_option: Optional[int] = None
    active: Optional[bool] = None
    button_label: Optional[str] = None
    show_in_menu: Optional[bool] = None
    menu_description: Optional[str] = None
    menu_description_en: Optional[str] = None
    menu_description_pt: Optional[str] = None


class KeywordCreate(BaseModel):
    keyword: str
    response_key: str


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_conn():
    from app.db.connection import get_connection
    return get_connection()


def _ensure_tables():
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_responses (
                        response_key     TEXT PRIMARY KEY,
                        label            TEXT NOT NULL DEFAULT '',
                        content_es       TEXT,
                        content_en       TEXT,
                        content_pt       TEXT,
                        menu_option      INT,
                        active           BOOLEAN NOT NULL DEFAULT TRUE,
                        button_label     TEXT,
                        show_in_menu     BOOLEAN NOT NULL DEFAULT FALSE,
                        menu_description TEXT,
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                # Add columns that may be missing in existing tables
                for col_def in [
                    "menu_option         INT",
                    "active              BOOLEAN NOT NULL DEFAULT TRUE",
                    "button_label        TEXT",
                    "show_in_menu        BOOLEAN NOT NULL DEFAULT FALSE",
                    "menu_description    TEXT",
                    "menu_description_en TEXT",
                    "menu_description_pt TEXT",
                ]:
                    try:
                        cur.execute(f"ALTER TABLE bot_responses ADD COLUMN IF NOT EXISTS {col_def}")
                    except Exception:
                        pass
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_keywords (
                        id           SERIAL PRIMARY KEY,
                        keyword      TEXT UNIQUE NOT NULL,
                        response_key TEXT NOT NULL,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                # A/B test variants for Popeye's messages — see
                # app/bot/variant_overrides.py for how these are consumed.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_ab_variants (
                        id           SERIAL PRIMARY KEY,
                        variant_key  TEXT UNIQUE NOT NULL,
                        label        TEXT NOT NULL,
                        is_active    BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                for col_def in [
                    # Relative share among active variants — deterministic
                    # weighted assignment picks whichever active variant is
                    # furthest behind its target share (see
                    # app/db/leads.py:_pick_active_variant), not a coin flip.
                    # Values are relative to each other, not required to sum
                    # to 100 (e.g. 70/30 or 7/3 behave identically).
                    "weight       INT NOT NULL DEFAULT 1",
                    # AI-model plumbing for a future dimension of the test —
                    # NOT wired into any live response path yet (Popeye's
                    # conversation logic is currently 100% rule-based; see
                    # app/bot/ai_handler.py's docstring). Nullable = "use
                    # whatever the bot does today" for that variant.
                    "ai_provider  TEXT",
                    "ai_model     TEXT",
                    # FAQ response_keys (FAQHandler's canned-keyword matches,
                    # e.g. 'precio', 'caracteristicas' — see app/bot/faq.py)
                    # to skip for this variant, so a matching free-text
                    # question falls through the priority chain instead of
                    # being intercepted, e.g. to reach the live-AI fallback.
                    # NULL/empty = nothing disabled, current behavior.
                    "disabled_triggers TEXT[]",
                    # Per-variant override for the editable part of the AI's
                    # system prompt (character, tone, what to emphasize) —
                    # see app/bot/ai_handler.py:build_system_prompt(). The
                    # safety-critical rules (no fake booking confirmations,
                    # can't add to cart) are a fixed footer ALWAYS appended,
                    # never overridable here. NULL = use the default prompt.
                    "system_prompt TEXT",
                    # Whether to send the canned Popeye welcome menu on a
                    # lead's very first message. TRUE (default) = current
                    # behavior, unchanged. FALSE = the first message is
                    # processed like any other (FAQ/flows/AI fallback) instead
                    # of being short-circuited to the menu — see
                    # ConversationManager.process_message()'s is_first branch.
                    "show_welcome_menu BOOLEAN NOT NULL DEFAULT TRUE",
                    # TRUE = ningún operador automático responde acá — un
                    # humano (Tomás, Esteban, ...) contesta a mano. Leads
                    # nuevos asignados a una variante is_human quedan con
                    # bot_enabled = FALSE desde el momento en que se crean
                    # (ver get_or_create_lead en app/db/leads.py), así se
                    # reusa el gate que ya existe en webhook.py en vez de un
                    # camino paralelo. FALSE (default) = variante automática,
                    # comportamiento actual sin cambios.
                    "is_human     BOOLEAN NOT NULL DEFAULT FALSE",
                    # Horario de atención de esta variante, hora de Chile
                    # (0-23 para schedule_start_hour, 1-24 para
                    # schedule_end_hour — 24 = "hasta medianoche"). NULL/NULL
                    # (default) = sin restricción, disponible 24/7, igual que
                    # el comportamiento de siempre. Cuando ambos están
                    # definidos, las notificaciones push (mensaje nuevo / sin
                    # responder) se silencian fuera de ese rango — ver
                    # is_variant_in_hours() en app/bot/variant_overrides.py.
                    # NO afecta a quién se le asigna un lead nuevo (eso es
                    # puramente por peso, ver _pick_active_variant en
                    # app/db/leads.py — un intento anterior de filtrar
                    # también la asignación por horario dejaba variantes sin
                    # horario casi sin leads nuevos mientras alguien con
                    # horario estuviera "de turno", revertido 2026-08-12).
                    "schedule_start_hour SMALLINT",
                    "schedule_end_hour   SMALLINT",
                    # Mensaje que recibe un cliente nuevo la primera vez que
                    # escribe y queda asignado a esta variante — pensado para
                    # variantes is_human (Tomás, Esteban, ...), donde nada
                    # responde automático después: sin este mensaje el
                    # cliente no tendría ninguna señal de que alguien lo va a
                    # atender. NULL (default) = usa la plantilla genérica de
                    # _default_welcome_message() de abajo con el label de la
                    # variante interpolado, en vez de un texto fijo guardado
                    # — así que si el operador nunca lo personaliza y más
                    # tarde le cambia el label a la variante, el mensaje se
                    # actualiza solo. Ver get_or_create_lead en
                    # app/db/leads.py (dónde se resuelve) y el gate
                    # "hola Popeye" en app/whatsapp/webhook.py (por qué el
                    # mensaje menciona que Popeye puede ayudar con lo básico
                    # mientras tanto).
                    "welcome_message TEXT",
                    # Smooth weighted round-robin running counter (nginx-style
                    # load-balancer algorithm) — see
                    # app/db/leads.py:_pick_active_variant(). Replaced the
                    # plain weighted-random pick 2026-11 at the owner's
                    # request: "que se vayan turnando según los pesos" and
                    # "que no salga la misma dos veces seguidas". Each pick
                    # bumps every eligible variant's rr_current_weight by its
                    # own weight, the highest wins (ties broken by whichever
                    # wasn't just picked), then the winner's counter drops by
                    # the total weight — converges to each variant's
                    # weight/total share over time, same as before, but in a
                    # predictable rotation instead of a coin flip.
                    "rr_current_weight DOUBLE PRECISION NOT NULL DEFAULT 0",
                    # TRUE = esta variante usa el camino "agéntico": la IA
                    # responde con tool-calling real (puede agregar al
                    # carrito, consultar disponibilidad, pedir el traspaso a
                    # Capitán Tomás) en vez de la cadena de ~25 ramas
                    # scripteadas de ConversationManager._process_message_impl.
                    # FALSE (default) = comportamiento de siempre, sin cambio
                    # para ninguna variante existente — ver
                    # app/bot/ai_tools.py y ConversationManager._try_agentic_ai.
                    "agentic_tools BOOLEAN NOT NULL DEFAULT FALSE",
                ]:
                    try:
                        cur.execute(f"ALTER TABLE bot_ab_variants ADD COLUMN IF NOT EXISTS {col_def}")
                    except Exception:
                        pass
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_message_overrides (
                        id           SERIAL PRIMARY KEY,
                        variant_key  TEXT NOT NULL REFERENCES bot_ab_variants(variant_key) ON DELETE CASCADE,
                        message_key  TEXT NOT NULL,
                        content_es   TEXT NOT NULL,
                        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE(variant_key, message_key)
                    )
                """)
                # Per-admin-user quick-reply snippets — deliberately separate
                # from bot_responses' menu_option system (the existing
                # "Chatbot" quick-reply buttons replay real bot menu logic:
                # multi-message sequences, images, cart state, etc. — none of
                # that applies to a free-text canned reply). An operator with
                # zero rows here still sees the legacy menu_option-driven
                # buttons unchanged — see GET /custom-quick-replies/mine in
                # main.py for the fallback. Only once they add their own does
                # their quick-reply bar switch to this independent list.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS custom_quick_replies (
                        id              SERIAL PRIMARY KEY,
                        admin_user_name TEXT NOT NULL,
                        label           TEXT NOT NULL,
                        message         TEXT NOT NULL,
                        sort_order      INT NOT NULL DEFAULT 0,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        marks_csat_sent BOOLEAN NOT NULL DEFAULT FALSE
                    )
                """)
                cur.execute("""
                    ALTER TABLE custom_quick_replies
                    ADD COLUMN IF NOT EXISTS marks_csat_sent BOOLEAN NOT NULL DEFAULT FALSE
                """)
                # message is historically NOT NULL — a PDF-only quick reply (no
                # text) still needs an empty string to satisfy it; relax the
                # constraint instead so '' doesn't have to be special-cased later.
                cur.execute("""
                    ALTER TABLE custom_quick_replies
                    ALTER COLUMN message DROP NOT NULL
                """)
                cur.execute("""
                    ALTER TABLE custom_quick_replies
                    ADD COLUMN IF NOT EXISTS pdf_filename TEXT,
                    ADD COLUMN IF NOT EXISTS pdf_caption TEXT
                """)
                conn.commit()
        logger.info("✅ bot_responses / bot_keywords / bot_ab_variants tables ready")
    except Exception as e:
        logger.warning("bot config tables setup failed: %s", e)


def _resolve_admin_user_name(x_admin_key: str) -> Optional[str]:
    from app.booking.admin_router import _get_admin_users, verify_admin_key
    user = verify_admin_key(x_admin_key, _get_admin_users())
    return user.get("name") if user else None


# ── Responses ─────────────────────────────────────────────────────────────────

@bot_config_router.get("/responses")
async def get_responses():
    """Return all bot responses from DB."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT response_key, label, content_es, content_en, content_pt,
                           menu_option, active, button_label,
                           show_in_menu, menu_description, updated_at,
                           menu_description_en, menu_description_pt
                    FROM bot_responses ORDER BY
                        CASE WHEN menu_option IS NULL THEN 9999 ELSE menu_option END,
                        response_key
                """)
                rows = cur.fetchall()
        return {"responses": [
            {
                "response_key": r[0],
                "label": r[1],
                "content_es": r[2],
                "content_en": r[3],
                "content_pt": r[4],
                "menu_option": r[5],
                "active": r[6],
                "button_label": r[7],
                "show_in_menu": r[8],
                "menu_description": r[9],
                "updated_at": r[10].isoformat() if r[10] else None,
                "menu_description_en": r[11],
                "menu_description_pt": r[12],
            }
            for r in rows
        ]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.put("/responses/{key}")
async def update_response(key: str, data: ResponseUpdate):
    """Create or update a bot response."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO bot_responses
                        (response_key, label, content_es, content_en, content_pt,
                         menu_option, active, button_label, show_in_menu,
                         menu_description, menu_description_en, menu_description_pt)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (response_key) DO UPDATE
                    SET content_es          = COALESCE(EXCLUDED.content_es,   bot_responses.content_es),
                        content_en          = COALESCE(EXCLUDED.content_en,   bot_responses.content_en),
                        content_pt          = COALESCE(EXCLUDED.content_pt,   bot_responses.content_pt),
                        menu_option         = EXCLUDED.menu_option,
                        active              = EXCLUDED.active,
                        button_label        = EXCLUDED.button_label,
                        show_in_menu        = EXCLUDED.show_in_menu,
                        menu_description    = EXCLUDED.menu_description,
                        menu_description_en = EXCLUDED.menu_description_en,
                        menu_description_pt = EXCLUDED.menu_description_pt,
                        updated_at          = NOW()
                """, (
                    key, key,
                    data.content_es, data.content_en, data.content_pt,
                    data.menu_option,
                    data.active if data.active is not None else True,
                    data.button_label,
                    data.show_in_menu if data.show_in_menu is not None else False,
                    data.menu_description,
                    data.menu_description_en,
                    data.menu_description_pt,
                ))
                conn.commit()
        return {"status": "ok", "key": key}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Quick-reply list (used by chat UI) ────────────────────────────────────────

@bot_config_router.get("/quick-replies")
async def get_quick_replies():
    """Return active quick-reply buttons sorted by menu_option."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT menu_option, button_label, response_key, label
                    FROM bot_responses
                    WHERE menu_option IS NOT NULL AND active = TRUE
                    ORDER BY menu_option
                """)
                rows = cur.fetchall()
        return {"buttons": [
            {
                "menu_option": r[0],
                "button_label": r[1] or r[3] or r[2],
                "response_key": r[2],
            }
            for r in rows
        ]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Per-user custom quick replies (management, from admin-bookings.html) ──────
# x-admin-key identifies the operator, same pattern as the admin_users and
# vendor push-subscription endpoints. Each operator only ever sees/edits
# their own rows — there is no shared/global row in this table (the
# "default" experience for someone who hasn't made their own yet is just
# the legacy menu_option-driven buttons, untouched, via /quick-replies above
# and /api/custom-quick-replies/mine in main.py for the /chat iframe).

class CustomQuickReplyCreate(BaseModel):
    label: str
    message: str = ""
    admin_user_name: Optional[str] = None  # only honored for a full-access (sections=None) requester, to set up quick replies on behalf of another operator (e.g. Tom configuring Esteban's)
    marks_csat_sent: bool = False  # if true, sending this snippet also marks the 24h check-in survey as sent for that conversation (see send_custom_quick_reply in main.py), so the automatic scheduler doesn't send it again
    pdf_filename: Optional[str] = None  # filename of a PDF already sitting in media/documents (see GET /available-pdfs) — sent as a WhatsApp document after the text, if any
    pdf_caption: Optional[str] = None


class CustomQuickReplyUpdate(BaseModel):
    label: Optional[str] = None
    message: Optional[str] = None
    marks_csat_sent: Optional[bool] = None
    pdf_filename: Optional[str] = None
    pdf_caption: Optional[str] = None
    clear_pdf: bool = False  # explicit flag to remove an attached PDF (pdf_filename=None alone means "leave unchanged")


def _resolve_target_user(x_admin_key: str, requested_target: Optional[str] = None):
    """Resolve who a custom-quick-replies request operates on.

    Normally that's just the requester (own key → own name). A full-access
    admin (sections=None, e.g. Tom) may instead pass `requested_target` to
    operate on another operator's quick replies (e.g. setting up Esteban's).
    Returns (admin_user_name, is_full_access).
    """
    from app.booking.admin_router import _get_admin_users, verify_admin_key
    users = _get_admin_users()
    requester = verify_admin_key(x_admin_key, users)
    if not requester:
        raise HTTPException(401, "Clave inválida")
    admin_user_name = requester.get("name")
    is_full_access = requester.get("sections") is None
    target = (requested_target or "").strip()
    if target and target != admin_user_name:
        if not is_full_access:
            raise HTTPException(403, "Solo un admin con acceso completo puede gestionar respuestas rápidas de otro usuario")
        if not any(u.get("name") == target for u in users):
            raise HTTPException(404, f"Usuario '{target}' no existe")
        admin_user_name = target
    return admin_user_name, is_full_access


@bot_config_router.get("/custom-quick-replies")
async def list_custom_quick_replies(x_admin_key: str = Header(""), admin_user_name: Optional[str] = None):
    admin_user_name, _ = _resolve_target_user(x_admin_key, admin_user_name)
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, label, message, sort_order, marks_csat_sent, pdf_filename, pdf_caption
                FROM custom_quick_replies
                WHERE admin_user_name = %s ORDER BY sort_order, id
            """, (admin_user_name,))
            rows = cur.fetchall()
    return {"replies": [
        {"id": r[0], "label": r[1], "message": r[2], "sort_order": r[3], "marks_csat_sent": r[4],
         "pdf_filename": r[5], "pdf_caption": r[6]} for r in rows
    ]}


def _validate_pdf_filename(pdf_filename: Optional[str]) -> Optional[str]:
    """None/''  -> None (no attachment). Otherwise must match a real file in
    media/documents (same directory get_package_pdf_path reads from) — this
    is the one spot both the create and update endpoints route through, so a
    quick reply can never end up pointing at a PDF that doesn't exist."""
    pdf_filename = (pdf_filename or "").strip()
    if not pdf_filename:
        return None
    from app.utils.media_handler import get_package_pdf_path
    if not get_package_pdf_path(pdf_filename):
        raise HTTPException(400, f"No existe el PDF '{pdf_filename}' en el sistema")
    return pdf_filename


@bot_config_router.get("/available-pdfs")
async def list_available_pdfs(x_admin_key: str = Header("")):
    """PDFs already sitting in media/documents — the pool a quick reply's
    pdf_filename can point at. Adding a NEW PDF still requires a developer to
    drop the file in there and deploy; this just lets the admin pick among
    whatever already exists without typing a filename by hand."""
    from app.utils.media_handler import DOCUMENTS_DIR
    import os
    try:
        files = sorted(f for f in os.listdir(DOCUMENTS_DIR) if f.lower().endswith(".pdf"))
    except Exception:
        files = []
    return {"files": files}


@bot_config_router.post("/custom-quick-replies")
async def create_custom_quick_reply(body: CustomQuickReplyCreate, x_admin_key: str = Header("")):
    admin_user_name, _ = _resolve_target_user(x_admin_key, body.admin_user_name)
    label = body.label.strip()
    message = body.message.strip()
    pdf_filename = _validate_pdf_filename(body.pdf_filename)
    if not label or (not message and not pdf_filename):
        raise HTTPException(400, "Completa el label y el mensaje y/o adjunta un PDF")
    pdf_caption = (body.pdf_caption or "").strip() or None
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM custom_quick_replies WHERE admin_user_name = %s",
                        (admin_user_name,))
            next_order = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO custom_quick_replies
                    (admin_user_name, label, message, sort_order, marks_csat_sent, pdf_filename, pdf_caption)
                VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (admin_user_name, label, message, next_order, body.marks_csat_sent, pdf_filename, pdf_caption))
            new_id = cur.fetchone()[0]
        conn.commit()
    return {"id": new_id}


@bot_config_router.put("/custom-quick-replies/{reply_id}")
async def update_custom_quick_reply(reply_id: int, body: CustomQuickReplyUpdate, x_admin_key: str = Header("")):
    from app.booking.admin_router import _get_admin_users, verify_admin_key
    requester = verify_admin_key(x_admin_key, _get_admin_users())
    if not requester:
        raise HTTPException(401, "Clave inválida")
    is_full_access = requester.get("sections") is None
    fields, values = [], []
    if body.label is not None:
        fields.append("label = %s"); values.append(body.label.strip())
    if body.message is not None:
        fields.append("message = %s"); values.append(body.message.strip())
    if body.marks_csat_sent is not None:
        fields.append("marks_csat_sent = %s"); values.append(body.marks_csat_sent)
    if body.clear_pdf:
        fields.append("pdf_filename = NULL"); fields.append("pdf_caption = NULL")
    elif body.pdf_filename is not None:
        fields.append("pdf_filename = %s"); values.append(_validate_pdf_filename(body.pdf_filename))
        if body.pdf_caption is not None:
            fields.append("pdf_caption = %s"); values.append(body.pdf_caption.strip() or None)
    if not fields:
        return {"ok": True}
    # A full-access admin (Tom) can edit any row by id; anyone else only their own.
    if is_full_access:
        values += [reply_id]
        where = "id = %s"
    else:
        values += [reply_id, requester.get("name")]
        where = "id = %s AND admin_user_name = %s"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE custom_quick_replies SET {', '.join(fields)} WHERE {where}",
                values,
            )
            if cur.rowcount == 0:
                raise HTTPException(404, "No encontrada")
        conn.commit()
    return {"ok": True}


@bot_config_router.delete("/custom-quick-replies/{reply_id}")
async def delete_custom_quick_reply(reply_id: int, x_admin_key: str = Header("")):
    from app.booking.admin_router import _get_admin_users, verify_admin_key
    requester = verify_admin_key(x_admin_key, _get_admin_users())
    if not requester:
        raise HTTPException(401, "Clave inválida")
    is_full_access = requester.get("sections") is None
    if is_full_access:
        params = (reply_id,)
        where = "id = %s"
    else:
        params = (reply_id, requester.get("name"))
        where = "id = %s AND admin_user_name = %s"
    with _get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM custom_quick_replies WHERE {where}", params)
            if cur.rowcount == 0:
                raise HTTPException(404, "No encontrada")
        conn.commit()
    return {"ok": True}


# ── Shared helper (importable by other modules) ───────────────────────────────

def get_bot_response(key: str, lang: str = "es") -> Optional[str]:
    """Return bot response content from DB for the given key and language, or None."""
    if lang == "es":
        from app.bot.variant_overrides import get_override
        override = get_override(key)
        if override:
            return override

    try:
        col = {"es": "content_es", "en": "content_en", "pt": "content_pt"}.get(lang, "content_es")
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {col}, content_es FROM bot_responses WHERE response_key = %s",
                    (key,)
                )
                row = cur.fetchone()
        if row:
            return row[0] or row[1]
    except Exception:
        pass
    return None


_EMOJI_NUMS = {
    0: "0️⃣", 1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣",
    5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣", 9: "9️⃣",
}


_DEFAULT_HEADERS = {
    "es": "🥬 ¡Ahoy, grumete! ⚓\n\nSoy *Popeye el Marino*, cabo segundo del *HotBoat Chile* 🚤🔥\n\nPuedes preguntarme por:",
    "en": "🥬 Ahoy, sailor! ⚓\n\nI'm *Popeye the Sailor*, second mate of *HotBoat Chile* 🚤🔥\n\nYou can ask me about:",
    "pt": "🥬 Ahoy, marujo! ⚓\n\nEu sou *Popeye o Marinheiro*, segundo imediato do *HotBoat Chile* 🚤🔥\n\nVocê pode me perguntar sobre:",
}

_DEFAULT_FOOTERS = {
    "es": "Si prefieres hablar con el *Capitán Tomás*, escribe *\"Llamar a Tomás\"*, *\"Ayuda\"*, o simplemente *7️⃣* 👨‍✈️🌿\n\n¿Listo para zarpar, grumete? ⛵\n\n*¿Qué número eliges?*",
    "en": "If you'd rather talk to *Captain Tomás*, write *\"Call Tomás\"*, *\"Help\"*, or simply *7️⃣* 👨‍✈️🌿\n\nReady to set sail, sailor? ⛵\n\n*Which number do you choose?*",
    "pt": "Se preferir falar com o *Capitão Tomás*, escreva *\"Ligar para Tomás\"*, *\"Ajuda\"*, ou simplesmente *7️⃣* 👨‍✈️🌿\n\nPronto para zarpar, marujo? ⛵\n\n*Qual número você escolhe?*",
}


def build_main_menu_text(lang: str = "es") -> Optional[str]:
    """Auto-build the welcome menu from show_in_menu=true items. If the
    current lead's A/B variant has a "main_menu" override, that full text
    is returned as-is instead — it's authored as a complete, ready-to-send
    replacement, not a fragment to merge with the DB-driven menu."""
    if lang == "es":
        from app.bot.variant_overrides import get_override
        override = get_override("main_menu")
        if override:
            return override

    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT menu_option, menu_description,
                           menu_description_en, menu_description_pt
                    FROM bot_responses
                    WHERE show_in_menu = TRUE AND active = TRUE
                      AND menu_option IS NOT NULL AND menu_description IS NOT NULL
                    ORDER BY menu_option
                """)
                items = cur.fetchall()
        if not items:
            return None
        header = get_bot_response("menu_header", lang) or _DEFAULT_HEADERS.get(lang, _DEFAULT_HEADERS["es"])
        footer = get_bot_response("menu_footer", lang) or _DEFAULT_FOOTERS.get(lang, _DEFAULT_FOOTERS["es"])
        lines = [header, ""]
        for (opt, desc_es, desc_en, desc_pt) in items:
            if lang == "en":
                desc = desc_en or desc_es
            elif lang == "pt":
                desc = desc_pt or desc_es
            else:
                desc = desc_es
            emoji = _EMOJI_NUMS.get(opt, f"{opt}.")
            lines.append(f"{emoji} *{desc}*")
            lines.append("")
        lines.append(footer)
        text = "\n".join(lines)
        if lang == "es":
            text += "\n\n_🌍 ¿Hablas otro idioma? Escribe *\"inglés\"* o *\"português\"*_"
        return text
    except Exception as e:
        logger.warning("build_main_menu_text failed: %s", e)
        return None


@bot_config_router.get("/build-menu")
async def build_menu_preview(lang: str = "es"):
    """Return the auto-generated welcome menu text (preview, does not save)."""
    text = build_main_menu_text(lang)
    if text is None:
        raise HTTPException(status_code=404, detail="No show_in_menu items found")
    return {"text": text, "lang": lang}


# ── A/B test variants ──────────────────────────────────────────────────────────

class VariantCreate(BaseModel):
    variant_key: str
    label: str
    weight: int = 1
    is_human: bool = False
    schedule_start_hour: Optional[int] = None
    schedule_end_hour: Optional[int] = None
    welcome_message: Optional[str] = None


class VariantUpdate(BaseModel):
    label: Optional[str] = None
    is_active: Optional[bool] = None
    weight: Optional[int] = None
    ai_provider: Optional[str] = None
    ai_model: Optional[str] = None
    disabled_triggers: Optional[List[str]] = None
    system_prompt: Optional[str] = None
    show_welcome_menu: Optional[bool] = None
    is_human: Optional[bool] = None
    agentic_tools: Optional[bool] = None
    # No Optional[int]=None aquí a propósito: no hay forma de distinguir "no
    # tocar este campo" de "bórralo (vuelve a sin restricción)" con el mismo
    # tipo. clear_schedule=True es la señal explícita para lo segundo — ver
    # update_ab_variant.
    schedule_start_hour: Optional[int] = None
    schedule_end_hour: Optional[int] = None
    clear_schedule: Optional[bool] = None
    welcome_message: Optional[str] = None


class OverrideUpsert(BaseModel):
    variant_key: str
    message_key: str
    content_es: str


# Common high-traffic keys an operator would want to vary — surfaced in the
# admin UI as a dropdown; free text is also accepted for anything else.
# "main_menu" is deliberately excluded — it has its own dedicated welcome-
# message editor in the admin UI instead of the generic key picker below.
AB_SUGGESTED_KEYS = [
    "date_has_availability", "time_confirmed_ask_party",
    "time_not_recognized", "time_not_available", "pricing", "features",
    "location", "extras_menu", "weather", "what_to_bring", "cancellation",
]

# FAQHandler's canned-keyword response_keys (app/bot/faq.py) — a DIFFERENT
# namespace from AB_SUGGESTED_KEYS above (those are get_text()/get_bot_response()
# override keys). These are what a variant's disabled_triggers list refers to.
FAQ_TRIGGER_KEYS = [
    "precio", "caracteristicas", "ubicación", "extras", "traer",
    "clima", "contacto", "cancelar", "llamar a tomas",
]


def _default_ai_prompt() -> str:
    """The default editable AI system-prompt body, shown in the admin UI as
    the starting point/placeholder for a variant's custom prompt."""
    try:
        from app.bot.ai_handler import _default_editable_prompt
        return _default_editable_prompt()
    except Exception:
        return ""


def _all_faq_trigger_keys() -> List[str]:
    """FAQ_TRIGGER_KEYS plus any custom response_key an operator added
    directly to bot_responses (e.g. via a new bot_keywords entry)."""
    keys = set(FAQ_TRIGGER_KEYS)
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT response_key FROM bot_responses")
                keys.update(r[0] for r in cur.fetchall() if r[0])
    except Exception:
        pass
    return sorted(keys)


# ── Per-number personas (see app/bot/personas.py) ─────────────────────────────

class PersonaBody(BaseModel):
    name: str
    system_prompt: str
    numbers: List[str] = []


@bot_config_router.get("/personas")
async def list_personas_endpoint():
    from app.bot.personas import list_personas
    try:
        return {"personas": list_personas()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.post("/personas")
async def create_persona_endpoint(data: PersonaBody):
    from app.bot.personas import save_persona
    try:
        return {"ok": True, "id": save_persona(None, data.name, data.system_prompt, data.numbers)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.put("/personas/{persona_id}")
async def update_persona_endpoint(persona_id: int, data: PersonaBody):
    from app.bot.personas import save_persona
    try:
        save_persona(persona_id, data.name, data.system_prompt, data.numbers)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.delete("/personas/{persona_id}")
async def delete_persona_endpoint(persona_id: int):
    from app.bot.personas import delete_persona
    try:
        delete_persona(persona_id)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.get("/ab-variants")
async def list_ab_variants():
    """Return all A/B variants with their override count."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT v.id, v.variant_key, v.label, v.is_active, v.created_at,
                           COUNT(o.id) AS override_count, v.weight, v.ai_provider, v.ai_model,
                           v.disabled_triggers, v.system_prompt, v.show_welcome_menu, v.is_human,
                           v.schedule_start_hour, v.schedule_end_hour, v.welcome_message, v.agentic_tools
                    FROM bot_ab_variants v
                    LEFT JOIN bot_message_overrides o ON o.variant_key = v.variant_key
                    GROUP BY v.id
                    ORDER BY v.created_at
                """)
                rows = cur.fetchall()
        active_weight_total = sum(r[6] or 1 for r in rows if r[3]) or 1
        from app.bot.variant_overrides import default_welcome_message
        return {
            "variants": [
                {
                    "id": r[0], "variant_key": r[1], "label": r[2],
                    "is_active": r[3], "created_at": r[4].isoformat() if r[4] else None,
                    "override_count": r[5], "weight": r[6],
                    "ai_provider": r[7], "ai_model": r[8],
                    "disabled_triggers": list(r[9]) if r[9] else [],
                    "system_prompt": r[10],
                    "show_welcome_menu": r[11] if r[11] is not None else True,
                    "is_human": bool(r[12]),
                    "schedule_start_hour": r[13],
                    "schedule_end_hour": r[14],
                    "welcome_message": r[15],
                    "agentic_tools": bool(r[16]),
                    # Vacío cuando no hay texto propio guardado — el admin UI
                    # usa esto solo como placeholder/prefill, nunca lo
                    # confunde con un valor guardado.
                    "welcome_message_default": default_welcome_message(r[2]),
                    # Informational only — the actual split is deterministic
                    # (see _pick_active_variant), this just previews the
                    # target ratio implied by the current weights.
                    "target_share_pct": round((r[6] or 1) / active_weight_total * 100, 1) if r[3] else None,
                }
                for r in rows
            ],
            "suggested_keys": AB_SUGGESTED_KEYS,
            "faq_trigger_keys": _all_faq_trigger_keys(),
            "default_system_prompt": _default_ai_prompt(),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.post("/ab-variants")
async def create_ab_variant(data: VariantCreate):
    key = data.variant_key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="variant_key requerido")
    if (data.schedule_start_hour is None) != (data.schedule_end_hour is None):
        raise HTTPException(status_code=400, detail="schedule_start_hour y schedule_end_hour van juntos, o ninguno")
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO bot_ab_variants (variant_key, label, weight, is_human, schedule_start_hour, schedule_end_hour, welcome_message) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (
                        key, data.label or key, max(1, data.weight or 1), data.is_human,
                        data.schedule_start_hour, data.schedule_end_hour,
                        (data.welcome_message or "").strip() or None,
                    ),
                )
                new_id = cur.fetchone()[0]
                conn.commit()
        return {"ok": True, "id": new_id}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@bot_config_router.put("/ab-variants/{variant_id}")
async def update_ab_variant(variant_id: int, data: VariantUpdate):
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                if data.label is not None:
                    cur.execute("UPDATE bot_ab_variants SET label = %s WHERE id = %s", (data.label, variant_id))
                if data.is_active is not None:
                    cur.execute("UPDATE bot_ab_variants SET is_active = %s WHERE id = %s", (data.is_active, variant_id))
                if data.weight is not None:
                    cur.execute("UPDATE bot_ab_variants SET weight = %s WHERE id = %s", (max(1, data.weight), variant_id))
                if data.ai_provider is not None:
                    cur.execute("UPDATE bot_ab_variants SET ai_provider = %s WHERE id = %s", (data.ai_provider or None, variant_id))
                if data.ai_model is not None:
                    cur.execute("UPDATE bot_ab_variants SET ai_model = %s WHERE id = %s", (data.ai_model or None, variant_id))
                if data.disabled_triggers is not None:
                    cleaned = [k.strip() for k in data.disabled_triggers if k and k.strip()]
                    cur.execute("UPDATE bot_ab_variants SET disabled_triggers = %s WHERE id = %s", (cleaned or None, variant_id))
                if data.system_prompt is not None:
                    cur.execute("UPDATE bot_ab_variants SET system_prompt = %s WHERE id = %s", (data.system_prompt.strip() or None, variant_id))
                if data.show_welcome_menu is not None:
                    cur.execute("UPDATE bot_ab_variants SET show_welcome_menu = %s WHERE id = %s", (data.show_welcome_menu, variant_id))
                if data.is_human is not None:
                    cur.execute("UPDATE bot_ab_variants SET is_human = %s WHERE id = %s", (data.is_human, variant_id))
                if data.agentic_tools is not None:
                    cur.execute("UPDATE bot_ab_variants SET agentic_tools = %s WHERE id = %s", (data.agentic_tools, variant_id))
                if data.clear_schedule:
                    cur.execute(
                        "UPDATE bot_ab_variants SET schedule_start_hour = NULL, schedule_end_hour = NULL WHERE id = %s",
                        (variant_id,),
                    )
                elif data.schedule_start_hour is not None and data.schedule_end_hour is not None:
                    cur.execute(
                        "UPDATE bot_ab_variants SET schedule_start_hour = %s, schedule_end_hour = %s WHERE id = %s",
                        (data.schedule_start_hour, data.schedule_end_hour, variant_id),
                    )
                if data.welcome_message is not None:
                    cur.execute(
                        "UPDATE bot_ab_variants SET welcome_message = %s WHERE id = %s",
                        (data.welcome_message.strip() or None, variant_id),
                    )
                conn.commit()
        from app.bot.variant_overrides import invalidate_cache
        invalidate_cache()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.delete("/ab-variants/{variant_id}")
async def delete_ab_variant(variant_id: int):
    """Deleting a variant cascades to its overrides. Leads already assigned
    to it simply stop getting overrides and fall back to the normal text —
    they are not reassigned."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM bot_ab_variants WHERE id = %s", (variant_id,))
                conn.commit()
        from app.bot.variant_overrides import invalidate_cache
        invalidate_cache()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.get("/ab-overrides-compare")
async def compare_ab_overrides():
    """Side-by-side view: for every message_key that at least one variant
    overrides, show what each variant actually sends — including the ones
    that DON'T override it (falls back to the live default text via the
    same get_text/get_bot_response lookup the bot itself uses), so you can
    read exactly what's different between variants without hopping between
    each one's collapsed section."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT variant_key, label FROM bot_ab_variants ORDER BY created_at")
                variants = cur.fetchall()
                cur.execute("SELECT variant_key, message_key, content_es FROM bot_message_overrides")
                overrides = cur.fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    override_map: dict[str, dict[str, str]] = {}
    for variant_key, message_key, content_es in overrides:
        override_map.setdefault(message_key, {})[variant_key] = content_es

    from app.bot.translations import get_text as _get_text

    rows = []
    for message_key in sorted(override_map.keys()):
        per_variant = []
        for variant_key, label in variants:
            text = override_map[message_key].get(variant_key)
            is_override = text is not None
            if not is_override:
                # Same fallback the bot itself would use for this key —
                # get_bot_response() first (DB-driven), then get_text() —
                # mirrored here without threading a fake "current variant"
                # context, since we want the TRUE unmodified default.
                text = get_bot_response(message_key, "es") or _get_text(message_key, "es")
            per_variant.append({"variant_key": variant_key, "label": label, "content_es": text, "is_override": is_override})
        rows.append({"message_key": message_key, "variants": per_variant})

    return {"rows": rows, "variant_count": len(variants)}


@bot_config_router.get("/ab-overrides")
async def list_ab_overrides(variant_key: str):
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, message_key, content_es, updated_at
                       FROM bot_message_overrides WHERE variant_key = %s
                       ORDER BY message_key""",
                    (variant_key,),
                )
                rows = cur.fetchall()
        return {"overrides": [
            {"id": r[0], "message_key": r[1], "content_es": r[2], "updated_at": r[3].isoformat() if r[3] else None}
            for r in rows
        ]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.put("/ab-overrides")
async def upsert_ab_override(data: OverrideUpsert):
    if not data.content_es.strip():
        raise HTTPException(status_code=400, detail="content_es requerido")
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO bot_message_overrides (variant_key, message_key, content_es)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (variant_key, message_key)
                       DO UPDATE SET content_es = EXCLUDED.content_es, updated_at = NOW()""",
                    (data.variant_key, data.message_key, data.content_es),
                )
                conn.commit()
        from app.bot.variant_overrides import invalidate_cache
        invalidate_cache()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@bot_config_router.delete("/ab-overrides/{override_id}")
async def delete_ab_override(override_id: int):
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM bot_message_overrides WHERE id = %s", (override_id,))
                conn.commit()
        from app.bot.variant_overrides import invalidate_cache
        invalidate_cache()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.get("/ab-results")
async def get_ab_results():
    """Per-variant conversion results: how many leads assigned to each
    variant actually went on to book, and how many of those bookings got
    confirmed. Matching is done in Python (not SQL) because phone numbers
    are stored inconsistently between whatsapp_leads.phone_number (almost
    always digits-only) and all_appointments.telefono (a mix of "+56..."
    and bare digits) — normalize both sides to digits-only before comparing."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT phone_number, bot_variant FROM whatsapp_leads WHERE bot_variant IS NOT NULL")
                leads = cur.fetchall()
                cur.execute("SELECT telefono, status FROM all_appointments WHERE telefono IS NOT NULL AND telefono != ''")
                bookings = cur.fetchall()
                cur.execute("SELECT variant_key, label, is_active FROM bot_ab_variants ORDER BY created_at")
                variants_meta = cur.fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    def norm(phone: str) -> str:
        return (phone or "").lstrip("+").strip()

    bookings_by_phone: dict[str, list] = {}
    for telefono, status in bookings:
        key = norm(telefono)
        if key:
            bookings_by_phone.setdefault(key, []).append(status)

    stats: dict[str, dict] = {}
    for phone, variant in leads:
        s = stats.setdefault(variant, {
            "leads": 0, "converted_leads": 0, "confirmed_leads": 0,
            "total_bookings": 0, "confirmed_bookings": 0,
        })
        s["leads"] += 1
        matched = bookings_by_phone.get(norm(phone), [])
        if matched:
            s["converted_leads"] += 1
            s["total_bookings"] += len(matched)
            confirmed_count = sum(1 for st in matched if st == "confirmed")
            s["confirmed_bookings"] += confirmed_count
            if confirmed_count > 0:
                s["confirmed_leads"] += 1

    empty = {"leads": 0, "converted_leads": 0, "confirmed_leads": 0, "total_bookings": 0, "confirmed_bookings": 0}
    results = []
    for variant_key, label, is_active in variants_meta:
        s = stats.get(variant_key, empty)
        leads_n = s["leads"]
        results.append({
            "variant_key": variant_key,
            "label": label,
            "is_active": is_active,
            "leads": leads_n,
            "converted_leads": s["converted_leads"],
            "confirmed_leads": s["confirmed_leads"],
            "total_bookings": s["total_bookings"],
            "confirmed_bookings": s["confirmed_bookings"],
            "conversion_rate": round(s["converted_leads"] / leads_n * 100, 1) if leads_n else 0.0,
            "confirmed_rate": round(s["confirmed_leads"] / leads_n * 100, 1) if leads_n else 0.0,
        })
    return {"results": results}


# ── Keywords ──────────────────────────────────────────────────────────────────

@bot_config_router.get("/keywords")
async def get_keywords():
    """Return all bot keywords from DB."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, keyword, response_key, created_at
                    FROM bot_keywords ORDER BY response_key, keyword
                """)
                rows = cur.fetchall()
        return {"keywords": [
            {
                "id": r[0],
                "keyword": r[1],
                "response_key": r[2],
                "created_at": r[3].isoformat() if r[3] else None,
            }
            for r in rows
        ]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.post("/keywords")
async def add_keyword(data: KeywordCreate):
    """Add a new keyword mapping."""
    kw = data.keyword.strip().lower()
    if not kw:
        raise HTTPException(status_code=400, detail="Keyword cannot be empty")
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO bot_keywords (keyword, response_key)
                    VALUES (%s, %s)
                    ON CONFLICT (keyword) DO UPDATE SET response_key = EXCLUDED.response_key
                """, (kw, data.response_key))
                conn.commit()
        return {"status": "ok", "keyword": kw}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@bot_config_router.delete("/keywords/{kw_id}")
async def delete_keyword(kw_id: int):
    """Delete a keyword by ID."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM bot_keywords WHERE id = %s", (kw_id,))
                conn.commit()
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Seed defaults (called on startup) ────────────────────────────────────────

_DEFAULT_RESPONSES = {
    "bienvenida": {
        "label": "Saludo de bienvenida (opción 0)",
        "menu_option": 0,
        "button_label": "👋 Tomás",
        "content_es": "¡Hola {name}! 👋\nSoy Capitán HotBoat 🚤\n¿En qué puedo ayudarte hoy?",
    },
    "menu_header": {
        "label": "Encabezado del menú de bienvenida",
        "content_es": "🥬 ¡Ahoy, grumete! ⚓\n\nSoy *Popeye el Marino*, cabo segundo del *HotBoat Chile* 🚤🔥\n\nPuedes preguntarme por:",
        "content_en": "🥬 Ahoy, sailor! ⚓\n\nI'm *Popeye the Sailor*, second mate of *HotBoat Chile* 🚤🔥\n\nYou can ask me about:",
        "content_pt": "🥬 Ahoy, marujo! ⚓\n\nEu sou *Popeye o Marinheiro*, segundo imediato do *HotBoat Chile* 🚤🔥\n\nVocê pode me perguntar sobre:",
    },
    "menu_footer": {
        "label": "Pie del menú de bienvenida",
        "content_es": "Si prefieres hablar con el *Capitán Tomás*, escribe *\"Llamar a Tomás\"*, *\"Ayuda\"*, o simplemente *7️⃣* 👨‍✈️🌿\n\n¿Listo para zarpar, grumete? ⛵\n\n*¿Qué número eliges?*",
        "content_en": "If you'd rather talk to *Captain Tomás*, write *\"Call Tomás\"*, *\"Help\"*, or simply *7️⃣* 👨‍✈️🌿\n\nReady to set sail, sailor? ⛵\n\n*Which number do you choose?*",
        "content_pt": "Se preferir falar com o *Capitão Tomás*, escreva *\"Ligar para Tomás\"*, *\"Ajuda\"*, ou simplesmente *7️⃣* 👨‍✈️🌿\n\nPronto para zarpar, marujo? ⛵\n\n*Qual número você escolhe?*",
    },
    "main_menu": {
        "label": "Mensaje de bienvenida (menú completo — referencia)",
        "content_es": (
            "🥬 ¡Ahoy, grumete! ⚓\n\n"
            "Soy *Popeye el Marino*, cabo segundo del *HotBoat Chile* 🚤🔥\n\n"
            "Puedes preguntarme por:\n\n"
            "1️⃣ *Disponibilidad y horarios HotBoat*\n\n"
            "2️⃣ *Precios por persona HotBoat*\n\n"
            "3️⃣ *Características Experiencia HotBoat*\n\n"
            "4️⃣ *Extras HotBoat (toallas, videos, tablas, etc.)*\n\n"
            "5️⃣ *Ubicación y Reseñas HotBoat*\n\n"
            "6️⃣ *Alojamientos Pucón (Domos · Cabañas · Hostal)*\n\n"
            "Si prefieres hablar con el *Capitán Tomás*, escribe *\"Llamar a Tomás\"*, *\"Ayuda\"*, o simplemente *7️⃣* 👨‍✈️🌿\n\n"
            "¿Listo para zarpar, grumete? ⛵\n\n"
            "*¿Qué número eliges?*"
        ),
        "content_en": (
            "🥬 Ahoy, sailor! ⚓\n\n"
            "I'm *Popeye the Sailor*, second mate of *HotBoat Chile* 🚤🔥\n\n"
            "You can ask me about:\n\n"
            "1️⃣ *HotBoat Availability and schedules*\n\n"
            "2️⃣ *HotBoat Prices per person*\n\n"
            "3️⃣ *HotBoat Experience Features*\n\n"
            "4️⃣ *HotBoat Extras (towels, videos, boards, etc.)*\n\n"
            "5️⃣ *HotBoat Location and reviews*\n\n"
            "6️⃣ *Pucón Accommodations (Domes · Cabins · Hostel)*\n\n"
            "If you'd rather talk to *Captain Tomás*, write *\"Call Tomás\"*, *\"Help\"*, or simply *7️⃣* 👨‍✈️🌿\n\n"
            "Ready to set sail, sailor? ⛵\n\n"
            "*Which number do you choose?*"
        ),
        "content_pt": (
            "🥬 Ahoy, marujo! ⚓\n\n"
            "Eu sou *Popeye o Marinheiro*, segundo imediato do *HotBoat Chile* 🚤🔥\n\n"
            "Você pode me perguntar sobre:\n\n"
            "1️⃣ *Disponibilidade e horários HotBoat*\n\n"
            "2️⃣ *Preços por pessoa HotBoat*\n\n"
            "3️⃣ *Características Experiência HotBoat*\n\n"
            "4️⃣ *Extras HotBoat (toalhas, vídeos, tábuas, etc.)*\n\n"
            "5️⃣ *Localização e avaliações HotBoat*\n\n"
            "6️⃣ *Hospedagens Pucón (Domos · Cabanas · Hostel)*\n\n"
            "Se preferir falar com o *Capitão Tomás*, escreva *\"Ligar para Tomás\"*, *\"Ajuda\"*, ou simplesmente *7️⃣* 👨‍✈️🌿\n\n"
            "Pronto para zarpar, marujo? ⛵\n\n"
            "*Qual número você escolhe?*"
        ),
    },
    "reservar": {
        "label": "Disponibilidad y horarios (opción 1)",
        "menu_option": 1,
        "button_label": "📅 Reservar",
        "show_in_menu": True,
        "menu_description": "Disponibilidad y horarios HotBoat",
        "menu_description_en": "HotBoat Availability and Schedules",
        "menu_description_pt": "Disponibilidade e horários HotBoat",
        "content_es": (
            "📅 *¿Para qué fecha te gustaría reservar?*\n\n"
            "Escríbeme la fecha, por ejemplo:\n"
            "• \"15 de enero\"\n"
            "• \"martes 23\"\n"
            "• \"próximo sábado\"\n\n"
            "¿Qué fecha prefieres, grumete? ⚓\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 *Tip:* Escribe *\"menú\"* si quieres volver al menú principal"
        ),
        "content_en": (
            "📅 *What date would you like to book?*\n\n"
            "Write me the date, for example:\n"
            "• \"January 15\"\n"
            "• \"Tuesday 23rd\"\n"
            "• \"next Saturday\"\n\n"
            "What date do you prefer, sailor? ⚓\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 *Tip:* Write *\"menu\"* if you want to go back to the main menu"
        ),
        "content_pt": (
            "📅 *Para qual data você gostaria de reservar?*\n\n"
            "Escreva-me a data, por exemplo:\n"
            "• \"15 de janeiro\"\n"
            "• \"terça-feira 23\"\n"
            "• \"próximo sábado\"\n\n"
            "Que data você prefere, marujo? ⚓\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 *Dica:* Escreva *\"menu\"* se quiser voltar ao menu principal"
        ),
    },
    "precio": {
        "label": "Precios por persona (opción 2)",
        "menu_option": 2,
        "button_label": "💰 Precio",
        "show_in_menu": True,
        "menu_description": "Precios por persona HotBoat",
        "menu_description_en": "HotBoat Prices per Person",
        "menu_description_pt": "Preços por pessoa HotBoat",
        "content_es": (
            "💰 *Precios HotBoat:*\n\n"
            "👥 *2 personas*\n• $76.990 x persona\n• Total: *$153.980*\n\n"
            "👥 *3 personas*\n• $59.990 x persona\n• Total: *$179.970*\n\n"
            "👥 *4 personas*\n• $48.990 x persona\n• Total: *$195.960*\n\n"
            "👥 *5 personas*\n• $42.990 x persona\n• Total: *$214.950*\n\n"
            "👥 *6 personas*\n• $36.990 x persona\n• Total: *$221.940*\n\n"
            "👥 *7 personas*\n• $33.990 x persona\n• Total: *$237.930*\n\n"
            "_*niños pagan desde los 6 años_\n\n"
            "Aquí puedes reservar tu horario directo 👇\nhttps://whatsapp.hotboat.cl/booking"
        ),
        "content_en": (
            "💰 *HotBoat Prices:*\n\n"
            "👥 *2 people*\n• $76,990 per person\n• Total: *$153,980 CLP*\n\n"
            "👥 *3 people*\n• $59,990 per person\n• Total: *$179,970 CLP*\n\n"
            "👥 *4 people*\n• $48,990 per person\n• Total: *$195,960 CLP*\n\n"
            "👥 *5 people*\n• $42,990 per person\n• Total: *$214,950 CLP*\n\n"
            "👥 *6 people*\n• $36,990 per person\n• Total: *$221,940 CLP*\n\n"
            "👥 *7 people*\n• $33,990 per person\n• Total: *$237,930 CLP*\n\n"
            "_*children pay from 6 years old_\n\n"
            "Book your time slot here 👇\nhttps://whatsapp.hotboat.cl/booking"
        ),
        "content_pt": (
            "💰 *Preços HotBoat:*\n\n"
            "👥 *2 pessoas*\n• $76.990 por pessoa\n• Total: *$153.980 CLP*\n\n"
            "👥 *3 pessoas*\n• $59.990 por pessoa\n• Total: *$179.970 CLP*\n\n"
            "👥 *4 pessoas*\n• $48.990 por pessoa\n• Total: *$195.960 CLP*\n\n"
            "👥 *5 pessoas*\n• $42.990 por pessoa\n• Total: *$214.950 CLP*\n\n"
            "👥 *6 pessoas*\n• $36.990 por pessoa\n• Total: *$221.940 CLP*\n\n"
            "👥 *7 pessoas*\n• $33.990 por pessoa\n• Total: *$237.930 CLP*\n\n"
            "_*crianças pagam a partir dos 6 anos_\n\n"
            "Reserve seu horário aqui 👇\nhttps://whatsapp.hotboat.cl/booking"
        ),
    },
    "caracteristicas": {
        "label": "Características del HotBoat (opción 3)",
        "menu_option": 3,
        "button_label": "🚤 HotBoat",
        "show_in_menu": True,
        "menu_description": "Características Experiencia HotBoat",
        "menu_description_en": "HotBoat Experience Features",
        "menu_description_pt": "Características Experiência HotBoat",
        "content_es": (
            "Estas son las características de la experiencia HotBoat 🚤🔥:\n\n"
            "⚡ Motor eléctrico (silencioso y sustentable)\n"
            "⏱️ Duración: 2 horas\n"
            "🔥 Tú eliges la temperatura del agua (antes y durante el paseo)\n"
            "🛥️ Fácil de navegar → ¡puedes manejarlo tú mismo!\n"
            "🎶 Escucha tu propia música con parlante bluetooth + bolsas impermeables\n"
            "🎥 Video cinematográfico de tu aventura disponible\n"
            "🍹 ¡Disfruta bebestibles a bordo del HotBoat! Se mantendrán fríos en el cooler.\n"
            "🧺 Opción de tablas de picoteo a bordo\n"
            "🧼 Se limpia y se cambia el agua antes de cada uso, siempre impecable\n\n"
            "¿Te gustaría reservar tu experiencia?"
        ),
        "content_en": (
            "Here are the features of the HotBoat experience 🚤🔥:\n\n"
            "⚡ Electric motor (silent and sustainable)\n"
            "⏱️ Duration: 2 hours\n"
            "🔥 You choose the water temperature (before and during the ride)\n"
            "🛥️ Easy to navigate → you can drive it yourself!\n"
            "🎶 Listen to your own music with bluetooth speaker + waterproof bags\n"
            "🎥 Cinematic video of your adventure available\n"
            "🍹 Enjoy drinks on board the HotBoat! They'll stay cold in the cooler.\n"
            "🧺 Charcuterie board option on board\n"
            "🧼 Cleaned and the water is changed before each use, always immaculate\n\n"
            "Would you like to book your experience?"
        ),
        "content_pt": (
            "Estas são as características da experiência HotBoat 🚤🔥:\n\n"
            "⚡ Motor elétrico (silencioso e sustentável)\n"
            "⏱️ Duração: 2 horas\n"
            "🔥 Você escolhe a temperatura da água (antes e durante o passeio)\n"
            "🛥️ Fácil de navegar → você pode dirigir você mesmo!\n"
            "🎶 Ouça sua própria música com alto-falante bluetooth + bolsas impermeáveis\n"
            "🎥 Vídeo cinematográfico da sua aventura disponível\n"
            "🍹 Desfrute de bebidas a bordo do HotBoat! Ficarão geladas no cooler.\n"
            "🧺 Opção de tábua de frios a bordo\n"
            "🧼 Limpo e a água é trocada antes de cada uso, sempre impecável\n\n"
            "Gostaria de reservar sua experiência?"
        ),
    },
    "extras": {
        "label": "Extras y promociones (opción 4)",
        "menu_option": 4,
        "button_label": "🎁 Extras",
        "show_in_menu": True,
        "menu_description": "Extras HotBoat (toallas, videos, tablas, etc.)",
        "menu_description_en": "HotBoat Extras (towels, videos, boards, etc.)",
        "menu_description_pt": "Extras HotBoat (toalhas, vídeos, pranchas, etc.)",
        "content_es": (
            "✨ *Extras HotBoat:*\n\n"
            "¿Quieres agregar algo especial a tu HotBoat?\n\n"
            "🍇 *Tablas de Picoteo*\n"
            "1️⃣ Tabla grande (4 personas) - $25.000\n"
            "2️⃣ Tabla de Picoteo - $25.000\n\n"
            "🥤 *Bebidas y Jugos* (sin alcohol)\n"
            "3️⃣ Jugo natural 1L (piña o naranja) - $10.000\n"
            "4️⃣ Lata bebida (Coca-Cola o Fanta) - $2.900\n"
            "5️⃣ Agua mineral 1,5 L - $2.500\n"
            "6️⃣ Helado individual (Cookies & Cream 🍪 o Frambuesa 🍫) - $3.500\n\n"
            "🌹 *Modo Romántico*\n"
            "7️⃣ Pétalos de rosas y decoración especial - $25.000\n\n"
            "🌙 *Decoración Nocturna Extra*\n"
            "8️⃣ Velas LED decorativas - $10.000\n"
            "9️⃣ Letras luminosas \"Te Amo\" / \"Love\" - $15.000\n"
            "🔟 Pack completo (velas + letras) - $20.000\n\n"
            "✨🎥 *Video personalizado*\n"
            "1️⃣1️⃣ Video 15s - $30.000\n"
            "1️⃣2️⃣ Video 60s - $40.000\n\n"
            "🚐 *Transporte*\n"
            "1️⃣3️⃣ Ida y vuelta desde Pucón - $50.000\n\n"
            "🧻 *Toallas*\n"
            "1️⃣4️⃣ Toalla normal - $9.000\n"
            "1️⃣5️⃣ Toalla poncho - $10.000\n\n"
            "🩴 *Otros*\n"
            "1️⃣6️⃣ Chalas de ducha - $10.000\n"
            "1️⃣7️⃣ Reserva FLEX (+10% - cancela/reprograma cuando quieras)\n\n"
            "📝 *Escribe el número del extra que deseas agregar* 🚤"
        ),
        "content_en": (
            "✨ *HotBoat Extras:*\n\n"
            "Want to add something special to your HotBoat?\n\n"
            "🍇 *Charcuterie Boards*\n"
            "1️⃣ Large board (4 people) - $25,000 CLP\n"
            "2️⃣ Charcuterie board - $25,000 CLP\n\n"
            "🥤 *Drinks and Juices* (non-alcoholic)\n"
            "3️⃣ Natural juice 1L (pineapple or orange) - $10,000 CLP\n"
            "4️⃣ Canned drink (Coca-Cola or Fanta) - $2,900 CLP\n"
            "5️⃣ Mineral water 1.5 L - $2,500 CLP\n"
            "6️⃣ Individual ice cream (Cookies & Cream 🍪 or Raspberry 🍫) - $3,500 CLP\n\n"
            "🌹 *Romantic Mode*\n"
            "7️⃣ Rose petals and special decoration - $25,000 CLP\n\n"
            "🌙 *Extra Night Decoration*\n"
            "8️⃣ Decorative LED candles - $10,000 CLP\n"
            "9️⃣ Illuminated letters \"Te Amo\" / \"Love\" - $15,000 CLP\n"
            "🔟 Complete pack (candles + letters) - $20,000 CLP\n\n"
            "✨🎥 *Personalized video*\n"
            "1️⃣1️⃣ 15s video - $30,000 CLP\n"
            "1️⃣2️⃣ 60s video - $40,000 CLP\n\n"
            "🚐 *Transportation*\n"
            "1️⃣3️⃣ Round trip from Pucón - $50,000 CLP\n\n"
            "🧻 *Towels*\n"
            "1️⃣4️⃣ Regular towel - $9,000 CLP\n"
            "1️⃣5️⃣ Poncho towel - $10,000 CLP\n\n"
            "🩴 *Other*\n"
            "1️⃣6️⃣ Shower flip-flops - $10,000 CLP\n"
            "1️⃣7️⃣ FLEX Reservation (+10% - cancel/reschedule anytime)\n\n"
            "📝 *Type the number of the extra you want to add* 🚤"
        ),
        "content_pt": (
            "✨ *Extras HotBoat:*\n\n"
            "Quer adicionar algo especial ao seu HotBoat?\n\n"
            "🍇 *Tábuas de Frios*\n"
            "1️⃣ Tábua grande (4 pessoas) - $25.000 CLP\n"
            "2️⃣ Tábua de frios - $25.000 CLP\n\n"
            "🥤 *Bebidas e Sucos* (sem álcool)\n"
            "3️⃣ Suco natural 1L (abacaxi ou laranja) - $10.000 CLP\n"
            "4️⃣ Lata de bebida (Coca-Cola ou Fanta) - $2.900 CLP\n"
            "5️⃣ Água mineral 1,5 L - $2.500 CLP\n"
            "6️⃣ Sorvete individual (Cookies & Cream 🍪 ou Framboesa 🍫) - $3.500 CLP\n\n"
            "🌹 *Modo Romântico*\n"
            "7️⃣ Pétalas de rosas e decoração especial - $25.000 CLP\n\n"
            "🌙 *Decoração Noturna Extra*\n"
            "8️⃣ Velas LED decorativas - $10.000 CLP\n"
            "9️⃣ Letras iluminadas \"Te Amo\" / \"Love\" - $15.000 CLP\n"
            "🔟 Pacote completo (velas + letras) - $20.000 CLP\n\n"
            "✨🎥 *Vídeo personalizado*\n"
            "1️⃣1️⃣ Vídeo 15s - $30.000 CLP\n"
            "1️⃣2️⃣ Vídeo 60s - $40.000 CLP\n\n"
            "🚐 *Transporte*\n"
            "1️⃣3️⃣ Ida e volta desde Pucón - $50.000 CLP\n\n"
            "🧻 *Toalhas*\n"
            "1️⃣4️⃣ Toalha normal - $9.000 CLP\n"
            "1️⃣5️⃣ Toalha poncho - $10.000 CLP\n\n"
            "🩴 *Outros*\n"
            "1️⃣6️⃣ Chinelos de banho - $10.000 CLP\n"
            "1️⃣7️⃣ Reserva FLEX (+10% - cancele/reagende quando quiser)\n\n"
            "📝 *Digite o número do extra que deseja adicionar* 🚤"
        ),
    },
    "ubicación": {
        "label": "Ubicación y cómo llegar (opción 5)",
        "menu_option": 5,
        "button_label": "📍 Ubicación",
        "show_in_menu": True,
        "menu_description": "Ubicación y Reseñas HotBoat",
        "menu_description_en": "HotBoat Location and Reviews",
        "menu_description_pt": "Localização e Avaliações HotBoat",
        "content_es": (
            "📍 *Ubicación HotBoat:*\n\n"
            "📍 Estamos entre Pucón y Curarrehue, en pleno corazón de La Araucanía 🌿\n\n"
            "🗺️ Mira fotos, ubicación y más de 100 reseñas ⭐⭐⭐⭐⭐ de nuestros navegantes que vivieron la experiencia HotBoat!\n"
            "https://maps.app.goo.gl/jVYVHRzekkmFRjEH7\n\n"
            "🚗 Fácil acceso 100% pavimentado desde:\n"
            "• Pucón: 25 min\n• Villarrica centro: 50 min\n• Temuco: 2 horas\n\n"
            "¿Te gustaría reservar tu experiencia?"
        ),
        "content_en": (
            "📍 *HotBoat Location:*\n\n"
            "📍 We're between Pucón and Curarrehue, in the heart of La Araucanía 🌿\n\n"
            "🗺️ Check out photos, location and over 100 ⭐⭐⭐⭐⭐ reviews from our sailors who lived the HotBoat experience!\n"
            "https://maps.app.goo.gl/jVYVHRzekkmFRjEH7\n\n"
            "🚗 Easy access, 100% paved from:\n"
            "• Pucón: 25 min\n• Villarrica downtown: 50 min\n• Temuco: 2 hours\n\n"
            "Would you like to book your experience?"
        ),
        "content_pt": (
            "📍 *Localização HotBoat:*\n\n"
            "📍 Estamos entre Pucón e Curarrehue, no coração de La Araucanía 🌿\n\n"
            "🗺️ Veja fotos, localização e mais de 100 avaliações ⭐⭐⭐⭐⭐ dos nossos marinheiros que viveram a experiência HotBoat!\n"
            "https://maps.app.goo.gl/jVYVHRzekkmFRjEH7\n\n"
            "🚗 Acesso fácil, 100% pavimentado desde:\n"
            "• Pucón: 25 min\n• Villarrica centro: 50 min\n• Temuco: 2 horas\n\n"
            "Gostaria de reservar sua experiência?"
        ),
    },
    "packs": {
        "label": "Packs Completos (opción 8)",
        "menu_option": 8,
        "button_label": "📦 Packs",
    },
    "alojamientos": {
        "label": "Solo Alojamientos (opción 9)",
        "menu_option": 9,
        "button_label": "🏠 Alojam.",
        "show_in_menu": True,
        "menu_description": "Alojamientos Pucón (Domos · Cabañas · Hostal)",
        "menu_description_en": "Pucón Accommodations (Domes · Cabins · Hostel)",
        "menu_description_pt": "Acomodações Pucón (Domos · Cabanas · Hostel)",
    },
    "bebestibles": {
        "label": "Bebestibles / bebidas (opción 🍷)",
        "menu_option": 10,
        "button_label": "🍷 Bebidas",
        "content_es": (
            "🍷 *Opciones para celebrar* (solo adultos)\n\n"
            "$6.000 → Cerveza artesanal 330ml\n"
            "$6.000 → Cerveza Corona 330ml\n"
            "$15.000 → Vino tinto o blanco (botella)\n"
            "$26.000 → Champagne\n"
            "$20.000 → Pack 4 cervezas artesanales"
        ),
    },
    "comida": {
        "label": "Política de comida (opción 🍽️)",
        "menu_option": 11,
        "button_label": "🍽️ Comida",
        "content_es": "Pueden traer lo que quieran para comer o tomar 🍕🥗\n---\no pueden pedir aquí 🙂",
    },
    "lluvia": {
        "label": "Respuesta sobre lluvia (opción 🌧️)",
        "menu_option": 12,
        "button_label": "🌧️ Lluvia",
        "content_es": "Con lluvia la experiencia es aún mejor ☔🔥\n---\n¡El HotBoat es una tina de agua caliente! La lluvia se siente increíble desde adentro 🌧️🛁\n---\nTe pasamos sombreros para que no te llegue el agua en la cara todo el tiempo 🎩😄",
    },
    "niños": {
        "label": "Info sobre niños (opción 👶)",
        "menu_option": 13,
        "button_label": "👶 Niños",
        "content_es": "Sí!, los niños lo pasan increíble 🎉\n---\nPagan desde los 6 años, a los menores no los consideres en el número de personas de la reserva 👍",
    },
    "clima": {
        "label": "Temporada / mejor época",
        "content_es": (
            "🌤️ *Mejor época:*\n\n"
            "Operamos principalmente en temporada alta:\n"
            "• Diciembre - Marzo (verano)\n"
            "• Octubre - Noviembre (primavera)\n\n"
            "El lago Villarrica es hermoso todo el año, pero el mejor clima es en verano.\n\n"
            "❄️ En invierno: consultar disponibilidad\n\n"
            "¿Para qué fecha te interesa?"
        ),
        "content_en": (
            "🌤️ *Best season:*\n\n"
            "We operate mainly in high season:\n"
            "• December - March (summer)\n"
            "• October - November (spring)\n\n"
            "Lake Villarrica is beautiful year-round, but the best weather is in summer.\n\n"
            "❄️ In winter: check availability\n\n"
            "What date are you interested in?"
        ),
        "content_pt": (
            "🌤️ *Melhor época:*\n\n"
            "Operamos principalmente na alta temporada:\n"
            "• Dezembro - Março (verão)\n"
            "• Outubro - Novembro (primavera)\n\n"
            "O lago Villarrica é lindo o ano todo, mas o melhor clima é no verão.\n\n"
            "❄️ No inverno: consultar disponibilidade\n\n"
            "Para qual data você está interessado?"
        ),
    },
    "cancelar": {
        "label": "Política de cancelación",
        "content_es": (
            "🔄 *Política de cancelación:*\n\n"
            "• Cancelación gratuita hasta 48h antes\n"
            "• Entre 24-48h: 50% de reembolso\n"
            "• Menos de 24h: No reembolsable\n\n"
            "⛈️ Mal clima: Reprogramamos sin costo\n\n"
            "💳 Política de pago: Se requiere anticipo del 30% para reservar\n\n"
            "¿Necesitas más información?"
        ),
        "content_en": (
            "🔄 *Cancellation policy:*\n\n"
            "• Free cancellation up to 48h before\n"
            "• Between 24-48h: 50% refund\n"
            "• Less than 24h: Non-refundable\n\n"
            "⛈️ Bad weather: We reschedule at no cost\n\n"
            "💳 Payment policy: 30% deposit required to book\n\n"
            "Need more information?"
        ),
        "content_pt": (
            "🔄 *Política de cancelamento:*\n\n"
            "• Cancelamento gratuito até 48h antes\n"
            "• Entre 24-48h: 50% de reembolso\n"
            "• Menos de 24h: Não reembolsável\n\n"
            "⛈️ Mau tempo: Reagendamos sem custo\n\n"
            "💳 Política de pagamento: É necessário 30% de antecipação para reservar\n\n"
            "Precisa de mais informações?"
        ),
    },
    "traer": {
        "label": "Qué traer al paseo",
        "content_es": (
            "🎒 *¿Qué traer?*\n\n"
            "📋 Recomendamos:\n"
            "• Protector solar ☀️\n"
            "• Lentes de sol 🕶️\n"
            "• Ropa cómoda\n"
            "• Chaqueta (puede hacer viento)\n"
            "• Cámara para fotos 📸\n"
            "• Ganas de pasarlo bien 🎉\n\n"
            "✅ Nosotros proporcionamos:\n"
            "• Chalecos salvavidas\n"
            "• Equipo de seguridad\n\n"
            "¿Lista para la aventura?"
        ),
        "content_en": (
            "🎒 *What to bring?*\n\n"
            "📋 We recommend:\n"
            "• Sunscreen ☀️\n"
            "• Sunglasses 🕶️\n"
            "• Comfortable clothes\n"
            "• Jacket (it can be windy)\n"
            "• Camera for photos 📸\n"
            "• Ready to have fun 🎉\n\n"
            "✅ We provide:\n"
            "• Life jackets\n"
            "• Safety equipment\n\n"
            "Ready for the adventure?"
        ),
        "content_pt": (
            "🎒 *O que trazer?*\n\n"
            "📋 Recomendamos:\n"
            "• Protetor solar ☀️\n"
            "• Óculos de sol 🕶️\n"
            "• Roupa confortável\n"
            "• Jaqueta (pode ventar)\n"
            "• Câmera para fotos 📸\n"
            "• Vontade de se divertir 🎉\n\n"
            "✅ Nós fornecemos:\n"
            "• Coletes salva-vidas\n"
            "• Equipamento de segurança\n\n"
            "Pronto para a aventura?"
        ),
    },
}

_DEFAULT_KEYWORDS = {
    # caracteristicas
    "en que consiste": "caracteristicas",
    "incluye": "caracteristicas",
    "info": "caracteristicas",
    "información": "caracteristicas",
    "dura": "caracteristicas",
    "duración": "caracteristicas",
    "tiempo": "caracteristicas",
    # precio
    "valor": "precio",
    "valores": "precio",
    "cuanto cuesta": "precio",
    "cuánto cuesta": "precio",
    # ubicación
    "donde": "ubicación",
    "dónde": "ubicación",
    "donde estan": "ubicación",
    "donde están": "ubicación",
    # clima
    "temporada": "clima",
    "cuando": "clima",
    "cuándo": "clima",
    # cancelar
    "reembolso": "cancelar",
    "devolver": "cancelar",
    "anular": "cancelar",
}


def seed_defaults():
    """Upsert default responses (never overwrite admin edits) and seed keywords once."""
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                for key, val in _DEFAULT_RESPONSES.items():
                    cur.execute("""
                        INSERT INTO bot_responses
                            (response_key, label, content_es, content_en, content_pt,
                             menu_option, active, button_label, show_in_menu,
                             menu_description, menu_description_en, menu_description_pt)
                        VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s, %s, %s, %s, %s)
                        ON CONFLICT (response_key) DO UPDATE
                        SET label               = EXCLUDED.label,
                            content_es          = COALESCE(bot_responses.content_es, EXCLUDED.content_es),
                            content_en          = COALESCE(bot_responses.content_en, EXCLUDED.content_en),
                            content_pt          = COALESCE(bot_responses.content_pt, EXCLUDED.content_pt),
                            menu_option         = COALESCE(bot_responses.menu_option, EXCLUDED.menu_option),
                            button_label        = COALESCE(bot_responses.button_label, EXCLUDED.button_label),
                            show_in_menu        = COALESCE(bot_responses.show_in_menu, EXCLUDED.show_in_menu),
                            menu_description    = COALESCE(bot_responses.menu_description, EXCLUDED.menu_description),
                            menu_description_en = COALESCE(bot_responses.menu_description_en, EXCLUDED.menu_description_en),
                            menu_description_pt = COALESCE(bot_responses.menu_description_pt, EXCLUDED.menu_description_pt)
                    """, (
                        key,
                        val.get("label", key),
                        val.get("content_es"),
                        val.get("content_en"),
                        val.get("content_pt"),
                        val.get("menu_option"),
                        val.get("button_label"),
                        val.get("show_in_menu", False),
                        val.get("menu_description"),
                        val.get("menu_description_en"),
                        val.get("menu_description_pt"),
                    ))

                # Fix rows that still have menu_description=NULL (never customized):
                # fill in show_in_menu and menu_description from seed defaults.
                for key, val in _DEFAULT_RESPONSES.items():
                    if val.get("show_in_menu") and val.get("menu_description"):
                        cur.execute("""
                            UPDATE bot_responses
                            SET show_in_menu = TRUE, menu_description = %s
                            WHERE response_key = %s AND menu_description IS NULL
                        """, (val["menu_description"], key))

                cur.execute("SELECT COUNT(*) FROM bot_keywords")
                if cur.fetchone()[0] == 0:
                    for kw, rk in _DEFAULT_KEYWORDS.items():
                        cur.execute("""
                            INSERT INTO bot_keywords (keyword, response_key)
                            VALUES (%s, %s)
                            ON CONFLICT DO NOTHING
                        """, (kw, rk))

                conn.commit()
        logger.info("✅ bot config defaults seeded")
    except Exception as e:
        logger.warning("bot config seed failed: %s", e)


# ── AI usage tracking ────────────────────────────────────────────────────────
# See app/bot/ai_usage.py — surfaces token/audio-seconds consumption per
# (provider, model, call_type), plus operator-entered daily limits, so the
# admin can watch each provider's free-tier quota instead of finding out it
# ran out when the bot silently falls back to the static menu mid-season.

class AiUsageLimitsUpdate(BaseModel):
    limits: dict


@bot_config_router.get("/ai-usage")
async def get_ai_usage(days: int = 30, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.bot.ai_usage import get_usage_summary, get_usage_limits
    return {
        "ok": True,
        "summary": get_usage_summary(days=days),
        "limits": get_usage_limits(),
    }


@bot_config_router.put("/ai-usage/limits")
async def set_ai_usage_limits(body: AiUsageLimitsUpdate, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.bot.ai_usage import set_usage_limits
    ok = set_usage_limits(body.limits)
    return {"ok": ok}
