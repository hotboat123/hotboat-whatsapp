"""
Conversation manager - handles message flow and context
"""
import asyncio
import json
import logging
import re
import unicodedata
from typing import Dict, Optional, Union, List, Tuple
from datetime import datetime, timedelta

from app.bot.availability import AvailabilityChecker, SPANISH_MONTHS, CHILE_TZ
from app.bot.faq import FAQHandler
from app.bot.accommodations import accommodations_handler, get_accommodations_handler
from app.bot.cart import CartManager, CartItem, is_reservation_too_soon
from app.bot.translations import (
    get_text,
    detect_language_command,
    get_language_code_from_text,
    LANGUAGES
)
from app.config import get_settings
from app.db.leads import get_or_create_lead, get_conversation_history, save_lead_language
from app.email.send_email import send_email
from app.whatsapp.client import WhatsAppClient

logger = logging.getLogger(__name__)

# Distinguishes "caller didn't pass lead_bot_variant" from "caller explicitly
# passed None" (a real lead with no variant assigned) in process_message().
_VARIANT_UNSPECIFIED = object()

# Número del Capitán Tomás para notificaciones
CAPITAN_TOMAS_PHONE = "56974950762"  # Tu número personal

# Mapeo de números a extras
EXTRAS_NUMBER_MAP = {
    "1": "tabla grande",
    "2": "tabla pequeña",
    "3": "jugo natural",
    "4": "lata bebida",
    "5": "agua mineral",
    "6": "helado",  # Needs flavor selection
    "7": "modo romántico",
    "8": "velas",
    "9": "letras",
    "10": "pack completo",
    "11": "video 15",
    "12": "video 60",
    "13": "transporte",
    "14": "toalla normal",
    "15": "toalla poncho",
    "16": "chalas",
    "17": "reserva flex",
}

# Frases que activan el modo de entrega manual (silencian al bot)
MANUAL_HANDOVER_TRIGGERS = [
    "Tomás de HotBoat por Aquí",
    "hola tomas de hotboat por aqui",
]


def ensure_conversation_state_table() -> None:
    """self.conversations (message history, flow flags like awaiting_extra_selection,
    manual_override_active, language, etc.) used to live only in this process's
    memory — fine with one process, broken with multiple replicas, since a
    customer's next message can land on a different one with no memory of the
    conversation so far. This table is the shared backing store for it."""
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS bot_conversation_state (
                        phone_number TEXT PRIMARY KEY,
                        state        JSONB NOT NULL,
                        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
            conn.commit()
    except Exception as e:
        logger.warning(f"bot_conversation_state table setup failed: {e}")


def ensure_csat_responses_table() -> None:
    """Permanent log of 24h check-in survey replies (rating 1-5 for Popeye,
    and/or an escalation to Capitán Tomás or to a tercerized-experiences
    vendor) — see run_csat_survey_scheduler in app/whatsapp/webhook.py for
    what sends the survey, and ConversationManager._handle_csat_survey_reply
    below for what records a row here. Separate from pending_csat_surveys
    (the ephemeral scheduling row, reset on every inbound message) so a
    rating is never lost."""
    from app.db.connection import get_connection
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS csat_responses (
                        id           SERIAL PRIMARY KEY,
                        phone_number TEXT NOT NULL,
                        contact_name TEXT,
                        rating       SMALLINT,
                        escalated    BOOLEAN NOT NULL DEFAULT FALSE,
                        escalated_to TEXT,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("ALTER TABLE csat_responses ADD COLUMN IF NOT EXISTS escalated_to TEXT")
            conn.commit()
    except Exception as e:
        logger.warning(f"csat_responses table setup failed: {e}")


class ConversationManager:
    """Manages conversations with users"""
    
    def __init__(self):
        self.availability_checker = AvailabilityChecker()
        self.faq_handler = FAQHandler()
        self.cart_manager = CartManager()
        self.whatsapp_client = WhatsAppClient()
        self.settings = get_settings()
        notification_emails = getattr(self.settings, "notification_emails", "")
        self.notification_email_recipients = [
            email.strip()
            for email in notification_emails.split(",")
            if email and email.strip()
        ]
        self.email_sender = self.settings.email_from or self.settings.business_email
        # Precompute extra keywords sorted by length to prioritize specific matches
        self.extra_keywords = sorted(self.cart_manager.EXTRAS_CATALOG.keys(), key=len, reverse=True)
        # In-memory conversation storage (use Redis or DB in production)
        self.conversations: Dict[str, dict] = {}
        # Track scheduled summary emails per phone number
        self.conversation_summary_tasks: Dict[str, asyncio.Task] = {}
        # Phones for which this call to process_message() just decided a
        # follow-up nudge should be scheduled. Deliberately NOT part of
        # `conversation["metadata"]` (and so never persisted): webhook.py
        # reads and clears this synchronously, on this same replica, right
        # after process_message() returns. Living in metadata used to cause
        # it to be persisted to bot_conversation_state *before* webhook.py
        # got a chance to pop it, so the next message's fresh reload from DB
        # (see get_conversation()) kept resurrecting "schedule_followup:
        # True" and rescheduling the nudge on every single reply — the
        # customer only avoided it by never going 2 minutes without typing.
        self.pending_followup_requests: set = set()
        # Serializes process_message() calls per phone number — see the
        # process_message() wrapper below for why this exists (a real race
        # found 2026-08-13).
        self._phone_locks: Dict[str, asyncio.Lock] = {}
    
    def _normalize_text(self, text: str) -> str:
        """
        Normalize text by removing accents and lowercasing for comparisons.
        """
        if not text:
            return ""
        normalized = unicodedata.normalize("NFKD", text)
        stripped = "".join(ch for ch in normalized if not unicodedata.combining(ch))
        return stripped.lower().strip()
    
    def is_manual_handover_trigger(self, message: str) -> bool:
        """
        Check if a message activates manual handover (silences the bot).
        """
        normalized_message = self._normalize_text(message)
        return any(normalized_message.startswith(trigger) for trigger in MANUAL_HANDOVER_TRIGGERS)
    
    async def activate_manual_handover(self, phone_number: str, contact_name: Optional[str] = None) -> None:
        """
        Enable manual handover for a conversation so the bot stops replying.
        """
        conversation = await self.get_conversation(phone_number, contact_name or phone_number)
        metadata = conversation.setdefault("metadata", {})
        metadata["manual_override_active"] = True
        metadata["manual_override_set_at"] = datetime.now(CHILE_TZ).isoformat()
        metadata["manual_override_reason"] = "manual_trigger"
        conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
        logger.info(f"Manual handover enabled for {phone_number}")
    
    async def _auto_set_priority_high(self, phone_number: str, reason: str):
        """
        Auto-assign priority 1 (high) to a conversation
        
        Args:
            phone_number: Contact phone number
            reason: Reason for high priority
        """
        try:
            from app.db.leads import update_lead_priority
            success = await update_lead_priority(phone_number, 1)
            if success:
                logger.info(f"🔴 Auto-assigned priority 1 to {phone_number}: {reason}")
            else:
                logger.warning(f"Failed to auto-assign priority to {phone_number}")
        except Exception as e:
            logger.error(f"Error auto-assigning priority: {e}")
    
    async def _check_repeated_ad_message(self, phone_number: str, message_text: str, conversation: dict):
        """
        Check if user has sent the ad message "¡Hola! Quiero más información." more than once
        and auto-assign priority 2 (medium)
        
        Args:
            phone_number: Contact phone number
            message_text: Current message text
            conversation: Conversation context
        """
        try:
            # Normalize message for comparison (remove extra spaces, case insensitive)
            normalized_message = " ".join(message_text.strip().lower().split())
            ad_message_normalized = "¡hola! quiero más información."
            
            if normalized_message == ad_message_normalized:
                # Count how many times this message appears in history
                messages = conversation.get("messages", [])
                ad_message_count = sum(
                    1 for msg in messages 
                    if msg.get("role") == "user" and 
                    " ".join(msg.get("content", "").strip().lower().split()) == ad_message_normalized
                )
                
                # If user has sent this message 2 or more times, set priority 2
                if ad_message_count >= 2:
                    from app.db.leads import update_lead_priority
                    success = await update_lead_priority(phone_number, 2)
                    if success:
                        logger.info(f"🟡 Auto-assigned priority 2 to {phone_number}: mensaje de anuncio repetido ({ad_message_count} veces)")
                    else:
                        logger.warning(f"Failed to auto-assign priority 2 to {phone_number}")
        except Exception as e:
            logger.error(f"Error checking repeated ad message: {e}")
    
    async def _notify_capitan_tomas(self, customer_name: str, customer_phone: str, cart: list, reason: str = "reservation", extra_info: str = None) -> None:
        """
        Send WhatsApp notification to Capitán Tomás
        
        Args:
            customer_name: Name of the customer
            customer_phone: Customer's phone number
            cart: Cart items
            reason: 'reservation', 'call_request', or 'accommodation_request'
            extra_info: Additional information for the notification (used for accommodation requests)
        """
        try:
            email_subject: Optional[str] = None
            email_body: Optional[str] = None
            email_priority = "high"
            
            if reason == "reservation" and cart:
                # Notification for confirmed reservation
                reservation = next((item for item in cart if item.item_type == "reservation"), None)
                total = self.cart_manager.calculate_total(cart)
                
                # Prepare WhatsApp link with pre-filled message
                date_str = reservation.metadata.get('date', '') if reservation else ''
                time_str = reservation.metadata.get('time', '') if reservation else ''
                people_str = str(reservation.quantity) if reservation else ''
                
                # Create pre-filled message for WhatsApp link
                prefilled_msg = f"Hola {customer_name}! 👋\n\n"
                prefilled_msg += f"Tu reserva para el {date_str} a las {time_str} está confirmada ✅\n\n"
                prefilled_msg += f"Detalles:\n"
                prefilled_msg += f"• {people_str} personas\n"
                prefilled_msg += f"• Total: ${total:,}\n\n"
                prefilled_msg += f"Nos vemos pronto! 🚤"
                
                # URL encode the message
                import urllib.parse
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                message = f"🚨 *Nueva Reserva Confirmada*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                
                if reservation:
                    message += f"📅 *Fecha:* {date_str}\n"
                    message += f"🕐 *Hora:* {time_str}\n"
                    message += f"👥 *Personas:* {people_str}\n\n"
                
                extras = [item for item in cart if item.item_type == "extra"]
                if extras:
                    message += f"✨ *Extras:*\n"
                    for item in extras:
                        message += f"   • {item.name} (${item.price:,})\n"
                    message += "\n"
                
                message += f"💰 *Total:* ${total:,}\n\n"
                message += f"🔗 *Responder al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Nueva reserva confirmada - {customer_name}"
                email_body = self._format_plain_text(message)
                email_priority = "high"
                
            elif reason == "call_request":
                # Notification for call request (option 6)
                
                # Create pre-filled message for WhatsApp link
                import urllib.parse
                prefilled_msg = f"Hola {customer_name}! 👋\n\nSoy Tomás, Capitán de HotBoat.\n\n¿En qué puedo ayudarte? 😊"
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                message = f"📞 *Solicitud de Contacto*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                message += f"El cliente solicitó hablar con el Capitán Tomás 👨‍✈️\n\n"
                message += f"🔗 *Contactar al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Solicitud de contacto - {customer_name}"
                email_body = self._format_plain_text(message)
                email_priority = "critical"
            
            elif reason == "accommodation_request":
                # Notification for accommodation request
                
                # Create pre-filled message for WhatsApp link
                import urllib.parse
                prefilled_msg = f"Hola {customer_name}! 👋\n\nSoy Tomás, Capitán de HotBoat.\n\nVi tu solicitud de alojamiento. Te confirmo disponibilidad pronto! 🏠"
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                message = f"🏠 *Solicitud de Alojamiento*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                if extra_info:
                    message += f"{extra_info}\n\n"
                message += f"🔗 *Contactar al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Solicitud de alojamiento - {customer_name}"
                email_body = self._format_plain_text(message)
                email_priority = "high"
            
            elif reason == "package_request":
                # Notification for complete package request
                
                # Create pre-filled message for WhatsApp link
                import urllib.parse
                prefilled_msg = f"Hola {customer_name}! 👋\n\nSoy Tomás, Capitán de HotBoat.\n\nVi tu interés en nuestro pack completo. Te confirmo disponibilidad pronto! 🎁"
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                message = f"🎁 *Solicitud de Pack Completo*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                if extra_info:
                    message += f"📦 *Pack:* {extra_info}\n\n"
                message += f"🔗 *Contactar al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Solicitud de pack completo - {customer_name}"
                email_body = self._format_plain_text(message)
                email_priority = "high"
            
            elif reason == "custom_package_request":
                # Notification for custom package request
                
                # Create pre-filled message for WhatsApp link
                import urllib.parse
                prefilled_msg = f"Hola {customer_name}! 👋\n\nSoy Tomás, Capitán de HotBoat.\n\nVi tu pack personalizado. Te contacto pronto para coordinar! 🛒"
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                message = f"🛒 *Solicitud de Pack Personalizado*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                if extra_info:
                    message += f"{extra_info}\n\n"
                message += f"🔗 *Contactar al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Solicitud de pack personalizado - {customer_name}"
                email_body = self._format_plain_text(message)
                email_priority = "high"
            
            elif reason == "experience_request":
                # Notification for experience request (rafting, horseback, navigation)
                
                # Create pre-filled message for WhatsApp link
                import urllib.parse
                prefilled_msg = f"Hola {customer_name}! 👋\n\nSoy Tomás, Capitán de HotBoat.\n\nVi tu solicitud de experiencia. Te confirmo disponibilidad pronto! 🚣"
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                message = f"🚣 *Solicitud de Experiencia*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                if extra_info:
                    message += f"{extra_info}\n\n"
                message += f"🔗 *Contactar al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Solicitud de experiencia - {customer_name}"
                email_body = self._format_plain_text(message)
                email_priority = "high"
            
            elif reason == "cart_checkout":
                # Notification for cart checkout (complete order with experiences/extras)
                
                # Create pre-filled message for WhatsApp link
                import urllib.parse
                prefilled_msg = f"Hola {customer_name}! 👋\n\nSoy Tomás, Capitán de HotBoat.\n\nVi tu pedido completo. Te confirmo disponibilidad y coordino el pago pronto! 🚤"
                encoded_msg = urllib.parse.quote(prefilled_msg)
                whatsapp_link = f"https://wa.me/{customer_phone}?text={encoded_msg}"
                
                total = self.cart_manager.calculate_total(cart)
                
                message = f"🛒 *Pedido Completo - Checkout*\n\n"
                message += f"👤 *Cliente:* {customer_name}\n"
                message += f"📱 *Teléfono:* +{customer_phone}\n\n"
                if extra_info:
                    message += f"{extra_info}\n\n"
                else:
                    message += f"💰 *Total:* ${total:,} CLP\n\n"
                message += f"🔗 *Contactar al cliente:*\n"
                message += whatsapp_link
                
                email_subject = f"Pedido completo - {customer_name} - ${total:,}"
                email_body = self._format_plain_text(message)
                email_priority = "high"
            
            else:
                return
            
            # Send notification
            await self.whatsapp_client.send_text_message(CAPITAN_TOMAS_PHONE, message)
            logger.info(f"Notification sent to Capitán Tomás for {reason}: {customer_name}")
            
            if email_subject and email_body:
                await self._send_notification_email(email_subject, email_body, priority=email_priority)
            
        except Exception as e:
            logger.error(f"Error sending notification to Capitán Tomás: {e}")
            import traceback
            traceback.print_exc()

    async def _notify_vendor_experiencias(self, customer_name: str, customer_phone: str) -> None:
        """Push-notify every admin_user flagged is_vendor=True (tercerized
        local experiences — velerismo, rafting, etc.) when a lead presses 8
        on the 24h check-in survey asking to be put in touch with them.
        Deliberately looks up vendors by the is_vendor flag on admin_users
        instead of a hardcoded name/number, so Tomás can add, rename, or
        swap out vendors from the admin panel without a code change. Push
        only (no WhatsApp/email fallback) — the vendor is expected to have
        the admin PWA installed with notifications enabled."""
        try:
            from app.booking.admin_router import _get_admin_users
            from app.notifications.push_notifier import push_notifier

            vendors = [u.get("name") for u in _get_admin_users() if u.get("is_vendor") and u.get("name")]
            if not vendors:
                logger.warning(
                    "CSAT survey: %s pidió contacto de experiencias pero no hay ningún vendor configurado",
                    customer_phone,
                )
                return

            title = f"🙌 {customer_name} quiere vivir una experiencia"
            body = f"Pidió que lo contactes para coordinar. Tel: +{customer_phone}"
            data = {"type": "vendor_lead", "phone": customer_phone, "contact_name": customer_name}
            for vendor_name in vendors:
                sent = await push_notifier.send_notification_to_vendor(vendor_name, title, body, data)
                if not sent:
                    logger.warning(f"No se pudo notificar al vendor {vendor_name} (sin suscripción push activa)")
        except Exception as e:
            logger.error(f"Error notifying experiences vendor: {e}")
            import traceback
            traceback.print_exc()

    async def _handle_csat_survey_reply(
        self, message_text: str, from_number: str, contact_name: str, language: str
    ) -> Optional[str]:
        """If `from_number` has an unanswered 24h check-in survey (sent by
        run_csat_survey_scheduler in app/whatsapp/webhook.py) and
        message_text is a bare "1".."5" (rating for Popeye), "7" (call
        Capitán Tomás), or "8" (put in touch with the tercerized
        experiences vendor), handle it and return the reply text. Returns None —
        letting the rest of the priority chain run as usual — when there's
        no pending survey for this phone, or the message doesn't look like a
        reply to it (e.g. a real new question).

        By the time that survey went out it was the LAST thing sent to this
        lead, so a lone digit reply is almost certainly answering it — even
        if the conversation had been sitting mid-flow (awaiting_party_size,
        an old numbered menu, etc.) since before the 24h window started
        closing. That's why this is checked before everything else in
        _process_message_impl, including active flows."""
        import asyncio
        from app.db.connection import get_connection

        def _fetch() -> bool:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT 1 FROM pending_csat_surveys
                        WHERE phone_number=%s AND sent_at IS NOT NULL AND responded_at IS NULL
                        """,
                        (from_number,),
                    )
                    return cur.fetchone() is not None

        try:
            has_pending_survey = await asyncio.get_event_loop().run_in_executor(None, _fetch)
        except Exception as e:
            logger.warning(f"csat survey lookup failed for {from_number}: {e}")
            return None
        if not has_pending_survey:
            return None

        key = {
            "1": "1", "1️⃣": "1", "2": "2", "2️⃣": "2", "3": "3", "3️⃣": "3",
            "4": "4", "4️⃣": "4", "5": "5", "5️⃣": "5", "7": "7", "7️⃣": "7",
            "8": "8", "8️⃣": "8",
        }.get(message_text.strip())
        if key is None:
            return None

        if key == "7":
            logger.info(f"CSAT survey: {from_number} pidió hablar con el Capitán Tomás")
            await self._notify_capitan_tomas(contact_name, from_number, [], reason="call_request")
            await self._record_csat_response(
                from_number, contact_name, rating=None, escalated=True, escalated_to="capitan_tomas",
            )
            return self.faq_handler.get_response("llamar a tomas", language)

        if key == "8":
            logger.info(f"CSAT survey: {from_number} pidió contacto con el vendor de experiencias")
            await self._notify_vendor_experiencias(contact_name, from_number)
            await self._record_csat_response(
                from_number, contact_name, rating=None, escalated=True, escalated_to="experiencias",
            )
            return (
                "¡Genial! 🙌 Ya avisamos a nuestro contacto de experiencias, se pondrá en "
                "comunicación contigo pronto.\n\n"
                "Si quieres reservar con nosotros o tienes otra consulta, visita "
                "https://hotboat.cl 🌐"
            )

        rating = int(key)
        logger.info(f"CSAT survey: {from_number} calificó a Popeye con {rating}/5")
        await self._record_csat_response(from_number, contact_name, rating=rating, escalated=False)
        settings = get_settings()
        return (
            "¡Gracias por tu nota! 🦜✅\n\n"
            "Si quieres reservar o tienes otra consulta, visita "
            f"{settings.business_website} 🌊"
        )

    async def _record_csat_response(
        self, phone_number: str, contact_name: str, rating: Optional[int], escalated: bool,
        escalated_to: Optional[str] = None,
    ) -> None:
        import asyncio
        from app.db.connection import get_connection

        def _write():
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO csat_responses (phone_number, contact_name, rating, escalated, escalated_to)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (phone_number, contact_name, rating, escalated, escalated_to),
                    )
                    cur.execute(
                        "UPDATE pending_csat_surveys SET responded_at=NOW() WHERE phone_number=%s",
                        (phone_number,),
                    )
                conn.commit()

        try:
            await asyncio.get_event_loop().run_in_executor(None, _write)
        except Exception as e:
            logger.warning(f"Could not record csat response for {phone_number}: {e}")

    async def process_message(
        self,
        from_number: str,
        message_text: str,
        contact_name: str,
        message_id: str,
        quoted_text: Optional[str] = None,
        lead_bot_variant=_VARIANT_UNSPECIFIED,
    ) -> Union[Optional[str], Dict]:
        """Serializes _process_message_impl() calls per phone number.

        Real bug found 2026-08-13: a customer sent two messages about a
        second apart ("Hola" then "Cuáles son los valores?"). Both webhook
        deliveries ran as concurrent asyncio tasks on the same replica, and
        both reached get_conversation()'s "not in self.conversations" /
        empty-history branch before either had finished writing back — so
        BOTH independently computed is_first_message()=True and both got
        the welcome menu; the actual pricing question never reached FAQ
        matching (priority 0.9, which sits AFTER the is_first branch) at
        all. A per-phone asyncio.Lock held for the whole call forces a
        customer's own messages to be handled strictly in order — a
        DIFFERENT phone's messages are completely unaffected, still fully
        concurrent.

        Second, wider version of the SAME bug found 2026-08-18: this
        in-process lock only serializes messages handled by one replica.
        railway.toml runs numReplicas=4 — near-simultaneous messages for the
        same phone routinely land on different replicas, each with its own
        empty local lock and in-memory cache, so the asyncio.Lock above
        provides zero protection between them; a real conversation got the
        identical "first message" welcome menu 5 times in 14 seconds. The
        Postgres advisory lock below is the cross-replica equivalent of this
        asyncio.Lock: it blocks (up to a bounded timeout) until whichever
        replica is currently handling this phone's previous message has
        finished and persisted its state, so the next replica reads
        up-to-date history instead of racing it. If the lock can't be
        acquired (DB hiccup, timeout), we proceed anyway rather than drop
        the message — this is a best-effort safety net on top of, not a
        replacement for, correctness elsewhere."""
        lock = self._phone_locks.setdefault(from_number, asyncio.Lock())
        async with lock:
            from app.db.connection import acquire_phone_advisory_lock, release_phone_advisory_lock
            loop = asyncio.get_event_loop()
            db_lock_conn = await loop.run_in_executor(
                None, acquire_phone_advisory_lock, from_number
            )
            try:
                return await self._process_message_impl(
                    from_number, message_text, contact_name, message_id,
                    quoted_text, lead_bot_variant,
                )
            finally:
                await loop.run_in_executor(
                    None, release_phone_advisory_lock, db_lock_conn, from_number
                )

    async def _process_message_impl(
        self,
        from_number: str,
        message_text: str,
        contact_name: str,
        message_id: str,
        quoted_text: Optional[str] = None,
        lead_bot_variant=_VARIANT_UNSPECIFIED,
    ) -> Union[Optional[str], Dict]:
        """
        Process incoming message and generate response

        Args:
            from_number: Sender's phone number
            message_text: Message text
            contact_name: Sender's name
            message_id: WhatsApp message ID
            lead_bot_variant: the lead's bot_variant as read from
                whatsapp_leads *just now* by the caller (webhook.py already
                calls get_or_create_lead() once per incoming message before
                this, so passing it through here is free). Overrides
                whatever variant is sitting in this conversation's cached
                metadata — persisted state or an in-memory entry can be
                arbitrarily stale (e.g. across replicas, or right after an
                admin manually pins a variant via PUT /leads/{phone}/
                bot-variant), so the DB is the only value trusted for this.
                Leave unset (default) for callers with no fresh lead row
                handy, e.g. tests calling this directly — falls back to
                whatever's already cached.

        Returns:
            Response text or None
        """
        try:
            # Get or create conversation context (loads history from DB)
            conversation = await self.get_conversation(from_number, contact_name)
            processed_ids: set = conversation.setdefault("processed_message_ids", set())
            if message_id and message_id in processed_ids:
                logger.info(f"Duplicate message detected (ID: {message_id}), skipping processing.")
                return None
            if message_id:
                processed_ids.add(message_id)

            logger.info(f"Processing message from {contact_name}: {message_text}")
            logger.info(f"Current metadata state: {conversation.get('metadata', {})}")
            metadata = conversation.setdefault("metadata", {})

            if lead_bot_variant is not _VARIANT_UNSPECIFIED:
                metadata["bot_variant"] = lead_bot_variant

            # A/B test: make this lead's assigned variant (if any) available
            # to every get_text()/get_bot_response() call for the rest of
            # this message via a contextvar — see app/bot/variant_overrides.py.
            from app.bot.variant_overrides import set_current_variant, get_disabled_triggers, get_current_ai_model, get_current_agentic_tools
            set_current_variant(metadata.get("bot_variant"))

            # Check if it's the first message - send welcome message
            # Check BEFORE adding the message to history
            is_first = self._is_first_message(conversation)

            # An active flow already set (e.g. via an admin quick reply) means
            # we should never short-circuit this first message to the welcome
            # menu or an AI-first reply — let it continue into that flow.
            _first_message_flow_already_active = is_first and any(metadata.get(k) for k in (
                "accommodation_flow", "experience_flow", "complete_packages_flow",
                "build_package_flow", "awaiting_packages_submenu",
            ))
            # Per-variant toggle (bot_ab_variants.show_welcome_menu, default
            # TRUE) — set False to let the first message flow through the
            # normal chain (FAQ/flows/AI) instead of the canned menu.
            from app.bot.variant_overrides import get_current_show_welcome_menu
            _show_welcome_menu_for_lead = get_current_show_welcome_menu()
            if is_first and not _first_message_flow_already_active:
                inferred_language = self._infer_language_from_free_text(message_text)
                if inferred_language in LANGUAGES:
                    metadata["language"] = inferred_language
                    logger.info(
                        f"Auto language on first message for {from_number}: {inferred_language}"
                    )
                # Signal webhook to schedule a 2-min follow-up if user doesn't reply
                self.pending_followup_requests.add(from_number)

            # Add message to history. When the user replied to a specific
            # bot message, prepend the cited text so the LLM knows which
            # exact message they are reacting to.
            effective_text = message_text
            if quoted_text:
                effective_text = f'[Respondiendo a: "{quoted_text}"]\n{message_text}'
            conversation["messages"].append({
                "role": "user",
                "content": effective_text,
                "timestamp": datetime.now(CHILE_TZ).isoformat(),
                "message_id": message_id
            })
            
            # Check for repeated ad messages ("¡Hola! Quiero más información.")
            await self._check_repeated_ad_message(from_number, message_text, conversation)
            
            # NOTE: Email notifications are now sent in the webhook handler (webhook.py)
            # to ensure they're always sent even when the bot is disabled for a user
            
            # If manual handover is active, skip bot responses
            if metadata.get("manual_override_active"):
                logger.info(f"Manual handover active for {from_number} - skipping bot reply")
                conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
                return {"type": "manual_override"}
            
            # Activate manual handover when the trigger phrase is received
            if self.is_manual_handover_trigger(message_text):
                logger.info(f"Manual handover activated by trigger phrase for {from_number}")
                metadata["manual_override_active"] = True
                metadata["manual_override_set_at"] = datetime.now(CHILE_TZ).isoformat()
                metadata["manual_override_reason"] = "manual_trigger"
                conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
                return {"type": "manual_override"}
            
            if is_first:
                pass  # Summary email on first contact disabled
            
            # PRIORITY -1: Reply to the 24h check-in survey — must win over
            # everything below, including stale active flows, since a bare
            # digit here almost certainly answers the survey, not whatever
            # the conversation was doing a day ago. See
            # _handle_csat_survey_reply's docstring.
            csat_reply = await self._handle_csat_survey_reply(
                message_text, from_number, contact_name, metadata.get("language", "es")
            )
            requested_language = get_language_code_from_text(message_text)
            if csat_reply is not None:
                logger.info("CSAT survey reply handled")
                response = csat_reply
            elif requested_language:
                if requested_language in LANGUAGES:
                    logger.info(f"Language change requested: {requested_language}")
                    response = self._switch_language(conversation, requested_language)
                else:
                    logger.info(f"Unsupported language requested: {requested_language}")
                    response = self._language_not_supported_response(conversation)
            elif (inferred_language := self._infer_language_from_free_text(message_text)) in LANGUAGES:
                # Meta / ad-style phrases ("I want more information", etc.): switch language
                # or show main menu so FAQ does not match "info" inside "information".
                current_lang = metadata.get("language", "es")
                if inferred_language != current_lang:
                    logger.info(
                        f"Language switch from lead phrase: {current_lang} -> {inferred_language} ({from_number})"
                    )
                    if is_first:
                        self.pending_followup_requests.add(from_number)
                    response = self._switch_language(conversation, inferred_language)
                else:
                    logger.info(
                        f"Lead phrase in {inferred_language}; sending main menu ({from_number})"
                    )
                    response = self._get_main_menu_message(inferred_language)
            # PRIORITY 0.6: agentic dispatch (bot_ab_variants.agentic_tools=TRUE,
            # see app/bot/ai_tools.py and _try_agentic_ai's docstring) — for
            # these variants ONLY, the AI with real tool-calling replaces the
            # rest of this scripted chain (menus/FAQ/cart/flows) as the
            # primary responder, instead of being the last-resort fallback
            # at the bottom of this function. Deliberately placed before the
            # welcome menu too, so even a first message goes straight to the
            # model. Falls through to the normal scripted chain below (same
            # safety net as _try_ai_fallback) whenever no model is
            # configured, the language isn't Spanish, or the call fails.
            elif get_current_agentic_tools() and (
                agentic_response := await self._try_agentic_ai(
                    message_text, conversation, contact_name, metadata.get("language", "es"), from_number,
                )
            ) is not None:
                logger.info("Agentic AI handled message")
                response = agentic_response
            elif is_first and not _first_message_flow_already_active and _show_welcome_menu_for_lead:
                logger.info("First message - sending welcome menu")
                metadata["language_selected"] = True
                language = metadata.get("language", "es")
                response = self._get_main_menu_message(language)
            # else (is_first and not _first_message_flow_already_active and NOT
            # _show_welcome_menu_for_lead): this variant has the welcome menu
            # turned off — falls through the rest of this chain (FAQ/flows/
            # etc.), same as any other message; the final "nothing matched"
            # else-branch further down already tries the variant's AI model
            # before falling back to the menu as a last resort.
            elif self._is_thanks_message(message_text) and not get_current_ai_model():
                logger.info("Gratitude detected - sending friendly reply")
                language = metadata.get("language", "es")
                response = get_text("thanks_response", language)
            # PRIORITY 0.65: Kids / niños question — always answer regardless of active
            # flow, EXCEPT when the message itself parses as an adults+children party
            # size (e.g. "2 adultos, 3 niños", or "Quiero reservar para 2 adultos y 3
            # niños") — that's the customer specifying their party, not asking a
            # policy question, so it needs to reach _handle_party_size_response /
            # _is_reservation_intent / _try_parse_reservation_from_message for a real
            # quote instead of this canned info reply. Not scoped to
            # awaiting_party_size: a fresh unprompted reservation message mentioning
            # "niños" was previously getting swallowed here before it ever reached the
            # reservation-intent check further down the chain.
            #
            # "and not get_current_ai_model()" on this and the two FAQ-style
            # branches below (safety, rain) and the thanks branch above: an
            # AI-variant lead answers these conversationally through
            # _try_ai_fallback instead of this canned reply — found 2026-10-17,
            # a real conversation where these canned sequence replies kept
            # cutting off an otherwise natural AI exchange with an abrupt,
            # unrelated reply. Reservation/cart/date/time handling further down
            # this chain is NOT gated this way and stays fully deterministic —
            # the AI here has no way to actually create a booking or charge
            # anything, so that part must stay scripted regardless of variant.
            elif (
                self._parse_party_size(message_text) is None
                and not get_current_ai_model()
                and (
                    "niño" in message_text.lower() or "niña" in message_text.lower()
                    or "nino" in message_text.lower() or "nina" in message_text.lower()
                    or "menor" in message_text.lower() or "menores" in message_text.lower()
                    or "niños" in message_text.lower() or "niñas" in message_text.lower()
                )
            ):
                logger.info("Kids question detected - sending children info sequence")
                response = {
                    "type": "sequence",
                    "messages": [
                        "Sí!, los niños lo pasan increíble 🎉",
                        "Cuentan en el número de personas de la reserva, y tienen $10.000 de descuento cada uno sobre el total 👍",
                    ],
                    "delay": 1.5
                }
            # PRIORITY 0.66: Safety / security question — always answer regardless of active flow
            elif not get_current_ai_model() and any(w in message_text.lower() for w in ["seguridad", "seguro", "segura", "peligro", "peligroso", "peligrosa", "riesgo", "accidente", "emergencia", "salvavidas", "chaleco", "ahog"]):
                logger.info("Safety question detected - sending safety info sequence")
                response = {
                    "type": "sequence",
                    "messages": [
                        "Tenemos aro salvavidas y chalecos salvavidas en caso de emergencia 🦺",
                        "Estamos comunicados todo el tiempo por radio 📻",
                        "Tenemos un bote de emergencia y un kayak de apoyo por cualquier emergencia 🚣",
                        "La laguna es super tranquila la verdad, hasta ahora no hemos tenido ningún problema 😊",
                    ],
                    "delay": 1.5
                }
            # PRIORITY 0.67: Rain / weather question — always answer regardless of active flow
            elif not get_current_ai_model() and ("lluvia" in message_text.lower() or "llueve" in message_text.lower() or "lloviendo" in message_text.lower() or "llover" in message_text.lower() or "lluvioso" in message_text.lower() or "lluviosa" in message_text.lower() or "paraguas" in message_text.lower() or "impermeabl" in message_text.lower() or "mojarse" in message_text.lower() or "mojar" in message_text.lower()):
                logger.info("Rain question detected - sending rain info sequence")
                response = {
                    "type": "sequence",
                    "messages": [
                        "Con lluvia la experiencia es aún mejor ☔🔥",
                        "¡El HotBoat es una tina de agua caliente! La lluvia se siente increíble desde adentro 🌧️🛁",
                        "Te pasamos sombreros para que no te llegue el agua en la cara todo el tiempo 🎩😄",
                    ],
                    "delay": 1.5
                }
            # PRIORITY 0.7: Check if user wants to return to main menu
            elif self._is_menu_request(message_text):
                logger.info("User requested main menu - clearing all flows")
                # Clear all active flows
                metadata.pop("awaiting_packages_submenu", None)
                metadata.pop("accommodation_flow", None)
                metadata.pop("complete_packages_flow", None)
                metadata.pop("build_package_flow", None)
                metadata.pop("awaiting_experience_menu", None)
                metadata.pop("experience_flow", None)
                metadata.pop("awaiting_extra_selection", None)
                metadata.pop("awaiting_ice_cream_flavor", None)
                metadata.pop("pending_extras", None)
                metadata.pop("pending_ice_cream_quantity", None)
                metadata.pop("awaiting_reservation_date", None)
                metadata.pop("awaiting_reservation_time", None)
                metadata.pop("awaiting_party_size", None)
                metadata.pop("pending_reservation", None)
                metadata.pop("awaiting_date_time_selection", None)
                metadata.pop("available_times_for_date", None)
                # Return main menu
                language = metadata.get("language", "es")
                response = self._get_main_menu_message(language)
            # PRIORITY 0.8: Allow users to restart availability flow at any step
            # — control variant only (no ai_model): an AI variant handles this
            # itself in _try_ai_fallback, with real availability as context,
            # instead of being forced into the scripted date parser (see
            # get_current_ai_model docstring in variant_overrides.py).
            elif self._should_interrupt_with_new_availability(message_text, conversation) and not get_current_ai_model():
                logger.info("Priority availability question detected - restarting flow")
                self._prepare_reservation_flow(conversation, reset=True)
                response = await self._handle_reservation_date_response(
                    message_text, from_number, contact_name, conversation
                )
            # PRIORITY 0.9: FAQ keywords always win, even inside active booking flows.
            # Placed before all awaiting_* states so that e.g. "Precios" sent during
            # time-slot selection gets the pricing answer instead of "No reconocí el horario".
            # disabled_keys lets a variant opt specific topics (e.g. "precio") out of
            # this canned match entirely, so they fall through to later priorities —
            # normally the live-AI fallback at the very end of this chain — instead.
            elif faq_hit := self.faq_handler.get_response(
                message_text, metadata.get("language", "es"),
                phone=from_number, customer_name=contact_name,
                disabled_keys=get_disabled_triggers(),
            ):
                logger.info("FAQ keyword matched — answering regardless of active flow")
                response = faq_hit
            # PRIORITY 1: Check if user is responding with number of people (after selecting date/time)
            # This MUST come before menu options to avoid confusion when user types a number
            elif conversation.get("metadata", {}).get("awaiting_party_size"):
                logger.info("User responding with party size")
                response = await self._handle_party_size_response(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.2: Sequential reservation flow - awaiting date selection
            elif conversation.get("metadata", {}).get("awaiting_reservation_date"):
                logger.info("User responding with reservation date")
                response = await self._handle_reservation_date_response(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.3: Sequential reservation flow - awaiting time selection
            elif conversation.get("metadata", {}).get("awaiting_reservation_time"):
                logger.info("User responding with reservation time")
                response = await self._handle_reservation_time_response(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.3.5: Packages submenu selection
            elif conversation.get("metadata", {}).get("awaiting_experience_menu"):
                logger.info("User selecting from experiences menu")
                response = await self._handle_experiences_menu(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.35: Experience flow (rafting, horseback, navigation)
            elif conversation.get("metadata", {}).get("experience_flow"):
                logger.info("User in experience flow")
                response = await self._handle_experience_flow(message_text, from_number, contact_name, conversation)
            elif conversation.get("metadata", {}).get("awaiting_packages_submenu"):
                logger.info("User selecting from packages submenu")
                response = await self._handle_packages_submenu(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.4: Accommodation flow - step by step
            elif conversation.get("metadata", {}).get("accommodation_flow"):
                logger.info("User in accommodation flow")
                response = await self._handle_accommodation_flow(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.4.5: Complete packages flow
            elif conversation.get("metadata", {}).get("complete_packages_flow"):
                logger.info("User in complete packages flow")
                response = await self._handle_complete_packages_flow(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.4.7: Build your package flow
            elif conversation.get("metadata", {}).get("build_package_flow"):
                logger.info("User in build your package flow")
                response = await self._handle_build_package_flow(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.5: Check if user is responding with ice cream flavor choice
            elif conversation.get("metadata", {}).get("awaiting_ice_cream_flavor"):
                logger.info("User responding with ice cream flavor")
                response = await self._handle_ice_cream_flavor_response(message_text, from_number, contact_name, conversation)
            # PRIORITY 1.6: extras selection via number — disabled, cart is managed from the web
            elif conversation.get("metadata", {}).get("awaiting_extra_selection"):
                conversation["metadata"]["awaiting_extra_selection"] = False
                language = conversation.get("metadata", {}).get("language", "es")
                response = get_text("extras_web_redirect", language)
            # PRIORITY 2: Check for global shortcuts (18, 19, 20) - work anywhere
            elif message_text.strip() == "18":
                logger.info("Global shortcut 18: Ver extras (info only)")
                language = conversation.get("metadata", {}).get("language", "es")
                response = self.faq_handler.get_response("extras", language)
            elif message_text.strip() == "19":
                logger.info("Global shortcut 19: Menu principal")
                conversation["metadata"]["awaiting_extra_selection"] = False
                language = conversation.get("metadata", {}).get("language", "es")
                response = self._get_main_menu_message(language)
            elif message_text.strip() == "20":
                # Cart is now managed from the web page
                language = conversation.get("metadata", {}).get("language", "es")
                response = get_text("extras_web_redirect", language)
            # PRIORITY 2.5: Check if user wants to change language
            elif detect_language_command(message_text):
                logger.info("User requesting language change instructions")
                current_language = metadata.get("language", "es")
                response = get_text("change_language", current_language)
            # PRIORITY 3: Check if it's a cart option (1-3) when cart has items
            elif await self._is_cart_option_selection(message_text, from_number, conversation):
                logger.info(f"Cart option selected: {message_text}")
                response = await self._handle_cart_option_selection(message_text, from_number, contact_name, conversation)
            # Check if it's MULTIPLE menu number selections (e.g., "1,2,3" or "1 2 3")
            # BUT ONLY if we're in a menu context (early in conversation or user just asked for menu)
            # — control variant only: an AI variant never shows the numbered
            # main menu (show_welcome_menu is off for those), so a bare
            # number this early is almost certainly the customer answering
            # something the AI itself just asked (e.g. headcount), not
            # picking a menu option. Real bug: "4" answering "¿Para cuántas
            # personas?" was showing the Extras menu instead of reaching the AI.
            elif (menu_numbers := self.faq_handler.is_multiple_menu_numbers(message_text)) and self._should_interpret_as_menu(message_text, conversation) and not get_current_ai_model():
                logger.info(f"Multiple menu numbers selected: {menu_numbers}")
                language = conversation.get("metadata", {}).get("language", "es")
                response = await self._handle_multiple_menu_selections(menu_numbers, conversation, language, from_number, contact_name)
            # Check if it's a single menu number selection (1-8)
            # BUT ONLY if we're in a menu context (early in conversation or user just asked for menu)
            # — control variant only, same reasoning as above.
            elif (menu_number := self.faq_handler.is_menu_number(message_text)) and self._should_interpret_as_menu(message_text, conversation) and not get_current_ai_model():
                logger.info(f"Menu number selected: {menu_number}")
                language = conversation.get("metadata", {}).get("language", "es")
                if menu_number == 1:
                    # Option 1: Disponibilidad y horarios HotBoat
                    response = self._ask_for_reservation_date(conversation, language)
                elif menu_number == 2:
                    # Option 2: Precios por persona HotBoat
                    response = self.faq_handler.get_response(
                        "precio", language, phone=from_number, customer_name=contact_name
                    )
                elif menu_number == 3:
                    # Option 3: Características Experiencia HotBoat
                    response = self.faq_handler.get_response("caracteristicas", language)
                elif menu_number == 4:
                    # Option 4: Extras HotBoat — solo info, carrito se gestiona desde la web
                    response = self.faq_handler.get_response("extras", language)
                elif menu_number == 5:
                    # Option 5: Ubicación y Reseñas HotBoat
                    response = self.faq_handler.get_response("ubicación", language)
                elif menu_number == 6:
                    # Option 6: Alojamientos Pucón — redirect to booking page
                    logger.info("User selected accommodations from menu - redirecting to booking page")
                    response = "🏠 Para ver nuestros alojamientos disponibles y hacer tu reserva, visita nuestra página de reservas:\n\n👉 https://whatsapp.hotboat.cl/booking\n\n¡Ahí podrás ver disponibilidad, fotos y reservar directamente! ⚓"
                elif menu_number == 7:
                    # Option 7: Llamar al Capitán Tomás
                    logger.info("User selected call Capitán Tomás from menu")
                    await self._notify_capitan_tomas(contact_name, from_number, [], reason="call_request")
                    response = self.faq_handler.get_response("llamar a tomas", language)
                else:
                    response = "No entendí esa opción. Por favor elige un número del 1 al 7, grumete ⚓"
            # Check if asking about accommodations — redirect to booking page
            elif self._is_accommodation_query(message_text):
                logger.info("User asking about accommodations - redirecting to booking page")
                response = "🏠 Para ver nuestros alojamientos disponibles y hacer tu reserva, visita nuestra página de reservas:\n\n👉 https://whatsapp.hotboat.cl/booking\n\n¡Ahí podrás ver disponibilidad, fotos y reservar directamente! ⚓"
            # Check if user wants to make a reservation (but didn't specify date/time yet)
            # THIS MUST BE EARLY to catch "quiero reservar", "reservar" before other parsers
            elif self._is_reservation_intent(message_text):
                logger.info("User wants to make a reservation - showing availability")
                response = self._ask_for_reservation_date(conversation)
            
            # Check cart commands (before FAQ)
            elif cart_response := await self._handle_cart_command(message_text, from_number, contact_name, language=metadata.get("language", "es")):
                logger.info("Cart command processed")
                response = cart_response
            # Check if user is requesting help or Capitán Tomás directly
            elif self._is_help_request(message_text):
                logger.info("Help request detected - notifying Capitán Tomás")
                await self._notify_capitan_tomas(contact_name, from_number, [], reason="call_request")
                _lang = metadata.get("language", "es")
                faq_response = self.faq_handler.get_response(message_text, _lang)
                if not faq_response:
                    faq_response = self.faq_handler.get_response("llamar a tomas", _lang)
                response = faq_response or "👨‍✈️ ¡Entendido! El Capitán Tomás te contactará a la brevedad."
            # PRIORITY: Check if user is making a complete reservation (date, time, AND party size)
            # This should happen BEFORE AI handler to catch reservation intents
            elif reservation_item := await self._try_parse_reservation_from_message(message_text, from_number, conversation):
                logger.info("User making a reservation - adding to cart")
                try:
                    await self._add_reservation_with_flex(from_number, contact_name, reservation_item)
                    cart = await self.cart_manager.get_cart(from_number)
                    response = self._format_cart_with_flex_options(cart, language)
                except Exception as cart_error:
                    logger.error(f"Error adding to cart: {cart_error}")
                    import traceback
                    traceback.print_exc()
                    # If cart fails, still acknowledge the reservation
                    response = f"✅ Entendido, quieres reservar para {reservation_item.quantity} personas.\n\nPor favor, confirma los detalles y el Capitán Tomás se comunicará contigo pronto 👨‍✈️"
            
            # Check if user is selecting a date/time (without specifying party size)
            elif date_time_selection := await self._try_parse_date_time_only(message_text, conversation):
                logger.info(f"User selecting date/time: {date_time_selection}")
                # Store the selection and ask for party size
                conversation["metadata"]["pending_reservation"] = date_time_selection
                conversation["metadata"]["awaiting_party_size"] = True
                conversation["metadata"]["awaiting_date_time_selection"] = False
                response = f"""✅ Perfecto, grumete ⚓

📅 Fecha: {date_time_selection['date']}
🕐 Horario: {date_time_selection['time']}

¿Para cuántas personas? (2-7 personas) 🚤"""
            
            # Check if user is confirming a reservation (after seeing availability from AI)
            elif await self._is_confirming_reservation_from_availability(message_text, conversation):
                logger.info("User confirming reservation from availability check")
                response = await self._handle_reservation_confirmation(message_text, from_number, contact_name, conversation)
            
            # Check if asking about availability — control variant only (see
            # the PRIORITY 0.8 branch above for why AI variants skip this).
            elif self.is_availability_query(message_text) and not get_current_ai_model():
                logger.info("Checking availability (guided reservation flow)")
                self._prepare_reservation_flow(conversation, reset=True)
                response = await self._handle_reservation_date_response(message_text, from_number, contact_name, conversation)
            
            # Check if user is asking how to add to cart (after seeing availability)
            elif self._is_asking_how_to_add_to_cart(message_text, conversation):
                logger.info("User asking how to add to cart")
                response = """🛒 *Cómo agregar al carrito:*

Es muy sencillo, grumete ⚓

Solo dime la *fecha*, *hora* y *número de personas* que quieres reservar.

Por ejemplo:
• *"El martes a las 16 para 3 personas"*
• *"4 de noviembre a las 15 para 2 personas"*
• *"Miércoles a las 12 para 4 personas"*

Yo lo agrego automáticamente al carrito y luego puedes:
• Agregar extras (tablas, bebidas, etc.)
• Confirmar la reserva

¿Qué fecha y horario te gustaría? 🚤"""
            
            # Final fallback: return main menu to keep flow deterministic
            # — UNLESS the current lead's A/B variant opted into a live AI
            # model (see _try_ai_fallback), in which case try that first.
            else:
                logger.info("No handler matched, returning main menu message")
                # Reset transient states to avoid being stuck in partial flows
                if conversation.get("metadata"):
                    conversation["metadata"].pop("awaiting_party_size", None)
                    conversation["metadata"].pop("awaiting_reservation_date", None)
                    conversation["metadata"].pop("awaiting_reservation_time", None)
                    conversation["metadata"].pop("awaiting_extra_selection", None)
                    conversation["metadata"].pop("awaiting_ice_cream_flavor", None)
                    conversation["metadata"].pop("pending_reservation", None)
                    conversation["metadata"].pop("available_times_for_date", None)
                    conversation["metadata"].pop("pending_extras", None)
                    conversation["metadata"].pop("pending_ice_cream_quantity", None)
                    conversation["metadata"].pop("awaiting_date_time_selection", None)
                language = conversation.get("metadata", {}).get("language", "es")
                ai_response = await self._try_ai_fallback(message_text, conversation, contact_name, language, from_number)
                response = ai_response or self._get_main_menu_message(language)

            # Safety net: every branch above assigns to `response`, but several
            # of the awaiting_*-gated sub-handlers (party size, date/time,
            # menu flows) can legitimately return None when they can't parse
            # an unexpectedly free-form answer — e.g. a transcribed voice note
            # answering "¿cuántas personas?" with "somos dos, mi pareja y yo"
            # instead of a bare digit. Unlike the final else-branch (which
            # already falls back to the AI/main-menu above), those branches
            # left the customer's message completely unanswered instead of
            # just failing to route it. Found 2026-12-28: audio messages hit
            # this far more than typed ones, since transcripts tend to be
            # longer and more conversational than what customers type at the
            # same prompts.
            if not response:
                logger.warning(
                    f"A scripted branch returned an empty response for {from_number}; falling back to main menu"
                )
                response = self._get_main_menu_message(metadata.get("language", "es"))

            # Add response to history. response can be a {"type": "sequence",
            # "messages": [...]} dict (kids/safety/rain FAQ branches above,
            # sent to WhatsApp as several delayed bubbles) — must be flattened
            # to plain text here, since this history is replayed verbatim as
            # chat "content" to the Groq/Gemini API by _try_ai_fallback on
            # every later turn. Found 2026-10-16: a raw dict stored as
            # content made every subsequent AI call for that lead 400 with
            # "content must be a string or array", silently stuck returning
            # the static menu until that turn aged out of the last-10-messages
            # window (Oct 11-16 logs show this repeating across multiple
            # unrelated leads).
            if isinstance(response, dict) and response.get("type") == "sequence":
                history_content = "\n\n".join(response.get("messages", []))
            else:
                history_content = response
            conversation["messages"].append({
                "role": "assistant",
                "content": history_content,
                "timestamp": datetime.now(CHILE_TZ).isoformat()
            })
            
            # Update last interaction
            conversation["last_interaction"] = datetime.now(CHILE_TZ).isoformat()
            
            return response
            
        except Exception as e:
            logger.error(f"Error processing message: {e}")
            import traceback
            traceback.print_exc()
            return "Disculpa, tuve un problema procesando tu mensaje. ¿Podrías intentar de nuevo?"
        finally:
            # Always persist, on every exit path (including the error path
            # above) — the next message for this phone might land on a
            # different replica and needs this to pick up where we left off.
            await self._persist_conversation_state(from_number)
            from app.bot.variant_overrides import set_current_variant
            set_current_variant(None)

    async def _load_persisted_conversation_state(self, phone_number: str) -> Optional[dict]:
        """Read the shared conversation-state blob another replica (or this
        one, in a previous process) last saved for this phone. Returns None
        if there is none yet (brand-new conversation, or pre-dates this
        mechanism)."""
        from app.db.connection import get_connection

        def _read():
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT state FROM bot_conversation_state WHERE phone_number=%s",
                        (phone_number,),
                    )
                    row = cur.fetchone()
                    return row[0] if row else None

        try:
            raw = await asyncio.get_event_loop().run_in_executor(None, _read)
            if not raw:
                return None
            state = json.loads(raw) if isinstance(raw, str) else raw
            state["processed_message_ids"] = set(state.get("processed_message_ids") or [])
            return state
        except Exception as e:
            logger.warning(f"Failed to load persisted conversation state for {phone_number}: {e}")
            return None

    async def _persist_conversation_state(self, phone_number: str) -> None:
        """Save this phone's in-memory conversation dict so any replica can
        pick up exactly where another left off on the next message."""
        conv = self.conversations.get(phone_number)
        if not conv:
            return

        payload = dict(conv)
        payload["processed_message_ids"] = list(payload.get("processed_message_ids") or [])
        # Cap stored history — only recent messages matter for context/flow
        # state; unbounded growth here would bloat the JSONB blob forever.
        if len(payload.get("messages", [])) > 100:
            payload["messages"] = payload["messages"][-100:]

        from app.db.connection import get_connection

        def _write(data: str):
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO bot_conversation_state (phone_number, state, updated_at)
                        VALUES (%s, %s, NOW())
                        ON CONFLICT (phone_number) DO UPDATE SET
                            state = EXCLUDED.state, updated_at = NOW()
                        """,
                        (phone_number, data),
                    )
                conn.commit()

        try:
            data = json.dumps(payload, default=str)
            await asyncio.get_event_loop().run_in_executor(None, _write, data)
        except Exception as e:
            logger.warning(f"Failed to persist conversation state for {phone_number}: {e}")

    async def get_conversation(self, phone_number: str, contact_name: str) -> dict:
        """
        Get or create conversation context. Always re-reads the shared
        DB-persisted state first: with numReplicas > 1, a sibling replica
        may have advanced this conversation (e.g. set
        awaiting_reservation_time after the user picked a date) since this
        replica's own local copy was last touched. Trusting the in-memory
        cache whenever *any* entry exists for this phone — even a stale one
        from a much earlier turn — was causing mid-flow replies (like a
        time selection) to fall through to the in-memory replica's stale
        flags and land on the main-menu fallback instead of being
        recognized. Only falls back to reconstructing from raw
        whatsapp_conversations history for a phone that's genuinely never
        been through this since bot_conversation_state existed.
        """
        persisted = await self._load_persisted_conversation_state(phone_number)
        if persisted:
            self.conversations[phone_number] = persisted
            logger.info(
                f"Restored persisted conversation state for {phone_number} "
                f"({len(persisted.get('messages', []))} messages)"
            )
        elif phone_number not in self.conversations:
            # Load lead info and conversation history from database
            try:
                lead = await get_or_create_lead(phone_number, contact_name)
            except Exception as e:
                logger.warning(f"Error loading lead for {phone_number}: {e}")
                lead = None

            try:
                history = await get_conversation_history(phone_number, limit=50)
            except Exception as e:
                logger.warning(f"Error loading history for {phone_number}: {e}")
                history = []

            # get_conversation_history returns {message_text, direction, ...}
            # rows straight from whatsapp_conversations — translate to the
            # {role, content, ...} shape the rest of this file uses (e.g.
            # _is_first_message checks msg["role"]), otherwise a real
            # multi-message conversation looks empty and the bot re-sends
            # the welcome menu from scratch.
            translated_messages = [
                {
                    "role": "user" if h.get("direction") == "incoming" else "assistant",
                    "content": h.get("message_text") or "",
                    "timestamp": h.get("timestamp"),
                    "message_id": None,
                }
                for h in history
            ]

            # Restore language preference from DB; fall back to 'es' for brand-new users
            pref_lang = lead.get("preferred_language") if lead else None
            detected_language = pref_lang or "es"

            self.conversations[phone_number] = {
                "phone": phone_number,
                "name": contact_name,
                "messages": translated_messages,
                "created_at": datetime.now(CHILE_TZ).isoformat(),
                "last_interaction": datetime.now(CHILE_TZ).isoformat(),
                "metadata": {
                    "lead_status": lead.get("lead_status") if lead else "unknown",
                    "lead_id": lead.get("id") if lead else None,
                    "language": detected_language,
                    "language_selected": True,
                    "bot_variant": lead.get("bot_variant") if lead else None,
                },
                "processed_message_ids": set()
            }

            if history:
                logger.info(f"Loaded {len(history)} messages from history for {phone_number}")

        # Update name if different
        if contact_name and self.conversations[phone_number]["name"] != contact_name:
            self.conversations[phone_number]["name"] = contact_name

        return self.conversations[phone_number]

    def _is_asking_how_to_add_to_cart(self, message: str, conversation: dict) -> bool:
        """
        Check if user is asking how to add items to cart
        
        Args:
            message: User message
            conversation: Conversation context
        
        Returns:
            True if user is asking about cart process
        """
        message_lower = message.lower().strip()
        
        # Keywords that indicate user is asking how to add to cart
        cart_help_keywords = [
            "cómo agregar", "como agregar", "agregar al carro", "agregar al carrito",
            "cómo reservar", "como reservar", "cómo hacer", "como hacer",
            "qué tengo que hacer", "que tengo que hacer", "qué hago", "que hago",
            "no entiendo", "no entiendo que", "cómo funciona", "como funciona",
            "cómo es", "como es", "explicame", "explícame", "explica"
        ]
        
        # Check if message contains cart-related help keywords
        if any(keyword in message_lower for keyword in cart_help_keywords):
            # Check if last bot message was about availability (context)
            if conversation and conversation.get("messages"):
                last_messages = conversation["messages"][-3:]  # Check last 3 messages
                for msg in reversed(last_messages):
                    if msg.get("role") == "assistant":
                        content = msg.get("content", "").lower()
                        # If bot recently showed availability, user is likely asking how to proceed
                        if "disponibilidad" in content or "disponible" in content or "horario" in content:
                            return True
            # Only return True if message has BOTH a help keyword AND cart/reservation word
            # This prevents "quiero reservar" from being caught here
            if any(word in message_lower for word in ["carro", "carrito"]):
                return True
        
        return False
    
    def _is_reservation_intent(self, message: str) -> bool:
        """
        Check if user wants to make a reservation (without specific date/time)
        
        Args:
            message: User message
        
        Returns:
            True if user expresses intent to reserve
        """
        message_lower = message.lower().strip()
        
        # Exclude if asking HOW to reserve (that's handled by _is_asking_how_to_add_to_cart)
        if any(word in message_lower for word in ["cómo", "como", "explicar", "qué tengo", "que tengo"]):
            return False
        
        # Keywords that indicate user wants to reserve (but hasn't given details)
        reservation_intent_keywords = [
            "quiero reservar", "quisiera reservar", "me gustaría reservar",
            "puedo reservar", "se puede reservar", "podría reservar",
            "quiero hacer una reserva", "quisiera hacer una reserva", 
            "me gustaría hacer una reserva", "hacer una reserva",
            "puedo hacer una reserva", "podría hacer una reserva",
            "reservar por acá", "reservar por aca", "reservar aquí", "reservar aqui",
            "me gustaría una reserva", "quisiera una reserva", "quiero una reserva"
        ]
        
        # Check if message contains reservation intent keywords
        if any(keyword in message_lower for keyword in reservation_intent_keywords):
            return True
        
        # Also catch simple "reservar" or "reserva" (without asking how)
        if message_lower in ["reservar", "reserva", "una reserva"]:
            return True
        
        return False
    
    # Broad on purpose: this only decides whether to tack the tracked booking
    # link onto an AI reply, so a false positive just adds a harmless extra
    # line — missing a real price/reservation question is the costlier
    # mistake. Mirrors the phrasing variety already called out in the AI
    # prompt's "LECCIONES DE CONVERSACIONES REALES" section.
    _AI_LINK_WORTHY_KEYWORDS = (
        "precio", "precios", "cuanto", "cuánto", "vale", "sale", "cuesta",
        "valor", "valores", "reservar", "reserva", "reservas", "cotizar",
        "cotiza", "cotización", "cotizacion", "agendar",
    )

    async def _try_ai_fallback(
        self, message_text: str, conversation: dict, contact_name: str, language: str,
        from_number: Optional[str] = None,
    ) -> Optional[str]:
        """
        Last resort before showing the main menu again: if the current
        lead's A/B variant opted into a live AI model (bot_ab_variants.
        ai_provider/ai_model — see app/bot/variant_overrides.py), generate
        a real conversational reply with it instead of just re-showing the
        menu. Returns None (falls through to the menu, as before) whenever
        no variant/model is set, the language isn't Spanish (the system
        prompt in ai_handler.py is Spanish-only), or the AI call fails for
        any reason — this must never be able to break the bot's core
        deterministic flow, only enrich its final fallback.

        When the customer's message looks like a price/reservation question,
        a real per-client tracked link (same app/booking/link_tracking_router
        mechanism the deterministic price/date flows already use) is
        appended after the AI's own reply — the AI can talk about booking,
        but it can't generate a real trackable URL itself, so this is done
        deterministically rather than trusting the model to produce one.
        """
        if language != "es":
            return None
        try:
            from app.bot.variant_overrides import get_current_ai_model
            picked = get_current_ai_model()
            if not picked:
                return None
            provider, model = picked
            if provider not in ("groq", "gemini", "cerebras", "openrouter"):
                logger.warning(f"AI fallback: unsupported provider '{provider}' for this variant, skipping")
                return None

            from app.bot.ai_handler import generate_response_with_fallback
            from app.bot.variant_overrides import get_current_system_prompt
            custom_prompt = get_current_system_prompt()
            history = conversation.get("messages", [])[-10:]
            # Defensive: Groq/Gemini's chat API 400s on any "content" that
            # isn't a string or list of parts. Conversations persisted before
            # the 2026-10-16 fix above can still have an old {"type":
            # "sequence", ...} dict sitting in their stored history — coerce
            # it to text here too so an already-poisoned lead self-heals on
            # its next message instead of erroring until that turn ages out.
            for h in history:
                content = h.get("content")
                if isinstance(content, dict):
                    h["content"] = "\n\n".join(content.get("messages", [])) or str(content)
                elif content is not None and not isinstance(content, (str, list)):
                    h["content"] = str(content)

            # Ground the reply in real availability when the message looks
            # like it's asking for it — same heuristic used above to route
            # the control variant into the scripted flow, reused here only
            # to decide whether it's worth the lookup. Reuses the exact same
            # checker/method the scripted flow relies on, so the AI quotes
            # the same real slots instead of guessing. Never allowed to break
            # the reply: log and continue without it on any failure.
            extra_context = None
            if self.is_availability_query(message_text):
                try:
                    if from_number:
                        self.availability_checker.set_phone_number(from_number)
                    extra_context = await self.availability_checker.check_availability(message_text)
                except Exception as avail_exc:
                    logger.warning(f"AI fallback: availability lookup failed, continuing without it: {avail_exc}")

            ai_text = await generate_response_with_fallback(
                message_text, history, contact_name,
                provider=provider, model=model, custom_prompt=custom_prompt,
                extra_context=extra_context,
            )
            if not ai_text:  # every provider in the fallback chain failed
                return None

            message_lower = message_text.lower()
            if from_number and any(kw in message_lower for kw in self._AI_LINK_WORTHY_KEYWORDS):
                try:
                    from app.booking.link_tracking_router import create_tracked_link_for_phone

                    # Pre-fill date/time/people when the customer already has a
                    # reservation-type cart item (e.g. they completed the
                    # structured date/time flow earlier, then came back with a
                    # free-text question the AI ended up answering) — same
                    # ?date=&time=&people= params booking-soft.html already
                    # reads from links the deterministic flows send. cart
                    # metadata stores the date as a human string ("30 de julio
                    # 2026"), so it's re-parsed with the same parser the bot
                    # itself uses on incoming messages, rather than guessing at
                    # a format. Any failure here just falls back to a plain
                    # personalized link — never blocks the AI's reply.
                    dest = "/booking"
                    try:
                        cart_items = await self.cart_manager.get_cart(from_number)
                        reservation_item = next(
                            (it for it in reversed(cart_items) if it.item_type == "reservation"), None
                        )
                        if reservation_item:
                            item_meta = reservation_item.metadata or {}
                            cart_date, cart_time, capacity = item_meta.get("date"), item_meta.get("time"), item_meta.get("capacity")
                            if cart_date and cart_time and capacity:
                                parsed_date = self._parse_reservation_date(str(cart_date).lower())
                                if parsed_date:
                                    date_iso = parsed_date["date_obj"].strftime("%Y-%m-%d")
                                    dest = f"/booking?date={date_iso}&time={cart_time}&people={capacity}"
                    except Exception as e:
                        logger.warning(f"AI fallback: could not read cart for link pre-fill ({from_number}): {e}")

                    tracked = create_tracked_link_for_phone(from_number, contact_name or "", dest=dest)
                    link_url = tracked.get("url")
                    if link_url:
                        ai_text = f"{ai_text}\n\n⚡ Reserva directo aquí 👉 {link_url}"
                except Exception as e:
                    logger.warning(f"AI fallback: tracked link creation failed for {from_number}: {e}")

            return ai_text
        except Exception as e:
            logger.warning(f"AI fallback failed, using main menu instead: {e}")
            return None

    async def _try_agentic_ai(
        self, message_text: str, conversation: dict, contact_name: str, language: str, from_number: str,
    ) -> Optional[str]:
        """Agentic counterpart to _try_ai_fallback() above — for variants
        with bot_ab_variants.agentic_tools=TRUE only (see
        variant_overrides.get_current_agentic_tools() and
        app/bot/ai_tools.py). The AI gets real tool-calling (reservations,
        cart, availability, human handoff) instead of being a last-resort
        fallback after the scripted dispatch chain.

        As of this writing this method exists but is NOT yet wired into
        _process_message_impl()'s dispatch — that's a deliberate next step
        (plan Hito 2), done only after this is verified standalone with a
        test harness, never live traffic. Calling it directly is how that
        verification happens.

        Unlike _try_ai_fallback, this never pre-fetches availability as
        extra_context — the model calls check_availability itself as a tool
        when it actually needs it. Returns None (same safety net as
        _try_ai_fallback) whenever no model is configured, the language
        isn't Spanish, or the call fails for any reason — must never be
        able to break the bot, only enrich/replace its reply.
        """
        if language != "es":
            return None
        try:
            from app.bot.variant_overrides import get_current_ai_model
            picked = get_current_ai_model()
            if not picked:
                return None
            provider, model = picked

            from app.bot.ai_handler import generate_response_with_fallback
            from app.bot.variant_overrides import get_current_system_prompt
            custom_prompt = get_current_system_prompt()
            history = conversation.get("messages", [])[-10:]
            # Same defensive coercion as _try_ai_fallback — see its comment.
            for h in history:
                content = h.get("content")
                if isinstance(content, dict):
                    h["content"] = "\n\n".join(content.get("messages", [])) or str(content)
                elif content is not None and not isinstance(content, (str, list)):
                    h["content"] = str(content)

            tool_context = {
                "cm": self,
                "phone_number": from_number,
                "contact_name": contact_name,
                "language": language,
            }
            ai_text = await generate_response_with_fallback(
                message_text, history, contact_name,
                provider=provider, model=model, custom_prompt=custom_prompt,
                agentic=True, tool_context=tool_context,
            )
            if not ai_text:  # every provider in the fallback chain failed
                return None
            return ai_text
        except Exception as e:
            logger.warning(f"Agentic AI failed, falling back to scripted chain: {e}")
            return None

    def _get_main_menu_message(self, language: str = "es") -> str:
        """Return the welcome menu. Tries DB-driven menu first, falls back to static."""
        _LANG_HINT = "\n\n_🌍 ¿Hablas otro idioma? Escribe *\"inglés\"* o *\"português\"*_"

        # 1. DB-driven menu (show_in_menu toggles, hint already appended inside)
        try:
            from app.booking.bot_config_router import build_main_menu_text
            menu = build_main_menu_text(language)
            if menu:
                return menu
        except Exception:
            pass

        # 2. Static fallback — respect operator show/hide settings
        try:
            from app.booking.operator_settings import get_menu_settings
            ms = get_menu_settings()
            show_exp   = ms.get("show_experiencias", True)
            show_aloj  = ms.get("show_alojamientos", True)
            show_packs = ms.get("show_packs", True)
        except Exception:
            show_exp = show_aloj = show_packs = True

        if show_exp and show_aloj and show_packs:
            text = get_text("main_menu", language)
            if language == "es":
                text += _LANG_HINT
            return text

        if language != "es":
            return get_text("main_menu", language)

        # Dynamic Spanish menu when some sections are hidden
        lines = [
            "🥬 ¡Ahoy, grumete! ⚓", "",
            "Soy *Popeye el Marino*, cabo segundo del *HotBoat Chile* 🚤🔥", "",
            "Puedes preguntarme por:", "",
            "1️⃣ *Disponibilidad y horarios HotBoat*", "",
            "2️⃣ *Precios por persona HotBoat*", "",
            "3️⃣ *Características Experiencia HotBoat*", "",
            "4️⃣ *Extras HotBoat (toallas, videos, tablas, etc.)*", "",
            "5️⃣ *Ubicación y Reseñas HotBoat*",
        ]
        next_num = 6
        if show_aloj:
            lines += ["", f"{next_num}️⃣ *Alojamientos Pucón (Domos · Cabañas · Hostal)*"]
            next_num += 1
        if show_exp:
            lines += ["", f"{next_num}️⃣ *Otras Experiencias Pucón (Rafting, cabalgatas, velerismo)*"]
            next_num += 1
        if show_packs:
            lines += ["", f"{next_num}️⃣ *Packs Completos Pucón (Romántico · Familiar · Amigos · Arma tu Pack)*"]
            next_num += 1
        lines += [
            "",
            f"Si prefieres hablar con el *Capitán Tomás*, escribe *\"Llamar a Tomás\"*, *\"Ayuda\"*, o simplemente *{next_num}️⃣* 👨‍✈️🌿",
            "", "¿Listo para zarpar, grumete? ⛵", "", "*¿Qué número eliges?*",
        ]
        return "\n".join(lines) + _LANG_HINT

    def _get_main_menu_message_LEGACY(self, language: str = "es") -> str:
        """Legacy version kept for reference — no longer called."""
        try:
            from app.booking.operator_settings import get_menu_settings
            ms = get_menu_settings()
            show_exp   = ms.get("show_experiencias", True)
            show_aloj  = ms.get("show_alojamientos", True)
            show_packs = ms.get("show_packs", True)
        except Exception:
            show_exp = show_aloj = show_packs = True

        if show_exp and show_aloj and show_packs:
            return get_text("main_menu", language)

        if language != "es":
            return get_text("main_menu", language)

        lines = [
            "🥬 ¡Ahoy, grumete! ⚓",
            "",
            "Soy *Popeye el Marino*, cabo segundo del *HotBoat Chile* 🚤🔥",
            "",
            "Puedes preguntarme por:",
            "",
            "1️⃣ *Disponibilidad y horarios HotBoat*",
            "",
            "2️⃣ *Precios por persona HotBoat*",
            "",
            "3️⃣ *Características Experiencia HotBoat*",
            "",
            "4️⃣ *Extras HotBoat (toallas, videos, tablas, etc.)*",
            "",
            "5️⃣ *Ubicación y Reseñas HotBoat*",
        ]
        next_num = 6
        if show_aloj:
            lines += ["", f"{next_num}️⃣ *Alojamientos Pucón (Domos · Cabañas · Hostal)*"]
            next_num += 1
        capitan_num = next_num
        lines += [
            "",
            f"Si prefieres hablar con el *Capitán Tomás*, escribe *\"Llamar a Tomás\"*, *\"Ayuda\"*, o simplemente *{capitan_num}️⃣* 👨‍✈️🌿",
            "",
            "¿Listo para zarpar, grumete? ⛵",
            "",
            "*¿Qué número eliges?*",
        ]
        return "\n".join(lines)
    
    def _is_greeting_message(self, message: str) -> bool:
        """
        Check if message is a greeting or first contact
        
        Args:
            message: User message
        
        Returns:
            True if message is a greeting
        """
        message_lower = message.lower().strip()
        greetings = [
            "hola", "hi", "hey", "hello", "buenos días", "buenas tardes", 
            "buenas noches", "buen día", "saludos", "qué tal", "que tal",
            "ahoy", "buen día", "día", "hey", "hi", "buenas"
        ]
        
        # Check if message is just a greeting
        if message_lower in greetings:
            return True
        
        # Check if message starts with a greeting
        for greeting in greetings:
            if message_lower.startswith(greeting):
                return True
        
        return False
    
    def _is_thanks_message(self, message: str) -> bool:
        """Return True when user sends a gratitude message."""
        if not message:
            return False
        message_lower = message.lower().strip()
        thanks_patterns = [
            r"\bmuchas gracias\b",
            r"\bmil gracias\b",
            r"\bgracias\b",
            r"\bthank you\b",
            r"\bthanks\b",
            r"\bthx\b",
            r"\bty\b",
            r"\bobrigad[ao]\b",
            r"\bobg\b",
            r"\bvaleu\b",
            r"\bvale\b",
        ]
        return any(re.search(pattern, message_lower) for pattern in thanks_patterns)
    
    def _is_menu_request(self, message: str) -> bool:
        """Return True when user wants to return to main menu."""
        if not message:
            return False
        message_lower = message.lower().strip()
        # Remove accents for matching
        message_normalized = unicodedata.normalize('NFD', message_lower)
        message_normalized = ''.join(c for c in message_normalized if unicodedata.category(c) != 'Mn')
        
        menu_patterns = [
            r"^menu$",
            r"^menú$",
            r"^menu$",  # normalized
            r"^volver al menu",
            r"^volver al menú",
            r"^volver menu",
            r"^volver menú",
            r"^main menu$",
            r"^back to menu$",
            r"^voltar ao menu",
            r"^menu principal",
            r"^menú principal",
        ]
        return any(re.search(pattern, message_normalized) for pattern in menu_patterns)
    
    def _is_first_message(self, conversation: dict) -> bool:
        """
        Check if this is the first message in the conversation.
        We check BEFORE adding the new message, so we look for empty history.
        """
        messages = conversation.get("messages", [])
        
        # If no messages in history, it's definitely the first
        if len(messages) == 0:
            return True
        
        # Count only user messages (not bot responses)
        user_messages = [msg for msg in messages if msg.get("role") == "user"]
        
        # If no user messages yet (only bot responses or empty), it's the first user message
        return len(user_messages) == 0
    
    def _cart_needs_reservation_message(self, conversation: dict) -> str:
        """Return a localized message explaining that a reservation is required."""
        language = conversation.get("metadata", {}).get("language", "es")
        return get_text("cart_needs_reservation", language)
    
    async def _require_reservation_for_extras(self, phone_number: str, conversation: dict) -> Optional[str]:
        """
        Ensure there is a reservation in the cart before allowing extras.
        Returns a localized message if reservation is missing, otherwise None.
        """
        cart = await self.cart_manager.get_cart(phone_number)
        has_reservation = any(item.item_type == "reservation" for item in cart)
        
        if has_reservation:
            return None
        
        metadata = conversation.setdefault("metadata", {})
        metadata["awaiting_extra_selection"] = False
        metadata.pop("awaiting_ice_cream_flavor", None)
        metadata.pop("pending_ice_cream_quantity", None)
        metadata.pop("pending_extras", None)
        
        return self._cart_needs_reservation_message(conversation)

    def _infer_language_from_free_text(self, message: str) -> Optional[str]:
        """
        Infer language from first-message ad variants without explicit "english"/"portugues".
        """
        txt = self._normalize_text(message or "")
        if not txt:
            return None

        en_phrases = (
            "i want more information",
            "i want information",
            "more information",
            "can i get more information",
            "i would like more information",
            "hello i want",
            "hi i want",
        )
        if any(p in txt for p in en_phrases):
            return "en"

        pt_phrases = (
            "quero mais informacao",
            "quero mais informacoes",
            "quero informacao",
            "ola quero",
        )
        if any(p in txt for p in pt_phrases):
            return "pt"

        return None
    
    def _switch_language(self, conversation: dict, language_code: str) -> str:
        """Set the conversation language and return confirmation + menu."""
        metadata = conversation.setdefault("metadata", {})
        metadata["language"] = language_code
        metadata["language_selected"] = True
        # Persist so the choice survives server restarts
        phone = conversation.get("phone")
        if phone:
            try:
                save_lead_language(phone, language_code)
            except Exception:
                pass
        confirmation = get_text("language_changed", language_code)
        menu = self._get_main_menu_message(language_code)
        return f"{confirmation}\n\n{menu}"
    
    def _language_not_supported_response(self, conversation: dict) -> str:
        """Return a localized message when user requests an unsupported language."""
        language = conversation.get("metadata", {}).get("language", "es")
        return get_text("language_not_supported", language)
    
    def _schedule_conversation_summary_email(self, phone_number: str, conversation: dict) -> None:
        """
        Schedule an email with the conversation transcript 1 minute after it starts.
        Avoid scheduling if already sent or if no notification recipients exist.
        """
        metadata = conversation.setdefault("metadata", {})
        if metadata.get("summary_email_scheduled") or metadata.get("summary_email_sent"):
            return
        if not self.notification_email_recipients:
            return
        
        try:
            task = asyncio.create_task(self._send_conversation_summary_email(phone_number))
            self.conversation_summary_tasks[phone_number] = task
            metadata["summary_email_scheduled"] = True
            metadata["summary_email_delay_seconds"] = 60
        except RuntimeError as exc:
            logger.warning(f"Could not schedule conversation summary email: {exc}")
    
    def _format_conversation_transcript(self, conversation: dict) -> str:
        """Build a plain-text transcript combining user and Popeye messages."""
        lines = []
        customer_name = conversation.get("name") or "Cliente"
        phone_number = conversation.get("phone") or "N/A"
        started_at = conversation.get("created_at", "Sin registro")
        lines.append(f"📞 Cliente: {customer_name} (+{phone_number})")
        lines.append(f"🕒 Inicio de la conversación: {started_at}")
        lines.append("")
        
        messages = conversation.get("messages", [])
        if not messages:
            lines.append("Sin mensajes registrados.")
            return "\n".join(lines)
        
        for msg in messages:
            role = msg.get("role", "")
            speaker = "Cliente" if role == "user" else "Popeye"
            timestamp = msg.get("timestamp", "")
            content = msg.get("content", "").strip()
            lines.append(f"[{timestamp}] {speaker}: {content}")
        
        return "\n".join(lines)
    
    async def _send_incoming_message_email(
        self,
        contact_name: str,
        phone_number: str,
        message_text: str,
        message_id: Optional[str] = None
    ) -> None:
        """Send an immediate email notification for each inbound user message."""
        try:
            customer_name = contact_name or "Cliente HotBoat"
            subject = f"Nuevo mensaje de {customer_name} (+{phone_number})"
            timestamp = datetime.now(CHILE_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
            
            body_lines = [
                f"📞 Cliente: {customer_name} (+{phone_number})",
                f"🕒 Recibido: {timestamp}",
                "",
                "Mensaje:",
                self._format_plain_text(message_text or "(sin texto)"),
            ]
            
            body = "\n".join(body_lines)
            await self._send_notification_email(subject, body, priority="high")
        except Exception as exc:
            logger.warning(f"Error sending incoming message email: {exc}")
            import traceback
            traceback.print_exc()
    
    async def _send_conversation_summary_email(self, phone_number: str) -> None:
        """
        Wait the configured delay, then email the conversation transcript.
        """
        try:
            await asyncio.sleep(60)
            conversation = self.conversations.get(phone_number)
            if not conversation:
                return
            metadata = conversation.setdefault("metadata", {})
            if metadata.get("summary_email_sent"):
                return
            if not conversation.get("messages"):
                return
            
            customer_name = conversation.get("name") or "Cliente HotBoat"
            subject = f"Nuevo chat con {customer_name}"
            body = self._format_conversation_transcript(conversation)
            await self._send_notification_email(subject, body, priority="high")
            metadata["summary_email_sent"] = True
        except asyncio.CancelledError:
            logger.info(f"Conversation summary email cancelled for {phone_number}")
            raise
        except Exception as exc:
            logger.error(f"Error sending conversation summary email for {phone_number}: {exc}")
        finally:
            self.conversation_summary_tasks.pop(phone_number, None)
    
    def _contains_date(self, message: str) -> bool:
        """
        Check if message contains a date pattern (even without 'disponibilidad')
        
        Args:
            message: User message
        
        Returns:
            True if message contains a date pattern
        """
        message_lower = message.lower()
        
        # Pattern 1: "14 de febrero", "18 de noviembre"
        pattern1 = r'(\d{1,2})\s+de\s+(' + '|'.join(SPANISH_MONTHS.keys()) + r')'
        if re.search(pattern1, message_lower):
            return True
        
        # Pattern 2: "febrero 14", "noviembre 18"
        pattern2 = r'(' + '|'.join(SPANISH_MONTHS.keys()) + r')\s+(\d{1,2})'
        if re.search(pattern2, message_lower):
            return True
        
        # Pattern 3: "14 febrero"
        pattern3 = r'(\d{1,2})\s+(' + '|'.join(SPANISH_MONTHS.keys()) + r')'
        if re.search(pattern3, message_lower):
            return True
        
        # Pattern 4: "14/02", "18/11", "14-02"
        pattern4 = r'(\d{1,2})[/-](\d{1,2})'
        if re.search(pattern4, message_lower):
            return True
        
        return False
    
    def _is_in_reservation_flow(self, conversation: dict) -> bool:
        """Return True if user is mid reservation flow (date, time or party size)."""
        metadata = conversation.get("metadata", {})
        return any([
            metadata.get("awaiting_reservation_date"),
            metadata.get("awaiting_reservation_time"),
            metadata.get("awaiting_party_size"),
            metadata.get("awaiting_date_time_selection")
        ])
    
    def _should_interrupt_with_new_availability(self, message: str, conversation: dict) -> bool:
        """
        Determine if a new availability request should interrupt the current flow.
        Prioritize messages that mention 'disponibilidad' or provide a new date.
        """
        if not message:
            return False
        if not self._is_in_reservation_flow(conversation):
            return False
        message_lower = message.lower()
        if "disponibilidad" in message_lower or "disponible" in message_lower:
            return True
        return self._contains_date(message)
    
    def is_availability_query(self, message: str) -> bool:
        """
        Check if message is asking about availability.
        Now also detects dates even without keywords like 'disponibilidad'.
        """
        message_lower = message.lower()
        
        # First check: traditional keywords (including time references)
        keywords = [
            "disponibilidad", "disponible", "horario", "cuándo", "cuando",
            "fecha", "día", "reservar", "reserva", "agendar",
            "mañana", "tomorrow", "hoy", "today"  # Time references
        ]
        if any(keyword in message_lower for keyword in keywords):
            return True
        
        # Second check: if message contains a date pattern, treat it as availability query
        if self._contains_date(message):
            logger.info(f"Date pattern detected in message, treating as availability query")
            return True
        
        return False
    
    def _is_accommodation_query(self, message: str) -> bool:
        """
        Check if message is asking about accommodations
        
        Args:
            message: User message
        
        Returns:
            True if message is about accommodations
        """
        message_lower = message.lower()
        
        keywords = [
            "alojamiento", "alojamientos", "hotel", "hoteles", 
            "cabaña", "cabañas", "cabanas", "donde quedarse",
            "donde hospedarse", "hospedaje", "hostal", "domo",
            "open sky", "relikura", "donde dormir"
        ]
        
        return any(keyword in message_lower for keyword in keywords)
    
    async def _handle_cart_command(self, message: str, phone_number: str, contact_name: str, language: str = "es") -> Optional[str]:
        """
        Handle cart-related commands
        
        Args:
            message: User message
            phone_number: User's phone number
            contact_name: User's name
        
        Returns:
            Response text or None if not a cart command
        """
        import re
        message_lower = message.lower().strip()
        
        # Confirm/Checkout cart - Contact Capitán Tomás
        if any(cmd in message_lower for cmd in ["confirmar", "proceder", "pago", "proceder con pago", "proceder con el pago", "checkout", "confirmar compra", "20"]):
            cart = await self.cart_manager.get_cart(phone_number)
            
            if not cart:
                return "🛒 Tu carrito está vacío. Agrega experiencias o reserva el HotBoat primero.\n\nEscribe *Menu* para ver las opciones."
            
            # Prepare cart summary for notification
            cart_summary = self._format_cart_for_notification(cart)
            total = self.cart_manager.calculate_total(cart)
            
            # Notify Capitán Tomás
            await self._notify_capitan_tomas(
                contact_name,
                phone_number,
                cart,
                reason="cart_checkout",
                extra_info=cart_summary
            )
            
            # Confirmation message
            confirmation = f"""✅ *¡Solicitud Enviada al Capitán Tomás!*

{self.cart_manager.format_cart_message(cart)}

━━━━━━━━━━━━━━━━

👨‍✈️ *El Capitán Tomás revisará tu solicitud y te contactará pronto para:*

• Confirmar disponibilidad
• Coordinar fechas y horarios
• Procesar el pago

📲 Te responderemos a la brevedad!

🙏 *¡Gracias por elegir HotBoat Chile!*

💡 Tu carrito se mantendrá guardado. Escribe *Menu* para seguir explorando."""
            
            return confirmation
        
        # View cart
        if any(cmd in message_lower for cmd in ["carrito", "ver carrito", "mi carrito", "qué tengo"]):
            cart = await self.cart_manager.get_cart(phone_number)
            cart_message = self.cart_manager.format_cart_message(cart)
            
            # If cart has items, add options
            if cart:
                cart_message += "\n\n📋 *¿Qué deseas hacer?*\n\n"
                cart_message += "• Escribe 1-17 para agregar más extras\n"
                cart_message += "• 1️⃣8️⃣ Ver menú de extras completo\n"
                cart_message += "• 1️⃣9️⃣ Menú principal\n"
                cart_message += "• 2️⃣0️⃣ Proceder con el pago\n"
                cart_message += "• Escribe *vaciar* para vaciar el carrito\n\n"
                cart_message += "¿Qué opción eliges, grumete?"
            
            return cart_message
        
        # Clear cart
        if any(cmd in message_lower for cmd in ["vaciar", "limpiar", "borrar carrito", "eliminar todo"]):
            await self.cart_manager.clear_cart(phone_number)
            language = metadata.get("language", "es")
            return f"""🛒 *Carrito vaciado*, grumete ⚓

¿Listo para zarpar de nuevo?

{self._get_main_menu_message(language)}"""

        # Remove Reserva FLEX via text command
        if "quitar flex" in message_lower or "sacar flex" in message_lower or "remover flex" in message_lower:
            cart = await self.cart_manager.get_cart(phone_number)
            flex_index = next((i for i, item in enumerate(cart) if item.name == "Reserva FLEX (+10%)"), None)
            if flex_index is None:
                return "⚓ No tienes Reserva FLEX en tu carrito actualmente."
            
            await self.cart_manager.remove_item(phone_number, contact_name, flex_index)
            cart = await self.cart_manager.get_cart(phone_number)
            cart_message = self.cart_manager.format_cart_message(cart)
            return f"""✅ *Reserva FLEX removida del carrito*

{cart_message}

📋 *¿Qué deseas hacer ahora?*

• Escribe 1-17 para agregar más extras
• 1️⃣8️⃣ Ver menú de extras completo
• 1️⃣9️⃣ Menú principal
• 2️⃣0️⃣ Proceder con el pago
• Escribe *vaciar* para vaciar el carrito

¿Qué opción eliges, grumete?"""
        
        # Remove item
        remove_match = re.search(r'eliminar\s+(\d+)', message_lower)
        if remove_match:
            item_index = int(remove_match.group(1)) - 1  # Convert to 0-based
            cart = await self.cart_manager.get_cart(phone_number)
            if 0 <= item_index < len(cart):
                await self.cart_manager.remove_item(phone_number, contact_name, item_index)
                cart = await self.cart_manager.get_cart(phone_number)
                return f"✅ Item eliminado del carrito\n\n{self.cart_manager.format_cart_message(cart)}"
            else:
                return "❌ Número de item inválido. Usa *carrito* para ver los números."
        
        # Add extra - Check if message mentions extras (with or without action words)
        # First check if there are extra keywords in the message
        has_extra_keywords = any(word in message_lower for word in ["tabla", "jugo", "bebida", "agua", "helado", "modo", "romantico", "romántico", "velas", "letras", "pack", "video", "transporte", "toalla", "chalas", "flex", "picoteo", "cookies", "frambuesa", "poncho", "sandalias"])
        
        # Check if message has action words or just mentions extras directly
        has_action_words = any(cmd in message_lower for cmd in ["agregar", "quiero", "necesito", "dame", "pon", "agrega"])
        
        # Detect if this is a direct extras request (e.g., "1 jugo y 2 helados")
        is_direct_extras_request = False
        if has_extra_keywords and not has_action_words:
            # Check if it contains numbers (quantities) and extra keywords
            has_numbers = bool(re.search(r'\d+', message_lower))
            # Make sure it's not just a simple menu number (1-9) or just "X helados" without other context
            is_simple_menu_number = message_lower.strip() in ['1', '2', '3', '4', '5', '6', '7', '8', '9']
            # More strict check: must have number + "y" or comma (indicating multiple items)
            has_multiple_items_pattern = bool(re.search(r'\d+.*(y|,).*\d*', message_lower))
            if has_numbers and not is_simple_menu_number and has_multiple_items_pattern:
                is_direct_extras_request = True
        
        if (has_action_words and has_extra_keywords) or is_direct_extras_request:
            # If it's a direct request with numbers, try to parse multiple extras first
            if is_direct_extras_request:
                try:
                    multiple_extras_response = await self._try_parse_multiple_extras(message, phone_number, contact_name, conversation)
                    if multiple_extras_response:
                        return multiple_extras_response
                except Exception as e:
                    logger.error(f"Error in _try_parse_multiple_extras: {e}")
                    import traceback
                    traceback.print_exc()
                    # Continue to try single item parsing
            
            # Check for special cases that need clarification
            if "helado" in message_lower and not any(flavor in message_lower for flavor in ["cookies", "cream", "frambuesa", "chocolate"]):
                # Extract quantity if present
                quantity_match = re.search(r'(\d+)\s*helado', message_lower)
                quantity = int(quantity_match.group(1)) if quantity_match else 1
                
                # Ask for ice cream flavor
                conversation["metadata"]["awaiting_ice_cream_flavor"] = True
                conversation["metadata"]["pending_ice_cream_quantity"] = quantity
                
                quantity_text = f"los {quantity} helados" if quantity > 1 else "el helado"
                return f"""🍦 *Tenemos 2 sabores de helado:*

1️⃣ Cookies & Cream 🍪
2️⃣ Frambuesa a la Crema con Chocolate Belga 🍫

Precio: $3,500 c/u

¿Cuál sabor prefieres para {quantity_text}? (escribe el número) 🚤"""
            
            extra_item = self.cart_manager.parse_extra_from_message(message)
            if extra_item:
                warning_message = await self._require_reservation_for_extras(phone_number, conversation)
                if warning_message:
                    return warning_message
                
                await self.cart_manager.add_item(phone_number, contact_name, extra_item)
                cart = await self.cart_manager.get_cart(phone_number)
                return (
                    f"✅ *{extra_item.name} agregado al carrito*\n\n"
                    f"{self.cart_manager.format_cart_message(cart)}\n\n"
                    "📋 *¿Qué deseas hacer?*\n\n"
                    "• Escribe 1-17 para agregar más extras\n"
                    "• 1️⃣8️⃣ Ver menú de extras completo\n"
                    "• 1️⃣9️⃣ Menú principal\n"
                    "• 2️⃣0️⃣ Proceder con el pago\n"
                    "• Escribe *vaciar* para vaciar el carrito\n\n"
                    "¿Qué opción eliges, grumete?"
                )
            else:
                # Try to use AI to understand what they want
                conversation = await self.get_conversation(phone_number, contact_name)
                ai_response = await self._try_parse_extra_with_ai(message, phone_number, contact_name, conversation)
                if ai_response:
                    return ai_response
                
                # User tried to add something but we didn't recognize it
                return """❌ *No reconocí ese extra*, grumete ⚓

¿Qué te gustaría hacer?

1️⃣ Ver todos los extras disponibles
2️⃣ Proceder con el pago (sin agregar más)
3️⃣ Vaciar el carrito

Escribe el número que prefieras 🚤"""
        
        # Show cart with options (don't auto-confirm, let user choose)
        if any(cmd in message_lower for cmd in ["confirmar", "confirmo", "pagar", "comprar", "finalizar"]):
            cart = await self.cart_manager.get_cart(phone_number)
            if not cart:
                return "🛒 Tu carrito está vacío. Agrega items antes de confirmar."
            
            # Check if reservation exists
            has_reservation = any(item.item_type == "reservation" for item in cart)
            if not has_reservation:
                return self._cart_needs_reservation_message(conversation)
            
            # Show cart with options (don't auto-confirm)
            return self._format_cart_with_flex_options(cart, language)

        # Add reservation (if user specifies date and time after checking availability)
        # This will be handled when user confirms a specific slot
        if self._is_reservation_confirm(message_lower):
            # Try to parse reservation from message
            reservation_item = await self._parse_reservation_from_message(message, phone_number)
            if reservation_item:
                await self._add_reservation_with_flex(phone_number, contact_name, reservation_item)
                cart = await self.cart_manager.get_cart(phone_number)
                return self._format_cart_with_flex_options(cart, language)
        
        return None
    
    async def _add_reservation_with_flex(self, phone_number: str, contact_name: str, reservation_item):
        """
        Agrega una reserva al carrito e incluye automáticamente la opción Reserva FLEX
        """
        # Agregar la reserva
        await self.cart_manager.add_item(phone_number, contact_name, reservation_item)
        
        # Auto-assign priority 1 when adding reservation to cart
        await self._auto_set_priority_high(phone_number, "Agregó reserva al carrito")

        # Verificar si ya existe un FLEX en el carrito
        cart = await self.cart_manager.get_cart(phone_number)
        has_flex = any(item.name == "Reserva FLEX (+10%)" for item in cart)
        
        # Agregar Reserva FLEX automáticamente solo si no existe ya
        if not has_flex:
            flex_item = self.cart_manager.parse_extra_from_message("reserva flex")
            if flex_item:
                await self.cart_manager.add_item(phone_number, contact_name, flex_item)
                logger.info(f"Reserva FLEX agregada automáticamente para {phone_number}")
        else:
            logger.info(f"Reserva FLEX ya existe en el carrito de {phone_number}, no se agrega duplicado")
    
    def _format_cart_with_flex_options(self, cart: list, language: str = "es") -> str:
        """Format cart with post-add action options."""
        cart_message = self.cart_manager.format_cart_message(cart, language)
        has_flex = any(item.name == "Reserva FLEX (+10%)" for item in cart)
        key = "cart_added_flex" if has_flex else "cart_added"
        return get_text(key, language).format(cart_message=cart_message)

    async def _build_cart_confirmation(self, cart: list, contact_name: str, phone_number: str, language: str = "es") -> str:
        """Build a reservation confirmation message from cart contents."""
        _L = {
            "es": {"header": "✅ *Solicitud de Reserva Recibida*", "details": "📅 *Detalles de tu Solicitud:*",
                   "date": "Fecha", "time": "Horario", "people": "Personas",
                   "extras": "✨ *Extras solicitados:*", "total": "💰 *Total estimado: ${total:,}*",
                   "pay_link": "💳 *Paga tu reserva aquí:*",
                   "captain": "📞 *El Capitán Tomás se comunicará contigo pronto para coordinar el pago* 👨‍✈️",
                   "info": "Por mientras, envíanos tu *email* y *nombre completo* por favor 📝",
                   "thanks": "¡Gracias por elegir HotBoat! 🚤🌊"},
            "en": {"header": "✅ *Reservation Request Received*", "details": "📅 *Booking Details:*",
                   "date": "Date", "time": "Time", "people": "People",
                   "extras": "✨ *Requested extras:*", "total": "💰 *Estimated total: ${total:,}*",
                   "pay_link": "💳 *Pay for your reservation here:*",
                   "captain": "📞 *Captain Tomás will contact you soon to coordinate payment* \U0001f468‍✈️",
                   "info": "In the meantime, please send us your *email* and *full name* 📝",
                   "thanks": "Thanks for choosing HotBoat! 🚤🌊"},
            "pt": {"header": "✅ *Solicitação de Reserva Recebida*", "details": "📅 *Detalhes da sua Solicitação:*",
                   "date": "Data", "time": "Horário", "people": "Pessoas",
                   "extras": "✨ *Extras solicitados:*", "total": "💰 *Total estimado: ${total:,}*",
                   "pay_link": "💳 *Pague sua reserva aqui:*",
                   "captain": "📞 *O Capitão Tomás entrará em contato em breve para coordenar o pagamento* \U0001f468‍✈️",
                   "info": "Enquanto isso, envie-nos seu *email* e *nome completo* por favor 📝",
                   "thanks": "Obrigado por escolher HotBoat! 🚤🌊"},
        }
        lb = _L.get(language) or _L["es"]
        total = self.cart_manager.calculate_total(cart)
        reservation = next((item for item in cart if item.item_type == "reservation"), None)
        msg = lb["header"] + "\n\n"
        msg += lb["details"] + "\n"
        if reservation:
            msg += f"   {lb['date']}: {reservation.metadata.get('date')}\n"
            msg += f"   {lb['time']}: {reservation.metadata.get('time')}\n"
            msg += f"   {lb['people']}: {reservation.quantity}\n\n"
        extras = [item for item in cart if item.item_type == "extra"]
        if extras:
            msg += lb["extras"] + "\n"
            for item in extras:
                msg += f"   • {item.name}\n"
            msg += "\n"
        msg += lb["total"].format(total=total) + "\n\n"
        payment_url = None
        try:
            from app.payment.woocommerce import create_order
            fecha_res = reservation.metadata.get('date') if reservation else None
            order = await create_order(
                reservation_id=0, nombre=contact_name, telefono=phone_number, email=None,
                monto_reserva=total, monto_extras=0, fecha=fecha_res,
                num_personas=reservation.quantity if reservation else None,
            )
            payment_url = order.get("payment_url")
        except Exception as _pe:
            logger.warning(f"WooCommerce payment link skip: {_pe}")
        if payment_url:
            msg += f"{lb['pay_link']}\n{payment_url}\n\n"
            msg += lb["thanks"]
        else:
            msg += lb["captain"] + "\n\n"
            msg += lb["info"] + "\n\n"
            msg += lb["thanks"]
        return msg

    async def _is_cart_option_selection(self, message: str, phone_number: str, conversation: dict = None) -> bool:
        """
        Check if user is selecting a cart option (1-4 when Reserva FLEX present, 1-3 otherwise)
        Only returns True if the cart is not empty AND we're not awaiting other inputs
        """
        # If we're awaiting other inputs, this is NOT a cart option
        if conversation and conversation.get("metadata", {}).get("awaiting_extra_selection"):
            logger.info("Not a cart option: awaiting_extra_selection is True")
            return False
        if conversation and conversation.get("metadata", {}).get("awaiting_ice_cream_flavor"):
            return False
        if conversation and conversation.get("metadata", {}).get("awaiting_party_size"):
            return False
        
        # CRITICAL: If user just requested main menu, numbers are menu options, NOT cart options
        metadata = conversation.get("metadata", {}) if conversation else {}
        last_messages = conversation.get("messages", [])[-2:] if conversation else []
        
        # Check if the last bot message was the main menu
        for msg in reversed(last_messages):
            if msg.get("role") == "assistant":
                content = msg.get("content", "")
                # If the last message contains main menu options, prioritize menu interpretation
                # Check for the updated menu text or the closing phrase
                if "1️⃣ *Disponibilidad y horarios HotBoat*" in content or "¿Qué número eliges?*" in content or "Which number do you choose?" in content or "Qual número você escolhe?" in content:
                    logger.info("Not a cart option: user just saw main menu")
                    return False
                break
            
        message_stripped = message.strip()
        cart = await self.cart_manager.get_cart(phone_number)
        if len(cart) == 0:
            return False
        
        # Check if Reserva FLEX is in cart to determine valid options
        has_flex = any(item.name == "Reserva FLEX (+10%)" for item in cart)
        
        if has_flex:
            return message_stripped in ['1', '2', '3', '4']
        else:
            return message_stripped in ['1', '2', '3']
    
    async def _handle_cart_option_selection(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """
        Handle cart option selection (1-4 when Reserva FLEX present, 1-3 otherwise)
        
        Args:
            message: User's message
            phone_number: User's phone number
            contact_name: User's name
            conversation: Conversation context
        
        Returns:
            Response message
        """
        option = message.strip()
        language = conversation.get("metadata", {}).get("language", "es")
        cart = await self.cart_manager.get_cart(phone_number)
        has_flex = any(item.name == "Reserva FLEX (+10%)" for item in cart)
        
        # Si hay Reserva FLEX, las opciones son diferentes
        if has_flex:
            if option == '1':
                # Option 1: Agregar más extras
                conversation["metadata"]["awaiting_extra_selection"] = True
                return self.faq_handler.get_response("extras", language)
            
            elif option == '2':
                # Option 2: Proceder con el pago
                pass  # Continúa al código de pago abajo
            
            elif option == '3':
                # Option 3: Quitar Reserva FLEX
                # Buscar el índice de Reserva FLEX en el carrito
                flex_index = next((i for i, item in enumerate(cart) if item.name == "Reserva FLEX (+10%)"), None)
                if flex_index is not None:
                    await self.cart_manager.remove_item(phone_number, contact_name, flex_index)
                    cart = await self.cart_manager.get_cart(phone_number)
                    cart_message = self.cart_manager.format_cart_message(cart)
                    return f"""✅ *Reserva FLEX removida del carrito*

{cart_message}

📋 *¿Qué deseas hacer ahora?*

• Escribe 1-17 para agregar más extras
• 1️⃣8️⃣ Ver menú de extras completo
• 1️⃣9️⃣ Menú principal
• 2️⃣0️⃣ Proceder con el pago
• Escribe *vaciar* para vaciar el carrito

¿Qué opción eliges, grumete?"""
            
            elif option == '4':
                # Option 4: Vaciar el carrito
                await self.cart_manager.clear_cart(phone_number)
                language = metadata.get("language", "es")
                return f"""🛒 *Carrito vaciado*, grumete ⚓

¿Listo para zarpar de nuevo?

{self._get_main_menu_message(language)}"""
        
        else:
            # Sin Reserva FLEX, opciones normales (1-3)
            if option == '1':
                # Option 1: Agregar un extra - mostrar menú con números
                conversation["metadata"]["awaiting_extra_selection"] = True
                return self.faq_handler.get_response("extras", language)
            
            elif option == '3':
                # Option 3: Vaciar el carrito
                await self.cart_manager.clear_cart(phone_number)
                language = metadata.get("language", "es")
                return f"""🛒 *Carrito vaciado*, grumete ⚓

¿Listo para zarpar de nuevo?

{self._get_main_menu_message(language)}"""
            
            # Option 2: Proceder con el pago (aplica para ambos casos)
        
        if option == '2':
            # Proceder con el pago
            if not cart:
                return "🛒 Tu carrito está vacío. Agrega items antes de confirmar."
            
            # Check if reservation exists
            has_reservation = any(item.item_type == "reservation" for item in cart)
            if not has_reservation:
                return self._cart_needs_reservation_message(conversation)
            
            total = self.cart_manager.calculate_total(cart)
            reservation = next((item for item in cart if item.item_type == "reservation"), None)
            
            confirm_message = "✅ *Solicitud de Reserva Recibida*\n\n"
            confirm_message += f"📅 *Detalles de tu Solicitud:*\n"
            confirm_message += f"   Fecha: {reservation.metadata.get('date')}\n"
            confirm_message += f"   Horario: {reservation.metadata.get('time')}\n"
            confirm_message += f"   Personas: {reservation.quantity}\n\n"
            
            if len(cart) > 1:
                confirm_message += f"✨ *Extras solicitados:*\n"
                for item in cart:
                    if item.item_type == "extra":
                        confirm_message += f"   • {item.name}\n"
                confirm_message += "\n"
            
            confirm_message += f"💰 *Total estimado: ${total:,}*\n\n"
            confirm_message += f"📞 *El Capitán Tomás se comunicará contigo pronto por WhatsApp o teléfono para confirmar tu reserva y coordinar el pago* 👨‍✈️\n\n"
            confirm_message += f"Por mientras, envíanos tu *email* y *nombre completo* por favor 📝\n\n"
            confirm_message += f"¡Gracias por elegir HotBoat! 🚤🌊"
            
            notification_cart = list(cart)
            asyncio.create_task(
                self._notify_capitan_tomas(contact_name, phone_number, notification_cart, reason="reservation")
            )
            
            # Clear cart after confirmation
            await self.cart_manager.clear_cart(phone_number)
            
            return confirm_message
        
        return "No entendí esa opción. Por favor elige las opciones indicadas."
    
    async def _is_confirming_reservation_from_availability(self, message: str, conversation: dict) -> bool:
        """
        Check if user is confirming a reservation after seeing availability
        """
        message_lower = message.lower().strip()
        
        # Confirmation keywords
        confirmation_words = ['si', 'sí', 'claro', 'dale', 'ok', 'okay', 'confirmo', 'confirmar', 'hagamosla', 'hagámosla', 'yes']
        
        if message_lower not in confirmation_words:
            return False
        
        # Check if recent messages show availability was checked
        if not conversation or not conversation.get("messages"):
            return False
        
        recent_messages = conversation["messages"][-5:]  # Check last 5 messages
        
        for msg in reversed(recent_messages):
            if msg.get("role") == "assistant":
                content = msg.get("content", "").lower()
                # Check if the message contains availability info and reservation intent
                if ("disponibilidad" in content or "precio" in content) and ("personas" in content) and ("reserva" in content or "hacer" in content or "decides" in content):
                    return True
        
        return False
    
    async def _handle_reservation_confirmation(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """
        Handle user confirming a reservation after seeing availability
        Extract reservation details from recent conversation
        """
        try:
            # Look for reservation details in recent messages
            recent_messages = conversation["messages"][-10:]  # Check last 10 messages
            
            date = None
            time = None
            party_size = None
            children_count = 0

            # Look for "martes a las 16 para 3 personas" pattern, or the newer
            # "para 2 adultos, 3 niños" phrasing, in user messages
            for msg in reversed(recent_messages):
                content = msg.get("content", "")

                # Look for "martes a las 16 para 3 personas" pattern in user messages
                if msg.get("role") == "user":
                    # Try to extract date/time/party size
                    match = re.search(
                        r'(lunes|martes|miércoles|miercoles|jueves|viernes|sábado|sabado|domingo)\s+a\s+las\s+(\d{1,2})\s+para\s+'
                        r'((?:\d+\s*adult[oa]?s?(?:\s*(?:y|,)\s*\d+\s*ni[ñn][oa]s?)?)|(?:\d+\s*personas?))',
                        content.lower(),
                    )
                    if match:
                        day_name = match.group(1)
                        hour = int(match.group(2))
                        parsed = self._parse_party_size(match.group(3))
                        if not parsed:
                            continue
                        adults, children_count = parsed
                        party_size = adults + children_count

                        # Calculate date from day name
                        from datetime import datetime, timedelta
                        import pytz
                        
                        CHILE_TZ = pytz.timezone('America/Santiago')
                        now = datetime.now(CHILE_TZ)
                        
                        spanish_days = {
                            'lunes': 0, 'martes': 1, 'miercoles': 2, 'miércoles': 2,
                            'jueves': 3, 'viernes': 4, 'sabado': 5, 'sábado': 5,
                            'domingo': 6
                        }
                        
                        target_dow = spanish_days.get(day_name)
                        if target_dow is not None:
                            current_dow = now.weekday()
                            days_ahead = target_dow - current_dow
                            if days_ahead <= 0:
                                days_ahead += 7
                            target_date = (now + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
                            
                            spanish_months = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
                                             'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']
                            date = f"{target_date.day} de {spanish_months[target_date.month - 1]} {target_date.year}"
                            
                            # Convert hour to operating hours
                            if hour == 16:
                                hour = 15
                            elif hour == 10:
                                hour = 9
                            elif hour in [9, 12, 15, 18, 21]:
                                pass
                            else:
                                available_slots = [9, 12, 15, 18, 21]
                                hour = min(available_slots, key=lambda x: abs(x - hour))
                            
                            time = f"{hour:02d}:00"
                            break
            
            if not date or not time or not party_size:
                return "No pude encontrar los detalles de la reserva. Por favor, dime la fecha, hora y número de personas nuevamente. Por ejemplo: 'El martes a las 16 para 3 personas' 🚤"
            
            # Validate minimum 4 hours advance booking
            from datetime import datetime
            import pytz
            
            CHILE_TZ = pytz.timezone('America/Santiago')
            now = datetime.now(CHILE_TZ)
            
            # Parse the reservation datetime
            hour = int(time.split(':')[0])
            reservation_datetime = target_date.replace(hour=hour, minute=0, second=0, microsecond=0)
            
            too_soon, hours_ahead = is_reservation_too_soon(reservation_datetime, now)
            if too_soon:
                from app.booking.operator_settings import get_min_advance_hours
                min_hours = int(get_min_advance_hours())
                logger.info(f"Reservation too soon: {hours_ahead:.1f} hours ahead (minimum {min_hours} hours required)")
                return f"""⏰ *Lo siento, grumete*

Las reservas deben hacerse con un mínimo de *{min_hours} horas de anticipación*.

Tu horario solicitado es en {hours_ahead:.1f} horas, necesitas reservar para más adelante.

Por favor, elige un horario con al menos {min_hours} horas de anticipación 🚤"""
            
            # Create reservation item
            reservation_item = self.cart_manager.create_reservation_item(
                date=date,
                time=time,
                capacity=party_size,
                children=children_count
            )

            # Add to cart with Reserva FLEX
            await self._add_reservation_with_flex(phone_number, contact_name, reservation_item)
            cart = await self.cart_manager.get_cart(phone_number)
            language = conversation.get("metadata", {}).get("language", "es")
            return self._format_cart_with_flex_options(cart, language)

        except Exception as e:
            logger.error(f"Error handling reservation confirmation: {e}")
            import traceback
            traceback.print_exc()
            language = conversation.get("metadata", {}).get("language", "es")
            return get_text("reservation_processing_error", language)
    
    async def _try_parse_date_time_only(self, message: str, conversation: dict = None) -> Optional[dict]:
        """
        Try to parse date and time from message (WITHOUT party size)
        Returns dict with 'date' and 'time' if found
        """
        try:
            from datetime import datetime, timedelta
            import pytz
            
            message_lower = message.lower().strip()
            
            # Skip if message includes party size
            if 'persona' in message_lower or any(str(i) in message_lower and ('para' in message_lower or 'somos' in message_lower) for i in range(2, 8)):
                return None
            
            # Check if message contains date/time pattern
            if not (
                'a las' in message_lower
                or any(day in message_lower for day in ['lunes', 'martes', 'miércoles', 'miercoles', 'jueves', 'viernes', 'sábado', 'sabado', 'domingo'])
                or any(month in message_lower for month in ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre'])
                or re.search(r'\d{1,2}[:h]\d{0,2}', message_lower)
            ):
                return None
            
            CHILE_TZ = pytz.timezone('America/Santiago')
            now = datetime.now(CHILE_TZ)
            
            spanish_days = {
                'lunes': 0, 'martes': 1, 'miercoles': 2, 'miércoles': 2,
                'jueves': 3, 'viernes': 4, 'sabado': 5, 'sábado': 5,
                'domingo': 6
            }
            
            day_names_pattern = '(lunes|martes|miércoles|miercoles|jueves|viernes|sábado|sabado|domingo)'
            month_names_pattern = '(' + '|'.join(SPANISH_MONTHS.keys()) + ')'
            available_slots = [9, 12, 15, 18, 21]
            
            def normalize_hour(hour_value: int) -> int:
                if hour_value < available_slots[0]:
                    return available_slots[0]
                if hour_value > available_slots[-1]:
                    return available_slots[-1]
                if hour_value not in available_slots:
                    return min(available_slots, key=lambda x: abs(x - hour_value))
                return hour_value
            
            def resolve_date(day: Optional[int] = None, month: Optional[Union[int, str]] = None, day_name: Optional[str] = None):
                month_int = None
                if isinstance(month, str):
                    month_int = SPANISH_MONTHS.get(month.lower())
                elif month is not None:
                    month_int = int(month)
                
                day_index = None
                if day_name:
                    day_index = spanish_days.get(day_name.lower())
                
                # Case 1: specific month and day
                if month_int and day:
                    for year_offset in range(0, 2):
                        year_candidate = now.year + year_offset
                        try:
                            candidate = CHILE_TZ.localize(datetime(year_candidate, month_int, day, 0, 0, 0))
                        except ValueError:
                            continue
                        if candidate < now:
                            continue
                        if day_index is not None and candidate.weekday() != day_index:
                            continue
                        return candidate
                    return None
                
                # Case 2: only day number (and optionally day name)
                if day is not None:
                    for month_offset in range(0, 13):
                        month_candidate = ((now.month - 1 + month_offset) % 12) + 1
                        year_candidate = now.year + ((now.month - 1 + month_offset) // 12)
                        try:
                            candidate = CHILE_TZ.localize(datetime(year_candidate, month_candidate, day, 0, 0, 0))
                        except ValueError:
                            continue
                        if candidate < now:
                            continue
                        if day_index is not None and candidate.weekday() != day_index:
                            continue
                        return candidate
                    return None
                
                # Case 3: only day name
                if day_index is not None:
                    days_ahead = (day_index - now.weekday()) % 7
                    if days_ahead == 0:
                        days_ahead = 7
                    candidate = (now + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
                    return candidate
                
                return None
            
            patterns = [
                ("full", re.compile(rf'\b(?:el\s+)?(?:(?P<day_name>{day_names_pattern})\s+)?(?P<day>\d{{1,2}})\s+de\s+(?P<month>{month_names_pattern})\s+a\s+las\s+(?P<hour>\d{{1,2}})(?:[:h\.](?P<minutes>\d{{2}}))?\b')),
                ("full_compact", re.compile(rf'\b(?:el\s+)?(?:(?P<day_name>{day_names_pattern})\s+)?(?P<day>\d{{1,2}})\s+de\s+(?P<month>{month_names_pattern})\s+(?P<hour>\d{{1,2}})(?:[:h\.](?P<minutes>\d{{2}}))?\b')),
                ("day_name_day", re.compile(rf'\b(?:el\s+)?(?P<day_name>{day_names_pattern})\s+(?P<day>\d{{1,2}})\s+a\s+las\s+(?P<hour>\d{{1,2}})(?:[:h\.](?P<minutes>\d{{2}}))?\b')),
                ("day_name_only", re.compile(rf'\b(?:el\s+)?(?P<day_name>{day_names_pattern})\s+a\s+las\s+(?P<hour>\d{{1,2}})(?:[:h\.](?P<minutes>\d{{2}}))?\b')),
                ("numeric", re.compile(r'\b(?P<day>\d{1,2})/(?P<month>\d{1,2})\s+a\s+las\s+(?P<hour>\d{1,2})(?:[:h\.](?P<minutes>\d{2}))?\b')),
                ("numeric_compact", re.compile(r'\b(?P<day>\d{1,2})/(?P<month>\d{1,2})\s+(?P<hour>\d{1,2})(?:[:h\.](?P<minutes>\d{2}))?\b')),
                ("day_only", re.compile(r'\b(?:el\s+)?(?P<day>\d{1,2})\s+a\s+las\s+(?P<hour>\d{1,2})(?:[:h\.](?P<minutes>\d{2}))?\b')),
            ]
            
            for pattern_type, regex in patterns:
                match = regex.search(message_lower)
                if not match:
                    continue
                
                groups = match.groupdict()
                
                hour_raw = groups.get("hour")
                if not hour_raw or not hour_raw.isdigit():
                    continue
                hour = normalize_hour(int(hour_raw))
                
                minutes_raw = groups.get("minutes")
                minutes = int(minutes_raw) if minutes_raw and minutes_raw.isdigit() else 0
                minutes = 0  # Horarios oficiales son en punto
                
                day_name = groups.get("day_name")
                if day_name:
                    day_name = day_name.lower()
                
                day_str = groups.get("day")
                day = int(day_str) if day_str and day_str.isdigit() else None
                
                month_value = groups.get("month")
                if month_value:
                    month_value = month_value.lower()
                
                target_date = None
                if month_value:
                    target_date = resolve_date(day=day, month=month_value, day_name=day_name)
                else:
                    target_date = resolve_date(day=day, day_name=day_name)
                    if not target_date and day_name:
                        target_date = resolve_date(day=None, day_name=day_name)
                
                if not target_date:
                    continue
                
                reservation_datetime = target_date.replace(hour=hour, minute=minutes, second=0, microsecond=0)
                too_soon, hours_ahead = is_reservation_too_soon(reservation_datetime, now)

                if too_soon:
                    logger.info(f"Date/time too soon: {hours_ahead:.1f} hours ahead (minimum 4 hours required)")
                    continue
                
                spanish_months_names = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
                                        'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']
                date_str = f"{reservation_datetime.day} de {spanish_months_names[reservation_datetime.month - 1]} {reservation_datetime.year}"
                time_str = f"{hour:02d}:00"
                
                logger.info(f"Parsed date/time only: date={date_str}, time={time_str}, hours_ahead={hours_ahead:.1f}")
                return {
                    "date": date_str,
                    "time": time_str,
                    "raw_message": message
                }
            
            return None
        except Exception as e:
            logger.warning(f"Error parsing date/time only: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def _prepare_reservation_flow(self, conversation: dict, reset: bool = False) -> None:
        """Initialize or reset reservation-related metadata."""
        metadata = conversation.setdefault("metadata", {})
        if reset or not metadata.get("pending_reservation"):
            metadata["pending_reservation"] = {
                "date": None,
                "time": None,
                "date_obj_iso": None
            }
        metadata["available_times_for_date"] = []
        metadata["awaiting_reservation_date"] = True
        metadata["awaiting_reservation_time"] = False
        metadata["awaiting_party_size"] = False
        metadata["awaiting_date_time_selection"] = False
    
    async def _handle_multiple_menu_selections(
        self,
        menu_numbers: list,
        conversation: dict,
        language: str,
        from_number: str,
        contact_name: str
    ) -> str:
        """
        Handle multiple menu number selections and return combined response.
        
        Args:
            menu_numbers: List of menu numbers selected (1-9)
            conversation: Conversation context
            language: Language code
            from_number: User's phone number
            contact_name: User's contact name
        
        Returns:
            Combined response with all selected menu information
        """
        responses = []
        
        # Menu option titles for separators
        option_titles = {
            1: {"es": "📅 DISPONIBILIDAD Y HORARIOS HOTBOAT", "en": "📅 HOTBOAT AVAILABILITY AND SCHEDULES", "pt": "📅 DISPONIBILIDADE E HORÁRIOS HOTBOAT"},
            2: {"es": "💰 PRECIOS POR PERSONA HOTBOAT", "en": "💰 HOTBOAT PRICES PER PERSON", "pt": "💰 PREÇOS POR PESSOA HOTBOAT"},
            3: {"es": "🚤 CARACTERÍSTICAS EXPERIENCIA HOTBOAT", "en": "🚤 HOTBOAT EXPERIENCE FEATURES", "pt": "🚤 CARACTERÍSTICAS EXPERIÊNCIA HOTBOAT"},
            4: {"es": "✨ EXTRAS HOTBOAT", "en": "✨ HOTBOAT EXTRAS", "pt": "✨ EXTRAS HOTBOAT"},
            5: {"es": "📍 UBICACIÓN Y RESEÑAS HOTBOAT", "en": "📍 HOTBOAT LOCATION AND REVIEWS", "pt": "📍 LOCALIZAÇÃO E AVALIAÇÕES HOTBOAT"},
            6: {"es": "🚣 OTRAS EXPERIENCIAS PUCÓN", "en": "🚣 OTHER PUCÓN EXPERIENCES", "pt": "🚣 OUTRAS EXPERIÊNCIAS PUCÓN"},
            7: {"es": "🏠 ALOJAMIENTOS Y PACKS PUCÓN", "en": "🏠 PUCÓN ACCOMMODATIONS AND PACKAGES", "pt": "🏠 HOSPEDAGENS E PACOTES PUCÓN"},
            8: {"es": "📞 LLAMAR AL CAPITÁN TOMÁS", "en": "📞 CALL CAPTAIN TOMÁS", "pt": "📞 LIGAR PARA O CAPITÃO TOMÁS"}
        }
        
        for menu_number in menu_numbers:
            # Add title separator
            if menu_number in option_titles:
                title = option_titles[menu_number].get(language, option_titles[menu_number]["es"])
                responses.append(f"\n{'='*40}\n{title}\n{'='*40}\n")
            
            if menu_number == 1:
                # Option 1: Disponibilidad y horarios HotBoat
                responses.append(self._ask_for_reservation_date(conversation, language))
            elif menu_number == 2:
                # Option 2: Precios por persona HotBoat
                responses.append(self.faq_handler.get_response(
                    "precio", language, phone=from_number, customer_name=contact_name
                ))
            elif menu_number == 3:
                # Option 3: Características Experiencia HotBoat
                responses.append(self.faq_handler.get_response("caracteristicas", language))
            elif menu_number == 4:
                # Option 4: Extras HotBoat
                conversation["metadata"]["awaiting_extra_selection"] = True
                responses.append(self.faq_handler.get_response("extras", language))
            elif menu_number == 5:
                # Option 5: Ubicación y Reseñas HotBoat
                responses.append(self.faq_handler.get_response("ubicación", language))
            elif menu_number == 6:
                # Option 6: Alojamientos Pucón
                conversation["metadata"]["accommodation_flow"] = {
                    "step": "choosing_property", "property": None,
                    "room_type": None, "guests": None,
                    "checkin_date": None, "checkout_date": None,
                }
                responses.append(get_text("accommodations_only_intro", language))
            elif menu_number == 7:
                # Option 7: Otras Experiencias Pucón
                responses.append(get_text("experiences_menu", language))
            elif menu_number == 8:
                # Option 8: Packs Completos + Arma tu Pack
                conversation["metadata"]["awaiting_packages_submenu"] = True
                responses.append(get_text("accommodations_and_packages_menu", language))
            elif menu_number == 9:
                # Option 9: Llamar al Capitán Tomás
                await self._notify_capitan_tomas(contact_name, from_number, [], reason="call_request")
                responses.append(self.faq_handler.get_response("llamar a tomas", language))
        
        # Combine all responses with a separator
        combined_response = "\n".join(responses)
        
        # Add a final note
        if language == "es":
            combined_response += "\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n¿Necesitas información adicional? Escríbeme 'menú' para ver todas las opciones ⚓"
        elif language == "en":
            combined_response += "\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n\nNeed additional information? Write 'menu' to see all options ⚓"
        elif language == "pt":
            combined_response += "\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n\nPrecisa de informações adicionais? Escreva 'menu' para ver todas as opções ⚓"
        
        return combined_response

    def _ask_for_reservation_date(self, conversation: dict, language: str = "es") -> str:
        """Prompt user to choose a date as first step of reservation flow."""
        self._prepare_reservation_flow(conversation, reset=True)
        return get_text("ask_for_date", language)

    async def _handle_reservation_date_response(
        self,
        message: str,
        phone_number: str,
        contact_name: str,
        conversation: dict
    ) -> str:
        """Handle user's response when we are waiting for the reservation date."""
        metadata = conversation.setdefault("metadata", {})
        language = metadata.get("language", "es")
        message_clean = message.strip()
        message_lower = message_clean.lower()

        # Allow global shortcuts while in this state
        if message_clean in ["19"] or message_lower in ["menu", "menú", "principal"]:
            self._reset_reservation_flow(conversation)
            return self._get_main_menu_message(language)
        if message_clean == "18":
            return self.faq_handler.get_response("extras", language)
        if message_clean == "20":
            cart = await self.cart_manager.get_cart(phone_number)
            if not cart:
                return get_text("cart_empty", language)
            has_reservation = any(item.item_type == "reservation" for item in cart)
            if has_reservation:
                confirm_message = await self._build_cart_confirmation(cart, contact_name, phone_number, language)
                await self._notify_capitan_tomas(contact_name, phone_number, cart, reason="reservation")
                await self.cart_manager.clear_cart(phone_number)
                self._reset_reservation_flow(conversation)
                return confirm_message
            return f"{self.cart_manager.format_cart_message(cart, language)}\n\n{self._cart_needs_reservation_message(conversation)}"

        # If user sends a STANDALONE menu digit (1-8), escape the date flow and act as menu.
        # Strict exact-match only: "4" → menu option 4, but "4 de abril" / "4o" → keep as date.
        _MENU_EMOJIS = {"1️⃣": 1, "2️⃣": 2, "3️⃣": 3, "4️⃣": 4, "5️⃣": 5, "6️⃣": 6, "7️⃣": 7, "8️⃣": 8}
        if message_clean in _MENU_EMOJIS:
            menu_num = _MENU_EMOJIS[message_clean]
        elif message_clean in {"1", "2", "3", "4", "5", "6", "7", "8"}:
            menu_num = int(message_clean)
        else:
            menu_num = None
        if menu_num is not None:
            logger.info(f"Standalone menu digit '{message_clean}' detected during date flow - treating as menu option {menu_num}")
            self._reset_reservation_flow(conversation)
            language = conversation.get("metadata", {}).get("language", "es")
            if menu_num == 1:
                return self._ask_for_reservation_date(conversation, language)
            elif menu_num == 2:
                return self.faq_handler.get_response(
                    "precio", language, phone=phone_number, customer_name=contact_name
                )
            elif menu_num == 3:
                return self.faq_handler.get_response("caracteristicas", language)
            elif menu_num == 4:
                conversation["metadata"]["awaiting_extra_selection"] = True
                return self.faq_handler.get_response("extras", language)
            elif menu_num == 5:
                return self.faq_handler.get_response("ubicación", language)
            elif menu_num == 6:
                conversation["metadata"]["accommodation_flow"] = {
                    "step": "choosing_property", "property": None,
                    "room_type": None, "guests": None,
                    "checkin_date": None, "checkout_date": None,
                }
                for k in ("awaiting_packages_submenu", "experience_flow", "complete_packages_flow", "build_package_flow"):
                    conversation["metadata"].pop(k, None)
                return {
                    "type": "accommodations_pdf",
                    "text": get_text("accommodations_only_intro", language)
                }
            elif menu_num == 7:
                conversation["metadata"]["awaiting_experience_menu"] = True
                return {
                    "type": "experiences_pdf",
                    "text": get_text("experiences_menu", language)
                }
            elif menu_num == 8:
                conversation["metadata"]["awaiting_packages_submenu"] = True
                return get_text("accommodations_and_packages_menu", language)
            elif menu_num == 9:
                await self._notify_capitan_tomas(contact_name, phone_number, [], reason="call_request")
                return self.faq_handler.get_response("llamar a tomas", language)

        parsed_date = self._parse_reservation_date(message_lower)
        if not parsed_date:
            return get_text("date_invalid", language)

        # Check if date is within next 3 days and auto-assign priority
        from datetime import datetime
        from zoneinfo import ZoneInfo
        CHILE_TZ = ZoneInfo("America/Santiago")
        now = datetime.now(CHILE_TZ)
        days_until = (parsed_date["date_obj"] - now).days
        if 0 <= days_until <= 3:
            await self._auto_set_priority_high(phone_number, f"Reserva próximos 3 días ({days_until} días)")

        available_slots = await self.availability_checker.get_slots_for_date(parsed_date["date_obj"])
        available_times = sorted({slot['time'] for slot in available_slots})

        if not available_times:
            metadata["awaiting_reservation_date"] = True
            metadata["available_times_for_date"] = []
            return get_text("date_no_availability", language).format(date=parsed_date['display'])

        metadata["pending_reservation"] = {
            "date": parsed_date["display"],
            "time": None,
            "date_obj_iso": parsed_date["date_obj"].isoformat()
        }
        metadata["available_times_for_date"] = available_times
        metadata["awaiting_reservation_date"] = False
        metadata["awaiting_reservation_time"] = True
        metadata["awaiting_date_time_selection"] = True

        times_message = self._format_available_times(available_times)
        return get_text("date_has_availability", language).format(
            date=parsed_date['display'], times=times_message
        )

    async def _handle_reservation_time_response(
        self,
        message: str,
        phone_number: str,
        contact_name: str,
        conversation: dict
    ) -> str:
        """Handle user's response when we are waiting for the reservation time."""
        metadata = conversation.setdefault("metadata", {})
        message_clean = message.strip()
        message_lower = message_clean.lower()
        language = conversation.get("metadata", {}).get("language", "es")

        if message_lower in ["menu", "menú", "principal"]:
            self._reset_reservation_flow(conversation)
            return self._get_main_menu_message(language)

        available_times = metadata.get("available_times_for_date", [])
        # "18"/"19"/"20" double as global shortcuts (extras / main menu /
        # cart) elsewhere in the bot, but 18:00/19:00/20:00 are common
        # HotBoat departure times — if the bare number matches a time
        # actually being offered right now, treat it as the time selection
        # instead of hijacking it as a shortcut (e.g. "19" with 19:00 on
        # offer must confirm 19:00, not reset to the main menu).
        is_offered_time = message_clean in ("18", "19", "20") and f"{message_clean}:00" in available_times

        if not is_offered_time:
            if message_clean == "19":
                self._reset_reservation_flow(conversation)
                return self._get_main_menu_message(language)
            if message_clean == "18":
                return self.faq_handler.get_response("extras", language)
            if message_clean == "20":
                cart = await self.cart_manager.get_cart(phone_number)
                if not cart:
                    return get_text("cart_empty", language)
                has_reservation = any(item.item_type == "reservation" for item in cart)
                if has_reservation:
                    confirm_message = await self._build_cart_confirmation(cart, contact_name, phone_number, language)
                    await self._notify_capitan_tomas(contact_name, phone_number, cart, reason="reservation")
                    await self.cart_manager.clear_cart(phone_number)
                    self._reset_reservation_flow(conversation)
                    conversation["metadata"]["awaiting_party_size"] = False
                    return confirm_message
                return f"{self.cart_manager.format_cart_message(cart, language)}\n\n{self._cart_needs_reservation_message(conversation)}"

        pending = metadata.get("pending_reservation")
        if not pending or not pending.get("date_obj_iso"):
            self._reset_reservation_flow(conversation)
            return get_text("date_lost", language)

        normalized_time = self._normalize_time_input(message_lower)
        if not normalized_time:
            return get_text("time_not_recognized", language).format(
                times_list=self._format_available_times(available_times, bullet_list=True)
            )

        if available_times and normalized_time not in available_times:
            return get_text("time_not_available", language).format(
                date=pending.get('date'),
                times_list=self._format_available_times(available_times, bullet_list=True)
            )

        try:
            date_obj = datetime.fromisoformat(pending["date_obj_iso"])
            hour, minute = map(int, normalized_time.split(":"))
            reservation_datetime = date_obj.replace(hour=hour, minute=minute)
            now = datetime.now(CHILE_TZ)
            too_soon, hours_ahead = is_reservation_too_soon(reservation_datetime, now)
            if too_soon:
                from app.booking.operator_settings import get_min_advance_hours
                return get_text("time_too_soon", language).format(hours=int(get_min_advance_hours()))
        except Exception as exc:
            logger.warning(f"Error validating reservation datetime: {exc}")
            return get_text("time_invalid_format", language)

        date_iso = pending.get("date_obj_iso", "")[:10]  # YYYY-MM-DD
        # Link trackeado por cliente (mismo mecanismo que _build_dynamic_price_response
        # en faq.py) — antes esto era un link plano sin seguimiento; ahora el admin
        # puede ver si Matías (o quien sea) efectivamente entró, vio precios, eligió
        # fecha o completó la reserva después de que el bot le pasó este link.
        booking_url = f"https://whatsapp.hotboat.cl/booking?date={date_iso}&time={normalized_time}"
        try:
            from app.booking.link_tracking_router import create_tracked_link_for_phone
            tracked = create_tracked_link_for_phone(
                phone_number, contact_name or "",
                dest=f"/booking?date={date_iso}&time={normalized_time}",
            )
            booking_url = tracked.get("url") or booking_url
        except Exception as e:
            logger.warning(f"Tracked link creation failed for {phone_number}: {e}")

        self._reset_reservation_flow(conversation)

        return get_text("time_confirmed_ask_party", language).format(
            date=pending.get('date'), time=normalized_time, booking_url=booking_url
        )

    def _parse_reservation_date(self, message_lower: str) -> Optional[Dict[str, object]]:
        """Parse reservation date from user input."""
        now = datetime.now(CHILE_TZ)
        
        if not message_lower:
            return None
        
        if "mañana" in message_lower:
            target = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        elif "hoy" in message_lower:
            target = now.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            exact_date = self.availability_checker.parse_exact_date(message_lower)
            if exact_date:
                target = exact_date.replace(hour=0, minute=0, second=0, microsecond=0)
            else:
                contains_digits = any(char.isdigit() for char in message_lower)
                day_names = {
                    'lunes': 0, 'martes': 1, 'miercoles': 2, 'miércoles': 2,
                    'jueves': 3, 'viernes': 4, 'sabado': 5, 'sábado': 5,
                    'domingo': 6
                }
                matched_day = None
                if not contains_digits:
                    for name, dow in day_names.items():
                        if name in message_lower:
                            matched_day = dow
                            break
                if matched_day is None:
                    return None
                current_dow = now.weekday()
                days_ahead = matched_day - current_dow
                if days_ahead <= 0:
                    days_ahead += 7
                target = (now + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
        
        if target.tzinfo is None:
            target = CHILE_TZ.localize(target)
        
        display = self._format_spanish_date(target)
        return {"date_obj": target, "display": display}

    def _format_spanish_date(self, date_obj: datetime) -> str:
        """Format datetime into Spanish human-readable date."""
        spanish_months = [
            'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
            'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre'
        ]
        return f"{date_obj.day} de {spanish_months[date_obj.month - 1]} {date_obj.year}"

    def _format_available_times(self, times: List[str], bullet_list: bool = False) -> str:
        """Format list of available time strings."""
        if not times:
            return ""
        if bullet_list:
            return "\n".join(f"• {time_str}" for time_str in times)
        return ", ".join(times)

    def _normalize_time_input(self, message_lower: str) -> Optional[str]:
        """Normalize user time input to HH:MM format."""
        cleaned = message_lower
        replacements = [" horas", " hora", "hrs", "hr", "h", " pm", " a. m.", " a.m.", " p. m.", " p.m."]
        for token in replacements:
            cleaned = cleaned.replace(token, "")
        cleaned = cleaned.strip()
        
        period = None
        if "pm" in message_lower or "p.m" in message_lower:
            period = "pm"
        elif "am" in message_lower or "a.m" in message_lower:
            period = "am"
        
        match = re.search(r'(\d{1,2})(?:[:.,](\d{1,2}))?', cleaned)
        if not match:
            return None
        
        hour = int(match.group(1))
        minute_str = match.group(2)
        minute = int(minute_str) if minute_str is not None else 0
        
        if minute >= 60:
            return None
        
        if period == "pm" and hour < 12:
            hour += 12
        elif period == "am" and hour == 12:
            hour = 0
        
        if hour > 23:
            return None
        
        return f"{hour:02d}:{minute:02d}"

    def _reset_reservation_flow(self, conversation: dict) -> None:
        """Clear reservation-related metadata flags."""
        metadata = conversation.setdefault("metadata", {})
        metadata["awaiting_reservation_date"] = False
        metadata["awaiting_reservation_time"] = False
        metadata["awaiting_party_size"] = False
        metadata["available_times_for_date"] = []
        metadata["awaiting_date_time_selection"] = False
        metadata["pending_reservation"] = None
    
    def _normalize_text(self, text: str) -> str:
        """Normalize text removing accents for keyword matching."""
        normalized = unicodedata.normalize("NFD", text.lower())
        return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    
    def _is_help_request(self, message: str) -> bool:
        """Detect if user is asking for help or to contact Capitán Tomás."""
        normalized = self._normalize_text(message)
        tokens = re.findall(r'\b\w+\b', normalized)
        
        if "ayuda" in tokens:
            return True
        if "tomas" in tokens and ("capitan" in tokens or "hablar" in tokens or "llamar" in tokens or len(tokens) == 1):
            return True
        if "tomas" in tokens:
            # Standalone mentions of Tomás should also trigger
            return True
        
        phrases = [
            "hablar con tomas",
            "llamar a tomas",
            "contactar a tomas",
            "necesito a tomas",
            "capitan tomas",
            "capitan tomas"
        ]
        return any(phrase in normalized for phrase in phrases)
    
    def _format_plain_text(self, text: str) -> str:
        """Convert markdown-styled text into plain text for email."""
        plain = text.replace("*", "")
        plain = plain.replace("•", "-")
        return plain
    
    def _format_cart_for_notification(self, cart: List) -> str:
        """Format cart items for notification to Capitán Tomás"""
        summary = ""
        total = 0
        
        for item in cart:
            if item.item_type == "reservation":
                price = item.price * item.quantity
                summary += f"📅 Reserva HotBoat\n"
                summary += f"   Fecha: {item.metadata.get('date', 'N/A')}\n"
                summary += f"   Horario: {item.metadata.get('time', 'N/A')}\n"
                summary += f"   Personas: {item.quantity}\n"
                summary += f"   Subtotal: ${price:,}\n\n"
                total += price
            elif item.item_type == "experience":
                price = item.price * item.quantity
                exp_type = item.metadata.get('experience_type', '')
                icon = "🚣" if exp_type == "rafting" else "🐴" if exp_type == "horseback" else "⛵"
                
                summary += f"{icon} {item.name}\n"
                if item.quantity > 1 and exp_type != "navigation":
                    summary += f"   {item.quantity} personas x ${item.price:,}\n"
                    summary += f"   Subtotal: ${price:,}\n\n"
                else:
                    summary += f"   Precio: ${price:,}\n\n"
                total += price
            elif item.item_type == "extra":
                price = item.price * item.quantity
                if item.name != "Reserva FLEX (+10%)":
                    summary += f"✨ {item.name}\n"
                    summary += f"   {item.quantity}x ${item.price:,} = ${price:,}\n\n"
                    total += price
        
        # Add FLEX if present
        if any(item.name == "Reserva FLEX (+10%)" for item in cart):
            reservation_cost = sum(i.price * i.quantity for i in cart if i.item_type == "reservation")
            flex_amount = int(reservation_cost * 0.1)
            summary += f"🔒 Reserva FLEX (+10%)\n"
            summary += f"   ${flex_amount:,}\n\n"
            total += flex_amount
        
        summary += f"💰 TOTAL: ${total:,} CLP"
        
        return summary
    
    async def _send_notification_email(self, subject: str, body: str, priority: str = "high") -> None:
        """Send email notification via app.email.send_email."""
        if not self.notification_email_recipients:
            logger.warning("No notification emails configured (NOTIFICATION_EMAILS env variable). Skipping email send.")
            return

        html_body = f"<pre style='font-family: monospace; white-space: pre-wrap;'>{body}</pre>"
        result = send_email(
            to=self.notification_email_recipients,
            subject=subject,
            html=html_body,
            from_address=self.email_sender,
            trigger="wa_bot_notification",
        )
        if result["sent"]:
            logger.info(f"Email notification sent via {result['provider']}: {subject} (ID: {result['message_id']})")
        else:
            logger.error(f"Error sending email notification: {result['reason']}")
    
    async def _send_accommodation_availability_email(
        self,
        customer_name: str,
        customer_phone: str,
        property_key: str,
        accommodation_name: str,
        guests: int,
        checkin_date: str,
        checkout_date: str
    ) -> None:
        """
        Send email notification with WhatsApp link to check accommodation availability
        
        Args:
            customer_name: Customer's name
            customer_phone: Customer's phone number
            property_key: "open_sky" or "relikura"
            accommodation_name: Full accommodation name
            guests: Number of guests
            checkin_date: Check-in date
            checkout_date: Check-out date
        """
        from app.bot.accommodations_contacts import get_accommodation_contact, generate_whatsapp_link
        
        try:
            # Get accommodation contact
            contact = get_accommodation_contact(property_key)
            if not contact:
                logger.error(f"No contact found for accommodation: {property_key}")
                return
            
            # Generate WhatsApp message
            whatsapp_message = f"""Hola! Tengo una consulta de disponibilidad:

🏠 *Alojamiento:* {accommodation_name}
👥 *Personas:* {guests}
📅 *Check-in:* {checkin_date}
📅 *Check-out:* {checkout_date}

¿Tienen disponibilidad para estas fechas?

Cliente: {customer_name} ({customer_phone})"""
            
            # Generate WhatsApp link
            whatsapp_link = generate_whatsapp_link(contact["whatsapp"], whatsapp_message)
            
            # Email subject
            subject = f"🏠 Nueva solicitud de alojamiento: {accommodation_name}"
            
            # Email body (HTML) - Simplified to match working emails
            html_body = f"""
<div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
    <h2 style="color: #2563eb;">🏠 Nueva Solicitud de Alojamiento</h2>
    
    <div style="background-color: #f3f4f6; padding: 20px; border-radius: 8px; margin: 20px 0;">
        <h3 style="margin-top: 0; color: #1f2937;">Detalles de la Reserva</h3>
        <p><strong>🏠 Alojamiento:</strong> {accommodation_name}</p>
        <p><strong>👥 Personas:</strong> {guests}</p>
        <p><strong>📅 Check-in:</strong> {checkin_date}</p>
        <p><strong>📅 Check-out:</strong> {checkout_date}</p>
    </div>
    
    <div style="background-color: #eff6ff; padding: 20px; border-radius: 8px; margin: 20px 0;">
        <h3 style="margin-top: 0; color: #1f2937;">👤 Cliente</h3>
        <p><strong>Nombre:</strong> {customer_name}</p>
        <p><strong>WhatsApp:</strong> {customer_phone}</p>
    </div>
    
    <div style="background-color: #ecfdf5; padding: 20px; border-radius: 8px; margin: 20px 0;">
        <h3 style="margin-top: 0; color: #065f46;">📞 Contactar a {contact["name"]}</h3>
        <p style="margin-bottom: 15px;">Haz clic en el botón para abrir WhatsApp con el mensaje pre-escrito:</p>
        <a href="{whatsapp_link}" 
           style="display: inline-block; background-color: #25D366; color: white; padding: 12px 24px; 
                  text-decoration: none; border-radius: 6px; font-weight: bold;">
            💬 Consultar Disponibilidad en WhatsApp
        </a>
    </div>
    
    <div style="margin-top: 30px; padding-top: 20px; border-top: 1px solid #e5e7eb; color: #6b7280; font-size: 12px;">
        <p>Este es un mensaje automático del sistema HotBoat WhatsApp Bot.</p>
        <p>El cliente ha agregado este alojamiento a su carrito y está esperando confirmación de disponibilidad.</p>
    </div>
</div>
"""
            
            if not self.notification_email_recipients:
                logger.warning("No notification emails configured. Skipping accommodation email.")
                return

            result = send_email(
                to=self.notification_email_recipients,
                subject=subject,
                html=html_body,
                from_address=self.email_sender,
                trigger="accommodation_availability",
            )
            if not result["sent"]:
                logger.error(f"❌ Error sending accommodation availability email: {result['reason']}")
                return

            logger.info(f"✅ Accommodation availability email sent: {accommodation_name} (ID: {result['message_id']})")
            logger.info(f"   📧 Sent to: {self.notification_email_recipients}")
            logger.info(f"   📞 Contact: {contact['name']} - {contact['whatsapp']}")
            
        except Exception as e:
            logger.error(f"❌ Error sending accommodation availability email: {e}")
            import traceback
            traceback.print_exc()
    
    async def send_audio_message(self, to: str, audio_path: str = None, audio_url: str = None) -> bool:
        """
        Send an audio message to a user
        
        Args:
            to: Recipient phone number
            audio_path: Local path to audio file (will be uploaded to WhatsApp)
            audio_url: URL to audio file (publicly accessible)
        
        Returns:
            True if successful, False otherwise
        """
        try:
            media_id = None
            
            # If we have a local file, upload it first
            if audio_path:
                logger.info(f"Uploading audio from local path: {audio_path}")
                # Determine MIME type based on extension
                import os
                ext = os.path.splitext(audio_path)[1].lower()
                mime_type = "audio/ogg"  # Default
                if ext == ".mp3":
                    mime_type = "audio/mpeg"
                elif ext == ".m4a":
                    mime_type = "audio/mp4"
                elif ext == ".wav":
                    mime_type = "audio/wav"
                elif ext == ".aac":
                    mime_type = "audio/aac"
                
                media_id = await self.whatsapp_client.upload_media(audio_path, mime_type)
                if not media_id:
                    logger.error(f"Failed to upload audio file: {audio_path}")
                    if not audio_url:
                        return False
            
            # Send the audio message
            if media_id:
                await self.whatsapp_client.send_audio_message(to, media_id=media_id)
                logger.info(f"✅ Audio sent successfully using media_id to {to}")
                return True
            elif audio_url:
                await self.whatsapp_client.send_audio_message(to, audio_url=audio_url)
                logger.info(f"✅ Audio sent successfully using URL to {to}")
                return True
            else:
                logger.error("No audio source provided (neither path nor URL)")
                return False
                
        except Exception as e:
            logger.error(f"Error sending audio message: {e}")
            import traceback
            traceback.print_exc()
            return False
    
    async def _handle_party_size_response(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Handle user's response with party size (adults + optional children) after selecting date/time"""
        language = conversation.get("metadata", {}).get("language", "es")
        try:
            parsed = self._parse_party_size(message)
            if parsed is None:
                if re.search(r'ni[ñn][oa]', message.lower()):
                    return get_text("party_size_children_only", language)
                return get_text("party_size_no_number", language)

            adults, children = parsed
            party_size = adults + children

            if adults < 1 or party_size < 2 or party_size > 7:
                return get_text("invalid_party_size", language)

            pending = conversation.get("metadata", {}).get("pending_reservation")

            if not pending:
                return get_text("reservation_pending_not_found", language)

            reservation_item = self.cart_manager.create_reservation_item(
                date=pending['date'],
                time=pending['time'],
                capacity=party_size,
                children=children,
            )

            await self._add_reservation_with_flex(phone_number, contact_name, reservation_item)
            cart = await self.cart_manager.get_cart(phone_number)

            self._reset_reservation_flow(conversation)
            conversation["metadata"]["awaiting_party_size"] = False

            return self._format_cart_with_flex_options(cart, language)

        except Exception as e:
            logger.error(f"Error handling party size response: {e}")
            import traceback
            traceback.print_exc()
            self._reset_reservation_flow(conversation)
            conversation["metadata"]["awaiting_party_size"] = False
            return get_text("reservation_processing_error", language)
    
    async def _handle_ice_cream_flavor_response(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Handle user's response with ice cream flavor choice"""
        try:
            message_lower = message.lower().strip()
            
            # Get the pending quantity (default to 1)
            quantity = conversation["metadata"].get("pending_ice_cream_quantity", 1)
            
            # Check if they chose by number or by name
            ice_cream_item = None
            
            if message_lower in ['1', 'uno', 'cookies', 'cream', 'cookies & cream', 'cookies and cream']:
                ice_cream_item = self.cart_manager.parse_extra_from_message("helado cookies")
            elif message_lower in ['2', 'dos', 'frambuesa', 'chocolate', 'frambuesa chocolate']:
                ice_cream_item = self.cart_manager.parse_extra_from_message("helado frambuesa")
            
            # Get pending extras (if any)
            pending_extras = conversation["metadata"].get("pending_extras", [])

            warning_message = await self._require_reservation_for_extras(phone_number, conversation)
            if warning_message:
                return warning_message
            
            # Clear the awaiting state
            conversation["metadata"]["awaiting_ice_cream_flavor"] = False
            conversation["metadata"]["pending_ice_cream_quantity"] = None
            conversation["metadata"]["pending_extras"] = []
            
            if ice_cream_item:
                # Set the quantity
                ice_cream_item.quantity = quantity
                await self.cart_manager.add_item(phone_number, contact_name, ice_cream_item)
                
                # Add any pending extras
                added_extras = [ice_cream_item.name]
                if pending_extras:
                    for number in pending_extras:
                        if number in EXTRAS_NUMBER_MAP:
                            extra_name = EXTRAS_NUMBER_MAP[number]
                            extra_item = self.cart_manager.parse_extra_from_message(extra_name)
                            if extra_item:
                                await self.cart_manager.add_item(phone_number, contact_name, extra_item)
                                added_extras.append(extra_item.name)
                                logger.info(f"Added pending extra #{number}: {extra_name}")
                
                cart = await self.cart_manager.get_cart(phone_number)
                
                # Build response based on number of items added
                if len(added_extras) == 1:
                    quantity_text = f"{quantity}x {ice_cream_item.name}" if quantity > 1 else ice_cream_item.name
                    response = f"✅ *{quantity_text} agregado al carrito*\n\n"
                else:
                    response = f"✅ *Extras agregados al carrito:*\n"
                    for extra in added_extras:
                        response += f"  • {extra}\n"
                    response += "\n"
                
                response += f"{self.cart_manager.format_cart_message(cart)}\n\n"
                response += "📋 *¿Qué deseas hacer?*\n\n"
                response += "• Escribe 1-17 para agregar más extras\n"
                response += "• 1️⃣8️⃣ Ver menú de extras completo\n"
                response += "• 1️⃣9️⃣ Menu principal\n"
                response += "• 2️⃣0️⃣ Proceder con el pago\n\n"
                response += "¿Qué opción eliges, grumete?"
                
                # Keep user in extras mode
                conversation["metadata"]["awaiting_extra_selection"] = True
                
                return response
            else:
                quantity_text = f"los {quantity} helados" if quantity > 1 else "el helado"
                return f"""Por favor elige una opción válida para {quantity_text}:

1️⃣ Cookies & Cream 🍪
2️⃣ Frambuesa a la Crema con Chocolate Belga 🍫

Escribe el número que prefieras 🚤"""
            
        except Exception as e:
            logger.error(f"Error handling ice cream flavor response: {e}")
            conversation["metadata"]["awaiting_ice_cream_flavor"] = False
            conversation["metadata"]["pending_ice_cream_quantity"] = None
            conversation["metadata"]["pending_extras"] = []
            return "Hubo un error agregando el helado. Por favor, intenta de nuevo."
    
    async def _handle_accommodation_flow(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Accommodation booking is now handled via the web booking page."""
        # Clear the old flow so it doesn't keep intercepting messages
        conversation["metadata"].pop("accommodation_flow", None)
        language = conversation.get("metadata", {}).get("language", "es")
        if language == "en":
            return "🏠 To see our available accommodations and book, visit our booking page:\n\n👉 https://whatsapp.hotboat.cl/booking\n\nYou'll find availability, photos and can book directly there! ⚓"
        elif language == "pt":
            return "🏠 Para ver nossos alojamentos disponíveis e fazer sua reserva, acesse nossa página:\n\n👉 https://whatsapp.hotboat.cl/booking\n\nLá você verá disponibilidade, fotos e poderá reservar diretamente! ⚓"
        return "🏠 Para ver nuestros alojamientos disponibles y hacer tu reserva, visita nuestra página de reservas:\n\n👉 https://whatsapp.hotboat.cl/booking\n\n¡Ahí podrás ver disponibilidad, fotos y reservar directamente! ⚓"

    async def _handle_experiences_menu(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> Union[str, Dict]:
        """Handle user selection from the experiences menu"""
        try:
            language = conversation.get("metadata", {}).get("language", "es")
            message_clean = message.strip().lower()
            
            # Check if user is in an experience flow already
            if conversation.get("metadata", {}).get("experience_flow"):
                return await self._handle_experience_flow(message, phone_number, contact_name, conversation)
            
            # Option 1: Rafting
            if "1" in message_clean or "rafting" in message_clean:
                logger.info("User selected rafting experience")
                del conversation["metadata"]["awaiting_experience_menu"]
                conversation["metadata"]["experience_flow"] = {
                    "type": "rafting",
                    "step": "selecting_level"
                }
                return get_text("rafting_options", language)
            
            # Option 2: Horseback Riding
            elif "2" in message_clean or "cabalg" in message_clean or "horse" in message_clean or "cavalgada" in message_clean:
                logger.info("User selected horseback riding experience")
                del conversation["metadata"]["awaiting_experience_menu"]
                conversation["metadata"]["experience_flow"] = {
                    "type": "horseback",
                    "step": "confirming",
                    "price": 10000,  # 20% comisión HotBoat — resto ($40.000) se paga al proveedor en el lugar
                    "name": "Cabalgata Parque Ojos del Caburguá"
                }
                return get_text("horseback_options", language)
            
            # Option 3: Navigation
            elif "3" in message_clean or "naveg" in message_clean or "navigation" in message_clean:
                logger.info("User selected navigation experience")
                del conversation["metadata"]["awaiting_experience_menu"]
                conversation["metadata"]["experience_flow"] = {
                    "type": "navigation",
                    "step": "selecting_option"
                }
                return get_text("navigation_options", language)
            
            else:
                # Invalid selection, show menu again
                return get_text("experiences_menu", language)
                
        except Exception as e:
            logger.error(f"Error in experiences menu: {e}")
            if "awaiting_experience_menu" in conversation.get("metadata", {}):
                del conversation["metadata"]["awaiting_experience_menu"]
            return "Lo siento, hubo un error. Por favor intenta de nuevo escribiendo 'menu'."
    
    async def _handle_experience_flow(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Handle specific experience flow (rafting, horseback, navigation)"""
        try:
            flow = conversation["metadata"]["experience_flow"]
            exp_type = flow.get("type")
            step = flow.get("step")
            language = conversation.get("metadata", {}).get("language", "es")
            message_clean = message.strip().lower()
            
            # Rafting Flow
            if exp_type == "rafting":
                if step == "selecting_level":
                    # User selects level (bajo or alto)
                    if "1" in message_clean or "bajo" in message_clean or "low" in message_clean or "baixo" in message_clean:
                        flow["level"] = "bajo"
                        flow["price"] = 6000  # 20% comisión HotBoat — resto ($24.000) se paga al proveedor en el lugar
                        flow["name"] = "Rafting Bajo"
                    elif "2" in message_clean or "alto" in message_clean or "high" in message_clean:
                        flow["level"] = "alto"
                        flow["price"] = 8000  # 20% comisión HotBoat — resto ($32.000) se paga al proveedor en el lugar
                        flow["name"] = "Rafting Alto"
                    else:
                        return get_text("rafting_options", language)
                    
                    # Ask for number of people
                    flow["step"] = "asking_people"
                    return get_text("experience_ask_people", language)
                
                elif step == "asking_people":
                    # Parse number of people
                    try:
                        num_people = int(''.join(filter(str.isdigit, message_clean)))
                        if num_people < 1 or num_people > 50:
                            return "Por favor ingresa un número válido de personas (entre 1 y 50)."
                        
                        flow["num_people"] = num_people
                        total = flow["price"] * num_people
                        
                        # Add to cart instead of notifying immediately
                        experience_item = CartItem(
                            item_type="experience",
                            name=flow["name"],
                            price=flow["price"],
                            quantity=num_people,
                            metadata={
                                "experience_type": "rafting",
                                "level": flow["level"]
                            }
                        )
                        
                        await self.cart_manager.add_item(phone_number, contact_name, experience_item)
                        
                        # Get updated cart
                        cart = await self.cart_manager.get_cart(phone_number)
                        cart_message = self.cart_manager.format_cart_message(cart)
                        
                        # Clear flow
                        del conversation["metadata"]["experience_flow"]
                        
                        return get_text("experience_added_to_cart", language).format(
                            name=flow["name"],
                            quantity=num_people,
                            total=total,
                            cart=cart_message
                        )
                    
                    except ValueError:
                        return "Por favor escribe solo el número de personas. Ejemplo: 5"
            
            # Horseback Riding Flow
            elif exp_type == "horseback":
                if step == "confirming":
                    # User confirms interest
                    if "1" in message_clean or "si" in message_clean or "yes" in message_clean or "sim" in message_clean:
                        flow["step"] = "asking_people"
                        return get_text("experience_ask_people", language)
                    else:
                        # User is not interested or invalid, return to experiences menu
                        del conversation["metadata"]["experience_flow"]
                        return get_text("experiences_menu", language)
                
                elif step == "asking_people":
                    # Parse number of people
                    try:
                        num_people = int(''.join(filter(str.isdigit, message_clean)))
                        if num_people < 1 or num_people > 50:
                            return "Por favor ingresa un número válido de personas (entre 1 y 50)."
                        
                        flow["num_people"] = num_people
                        total = flow["price"] * num_people
                        
                        # Add to cart instead of notifying immediately
                        experience_item = CartItem(
                            item_type="experience",
                            name=flow["name"],
                            price=flow["price"],
                            quantity=num_people,
                            metadata={
                                "experience_type": "horseback"
                            }
                        )
                        
                        await self.cart_manager.add_item(phone_number, contact_name, experience_item)
                        
                        # Get updated cart
                        cart = await self.cart_manager.get_cart(phone_number)
                        cart_message = self.cart_manager.format_cart_message(cart)
                        
                        # Clear flow
                        del conversation["metadata"]["experience_flow"]
                        
                        return get_text("experience_added_to_cart", language).format(
                            name=flow["name"],
                            quantity=num_people,
                            total=total,
                            cart=cart_message
                        )
                    
                    except ValueError:
                        return "Por favor escribe solo el número de personas. Ejemplo: 5"
            
            # Navigation Flow
            elif exp_type == "navigation":
                if step == "selecting_option":
                    # Define navigation options
                    # price = 20% comisión HotBoat (ver migración 2026-11); el resto
                    # (80%) se paga al proveedor en el lugar.
                    navigation_options = {
                        "1": {"name": "Travesía 30 min (2p)", "price": 60000, "people": 2},
                        "2": {"name": "Travesía 30 min (4p)", "price": 68000, "people": 4},
                        "3": {"name": "Travesía 30 min (6p)", "price": 72000, "people": 6},
                        "4": {"name": "Travesía 30 min (8p)", "price": 76000, "people": 8},
                        "5": {"name": "Travesía 30 min (10p)", "price": 80000, "people": 10},
                        "6": {"name": "Yave a vela Akimbo 2p (1.5hr)", "price": 24000, "people": 2},
                        "7": {"name": "Yave a vela Akimbo 3p (1.5hr)", "price": 26000, "people": 3},
                        "8": {"name": "Yave a vela Akimbo 4p (1.5hr)", "price": 28000, "people": 4},
                        "9": {"name": "Yave a vela Akimbo 5p (1.5hr)", "price": 30000, "people": 5},
                        "10": {"name": "Yave a vela Akimbo 5p (1.5hr)", "price": 32000, "people": 5}
                    }
                    
                    # Parse user selection
                    selected_option = None
                    for key in navigation_options.keys():
                        if key in message_clean:
                            selected_option = key
                            break
                    
                    if not selected_option:
                        return get_text("navigation_options", language)
                    
                    option_data = navigation_options[selected_option]
                    flow["name"] = option_data["name"]
                    flow["price"] = option_data["price"]
                    flow["people"] = option_data["people"]
                    
                    # Add to cart instead of notifying immediately
                    experience_item = CartItem(
                        item_type="experience",
                        name=flow["name"],
                        price=flow["price"],
                        quantity=1,  # Navigation is a package price, not per person
                        metadata={
                            "experience_type": "navigation",
                            "people_capacity": flow["people"]
                        }
                    )
                    
                    await self.cart_manager.add_item(phone_number, contact_name, experience_item)
                    
                    # Get updated cart
                    cart = await self.cart_manager.get_cart(phone_number)
                    cart_message = self.cart_manager.format_cart_message(cart)
                    
                    # Clear flow
                    del conversation["metadata"]["experience_flow"]
                    
                    return get_text("experience_added_to_cart", language).format(
                        name=flow["name"],
                        quantity=f"{flow['people']} personas",
                        total=flow["price"],
                        cart=cart_message
                    )
            
            return "Lo siento, hubo un error. Por favor intenta de nuevo escribiendo 'menu'."
            
        except Exception as e:
            logger.error(f"Error in experience flow: {e}")
            if "experience_flow" in conversation.get("metadata", {}):
                del conversation["metadata"]["experience_flow"]
            return "Lo siento, hubo un error procesando tu solicitud. Por favor intenta de nuevo escribiendo 'menu'."
    
    async def _handle_packages_submenu(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Handle user selection from the packages submenu"""
        try:
            language = conversation.get("metadata", {}).get("language", "es")
            message_clean = message.strip().lower()
            
            # Option 1: Complete Packages
            if "1" in message_clean or "pack" in message_clean and "complet" in message_clean:
                logger.info("User selected complete packages")
                del conversation["metadata"]["awaiting_packages_submenu"]
                conversation["metadata"]["complete_packages_flow"] = {
                    "step": "selecting_type"
                }
                # Build dynamic packs menu from DB
                try:
                    from app.booking.content_router import build_packs_menu_text_es, get_active_packs_db
                    active_packs = get_active_packs_db()
                    packs_text = build_packs_menu_text_es(active_packs) if language == "es" else get_text("complete_packages_menu", language)
                    # Store active slugs so flow can resolve by index
                    conversation["metadata"]["complete_packages_flow"]["active_slugs"] = [p["slug"] for p in active_packs]
                except Exception:
                    packs_text = get_text("complete_packages_menu", language)
                # Send image with packs summary
                from app.utils.media_handler import PACKS_IMAGES_DIR
                import os
                resumen_path = os.path.join(PACKS_IMAGES_DIR, "resumen-packs.jpg")
                if os.path.exists(resumen_path):
                    return {
                        "type": "image_with_text",
                        "image_path": resumen_path,
                        "text": packs_text,
                        "caption": "📦 Packs Completos HotBoat"
                    }
                else:
                    return packs_text
            
            # Option 2: Arma tu Pack
            elif "2" in message_clean or "arma" in message_clean or "build" in message_clean or "monte" in message_clean:
                logger.info("User selected build your package")
                del conversation["metadata"]["awaiting_packages_submenu"]
                conversation["metadata"]["build_package_flow"] = {
                    "step": "selecting_activities",
                    "activities": []
                }
                return get_text("build_your_package_intro", language)
            
            else:
                # Invalid selection, show menu again
                return get_text("accommodations_and_packages_menu", language)
                
        except Exception as e:
            logger.error(f"Error in packages submenu: {e}")
            if "awaiting_packages_submenu" in conversation.get("metadata", {}):
                del conversation["metadata"]["awaiting_packages_submenu"]
            return "Lo siento, hubo un error. Por favor intenta de nuevo escribiendo 'menu'."
    
    async def _handle_complete_packages_flow(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Handle complete packages (romantic, family, friends) flow"""
        try:
            flow = conversation["metadata"]["complete_packages_flow"]
            step = flow.get("step")
            language = conversation.get("metadata", {}).get("language", "es")
            message_clean = message.strip().lower()
            message_normalized = unicodedata.normalize('NFD', message_clean)
            message_normalized = ''.join(c for c in message_normalized if unicodedata.category(c) != 'Mn')
            
            if step == "selecting_type":
                # User selects pack type: 1/romantico, 2/familiar, or 3/amigos
                if "romantico" in message_normalized or "romantic" in message_normalized or message_clean == "1":
                    pack_type = "romantico"
                    pack_name_es = "Romántico"
                elif "familiar" in message_normalized or "family" in message_normalized or message_clean == "2":
                    pack_type = "familiar"
                    pack_name_es = "Familiar"
                elif "amigos" in message_normalized or "friends" in message_normalized or "amigo" in message_normalized or message_clean == "3":
                    pack_type = "amigos"
                    pack_name_es = "Amigos"
                else:
                    return get_text("complete_packages_menu", language)
                
                # Store pack type
                flow["pack_type"] = pack_type
                flow["step"] = "selecting_version"
                
                # Ask if they want basic or premium
                if language == "es":
                    return f"""✅ *Pack {pack_name_es} Seleccionado*

Tenemos 2 versiones:

🎒 *Básico* - Experiencia completa de 1 noche
💎 *Premium* - Todo incluido con actividades extra (2 o 3 noches)

*¿Cuál prefieres?*
Escribe *Básico* o *Premium* 💫

💡 *Recuerda:* Escribe *"Menu"* para volver al *Menú HotBoat* 🚤"""
                else:
                    return f"""✅ *{pack_name_es} Package Selected*

We have 2 versions:

🎒 *Basic* - Complete 1-night experience
💎 *Premium* - All-inclusive with extra activities (2 or 3 nights)

*Which do you prefer?*
Type *Basic* or *Premium* 💫

💡 *Remember:* Type *"Menu"* to return to the *HotBoat Menu* 🚤"""
            
            elif step == "selecting_version":
                # User selects basic or premium
                pack_type = flow["pack_type"]
                
                if "basico" in message_normalized or "basic" in message_normalized:
                    # Basic pack - send image and notify Capitán Tomás
                    pdf_name = f"pack_{pack_type}.jpg"
                    
                    # Notify Capitán Tomás
                    pack_name_display = pack_type.capitalize()
                    await self._notify_capitan_tomas(
                        contact_name,
                        phone_number,
                        [],
                        reason="package_request",
                        extra_info=f"Pack {pack_name_display} Básico"
                    )
                    
                    # Clear flow
                    del conversation["metadata"]["complete_packages_flow"]
                    
                    # Return response to send image
                    response_text = f"""✅ *Pack {pack_name_display} Básico Seleccionado*

Te enviaré la imagen con todos los detalles del pack ⬇️

El *Capitán Tomás* revisará tu solicitud y te contactará para coordinar fechas y pago 👨‍✈️⚓

💡 *Mientras tanto*, escribe *"Menu"* para explorar más del *Menú HotBoat* 🚤"""
                    
                    return {
                        "type": "package_pdf",
                        "pdf_name": pdf_name,
                        "text": response_text
                    }
                
                elif "premium" in message_normalized:
                    # Premium pack - ask for number of nights (2 or 3)
                    flow["step"] = "selecting_nights"
                    
                    if language == "es":
                        return """💎 *Pack Premium Seleccionado*

Los packs premium incluyen actividades extra y arriendo de vehículo.

*¿Cuántas noches prefieres?*
Escribe *2* o *3* 🌙

2️⃣ noches = Más económico
3️⃣ noches = Experiencia completa

💡 *Recuerda:* Escribe *"Menu"* para volver al *Menú HotBoat* 🚤"""
                    else:
                        return """💎 *Premium Package Selected*

Premium packages include extra activities and vehicle rental.

*How many nights do you prefer?*
Type *2* or *3* 🌙

2️⃣ nights = More affordable
3️⃣ nights = Complete experience

💡 *Remember:* Type *"Menu"* to return to the *HotBoat Menu* 🚤"""
                else:
                    # Invalid input
                    return get_text("complete_packages_menu", language)
            
            elif step == "selecting_nights":
                # User selects 2 or 3 nights for premium pack
                pack_type = flow["pack_type"]
                
                if "2" in message_clean:
                    nights = 2
                    pdf_name = f"pack_{pack_type}_premium.jpg"
                elif "3" in message_clean:
                    nights = 3
                    pdf_name = f"pack_{pack_type}_premium.jpg"
                else:
                    if language == "es":
                        return """Por favor escribe *2* o *3* para las noches que prefieres 🌙"""
                    else:
                        return """Please type *2* or *3* for the nights you prefer 🌙"""
                
                # Notify Capitán Tomás
                pack_name_display = pack_type.capitalize()
                await self._notify_capitan_tomas(
                    contact_name,
                    phone_number,
                    [],
                    reason="package_request",
                    extra_info=f"Pack {pack_name_display} Premium - {nights} noches"
                )
                
                # Clear flow
                del conversation["metadata"]["complete_packages_flow"]
                
                # Return response to send image
                response_text = f"""✅ *Pack {pack_name_display} Premium ({nights} Noches) Seleccionado*

Te enviaré la imagen con todos los detalles del pack ⬇️

El *Capitán Tomás* revisará tu solicitud y te contactará para coordinar fechas y pago 👨‍✈️⚓

💡 *Mientras tanto*, escribe *"Menu"* para explorar más del *Menú HotBoat* 🚤"""
                
                return {
                    "type": "package_pdf",
                    "pdf_name": pdf_name,
                    "text": response_text
                }
        
        except Exception as e:
            logger.error(f"Error in complete packages flow: {e}")
            if "complete_packages_flow" in conversation.get("metadata", {}):
                del conversation["metadata"]["complete_packages_flow"]
            return "Lo siento, hubo un error. Escribe *'Menu'* para volver al inicio."
    
    async def _handle_build_package_flow(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> str:
        """Handle build your own package flow"""
        try:
            flow = conversation["metadata"]["build_package_flow"]
            step = flow.get("step")
            language = conversation.get("metadata", {}).get("language", "es")
            message_clean = message.strip().lower()
            
            # Activity mapping
            activities_map = {
                "1": "🚤 HotBoat",
                "2": "🚣 Rafting",
                "3": "🌋 Subida al Volcán",
                "4": "🐴 Cabalgata",
                "5": "🚗 Arriendo de Vehículo (Suzuki New Baleno - $50.000/día)"
            }
            
            if step == "selecting_activities":
                # Check if user wants to finish
                if any(word in message_clean for word in ["terminar", "listo", "done", "finish"]):
                    if not flow["activities"]:
                        return get_text("build_your_package_intro", language)
                    
                    # Ask about accommodation
                    flow["step"] = "asking_accommodation"
                    activities_list = "\n".join(f"• {activities_map[a]}" for a in flow["activities"])
                    return get_text("build_package_ask_accommodation", language).format(activities=activities_list)
                
                # Parse selected activities (e.g., "1, 2, 4" or "1 2 4")
                import re
                numbers = re.findall(r'[1-5]', message_clean)
                
                if numbers:
                    # Add new activities (avoid duplicates)
                    for num in numbers:
                        if num not in flow["activities"]:
                            flow["activities"].append(num)
                    
                    # Automatically move to next step: asking about more activities or accommodation
                    flow["step"] = "asking_more_or_continue"
                    activities_list = "\n".join(f"• {activities_map[a]}" for a in flow["activities"])
                    return f"""✅ *Actividades agregadas a tu pack:*
{activities_list}

*¿Qué quieres hacer ahora?*

1️⃣ Agregar más actividades
2️⃣ Continuar (elegir si quieres alojamiento)

Escribe *1* o *2* 🎒

💡 *Recuerda:* Escribe *"Menu"* para volver al *Menú HotBoat* 🚤"""
                else:
                    return get_text("build_your_package_intro", language)
            
            elif step == "asking_more_or_continue":
                # User chooses to add more activities or continue
                if "1" in message_clean or any(word in message_clean for word in ["agregar", "más", "mas", "more", "add", "adicionar", "mais"]):
                    # Go back to selecting activities
                    flow["step"] = "selecting_activities"
                    return get_text("build_your_package_intro", language)
                elif "2" in message_clean or any(word in message_clean for word in ["continuar", "continue", "seguir", "continuar"]):
                    # Ask about accommodation
                    flow["step"] = "asking_accommodation"
                    activities_list = "\n".join(f"• {activities_map[a]}" for a in flow["activities"])
                    return get_text("build_package_ask_accommodation", language).format(activities=activities_list)
                else:
                    # Invalid response, ask again
                    activities_list = "\n".join(f"• {activities_map[a]}" for a in flow["activities"])
                    return f"""✅ *Actividades en tu pack:*
{activities_list}

*¿Qué quieres hacer ahora?*

1️⃣ Agregar más actividades
2️⃣ Continuar (elegir si quieres alojamiento)

Escribe *1* o *2* 🎒"""
            
            elif step == "asking_accommodation":
                # User answers yes/no for accommodation
                if "1" in message_clean or any(word in message_clean for word in ["si", "sí", "yes", "sim"]):
                    # User wants accommodation - start accommodation flow
                    logger.info("User wants accommodation in build your package - starting accommodation flow")
                    
                    # Save activities in metadata for later
                    conversation["metadata"]["pending_package_activities"] = flow["activities"]
                    
                    # Clear build package flow
                    del conversation["metadata"]["build_package_flow"]
                    
                    # Start accommodation flow
                    conversation["metadata"]["accommodation_flow"] = {
                        "step": "choosing_property",
                        "property": None,
                        "room_type": None,
                        "guests": None,
                        "checkin_date": None,
                        "checkout_date": None
                    }
                    
                    # Return response to send PDF and start accommodation selection
                    return {
                        "type": "accommodations_pdf",
                        "text": get_text("accommodations_only_intro", language)
                    }
                    
                elif "2" in message_clean or any(word in message_clean for word in ["no", "não"]):
                    # User doesn't want accommodation - just notify with activities
                    activities_list = "\n".join(f"• {activities_map[a]}" for a in flow["activities"])
                    
                    package_summary = f"""*Actividades:*
{activities_list}

(Sin alojamiento)"""
                    
                    # Notify Capitán Tomás
                    await self._notify_capitan_tomas(
                        contact_name,
                        phone_number,
                        [],
                        reason="custom_package_request",
                        extra_info=package_summary
                    )
                    
                    # Clear flow
                    del conversation["metadata"]["build_package_flow"]
                    
                    return get_text("build_package_confirmation", language).format(package_summary=package_summary)
                else:
                    # Invalid response, ask again
                    activities_list = "\n".join(f"• {activities_map[a]}" for a in flow["activities"])
                    return get_text("build_package_ask_accommodation", language).format(activities=activities_list)
        
        except Exception as e:
            logger.error(f"Error in build package flow: {e}")
            if "build_package_flow" in conversation.get("metadata", {}):
                del conversation["metadata"]["build_package_flow"]
            return "Lo siento, hubo un error. Escribe *'Menu'* para volver al inicio."
    
    async def _handle_extra_number_selection(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> Optional[str]:
        """Handle user's selection of an extra by number (supports multiple numbers like '5 y 7')"""
        try:
            import re
            message_clean = message.strip()
            message_lower = message_clean.lower()
            language = conversation.get("metadata", {}).get("language", "es")

            # Normalize special emoji-based numbers like 1️⃣8️⃣, 1️⃣9️⃣, 2️⃣0️⃣
            emoji_number_map = {
                "1️⃣8️⃣": "18",
                "1️⃣9️⃣": "19",
                "2️⃣0️⃣": "20",
                "1️⃣": "1",
                "2️⃣": "2",
                "3️⃣": "3",
                "4️⃣": "4",
                "5️⃣": "5",
                "6️⃣": "6",
                "7️⃣": "7",
                "8️⃣": "8",
                "9️⃣": "9",
                "0️⃣": "0",
            }
            if message_clean in emoji_number_map:
                message_clean = emoji_number_map[message_clean]
                message_lower = message_clean
            
            # Check if message contains item descriptions (like "jugo", "helado", "tabla", etc.)
            # If it does, this is NOT a pure ID selection, it's a quantity + description
            item_keywords = [
                'jugo', 'bebida', 'agua', 'lata', 'helado', 'cookies', 'frambuesa',
                'tabla', 'picoteo', 'modo', 'romantico', 'pétalos', 'petalos', 'rosa',
                'vela', 'letra', 'pack', 'video', 'transporte', 'toalla', 'chalas', 'flex'
            ]
            
            # Remove common connectors and numbers to check for item keywords
            words_only = re.sub(r'\b\d+\b', '', message_lower)  # Remove numbers
            words_only = re.sub(r'[,y]', ' ', words_only).strip()  # Remove connectors
            
            # If there are meaningful words left (item descriptions), don't treat as pure IDs
            if any(keyword in words_only for keyword in item_keywords):
                logger.info(f"Message contains item descriptions, not treating as pure IDs: {message_clean}")
                return None  # Let other handlers (like AI or text parser) handle it
            
            # Extract all numbers from the message (support formats like "5 y 7", "5, 7", "5 7", etc.)
            numbers = re.findall(r'\b(\d+)\b', message_clean)

            # If we couldn't extract numbers but the clean message is a known shortcut
            if not numbers and message_clean in ["18", "19", "20"]:
                numbers = [message_clean]
            
            # Check for special commands first (18, 19, 20)
            if "18" in numbers:
                # Ver extras - mostrar menú de nuevo
                logger.info("User selected option 18: Ver extras")
                # Don't clear awaiting_extra_selection, keep them in extras mode
                return self.faq_handler.get_response("extras", language)
            
            if "19" in numbers:
                # Menu principal
                logger.info("User selected option 19: Menu principal")
                conversation["metadata"]["awaiting_extra_selection"] = False
                language = conversation.get("metadata", {}).get("language", "es")
                return self._get_main_menu_message(language)
            
            if "20" in numbers:
                # Proceder con el pago
                logger.info("User selected option 20: Proceder con el pago")
                conversation["metadata"]["awaiting_extra_selection"] = False
                cart = await self.cart_manager.get_cart(phone_number)
                if not cart:
                    return "🛒 Tu carrito está vacío. Agrega items antes de confirmar."
                
                # Check if reservation exists
                has_reservation = any(item.item_type == "reservation" for item in cart)
                if not has_reservation:
                    return self._cart_needs_reservation_message(conversation)
                
                total = self.cart_manager.calculate_total(cart)
                reservation = next((item for item in cart if item.item_type == "reservation"), None)
                
                confirm_message = "✅ *Solicitud de Reserva Recibida*\n\n"
                confirm_message += f"📅 *Detalles de tu Solicitud:*\n"
                confirm_message += f"   Fecha: {reservation.metadata.get('date')}\n"
                confirm_message += f"   Horario: {reservation.metadata.get('time')}\n"
                confirm_message += f"   Personas: {reservation.quantity}\n\n"
                
                if len(cart) > 1:
                    confirm_message += f"✨ *Extras solicitados:*\n"
                    for item in cart:
                        if item.item_type == "extra":
                            confirm_message += f"   • {item.name}\n"
                    confirm_message += "\n"
                
                confirm_message += f"💰 *Total estimado: ${total:,}*\n\n"
                confirm_message += f"📞 *El Capitán Tomás se comunicará contigo pronto por WhatsApp o teléfono para confirmar tu reserva y coordinar el pago* 👨‍✈️\n\n"
                confirm_message += f"Por mientras, envíanos tu *email* y *nombre completo* por favor 📝\n\n"
                confirm_message += f"¡Gracias por elegir HotBoat! 🚤🌊"
                
                # Send notification to Capitán Tomás BEFORE clearing cart
                await self._notify_capitan_tomas(contact_name, phone_number, cart, reason="reservation")
                
                # Clear cart after confirmation
                await self.cart_manager.clear_cart(phone_number)
                
                return confirm_message
            
            # Filter to only valid extra numbers (1-17)
            valid_numbers = [n for n in numbers if n in EXTRAS_NUMBER_MAP]
            
            if not valid_numbers:
                logger.info(f"No valid extra numbers found in: {message_clean}")
                return None
            
            logger.info(f"User selected extras: {valid_numbers}")

            warning_message = await self._require_reservation_for_extras(phone_number, conversation)
            if warning_message:
                return warning_message
            
            # DON'T clear awaiting_extra_selection here - keep user in extras mode
            # It will be cleared when they explicitly choose to exit (option 19 or 20)
            # or when they choose a cart option
            
            # Check if any of the selections is helado (6) - needs special handling
            if "6" in valid_numbers:
                # If helado is selected (alone or with others), handle it specially
                if len(valid_numbers) == 1:
                    # Only helado selected
                    conversation["metadata"]["awaiting_ice_cream_flavor"] = True
                    conversation["metadata"]["pending_ice_cream_quantity"] = 1
                    return """🍦 *Tenemos 2 sabores de helado:*

1️⃣ Cookies & Cream 🍪
2️⃣ Frambuesa a la Crema con Chocolate Belga 🍫

Precio: $3,500 c/u

¿Cuál sabor prefieres? (escribe el número) 🚤"""
                else:
                    # Helado + other items: we'll need to ask about helado first
                    # Save the other items for later
                    other_numbers = [n for n in valid_numbers if n != "6"]
                    conversation["metadata"]["pending_extras"] = other_numbers
                    conversation["metadata"]["awaiting_ice_cream_flavor"] = True
                    conversation["metadata"]["pending_ice_cream_quantity"] = 1
                    return """🍦 *Has seleccionado helado junto con otros extras.*

Primero, elige el sabor de helado:

1️⃣ Cookies & Cream 🍪
2️⃣ Frambuesa a la Crema con Chocolate Belga 🍫

Precio: $3,500 c/u

¿Cuál sabor prefieres? (escribe el número) 🚤"""
            
            # No helado in selection - add all extras to cart
            added_extras = []
            failed_extras = []
            
            for number in valid_numbers:
                extra_name = EXTRAS_NUMBER_MAP[number]
                logger.info(f"Adding extra #{number}: {extra_name}")
                
                # Try to parse and add the extra to cart
                extra_item = self.cart_manager.parse_extra_from_message(extra_name)
                if extra_item:
                    await self.cart_manager.add_item(phone_number, contact_name, extra_item)
                    added_extras.append(extra_item.name)
                else:
                    logger.error(f"Could not parse extra: {extra_name}")
                    failed_extras.append(extra_name)
            
            # Build response message
            if added_extras:
                cart = await self.cart_manager.get_cart(phone_number)
                if len(added_extras) == 1:
                    response = f"✅ *{added_extras[0]} agregado al carrito*\n\n"
                else:
                    response = f"✅ *Extras agregados al carrito:*\n"
                    for extra in added_extras:
                        response += f"  • {extra}\n"
                    response += "\n"
                
                response += f"{self.cart_manager.format_cart_message(cart)}\n\n"
                response += "📋 *¿Qué deseas hacer?*\n\n"
                response += "• Escribe 1-17 para agregar más extras\n"
                response += "• 1️⃣8️⃣ Ver menú de extras completo\n"
                response += "• 1️⃣9️⃣ Menu principal\n"
                response += "• 2️⃣0️⃣ Proceder con el pago\n\n"
                response += "¿Qué opción eliges, grumete?"
                
                if failed_extras:
                    response += f"\n\n⚠️ No se pudieron agregar: {', '.join(failed_extras)}"
                
                return response
            else:
                return "Lo siento, hubo un error agregando esos extras. ¿Podrías intentar de nuevo?"
            
        except Exception as e:
            logger.error(f"Error handling extra number selection: {e}")
            import traceback
            traceback.print_exc()
            conversation["metadata"]["awaiting_extra_selection"] = False
            return "Hubo un error procesando tu selección. Por favor, intenta de nuevo."
    
    @staticmethod
    def _spans_overlap(span_a: tuple, span_b: tuple) -> bool:
        """Check if two spans (start, end) overlap."""
        return span_a[0] < span_b[1] and span_b[0] < span_a[1]
    
    def _build_extra_pattern(self, keyword: str) -> str:
        """Create a regex pattern for a given extra keyword."""
        escaped = re.escape(keyword).replace(r'\ ', r'\s+')
        # Optional quantity before the keyword, allowing variants like "2x jugos" or "2 por jugos"
        return rf'(?<!\w)(?:(?P<qty>\d+)\s*(?:x|por)?\s*)?(?:de\s+)?{escaped}(?!\w)'
    
    def _extract_extras_from_message(self, message: str):
        """
        Extract extras from a free-form message.
        Returns a list of dicts with keys: key (catalog synonym), quantity, order.
        """
        normalized = self._convert_written_numbers_to_digits(message)
        text = normalized.lower()
        text = text.replace('\n', ' ')
        text = re.sub(r'[.,;]', ' ', text)
        
        matches = []
        used_spans = []
        
        for keyword in self.extra_keywords:
            pattern = self._build_extra_pattern(keyword)
            for match in re.finditer(pattern, text):
                span = match.span()
                if any(self._spans_overlap(span, used) for used in used_spans):
                    continue
                
                qty_str = match.groupdict().get("qty")
                quantity = int(qty_str) if qty_str else 1
                
                matches.append({
                    "key": keyword,
                    "quantity": quantity,
                    "order": span[0]
                })
                used_spans.append(span)
        
        matches.sort(key=lambda item: item["order"])
        return matches
    
    async def _try_parse_multiple_extras(self, message: str, phone_number: str, contact_name: str, conversation: dict) -> Optional[str]:
        """Parse messages that list several extras (e.g., '1 jugo y 2 helados')."""
        try:
            extracted_extras = self._extract_extras_from_message(message)
            if not extracted_extras:
                return None
            
            warning_message = await self._require_reservation_for_extras(phone_number, conversation)
            if warning_message:
                return warning_message
            
            added_items = []
            needs_ice_cream_flavor = False
            ice_cream_quantity = 0
            
            for extra_info in extracted_extras:
                keyword = extra_info["key"]
                quantity = max(1, extra_info["quantity"])
                
                extra_item = self.cart_manager.parse_extra_from_message(keyword)
                if not extra_item:
                    continue
                
                # Generic ice cream requires flavor selection later
                if "helado individual" in extra_item.name.lower() and "(" not in extra_item.name.lower():
                    needs_ice_cream_flavor = True
                    ice_cream_quantity += quantity
                    continue
                
                extra_item.quantity = quantity
                await self.cart_manager.add_item(phone_number, contact_name, extra_item)
                if quantity > 1:
                    added_items.append(f"{quantity}x {extra_item.name}")
                else:
                    added_items.append(extra_item.name)
            
            if needs_ice_cream_flavor:
                if not conversation.get("metadata"):
                    conversation["metadata"] = {}
                conversation["metadata"]["awaiting_ice_cream_flavor"] = True
                conversation["metadata"]["pending_ice_cream_quantity"] = ice_cream_quantity or 1
                
                quantity_text = (
                    f"los {ice_cream_quantity} helados" if ice_cream_quantity > 1 else "el helado"
                )
                
                intro = ""
                if added_items:
                    intro = "✅ *Extras agregados al carrito:*\n"
                    intro += "\n".join(f"• {item}" for item in added_items) + "\n\n"
                
                return f"""{intro}🍦 *Tenemos 2 sabores de helado:*

1️⃣ Cookies & Cream 🍪
2️⃣ Frambuesa a la Crema con Chocolate Belga 🍫

Precio: $3,500 c/u

¿Cuál sabor prefieres para {quantity_text}? (escribe el número) 🚤"""
            
            if added_items:
                cart = await self.cart_manager.get_cart(phone_number)
                items_text = "\n".join([f"• {item}" for item in added_items])
                return (
                    "✅ *Items agregados al carrito:*\n\n"
                    f"{items_text}\n\n{self.cart_manager.format_cart_message(cart)}\n\n"
                    "📋 *¿Qué deseas hacer?*\n\n"
                    "• Escribe 1-17 para agregar más extras\n"
                    "• 1️⃣8️⃣ Ver menú de extras completo\n"
                    "• 1️⃣9️⃣ Menú principal\n"
                    "• 2️⃣0️⃣ Proceder con el pago\n"
                    "• Escribe *vaciar* para vaciar el carrito\n\n"
                    "¿Qué opción eliges, grumete?"
                )
            
            return None
        except Exception as e:
            logger.error(f"Error parsing multiple extras: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    async def _try_parse_extra_with_ai(self, message: str, phone_number: str, contact_name: str, conversation: dict = None) -> Optional[str]:
        """
        Deterministically parse a single extra from free text (e.g., '2 jugos', 'una tabla grande').
        Kept same method name for compatibility with existing calls.
        """
        if conversation is None:
            conversation = {"metadata": {}}
        
        try:
            extracted_extras = self._extract_extras_from_message(message)
            if not extracted_extras:
                return None
            
            warning_message = await self._require_reservation_for_extras(phone_number, conversation)
            if warning_message:
                return warning_message
            
            # If multiple extras detected, delegate to multi-extra handler
            if len(extracted_extras) > 1:
                return await self._try_parse_multiple_extras(message, phone_number, contact_name, conversation)
            
            extra_info = extracted_extras[0]
            keyword = extra_info["key"]
            quantity = max(1, extra_info["quantity"])
            
            extra_item = self.cart_manager.parse_extra_from_message(keyword)
            if not extra_item:
                return None
            
            # Handle generic ice cream (ask for flavor)
            if "helado individual" in extra_item.name.lower() and "(" not in extra_item.name.lower():
                if not conversation.get("metadata"):
                    conversation["metadata"] = {}
                conversation["metadata"]["awaiting_ice_cream_flavor"] = True
                conversation["metadata"]["pending_ice_cream_quantity"] = quantity
                
                quantity_text = f"los {quantity} helados" if quantity > 1 else "el helado"
                return f"""🍦 *Tenemos 2 sabores de helado:*

1️⃣ Cookies & Cream 🍪
2️⃣ Frambuesa a la Crema con Chocolate Belga 🍫

Precio: $3,500 c/u

¿Cuál sabor prefieres para {quantity_text}? (escribe el número) 🚤"""
            
            extra_item.quantity = quantity
            await self.cart_manager.add_item(phone_number, contact_name, extra_item)
            cart = await self.cart_manager.get_cart(phone_number)
            
            if conversation:
                conversation["metadata"]["awaiting_extra_selection"] = True
            
            response = f"✅ *{extra_item.name}"
            if quantity > 1:
                response += f" x{quantity}"
            response += f" agregado al carrito*\n\n{self.cart_manager.format_cart_message(cart)}\n\n"
            response += "📋 *¿Qué deseas hacer?*\n\n"
            response += "• Escribe 1-17 para agregar más extras\n"
            response += "• 1️⃣8️⃣ Ver menú de extras completo\n"
            response += "• 1️⃣9️⃣ Menu principal\n"
            response += "• 2️⃣0️⃣ Proceder con el pago\n\n"
            response += "¿Qué opción eliges, grumete?"
            return response
        except Exception as e:
            logger.error(f"Error parsing extra from text: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def _is_reservation_confirm(self, message: str) -> bool:
        """Check if message is confirming a reservation"""
        keywords = ["reservar", "reserva", "quiero ese", "confirmo", "ese horario", "ese día"]
        return any(keyword in message for keyword in keywords)
    
    def _convert_written_numbers_to_digits(self, message: str) -> str:
        """
        Convert written numbers to digits in Spanish
        Example: "dos personas" -> "2 personas"
        """
        number_words = {
            'dos': '2',
            'tres': '3',
            'cuatro': '4',
            'cinco': '5',
            'seis': '6',
            'siete': '7',
            'ocho': '8',
            'nueve': '9',
            'diez': '10',
            'once': '11',
            'doce': '12',
            'trece': '13',
            'catorce': '14',
            'quince': '15',
            'dieciseis': '16',
            'dieciséis': '16',
            'diecisiete': '17',
            'dieciocho': '18',
            'diecinueve': '19',
            'veinte': '20',
            'veintiuno': '21',
            'veintiuna': '21'
        }
        
        message_lower = message.lower()
        result = message
        
        # Replace written numbers with digits
        for word, digit in number_words.items():
            # Use word boundaries to avoid replacing parts of other words
            import re
            pattern = r'\b' + word + r'\b'
            result = re.sub(pattern, digit, result, flags=re.IGNORECASE)
        
        return result

    def _parse_party_size(self, message: str) -> Optional[Tuple[int, int]]:
        """
        Parse adults/children counts from a free-text reply.
          "2 adultos, 3 niños" / "2 adultos y 3 niños" -> (2, 3)
          "4 adultos" (sin niños mencionados)          -> (4, 0)
          "4" (número suelto, compatibilidad)          -> (4, 0) — se asume todo adultos
          "3 niños" (niños sin adultos, ambiguo)       -> None — hay que pedir aclaración, no adivinar
          nada parseable                               -> None
        """
        text = self._convert_written_numbers_to_digits(message).lower()
        adults_match = re.search(r'(\d+)\s*adult', text)
        children_match = re.search(r'(\d+)\s*ni[ñn][oa]', text)
        if adults_match:
            adults = int(adults_match.group(1))
            children = int(children_match.group(1)) if children_match else 0
            return (adults, children)
        if children_match:
            return None
        numbers = re.findall(r'\d+', text)
        if numbers:
            return (int(numbers[0]), 0)
        return None

    async def _try_parse_reservation_from_message(self, message: str, phone_number: str, conversation: dict = None):
        """Try to parse reservation from message (date, time, capacity)"""
        try:
            # First, convert written numbers to digits
            message = self._convert_written_numbers_to_digits(message)
            
            message_lower = message.lower().strip()
            logger.info(f"Trying to parse reservation from: '{message_lower}'")
            
            # Quick exit for simple messages
            if len(message_lower) < 10 or message_lower in ['hola', 'si', 'no', 'gracias', 'ok', 'okay']:
                logger.debug(f"Message too short or simple, skipping: '{message_lower}'")
                return None
            
            # Check if this looks like a reservation intent
            # Look for patterns: "a las [hora] para [X] personas", "[día] a las [hora]", etc.
            has_person_word = 'persona' in message_lower or 'personas' in message_lower
            has_reservation_pattern = any([
                'a las' in message_lower and has_person_word,
                'para' in message_lower and has_person_word and any(c.isdigit() for c in message_lower),
                any(day in message_lower for day in ['lunes', 'martes', 'miércoles', 'miercoles', 'jueves', 'viernes', 'sábado', 'sabado', 'domingo']) and 'a las' in message_lower
            ])
            
            if not has_reservation_pattern:
                logger.debug(f"No reservation pattern detected in: '{message_lower}'")
                return None
            
            logger.info(f"Reservation pattern detected in: '{message_lower}'")
        except Exception as e:
            logger.warning(f"Error in reservation pattern check: {e}")
            import traceback
            traceback.print_exc()
            return None
        
        try:
            # Patterns to detect reservation intent
            reservation_patterns = [
                # ORDEN: día + para + personas + a las + hora
                r'\bel\s+(\w+)\s+para\s+(\d+)\s+personas?\s+a\s+las\s+(\d{1,2}):?(\d{0,2})\b',  # "el martes para 3 personas a las 18:00"
                r'\b(\w+)\s+para\s+(\d+)\s+personas?\s+a\s+las\s+(\d{1,2}):?(\d{0,2})\b',  # "martes para 3 personas a las 18:00"
                r'\b(\w+)\s+para\s+(\d+)\s+personas?\s+a\s+las\s+(\d{1,2})\b',  # "martes para 3 personas a las 18"
                # ORDEN: día + número + a las + hora + para + personas
                r'\b(\w+)\s+(\d{1,2})\s+a\s+las\s+(\d{1,2})\s+para\s+(\d+)\s+personas?\b',  # "miércoles 5 a las 21 para 2 personas"
                # ORDEN: día + a las + hora + para + personas
                r'\bel\s+(\w+)\s+a\s+las\s+(\d{1,2}):?(\d{0,2})\s+para\s+(\d+)\s+personas?\b',  # "el martes a las 16:00 para 3 personas"
                r'\bel\s+(\w+)\s+a\s+las\s+(\d{1,2})\s+para\s+(\d+)\s+personas?\b',  # "el martes a las 16 para 3 personas"
                r'\b(\w+)\s+a\s+las\s+(\d{1,2}):?(\d{0,2})\s+para\s+(\d+)\s+personas?\b',  # "martes a las 16:00 para 3 personas"
                r'\b(\w+)\s+a\s+las\s+(\d{1,2})\s+para\s+(\d+)\s+personas?\b',  # "martes a las 16 para 3 personas"
                # ORDEN: día + hora:minutos + personas
                r'\b(\w+)\s+(\d{1,2}):(\d{2})\s+(\d+)\s+personas?\b',  # "martes 16:00 3 personas"
                # ORDEN: día del mes + de + mes + a las + hora + para + personas
                r'\b(\d{1,2})\s+de\s+(\w+)\s+a\s+las\s+(\d{1,2}):?(\d{0,2})\s+para\s+(\d+)\s+personas?\b',  # "4 de noviembre a las 16:00 para 3 personas"
                r'\b(\d{1,2})\s+de\s+(\w+)\s+a\s+las\s+(\d{1,2})\s+para\s+(\d+)\s+personas?\b',  # "4 de noviembre a las 16 para 3 personas"
                # ORDEN: a las + hora + para + personas (sin día específico)
                r'\ba\s+las\s+(\d{1,2}):?(\d{0,2})\s+para\s+(\d+)\s+personas?\b',  # "a las 16:00 para 3 personas"
                r'\ba\s+las\s+(\d{1,2})\s+para\s+(\d+)\s+personas?\b',  # "a las 16 para 3 personas"
            ]
            
            import re
            from datetime import datetime, timedelta
            import pytz
            
            CHILE_TZ = pytz.timezone('America/Santiago')
            now = datetime.now(CHILE_TZ)
            
            # Spanish day names mapping to day of week
            spanish_days = {
                'lunes': 0, 'martes': 1, 'miercoles': 2, 'miércoles': 2,
                'jueves': 3, 'viernes': 4, 'sabado': 5, 'sábado': 5,
                'domingo': 6
            }
            
            # Try each pattern
            for i, pattern in enumerate(reservation_patterns):
                match = re.search(pattern, message_lower)
                if match:
                    logger.info(f"Pattern {i} matched: {pattern}")
                    groups = match.groups()
                    logger.info(f"Groups: {groups}")
                    
                    # Extract capacity (always the last number)
                    capacity = None
                    for group in reversed(groups):
                        if group.isdigit() and int(group) >= 2 and int(group) <= 7:
                            capacity = int(group)
                            break
                    
                    if not capacity:
                        continue
                    
                    # Extract time (usually a number between 9-21)
                    # Also handle 24-hour format (16 = 4pm = 15:00 in our system)
                    time_hour = None
                    for group in groups:
                        if group.isdigit():
                            hour = int(group)
                            # Handle 24-hour format: 16 = 15:00, 18 = 18:00, etc.
                            if 9 <= hour <= 21:
                                # Convert to our operating hours format (9, 12, 15, 18, 21)
                                if hour == 16:
                                    time_hour = 15  # 16:00 = 15:00 (3pm slot)
                                elif hour == 10:
                                    time_hour = 9   # 10:00 = 09:00 (9am slot)
                                elif hour in [9, 12, 15, 18, 21]:
                                    time_hour = hour
                                else:
                                    # Round to nearest available slot
                                    available_slots = [9, 12, 15, 18, 21]
                                    time_hour = min(available_slots, key=lambda x: abs(x - hour))
                                break
                    
                    if not time_hour:
                        continue
                    
                    # Extract date
                    date_str = None
                    day_name = None
                    day_number = None
                    month_name = None
                    
                    # Check if it's a day name (lunes, martes, etc.)
                    for group in groups:
                        if group.lower() in spanish_days:
                            day_name = group.lower()
                            break
                    
                    # Check if it's "4 de noviembre" format
                    if len(groups) >= 4:
                        # Pattern: "4 de noviembre a las 16 para 3 personas"
                        if groups[0].isdigit() and groups[1] == 'de':
                            day_number = int(groups[0])
                            month_name = groups[2].lower()
                    
                    # Try to resolve the date
                    target_date = None
                    
                    if day_name:
                        # User said "martes" - find next Tuesday
                        target_dow = spanish_days[day_name]
                        current_dow = now.weekday()
                        days_ahead = target_dow - current_dow
                        if days_ahead <= 0:  # Target day already happened this week
                            days_ahead += 7
                        target_date = (now + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
                        # Format date in Spanish
                        spanish_months = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
                                         'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']
                        date_str = f"{target_date.day} de {spanish_months[target_date.month - 1]} {target_date.year}"
                    
                    elif day_number and month_name:
                        # User said "4 de noviembre"
                        month_num = SPANISH_MONTHS.get(month_name)
                        if month_num:
                            year = now.year
                            try:
                                target_date = datetime(year, month_num, day_number, 0, 0, 0)
                                target_date = CHILE_TZ.localize(target_date)
                                if target_date < now:
                                    target_date = datetime(year + 1, month_num, day_number, 0, 0, 0)
                                    target_date = CHILE_TZ.localize(target_date)
                                # Format date in Spanish
                                spanish_months = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
                                                 'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']
                                date_str = f"{target_date.day} de {spanish_months[target_date.month - 1]} {target_date.year}"
                            except ValueError:
                                continue
                    
                    if target_date and time_hour:
                        # Format time as HH:00
                        time_str = f"{time_hour:02d}:00"
                        
                        # Create full datetime for validation
                        reservation_datetime = target_date.replace(hour=time_hour, minute=0, second=0, microsecond=0)
                        
                        # Validate minimum 4 hours advance booking
                        too_soon, hours_ahead = is_reservation_too_soon(reservation_datetime, now)
                        if too_soon:
                            logger.info(f"Reservation too soon: {hours_ahead:.1f} hours ahead (minimum 4 hours required)")
                            # Return None to reject this reservation - will be caught and user notified
                            continue
                        
                        # Segundo paso liviano (no toca los 11 patrones de arriba, que
                        # siguen anclados a "N personas"): si el mismo mensaje también
                        # menciona niños explícitamente (ej. "...para 2 adultos y 3
                        # niños"), aplica el descuento correspondiente. Best-effort —
                        # frases raras que no matcheen "adultos"/"niños" siguen
                        # cobrando la tarifa llena sin el descuento, como hoy.
                        children_in_message = 0
                        parsed_ac = self._parse_party_size(message_lower)
                        if parsed_ac and parsed_ac[1] > 0 and 2 <= (parsed_ac[0] + parsed_ac[1]) <= 7:
                            children_in_message = parsed_ac[1]
                            capacity = parsed_ac[0] + parsed_ac[1]

                        logger.info(f"Parsed reservation: date={date_str}, time={time_str}, capacity={capacity}, children={children_in_message}, hours_ahead={hours_ahead:.1f}")

                        # Verify the slot is available (optional check)
                        # For now, we'll trust the user and add it

                        # Create reservation item
                        reservation_item = self.cart_manager.create_reservation_item(
                            date=date_str,
                            time=time_str,
                            capacity=capacity,
                            children=children_in_message
                        )
                        
                        logger.info(f"Created reservation item: {reservation_item}")
                        return reservation_item
                    else:
                        logger.warning(f"Could not parse date or time: target_date={target_date}, time_hour={time_hour}")
            
            logger.info("No pattern matched or could not extract reservation details")
            return None
        except Exception as e:
            logger.warning(f"Error parsing reservation from message: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def _should_interpret_as_menu(self, message_text: str, conversation: dict) -> bool:
        """
        Determine if a number (1-6) should be interpreted as a menu option.
        Returns True only if we're in a menu context, not in the middle of another conversation flow.

        Args:
            message_text: The user's message
            conversation: The conversation context

        Returns:
            bool: True if the number should be treated as a menu option
        """
        # CRITICAL: If user is in any active flow, DON'T interpret as menu
        metadata = conversation.get("metadata", {})
        active_flows = [
            "experience_flow",
            "accommodation_flow",
            "complete_packages_flow",
            "build_package_flow",
            "awaiting_party_size",
            "awaiting_reservation_date",
            "awaiting_reservation_time",
            "awaiting_extra_selection",
            "awaiting_ice_cream_flavor",
            "awaiting_packages_submenu",
            "awaiting_experience_menu"
        ]
        
        for flow in active_flows:
            if metadata.get(flow):
                logger.info(f"User in active flow '{flow}', NOT treating as menu option")
                return False
        
        # If the message contains more than just a number, it's not a menu selection
        # e.g., "2 personas", "somos 3", etc.
        message_lower = message_text.lower().strip()
        
        # If message has words in addition to the number, check if they're menu-related
        words = message_lower.split()
        if len(words) > 1:
            # Check if it's just emoji numbers like "2️⃣"
            if message_text.strip() not in ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣"]:
                # Allow multiple numbers (e.g., "1 2 3") - check if all words are numbers or separators
                import re
                # Remove numbers, spaces, commas, and connectors
                cleaned = re.sub(r'[1-6\s,yande]+', '', message_lower)
                # If there's minimal extra text, it's likely multiple menu numbers
                if len(cleaned) <= 2:
                    logger.info(f"Message appears to be multiple menu numbers: {message_text}")
                    # Don't return False here - let it continue to check context
                else:
                    logger.info(f"Message has multiple words, not treating as menu: {message_text}")
                    return False
        
        # If message contains words like "personas", "persona", "somos", "seremos", etc.
        # it's definitely NOT a menu selection
        person_keywords = ["persona", "personas", "somos", "seremos", "serían", "seríamos", "gente", "adultos", "niños"]
        if any(keyword in message_lower for keyword in person_keywords):
            logger.info(f"Message contains person-related keywords, not treating as menu: {message_text}")
            return False
        
        # Check conversation history length
        history = conversation.get("messages", [])
        
        # If it's the first few messages (within first 3 user messages), likely a menu selection
        user_messages = [m for m in history if m.get("sender") == "user"]
        if len(user_messages) <= 3:
            logger.info(f"Early in conversation ({len(user_messages)} user messages), treating as menu")
            return True
        
        # Check if the last bot message contained the menu
        # (user might be responding to the menu after seeing it again)
        if history:
            last_bot_message = None
            for msg in reversed(history):
                if msg.get("sender") == "bot":
                    last_bot_message = msg.get("message", "")
                    break
            
            if last_bot_message:
                # Check if menu options were shown in last bot message
                menu_indicators = [
                    "1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣",
                    "qué número eliges",
                    "elige un número",
                    "número del 1 al 6",
                    "puedes preguntarme por"
                ]
                
                if any(indicator in last_bot_message.lower() for indicator in menu_indicators):
                    logger.info("Last bot message contained menu, treating number as menu option")
                    return True
        
        # Check if user recently asked for "menu"
        recent_messages = history[-5:] if len(history) >= 5 else history
        for msg in recent_messages:
            if msg.get("sender") == "user":
                msg_text = msg.get("message", "").lower()
                if "menu" in msg_text or "menú" in msg_text or "opciones" in msg_text:
                    logger.info("User recently asked for menu, treating as menu option")
                    return True
        
        # Default: if we're deep in conversation and no menu context, DON'T treat as menu
        logger.info(f"No menu context found, NOT treating as menu option (conversation has {len(user_messages)} user messages)")
        return False








