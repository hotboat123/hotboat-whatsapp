"""Real in-process tools for the agentic AI path (bot_ab_variants.agentic_tools
= TRUE) — see the plan at the time this was built: the AI gets real
function-calling instead of the ~25-branch scripted dispatch chain in
ConversationManager._process_message_impl().

Every tool here wraps an EXISTING function already used by the scripted
flows (CartManager, AvailabilityChecker, ConversationManager._notify_capitan_tomas)
— no new business logic, no new pricing/availability/booking rules. The
point is to let the model call the same code the scripted chain already
calls, not to reinvent any of it.

This supersedes app/bot/mcp_handler.py's dead HTTP-based tool-calling path
for the agentic flow (MCPHandler itself is left untouched/unused — it was
never wired to a real server in production). AGENTIC_TOOLS is in the same
OpenAI tool-schema shape ai_handler.py's chat.completions.create(...) call
already expects.

dispatch_tool() takes `cm` (the live ConversationManager instance handling
this message, i.e. `self` from _try_agentic_ai) so it can reuse its
cart_manager/availability_checker/_notify_capitan_tomas rather than
constructing parallel objects. Every tool returns a plain string — a
human-readable status/result, in Spanish, meant to be fed back to the model
for it to phrase the actual customer-facing reply (never shown to the
customer verbatim).
"""
import logging
from datetime import datetime
from typing import Optional

from app.bot.cart import CHILE_TZ, is_reservation_too_soon

logger = logging.getLogger(__name__)

_SPANISH_MONTHS = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]

AGENTIC_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "check_availability",
            "description": (
                "Consulta disponibilidad real de horarios para una fecha. "
                "Úsala SIEMPRE antes de confirmar o sugerir un horario específico — "
                "nunca inventes qué horarios están libres."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date_query": {
                        "type": "string",
                        "description": "La fecha o frase de fecha tal como la escribió el cliente (ej. 'mañana', 'el martes', '14 de febrero').",
                    },
                },
                "required": ["date_query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_cart",
            "description": "Consulta el contenido actual del carrito del cliente (reserva + extras agregados). Úsala antes de afirmar qué tiene o no tiene en su carrito.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_reservation_to_cart",
            "description": (
                "Agrega la reserva HotBoat al carrito del cliente una vez que ya tienes fecha, hora y número de "
                "personas. El servidor valida en automático la anticipación mínima y el rango de personas — si "
                "devuelve un error, cuéntale al cliente ESE motivo exacto, no inventes otro."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "Fecha en formato YYYY-MM-DD."},
                    "time": {"type": "string", "description": "Hora en formato HH:MM (24 horas)."},
                    "capacity": {"type": "integer", "description": "Número total de personas (adultos + niños), entre 2 y 7."},
                    "children": {"type": "integer", "description": "Cuántos de esas personas son niños (0-12 años). 0 si no hay niños."},
                },
                "required": ["date", "time", "capacity"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_extra_to_cart",
            "description": "Agrega un extra o servicio adicional (ej. una tabla, un pack de bebestibles) al carrito. Solo úsala cuando el cliente lo pida explícitamente, no la ofrezcas tú solo sin que lo pidan.",
            "parameters": {
                "type": "object",
                "properties": {
                    "extra_name": {"type": "string", "description": "Nombre del extra, tal como lo describió el cliente."},
                    "quantity": {"type": "integer", "description": "Cantidad (por defecto 1)."},
                },
                "required": ["extra_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_cart_item",
            "description": "Quita un ítem específico del carrito por su nombre.",
            "parameters": {
                "type": "object",
                "properties": {
                    "item_name": {"type": "string", "description": "Nombre (o parte del nombre) del ítem a quitar, tal como aparece en el carrito."},
                },
                "required": ["item_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clear_cart",
            "description": "Vacía completamente el carrito del cliente.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_payment_handoff",
            "description": (
                "El cliente quiere confirmar/pagar su reserva (checkout). Avisa al Capitán Tomás con el detalle "
                "del carrito para que él coordine el pago manualmente — esto NUNCA confirma un pago real por sí "
                "solo. Requiere que el carrito no esté vacío."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_callback",
            "description": "El cliente pide hablar directamente con una persona / con el Capitán Tomás, sin relación a pagar un carrito (ej. una duda que no puedes resolver, o lo pide explícitamente).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


async def dispatch_tool(
    tool_name: str,
    tool_args: dict,
    *,
    cm,
    phone_number: str,
    contact_name: str,
    language: str = "es",
) -> str:
    """Runs one tool call in-process and returns a plain-text result for the
    model to read. Never raises — any failure becomes an error string the
    model is instructed (via the agentic system prompt) to relay honestly
    rather than paper over."""
    try:
        if tool_name == "check_availability":
            date_query = (tool_args.get("date_query") or "").strip() or "disponibilidad"
            if phone_number:
                cm.availability_checker.set_phone_number(phone_number)
            return await cm.availability_checker.check_availability(date_query)

        if tool_name == "get_cart":
            cart = await cm.cart_manager.get_cart(phone_number)
            return cm.cart_manager.format_cart_message(cart, language)

        if tool_name == "add_reservation_to_cart":
            return await _add_reservation_to_cart(cm, phone_number, contact_name, tool_args, language)

        if tool_name == "add_extra_to_cart":
            return await _add_extra_to_cart(cm, phone_number, contact_name, tool_args, language)

        if tool_name == "remove_cart_item":
            return await _remove_cart_item(cm, phone_number, contact_name, tool_args, language)

        if tool_name == "clear_cart":
            await cm.cart_manager.clear_cart(phone_number)
            return "Carrito vaciado correctamente."

        if tool_name == "request_payment_handoff":
            return await _request_payment_handoff(cm, phone_number, contact_name)

        if tool_name == "request_callback":
            await cm._notify_capitan_tomas(contact_name, phone_number, [], reason="call_request")
            return cm.faq_handler.get_response("llamar a tomas", language) or (
                "El Capitán Tomás se comunicará contigo pronto 👨‍✈️"
            )

        return f"Error: herramienta desconocida '{tool_name}'."
    except Exception as e:
        logger.exception(f"ai_tools.dispatch_tool: '{tool_name}' failed for {phone_number}: {e}")
        return "Error interno al ejecutar la herramienta. Pide disculpas y ofrece conectar con el Capitán Tomás si persiste."


async def _add_reservation_to_cart(cm, phone_number: str, contact_name: str, args: dict, language: str) -> str:
    date_str = (args.get("date") or "").strip()
    time_str = (args.get("time") or "").strip()
    capacity = args.get("capacity")
    children = args.get("children") or 0

    if not date_str or not time_str or capacity is None:
        return "Error: faltan datos (fecha, hora o número de personas) para agregar la reserva."

    try:
        year, month, day = (int(p) for p in date_str.split("-"))
        hour, minute = (int(p) for p in time_str.split(":"))
    except Exception:
        return "Error: formato de fecha/hora inválido — usa fecha YYYY-MM-DD y hora HH:MM."

    try:
        capacity = int(capacity)
        children = int(children)
    except Exception:
        return "Error: 'capacity' y 'children' deben ser números enteros."

    if not (2 <= capacity <= 7):
        return "Error: HotBoat solo acepta reservas de 2 a 7 personas en total. Pide otra cantidad."

    try:
        reservation_datetime = datetime(year, month, day, hour, minute, tzinfo=CHILE_TZ)
    except ValueError:
        return "Error: esa fecha/hora no es válida."

    too_soon, hours_ahead = is_reservation_too_soon(reservation_datetime)
    if too_soon:
        from app.booking.operator_settings import get_min_advance_hours
        return (
            f"Error: ese horario es en {hours_ahead:.1f} horas. Las reservas requieren un mínimo de "
            f"{get_min_advance_hours():.0f} horas de anticipación — pide al cliente otro horario más adelante."
        )

    date_human = f"{day} de {_SPANISH_MONTHS[month - 1]} {year}"
    time_human = f"{hour:02d}:{minute:02d}"
    reservation_item = cm.cart_manager.create_reservation_item(
        date=date_human, time=time_human, capacity=capacity, children=children,
    )
    await cm._add_reservation_with_flex(phone_number, contact_name, reservation_item)
    cart = await cm.cart_manager.get_cart(phone_number)
    return "Reserva agregada al carrito.\n\n" + cm.cart_manager.format_cart_message(cart, language)


async def _add_extra_to_cart(cm, phone_number: str, contact_name: str, args: dict, language: str) -> str:
    extra_name = (args.get("extra_name") or "").strip()
    if not extra_name:
        return "Error: falta el nombre del extra a agregar."
    try:
        quantity = max(1, int(args.get("quantity") or 1))
    except Exception:
        quantity = 1

    item = cm.cart_manager.parse_extra_from_message(extra_name)
    if not item:
        return f"No reconozco '{extra_name}' en el catálogo de extras — pregunta el menú de extras disponibles."
    item.quantity = quantity
    await cm.cart_manager.add_item(phone_number, contact_name, item)
    cart = await cm.cart_manager.get_cart(phone_number)
    return "Extra agregado al carrito.\n\n" + cm.cart_manager.format_cart_message(cart, language)


async def _remove_cart_item(cm, phone_number: str, contact_name: str, args: dict, language: str) -> str:
    item_name = (args.get("item_name") or "").strip().lower()
    if not item_name:
        return "Error: falta el nombre del ítem a quitar."
    cart = await cm.cart_manager.get_cart(phone_number)
    idx = next((i for i, it in enumerate(cart) if item_name in it.name.lower()), None)
    if idx is None:
        return f"No encontré ningún ítem que calce con '{item_name}' en el carrito."
    await cm.cart_manager.remove_item(phone_number, contact_name, idx)
    cart = await cm.cart_manager.get_cart(phone_number)
    return "Ítem quitado del carrito.\n\n" + cm.cart_manager.format_cart_message(cart, language)


async def _request_payment_handoff(cm, phone_number: str, contact_name: str) -> str:
    cart = await cm.cart_manager.get_cart(phone_number)
    if not cart:
        return "Error: el carrito está vacío, no hay nada que confirmar todavía."
    cart_summary = cm._format_cart_for_notification(cart)
    await cm._notify_capitan_tomas(
        contact_name, phone_number, cart, reason="cart_checkout", extra_info=cart_summary,
    )
    return (
        "Listo — se avisó al Capitán Tomás con el detalle del carrito. Él se va a contactar pronto para "
        "confirmar disponibilidad, coordinar fecha/horario y procesar el pago. El carrito queda guardado "
        "mientras tanto. NUNCA digas que el pago ya quedó procesado — solo que Tomás va a hacer seguimiento."
    )
