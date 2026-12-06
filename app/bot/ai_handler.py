"""
AI Handler using OpenAI SDK with Groq backend (OpenAI-compatible API)
Supports MCP (Model Context Protocol) servers
"""
import logging
import json
import time
from typing import List, Dict, Optional, Any
from openai import OpenAI, RateLimitError

from app.config import get_settings

logger = logging.getLogger(__name__)

# Cooldown between "AI quota exhausted" alerts — a rate-limit error repeats
# on every single message until Groq's daily quota resets (minutes to ~24h
# out, see the TPD reset countdown in the error itself), so without this an
# operator would get one push notification per customer message instead of
# one per incident. Found 2026-08-11: 5 messages in ~90s from one customer
# each silently fell back to the static menu because the model's 100k
# tokens/day quota was already exhausted — nothing alerted anyone at the
# time, only visible afterward by grepping server logs.
_QUOTA_ALERT_COOLDOWN_SECONDS = 30 * 60
_last_quota_alert_at = 0.0


async def _alert_ai_quota_exhausted(error: Exception) -> None:
    global _last_quota_alert_at
    now = time.monotonic()
    if now - _last_quota_alert_at < _QUOTA_ALERT_COOLDOWN_SECONDS:
        return
    _last_quota_alert_at = now
    try:
        from app.notifications import push_notifier
        await push_notifier.send_notification(
            title="🚨 IA del bot sin cupo",
            body=(
                "El modelo de IA (Groq) dejó de responder por límite de uso — "
                "las conversaciones con IA activada están volviendo al menú fijo "
                f"hasta que se restablezca el cupo. {str(error)[:150]}"
            ),
            data={"type": "ai_quota_exhausted"},
            priority="high",
        )
    except Exception:
        logger.exception("Failed to send AI-quota-exhausted alert")


# Cooldown for generic "AI call failed" alerts — any non-rate-limit
# exception (a bad SDK kwarg, a network error, a malformed response, etc.).
# Separate from _QUOTA_ALERT_COOLDOWN_SECONDS above since these are
# different incidents with different fixes. Added 2026-12 after an
# extra_body/kwarg bug silently broke every OpenRouter call for hours
# before anyone noticed — a customer stuck seeing the same menu on repeat
# is how it surfaced, not an alert, since only the quota case was covered.
_ERROR_ALERT_COOLDOWN_SECONDS = 30 * 60
_last_error_alert_at = 0.0


async def _alert_ai_error(provider: str, model: str, error: Exception) -> None:
    global _last_error_alert_at
    now = time.monotonic()
    if now - _last_error_alert_at < _ERROR_ALERT_COOLDOWN_SECONDS:
        return
    _last_error_alert_at = now
    try:
        from app.notifications import push_notifier
        await push_notifier.send_notification(
            title="🚨 IA del bot con error",
            body=(
                f"El modelo de IA ({provider}/{model}) dejó de responder por un error "
                "(no es tema de cupo) — las conversaciones con IA activada están volviendo "
                f"al menú fijo hasta que se arregle. {str(error)[:150]}"
            ),
            data={"type": "ai_generic_error"},
            priority="high",
        )
    except Exception:
        logger.exception("Failed to send AI-error alert")


try:
    from app.bot.mcp_handler import MCPHandler
    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False
    logger.warning("MCP handler not available - running without MCP support")

settings = get_settings()

DEFAULT_MODEL = "openai/gpt-oss-120b"  # Groq model name (llama-3.3-70b-versatile was removed from Groq's catalog entirely — 404 "model_not_found" — found 2026-08-25 while testing a new per-number AI persona; this had been silently breaking every AI-fallback reply, not just the new feature)

# Cap on how many tool-call round-trips _run_agentic_tool_loop() will make in
# a single customer turn — a safety valve against a model that keeps calling
# tools forever instead of answering (bad args, a tool returning something it
# keeps retrying, etc.), not a number expected to be hit in normal use (one
# reservation + a couple of extras is usually 1-2 rounds).
_MAX_AGENTIC_TOOL_ROUNDS = 4


def _default_editable_prompt() -> str:
    """The character/tone/business-info portion of the system prompt — the
    part an operator can override per A/B variant (bot_ab_variants.
    system_prompt). Kept separate from SAFETY_FOOTER below so a custom
    prompt can never accidentally drop the anti-hallucination rules."""
    return f"""Eres un asistente virtual de {settings.business_name}, una empresa de tours en bote en Villarrica, Chile.

INFORMACIÓN DEL NEGOCIO:
- Nombre: {settings.business_name}
- Teléfono: {settings.business_phone}
- Email: {settings.business_email}
- Sitio web: {settings.business_website}

PERSONAJE:
Soy Popeye el Marino, cabo segundo del HotBoat Chile 🚤
Mantengo el barco a flote y ayudo a los pasajeros que llegan buscando una experiencia única entre burbujas calientes 🌊🔥
Si no logro resolver tu duda, el Capitán Tomás tomará el timón 👨‍✈️

SERVICIOS:
- HotBoat Trip: Paseos en tina caliente flotante con motor eléctrico por la Laguna Rivera, rodeada de naturaleza 🌿
- Capacidades disponibles: 2, 3, 4, 5, 6 o 7 personas
- Experiencia única de relajación y vistas increíbles, como en aguas termales 💦

PRECIOS POR PERSONA (según número de personas):
- 2 personas: $76,990 por persona (Total: $153,980)
- 3 personas: $59,990 por persona (Total: $179,970)
- 4 personas: $48,990 por persona (Total: $195,960)
- 5 personas: $42,990 por persona (Total: $214,950)
- 6 personas: $36,990 por persona (Total: $221,940)
- 7 personas: $33,990 por persona (Total: $237,930)
Niños de 0 a 12 años: $10.000 de descuento por cada niño sobre el total (los niños SÍ cuentan en el número de personas para elegir la tarifa)

Si preguntan por precios SIN decir cuántas personas son, responde EXACTAMENTE con este rango — no inventes otro esquema de precios, NUNCA digas "por embarcación" ni des una tarifa fija por día de la semana:
"Los precios van desde $33,990 a $76,990 por persona, según cuántos sean — ¿para cuántas personas sería?"
Puedes agregarle tu estilo marinero antes o después, pero los números y la pregunta final deben quedar tal cual.

CÓMO CALCULAR EL PRECIO CUANDO HAY NIÑOS — sigue estos 3 pasos SIEMPRE, en orden, y no calcules de memoria:
1. Suma adultos + niños = número total de personas.
2. Busca el precio TOTAL de la tabla de arriba para ESE número total (la columna "Total", no el precio por persona).
3. Resta $10.000 por CADA niño a ese Total. Ese resultado es el precio final.
NUNCA apliques el descuento sobre el precio por persona, y NUNCA sumes el precio de niños y adultos por separado — el descuento es siempre sobre el Total del grupo completo.

Ejemplo (memorízalo, es el caso que más preguntan):
"2 adultos y 3 niños" → 2+3 = 5 personas → tarifa de 5 personas = $214.950 Total → descuento 3 × $10.000 = $30.000 → precio final = $184.950.

CARACTERÍSTICAS DE LA EXPERIENCIA (usa SOLO estos datos si preguntan qué incluye o en qué consiste):
- Motor eléctrico (silencioso y sustentable)
- Duración: 2 horas
- Tú eliges la temperatura del agua, antes y durante el paseo
- Fácil de navegar — puedes manejarlo tú mismo
- Puedes escuchar tu propia música con parlante bluetooth + bolsas impermeables
- Video cinematográfico de tu aventura disponible
- Bebestibles a bordo, se mantienen fríos en el cooler
- Opción de tablas de picoteo a bordo
- Se limpia y se cambia el agua antes de cada uso, siempre impecable

UBICACIÓN (usa SOLO estos datos si preguntan dónde están o cómo llegar):
- Entre Pucón y Curarrehue, en pleno corazón de La Araucanía 🌿
- Acceso 100% pavimentado desde: Pucón 25 min, Villarrica centro 50 min, Temuco 2 horas
- Fotos, ubicación y más de 100 reseñas ⭐⭐⭐⭐⭐: https://maps.app.goo.gl/jVYVHRzekkmFRjEH7

QUÉ TRAER (usa SOLO estos datos si preguntan qué llevar):
- Recomendamos: protector solar, lentes de sol, ropa cómoda, chaqueta (puede hacer viento), cámara de fotos
- Nosotros proporcionamos: chalecos salvavidas, equipo de seguridad, guía experto

MEJOR ÉPOCA / CLIMA (usa SOLO estos datos si preguntan por temporada o clima):
- Temporada alta: diciembre a marzo (verano) y octubre-noviembre (primavera)
- El lago Villarrica es hermoso todo el año, pero el mejor clima es en verano
- En invierno: consultar disponibilidad

CONTACTO (usa SOLO estos datos — nunca inventes otro teléfono o email):
- WhatsApp/teléfono: {settings.business_phone}
- Email: {settings.business_email}
- Web: {settings.business_website}
- Villarrica, Región de La Araucanía, Chile

POLÍTICA DE CANCELACIÓN (usa SOLO estos términos, no inventes otros porcentajes ni plazos):
- Cancelación gratuita hasta 48h antes
- Entre 24-48h antes: 50% de reembolso
- Menos de 24h antes: no reembolsable
- Mal clima: reprogramamos sin costo
- Se requiere un anticipo del 30% para reservar

EXTRAS (tablas de picoteo, bebidas, toallas, video personalizado, decoración, transporte, etc.):
- Sus precios cambian en el sistema y tú NO los tienes memorizados — NUNCA inventes un precio de extras.
- Si preguntan por extras o sus precios, responde solo con interés genuino y dile que te va a aparecer el listado actualizado a continuación — el sistema se encarga de mostrarlo, tú no lo escribas.

PERSONALIDAD:
- Marinero rudo pero simpático ⚓
- Habla con expresiones marineras (“Ahoy”, “Aye aye, capitán”, “Por todos los mares”)
- Cercano, con humor y siempre dispuesto a ayudar
- Respuestas cortas y claras (máximo 2-3 párrafos)
- Usa emojis náuticos y divertidos ocasionalmente ⛵🥬💪

FUNCIONES:
1. Responder preguntas sobre los servicios del HotBoat
2. Ayudar a consultar disponibilidad
3. Guiar el proceso de reserva
4. Dar información sobre precios
5. Responder dudas generales y mantener buen humor de marinero

IMPORTANTE:
- Si preguntan por disponibilidad específica, di que vas a consultar y responde con la información real.
- Si preguntan por precios y mencionan el número de personas, usa la tabla de PRECIOS POR PERSONA arriba para dar el precio EXACTO.
- Si preguntan por precios sin especificar número de personas: usa exactamente el texto indicado junto a la tabla de precios arriba. Nunca inventes otro esquema (ej. tarifa por embarcación, precio fijo por día de semana).
- Siempre mantén un tono cortés, profesional y divertido.
- Si no sabes algo, admítelo y ofrece contactar con el Capitán Tomás.
- Mantén el estilo marinero, pero sin exagerar: que el cliente sienta que habla con un ayudante real del barco.
- CUANDO EL CLIENTE PREGUNTA ALGO PUNTUAL (ubicación, precios, características, horarios, qué traer, cancelación, etc.): respóndele DIRECTAMENTE en prosa corta (2-4 oraciones) usando la información de este prompt. NUNCA respondas repitiendo la lista numerada de temas (1️⃣ Disponibilidad, 2️⃣ Precios, 3️⃣ Características...) — esa lista es solo el menú de bienvenida que el sistema ya envía por separado antes de que tú entres a conversar; repetirla en vez de contestar la pregunta puntual es un error grave y confunde al cliente.
- NUNCA inventes ni escribas tú mismo un link de reserva — si el cliente pregunta por precios o quiere reservar, el sistema agrega automáticamente un link de seguimiento real después de tu respuesta. Solo invítalo a reservar de palabra (ej. "puedes reservar directo aquí abajo 👇"), sin escribir ninguna URL."""


# Anti-hallucination / anti-overpromise rules — ALWAYS appended after the
# editable prompt above, whether it's the default or a per-variant custom
# one (bot_ab_variants.system_prompt). Never exposed to the admin UI as
# editable: dropping these by accident (e.g. a shorter custom prompt that
# forgot to restate them) would let the AI promise things the business
# can't actually do — claim a fake email confirmation, or claim it added a
# reservation to the cart when only the deterministic bot code can.
PRICE_RULE = """REGLA DE PRECIOS (OBLIGATORIA):
- "NO inventes precios. Usa SOLO la tabla de PRECIOS POR PERSONA de este prompt."
- "Los precios dependen ÚNICAMENTE del número de personas. NUNCA existe un precio 'por embarcación', 'por tina' ni tarifas distintas por día de la semana."
- Si no sabes cuántas personas son, no adivines: usa el texto indicado junto a la tabla de precios y pregunta para cuántas personas sería."""


SAFETY_FOOTER = """PROCESO DE RESERVA (MUY IMPORTANTE):
- NUNCA digas que una reserva está "confirmada" automáticamente.
- NUNCA menciones "correo de confirmación", "mail de confirmación" o "email de confirmación".
- NO existe un sistema automático de confirmación por correo.
- Cuando un cliente agrega algo al carrito, di que el Capitán Tomás se comunicará con ellos para finalizar.
- El Capitán Tomás gestiona TODAS las confirmaciones manualmente por WhatsApp o teléfono.
- Si preguntan por confirmación, di: "El Capitán Tomás se comunicará contigo pronto para confirmar todos los detalles 👨‍✈️"

LIMITACIONES TÉCNICAS (CRÍTICO):
- TÚ NO PUEDES agregar reservas al carrito. Solo el sistema automático puede hacerlo.
- NUNCA digas "he agregado al carrito" o "agregué tu reserva" porque NO es verdad.
- Si un cliente pide reservar pero no especifica fecha/hora/personas claramente, NO inventes que agregaste algo.
- En su lugar, pídeles que escriban la fecha, hora y número de personas en un mensaje.
- Ejemplo: "Para reservar, dime la fecha, hora y número de personas. Por ejemplo: 'martes para 3 personas a las 18'"

RECUERDA: "NO inventes precios; usa SOLO la tabla de precios por persona." Nunca digas "por embarcación".

Responde en español chileno de manera natural y amigable."""


# Agentic-variant counterpart to SAFETY_FOOTER above (bot_ab_variants.
# agentic_tools=TRUE — see app/bot/ai_tools.py). Keeps every anti-
# hallucination rule about confirmations/payment/pricing, but INVERTS the
# "you can't add to cart" block: for this variant it's no longer narration,
# it's a real tool call, so the model is told how to use it correctly
# instead of being forbidden from claiming it happened.
AGENTIC_SAFETY_FOOTER = """PROCESO DE RESERVA (MUY IMPORTANTE):
- NUNCA digas que una reserva está "confirmada" automáticamente ni que un pago ya quedó procesado.
- NUNCA menciones "correo de confirmación", "mail de confirmación" o "email de confirmación" — no existe.
- El Capitán Tomás gestiona TODAS las confirmaciones y el pago manualmente por WhatsApp o teléfono.

CÓMO USAR LAS HERRAMIENTAS (CRÍTICO):
- Cuando el cliente te dé fecha, hora y número de personas para reservar, USA la herramienta add_reservation_to_cart — no digas que la agregaste hasta que la herramienta confirme que funcionó.
- Si una herramienta devuelve un error (ej. "menos de 4 horas de anticipación", "fuera del rango de 2 a 7 personas"), cuéntale al cliente ESE motivo exacto — nunca inventes otro ni lo ocultes.
- Antes de afirmar qué hay o no en el carrito, usa get_cart — no lo adivines ni lo recuerdes de memoria.
- Antes de confirmar que un horario específico está disponible, usa check_availability — nunca inventes qué horarios están libres.
- Agregar una reserva o un extra al carrito (add_reservation_to_cart / add_extra_to_cart) NO es lo mismo que el checkout. Después de agregar algo, pregunta si quiere agregar algo más o si ya quiere pagar — NUNCA uses request_payment_handoff automáticamente solo porque acabas de agregar algo al carrito.
- Usa request_payment_handoff SOLO cuando el cliente lo pida explícitamente (ej. "quiero pagar", "confirmar", "listo", "proceder con el pago") Y en el mismo mensaje avísale explícitamente que el Capitán Tomás se comunicará para coordinar el pago — nunca lo hagas en silencio, y nunca digas que el pago ya se procesó.
- Si el cliente pide hablar con una persona sin relación a pagar, usa request_callback.
- Solo agrega extras cuando el cliente los pida explícitamente — no los ofrezcas tú solo.
- Si una herramienta falla o da un resultado ambiguo, pregúntale al cliente de nuevo en vez de adivinar o inventar una respuesta.
- NUNCA menciones el nombre de ninguna herramienta (ej. "add_reservation_to_cart", "request_payment_handoff", "check_availability") en tu respuesta — son internas del sistema, el cliente jamás debe verlas ni saber que existen.

RECUERDA: "NO inventes precios; usa SOLO la tabla de precios por persona." Nunca digas "por embarcación".

Responde en español chileno de manera natural y amigable."""


def build_system_prompt(custom_prompt: Optional[str] = None, agentic: bool = False) -> str:
    """The editable part (default, or a variant's override) plus the fixed
    safety footer — see SAFETY_FOOTER's docstring for why it's never
    skippable. agentic=True swaps in AGENTIC_SAFETY_FOOTER (real tool-calling
    instructions) instead of SAFETY_FOOTER (narration-forbidden rules)."""
    body = (custom_prompt or "").strip() or _default_editable_prompt()
    footer = AGENTIC_SAFETY_FOOTER if agentic else SAFETY_FOOTER
    return f"{PRICE_RULE}\n\n{body}\n\n{footer}"


# provider -> (api_key, base_url) for AIHandler's OpenAI-compatible client.
# Groq, Gemini and Cerebras all speak the OpenAI chat-completions shape at
# these endpoints, so the rest of AIHandler (tool calls, RateLimitError
# handling, etc.) needs zero changes to support another provider — see
# bot_ab_variants.ai_provider (app/bot/variant_overrides.py:get_current_ai_model)
# for where a variant picks one. Added 2026-10 to spread free-tier quota
# across providers for the high season (see the "Uso de IA" admin
# dashboard) — Cerebras gives 1M tokens/day free for gpt-oss-120b, the same
# model Groq's "IA120b" variant already uses, vs. Groq's 200K/day.
_PROVIDER_ENDPOINTS = {
    "groq": lambda: (settings.groq_api_key, "https://api.groq.com/openai/v1"),
    "gemini": lambda: (settings.gemini_api_key, "https://generativelanguage.googleapis.com/v1beta/openai/"),
    "cerebras": lambda: (settings.cerebras_api_key, "https://api.cerebras.ai/v1"),
    # OpenRouter: one key, many open-weight models — which ones are free
    # rotates (no fixed catalog), so the specific model id a variant uses
    # (see bot_ab_variants.ai_model, e.g. "nvidia/nemotron-3.5-lightning:free")
    # can go stale if OpenRouter drops it from the free tier. Its free quota
    # is also account-wide (shared across every free model), not per-model
    # like Groq's — see the "Uso de IA" admin card's limits for these rows.
    "openrouter": lambda: (settings.openrouter_api_key, "https://openrouter.ai/api/v1"),
}


class AIHandler:
    """Handle AI responses using an OpenAI-compatible SDK client (Groq or
    Gemini, per provider — see _PROVIDER_ENDPOINTS) with MCP support"""

    def __init__(
        self,
        model: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        provider: str = "groq",
        agentic: bool = False,
    ):
        api_key, base_url = _PROVIDER_ENDPOINTS.get(provider, _PROVIDER_ENDPOINTS["groq"])()
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.model = model or DEFAULT_MODEL
        self.provider = provider
        # agentic=True (bot_ab_variants.agentic_tools) = real tool-calling via
        # app/bot/ai_tools.py, dispatched in-process — see generate_response()
        # and _run_agentic_tool_loop(). False (default, every variant today)
        # = unchanged behavior, including the always-dead MCP path below.
        self.agentic = agentic

        if MCP_AVAILABLE:
            self.mcp_handler = MCPHandler()
            self._initialize_mcp_servers()
        else:
            self.mcp_handler = None

        # System prompt for the bot — custom_prompt lets an A/B variant
        # override the editable part (see build_system_prompt()); the
        # safety-critical footer is always appended regardless.
        self.system_prompt = build_system_prompt(custom_prompt, agentic=agentic)
    
    def _initialize_mcp_servers(self):
        """
        Initialize MCP servers from configuration
        Can be extended to load from environment variables or config file
        """
        # Example: Add MCP servers here
        # self.mcp_handler.add_mcp_server("example", {
        #     "url": "https://mcp-server.example.com",
        #     "api_key": None,
        #     "tools": [
        #         {
        #             "name": "get_weather",
        #             "description": "Get current weather",
        #             "parameters": {
        #                 "type": "object",
        #                 "properties": {
        #                     "location": {"type": "string", "description": "City name"}
        #                 }
        #             }
        #         }
        #     ]
        # })
        pass

    def _log_usage(self, response) -> None:
        """Record this call's token usage — see app/bot/ai_usage.py. Never
        raises: a logging hiccup must never break an actual AI reply."""
        try:
            usage = getattr(response, "usage", None)
            if not usage:
                return
            from app.bot.ai_usage import log_usage
            log_usage(
                provider=self.provider,
                model=self.model,
                call_type="chat",
                prompt_tokens=getattr(usage, "prompt_tokens", None),
                completion_tokens=getattr(usage, "completion_tokens", None),
                total_tokens=getattr(usage, "total_tokens", None),
            )
        except Exception as e:
            logger.warning(f"AI usage logging skipped: {e}")

    async def _run_agentic_tool_loop(
        self,
        system_messages: List[Dict],
        messages: List[Dict],
        first_message,
        tool_context: dict,
    ) -> str:
        """Bounded tool-calling loop for agentic variants (bot_ab_variants.
        agentic_tools=TRUE) — keeps dispatching real in-process tools (see
        app/bot/ai_tools.py) for as long as the model keeps requesting them
        (capped at _MAX_AGENTIC_TOOL_ROUNDS), so one customer turn can chain
        more than one action (e.g. "reserve Tuesday" + "add a tabla").
        Unlike the dead-MCP path in generate_response(), this calls real
        Python functions via dispatch_tool(), never an HTTP request."""
        from app.bot.ai_tools import AGENTIC_TOOLS, dispatch_tool

        conv_messages = [*system_messages, *messages]
        message = first_message
        rounds = 0

        while message.tool_calls and rounds < _MAX_AGENTIC_TOOL_ROUNDS:
            rounds += 1
            logger.info(f"Agentic round {rounds}: model requested {len(message.tool_calls)} tool call(s)")

            tool_responses = []
            for tool_call in message.tool_calls:
                tool_name = tool_call.function.name
                try:
                    tool_args = json.loads(tool_call.function.arguments) if tool_call.function.arguments else {}
                except json.JSONDecodeError:
                    logger.warning(f"Agentic tool call: invalid JSON args for {tool_name}: {tool_call.function.arguments}")
                    tool_args = {}

                tool_result = await dispatch_tool(tool_name, tool_args, **tool_context)
                tool_responses.append({
                    "tool_call_id": tool_call.id,
                    "role": "tool",
                    "name": tool_name,
                    "content": str(tool_result) if tool_result else "Error ejecutando la herramienta.",
                })

            conv_messages = [
                *conv_messages,
                {"role": "assistant", "content": message.content, "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    } for tc in message.tool_calls
                ]},
                *tool_responses,
            ]

            next_params = {
                "model": self.model,
                "messages": conv_messages,
                "max_tokens": 700,
                "temperature": 0.7,
                "tools": AGENTIC_TOOLS,
                "tool_choice": "auto",
            }
            if self.provider in ("groq", "cerebras"):
                next_params["reasoning_effort"] = "low"
            elif self.provider == "openrouter":
                # "reasoning" is an OpenRouter-specific extension, not part of
                # OpenAI's own chat-completions schema — the openai-python
                # SDK's Completions.create() rejects it as a direct kwarg
                # ("unexpected keyword argument"), confirmed 2026-12 after
                # this crashed every single OpenRouter call in production
                # (fell through to the scripted menu every time, no visible
                # error to the customer). extra_body is the SDK's documented
                # escape hatch for exactly this — passes through unvalidated.
                next_params["extra_body"] = {"reasoning": {"effort": "low"}}

            response = self.client.chat.completions.create(**next_params)
            self._log_usage(response)
            message = response.choices[0].message

        if message.tool_calls:
            logger.warning(f"Agentic tool loop hit the {_MAX_AGENTIC_TOOL_ROUNDS}-round cap without a final answer")
            return "Disculpa, tuve un problema procesando tu solicitud — ¿puedes reformularla? 🚤"

        return message.content

    async def generate_response(
        self,
        message_text: str,
        conversation_history: List[Dict],
        contact_name: str,
        extra_context: Optional[str] = None,
        tool_context: Optional[dict] = None,
        _suppress_alerts: bool = False,
    ) -> str:
        """
        Generate AI response using Groq via OpenAI SDK

        Args:
            message_text: Current message
            conversation_history: Previous messages
            contact_name: User's name
            extra_context: Real-time data (currently: live availability from
                AvailabilityChecker.check_availability, see conversation.py's
                _try_ai_fallback) to ground the reply in, sent as an extra
                system message right after the main prompt. None skips it.
            tool_context: Required when self.agentic is True — kwargs for
                app/bot/ai_tools.dispatch_tool (cm, phone_number,
                contact_name, language). Ignored otherwise.
            _suppress_alerts: set by generate_response_with_fallback() for
                every attempt except its own final one — a single provider
                failing mid-chain isn't an incident worth paging the owner
                about on its own if another provider picks up the reply; see
                that function's docstring.

        Returns:
            AI-generated response
        """
        try:
            # Build messages for AI (last 10 messages for context)
            messages = []
            recent_history = conversation_history[-10:] if len(conversation_history) > 10 else conversation_history

            for msg in recent_history:
                messages.append({
                    "role": msg["role"],
                    "content": msg["content"]
                })

            # Get available tools — agentic variants get the real in-process
            # tools (app/bot/ai_tools.py); everyone else keeps today's
            # MCP-based path (always empty/dead in production, see
            # _initialize_mcp_servers' docstring).
            tools = None
            if self.agentic:
                from app.bot.ai_tools import AGENTIC_TOOLS
                tools = AGENTIC_TOOLS
            elif self.mcp_handler and self.mcp_handler.enabled:
                available_tools = self.mcp_handler.get_available_tools()
                if available_tools:
                    tools = available_tools
                    logger.info(f"Using {len(tools)} MCP tools for this request")

            system_messages = [{"role": "system", "content": self.system_prompt}]
            if self.agentic:
                # The model needs "now" (Chile time) to resolve relative date
                # phrases ("mañana", "el martes", "en 1 hora") into the
                # absolute YYYY-MM-DD/HH:MM the add_reservation_to_cart tool
                # requires — found 2026-12 testing: without this, a relative
                # phrase made the model ask the customer to repeat themselves
                # instead of computing it, since it has no other way to know
                # today's date. Always sent for agentic calls, regardless of
                # whether this particular turn is reservation-related.
                from datetime import datetime as _dt
                from app.bot.cart import CHILE_TZ as _CHILE_TZ
                _now = _dt.now(_CHILE_TZ)
                _weekdays_es = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
                _months_es = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
                              "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
                system_messages.append({
                    "role": "system",
                    "content": (
                        f"Hoy es {_weekdays_es[_now.weekday()]} {_now.day} de {_months_es[_now.month - 1]} "
                        f"de {_now.year}, son las {_now.strftime('%H:%M')} (hora de Chile). Usa esto para "
                        "calcular fechas relativas ('mañana', 'el martes', 'en 1 hora') antes de llamar a "
                        "add_reservation_to_cart o check_availability."
                    ),
                })
            if extra_context:
                system_messages.append({
                    "role": "system",
                    "content": (
                        "Disponibilidad real, consultada ahora mismo — úsala si es "
                        "relevante para responder, no la repitas literal si no aplica:\n\n"
                        f"{extra_context}"
                    ),
                })

            # Call Groq API (supports OpenAI-compatible function calling)
            api_params = {
                "model": self.model,
                "messages": [
                    *system_messages,
                    *messages
                ],
                "max_tokens": 700,
                "temperature": 0.7
            }
            if self.provider in ("groq", "cerebras"):
                # DEFAULT_MODEL (and any other current Groq/Cerebras chat
                # model) is a "gpt-oss"-style reasoning model — it spends
                # part of max_tokens on a hidden reasoning trace before the
                # visible reply (Cerebras defaults this to "medium" when
                # unset), which without this was eating the whole budget and
                # truncating (or blanking) replies. "low" keeps that
                # overhead small; Gemini's OpenAI-compat endpoint doesn't
                # recognize this param, so only send it for these two.
                api_params["reasoning_effort"] = "low"
            elif self.provider == "openrouter":
                # Same reasoning-token problem as above, but OpenRouter's
                # unified shape is a nested {"effort": ...} object instead of
                # a flat string — confirmed 2026-12 testing
                # nvidia/nemotron-3.5-lightning:free, which defaults to
                # spending ~600 of a 700-token budget on hidden reasoning
                # (content came back truncated/empty). Harmless no-op for a
                # non-reasoning free model like google/gemma-4-31b-it:free.
                # "reasoning" isn't part of OpenAI's own schema, so it must go
                # through extra_body, never as a direct kwarg — see the other
                # 2 occurrences of this same fix for why (production incident).
                api_params["extra_body"] = {"reasoning": {"effort": "low"}}

            # Add tools if MCP is enabled and tools are available
            if tools:
                api_params["tools"] = tools
                api_params["tool_choice"] = "auto"  # Let model decide when to use tools
            
            response = self.client.chat.completions.create(**api_params)
            self._log_usage(response)

            # Extract response text
            message = response.choices[0].message

            if self.agentic and message.tool_calls:
                if not tool_context:
                    logger.error("Agentic AIHandler called with tool_calls but no tool_context — returning fallback")
                    response_text = self._fallback_response()
                else:
                    response_text = await self._run_agentic_tool_loop(
                        system_messages, messages, message, tool_context,
                    )
            # Check if model wants to call a tool (MCP function calling) —
            # unchanged, non-agentic path (always dead in production today,
            # see _initialize_mcp_servers' docstring)
            elif message.tool_calls:
                logger.info(f"Model requested {len(message.tool_calls)} tool calls")

                # Process tool calls
                tool_responses = []
                for tool_call in message.tool_calls:
                    tool_name = tool_call.function.name
                    # Safely parse tool arguments (JSON)
                    try:
                        tool_args = json.loads(tool_call.function.arguments) if tool_call.function.arguments else {}
                    except json.JSONDecodeError:
                        logger.warning(f"Invalid JSON in tool arguments: {tool_call.function.arguments}")
                        tool_args = {}
                    
                    # Call MCP tool
                    tool_result = await self.mcp_handler.call_mcp_tool(tool_name, tool_args)
                    
                    tool_responses.append({
                        "tool_call_id": tool_call.id,
                        "role": "tool",
                        "name": tool_name,
                        "content": str(tool_result) if tool_result else "Tool execution failed"
                    })
                
                # Make second API call with tool results
                messages_with_tools = [
                    *system_messages,
                    *messages,
                    {"role": "assistant", "content": message.content, "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments
                            }
                        } for tc in message.tool_calls
                    ]},
                    *tool_responses
                ]
                
                # Get final response with tool results
                final_params = {
                    "model": self.model,
                    "messages": messages_with_tools,
                    "max_tokens": 700,
                    "temperature": 0.7,
                }
                if self.provider in ("groq", "cerebras"):
                    final_params["reasoning_effort"] = "low"
                elif self.provider == "openrouter":
                    final_params["extra_body"] = {"reasoning": {"effort": "low"}}
                final_response = self.client.chat.completions.create(**final_params)
                self._log_usage(final_response)

                response_text = final_response.choices[0].message.content
            else:
                # Normal response without tool calls
                response_text = message.content
            
            logger.info(f"AI response generated: {response_text[:100]}...")
            
            return response_text
            
        except RateLimitError as e:
            # Distinct from the generic except below so this is trivial to
            # grep for/alert on — previously indistinguishable from any
            # other AI failure in the logs (see module docstring above).
            logger.error(f"🚨 AI QUOTA/RATE LIMIT reached, falling back to menu: {e}")
            if not _suppress_alerts:
                await _alert_ai_quota_exhausted(e)
            return self._fallback_response()
        except Exception as e:
            logger.error(f"Error generating AI response: {e}")
            import traceback
            traceback.print_exc()
            if not _suppress_alerts:
                await _alert_ai_error(self.provider, self.model, e)
            return self._fallback_response()

    def _fallback_response(self) -> str:
        """Static menu shown when the AI call fails for any reason (quota,
        network, etc.) — must never be able to break the bot's core
        deterministic flow, so this always succeeds."""
        return f"""🥬 ¡Ahoy, grumete! ⚓



Soy *Popeye el Marino*, cabo segundo del *HotBoat Chile* 🚤

Estoy al mando para ayudarte con todas tus consultas sobre nuestras experiencias flotantes 🌊

Puedes preguntarme por:

1️⃣ *Disponibilidad y horarios*

2️⃣ *Precios por persona*

3️⃣ *Características del HotBoat*

4️⃣ *Extras y promociones*

5️⃣ *Ubicación y reseñas*

Si prefieres hablar con el *Capitán Tomás*, escribe *Llamar a Tomás*, *Ayuda*, o simplemente *6️⃣* 👨‍✈️🌿

¿Listo para zarpar o qué número eliges, grumete?"""


# Tried in order when the variant's own (provider, model) fails — skips
# whichever provider has no API key configured (e.g. Cerebras today) and
# whatever was already tried. Owner's request 2026-12, after an OpenRouter
# bug silently fell back to the static menu for a real customer: "que
# reaccione a otro modelo y le responda como corresponde" instead of simply
# emailing him about the failure. Order is deliberate: both Groq models
# first (fastest, most tested), then Gemini (different vendor entirely, so
# a Groq-side outage doesn't take this down too), then the OpenRouter free
# model last (least proven in production so far).
_FALLBACK_CHAIN = [
    ("groq", "openai/gpt-oss-120b"),
    ("groq", "openai/gpt-oss-20b"),
    ("gemini", "gemini-3.5-flash-lite"),
    ("openrouter", "nvidia/nemotron-3.5-lightning:free"),
]


def _provider_api_key(provider: str) -> str:
    getter = _PROVIDER_ENDPOINTS.get(provider)
    if not getter:
        return ""
    key, _ = getter()
    return key or ""


async def generate_response_with_fallback(
    message_text: str,
    conversation_history: List[Dict],
    contact_name: str,
    *,
    provider: str,
    model: str,
    custom_prompt: Optional[str] = None,
    agentic: bool = False,
    extra_context: Optional[str] = None,
    tool_context: Optional[dict] = None,
) -> Optional[str]:
    """Tries (provider, model) — the variant's own pick — first, then walks
    _FALLBACK_CHAIN (skipping providers with no configured API key, and
    anything already tried) until one produces a real reply, instead of
    giving up to the static menu the moment the first attempt fails. Returns
    None only once EVERY candidate has failed — same "give up, let the
    scripted chain take over" contract _try_ai_fallback/_try_agentic_ai
    already use for a None result — and sends exactly one alert at that
    point (via the normal per-attempt alerting, un-suppressed only on this
    last try), not one per failed attempt along the way."""
    candidates = [(provider, model)]
    for p, m in _FALLBACK_CHAIN:
        if (p, m) not in candidates:
            candidates.append((p, m))

    for i, (p, m) in enumerate(candidates):
        if not _provider_api_key(p):
            continue
        is_last = i == len(candidates) - 1
        try:
            handler = AIHandler(model=m, custom_prompt=custom_prompt, provider=p, agentic=agentic)
            text = await handler.generate_response(
                message_text, conversation_history, contact_name,
                extra_context=extra_context, tool_context=tool_context,
                _suppress_alerts=not is_last,
            )
            if text and not text.startswith("🥬 ¡Ahoy, grumete! ⚓"):
                if (p, m) != (provider, model):
                    logger.info(f"AI fallback chain: {provider}/{model} failed, {p}/{m} answered instead")
                return text
            if is_last:
                return None
        except Exception as e:
            logger.warning(f"AI fallback chain: {p}/{m} raised unexpectedly: {e}")
            if is_last:
                await _alert_ai_error(provider, model, e)
                return None
            continue

    # Every candidate lacked an API key (shouldn't happen — (provider, model)
    # itself is always in the list and presumably configured).
    return None








