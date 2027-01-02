"""Admin dashboard router — uses all_appointments as single source of truth."""
import asyncio
import json
import logging
import os
import re
import shutil
from collections import deque
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Header, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.db.connection import get_connection

from app.booking.extras_calendar_sync import (
    sync_aloj_addons_from_appointment_cursor,
    update_synced_aloj_calendar_status,
)

logger = logging.getLogger(__name__)
admin_router = APIRouter()
CHILE_TZ = ZoneInfo("America/Santiago")
TABLE = "all_appointments"

# In-memory webhook event log (last 50 events)
_webhook_log: deque = deque(maxlen=50)


def _normalize_pagos_for_db(pagos: list) -> list:
    """Store pago['date'] as YYYY-MM-DD or '' (uses paid_on if date missing; strips paid_on after merge)."""
    if not pagos:
        return pagos
    out: list = []
    for p in pagos:
        if not isinstance(p, dict):
            out.append(p)
            continue
        row = dict(p)
        raw = row.get("date")
        if raw is None or (isinstance(raw, str) and not str(raw).strip()):
            raw = row.get("paid_on")
        if hasattr(raw, "strftime"):
            norm = raw.strftime("%Y-%m-%d")
        elif raw is None:
            norm = ""
        else:
            s = str(raw).strip()
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
            if m:
                norm = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            else:
                m2 = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
                if m2:
                    norm = f"{m2.group(3)}-{m2.group(2).zfill(2)}-{m2.group(1).zfill(2)}"
                else:
                    norm = ""
        row["date"] = norm
        row.pop("paid_on", None)
        out.append(row)
    return out


def _slugify_extra_name(name: str, fallback_idx: int) -> str:
    """Same slug algorithm as admin-bookings.html's initExtrasEditor() (JS):
    (name||'extra_'+i).toLowerCase().replace(/\\s+/g,'_').replace(/[^a-z0-9_]/g,'').
    Must stay byte-for-byte equivalent — this is what lets the server match
    keys the frontend will independently derive from the same old data when it
    first loads a web-created (list-shape) booking into the extras editor."""
    raw = (name or f"extra_{fallback_idx}").lower()
    raw = re.sub(r"\s+", "_", raw)
    raw = re.sub(r"[^a-z0-9_]", "", raw)
    return raw or f"extra_{fallback_idx}"


def _normalize_extras_to_dict(extras_json) -> dict:
    """Mirrors admin-bookings.html's initExtrasEditor() list->dict conversion
    (web/bot bookings store extras_json as a plain list, or a
    {"price_per_person":N,"extras":[...]} wrapper; anything saved from the
    admin panel is already a {key:{...}} dict). Used to diff a booking's
    current extras_json against an incoming admin-panel save so pre-existing
    items keep their original added_at/sold_by instead of getting stamped as
    "just added" the first time an admin ever touches that booking."""
    if isinstance(extras_json, str):
        try:
            extras_json = json.loads(extras_json)
        except Exception:
            extras_json = {}
    if extras_json is None:
        return {}
    if isinstance(extras_json, list):
        out = {}
        for i, e in enumerate(extras_json):
            if not isinstance(e, dict):
                continue
            key = _slugify_extra_name(e.get("name"), i)
            val = {"qty": e.get("quantity") or 1, "unit_price": e.get("price") or 0, "name": e.get("name") or "Extra"}
            if e.get("added_at"):
                val["added_at"] = e["added_at"]
            if e.get("sold_by"):
                val["sold_by"] = e["sold_by"]
            out[key] = val
        return out
    if isinstance(extras_json, dict) and isinstance(extras_json.get("extras"), list):
        return _normalize_extras_to_dict(extras_json["extras"])
    if isinstance(extras_json, dict):
        return extras_json
    return {}


def write_tabla_extra(cur, apt_id: int, tabla_type: str, elige_1, elige_2, elige_3) -> None:
    """Writes/overwrites a reservation's tabla__<type> extras_json entry to
    match exactly the elige_1/2/3 a caller is using right now — called by
    stock_router.py right after it reads tabla_selections to consume stock
    for a tabla, so the reservation summary always shows the ingredients
    that were actually prepared/served, even if the client later resubmits
    a different (never-consumed) pick via /tabla/{ref} and that overwrites
    tabla_selections out from under it. Runs on the caller's own cursor so
    it commits atomically with the stock movements."""
    from app.booking.tabla_router import TABLA_CATALOG, _get_tabla_price

    cat = TABLA_CATALOG.get(tabla_type, {})
    tabla_key = f"tabla__{tabla_type}"
    tabla_val = {
        "qty": 1,
        "unit_price": _get_tabla_price(),
        "name": f"{cat.get('emoji', '🍽')} {cat.get('label', tabla_type)}",
        "tabla_type": tabla_type,
        "elige_1": elige_1,
        "elige_2": elige_2 or [],
        "elige_3": elige_3 or [],
    }
    cur.execute(f"SELECT extras_json FROM {TABLE} WHERE id=%s", (apt_id,))
    row = cur.fetchone()
    current = _normalize_extras_to_dict(row[0]) if row else {}
    # Also drop the generic pre-selection key ('tabla_de_picoteo', added before
    # the client/admin picked ingredients) — otherwise it survives alongside
    # the newly-resolved tabla__<type> key and the tabla gets counted twice.
    current = {k: v for k, v in current.items()
               if not k.startswith('tabla__') and k != 'tabla_de_picoteo'}
    current[tabla_key] = tabla_val
    cur.execute(
        f"UPDATE {TABLE} SET extras_json=%s::jsonb WHERE id=%s",
        (json.dumps(current, ensure_ascii=False), apt_id),
    )


from app.booking.operator_settings import (
    get_vacation_days, add_vacation_day, remove_vacation_day,
    get_setting, set_setting, is_urgency_mode,
    get_operating_hours, set_operating_hours,
    get_urgency_days, set_urgency_day, remove_urgency_day,
    normalize_urgency_entity,
)


# ── Auth ──────────────────────────────────────────────────────────────────────

def _get_admin_users() -> list:
    raw = get_setting("admin_users") or "[]"
    try:
        return json.loads(raw)
    except Exception:
        return []

def _save_admin_users(users: list) -> None:
    set_setting("admin_users", json.dumps(users))

def _check_auth(key: str):
    pass  # Auth temporarily disabled — per-section enforcement is frontend-only


# ── Password hashing (admin_users) ──────────────────────────────────────────
# Passwords used to be stored in plaintext in the `key` field and compared
# with `==` — anyone with DB access (or a log line that happened to capture
# a request header) could read them directly. Hashed 2026-08-12 at the
# owner's explicit request ("debería estar lo más seguro posible").
import bcrypt


def _hash_key(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_admin_key(x_admin_key: str, users: list) -> Optional[dict]:
    """Find the admin_users entry matching x_admin_key, or None.

    Checks `key_hash` (bcrypt, constant-time via bcrypt.checkpw) when
    present. For an entry not yet migrated (still has the legacy plaintext
    `key` field from before 2026-08-12), falls back to a direct comparison
    — and on that first successful login, opportunistically hashes the
    password and deletes the plaintext, persisting the change immediately.
    This means every existing admin (Tom, Esteban, ...) keeps using the
    exact same password they already have — nobody has to be told a new
    one — but from their very next login onward, it's no longer sitting in
    the database in readable form. Shared between the two login flows that
    check admin_users: POST /api/admin/auth/login here, and
    POST /api/admin/chat-login in main.py (the WhatsApp iframe gate)."""
    if not x_admin_key:
        return None
    for u in users:
        key_hash = u.get("key_hash")
        if key_hash:
            try:
                if bcrypt.checkpw(x_admin_key.encode("utf-8"), key_hash.encode("utf-8")):
                    return u
            except Exception:
                continue
        elif u.get("key") and u["key"] == x_admin_key:
            u["key_hash"] = _hash_key(x_admin_key)
            u.pop("key", None)
            _save_admin_users(users)
            return u
    return None


def admin_name_for_phone(phone: str) -> Optional[str]:
    """Match a WhatsApp phone number against admin_users' own `phone` field
    (digits-only comparison, same normalization _is_admin_number uses) —
    lets webhook.py attribute a gasto photo to the real person who sent it
    (Esteban, Néstor, ...) instead of only knowing "an admin sent this"."""
    digits = lambda s: "".join(c for c in (s or "") if c.isdigit())
    target = digits(phone)
    if not target:
        return None
    for u in _get_admin_users():
        if u.get("phone") and digits(u["phone"]) == target:
            return u.get("name")
    return None


def resolve_admin_name(x_admin_key: str) -> str:
    """Resolve the display name for an x-admin-key header value, reusing
    the same lookup POST /api/admin/auth/login uses below — for routers
    (gastos_router, etc.) that want to stamp "who did this" on a record
    without duplicating the master-key / admin_users logic. Always returns
    a name ("Admin" if the key matches nothing, no admin_users are
    configured, or the key is blank) — never None, so a caller can stamp
    it unconditionally."""
    master_key = os.environ.get("ADMIN_MASTER_KEY", "")
    if master_key and x_admin_key == master_key:
        return "Admin"
    users = _get_admin_users()
    if not users:
        return "Admin"
    user = verify_admin_key(x_admin_key, users)
    return user.get("name", "Admin") if user else "Admin"


@admin_router.post("/api/admin/auth/login")
async def admin_login(x_admin_key: str = Header("")):
    """Return user info (name + allowed sections) for the given key.
    If no users are configured, grants full access to any key."""
    # Master key from env var always grants super admin access
    master_key = os.environ.get("ADMIN_MASTER_KEY", "")
    if master_key and x_admin_key == master_key:
        return {"name": "Admin", "sections": None, "is_super": True}

    users = _get_admin_users()
    if not users:
        return {"name": "Admin", "sections": None, "is_super": True}
    user = verify_admin_key(x_admin_key, users)
    if not user:
        raise HTTPException(status_code=401, detail="Contraseña incorrecta")
    return {
        "name": user.get("name", "Admin"),
        "sections": user.get("sections"),   # None = full access
        "is_super": user.get("sections") is None,
        "variant_key": user.get("variant_key"),   # ver POST /api/admin/chat-login en main.py
        "is_vendor": bool(user.get("is_vendor")),
    }


@admin_router.get("/api/admin/users")
async def list_admin_users(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    users = _get_admin_users()
    masked = []
    for i, u in enumerate(users):
        # Entradas ya migradas (key_hash) no tienen ningún texto plano del
        # que mostrar un preview parcial — eso es justamente el punto.
        if u.get("key_hash"):
            masked_key = "🔒 protegida"
        else:
            k = u.get("key", "")
            masked_key = (k[:2] + "***" + k[-2:]) if len(k) > 4 else "***"
        masked.append({"idx": i, "name": u.get("name", ""), "key_masked": masked_key,
                       "sections": u.get("sections"), "variant_key": u.get("variant_key"),
                       "is_vendor": bool(u.get("is_vendor")), "phone": u.get("phone", "")})
    return {"users": masked}


@admin_router.post("/api/admin/users")
async def create_admin_user(request: Request, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    body = await request.json()
    name = (body.get("name") or "").strip()
    key  = (body.get("key")  or "").strip()
    sections = body.get("sections")   # None = full access; list = restricted
    # variant_key (opcional): vincula este login a una fila de bot_ab_variants
    # (ej. "tom", "esteban") — ver POST /api/admin/chat-login en main.py, que
    # usa esto para saber quién está escribiendo cuando manda un mensaje de
    # WhatsApp y así reasignar la conversación / medir conversión por
    # persona real, no por a quién se le asignó originalmente.
    variant_key = (body.get("variant_key") or "").strip() or None
    is_vendor = bool(body.get("is_vendor"))
    # WhatsApp phone this person sends receipt photos from (optional) — see
    # admin_name_for_phone above; lets a gasto photo be attributed to them
    # by name instead of just "an admin sent this".
    phone = (body.get("phone") or "").strip()
    if not name or not key:
        raise HTTPException(400, "nombre y contraseña son requeridos")
    users = _get_admin_users()
    # verify_admin_key (no solo `u.get("key")==key`) para detectar el
    # duplicado incluso contra usuarios ya migrados a key_hash, donde no
    # queda ningún texto plano con el que comparar directamente.
    if verify_admin_key(key, users) is not None:
        raise HTTPException(409, "Ya existe un usuario con esa contraseña")
    users.append({
        "name": name, "key_hash": _hash_key(key), "sections": sections,
        "variant_key": variant_key, "is_vendor": is_vendor, "phone": phone,
    })
    _save_admin_users(users)
    return {"ok": True}


@admin_router.put("/api/admin/users/{idx}")
async def update_admin_user(idx: int, request: Request, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    body = await request.json()
    users = _get_admin_users()
    if idx < 0 or idx >= len(users):
        raise HTTPException(404, "Usuario no encontrado")
    if "name" in body:
        users[idx]["name"] = (body["name"] or "").strip()
    if body.get("key"):
        new_key = body["key"].strip()
        others = [u for i, u in enumerate(users) if i != idx]
        if verify_admin_key(new_key, others) is not None:
            raise HTTPException(409, "Ya existe un usuario con esa contraseña")
        users[idx]["key_hash"] = _hash_key(new_key)
        users[idx].pop("key", None)
    if "sections" in body:
        users[idx]["sections"] = body["sections"]
    if "variant_key" in body:
        users[idx]["variant_key"] = (body["variant_key"] or "").strip() or None
    if "is_vendor" in body:
        users[idx]["is_vendor"] = bool(body["is_vendor"])
    if "phone" in body:
        users[idx]["phone"] = (body["phone"] or "").strip()
    _save_admin_users(users)
    return {"ok": True}


@admin_router.delete("/api/admin/users/{idx}")
async def delete_admin_user(idx: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    users = _get_admin_users()
    if idx < 0 or idx >= len(users):
        raise HTTPException(404, "Usuario no encontrado")
    users.pop(idx)
    _save_admin_users(users)
    return {"ok": True}


# ── HTML page ─────────────────────────────────────────────────────────────────

@admin_router.get("/admin/reservas", response_class=HTMLResponse)
async def admin_page():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/", status_code=302)


# ── List reservations ─────────────────────────────────────────────────────────

@admin_router.get("/api/admin/reservas")
async def list_reservas(
    desde: Optional[str] = Query(None),
    hasta: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                wheres, params = [], []
                if desde:
                    wheres.append("fecha >= %s"); params.append(desde)
                if hasta:
                    wheres.append("fecha <= %s"); params.append(hasta)
                if status and status != "all":
                    wheres.append("status = %s"); params.append(status)
                if source and source != "all":
                    wheres.append("source = %s"); params.append(source)
                if search:
                    wheres.append(
                        "(nombre_cliente ILIKE %s OR telefono ILIKE %s OR email ILIKE %s)"
                    )
                    s = f"%{search}%"; params += [s, s, s]
                where_sql = ("WHERE " + " AND ".join(wheres)) if wheres else ""
                params.append(limit)
                cur.execute(f"""
                    SELECT id, source, source_id, appointment_id,
                           fecha, hora, nombre_cliente, email, telefono,
                           servicio, num_personas, num_adultos, num_ninos,
                           nombre_adultos, nombre_ninos,
                           ingreso_reserva, ingreso_extras, ingreso_total,
                           has_flex, COALESCE(flex_amount,0) AS flex_amount,
                           costo_operativo_fijo, costo_operativo_variable, costo_operativo_total,
                           ciudad_origen, como_supieron, clima_del_dia,
                           categoria_clientes, tipo_clientes, quien_atendio,
                           status, tiene_cruce, extras_json, observaciones,
                           payment_id, payment_status, creado_por,
                           COALESCE(pagos, '[]'::jsonb) AS pagos,
                           COALESCE(descuentos, '[]'::jsonb) AS descuentos,
                           created_at, updated_at
                    FROM {TABLE}
                    {where_sql}
                    ORDER BY fecha DESC, hora DESC NULLS LAST
                    LIMIT %s
                """, params)
                cols = [d[0] for d in cur.description]
                rows = []
                for row in cur.fetchall():
                    r = dict(zip(cols, row))
                    for k in ("fecha", "created_at", "updated_at"):
                        if r.get(k): r[k] = r[k].isoformat()
                    if r.get("hora"): r["hora"] = str(r["hora"])
                    for k in ("ingreso_reserva", "ingreso_extras", "ingreso_total",
                              "flex_amount",
                              "costo_operativo_fijo", "costo_operativo_variable", "costo_operativo_total"):
                        if r.get(k) is not None: r[k] = float(r[k])
                    if isinstance(r.get("pagos"), list):
                        r["pagos"] = _normalize_pagos_for_db(r["pagos"])
                    rows.append(r)

                from app.booking.db import get_confirmed_repeat_contacts, is_repeat_customer
                repeat_phones, repeat_emails = get_confirmed_repeat_contacts()
                for r in rows:
                    r["es_cliente_recurrente"] = is_repeat_customer(
                        r.get("telefono"), r.get("email"), repeat_phones, repeat_emails
                    )
        return {"reservas": rows, "total": len(rows)}
    except Exception as e:
        logger.error(f"Error listing reservas: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.get("/api/admin/reservas/worker-commission")
async def worker_commission_report(
    year: int = Query(...),
    worker: str = Query("Esteban"),
    umbral_res: int = Query(16),
    rate_res: float = Query(5000),
    pct_extras: float = Query(20),
    x_admin_key: str = Header(""),
):
    """Comisión mensual de un trabajador, para pagar por vender extras en
    persona y por sostener volumen alto de reservas — ver app/booking/db.py
    (added_at/sold_by) y extras-presenciales arriba para la mecánica base.

    Por mes calendario, dos componentes independientes:
    - Bono por reservas: cuando el total de reservas CONFIRMADAS de la
      empresa ese mes supera `umbral_res`, se paga `rate_res` por cada
      reserva por encima del umbral (no solo las del trabajador — es un
      bono por volumen alto, igual al que ya existe para Néstor en el
      Simulador Financiero).
    - Bono por extras: `pct_extras`% de la UTILIDAD (venta - costo, según
      stock_products.cost_per_unit) de los extras que este trabajador
      vendió en persona ese mes (mismo criterio que extras-presenciales:
      added_at cae el mismo día que la fecha del paseo).

    Debe quedar registrada ANTES de /api/admin/reservas/{rid} — mismo motivo
    que extras-presenciales."""
    _check_auth(x_admin_key)
    try:
        from app.booking.financial_router import CONFIRMED_STATUSES
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT id, fecha, status, extras_json
                        FROM {TABLE}
                        WHERE fecha >= %s AND fecha <= %s AND status = ANY(%s)""",
                    (f"{year}-01-01", f"{year}-12-31", list(CONFIRMED_STATUSES)),
                )
                rows = cur.fetchall()
                cur.execute("SELECT slug, cost_per_unit FROM stock_products WHERE slug IS NOT NULL")
                cost_by_slug = {slug: float(cost or 0) for slug, cost in cur.fetchall()}
    except Exception as e:
        logger.error(f"Error building worker-commission report: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    months = {m: {"reservas": 0, "venta_extras": 0.0, "costo_extras": 0.0, "items": []} for m in range(1, 13)}
    for rid, fecha, status, extras_json in rows:
        m = fecha.month
        months[m]["reservas"] += 1
        for key, val in _normalize_extras_to_dict(extras_json).items():
            if not isinstance(val, dict) or val.get("sold_by") != worker:
                continue
            added_at = val.get("added_at")
            if not added_at or str(added_at)[:10] != fecha.isoformat():
                continue
            qty = float(val.get("qty") or 1)
            unit_price = float(val.get("unit_price") or 0)
            venta = qty * unit_price
            costo = qty * cost_by_slug.get(key, 0)
            months[m]["venta_extras"] += venta
            months[m]["costo_extras"] += costo
            months[m]["items"].append({
                "reserva_id": rid, "fecha": fecha.isoformat(),
                "extra": val.get("name") or key, "qty": qty,
                "venta": venta, "costo": costo, "utilidad": venta - costo,
            })

    out = []
    for m in range(1, 13):
        d = months[m]
        utilidad_extras = d["venta_extras"] - d["costo_extras"]
        bono_reservas = max(0, d["reservas"] - umbral_res) * rate_res
        bono_extras = utilidad_extras * (pct_extras / 100)
        out.append({
            "month": m, "reservas": d["reservas"],
            "venta_extras": round(d["venta_extras"]), "costo_extras": round(d["costo_extras"]),
            "utilidad_extras": round(utilidad_extras),
            "bono_reservas": round(bono_reservas), "bono_extras": round(bono_extras),
            "total": round(bono_reservas + bono_extras),
            "items": d["items"],
        })
    return {
        "year": year, "worker": worker,
        "umbral_res": umbral_res, "rate_res": rate_res, "pct_extras": pct_extras,
        "months": out,
    }


# ── Single reservation ────────────────────────────────────────────────────────

@admin_router.get("/api/admin/reservas/extras-presenciales")
async def extras_presenciales_report(
    desde: str = Query(...),
    hasta: str = Query(...),
    x_admin_key: str = Header(""),
):
    """Extras vendidos EN PERSONA (added_at cae el mismo día que la fecha del
    paseo, y tienen sold_by) dentro de [desde, hasta], agrupados por quién lo
    vendió — insumo real para pagar el bono "extras presenciales" que hoy el
    dueño calcula a mano en el simulador de Sueldos. Ver _normalize_extras_to_dict
    y el diff en update_reserva() para cómo se guardan added_at/sold_by.
    Debe quedar registrada ANTES de /api/admin/reservas/{rid} — si no, FastAPI
    la matchea contra esa ruta e intenta parsear "extras-presenciales" como rid."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT id, nombre_cliente, fecha, extras_json
                        FROM {TABLE}
                        WHERE fecha >= %s AND fecha <= %s AND extras_json IS NOT NULL""",
                    (desde, hasta),
                )
                rows = cur.fetchall()
    except Exception as e:
        logger.error(f"Error building extras-presenciales report: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    by_worker: dict = {}
    for rid, nombre_cliente, fecha, extras_json in rows:
        fecha_str = fecha.isoformat() if hasattr(fecha, "isoformat") else str(fecha)
        for key, val in _normalize_extras_to_dict(extras_json).items():
            if not isinstance(val, dict):
                continue
            sold_by = val.get("sold_by")
            added_at = val.get("added_at")
            if not sold_by or not added_at:
                continue
            added_date = str(added_at)[:10]
            if added_date != fecha_str:
                continue
            qty = float(val.get("qty") or 1)
            unit_price = float(val.get("unit_price") or 0)
            entry = by_worker.setdefault(sold_by, {"total": 0.0, "items": []})
            entry["total"] += qty * unit_price
            entry["items"].append({
                "reserva_id": rid,
                "cliente": nombre_cliente,
                "fecha": fecha_str,
                "extra": val.get("name") or key,
                "qty": qty,
                "unit_price": unit_price,
                "subtotal": qty * unit_price,
                "added_at": added_at,
            })
    return {"desde": desde, "hasta": hasta, "por_trabajador": by_worker}


@admin_router.get("/api/admin/reservas/extras-vendidos")
async def extras_vendidos_report(
    desde: str = Query(...),
    hasta: str = Query(...),
    x_admin_key: str = Header(""),
):
    """Venta/costo/utilidad de los extras vendidos en [desde, hasta] (reservas
    CONFIRMADAS/pagadas/aprobadas, por fecha del paseo), separados en dos
    canales según el mismo criterio que extras-presenciales/worker-commission:
    - online: el extra no tiene `sold_by` -- lo agregó el cliente solo, vía el
      link de reserva (ver booking-soft.html / reserva_router.py).
    - presencial: el extra SÍ tiene `sold_by` -- lo vendió un trabajador en
      persona, agrupado por quién. A diferencia de extras-presenciales (que
      exige added_at == fecha del paseo, por ser insumo de un bono por venta
      del día), aquí se cuenta cualquier extra presencial de la reserva --
      esto es un reporte de ventas, no de bono.
    Costo según stock_products.cost_per_unit (mismo criterio que worker-commission).
    Debe quedar registrada ANTES de /api/admin/reservas/{rid} -- mismo motivo
    que extras-presenciales (si no, FastAPI intenta parsear "extras-vendidos"
    como rid)."""
    _check_auth(x_admin_key)
    try:
        from app.booking.financial_router import CONFIRMED_STATUSES, IVA_RATE
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT id, nombre_cliente, fecha, extras_json
                        FROM {TABLE}
                        WHERE fecha >= %s AND fecha <= %s AND status = ANY(%s)
                          AND extras_json IS NOT NULL""",
                    (desde, hasta, list(CONFIRMED_STATUSES)),
                )
                rows = cur.fetchall()
                cur.execute("SELECT slug, cost_per_unit FROM stock_products WHERE slug IS NOT NULL")
                cost_by_slug = {slug: float(cost or 0) for slug, cost in cur.fetchall()}
    except Exception as e:
        logger.error(f"Error building extras-vendidos report: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    online = {"venta": 0.0, "costo": 0.0, "items": []}
    by_worker: dict = {}
    for rid, nombre_cliente, fecha, extras_json in rows:
        fecha_str = fecha.isoformat() if hasattr(fecha, "isoformat") else str(fecha)
        for key, val in _normalize_extras_to_dict(extras_json).items():
            if not isinstance(val, dict):
                continue
            qty = float(val.get("qty") or 1)
            # unit_price (precio al cliente) y cost_per_unit (costo proveedor) vienen
            # con IVA incluido -- se les saca el IVA para que la utilidad sea neta.
            unit_price = float(val.get("unit_price") or 0) / (1 + IVA_RATE)
            venta = qty * unit_price
            costo = qty * cost_by_slug.get(key, 0) / (1 + IVA_RATE)
            item = {
                "reserva_id": rid, "cliente": nombre_cliente, "fecha": fecha_str,
                "extra": val.get("name") or key, "qty": qty,
                "venta": venta, "costo": costo, "utilidad": venta - costo,
            }
            sold_by = val.get("sold_by")
            if sold_by:
                entry = by_worker.setdefault(sold_by, {"venta": 0.0, "costo": 0.0, "items": []})
                entry["venta"] += venta
                entry["costo"] += costo
                entry["items"].append(item)
            else:
                online["venta"] += venta
                online["costo"] += costo
                online["items"].append(item)

    def _round_block(d):
        return {
            "venta": round(d["venta"]), "costo": round(d["costo"]),
            "utilidad": round(d["venta"] - d["costo"]), "items": d["items"],
        }

    por_trabajador = {w: _round_block(d) for w, d in by_worker.items()}
    presencial_venta = sum(d["venta"] for d in by_worker.values())
    presencial_costo = sum(d["costo"] for d in by_worker.values())
    online_out = _round_block(online)
    presencial_out = {
        "venta": round(presencial_venta), "costo": round(presencial_costo),
        "utilidad": round(presencial_venta - presencial_costo),
        "por_trabajador": por_trabajador,
    }
    return {
        "desde": desde, "hasta": hasta,
        "online": online_out,
        "presencial": presencial_out,
        "total": {
            "venta": online_out["venta"] + presencial_out["venta"],
            "costo": online_out["costo"] + presencial_out["costo"],
            "utilidad": online_out["utilidad"] + presencial_out["utilidad"],
        },
    }


@admin_router.get("/api/admin/reservas/{rid}")
async def get_reserva(rid: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT *, COALESCE(pagos,'[]'::jsonb) AS pagos, COALESCE(descuentos,'[]'::jsonb) AS descuentos FROM {TABLE} WHERE id=%s", (rid,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Not found")
                cols = [d[0] for d in cur.description]
                r = dict(zip(cols, row))

                # Flujo/plataforma/anuncio — se calculan ANTES de convertir
                # created_at a string (_compute_flujo necesita el datetime
                # real para el filtro "< created_at" contra whatsapp_conversations).
                from app.booking.booking_email import _compute_flujo, _booking_platform_bucket
                r["flujo"] = _compute_flujo(cur, r.get("telefono"), r.get("created_at"))
                ad_source = None
                ad_platform = None
                phone_norm = re.sub(r"[^0-9]", "", r.get("telefono") or "")
                if phone_norm:
                    try:
                        cur.execute(
                            "SELECT ad_source, ad_platform FROM whatsapp_leads WHERE phone_number = %s",
                            (phone_norm,),
                        )
                        lead_row = cur.fetchone()
                        if lead_row:
                            ad_source, ad_platform = lead_row
                    except Exception:
                        logger.exception("Ad source lookup failed for reserva %s", rid)
                r["platform"] = _booking_platform_bucket(r, ad_platform)
                r["ad_name"] = ad_source

                # Bot variant (a quién está asociada esta conversación) —
                # mismo criterio que bot_variant_join() en
                # hotboat-email-marketing-spec/backend/app/services/
                # platform_attribution.py: el último mensaje SALIENTE con
                # variante estampada (quien terminó respondiendo, no a
                # quién se le asignó inicialmente — ver
                # whatsapp_conversations.bot_variant). Fallback a
                # whatsapp_leads.bot_variant para conversaciones de antes
                # de que existiera el estampado por mensaje.
                r["bot_variant"] = None
                r["bot_variant_label"] = None
                r["bot_variant_is_human"] = False
                if phone_norm:
                    try:
                        cur.execute("""
                            SELECT COALESCE(
                                (
                                    SELECT wc2.bot_variant
                                    FROM whatsapp_conversations wc2
                                    WHERE wc2.phone_number = %s
                                      AND wc2.direction = 'outgoing'
                                      AND wc2.bot_variant IS NOT NULL
                                    ORDER BY wc2.created_at DESC
                                    LIMIT 1
                                ),
                                (
                                    SELECT wl2.bot_variant
                                    FROM whatsapp_leads wl2
                                    WHERE regexp_replace(wl2.phone_number, '[^0-9]', '', 'g') = %s
                                    ORDER BY (wl2.bot_variant IS NOT NULL) DESC, wl2.updated_at DESC NULLS LAST, wl2.id DESC
                                    LIMIT 1
                                )
                            ) AS bot_variant
                        """, (phone_norm, phone_norm))
                        bv_row = cur.fetchone()
                        if bv_row and bv_row[0]:
                            r["bot_variant"] = bv_row[0]
                            cur.execute(
                                "SELECT label, is_human FROM bot_ab_variants WHERE variant_key = %s",
                                (bv_row[0],),
                            )
                            v_row = cur.fetchone()
                            if v_row:
                                r["bot_variant_label"] = v_row[0]
                                r["bot_variant_is_human"] = bool(v_row[1])
                    except Exception:
                        logger.exception("bot_variant lookup failed for reserva %s", rid)

                for k in ("fecha", "created_at", "updated_at"):
                    if r.get(k): r[k] = r[k].isoformat()
                if r.get("hora"): r["hora"] = str(r["hora"])
                for k in ("ingreso_reserva", "ingreso_extras", "ingreso_total",
                          "costo_operativo_fijo", "costo_operativo_variable", "costo_operativo_total",
                          "coupon_discount", "dp_multiplier"):
                    if r.get(k) is not None: r[k] = float(r[k])
                # Ensure every reservation has a usable booking_ref for T&C firma links.
                # hotboat_web bookings: source_id IS the booking_ref (HB-xxxx).
                # All others: AA-{id} is a stable universal ref.
                if not r.get("booking_ref"):
                    if r.get("source") == "hotboat_web" and r.get("source_id"):
                        r["booking_ref"] = r["source_id"]
                    else:
                        r["booking_ref"] = f"AA-{r['id']}"
                if isinstance(r.get("pagos"), list):
                    r["pagos"] = _normalize_pagos_for_db(r["pagos"])

                from app.booking.db import get_confirmed_repeat_contacts, is_repeat_customer
                repeat_phones, repeat_emails = get_confirmed_repeat_contacts()
                r["es_cliente_recurrente"] = is_repeat_customer(
                    r.get("telefono"), r.get("email"), repeat_phones, repeat_emails
                )
                return r
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Update reservation (editable fields) ──────────────────────────────────────

class UpdateReservaRequest(BaseModel):
    status: Optional[str] = None
    nombre_cliente: Optional[str] = None
    telefono: Optional[str] = None
    email: Optional[str] = None
    observaciones: Optional[str] = None
    ciudad_origen: Optional[str] = None
    como_supieron: Optional[str] = None
    clima_del_dia: Optional[str] = None
    categoria_clientes: Optional[str] = None
    tipo_clientes: Optional[str] = None
    quien_atendio: Optional[str] = None
    num_personas: Optional[int] = None
    num_adultos: Optional[int] = None
    num_ninos: Optional[int] = None
    dp_multiplier: Optional[float] = None
    nombre_adultos: Optional[str] = None
    nombre_ninos: Optional[str] = None
    ingreso_reserva: Optional[float] = None
    ingreso_extras: Optional[float] = None
    ingreso_total: Optional[float] = None
    costo_operativo_fijo: Optional[float] = None
    costo_operativo_variable: Optional[float] = None
    costo_operativo_total: Optional[float] = None
    tiene_cruce: Optional[bool] = None
    extras_json: Optional[dict] = None
    tabla_snapshot_at_load: Optional[dict] = None
    pagos: Optional[list] = None
    descuentos: Optional[list] = None
    fecha: Optional[str] = None
    hora: Optional[str] = None
    medio_contacto: Optional[str] = None
    has_flex: Optional[bool] = None
    flex_amount: Optional[float] = None
    coupon_code: Optional[str] = None
    coupon_discount: Optional[float] = None
    coupon_extra_benefit: Optional[str] = None
    boletado: Optional[bool] = None
    incluir_en_utilidad: Optional[bool] = None
    propina_monto: Optional[float] = None
    propina_metodo_pago: Optional[str] = None
    propina_trabajadores: Optional[str] = None
    video_estado: Optional[str] = None
    transportista: Optional[str] = None
    num_adultos_2: Optional[int] = None
    num_ninos_2: Optional[int] = None


def _ensure_propina_columns():
    """propina_monto/propina_metodo_pago: tip left for the crew, tracked
    separately from `pagos` (which feeds financial_router.py's revenue/
    commission math) — a tip is not HotBoat revenue, so it must never be
    summed into ingreso_total or a pago's commission_deduction.
    propina_trabajadores: comma-separated list of who should receive this
    tip — same free-text/checkbox pattern as quien_atendio (not a FK table,
    just names from the same ATEND list in admin-bookings.html)."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS propina_monto NUMERIC DEFAULT 0;
                ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS propina_metodo_pago TEXT DEFAULT NULL;
                ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS propina_trabajadores TEXT DEFAULT '';
            """)
            conn.commit()


def _ensure_video_estado_column():
    """video_estado: operator-set status of the post-experience video delivery —
    '' /NULL means still pending, and 'no_necesario'/'enviado'/'enviado_editado'
    are the 3 ways it can be marked resolved — surfaced both on the reservation
    edit modal and as a check item in post_visit_check_email.py's auto-reminder."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS video_estado TEXT"
            )
            conn.commit()


def _ensure_transportista_column():
    """transportista: who is driving the client for a reservation that
    includes a transport/traslado extra — surfaced on the reservation edit
    modal only when extras_json has a transport-like item (see
    _reservaTieneTransporte() in admin-bookings.html), and checked by
    transporte_notifications.py's day-before reminder sweep so a booking
    never goes unassigned silently."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS transportista TEXT DEFAULT ''"
            )
            conn.commit()


def _ensure_second_boat_columns():
    """num_adultos_2/num_ninos_2: a group booking that uses BOTH HotBoats at
    once still lives in a single all_appointments row (one booking_ref, one
    receipt) — these hold the 2nd boat's headcount so the edit modal can
    price it as its own price_breakdown() tier and sum it into the same
    ingreso_reserva/num_personas as the 1st boat. NULL (the default) means
    "1 boat, unchanged" — existing rows and the public booking page are
    unaffected."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS num_adultos_2 INTEGER"
            )
            cur.execute(
                "ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS num_ninos_2 INTEGER"
            )
            conn.commit()


def _ensure_creado_por_column():
    """creado_por: name of the logged-in admin_users entry (resolve_admin_name)
    whose personal x-admin-key created this reservation from the admin panel —
    same pattern gastos_router already uses for gastos.creado_por. NULL/blank
    for reservations created before this column existed, or created via the
    public booking page (no login involved there)."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS creado_por TEXT"
            )
            conn.commit()


@admin_router.put("/api/admin/reservas/{rid}")
async def update_reserva(rid: int, body: UpdateReservaRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    # Not a DB column — only used below to detect a tabla submitted via the
    # client-facing /tabla/{ref} link while this admin session was open.
    tabla_snapshot_at_load = updates.pop('tabla_snapshot_at_load', None) or {}
    # coupon fields are nullable — include them if explicitly sent in the request
    if (
        'coupon_code' in body.model_fields_set
        or 'coupon_discount' in body.model_fields_set
        or 'coupon_extra_benefit' in body.model_fields_set
    ):
        _ensure_coupons_table()
    if 'coupon_code' in body.model_fields_set:
        updates['coupon_code'] = body.coupon_code
    if 'coupon_discount' in body.model_fields_set:
        updates['coupon_discount'] = body.coupon_discount or 0
    if 'coupon_extra_benefit' in body.model_fields_set:
        updates['coupon_extra_benefit'] = body.coupon_extra_benefit
    # boolean fields that can be False — include if explicitly sent
    if 'has_flex' in body.model_fields_set:
        updates['has_flex'] = body.has_flex
    if 'flex_amount' in body.model_fields_set:
        updates['flex_amount'] = body.flex_amount or 0
    if 'boletado' in body.model_fields_set:
        updates['boletado'] = body.boletado
    if 'incluir_en_utilidad' in body.model_fields_set:
        updates['incluir_en_utilidad'] = body.incluir_en_utilidad
    if ('propina_monto' in body.model_fields_set or 'propina_metodo_pago' in body.model_fields_set
            or 'propina_trabajadores' in body.model_fields_set):
        _ensure_propina_columns()
    if 'propina_monto' in body.model_fields_set:
        updates['propina_monto'] = body.propina_monto or 0
    if 'propina_metodo_pago' in body.model_fields_set:
        updates['propina_metodo_pago'] = body.propina_metodo_pago
    if 'propina_trabajadores' in body.model_fields_set:
        updates['propina_trabajadores'] = body.propina_trabajadores or ''
    if 'video_estado' in body.model_fields_set:
        _ensure_video_estado_column()
        updates['video_estado'] = body.video_estado or None
    if 'transportista' in body.model_fields_set:
        _ensure_transportista_column()
        updates['transportista'] = body.transportista or ''
    if 'num_adultos_2' in body.model_fields_set or 'num_ninos_2' in body.model_fields_set:
        _ensure_second_boat_columns()
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    try:
        from psycopg.types.json import Jsonb as PgJson
        with get_connection() as conn:
            with conn.cursor() as cur:
                # Convert dict/list fields for JSONB
                if "extras_json" in updates:
                    # Diff against what's currently stored so pre-existing extras
                    # keep their original added_at/sold_by — the frontend always
                    # sends the FULL extras dict on every save (see saveModal() in
                    # admin-bookings.html), never a diff, and never trusted for
                    # these two fields on items that already existed (only for
                    # sold_by on a genuinely new item).
                    cur.execute(f"SELECT extras_json FROM {TABLE} WHERE id=%s", (rid,))
                    old_row = cur.fetchone()
                    old_extras = _normalize_extras_to_dict(old_row[0]) if old_row else {}
                    now_iso = datetime.now(CHILE_TZ).isoformat()
                    new_extras = updates["extras_json"] or {}

                    # Protect tabla__* entries from a stale admin session: a customer
                    # can submit their own picks via /tabla/{ref} (tabla_router.py)
                    # at any time, independent of whether an admin has this
                    # reservation's edit modal open. If the live tabla__ keys no
                    # longer match what this session's modal loaded, someone else
                    # changed them in the meantime — trust the live DB value over
                    # whatever this (stale) save is sending for those keys, instead
                    # of silently dropping or overwriting the customer's real pick.
                    old_tabla = {k: v for k, v in old_extras.items() if k.startswith('tabla__')}
                    if old_tabla != tabla_snapshot_at_load:
                        extras_delta = 0.0
                        for k in [k for k in new_extras if k.startswith('tabla__')]:
                            v = new_extras.pop(k)
                            if isinstance(v, dict):
                                extras_delta -= float(v.get('qty', 0) or 0) * float(v.get('unit_price', 0) or 0)
                        for k, v in old_tabla.items():
                            new_extras[k] = v
                            if isinstance(v, dict):
                                extras_delta += float(v.get('qty', 0) or 0) * float(v.get('unit_price', 0) or 0)
                        if extras_delta:
                            if 'ingreso_extras' in updates:
                                updates['ingreso_extras'] = (updates['ingreso_extras'] or 0) + extras_delta
                            if 'ingreso_total' in updates:
                                updates['ingreso_total'] = (updates['ingreso_total'] or 0) + extras_delta
                        logger.warning(
                            "update_reserva(%s): tabla__ changed outside this admin session "
                            "(e.g. customer used /tabla link) — kept live value instead of the save's",
                            rid,
                        )

                    for key, val in new_extras.items():
                        if not isinstance(val, dict):
                            continue
                        old_val = old_extras.get(key)
                        if isinstance(old_val, dict) and old_val.get("added_at"):
                            val["added_at"] = old_val["added_at"]
                            if old_val.get("sold_by"):
                                val["sold_by"] = old_val["sold_by"]
                            else:
                                val.pop("sold_by", None)
                        elif old_val is not None:
                            # Existed before this feature — no fabricated date.
                            val.pop("added_at", None)
                            val.pop("sold_by", None)
                        else:
                            val["added_at"] = now_iso
                            if not val.get("sold_by"):
                                val.pop("sold_by", None)
                    # Mirror any tabla__ key with ingredients (added via "Agregar
                    # Tabla" in this modal) into tabla_selections. Both the
                    # "tablas pagadas sin ingredientes elegidos" check
                    # (_check_missing_tabla_selection) and the stock
                    # re-consumption (reconsume_booking) in stock_router.py read
                    # ONLY tabla_selections, never extras_json — without this,
                    # ingredients picked here would never clear that alert or
                    # feed the stock discount, same as a customer's own
                    # /tabla/{ref} submission (tabla_router.submit_tabla) does.
                    for _k, _v in new_extras.items():
                        if not _k.startswith('tabla__') or not isinstance(_v, dict):
                            continue
                        _e1, _e2, _e3 = _v.get('elige_1'), _v.get('elige_2'), _v.get('elige_3')
                        if not _e1 or not isinstance(_e2, list) or not isinstance(_e3, list):
                            continue
                        cur.execute(f"SELECT source_id FROM {TABLE} WHERE id=%s", (rid,))
                        _src_row = cur.fetchone()
                        _booking_ref = (_src_row[0] if _src_row and _src_row[0] else f"AA-{rid}")
                        cur.execute(
                            """
                            INSERT INTO tabla_selections (booking_ref, tabla_type, elige_1, elige_2, elige_3, completed_at)
                            VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, NOW())
                            ON CONFLICT (booking_ref) DO UPDATE SET
                              tabla_type   = EXCLUDED.tabla_type,
                              elige_1      = EXCLUDED.elige_1,
                              elige_2      = EXCLUDED.elige_2,
                              elige_3      = EXCLUDED.elige_3,
                              completed_at = EXCLUDED.completed_at
                            """,
                            (
                                _booking_ref,
                                _v.get('tabla_type', _k.replace('tabla__', '', 1)),
                                _e1,
                                json.dumps(_e2, ensure_ascii=False),
                                json.dumps(_e3, ensure_ascii=False),
                            ),
                        )

                    updates["extras_json"] = PgJson(new_extras)
                if "pagos" in updates:
                    updates["pagos"] = PgJson(_normalize_pagos_for_db(updates["pagos"]))
                if "descuentos" in updates:
                    updates["descuentos"] = PgJson(updates["descuentos"])

                set_parts = [f"{k}=%s" for k in updates]
                set_parts.append("updated_at=NOW()")
                params = list(updates.values()) + [rid]
                cur.execute(
                    f"UPDATE {TABLE} SET {', '.join(set_parts)} WHERE id=%s",
                    params
                )

                # Calendario Extras: alojamiento añadido/editado en panel (no viene de accommodation-create)
                if "extras_json" in updates or "status" in updates:
                    cur.execute(
                        f"SELECT source, source_id, nombre_cliente, telefono, num_personas, fecha, extras_json, status "
                        f"FROM {TABLE} WHERE id=%s",
                        (rid,),
                    )
                    sync_row = cur.fetchone()
                    if sync_row:
                        src, src_id_row, nombre, tel, npers, fecha_v, ej, cur_status = sync_row
                        # Calendario extras: cualquier source; sync interno evita duplicar HB+HA
                        if "extras_json" in updates:
                            sync_aloj_addons_from_appointment_cursor(
                                cur,
                                appointment_id=rid,
                                source=src or "",
                                source_id=(str(src_id_row) if src_id_row is not None else None),
                                extras_json=ej,
                                nombre_cliente=nombre or "",
                                telefono=tel,
                                num_personas=npers,
                                fecha=fecha_v,
                                status=cur_status,
                            )
                        elif "status" in updates:
                            update_synced_aloj_calendar_status(cur, rid, cur_status)

                conn.commit()

        # ── Trigger status-change emails ───────────────────────────────────
        if "status" in updates:
            try:
                from app.booking.booking_email import send_email_for_trigger_with_data
                with get_connection() as conn3:
                    with conn3.cursor() as cur3:
                        cur3.execute(
                            f"SELECT id, email, nombre_cliente, telefono, fecha, hora, "
                            f"num_personas, ingreso_total, ingreso_reserva, ingreso_extras, "
                            f"source_id, source FROM {TABLE} WHERE id=%s",
                            (rid,)
                        )
                        rr = cur3.fetchone()
                if rr:
                    email_to = (rr[1] or "").strip()
                    row_data = {
                        "id": rr[0],
                        "nombre_cliente": rr[2], "telefono": rr[3],
                        "fecha": str(rr[4]) if rr[4] else "",
                        "hora": str(rr[5])[:5] if rr[5] else "",
                        "num_personas": rr[6],
                        "ingreso_total": rr[7], "ingreso_reserva": rr[8], "ingreso_extras": rr[9],
                        "source_id": rr[10], "source": rr[11],
                        "status": updates["status"],
                    }
                    new_status = updates["status"]
                    trigger = "booking_cancelled" if new_status == "cancelled" else "booking_status_changed"
                    if email_to:
                        em = send_email_for_trigger_with_data(trigger, email_to, row_data)
                        logger.info("Status-change email trigger=%s result=%s", trigger, em)
            except Exception as em_err:
                logger.warning("Status-change email error: %s", em_err)

        return {"ok": True}
    except Exception as e:
        logger.error(f"Error updating reserva {rid}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Create reservation ────────────────────────────────────────────────────────

@admin_router.post("/api/admin/reservas")
async def create_reserva(x_admin_key: str = Header(""), request: Request = None):
    _check_auth(x_admin_key)
    try:
        from psycopg.types.json import Jsonb as PgJson
        body = await request.json()
        fecha = body.get("fecha")
        hora = body.get("hora")
        nombre = (body.get("nombre_cliente") or "").strip()
        if not fecha or not nombre:
            raise HTTPException(status_code=400, detail="fecha y nombre_cliente son obligatorios")
        _ensure_creado_por_column()
        creado_por = resolve_admin_name(x_admin_key)
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    INSERT INTO {TABLE}
                    (source, fecha, hora, nombre_cliente, telefono, email,
                     servicio, num_personas, ingreso_reserva, ingreso_extras, ingreso_total,
                     costo_operativo_fijo, status, extras_json, descuentos, pagos, creado_por, created_at, updated_at)
                    VALUES ('manual', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '{{}}', '[]', '[]', %s, NOW(), NOW())
                    RETURNING id
                """, (fecha, hora or None, nombre,
                      body.get("telefono") or None, body.get("email") or None,
                      body.get("servicio") or "HotBoat Trip",
                      body.get("num_personas") or None,
                      float(body.get("ingreso_reserva") or 0),
                      float(body.get("ingreso_extras") or 0),
                      float(body.get("ingreso_total") or body.get("ingreso_reserva") or 0),
                      float(body.get("costo_operativo_fijo") or 18000),
                      body.get("status") or "confirmed",
                      creado_por))
                new_id = cur.fetchone()[0]
                conn.commit()

        # Optionally send confirmation email using raw data
        send_confirmation = body.get("send_confirmation", False)
        customer_email = (body.get("email") or "").strip()
        if send_confirmation and customer_email:
            try:
                from app.booking.booking_email import send_email_for_trigger_with_data
                row_data = {
                    "id": new_id,
                    "booking_ref": f"MANUAL-{new_id}",
                    "customer_name": nombre,
                    "customer_phone": body.get("telefono") or "",
                    "customer_email": customer_email,
                    "booking_date": str(fecha),
                    "booking_time": str(hora or ""),
                    "num_people": body.get("num_personas") or "",
                    "subtotal": float(body.get("ingreso_reserva") or 0),
                    "extras_total": 0,
                    "total_price": float(body.get("ingreso_total") or body.get("ingreso_reserva") or 0),
                    "status": body.get("status") or "confirmed",
                    "source": "manual",
                }
                em = send_email_for_trigger_with_data("booking_created", customer_email, row_data)
                logger.info(f"Manual booking confirmation email: {em}")
            except Exception as em_err:
                logger.warning(f"Manual booking confirmation email failed: {em_err}")

        # Report Purchase conversion to Meta for CTWA leads
        try:
            phone = (body.get("telefono") or "").strip()
            total = float(body.get("ingreso_total") or body.get("ingreso_reserva") or 0)
            status = body.get("status") or "confirmed"
            if phone and total > 0 and status == "confirmed":
                import asyncio
                from app.meta.conversions import fire_purchase_from_booking
                asyncio.create_task(fire_purchase_from_booking(phone, total))
        except Exception as capi_err:
            logger.warning(f"Meta CAPI Purchase (manual) failed: {capi_err}")

        return {"ok": True, "id": new_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating reserva: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Delete reservation ────────────────────────────────────────────────────────

@admin_router.delete("/api/admin/reservas/{rid}")
async def delete_reserva(rid: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT nombre_cliente, fecha, hora, source, source_id FROM {TABLE} WHERE id=%s", (rid,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Not found")
                nombre_cliente, fecha, hora, source, source_id = row
                cur.execute(f"DELETE FROM {TABLE} WHERE id=%s", (rid,))
                conn.commit()
        return {"ok": True, "deleted": rid}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting reserva {rid}: {e}")



@admin_router.post("/api/admin/fix-blocked-slot")
async def fix_blocked_slot(
    x_admin_key: str = Header(""),
    fecha: str = Query(...),
    hora: str = Query(...),
):
    """Force-cancel any active booking at the given date/time in all_appointments."""
    _check_auth(x_admin_key)
    try:
        updated = []
        with get_connection() as conn:
            with conn.cursor() as cur:
                # Cancel in all_appointments
                cur.execute(
                    """UPDATE all_appointments SET status='cancelled', updated_at=NOW()
                       WHERE fecha=%s::date AND hora=%s::time
                         AND status NOT IN ('cancelled','rejected','cancelada')
                       RETURNING id, nombre_cliente, source""",
                    (fecha, hora)
                )
                for r in cur.fetchall():
                    updated.append({"table": "all_appointments", "id": r[0], "customer": r[1], "source": r[2]})

                conn.commit()

        # Clear availability cache
        try:
            from app.booking import router as _br
            _br._avail_cache.clear()
        except Exception:
            pass

        return {"ok": True, "updated": updated, "slot_should_now_be_free": f"{fecha} {hora}"}
    except Exception as e:
        logger.error(f"fix_blocked_slot error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Stats ──────────────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/reports/cash")
async def get_cash_report(
    days: int = Query(7, ge=1, le=365),
    method: str = Query(""),
    x_admin_key: str = Header(""),
):
    """Daily cash/payment breakdown from all_appointments.pagos JSONB array."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                method_filter = ""
                params: list = [days]
                if method:
                    method_filter = "AND LOWER(pago->>'method') = %s"
                    params.append(method.lower())

                cur.execute(f"""
                    SELECT
                        (pago->>'date')::date           AS dia,
                        COUNT(*)::int                   AS cnt,
                        SUM((pago->>'amount')::numeric) AS total,
                        LOWER(pago->>'method')          AS met
                    FROM all_appointments,
                         jsonb_array_elements(COALESCE(pagos, '[]'::jsonb)) AS pago
                    WHERE (pago->>'date')::date >= CURRENT_DATE - (%s || ' days')::interval
                      AND (pago->>'amount') IS NOT NULL
                      AND (pago->>'amount')::numeric > 0
                      {method_filter}
                    GROUP BY dia, met
                    ORDER BY dia ASC, met
                """, params)
                rows_raw = cur.fetchall()

        from collections import defaultdict
        by_day: dict = defaultdict(lambda: {"count": 0, "total": 0.0, "by_method": {}})
        for dia, cnt, total, met in rows_raw:
            key = str(dia)
            by_day[key]["count"] += cnt
            by_day[key]["total"] = round(by_day[key]["total"] + float(total or 0), 0)
            by_day[key]["by_method"][met or "otro"] = round(
                by_day[key]["by_method"].get(met or "otro", 0) + float(total or 0), 0
            )

        rows = [
            {"fecha": k, "count": v["count"], "total": v["total"], "by_method": v["by_method"]}
            for k, v in sorted(by_day.items())
        ]
        return {"rows": rows}
    except Exception as e:
        logger.exception("cash report error")
        raise HTTPException(500, str(e))


@admin_router.get("/api/admin/analytics/funnel")
async def get_conversion_funnel(
    days: int = Query(30, ge=1, le=365),
    x_admin_key: str = Header(""),
):
    """Embudo de conversión del sitio de reservas: cuántas sesiones llegaron
    a cada etapa (booking_funnel_sessions es una vista sobre
    booking_visitor_events — ver ensure_analytics_views en db.py)."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        COUNT(*)                                            AS total_sessions,
                        COUNT(*) FILTER (WHERE viewed_prices)               AS viewed_prices,
                        COUNT(*) FILTER (WHERE entered_booking_flow)        AS entered_booking_flow,
                        COUNT(*) FILTER (WHERE selected_date)               AS selected_date,
                        COUNT(*) FILTER (WHERE completed_booking)           AS completed_booking,
                        COUNT(*) FILTER (WHERE link_token IS NOT NULL)      AS from_tracked_link
                    FROM booking_funnel_sessions
                    WHERE first_seen_at >= NOW() - (%s || ' days')::interval
                    """,
                    (days,),
                )
                row = cur.fetchone()
                cols = [
                    "total_sessions", "viewed_prices", "entered_booking_flow",
                    "selected_date", "completed_booking", "from_tracked_link",
                ]
                return {"days": days, **dict(zip(cols, row))}
    except Exception as e:
        logger.error(f"get_conversion_funnel error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.get("/api/admin/analytics/activity")
async def get_visitor_activity(
    phone: Optional[str] = Query(None, description="Filtra por teléfono (link de seguimiento)"),
    session_id: Optional[str] = Query(None),
    days: int = Query(7, ge=1, le=365),
    limit: int = Query(200, ge=1, le=1000),
    x_admin_key: str = Header(""),
):
    """Detalle evento por evento de lo que hicieron los visitantes del sitio
    de reservas — a diferencia de los otros dos endpoints (que solo dicen si
    llegaron a una etapa), acá se ve cada acción, en orden, con fecha/hora."""
    _check_auth(x_admin_key)
    try:
        wheres = ["recorded_at >= NOW() - (%s || ' days')::interval"]
        params: list = [days]
        if phone:
            wheres.append("phone = %s")
            params.append("".join(ch for ch in phone if ch.isdigit()))
        if session_id:
            wheres.append("session_id = %s")
            params.append(session_id)
        params.append(limit)

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT id, session_id, event_type, extra_date, time_label,
                           recorded_at, lang, referrer, is_returning, link_token,
                           phone, customer_name
                    FROM booking_visitor_activity
                    WHERE {' AND '.join(wheres)}
                    ORDER BY recorded_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                cols = [
                    "id", "session_id", "event_type", "extra_date", "time_label",
                    "recorded_at", "lang", "referrer", "is_returning", "link_token",
                    "phone", "customer_name",
                ]
                rows = []
                for r in cur.fetchall():
                    d = dict(zip(cols, r))
                    if d.get("recorded_at"):
                        d["recorded_at"] = str(d["recorded_at"])
                    rows.append(d)
        return {"activity": rows}
    except Exception as e:
        logger.error(f"get_visitor_activity error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.get("/api/admin/stats")
async def get_stats(
    year: int = Query(2026),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                # Monthly revenue
                cur.execute(f"""
                    SELECT EXTRACT(MONTH FROM fecha)::int AS mes,
                           COUNT(*) AS n_reservas,
                           SUM(ingreso_total) AS ingresos,
                           SUM(ingreso_extras) AS extras,
                           SUM(costo_operativo_total) AS costos,
                           SUM(ingreso_total - COALESCE(costo_operativo_total,0)) AS margen
                    FROM {TABLE}
                    WHERE EXTRACT(YEAR FROM fecha)=%s
                      AND (status IS NULL OR status NOT IN ('cancelled','rejected','cancelada','rechazada'))
                    GROUP BY mes ORDER BY mes
                """, (year,))
                monthly = [{"mes": int(r[0]), "n_reservas": int(r[1]),
                            "ingresos": float(r[2] or 0), "extras": float(r[3] or 0),
                            "costos": float(r[4] or 0), "margen": float(r[5] or 0)}
                           for r in cur.fetchall()]

                # Status breakdown
                cur.execute(f"""
                    SELECT status, COUNT(*) FROM {TABLE}
                    WHERE EXTRACT(YEAR FROM fecha)=%s GROUP BY status
                """, (year,))
                by_status = {(r[0] or "sin estado"): int(r[1]) for r in cur.fetchall()}

                # Source breakdown
                cur.execute(f"""
                    SELECT source, COUNT(*) FROM {TABLE}
                    WHERE EXTRACT(YEAR FROM fecha)=%s GROUP BY source
                """, (year,))
                by_source = {(r[0] or "desconocido"): int(r[1]) for r in cur.fetchall()}

                # Totals
                cur.execute(f"""
                    SELECT COUNT(*), SUM(ingreso_total), AVG(ingreso_total), AVG(num_personas::float)
                    FROM {TABLE}
                    WHERE EXTRACT(YEAR FROM fecha)=%s
                      AND (status IS NULL OR status NOT IN ('cancelled','rejected','cancelada','rechazada'))
                """, (year,))
                r = cur.fetchone()
                totals = {
                    "total_reservas": int(r[0] or 0),
                    "total_ingresos": float(r[1] or 0),
                    "avg_reserva": float(r[2] or 0),
                    "avg_personas": float(r[3] or 0) if r[3] else 0,
                }

        return {"monthly": monthly, "by_status": by_status, "by_source": by_source, **totals}
    except Exception as e:
        logger.error(f"Stats error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Log viewer ───────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/logs")
async def get_logs(
    n:      int = Query(200, ge=1, le=500),
    level:  str = Query(""),
    search: str = Query(""),
    x_admin_key: str = Header(""),
):
    """Return the last N in-memory log lines, optionally filtered."""
    from app.log_buffer import log_buffer
    lines = list(log_buffer)[-n:]
    if level:
        lines = [l for l in lines if l["level"] == level.upper()]
    if search:
        s = search.lower()
        lines = [l for l in lines if s in l["message"].lower() or s in l["logger"].lower()]
    return {"count": len(lines), "lines": lines}


# ── Clients ───────────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/clients")
async def list_clients(
    search: Optional[str] = Query(None),
    limit: int = Query(200),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                where, params = "", []
                if search:
                    where = "WHERE nombre_cliente ILIKE %s OR telefono ILIKE %s OR email ILIKE %s"
                    s = f"%{search}%"; params = [s, s, s]
                params.append(limit)
                cur.execute(f"""
                    SELECT telefono,
                           MAX(nombre_cliente) AS nombre,
                           MAX(email) AS email,
                           COUNT(*) AS total_reservas,
                           SUM(ingreso_total) AS total_gastado,
                           MAX(fecha) AS ultima_reserva,
                           MIN(fecha) AS primera_reserva
                    FROM {TABLE}
                    {where}
                    GROUP BY telefono
                    ORDER BY total_reservas DESC, ultima_reserva DESC
                    LIMIT %s
                """, params)
                cols = [d[0] for d in cur.description]
                clients = []
                for row in cur.fetchall():
                    c = dict(zip(cols, row))
                    for k in ("ultima_reserva", "primera_reserva"):
                        if c.get(k): c[k] = c[k].isoformat()
                    if c.get("total_gastado"): c["total_gastado"] = float(c["total_gastado"])
                    clients.append(c)
        return {"clients": clients}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Vacation days ─────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/vacation-days")
async def list_vacation_days(
    desde: Optional[str] = Query(None),
    hasta: Optional[str] = Query(None),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    from datetime import date as _date
    fd = _date.fromisoformat(desde) if desde else None
    td = _date.fromisoformat(hasta) if hasta else None
    return {"vacation_days": get_vacation_days(fd, td)}


class VacationDayRequest(BaseModel):
    date: str
    reason: Optional[str] = ""


@admin_router.post("/api/admin/vacation-days")
async def add_vacation(body: VacationDayRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from datetime import date as _date
    d = _date.fromisoformat(body.date)
    ok = add_vacation_day(d, body.reason or "")
    if not ok:
        raise HTTPException(status_code=500, detail="Error adding vacation day")
    return {"ok": True, "date": body.date}


@admin_router.delete("/api/admin/vacation-days/{fecha}")
async def delete_vacation(fecha: str, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from datetime import date as _date
    d = _date.fromisoformat(fecha)
    ok = remove_vacation_day(d)
    return {"ok": ok, "date": fecha}


# ── Per-day urgency overrides ─────────────────────────────────────────────────

@admin_router.get("/api/admin/urgency-days")
async def list_urgency_days(
    desde: Optional[str] = Query(None),
    hasta: Optional[str] = Query(None),
    entity_type: str = Query("hotboat"),
    entity_slug: str = Query("", description="Product slug alojamiento / experiencia / pack; vacío = HotBoat global"),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    from datetime import date as _date
    fd = _date.fromisoformat(desde) if desde else None
    td = _date.fromisoformat(hasta) if hasta else None
    et, slug = normalize_urgency_entity(entity_type, entity_slug)
    return {"urgency_days": get_urgency_days(fd, td, entity_type=et, entity_slug=slug)}


class UrgencyDayRequest(BaseModel):
    date: str
    enabled: bool = True
    reason: Optional[str] = ""
    entity_type: str = "hotboat"
    entity_slug: str = ""
    profile_key: Optional[str] = None
    ghost_times: Optional[List[str]] = None


@admin_router.post("/api/admin/urgency-days")
async def add_urgency_day_route(body: UrgencyDayRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from datetime import date as _date
    d = _date.fromisoformat(body.date)
    et, slug = normalize_urgency_entity(body.entity_type, body.entity_slug)
    ok = set_urgency_day(d, body.enabled, body.reason or "", entity_type=et,
                         entity_slug=slug, profile_key=body.profile_key,
                         ghost_times=body.ghost_times or [])
    if not ok:
        raise HTTPException(status_code=500, detail="Error setting urgency day")
    # Invalidate cached availability so day override applies immediately.
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True, "date": body.date, "enabled": body.enabled}


@admin_router.delete("/api/admin/urgency-days/{fecha}")
async def delete_urgency_day_route(
    fecha: str,
    entity_type: str = Query("hotboat"),
    entity_slug: str = Query("", description="Product slug; vacío = HotBoat global"),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    from datetime import date as _date
    d = _date.fromisoformat(fecha)
    et, slug = normalize_urgency_entity(entity_type, entity_slug)
    ok = remove_urgency_day(d, entity_type=et, entity_slug=slug)
    # Invalidate cached availability so day override removal applies immediately.
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": ok, "date": fecha}


# ── Settings ──────────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/settings")
async def get_all_settings(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_urgency_config, get_dp_config
    return {
        "urgency_mode": is_urgency_mode(),
        "urgency_config": get_urgency_config(),
        "dynamic_pricing": get_dp_config(),
        "booking_visitor_notif": get_setting("booking_visitor_notif", "false") == "true",
    }


@admin_router.put("/api/admin/settings/visitor-notif")
async def set_visitor_notif(x_admin_key: str = Header(""), enabled: bool = True):
    _check_auth(x_admin_key)
    set_setting("booking_visitor_notif", "true" if enabled else "false")
    return {"ok": True, "booking_visitor_notif": enabled}


class SettingsRequest(BaseModel):
    urgency_mode: Optional[bool] = None


@admin_router.put("/api/admin/settings")
async def update_settings(body: SettingsRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    if body.urgency_mode is not None:
        set_setting("urgency_mode", "true" if body.urgency_mode else "false")
    return {"ok": True, "urgency_mode": is_urgency_mode()}


# ── Operating hours ────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/operating-hours")
async def get_op_hours(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    return {"hours": get_operating_hours()}


class OperatingHoursRequest(BaseModel):
    hours: list  # list of "HH:MM" strings


@admin_router.put("/api/admin/operating-hours")
async def update_op_hours(body: OperatingHoursRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    if not body.hours:
        raise HTTPException(status_code=400, detail="Debe haber al menos un horario")
    set_operating_hours(body.hours)
    # Invalidate availability cache so new hours take effect immediately
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True, "hours": get_operating_hours()}


# ── Minimum advance booking ──────────────────────────────────────────────────

@admin_router.get("/api/admin/min-advance-hours")
async def get_min_advance_hours_endpoint(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_min_advance_hours
    return {"hours": get_min_advance_hours()}


class MinAdvanceHoursRequest(BaseModel):
    hours: float


@admin_router.put("/api/admin/min-advance-hours")
async def update_min_advance_hours_endpoint(body: MinAdvanceHoursRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    if body.hours < 0:
        raise HTTPException(status_code=400, detail="Las horas de anticipación no pueden ser negativas")
    from app.booking.operator_settings import set_min_advance_hours, get_min_advance_hours
    set_min_advance_hours(body.hours)
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True, "hours": get_min_advance_hours()}


# ── Schedule types & urgency modes (calendar day profiles) ─────────────────────
# Both are simple JSON lists persisted in the generic settings KV store. The admin
# calendar lets you assign one of these profiles to specific days.

def _normalize_hhmm_list(values) -> list:
    """Keep only valid 'HH:MM' strings, zero-padded, in original order."""
    out = []
    for v in (values or []):
        s = str(v).strip()
        parts = s.split(":")
        if len(parts) < 2:
            continue
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if 0 <= h <= 23 and 0 <= m <= 59:
            out.append(f"{h:02d}:{m:02d}")
    return out


def _parse_duration(v):
    """Duración de paseo en horas (float >0) o None si no está configurada (usa el global)."""
    try:
        d = float(v)
        return d if d > 0 else None
    except (TypeError, ValueError):
        return None


@admin_router.get("/api/admin/schedule-types")
async def get_schedule_types(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    raw = get_setting("schedule_types", "")
    try:
        types = json.loads(raw) if raw else []
    except Exception:
        types = []
    return {"schedule_types": types}


class ScheduleTypesRequest(BaseModel):
    schedule_types: list


@admin_router.put("/api/admin/schedule-types")
async def update_schedule_types(body: ScheduleTypesRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    cleaned = []
    for t in (body.schedule_types or []):
        if not isinstance(t, dict):
            continue
        cleaned.append({
            "id": str(t.get("id") or "").strip() or f"s{len(cleaned)+1}",
            "name": str(t.get("name") or "").strip() or f"Horario {len(cleaned)+1}",
            "hours": _normalize_hhmm_list(t.get("hours")),
            "ghost_times": _normalize_hhmm_list(t.get("ghost_times")),
            "duration_hours": _parse_duration(t.get("duration_hours")),
        })
    set_setting("schedule_types", json.dumps(cleaned))
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True, "schedule_types": cleaned}


@admin_router.get("/api/admin/urgency-modes")
async def get_urgency_modes(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    raw = get_setting("urgency_modes", "")
    try:
        modes = json.loads(raw) if raw else []
    except Exception:
        modes = []
    return {"urgency_modes": modes}


class UrgencyModesRequest(BaseModel):
    urgency_modes: list


@admin_router.put("/api/admin/urgency-modes")
async def update_urgency_modes(body: UrgencyModesRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    cleaned = []
    for m in (body.urgency_modes or []):
        if not isinstance(m, dict):
            continue
        try:
            gap = float(m.get("gap_hours", 3) or 3)
        except (TypeError, ValueError):
            gap = 3
        cleaned.append({
            "id": str(m.get("id") or "").strip() or f"u{len(cleaned)+1}",
            "name": str(m.get("name") or "").strip() or f"Urgencia {len(cleaned)+1}",
            "seed_times": _normalize_hhmm_list(m.get("seed_times")),
            "gap_hours": gap,
            "ghost_times": _normalize_hhmm_list(m.get("ghost_times")),
            "duration_hours": _parse_duration(m.get("duration_hours")),
        })
    set_setting("urgency_modes", json.dumps(cleaned))
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True, "urgency_modes": cleaned}


@admin_router.post("/api/admin/availability-cache-clear")
async def clear_availability_cache(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True}


@admin_router.get("/api/admin/availability-debug")
async def availability_debug(
    x_admin_key: str = Header(""),
    fecha: str = Query(None, description="Specific date YYYY-MM-DD to inspect raw DB rows"),
    days: int = Query(7, ge=1, le=14),
):
    """Diagnostic: operating hours, booked slots seen by the checker,
    and (when fecha= is given) raw ``all_appointments`` rows for that date."""
    _check_auth(x_admin_key)
    from datetime import datetime, timedelta, date as _date
    from zoneinfo import ZoneInfo
    from app.db.queries import get_booked_slots
    from app.booking.operator_settings import (
        get_operating_hours,
        get_operating_hours_as_ints,
        get_urgency_days,
        is_urgency_mode,
        get_urgency_config,
    )
    from app.bot.availability import AvailabilityChecker

    CHILE_TZ = ZoneInfo("America/Santiago")
    now = datetime.now(CHILE_TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days)

    op_hours_str = get_operating_hours()
    op_hours_int = get_operating_hours_as_ints()

    booked_raw = await get_booked_slots(start, end)
    booked_summary = []
    for s in booked_raw:
        dt = s.get("starts_at")
        if dt:
            booked_summary.append({
                "date": str(dt.date()),
                "time": dt.strftime("%H:%M"),
                "status": s.get("status"),
                "customer": s.get("customer_name"),
                "service": s.get("service_name"),
            })

    result = {
        "operating_hours_db_strings": op_hours_str,
        "operating_hours_as_ints": op_hours_int,
        "urgency_mode_global": is_urgency_mode(),
        "urgency_config": get_urgency_config(),
        "urgency_day_overrides": get_urgency_days(start.date(), end.date()),
        "booked_slots_seen_by_checker": booked_summary,
        "period": {"from": str(start.date()), "to": str(end.date())},
    }

    if fecha:
        raw: dict = {"all_appointments": []}
        try:
            fd = _date.fromisoformat(fecha)
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, source, source_id, fecha, hora, nombre_cliente, status"
                        " FROM all_appointments WHERE fecha = %s ORDER BY hora, source",
                        (fecha,)
                    )
                    for r in cur.fetchall():
                        raw["all_appointments"].append({
                            "id": r[0], "source": r[1], "source_id": r[2],
                            "date": str(r[3]), "time": str(r[4]),
                            "customer": r[5], "status": r[6],
                        })
        except Exception as e:
            raw["error"] = str(e)
        result["raw_db_rows"] = raw
        # Also include effective slot-level diagnosis for this specific day
        try:
            checker = AvailabilityChecker()
            start_day = datetime(fd.year, fd.month, fd.day, 0, 0, 0, tzinfo=CHILE_TZ)
            end_day = datetime(fd.year, fd.month, fd.day, 23, 59, 59, tzinfo=CHILE_TZ)
            avail_slots = await checker.get_available_slots(start_day, end_day)
            avail_times = sorted({s["time"] for s in avail_slots if str(s["date"]) == fecha})
            op_times = sorted({f"{h:02d}:00" for h in op_hours_int})
            blocked_times = [t for t in op_times if t not in avail_times]
            result["slot_diagnosis"] = {
                "date": fecha,
                "operating_times": op_times,
                "available_times": avail_times,
                "blocked_times": blocked_times,
            }
        except Exception as e:
            result["slot_diagnosis_error"] = str(e)

    return result


# ── Urgency config ─────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/urgency-config")
async def get_urgency_cfg(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_urgency_config
    return get_urgency_config()


class UrgencyConfigRequest(BaseModel):
    seed_times: Optional[list] = None
    gap_hours: Optional[float] = None


@admin_router.put("/api/admin/urgency-config")
async def update_urgency_cfg(body: UrgencyConfigRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_urgency_config, set_urgency_config
    cfg = get_urgency_config()
    if body.seed_times is not None:
        cfg["seed_times"] = [t for t in body.seed_times if t]
    if body.gap_hours is not None:
        cfg["gap_hours"] = max(0.5, float(body.gap_hours))
    set_urgency_config(cfg)
    # Invalidate cached availability so urgency config takes effect immediately.
    try:
        from app.booking import router as _booking_router
        _booking_router._avail_cache.clear()
    except Exception:
        pass
    return {"ok": True, "config": cfg}


# ── Dynamic pricing config ─────────────────────────────────────────────────────

@admin_router.get("/api/admin/dynamic-pricing")
async def get_dp(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_dp_config
    return get_dp_config()


@admin_router.put("/api/admin/dynamic-pricing")
async def update_dp(request: Request, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import set_dp_config
    body = await request.json()
    set_dp_config(body)
    return {"ok": True}


@admin_router.post("/api/admin/dynamic-pricing/preview-message")
async def preview_dp_message(request: Request, x_admin_key: str = Header("")):
    """Live preview of the customer price-range message for a (possibly
    unsaved) dynamic-pricing config, so the admin can see the numbers update
    as they edit multipliers, before hitting save."""
    _check_auth(x_admin_key)
    from app.booking.operator_settings import build_dynamic_price_message
    try:
        body = await request.json()
    except Exception:
        body = None
    return build_dynamic_price_message(body or None)


@admin_router.get("/api/admin/dynamic-pricing/message")
async def get_dp_message(x_admin_key: str = Header("")):
    """Customer price-range message built from the currently saved config."""
    _check_auth(x_admin_key)
    from app.booking.operator_settings import build_dynamic_price_message
    return build_dynamic_price_message()


# ── T&C Signatures ────────────────────────────────────────────────────────────

@admin_router.get("/api/admin/reservas/{booking_ref}/firmas")
async def get_firmas(booking_ref: str, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.db import get_signatures_by_booking_ref, ensure_signatures_table
    try:
        ensure_signatures_table()
    except Exception:
        pass
    sigs = get_signatures_by_booking_ref(booking_ref)
    return {"booking_ref": booking_ref, "signatures": sigs, "count": len(sigs)}


@admin_router.post("/api/admin/reservas/{booking_ref}/firmas/summary-email")
async def send_firmas_summary(booking_ref: str, x_admin_key: str = Header("")):
    """Manually trigger the signature summary email for a booking."""
    _check_auth(x_admin_key)
    from app.booking.db import get_signatures_by_booking_ref
    from app.booking.signatures_router import _resolve_booking
    from app.booking.signatures_email import send_booking_signature_summary
    booking = _resolve_booking(booking_ref)
    if not booking:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    sigs = get_signatures_by_booking_ref(booking_ref)
    send_booking_signature_summary(booking_ref, booking, sigs)
    return {"ok": True, "sent_to": "hotboatnotification@gmail.com", "signatures": len(sigs)}


# ── Email workflows (Booknetic-style multi-trigger, Resend) ──────────────────

@admin_router.get("/api/admin/email-workflows")
async def get_email_workflows_endpoint(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_email_workflows, TRIGGER_META
    from app.config import get_settings
    s = get_settings()
    return {
        "workflows": get_email_workflows(),
        "trigger_meta": TRIGGER_META,
        "from_hint": (getattr(s, "resend_from_confirmations", "") or getattr(s, "email_from", "") or "").strip(),
        "bcc_configured": bool((getattr(s, "resend_bcc_booking", "") or "").strip()),
        "email_provider": (getattr(s, "email_provider", "") or "resend").strip().lower(),
        "has_resend_key": bool((getattr(s, "resend_api_key", "") or "").strip()),
        "has_ses_key": bool((getattr(s, "aws_access_key_id", "") or "").strip()
                             and (getattr(s, "aws_secret_access_key", "") or "").strip()),
    }


class EmailWorkflowBody(BaseModel):
    enabled: Optional[bool] = None
    subject: Optional[str] = None
    body_html: Optional[str] = None
    days_after: Optional[int] = None  # booking_followup


@admin_router.put("/api/admin/email-workflows/{trigger}")
async def put_email_workflow(trigger: str, body: EmailWorkflowBody,
                              x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import set_email_workflow, TRIGGER_META
    if trigger not in TRIGGER_META:
        raise HTTPException(status_code=404, detail=f"Trigger '{trigger}' no existe")
    data = {k: v for k, v in body.model_dump().items() if v is not None}
    set_email_workflow(trigger, data)
    from app.booking.operator_settings import get_email_workflow
    return {"ok": True, "trigger": trigger, "config": get_email_workflow(trigger)}


class EmailWorkflowTestBody(BaseModel):
    to: Optional[str] = None


@admin_router.get("/api/admin/email-workflows/{trigger}/default-html")
async def get_workflow_default_html(trigger: str, x_admin_key: str = Header("")):
    """Return the built-in HTML template rendered with sample booking data."""
    _check_auth(x_admin_key)
    from app.booking.operator_settings import TRIGGER_META
    if trigger not in TRIGGER_META:
        raise HTTPException(status_code=404, detail=f"Trigger '{trigger}' no existe")
    from app.booking.booking_email import get_default_html_for_trigger
    return {"trigger": trigger, "html": get_default_html_for_trigger(trigger)}


@admin_router.post("/api/admin/email-workflows/{trigger}/test")
async def post_email_workflow_test(trigger: str, body: EmailWorkflowTestBody,
                                    x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import TRIGGER_META
    if trigger not in TRIGGER_META:
        raise HTTPException(status_code=404, detail=f"Trigger '{trigger}' no existe")
    from app.config import get_settings
    from app.booking.booking_email import send_test_email_for_trigger
    to_addr = (body.to or "").strip() or (get_settings().business_email or "").strip()
    if not to_addr:
        raise HTTPException(status_code=400, detail="Indica un correo de prueba")
    result = send_test_email_for_trigger(trigger, to_addr)
    if not result.get("sent"):
        reason = result.get("reason") or "send failed"
        logger.error("Test email failed trigger=%s to=%s: %s", trigger, to_addr, reason)
        raise HTTPException(status_code=500, detail=reason)
    return {"ok": True, **result}


@admin_router.post("/api/admin/reservas/{rid}/send-confirmation")
async def send_confirmation_for_reserva(rid: int, x_admin_key: str = Header("")):
    """Send (or resend) the booking_confirmed email for any reservation, regardless of source."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT nombre_cliente, email, extras_json, ingreso_extras FROM {TABLE} WHERE id=%s",
                    (rid,),
                )
                row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Reserva {rid} no encontrada")
        nombre, email, raw_extras, ingreso_extras = row
        email = (email or "").strip()
        if not email:
            raise HTTPException(status_code=422, detail="La reserva no tiene email del cliente")
        from app.booking.booking_email import send_confirmation_admin_force
        result = await asyncio.to_thread(send_confirmation_admin_force, rid)
        return {
            "ok": True,
            "rid": rid,
            "email": email,
            "customer": nombre,
            "result": result,
            "_debug": {
                "extras_json_raw": raw_extras,
                "ingreso_extras": float(ingreso_extras or 0),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"send_confirmation {rid}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.get("/api/admin/reservas/{rid}/confirmation-preview")
async def preview_confirmation_for_reserva(rid: int, x_admin_key: str = Header("")):
    """Render the exact booking_confirmed email (subject + html) without
    sending it, so the admin can review it first — same idea as the receipt:
    see it, then press send. Reuses send_confirmation_admin_force's own
    rendering (real extras/flex/coupon/paid amounts from the DB) so the
    preview can never drift from what actually gets sent."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT nombre_cliente, email FROM {TABLE} WHERE id=%s", (rid,))
                row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Reserva {rid} no encontrada")
        nombre, email = row
        email = (email or "").strip()
        if not email:
            raise HTTPException(status_code=422, detail="La reserva no tiene email del cliente")
        from app.booking.booking_email import send_confirmation_admin_force
        result = await asyncio.to_thread(send_confirmation_admin_force, rid, dry_run=True)
        return {
            "ok": True,
            "rid": rid,
            "customer": nombre,
            "to": result.get("to") or email,
            "subject": result.get("subject") or "",
            "html": result.get("html") or "",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"preview_confirmation {rid}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/pre-booking-notif/test")
async def test_pre_booking_notif(x_admin_key: str = Header("")):
    """Send a test pre-booking notification using a fake booking (for visual preview)."""
    _check_auth(x_admin_key)
    from app.booking.signatures_email import send_pre_booking_notification
    fake_booking = {
        "booking_ref":   "HB-2026-TEST1",
        "customer_name": "Cliente de Prueba",
        "customer_phone": "+56 9 1234 5678",
        "customer_email": "cliente@ejemplo.com",
        "booking_date":  "2026-04-05",
        "booking_time":  "15:00:00",
        "num_people":    4,
        "total_price":   179990,
        "extras_total":  29990,
        "extras": [
            {"name": "Tabla de quesos", "price": 19990, "quantity": 1},
            {"name": "Botella de vino", "price": 9990,  "quantity": 1},
        ],
        "notes":         "Celebran cumpleaños. Llevan torta.",
        "status":        "confirmed",
        "source":        "hotboat_web",
        "customer_language": "es",
    }
    try:
        await asyncio.to_thread(send_pre_booking_notification, fake_booking, prev_bookings=2)
        return {"ok": True, "message": "Notificación de prueba enviada a hotboatnotification@gmail.com"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class ReciboSendBody(BaseModel):
    to: str
    subject: str
    html: str


@admin_router.post("/api/admin/recibo/send")
async def send_recibo_email(body: ReciboSendBody, x_admin_key: str = Header("")):
    """Send the receipt HTML to the client's email."""
    _check_auth(x_admin_key)
    to_addr = body.to.strip()
    if not to_addr or "@" not in to_addr:
        raise HTTPException(status_code=400, detail="Email del cliente no válido")

    from app.config import get_settings
    from app.email.send_email import send_email

    settings = get_settings()
    from_addr = (
        getattr(settings, "resend_from_confirmations", "")
        or getattr(settings, "email_from", "")
        or "noreply@reservas.hotboat.cl"
    ).strip()

    result = await asyncio.to_thread(
        send_email,
        to=to_addr,
        subject=body.subject,
        html=body.html,
        from_address=from_addr,
        trigger="recibo_manual",
    )
    if not result["sent"]:
        logger.error("send_recibo_email failed to=%s: %s", to_addr, result["reason"])
        raise HTTPException(status_code=500, detail=result["reason"])
    logger.info("Recibo enviado a %s — %s", to_addr, body.subject)
    return {"ok": True, "to": to_addr}


@admin_router.post("/api/admin/daily-summary/send")
async def send_daily_summary_now(x_admin_key: str = Header("")):
    """Manually trigger the daily morning summary email (same as the 08:00 job)."""
    _check_auth(x_admin_key)
    from app.booking.booking_email import send_daily_summary_email
    result = await asyncio.to_thread(send_daily_summary_email)
    if not result.get("sent"):
        raise HTTPException(status_code=500, detail=result.get("reason", "send failed"))
    return {"ok": True, **result}


@admin_router.get("/api/admin/financial/marketing-comparison/debug")
async def get_marketing_comparison_debug(x_admin_key: str = Header("")):
    """Read-only JSON dump of get_marketing_comparison() — útil para
    verificar un deploy sin tener que mandar un mail de prueba."""
    _check_auth(x_admin_key)
    from app.booking.marketing_comparison import get_marketing_comparison
    return await asyncio.to_thread(get_marketing_comparison)


@admin_router.post("/api/admin/daily-summary/morning-digest/send")
async def send_morning_digest_now(x_admin_key: str = Header("")):
    """Manually trigger the real consolidated morning digest email (same as
    the 08:00 job) — mainly for testing after a deploy."""
    _check_auth(x_admin_key)
    from app.booking.daily_digest_email import send_morning_digest_email
    result = await asyncio.to_thread(send_morning_digest_email)
    if not result.get("sent"):
        raise HTTPException(status_code=500, detail=result.get("reason", "send failed"))
    return {"ok": True, **result}


@admin_router.post("/api/admin/daily-summary/evening-digest/send")
async def send_evening_digest_now(x_admin_key: str = Header("")):
    """Manually trigger the real consolidated evening digest email (same as
    the 21:00 job) — mainly for testing after a deploy."""
    _check_auth(x_admin_key)
    from app.booking.daily_digest_email import send_evening_digest_email
    result = await asyncio.to_thread(send_evening_digest_email)
    if not result.get("sent"):
        raise HTTPException(status_code=500, detail=result.get("reason", "send failed"))
    return {"ok": True, **result}


@admin_router.post("/api/admin/financial/sales-comparison/test-email")
async def send_sales_comparison_test_email(x_admin_key: str = Header("")):
    """Manually send a standalone test email with the new 'Ventas
    acumuladas' (semana/mes/año vs. año anterior/budget/forecast) and
    'Marketing (Meta + Google)' sections, to preview them before wiring
    them into the real 08:00 morning digest."""
    _check_auth(x_admin_key)
    from app.config import get_settings
    from app.email.send_email import send_email
    from app.booking.daily_digest_email import (
        _build_sales_comparison_section, _build_marketing_comparison_section,
        _digest_wrapper, _recipients, _from_addr,
    )
    settings = get_settings()
    sections = [s for s in [
        await asyncio.to_thread(_build_sales_comparison_section),
        await asyncio.to_thread(_build_marketing_comparison_section),
    ] if s]
    if not sections:
        raise HTTPException(status_code=500, detail="No se pudo generar ninguna sección (ver logs del servidor)")
    html = _digest_wrapper(
        "🧪 TEST — Ventas y marketing",
        "Vista previa — todavía no se envía automáticamente en el resumen de la mañana",
        "".join(sections),
    )
    result = await asyncio.to_thread(
        send_email,
        to=_recipients(settings), subject="🧪 TEST — Ventas y marketing (preview)",
        html=html, from_address=_from_addr(settings), trigger="test_sales_comparison",
    )
    if not result.get("sent"):
        raise HTTPException(status_code=500, detail=result.get("reason", "send failed"))
    return {"ok": True, **result}


@admin_router.post("/api/admin/meta-daily-report/send")
async def send_meta_daily_report_now(report_date: str | None = None, x_admin_key: str = Header("")):
    """Manually trigger the daily Meta Ads report email (same as the 09:00
    job) — mainly for testing after a deploy. Optional report_date=YYYY-MM-DD
    (default: yesterday, same as the scheduled job)."""
    _check_auth(x_admin_key)
    from datetime import date as _date
    from app.meta.daily_report import send_daily_meta_report
    parsed_date = _date.fromisoformat(report_date) if report_date else None
    result = await asyncio.to_thread(send_daily_meta_report, parsed_date)
    if not result.get("sent"):
        raise HTTPException(status_code=500, detail=result.get("reason", "send failed"))
    return {"ok": True, **result}


@admin_router.post("/api/admin/email-workflows/booking_followup/run")
async def run_followup_sweep(x_admin_key: str = Header("")):
    """Manually trigger the follow-up email sweep (same as the daily job)."""
    _check_auth(x_admin_key)
    import asyncio
    from app.booking.booking_email import run_followup_email_sweep
    result = await asyncio.to_thread(run_followup_email_sweep)
    return {"ok": True, **result}


# ── Legacy email-booking shim (backwards compat) ─────────────────────────────

@admin_router.get("/api/admin/email-booking")
async def get_email_booking_legacy(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_email_booking_config
    from app.config import get_settings
    s = get_settings()
    return {
        "config": get_email_booking_config(),
        "from_hint": (getattr(s, "resend_from_confirmations", "") or getattr(s, "email_from", "") or "").strip(),
        "bcc_configured": bool((getattr(s, "resend_bcc_booking", "") or "").strip()),
        "email_provider": (getattr(s, "email_provider", "") or "resend").strip().lower(),
        "has_resend_key": bool((getattr(s, "resend_api_key", "") or "").strip()),
        "has_ses_key": bool((getattr(s, "aws_access_key_id", "") or "").strip()
                             and (getattr(s, "aws_secret_access_key", "") or "").strip()),
    }


# ── Extras catalog (stock_products, where slug IS NOT NULL, is now the
#    single source of truth — extras_visibility was merged into it) ───────────

import unicodedata as _unicodedata

def _slugify_extra(s: str) -> str:
    s = _unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")

def _parse_clp(s) -> int:
    if not s:
        return 0
    return int(re.sub(r"[^0-9]", "", str(s)) or 0)


@admin_router.get("/api/admin/precios-extras")
async def get_precios_extras(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, slug, name, show_in_booking,
                           COALESCE(sort_order, 999) AS sort_order,
                           COALESCE(description, '') AS description,
                           COALESCE(precio_venta, 0) AS price,
                           COALESCE(cost_per_unit, 0) AS cost,
                           COALESCE(icon, '')        AS icon,
                           COALESCE(name_en, '')       AS name_en,
                           COALESCE(name_pt, '')       AS name_pt,
                           COALESCE(description_en, '') AS description_en,
                           COALESCE(description_pt, '') AS description_pt,
                           current_stock
                    FROM stock_products
                    WHERE slug IS NOT NULL AND COALESCE(user_hidden, FALSE) = FALSE
                    ORDER BY sort_order, slug
                """)
                extras = []
                for (pid, slug, name, show_in_booking, sort_order,
                     description, price, cost, icon,
                     name_en, name_pt, description_en, description_pt,
                     current_stock) in cur.fetchall():
                    display_name = name or slug
                    extras.append({
                        "id": slug,
                        "key": slug,
                        "name": display_name,
                        "price": int(price),
                        "cost": int(cost),
                        "icon": icon,
                        "description": description,
                        "name_en": name_en or "",
                        "name_pt": name_pt or "",
                        "description_en": description_en or "",
                        "description_pt": description_pt or "",
                        "show_in_booking": bool(show_in_booking),
                        "sort_order": int(sort_order),
                        # Non-null only when this extra has real inventory
                        # tracking on — drives the 📦 link/unlink toggle and
                        # stock badge in the admin UI (same contract as before).
                        "stock_product_id": pid if current_stock is not None else None,
                    })
        return {"extras": extras}
    except Exception as e:
        logger.error(f"Error fetching extras: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.put("/api/admin/precios-extras/{extra_id:path}")
async def update_precio_extra(extra_id: str, x_admin_key: str = Header(""), request: Request = None):
    """extra_id is the extra's slug. stock_products.id is now the immutable PK,
    so renaming just updates the slug column on the same row — no more PK-rename
    dance. If the extra was deleted from under us (or the name changed enough to
    need a new slug that collides), we upsert by matching either the old slug or
    the freshly computed one."""
    _check_auth(x_admin_key)
    try:
        body = await request.json()
        name = body.get("name", "").strip()
        price = int(body.get("price") or 0)
        cost = int(body.get("cost") or 0)
        icon = body.get("icon", "").strip()
        description = body.get("description", "").strip()
        name_en = body.get("name_en", "").strip()
        name_pt = body.get("name_pt", "").strip()
        description_en = body.get("description_en", "").strip()
        description_pt = body.get("description_pt", "").strip()
        show_in_booking = bool(body.get("show_in_booking", True))
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        new_slug = _slugify_extra(name)
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE stock_products
                    SET slug = %s, name = %s,
                        show_in_booking = %s, description = %s,
                        precio_venta = %s, cost_per_unit = COALESCE(NULLIF(cost_per_unit, 0), %s),
                        icon = %s,
                        name_en = %s, name_pt = %s,
                        description_en = %s, description_pt = %s,
                        updated_at = NOW()
                    WHERE slug = %s
                """, (new_slug, name, show_in_booking,
                      description or None, price or None, cost or 0, icon or None,
                      name_en or None, name_pt or None,
                      description_en or None, description_pt or None,
                      extra_id))
                if cur.rowcount == 0:
                    # No row under the old slug (e.g. stale client state) — create a
                    # fresh service-type extra (no physical inventory) under the new slug.
                    cur.execute("""
                        INSERT INTO stock_products
                            (name, category, unit, current_stock, min_stock, cost_per_unit,
                             notes, is_active, consumption_qty, slug, show_in_booking,
                             sort_order, description, precio_venta, icon,
                             name_en, name_pt, description_en, description_pt)
                        VALUES (%s, 'Extras (sin stock)', 'unidad', NULL, 0, %s,
                                '', TRUE, 1, %s, %s, 999, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (slug) DO UPDATE
                            SET name = EXCLUDED.name,
                                show_in_booking = EXCLUDED.show_in_booking,
                                description = EXCLUDED.description,
                                precio_venta = EXCLUDED.precio_venta,
                                cost_per_unit = COALESCE(NULLIF(stock_products.cost_per_unit, 0), EXCLUDED.cost_per_unit),
                                icon = EXCLUDED.icon,
                                name_en = EXCLUDED.name_en,
                                name_pt = EXCLUDED.name_pt,
                                description_en = EXCLUDED.description_en,
                                description_pt = EXCLUDED.description_pt,
                                updated_at = NOW()
                    """, (name, cost or 0, new_slug, show_in_booking,
                          description or None, price or None, icon or None,
                          name_en or None, name_pt or None,
                          description_en or None, description_pt or None))
                conn.commit()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating extra {extra_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/precios-extras")
async def create_precio_extra(x_admin_key: str = Header(""), request: Request = None):
    """Creates a brand-new extra with no physical inventory (current_stock=NULL,
    i.e. unlimited availability) — use the stock link toggle afterwards to turn
    on real inventory tracking for it."""
    _check_auth(x_admin_key)
    try:
        body = await request.json()
        name = body.get("name", "").strip()
        price = int(body.get("price") or 0)
        cost = int(body.get("cost") or 0)
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        description = body.get("description", "").strip()
        name_en = body.get("name_en", "").strip()
        name_pt = body.get("name_pt", "").strip()
        description_en = body.get("description_en", "").strip()
        description_pt = body.get("description_pt", "").strip()
        show_in_booking = bool(body.get("show_in_booking", True))
        slug = _slugify_extra(name)
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO stock_products
                        (name, category, unit, current_stock, min_stock, cost_per_unit,
                         notes, is_active, consumption_qty, slug, show_in_booking,
                         sort_order, description, precio_venta, icon,
                         name_en, name_pt, description_en, description_pt)
                    VALUES (%s, 'Extras (sin stock)', 'unidad', NULL, 0, %s,
                            '', TRUE, 1, %s, %s, 999, %s, %s, '', %s, %s, %s, %s)
                    ON CONFLICT (slug) DO UPDATE
                        SET name = EXCLUDED.name,
                            show_in_booking = EXCLUDED.show_in_booking,
                            description = EXCLUDED.description,
                            precio_venta = EXCLUDED.precio_venta,
                            cost_per_unit = COALESCE(NULLIF(stock_products.cost_per_unit, 0), EXCLUDED.cost_per_unit),
                            name_en = EXCLUDED.name_en,
                            name_pt = EXCLUDED.name_pt,
                            description_en = EXCLUDED.description_en,
                            description_pt = EXCLUDED.description_pt,
                            updated_at = NOW()
                """, (name, cost or 0, slug, show_in_booking,
                      description or None, price or None,
                      name_en or None, name_pt or None,
                      description_en or None, description_pt or None))
                conn.commit()
        return {"ok": True, "id": slug, "key": slug}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating extra: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/precios-extras/purge-hidden")
async def purge_hidden_extras(x_admin_key: str = Header("")):
    """Permanently delete all soft-deleted (user_hidden=TRUE) extras that were hidden via old delete logic."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM stock_products WHERE slug IS NOT NULL AND COALESCE(user_hidden, FALSE) = TRUE"
                )
                deleted = cur.rowcount
                conn.commit()
        return {"ok": True, "deleted": deleted}
    except Exception as e:
        logger.error(f"Error purging hidden extras: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/precios-extras/reorder")
async def reorder_extras(x_admin_key: str = Header(""), request: Request = None):
    """Save new sort order. Body: [{slug, sort_order}, ...]"""
    _check_auth(x_admin_key)
    try:
        items = await request.json()
        with get_connection() as conn:
            with conn.cursor() as cur:
                for item in items:
                    slug = item.get("slug") or item.get("name_lower")
                    cur.execute(
                        "UPDATE stock_products SET sort_order = %s, updated_at = NOW() WHERE slug = %s",
                        (item["sort_order"], slug),
                    )
                conn.commit()
        return {"ok": True}
    except Exception as e:
        logger.error(f"Error reordering extras: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.delete("/api/admin/precios-extras/{extra_id:path}")
async def delete_precio_extra(extra_id: str, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                # Soft-delete so seeded items (tabla ingredients) don't come back on restart.
                # ON CONFLICT DO NOTHING in the seed skips rows that already exist — including
                # hidden ones — so user_hidden=TRUE acts as a permanent "don't re-seed" flag.
                # is_active=FALSE stops it from triggering low-stock alerts once removed.
                cur.execute(
                    """UPDATE stock_products
                       SET user_hidden = TRUE, is_active = FALSE, updated_at = NOW()
                       WHERE slug = %s""",
                    (extra_id,),
                )
                conn.commit()
        return {"ok": True}
    except Exception as e:
        logger.error(f"Error deleting extra {extra_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/precios-extras/{extra_id}/link-stock")
async def link_extra_to_stock(extra_id: str, x_admin_key: str = Header("")):
    """Turn on real inventory tracking for this extra: current_stock goes from
    NULL (unlimited/untracked) to 0 on its own stock_products row — the admin
    then sets the real count from the Stock page. Idempotent: if already
    tracked, returns created=False without changing anything."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, current_stock FROM stock_products WHERE slug=%s",
                    (extra_id,),
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Extra no encontrado")
                spid, current_stock = row

                if current_stock is not None:
                    return {"ok": True, "stock_product_id": spid, "created": False}

                cur.execute(
                    "UPDATE stock_products SET current_stock=0, updated_at=NOW() WHERE id=%s",
                    (spid,),
                )
                conn.commit()
        return {"ok": True, "stock_product_id": spid, "created": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error linking extra {extra_id} to stock: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/precios-extras/{extra_id}/unlink-stock")
async def unlink_extra_from_stock(extra_id: str, x_admin_key: str = Header("")):
    """Turn off inventory tracking: current_stock goes back to NULL (unlimited).
    Movement history is kept untouched."""
    _check_auth(x_admin_key)
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE stock_products SET current_stock=NULL, updated_at=NOW() WHERE slug=%s",
                    (extra_id,),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Extra no encontrado")
                conn.commit()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unlinking extra {extra_id} from stock: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/precios-extras/{extra_id:path}/auto-translate")
async def auto_translate_precio_extra(extra_id: str, x_admin_key: str = Header("")):
    """Fill name_en, name_pt, description_en, description_pt from Spanish name + description (Groq)."""
    _check_auth(x_admin_key)
    try:
        from app.booking.extras_translate import translate_extra_fields

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COALESCE(name, slug), COALESCE(description, '') "
                    "FROM stock_products WHERE slug = %s",
                    (extra_id,),
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Extra not found")
                name_es, desc_es = row[0], row[1]

        out = translate_extra_fields(str(name_es), str(desc_es or ""))

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE stock_products SET
                        name_en = %s, name_pt = %s,
                        description_en = %s, description_pt = %s,
                        updated_at = NOW()
                    WHERE slug = %s
                    """,
                    (
                        out["name_en"],
                        out["name_pt"],
                        out["description_en"] or None,
                        out["description_pt"] or None,
                        extra_id,
                    ),
                )
                conn.commit()
        return {"ok": True, **out}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except Exception as e:
        logger.error(f"auto_translate_precio_extra {extra_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


class CatalogI18nTranslateBody(BaseModel):
    name_es: str
    description_es: str = ""
    group_es: str = ""


@admin_router.post("/api/admin/auto-translate-catalog-i18n")
async def auto_translate_catalog_i18n(
    body: CatalogI18nTranslateBody, x_admin_key: str = Header("")
):
    """Suggest EN / PT strings for catalog modals from Spanish fields (Groq). Does not persist."""
    _check_auth(x_admin_key)
    try:
        from app.booking.extras_translate import translate_catalog_i18n_fields

        out = translate_catalog_i18n_fields(
            body.name_es,
            body.description_es,
            group_es=body.group_es or "",
        )
        return {"ok": True, **out}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except Exception as e:
        logger.error("auto_translate_catalog_i18n: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


# ── WooCommerce: send payment link ────────────────────────────────────────────

@admin_router.post("/api/admin/reservas/{rid}/send-payment-link")
async def send_payment_link(rid: int, x_admin_key: str = Header("")):
    """Create a WooCommerce order and send the payment link via WhatsApp."""
    _check_auth(x_admin_key)
    try:
        from app.payment.woocommerce import create_order
        from app.whatsapp.client import whatsapp_client
        from psycopg.types.json import Jsonb as PgJson

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT nombre_cliente, telefono, email, ingreso_reserva, "
                    f"ingreso_extras, ingreso_total, fecha, num_personas, "
                    f"COALESCE(pagos, '[]'::jsonb) FROM {TABLE} WHERE id=%s",
                    (rid,)
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Reserva no encontrada")
                nombre, telefono, email, ing_res, ing_ext, ing_total, fecha, num_p, pagos_raw = row

        if not telefono:
            raise HTTPException(status_code=400, detail="La reserva no tiene teléfono")

        # Charge only the remaining balance (pago faltante), not the full total
        ya_pagado = sum(float(p.get("amount", 0)) for p in (pagos_raw or []))
        ing_total_f = float(ing_total or 0)
        pago_faltante = max(0, ing_total_f - ya_pagado)

        # If nothing is owed, error out
        if pago_faltante <= 0:
            raise HTTPException(status_code=400, detail="La reserva ya está pagada en su totalidad")

        order = await create_order(
            reservation_id=rid,
            nombre=nombre or "Cliente",
            telefono=telefono,
            email=email,
            monto_reserva=pago_faltante,
            monto_extras=0,
            fecha=str(fecha) if fecha else None,
            num_personas=num_p,
        )

        # Build WhatsApp message
        first_name = (nombre or "").strip().split()[0]
        fecha_str  = str(fecha) if fecha else "tu reserva"
        monto_str  = f"${int(pago_faltante):,}".replace(",", ".")
        msg = (
            f"Hola {first_name}! 🚤\n"
            f"Te recordamos tu reserva HotBoat para el {fecha_str}.\n\n"
            f"💳 Pago pendiente: *{monto_str} CLP*\n"
            f"{order['payment_url']}\n\n"
            f"Cualquier duda estamos disponibles. ¡Nos vemos! 🙌"
        )

        phone_clean = telefono.replace("+", "").replace(" ", "")
        await whatsapp_client.send_text_message(to=phone_clean, message=msg)

        # Save the order_id in the reservation for tracking
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {TABLE} SET payment_id=%s, payment_status='pending', updated_at=NOW() WHERE id=%s",
                    (str(order["order_id"]), rid)
                )
                conn.commit()

        logger.info(f"Payment link sent for reservation {rid} → WC order {order['order_id']}")
        return {
            "ok": True,
            "order_id":    order["order_id"],
            "payment_url": order["payment_url"],
            "message_sent_to": telefono,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending payment link for {rid}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@admin_router.post("/api/admin/reservas/{rid}/send-reservation-template")
async def send_reservation_template_route(rid: int, x_admin_key: str = Header("")):
    """Envía la plantilla de WhatsApp 'contactar_cliente_por_reserva' para esta
    reserva puntual (botón 🦜 Popeye del resumen). A diferencia del fallback
    de /api/send-message (que busca la reserva por teléfono), aquí usamos
    directamente los datos de la reserva que el admin tiene abierta."""
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT source_id, nombre_cliente, telefono, fecha, hora "
                f"FROM {TABLE} WHERE id=%s",
                (rid,),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    source_id, nombre, telefono, fecha, hora = row
    booking_ref = (source_id or "").strip() or f"AA-{rid}"
    phone_clean = (telefono or "").replace("+", "").replace(" ", "").replace("-", "")
    if not phone_clean:
        raise HTTPException(status_code=400, detail="Esta reserva no tiene teléfono registrado")

    first_name = (nombre or "").strip().split()[0] if (nombre or "").strip() else ""
    hora_str = str(hora)[:5] if hora else ""
    greeting = (
        f"Hola {first_name}! Cómo estas? Tomás de HotBoat por Aquí😊. "
        f"Hoy tienes reserva a las {hora_str}. Cualquier duda aquí estamos para ayudar, nos vemos!"
    )

    from app.whatsapp.reservation_template import send_free_text_or_template
    try:
        # Intenta primero texto libre (gratis si el cliente escribió en 24h);
        # solo si Meta lo rechaza por la ventana, cae a la plantilla (con costo).
        result = await send_free_text_or_template(
            phone_clean, greeting,
            booking_ref=booking_ref,
            customer_name=(nombre or "").strip(),
            booking_date=str(fecha) if fecha else "",
            booking_time=hora_str,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logger.error(f"send_reservation_template_route failed for rid={rid}: {e}")
        raise HTTPException(status_code=502, detail=f"WhatsApp/Meta rechazó el envío: {e}")

    via = result.get("via", "text")
    message_id = result.get('messages', [{}])[0].get('id', '')
    try:
        from app.db.queries import save_conversation
        if via == "text":
            logged_text = greeting
        else:
            # No tenemos el texto fijo aprobado de la plantilla (eso vive en
            # Meta, no en nuestra DB) — mostramos los datos reales que sí se
            # le enviaron, para que el resumen sea fiel a lo que el cliente
            # recibió aunque no reproduzca la redacción exacta.
            from app.whatsapp.reservation_template import _fmt_fecha
            logged_text = (
                "📋 Plantilla 'contactar_cliente_por_reserva' enviada — "
                f"Nombre: {(nombre or '').strip() or 'cliente'} · Servicio: HotBoat · "
                f"Fecha: {_fmt_fecha(str(fecha)) if fecha else ''} · Hora: {hora_str} · "
                f"Botón: Ver mi reserva → /mireserva/{booking_ref}"
            )
        await save_conversation(
            phone_number=phone_clean,
            customer_name=nombre or phone_clean,
            message_text='',
            response_text=logged_text,
            message_type='text', message_id=message_id or None, direction='outgoing')
    except Exception as e:
        logger.warning(f"Could not log popeye send in DB: {e}")

    return {"ok": True, "sent_to": phone_clean, "booking_ref": booking_ref, "message_id": message_id, "via": via}


@admin_router.post("/api/admin/reservas/{rid}/send-followup-email")
async def send_followup_email_manual(rid: int, x_admin_key: str = Header("")):
    """Send TripAdvisor / satisfaction follow-up email to the customer (manual trigger)."""
    _check_auth(x_admin_key)
    try:
        from app.booking.booking_email import send_manual_followup_email

        result = await asyncio.to_thread(send_manual_followup_email, rid)
        if result.get("sent"):
            return {"ok": True, "sent": True, "reason": result.get("reason", "ok")}
        reason = str(result.get("reason") or "unknown")
        if reason == "not_found":
            raise HTTPException(status_code=404, detail="Reserva no encontrada")
        if reason == "no_customer_email":
            raise HTTPException(status_code=400, detail="La reserva no tiene email del cliente")
        if reason == "email_disabled" or "not configured" in reason:
            raise HTTPException(status_code=503, detail=f"Envío de mail no configurado: {reason}")
        raise HTTPException(status_code=400, detail=reason[:500])
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending follow-up email for {rid}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── WooCommerce: receive payment webhook ──────────────────────────────────────

@admin_router.post("/api/woo-webhook")
async def woo_webhook(request: Request):
    """
    Receives WooCommerce order.updated / order.completed webhooks.
    Marks the reservation as paid when the order status becomes 'processing' or 'completed'.
    """
    body = await request.body()

    sig = request.headers.get("x-wc-webhook-signature", "")
    from app.payment.woocommerce import verify_webhook_signature
    _wh_entry: dict = {
        "ts": datetime.now(CHILE_TZ).isoformat(timespec="seconds"),
        "bytes": len(body),
        "sig_present": bool(sig),
        "result": "unknown",
        "detail": "",
    }
    if not verify_webhook_signature(body, sig):
        _wh_entry["result"] = "rejected_signature"
        _webhook_log.appendleft(_wh_entry)
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    logger.info(f"WC webhook body ({len(body)} bytes): {body[:200]!r}")

    # Accept empty / non-JSON bodies (WooCommerce ping on webhook save)
    if not body or not body.strip():
        _wh_entry["result"] = "ping"
        _webhook_log.appendleft(_wh_entry)
        return {"ok": True, "ignored": True, "reason": "ping"}

    try:
        import json
        from psycopg.types.json import Jsonb as PgJson
        try:
            data = json.loads(body)
        except json.JSONDecodeError as je:
            logger.warning(f"WC webhook non-JSON body (ignored): {je} | body: {body[:300]!r}")
            _wh_entry["result"] = "non_json"
            _webhook_log.appendleft(_wh_entry)
            return {"ok": True, "ignored": True, "reason": "non_json"}

        status = data.get("status", "")
        wc_id  = data.get("id")
        total  = float(data.get("total", 0) or 0)
        _wh_entry["wc_order_id"] = wc_id
        _wh_entry["wc_status"]   = status
        _wh_entry["total"]       = total

        if status not in ("processing", "completed"):
            _wh_entry["result"] = f"ignored_status:{status}"
            _webhook_log.appendleft(_wh_entry)
            return {"ok": True, "ignored": True, "status": status}

        # Extract HotBoat metadata from the order
        meta_map = {m["key"]: m["value"] for m in data.get("meta_data", [])}
        booking_ref_wc = meta_map.get("hotboat_booking_ref", "")

        # Parse WooCommerce date_paid; accept only plausible ISO dates (>=2024).
        # Otherwise fall back to the reservation's created_at (see below).
        raw_date_paid = (data.get("date_paid") or "")[:10] or ""
        paid_date_wc = raw_date_paid if raw_date_paid >= "2024-01-01" else ""

        def _add_pago(pagos: list, amount: float, method: str, fallback_date: str = "") -> list:
            """Add a payment entry if not already present for this WC order.
            If the WooCommerce date_paid is missing/invalid, use fallback_date
            (typically the reservation's created_at)."""
            already = any(p.get("wc_order_id") == wc_id for p in pagos)
            if not already:
                pagos.append({
                    "amount":      amount,
                    "method":      method,
                    "wc_order_id": wc_id,
                    "date":        paid_date_wc or fallback_date,
                    "status":      status,
                })
            return pagos

        # ── 1. Update all_appointments (admin-created reservations) ──────────
        res_id = None
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT id, nombre_cliente, COALESCE(pagos,'[]'::jsonb), created_at::date::text FROM {TABLE} WHERE payment_id=%s",
                    (str(wc_id),)
                )
                row = cur.fetchone()
                if row:
                    res_id, nombre, pagos_raw, created_at_str = row
                    pagos = _add_pago(list(pagos_raw) if pagos_raw else [], total, "transbank", created_at_str or "")
                    cur.execute(
                        f"UPDATE {TABLE} SET pagos=%s, payment_status=%s, updated_at=NOW() WHERE id=%s",
                        (PgJson(pagos), status, res_id)
                    )
                    conn.commit()

        # ── 2. Confirm web booking (all_appointments; legacy hotboat-only rows still supported)
        if booking_ref_wc:
            try:
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            f"SELECT id, COALESCE(pagos,'[]'::jsonb), created_at::date::text FROM {TABLE} "
                            f"WHERE source='hotboat_web' AND TRIM(source_id)=TRIM(%s)",
                            (booking_ref_wc,),
                        )
                        all_row = cur.fetchone()
                        if all_row:
                            all_id, pagos_raw2, created_at_str2 = all_row
                            pagos2 = _add_pago(
                                list(pagos_raw2) if pagos_raw2 else [],
                                total,
                                "transbank",
                                created_at_str2 or "",
                            )
                            cur.execute(
                                f"UPDATE {TABLE} SET status='confirmed', payment_order_id=%s, payment_status=%s, "
                                f"paid_at=NOW(), pagos=%s, updated_at=NOW() WHERE id=%s",
                                (str(wc_id), status, PgJson(pagos2), all_id),
                            )
                            conn.commit()
                            logger.info("WC webhook: all_appointments %s confirmed", booking_ref_wc)
                            try:
                                from app.booking.booking_email import (
                                    try_send_booking_confirmation_after_payment,
                                )

                                em = try_send_booking_confirmation_after_payment(booking_ref_wc)
                                logger.info("WC webhook: confirmation email %s", em)
                            except Exception as em_err:
                                logger.warning("WC webhook: confirmation email error: %s", em_err)
                        else:
                            logger.warning(
                                "WC webhook: no all_appointments row found for %s", booking_ref_wc
                            )
            except Exception as he:
                logger.error(f"WC webhook: error confirming web booking {booking_ref_wc}: {he}")

        # ── 3. Update accommodation_bookings ─────────────────────────────────
        aloj_ref_wc = meta_map.get("accommodation_booking_ref", "") or (
            booking_ref_wc if booking_ref_wc.startswith("HA-") else ""
        )
        if aloj_ref_wc:
            try:
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE accommodation_bookings"
                            " SET status='confirmed', payment_order_id=%s, payment_status=%s,"
                            "     paid_at=NOW(), updated_at=NOW()"
                            " WHERE booking_ref=%s"
                            " RETURNING hotboat_ref, customer_name, customer_phone, customer_email,"
                            "           accommodation_name, check_in, check_out,"
                            "           total_price, deposit_amount",
                            (str(wc_id), status, aloj_ref_wc)
                        )
                        ab_row = cur.fetchone()
                        conn.commit()
                        if ab_row:
                            logger.info("WC webhook: accommodation_bookings %s confirmed", aloj_ref_wc)
                            (combined_hb_ref, ab_cname, ab_cphone, ab_cemail,
                             ab_aloj_name, ab_checkin, ab_checkout,
                             ab_total, ab_deposit) = ab_row
                            try:
                                cur.execute(
                                    "UPDATE extras_bookings SET status=%s, total_price=%s, deposit_paid=%s "
                                    "WHERE booking_ref=%s AND item_type=%s",
                                    (
                                        "confirmado",
                                        int(ab_total or 0),
                                        int(ab_deposit or 0),
                                        aloj_ref_wc,
                                        "alojamiento",
                                    ),
                                )
                                conn.commit()
                            except Exception as ee:
                                logger.warning(
                                    "WC webhook: extras_bookings mirror update failed for %s: %s",
                                    aloj_ref_wc,
                                    ee,
                                )
                            # If combined with HotBoat, confirm that booking too
                            if combined_hb_ref:
                                cur.execute(
                                    f"UPDATE {TABLE}"
                                    " SET status='confirmed', payment_order_id=%s, payment_status=%s,"
                                    "     paid_at=NOW(), updated_at=NOW()"
                                    " WHERE source='hotboat_web' AND TRIM(source_id)=TRIM(%s)",
                                    (str(wc_id), status, combined_hb_ref),
                                )
                                conn.commit()
                                logger.info("WC webhook: combined HotBoat booking %s confirmed", combined_hb_ref)
                            nights_ab = (ab_checkout - ab_checkin).days if ab_checkin and ab_checkout else 0
                            # WhatsApp notification to admin
                            try:
                                from app.booking.router import _notify_aloj_booking
                                await _notify_aloj_booking(
                                    aloj_ref=aloj_ref_wc,
                                    accommodation_name=ab_aloj_name or "",
                                    customer_name=ab_cname or "",
                                    customer_phone=ab_cphone or "",
                                    check_in=ab_checkin.strftime("%d/%m/%Y") if ab_checkin else "",
                                    check_out=ab_checkout.strftime("%d/%m/%Y") if ab_checkout else "",
                                    nights=nights_ab,
                                    total=float(ab_total or 0),
                                    deposit=float(ab_deposit or 0),
                                    hotboat_ref=combined_hb_ref,
                                    confirmed=True,
                                )
                            except Exception as _wn:
                                logger.warning("WC webhook: aloj WhatsApp notify error: %s", _wn)
                            # Email notification to admin
                            try:
                                import threading
                                from app.booking.router import _email_aloj_booking
                                threading.Thread(
                                    target=_email_aloj_booking,
                                    kwargs=dict(
                                        aloj_ref=aloj_ref_wc,
                                        accommodation_name=ab_aloj_name or "",
                                        customer_name=ab_cname or "",
                                        customer_phone=ab_cphone or "",
                                        customer_email=ab_cemail or "",
                                        check_in=ab_checkin.strftime("%d/%m/%Y") if ab_checkin else "",
                                        check_out=ab_checkout.strftime("%d/%m/%Y") if ab_checkout else "",
                                        nights=nights_ab,
                                        total=float(ab_total or 0),
                                        deposit=float(ab_deposit or 0),
                                        hotboat_ref=combined_hb_ref,
                                        confirmed=True,
                                    ),
                                    daemon=True,
                                ).start()
                            except Exception as _en:
                                logger.warning("WC webhook: aloj email notify error: %s", _en)
            except Exception as ae:
                logger.error("WC webhook: error updating accommodation_bookings %s: %s", aloj_ref_wc, ae)

        # ── 3b. Update experience/pack extras_bookings ─────────────────────
        exp_ref_wc = meta_map.get("experience_booking_ref", "") or ""
        pack_ref_wc = meta_map.get("pack_booking_ref", "") or ""
        if exp_ref_wc or pack_ref_wc:
            try:
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        if exp_ref_wc:
                            cur.execute(
                                "SELECT total_price, deposit_paid FROM extras_bookings "
                                "WHERE booking_ref=%s AND item_type=%s LIMIT 1",
                                (exp_ref_wc, "experience"),
                            )
                            row = cur.fetchone()
                            if row:
                                total_price, deposit_paid = row
                                cur.execute(
                                    "UPDATE extras_bookings SET status=%s, total_price=%s, deposit_paid=%s "
                                    "WHERE booking_ref=%s AND item_type=%s",
                                    (
                                        "confirmado",
                                        int(total_price or 0),
                                        int(deposit_paid or 0),
                                        exp_ref_wc,
                                        "experience",
                                    ),
                                )

                        if pack_ref_wc:
                            cur.execute(
                                "SELECT total_price, deposit_paid FROM extras_bookings "
                                "WHERE booking_ref=%s AND item_type=%s LIMIT 1",
                                (pack_ref_wc, "pack"),
                            )
                            row = cur.fetchone()
                            if row:
                                total_price, deposit_paid = row
                                cur.execute(
                                    "UPDATE extras_bookings SET status=%s, total_price=%s, deposit_paid=%s "
                                    "WHERE booking_ref=%s AND item_type=%s",
                                    (
                                        "confirmado",
                                        int(total_price or 0),
                                        int(deposit_paid or 0),
                                        pack_ref_wc,
                                        "pack",
                                    ),
                                )

                        conn.commit()
            except Exception as ep:
                logger.error("WC webhook: error updating exp/pack extras_bookings: %s", ep)

        logger.info(f"WC webhook: order {wc_id} processed → status={status}, amount={total}")
        _wh_entry["result"]      = "confirmed"
        _wh_entry["res_id"]      = res_id
        _wh_entry["booking_ref"] = booking_ref_wc
        _webhook_log.appendleft(_wh_entry)
        return {"ok": True, "reservation_id": res_id, "booking_ref": booking_ref_wc, "status": status}

    except Exception as e:
        logger.error(f"WC webhook error: {e}")
        _wh_entry["result"] = f"error:{str(e)[:120]}"
        _webhook_log.appendleft(_wh_entry)
        raise HTTPException(status_code=500, detail=str(e))


# ── Payment diagnostics & test payment ────────────────────────────────────────

@admin_router.get("/api/admin/payment-diagnostics")
async def payment_diagnostics(x_admin_key: str = Header("")):
    """Returns current Transbank Webpay Plus config and recent /api/transbank/return
    events. Replaces the old WooCommerce-webhook diagnostics, which stopped
    reflecting reality once checkout moved off WooCommerce (43c14af)."""
    _check_auth(x_admin_key)
    from app.booking.router import get_recent_transbank_events

    environment = os.getenv("TRANSBANK_ENVIRONMENT", "test")
    is_production = environment == "production"
    base = os.getenv("PUBLIC_BASE_URL", os.getenv("APP_URL", "https://whatsapp.hotboat.cl"))

    return {
        "environment":       environment,
        "is_production":     is_production,
        "commerce_code_set": bool(os.getenv("TRANSBANK_COMMERCE_CODE")) if is_production else True,
        "api_key_set":       bool(os.getenv("TRANSBANK_API_KEY")) if is_production else True,
        "return_url":        f"{base}/api/transbank/return",
        "recent_webhook_events": get_recent_transbank_events(),
    }


@admin_router.post("/api/admin/test-payment")
async def create_test_payment(x_admin_key: str = Header("")):
    """
    Starts a real $1.000 CLP Webpay Plus transaction through the same code
    path a live booking uses (app.booking.router.create_test_transbank_payment).
    Open payment_url, complete it with Transbank, then check
    GET /api/admin/payment-diagnostics for the return event.
    """
    _check_auth(x_admin_key)
    from app.booking.router import create_test_transbank_payment

    result = await create_test_transbank_payment()
    if not result.get("payment_url"):
        raise HTTPException(status_code=502, detail="Transbank no respondió al crear la transacción de prueba.")

    return {
        "ok":           True,
        "test_ref":     result["test_ref"],
        "payment_url":  result["payment_url"],
        "amount_clp":   1000,
        "instructions": (
            "1. Abre payment_url y completa el pago con Transbank (usa una tarjeta real si el ambiente es "
            "'production', o las tarjetas de prueba de Transbank si es 'test'). "
            "2. Pulsa 'Verificar configuración' arriba: el evento más reciente debe mostrar result='approved'."
        ),
    }


@admin_router.get("/api/admin/webhook-events")
async def get_webhook_events(x_admin_key: str = Header("")):
    """Returns the last 50 Transbank return events (approved/rejected/cancelled/error)."""
    _check_auth(x_admin_key)
    from app.booking.router import get_recent_transbank_events
    events = get_recent_transbank_events()
    return {"events": events, "total": len(events)}


# ═══════════════════════════════════════════════════════════════════════════════
# EXPERIENCES (Otras Experiencias)
# ═══════════════════════════════════════════════════════════════════════════════

MEDIA_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "media")


def _exp_row(r, cols):
    row = dict(zip(cols, r))
    return row


def _ensure_experiences_admin_columns(cur) -> None:
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS name_en TEXT")
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS name_pt TEXT")
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS description_en TEXT")
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS description_pt TEXT")
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS admin_whatsapp TEXT")
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS extra_images JSONB DEFAULT '[]'::jsonb")
    # precio_proveedor: what the customer now pays the provider directly on
    # site (2026-11 commission-model change) — price_per_person is HotBoat's
    # 20% cut only; cost_per_person is retired (always 0) since HotBoat no
    # longer collects/forwards the other 80%.
    cur.execute("ALTER TABLE experiences ADD COLUMN IF NOT EXISTS precio_proveedor INTEGER DEFAULT 0")


def _ensure_packs_admin_columns(cur) -> None:
    cur.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS name_en TEXT")
    cur.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS name_pt TEXT")
    cur.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS description_en TEXT")
    cur.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS description_pt TEXT")
    cur.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS admin_whatsapp TEXT")
    cur.execute("ALTER TABLE packs ADD COLUMN IF NOT EXISTS extra_images JSONB DEFAULT '[]'::jsonb")


@admin_router.get("/api/admin/experiencias")
async def admin_list_experiencias(x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_experiences_admin_columns(cur)
            cur.execute(
                "SELECT id,slug,name,icon,description,"
                "COALESCE(name_en,'') AS name_en,COALESCE(name_pt,'') AS name_pt,"
                "COALESCE(description_en,'') AS description_en,COALESCE(description_pt,'') AS description_pt,"
                "COALESCE(admin_whatsapp,'') AS admin_whatsapp,"
                "price_per_person,cost_per_person,COALESCE(precio_proveedor,0) AS precio_proveedor,"
                "image_path,COALESCE(extra_images,'[]'::jsonb) AS extra_images,"
                "is_active,display_order FROM experiences ORDER BY display_order,id"
            )
            cols = [d.name for d in cur.description]
            return {"experiences": [_exp_row(r, cols) for r in cur.fetchall()]}


class ExperienceBody(BaseModel):
    slug: str
    name: str
    icon: str = "🚣"
    description: str = ""
    name_en: str = ""
    name_pt: str = ""
    description_en: str = ""
    description_pt: str = ""
    admin_whatsapp: str = ""
    price_per_person: int = 0
    cost_per_person: int = 0
    precio_proveedor: int = 0
    image_path: Optional[str] = None
    extra_images: List[str] = []
    is_active: bool = True
    display_order: int = 0


@admin_router.post("/api/admin/experiencias")
async def admin_create_experiencia(body: ExperienceBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_experiences_admin_columns(cur)
            cur.execute(
                "INSERT INTO experiences (slug,name,icon,description,name_en,name_pt,description_en,description_pt,"
                "admin_whatsapp,price_per_person,cost_per_person,precio_proveedor,image_path,extra_images,is_active,display_order)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s) RETURNING id",
                (body.slug, body.name, body.icon, body.description, body.name_en, body.name_pt,
                 body.description_en, body.description_pt, body.admin_whatsapp,
                 body.price_per_person, body.cost_per_person, body.precio_proveedor,
                 body.image_path, json.dumps(body.extra_images), body.is_active, body.display_order),
            )
            new_id = cur.fetchone()[0]
            conn.commit()
    return {"ok": True, "id": new_id}


@admin_router.put("/api/admin/experiencias/{exp_id}")
async def admin_update_experiencia(exp_id: int, body: ExperienceBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_experiences_admin_columns(cur)
            cur.execute(
                "UPDATE experiences SET slug=%s,name=%s,icon=%s,description=%s,"
                "name_en=%s,name_pt=%s,description_en=%s,description_pt=%s,admin_whatsapp=%s,"
                "price_per_person=%s,cost_per_person=%s,precio_proveedor=%s,image_path=%s,extra_images=%s::jsonb,is_active=%s,"
                "display_order=%s,updated_at=NOW() WHERE id=%s",
                (body.slug, body.name, body.icon, body.description,
                 body.name_en, body.name_pt, body.description_en, body.description_pt, body.admin_whatsapp,
                 body.price_per_person, body.cost_per_person, body.precio_proveedor,
                 body.image_path, json.dumps(body.extra_images), body.is_active, body.display_order, exp_id),
            )
            conn.commit()
    return {"ok": True}


@admin_router.delete("/api/admin/experiencias/{exp_id}")
async def admin_delete_experiencia(exp_id: int, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM experiences WHERE id=%s", (exp_id,))
            conn.commit()
    return {"ok": True}


@admin_router.post("/api/admin/experiencias/{exp_id}/image")
async def admin_upload_exp_image(exp_id: int, file: UploadFile = File(...), x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    import time as _time
    ext = os.path.splitext(file.filename or "img.jpg")[1].lower() or ".jpg"
    static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "images", "experiencias", f"exp_{exp_id}")
    os.makedirs(static_dir, exist_ok=True)
    ts = int(_time.time())
    filename = f"img_{ts}{ext}"
    dest = os.path.join(static_dir, filename)
    with open(dest, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    rel = f"/static/images/experiencias/exp_{exp_id}/{filename}"
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_experiences_admin_columns(cur)
            cur.execute("SELECT image_path, COALESCE(extra_images,'[]'::jsonb) FROM experiences WHERE id=%s", (exp_id,))
            row = cur.fetchone()
            if row:
                existing_main = row[0]
                existing_extra = list(row[1]) if row[1] else []
                if not existing_main:
                    cur.execute("UPDATE experiences SET image_path=%s,updated_at=NOW() WHERE id=%s", (rel, exp_id))
                else:
                    existing_extra.append(rel)
                    cur.execute(
                        "UPDATE experiences SET extra_images=%s::jsonb,updated_at=NOW() WHERE id=%s",
                        (json.dumps(existing_extra), exp_id),
                    )
            conn.commit()
    return {"ok": True, "image_path": rel}


# ═══════════════════════════════════════════════════════════════════════════════
# ALOJAMIENTOS
# ═══════════════════════════════════════════════════════════════════════════════

def _aloj_row(r, cols):
    row = dict(zip(cols, r))
    return row


@admin_router.get("/api/admin/alojamientos")
async def admin_list_alojamientos(x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,slug,name,group_name,icon,description,"
                "COALESCE(name_en,'') AS name_en,COALESCE(name_pt,'') AS name_pt,"
                "COALESCE(description_en,'') AS description_en,COALESCE(description_pt,'') AS description_pt,"
                "COALESCE(group_name_en,'') AS group_name_en,COALESCE(group_name_pt,'') AS group_name_pt,"
                "price_from,cost_from,COALESCE(precio_proveedor,0) AS precio_proveedor,"
                "capacity,total_units,owner_whatsapp,image_path,is_active,display_order,"
                "COALESCE(extra_images,'[]'::jsonb) AS extra_images"
                " FROM alojamientos ORDER BY display_order,id"
            )
            cols = [d.name for d in cur.description]
            return {"alojamientos": [_aloj_row(r, cols) for r in cur.fetchall()]}


class AlojamientoBody(BaseModel):
    slug: str
    name: str
    group_name: str = ""
    icon: str = "🏠"
    description: str = ""
    name_en: str = ""
    name_pt: str = ""
    description_en: str = ""
    description_pt: str = ""
    group_name_en: str = ""
    group_name_pt: str = ""
    price_from: int = 0
    cost_from: int = 0
    precio_proveedor: int = 0
    capacity: int = 2
    total_units: int = 1
    owner_whatsapp: str = ""
    image_path: Optional[str] = None
    extra_images: List[str] = []
    is_active: bool = True
    display_order: int = 0


@admin_router.post("/api/admin/alojamientos")
async def admin_create_alojamiento(body: AlojamientoBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO alojamientos"
                " (slug,name,group_name,icon,description,name_en,name_pt,description_en,description_pt,"
                "  group_name_en,group_name_pt,price_from,cost_from,precio_proveedor,capacity,total_units,owner_whatsapp,"
                "  image_path,extra_images,is_active,display_order)"
                " VALUES ("
                + ",".join(["%s"] * 17)
                + ",%s,%s::jsonb,%s,%s) RETURNING id",
                (
                    body.slug,
                    body.name,
                    body.group_name,
                    body.icon,
                    body.description,
                    body.name_en,
                    body.name_pt,
                    body.description_en,
                    body.description_pt,
                    body.group_name_en,
                    body.group_name_pt,
                    body.price_from,
                    body.cost_from,
                    body.precio_proveedor,
                    body.capacity,
                    body.total_units,
                    body.owner_whatsapp,
                    body.image_path,
                    json.dumps(body.extra_images),
                    body.is_active,
                    body.display_order,
                ),
            )
            new_id = cur.fetchone()[0]
            conn.commit()
    return {"ok": True, "id": new_id}


@admin_router.put("/api/admin/alojamientos/{aloj_id}")
async def admin_update_alojamiento(aloj_id: int, body: AlojamientoBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE alojamientos SET slug=%s,name=%s,group_name=%s,icon=%s,description=%s,"
                "name_en=%s,name_pt=%s,description_en=%s,description_pt=%s,"
                "group_name_en=%s,group_name_pt=%s,"
                "price_from=%s,cost_from=%s,precio_proveedor=%s,capacity=%s,total_units=%s,owner_whatsapp=%s,image_path=%s,"
                "extra_images=%s::jsonb,is_active=%s,display_order=%s WHERE id=%s",
                (body.slug, body.name, body.group_name, body.icon, body.description,
                 body.name_en, body.name_pt, body.description_en, body.description_pt,
                 body.group_name_en, body.group_name_pt,
                 body.price_from, body.cost_from, body.precio_proveedor, body.capacity, body.total_units, body.owner_whatsapp,
                 body.image_path, json.dumps(body.extra_images),
                 body.is_active, body.display_order, aloj_id),
            )
            conn.commit()
    return {"ok": True}


@admin_router.delete("/api/admin/alojamientos/{aloj_id}")
async def admin_delete_alojamiento(aloj_id: int, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM alojamientos WHERE id=%s", (aloj_id,))
            conn.commit()
    return {"ok": True}


@admin_router.post("/api/admin/alojamientos/{aloj_id}/image")
async def admin_upload_aloj_image(aloj_id: int, file: UploadFile = File(...), x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    import time as _time
    ext = os.path.splitext(file.filename or "img.jpg")[1].lower() or ".jpg"
    # Save inside app/static so it's served at /static/... and survives Railway restarts
    # (as long as the image is committed to git or re-uploaded)
    static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "images", "alojamientos", f"aloj_{aloj_id}")
    os.makedirs(static_dir, exist_ok=True)
    ts = int(_time.time())
    filename = f"img_{ts}{ext}"
    dest = os.path.join(static_dir, filename)
    with open(dest, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    rel = f"/static/images/alojamientos/aloj_{aloj_id}/{filename}"
    with get_connection() as conn:
        with conn.cursor() as cur:
            # If no main image set yet, make this the primary
            cur.execute("SELECT image_path, COALESCE(extra_images,'[]'::jsonb) FROM alojamientos WHERE id=%s", (aloj_id,))
            row = cur.fetchone()
            if row:
                existing_main = row[0]
                existing_extra = list(row[1]) if row[1] else []
                if not existing_main:
                    cur.execute("UPDATE alojamientos SET image_path=%s,updated_at=NOW() WHERE id=%s", (rel, aloj_id))
                else:
                    existing_extra.append(rel)
                    cur.execute("UPDATE alojamientos SET extra_images=%s::jsonb,updated_at=NOW() WHERE id=%s",
                                (json.dumps(existing_extra), aloj_id))
            conn.commit()
    return {"ok": True, "image_path": rel}


# ═══════════════════════════════════════════════════════════════════════════════
# PACKS COMPLETOS
# ═══════════════════════════════════════════════════════════════════════════════

@admin_router.get("/api/admin/packs")
async def admin_list_packs(x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_packs_admin_columns(cur)
            cur.execute(
                "SELECT id,slug,name,icon,description,"
                "COALESCE(name_en,'') AS name_en,COALESCE(name_pt,'') AS name_pt,"
                "COALESCE(description_en,'') AS description_en,COALESCE(description_pt,'') AS description_pt,"
                "COALESCE(admin_whatsapp,'') AS admin_whatsapp,"
                "personas,price_from,cost_from,image_path,COALESCE(extra_images,'[]'::jsonb) AS extra_images,"
                "includes,is_active,display_order FROM packs ORDER BY display_order,id"
            )
            cols = [d.name for d in cur.description]
            rows = []
            for r in cur.fetchall():
                row = dict(zip(cols, r))
                if isinstance(row.get("includes"), str):
                    row["includes"] = json.loads(row["includes"])
                rows.append(row)
            return {"packs": rows}


class PackBody(BaseModel):
    slug: str
    name: str
    icon: str = "🎁"
    description: str = ""
    name_en: str = ""
    name_pt: str = ""
    description_en: str = ""
    description_pt: str = ""
    admin_whatsapp: str = ""
    personas: str = "2 personas"
    price_from: int = 0
    cost_from: int = 0
    image_path: Optional[str] = None
    extra_images: List[str] = []
    includes: List[str] = []
    is_active: bool = True
    display_order: int = 0


@admin_router.post("/api/admin/packs")
async def admin_create_pack(body: PackBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_packs_admin_columns(cur)
            cur.execute(
                "INSERT INTO packs (slug,name,icon,description,name_en,name_pt,description_en,description_pt,"
                "admin_whatsapp,personas,price_from,cost_from,image_path,extra_images,includes,is_active,display_order)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s) RETURNING id",
                (body.slug, body.name, body.icon, body.description,
                 body.name_en, body.name_pt, body.description_en, body.description_pt, body.admin_whatsapp,
                 body.personas,
                 body.price_from, body.cost_from, body.image_path,
                 json.dumps(body.extra_images, ensure_ascii=False),
                 json.dumps(body.includes, ensure_ascii=False),
                 body.is_active, body.display_order),
            )
            new_id = cur.fetchone()[0]
            conn.commit()
    return {"ok": True, "id": new_id}


@admin_router.put("/api/admin/packs/{pack_id}")
async def admin_update_pack(pack_id: int, body: PackBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_packs_admin_columns(cur)
            cur.execute(
                "UPDATE packs SET slug=%s,name=%s,icon=%s,description=%s,"
                "name_en=%s,name_pt=%s,description_en=%s,description_pt=%s,admin_whatsapp=%s,"
                "personas=%s,price_from=%s,cost_from=%s,image_path=%s,extra_images=%s::jsonb,includes=%s::jsonb,"
                "is_active=%s,display_order=%s,updated_at=NOW() WHERE id=%s",
                (body.slug, body.name, body.icon, body.description,
                 body.name_en, body.name_pt, body.description_en, body.description_pt, body.admin_whatsapp,
                 body.personas,
                 body.price_from, body.cost_from, body.image_path,
                 json.dumps(body.extra_images, ensure_ascii=False),
                 json.dumps(body.includes, ensure_ascii=False),
                 body.is_active, body.display_order, pack_id),
            )
            conn.commit()
    return {"ok": True}


@admin_router.delete("/api/admin/packs/{pack_id}")
async def admin_delete_pack(pack_id: int, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM packs WHERE id=%s", (pack_id,))
            conn.commit()
    return {"ok": True}


@admin_router.post("/api/admin/packs/{pack_id}/image")
async def admin_upload_pack_image(pack_id: int, file: UploadFile = File(...), x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    import time as _time
    ext = os.path.splitext(file.filename or "img.jpg")[1].lower() or ".jpg"
    static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "images", "packs", f"pack_{pack_id}")
    os.makedirs(static_dir, exist_ok=True)
    ts = int(_time.time())
    filename = f"img_{ts}{ext}"
    dest = os.path.join(static_dir, filename)
    with open(dest, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    rel = f"/static/images/packs/pack_{pack_id}/{filename}"
    with get_connection() as conn:
        with conn.cursor() as cur:
            _ensure_packs_admin_columns(cur)
            cur.execute("SELECT image_path, COALESCE(extra_images,'[]'::jsonb) FROM packs WHERE id=%s", (pack_id,))
            row = cur.fetchone()
            if row:
                existing_main = row[0]
                existing_extra = list(row[1]) if row[1] else []
                if not existing_main:
                    cur.execute("UPDATE packs SET image_path=%s,updated_at=NOW() WHERE id=%s", (rel, pack_id))
                else:
                    existing_extra.append(rel)
                    cur.execute(
                        "UPDATE packs SET extra_images=%s::jsonb,updated_at=NOW() WHERE id=%s",
                        (json.dumps(existing_extra), pack_id),
                    )
            conn.commit()
    return {"ok": True, "image_path": rel}


# ═══════════════════════════════════════════════════════════════════════════════
# EXTRAS BOOKINGS (Calendario de Extras)
# ═══════════════════════════════════════════════════════════════════════════════

class ExtrasBookingBody(BaseModel):
    customer_name: str
    customer_phone: Optional[str] = None
    item_type: str          # 'experience' | 'pack' | 'alojamiento'
    item_slug: str
    item_name: str
    start_date: str         # YYYY-MM-DD
    end_date: Optional[str] = None
    num_people: int = 1
    total_price: int = 0
    deposit_paid: int = 0
    status: str = "pendiente"
    notes: Optional[str] = None
    booking_ref: Optional[str] = None


@admin_router.get("/api/admin/extras-bookings")
async def admin_list_extras_bookings(
    desde: Optional[str] = Query(None),
    hasta: Optional[str] = Query(None),
    x_admin_key: str = Header(...),
):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            q = (
                "SELECT id,booking_ref,customer_name,customer_phone,item_type,item_slug,item_name,"
                "start_date,end_date,num_people,total_price,deposit_paid,status,notes,created_at"
                " FROM extras_bookings"
            )
            params = []
            conds = []
            if desde:
                conds.append("start_date >= %s")
                params.append(desde)
            if hasta:
                conds.append("start_date <= %s")
                params.append(hasta)
            if conds:
                q += " WHERE " + " AND ".join(conds)
            q += " ORDER BY start_date,id"
            cur.execute(q, params)
            cols = [d.name for d in cur.description]
            rows = []
            for r in cur.fetchall():
                row = dict(zip(cols, r))
                for k in ("start_date", "end_date", "created_at"):
                    if row.get(k):
                        row[k] = str(row[k])
                rows.append(row)
            return {"bookings": rows}


@admin_router.post("/api/admin/extras-bookings")
async def admin_create_extras_booking(body: ExtrasBookingBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO extras_bookings"
                " (booking_ref,customer_name,customer_phone,item_type,item_slug,item_name,"
                "  start_date,end_date,num_people,total_price,deposit_paid,status,notes)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (body.booking_ref, body.customer_name, body.customer_phone,
                 body.item_type, body.item_slug, body.item_name,
                 body.start_date, body.end_date,
                 body.num_people, body.total_price, body.deposit_paid,
                 body.status, body.notes),
            )
            new_id = cur.fetchone()[0]
            conn.commit()
    return {"ok": True, "id": new_id}


@admin_router.put("/api/admin/extras-bookings/{eb_id}")
async def admin_update_extras_booking(eb_id: int, body: ExtrasBookingBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE extras_bookings SET customer_name=%s,customer_phone=%s,"
                "item_type=%s,item_slug=%s,item_name=%s,start_date=%s,end_date=%s,"
                "num_people=%s,total_price=%s,deposit_paid=%s,status=%s,notes=%s"
                " WHERE id=%s",
                (body.customer_name, body.customer_phone,
                 body.item_type, body.item_slug, body.item_name,
                 body.start_date, body.end_date,
                 body.num_people, body.total_price, body.deposit_paid,
                 body.status, body.notes, eb_id),
            )
            conn.commit()
    return {"ok": True}


@admin_router.delete("/api/admin/extras-bookings/{eb_id}")
async def admin_delete_extras_booking(eb_id: int, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM extras_bookings WHERE id=%s", (eb_id,))
            conn.commit()
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════════
# MENU VISIBILITY (WhatsApp + booking page)
# ═══════════════════════════════════════════════════════════════════════════════

@admin_router.get("/api/admin/menu-settings")
async def admin_get_menu_settings(x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import get_menu_settings
    return get_menu_settings()


class MenuSettingsBody(BaseModel):
    show_experiencias: bool = True
    show_alojamientos: bool = True
    show_packs: bool = True
    show_arma_pack: bool = True


@admin_router.put("/api/admin/menu-settings")
async def admin_put_menu_settings(body: MenuSettingsBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    from app.booking.operator_settings import set_menu_settings
    set_menu_settings(body.dict())
    return {"ok": True}


# ── HotBoat prices per person ──────────────────────────────────────────────────

PRICES_DEFAULT = {2: 76990, 3: 59990, 4: 48990, 5: 42990, 6: 36990, 7: 33990}


@admin_router.get("/api/admin/prices-config")
async def get_prices_config(x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    raw = get_setting("prices_per_person", "")
    if raw:
        try:
            stored = json.loads(raw)
            # Merge with defaults so all people counts are present
            prices = {**PRICES_DEFAULT, **{int(k): int(v) for k, v in stored.items()}}
        except Exception:
            prices = PRICES_DEFAULT.copy()
    else:
        prices = PRICES_DEFAULT.copy()
    return {"prices": prices}


@admin_router.put("/api/admin/prices-config")
async def put_prices_config(request: Request, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    body = await request.json()
    prices = body.get("prices", {})
    if not isinstance(prices, dict):
        raise HTTPException(status_code=400, detail="prices debe ser un objeto")
    # Validate: keys 2-7, values positive numbers
    validated = {}
    for k, v in prices.items():
        try:
            ki = int(k)
            vi = int(v)
            if 1 <= ki <= 20 and vi >= 0:
                validated[ki] = vi
        except (ValueError, TypeError):
            pass
    if not validated:
        raise HTTPException(status_code=400, detail="Sin precios válidos")

    # Merge over what's already stored (defaults first, then the previously
    # saved config, then this submission) — a partial save (e.g. the admin's
    # form only posts the tiers it rendered) must never silently delete the
    # tiers it didn't touch. This used to clear() + update(validated), which
    # wiped out any people-count not present in this specific request.
    existing_raw = get_setting("prices_per_person", "")
    try:
        existing = {int(k): int(v) for k, v in json.loads(existing_raw).items()} if existing_raw else {}
    except Exception:
        existing = {}
    merged = {**PRICES_DEFAULT, **existing, **validated}

    set_setting("prices_per_person", json.dumps(merged))
    # Refresh live PRICES constant used by the booking engine
    try:
        from app.booking import db as booking_db
        booking_db.PRICES.clear()
        booking_db.PRICES.update(merged)
    except Exception as e:
        logger.warning(f"Could not refresh live PRICES: {e}")
    return {"ok": True, "prices": merged}


# ═══════════════════════════════════════════════════════════════════════════════
# 🎟️  COUPONS
# ═══════════════════════════════════════════════════════════════════════════════

def _ensure_coupons_table():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS coupons (
                    id                SERIAL PRIMARY KEY,
                    code              TEXT NOT NULL UNIQUE,
                    name              TEXT DEFAULT '',
                    discount_percent  NUMERIC DEFAULT 0,
                    discount_fixed    NUMERIC DEFAULT 0,
                    extra_description TEXT DEFAULT '',
                    max_uses          INT DEFAULT 0,
                    uses_count        INT DEFAULT 0,
                    expires_at        DATE DEFAULT NULL,
                    is_active         BOOLEAN DEFAULT TRUE,
                    created_at        TIMESTAMPTZ DEFAULT NOW(),
                    updated_at        TIMESTAMPTZ DEFAULT NOW()
                );
                ALTER TABLE coupons ADD COLUMN IF NOT EXISTS rules JSONB DEFAULT NULL;
                ALTER TABLE coupons ADD COLUMN IF NOT EXISTS valid_from DATE DEFAULT NULL;
                ALTER TABLE coupons ADD COLUMN IF NOT EXISTS booking_date_from DATE DEFAULT NULL;
                ALTER TABLE coupons ADD COLUMN IF NOT EXISTS booking_date_to DATE DEFAULT NULL;
                ALTER TABLE all_appointments
                    ADD COLUMN IF NOT EXISTS coupon_code TEXT DEFAULT NULL;
                ALTER TABLE all_appointments
                    ADD COLUMN IF NOT EXISTS coupon_discount NUMERIC DEFAULT 0;
                ALTER TABLE all_appointments
                    ADD COLUMN IF NOT EXISTS coupon_extra_benefit TEXT DEFAULT NULL;
            """)
            conn.commit()


class CouponBody(BaseModel):
    code: str
    name: str = ""
    discount_percent: float = 0
    discount_fixed: float = 0
    extra_description: str = ""
    max_uses: int = 0
    valid_from: Optional[str] = None       # ISO date: first day code can be used
    expires_at: Optional[str] = None       # ISO date: last day code can be used
    booking_date_from: Optional[str] = None  # ISO date: earliest valid booking date
    booking_date_to: Optional[str] = None    # ISO date: latest valid booking date
    is_active: bool = True
    rules: list = []  # per-people-count overrides: [{num_people, discount_percent, discount_fixed}]


@admin_router.get("/api/admin/coupons")
def list_coupons(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    _ensure_coupons_table()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, code, name, discount_percent, discount_fixed,
                       extra_description, max_uses, uses_count,
                       valid_from, expires_at, booking_date_from, booking_date_to,
                       is_active, created_at, rules
                FROM coupons ORDER BY created_at DESC
            """)
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            for r in rows:
                for k in ("valid_from", "expires_at", "booking_date_from", "booking_date_to", "created_at"):
                    if r.get(k):
                        r[k] = str(r[k])
                if r.get("rules") is None:
                    r["rules"] = []
            return {"coupons": rows}


@admin_router.post("/api/admin/coupons")
def create_coupon(body: CouponBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    _ensure_coupons_table()
    import json as _json
    rules_json = _json.dumps(body.rules) if body.rules else None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO coupons
                   (code, name, discount_percent, discount_fixed, extra_description, max_uses,
                    valid_from, expires_at, booking_date_from, booking_date_to, is_active, rules)
                   VALUES (UPPER(%s),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CAST(%s AS jsonb)) RETURNING id""",
                (body.code.strip(), body.name, body.discount_percent, body.discount_fixed,
                 body.extra_description, body.max_uses,
                 body.valid_from or None, body.expires_at or None,
                 body.booking_date_from or None, body.booking_date_to or None,
                 body.is_active, rules_json)
            )
            new_id = cur.fetchone()[0]
            conn.commit()
    return {"ok": True, "id": new_id}


@admin_router.put("/api/admin/coupons/{cid}")
def update_coupon(cid: int, body: CouponBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    _ensure_coupons_table()
    import json as _json
    rules_json = _json.dumps(body.rules) if body.rules else None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE coupons
                   SET code=UPPER(%s), name=%s, discount_percent=%s, discount_fixed=%s,
                       extra_description=%s, max_uses=%s,
                       valid_from=%s, expires_at=%s,
                       booking_date_from=%s, booking_date_to=%s,
                       is_active=%s, rules=CAST(%s AS jsonb), updated_at=NOW()
                   WHERE id=%s""",
                (body.code.strip(), body.name, body.discount_percent, body.discount_fixed,
                 body.extra_description, body.max_uses,
                 body.valid_from or None, body.expires_at or None,
                 body.booking_date_from or None, body.booking_date_to or None,
                 body.is_active, rules_json, cid)
            )
            conn.commit()
    return {"ok": True}


@admin_router.delete("/api/admin/coupons/{cid}")
def delete_coupon(cid: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM coupons WHERE id=%s", (cid,))
            conn.commit()
    return {"ok": True}


# ── Fix empty/invalid pago dates: replace with reservation's created_at ───────

@admin_router.post("/api/admin/fix-pago-dates")
def fix_pago_dates(x_admin_key: str = Header("")):
    """
    Scan all reservations whose pagos array has entries with empty, missing,
    or implausible date (< 2024-01-01). Replace those dates with the
    reservation's created_at::date. Returns how many rows were fixed.
    """
    _check_auth(x_admin_key)
    from psycopg.types.json import Jsonb as PgJson
    fixed = 0
    examples = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, nombre_cliente, created_at::date::text, pagos "
                f"FROM {TABLE} "
                f"WHERE pagos IS NOT NULL AND jsonb_array_length(pagos) > 0"
            )
            for rid, nombre, created_at_str, pagos_raw in cur.fetchall():
                pagos = list(pagos_raw) if pagos_raw else []
                changed = False
                for p in pagos:
                    d = (p.get("date") or "")
                    # Bad date: empty, pre-2024, or "YYYY-01-01" when reservation wasn't in January
                    bad = (
                        not d
                        or d < "2024-01-01"
                        or (d[5:] == "01-01" and created_at_str and created_at_str[5:7] != "01")
                    )
                    if bad:
                        p["date"] = created_at_str or ""
                        changed = True
                if changed:
                    cur.execute(
                        f"UPDATE {TABLE} SET pagos=%s, updated_at=NOW() WHERE id=%s",
                        (PgJson(pagos), rid)
                    )
                    fixed += 1
                    if len(examples) < 10:
                        examples.append({"id": rid, "nombre": nombre, "created_at": created_at_str})
            conn.commit()
    return {"fixed": fixed, "examples": examples}


# ── Accommodation: blocked dates management ───────────────────────────────────

class BlockedDateBody(BaseModel):
    start_date: str   # YYYY-MM-DD
    end_date:   str   # YYYY-MM-DD
    reason:     str   = "Temporada alta"


@admin_router.get("/api/admin/accommodation-blocked-dates/{aloj_id}")
def admin_list_blocked_dates(aloj_id: int, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, start_date::text, end_date::text, reason, created_at::text"
                " FROM accommodation_blocked_dates WHERE accommodation_id=%s ORDER BY start_date",
                (aloj_id,)
            )
            cols = [d.name for d in cur.description]
            return {"blocked": [dict(zip(cols, r)) for r in cur.fetchall()]}


@admin_router.post("/api/admin/accommodation-blocked-dates/{aloj_id}")
def admin_add_blocked_date(aloj_id: int, body: BlockedDateBody, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO accommodation_blocked_dates (accommodation_id, start_date, end_date, reason)"
                " VALUES (%s,%s,%s,%s) RETURNING id",
                (aloj_id, body.start_date, body.end_date, body.reason)
            )
            new_id = cur.fetchone()[0]
            conn.commit()
    return {"ok": True, "id": new_id}


@admin_router.delete("/api/admin/accommodation-blocked-dates/entry/{block_id}")
def admin_delete_blocked_date(block_id: int, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM accommodation_blocked_dates WHERE id=%s", (block_id,))
            conn.commit()
    return {"ok": True}


# ── Accommodation: booking list & management ──────────────────────────────────

@admin_router.get("/api/admin/accommodation-bookings")
def admin_list_accommodation_bookings(
    limit: int = Query(100, ge=1, le=500),
    x_admin_key: str = Header(...)
):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, booking_ref, accommodation_id, accommodation_name,"
                "       customer_name, customer_phone, customer_email,"
                "       check_in::text, check_out::text, num_people,"
                "       price_per_night, total_price, deposit_amount,"
                "       status, payment_status, hotboat_ref,"
                "       created_at::text"
                " FROM accommodation_bookings ORDER BY created_at DESC LIMIT %s",
                (limit,)
            )
            cols = [d.name for d in cur.description]
            return {"bookings": [dict(zip(cols, r)) for r in cur.fetchall()]}


@admin_router.put("/api/admin/accommodation-bookings/{bid}")
def admin_update_accommodation_booking(bid: int, body: dict, x_admin_key: str = Header(...)):
    _check_auth(x_admin_key)
    allowed = {"status", "notes"}
    updates = {k: v for k, v in body.items() if k in allowed}
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    set_clause = ", ".join(f"{k}=%s" for k in updates)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE accommodation_bookings SET {set_clause}, updated_at=NOW() WHERE id=%s",
                (*updates.values(), bid)
            )
            conn.commit()
    return {"ok": True}


@admin_router.post("/api/admin/migrate-ad-sources")
async def migrate_ad_sources_endpoint(x_admin_key: str = Header("")):
    """One-time migration: resolve real ad names from Meta API for all stored referrals."""
    _check_auth(x_admin_key)
    from app.db.leads import migrate_ad_sources
    result = await migrate_ad_sources()
    return result


@admin_router.post("/api/admin/test-meta-capi")
async def test_meta_capi(x_admin_key: str = Header("")):
    """
    Test Meta Conversions API credentials with a website Purchase event.
    WhatsApp (business_messaging) events require a real ctwa_clid from an actual
    ad click — they cannot be tested with dummy data.
    """
    _check_auth(x_admin_key)
    import hashlib, time
    import httpx
    from app.config import get_settings
    cfg = get_settings()

    pixel_id = cfg.meta_pixel_id
    token = cfg.meta_marketing_token or cfg.whatsapp_api_token
    page_id = cfg.meta_page_id

    results = {
        "pixel_id": pixel_id or "⚠️ no configurado",
        "page_id": page_id or "⚠️ no configurado (META_PAGE_ID)",
        "token_set": bool(token),
    }

    if not pixel_id or not token:
        results["resultado"] = "⚠️ Faltan META_PIXEL_ID o token — configurar en Railway"
        return results

    # Test with a website Purchase event (no ctwa_clid required)
    # This validates pixel_id + token without needing a real CTWA click
    ph = hashlib.sha256("56900000000".encode()).hexdigest()
    payload = {
        "data": [{
            "event_name": "Purchase",
            "event_time": int(time.time()),
            "action_source": "website",
            "event_source_url": "https://hotboatchile.com/test",
            "user_data": {"ph": [ph]},
            "custom_data": {"value": 1, "currency": "CLP"},
        }],
        "access_token": token,
    }
    try:
        url = f"https://graph.facebook.com/v18.0/{pixel_id}/events"
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code == 200:
            results["credenciales"] = "✅ pixel_id + token válidos"
        else:
            results["credenciales"] = f"❌ {resp.status_code}: {resp.text}"
    except Exception as e:
        results["credenciales"] = f"❌ excepción: {e}"

    results["nota"] = (
        "Los eventos LeadSubmitted y Purchase de WhatsApp se disparan automáticamente "
        "cuando alguien hace clic en un anuncio CTWA y escribe por WhatsApp / completa una reserva. "
        "No se pueden simular porque Meta valida que el ctwa_clid sea real."
    )
    return results


@admin_router.post("/api/admin/test-notif-email")
async def test_notif_email(
    x_admin_key: str = Header(""),
    target_date: Optional[str] = Query(None, description="YYYY-MM-DD — the day whose reservations to include (default: yesterday)"),
    weekly: bool = Query(False, description="Also send weekly summary for the week containing target_date"),
):
    """Manually trigger the daily/weekly notification email for testing."""
    _check_auth(x_admin_key)
    import asyncio
    from datetime import date, timedelta
    from app.booking.booking_email import send_yesterday_summary_email, send_weekly_summary_email, _NOTIF_TO, _build_booking_card_html, _fmt_clp_local, _get_from_addr
    from app.config import get_settings
    from app.email.send_email import send_email
    from app.db.connection import get_connection

    out: dict = {}

    # Resolve the target date (the day whose reservations we want to show)
    if target_date:
        target = date.fromisoformat(target_date)
    else:
        target = date.today() - timedelta(days=1)

    # Build and send daily summary for target date
    s = get_settings()

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT nombre_cliente, email, telefono, fecha, hora, num_personas,
                          ingreso_total, status, extras_json, observaciones,
                          ciudad_origen, como_supieron, quien_atendio,
                          COALESCE(pagos,'[]'::jsonb),
                          COALESCE(flex_amount,0)
                   FROM all_appointments
                   WHERE fecha = %s
                     AND status NOT IN ('cancelled','rejected')
                   ORDER BY hora ASC NULLS LAST""",
                (target,),
            )
            cols = ["nombre_cliente","email","telefono","fecha","hora","num_personas",
                    "ingreso_total","status","extras_json","observaciones",
                    "ciudad_origen","como_supieron","quien_atendio","pagos","flex_amount"]
            bookings = [dict(zip(cols, r)) for r in cur.fetchall()]

    target_str = target.strftime("%d/%m/%Y")
    weekday_name = target.strftime("%A")
    weekday_es = {"Monday":"Lunes","Tuesday":"Martes","Wednesday":"Miércoles",
                  "Thursday":"Jueves","Friday":"Viernes","Saturday":"Sábado","Sunday":"Domingo"}.get(weekday_name, weekday_name)

    if bookings:
        cards = "".join(_build_booking_card_html(b) for b in bookings)
        total_rev = sum(float(b.get("ingreso_total") or 0) for b in bookings)
        total_pax = sum(int(b.get("num_personas") or 0) for b in bookings)
        n_alerts = sum(1 for b in bookings if not b.get("ciudad_origen") or not b.get("como_supieron"))
        stats = f"""
        <div style="display:flex;gap:12px;margin:0 0 16px;flex-wrap:wrap;">
          <div style="flex:1;min-width:100px;background:#1e293b;border-radius:10px;padding:12px 16px;text-align:center;">
            <div style="color:#94a3b8;font-size:11px;text-transform:uppercase;letter-spacing:1px;">Reservas</div>
            <div style="color:#f8fafc;font-size:22px;font-weight:800;">{len(bookings)}</div>
          </div>
          <div style="flex:1;min-width:100px;background:#1e293b;border-radius:10px;padding:12px 16px;text-align:center;">
            <div style="color:#94a3b8;font-size:11px;text-transform:uppercase;letter-spacing:1px;">Personas</div>
            <div style="color:#f8fafc;font-size:22px;font-weight:800;">{total_pax}</div>
          </div>
          <div style="flex:1;min-width:100px;background:#1e293b;border-radius:10px;padding:12px 16px;text-align:center;">
            <div style="color:#94a3b8;font-size:11px;text-transform:uppercase;letter-spacing:1px;">Ingresos</div>
            <div style="color:#10b981;font-size:20px;font-weight:800;">{_fmt_clp_local(total_rev)}</div>
          </div>
          {f'<div style="flex:1;min-width:100px;background:#7f1d1d;border-radius:10px;padding:12px 16px;text-align:center;"><div style="color:#fca5a5;font-size:11px;text-transform:uppercase;letter-spacing:1px;">⚠️ Alertas</div><div style="color:#fef2f2;font-size:22px;font-weight:800;">{n_alerts}</div></div>' if n_alerts else ""}
        </div>"""
        body_content = stats + cards
    else:
        body_content = f'<p style="color:#94a3b8;text-align:center;padding:32px 0;font-size:15px;">📭 Sin reservas el {target_str}</p>'

    html = f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<title>{weekday_es} {target_str}</title></head>
<body style="margin:0;padding:0;background:#0b1120;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">
<table width="100%" cellspacing="0" cellpadding="0" bgcolor="#0b1120">
<tr><td align="center" style="padding:28px 16px 40px;">
<table width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;">
  <tr><td style="background:#131c2e;border-radius:16px;overflow:hidden;padding:28px;">
    <h1 style="margin:0 0 4px;color:#f8fafc;font-size:20px;font-weight:800;">
      🚤 {weekday_es} {target_str}
    </h1>
    <p style="margin:0 0 20px;color:#64748b;font-size:13px;">Reservas del día · HotBoat <em>(test manual)</em></p>
    {body_content}
    <p style="margin:24px 0 0;color:#475569;font-size:11px;text-align:center;">
      Enviado manualmente para prueba
    </p>
  </td></tr>
</table>
</td></tr></table>
</body></html>"""

    subject = f"🚤 [TEST] {weekday_es} {target_str} — {len(bookings)} reserva{'s' if len(bookings)!=1 else ''}"
    from_addr = _get_from_addr(s)
    result = send_email(to=_NOTIF_TO, subject=subject, html=html, from_address=from_addr,
                         trigger="daily_summary_test")
    if result["sent"]:
        out["daily"] = {"sent": True, "count": len(bookings), "date": str(target), "message_id": result["message_id"]}
    else:
        out["daily"] = {"sent": False, "error": result["reason"]}

    if weekly:
        result_weekly = await asyncio.to_thread(send_weekly_summary_email)
        out["weekly"] = result_weekly

    return out


@admin_router.get("/api/admin/debug-extras")
async def debug_extras(
    x_admin_key: str = Header(""),
    nombre: Optional[str] = Query(None, description="Nombre del cliente (búsqueda parcial)"),
    rid: Optional[int] = Query(None, description="ID de la reserva"),
):
    """Inspect raw extras_json for a booking and show how _parse_extras interprets it."""
    _check_auth(x_admin_key)
    from app.booking.signatures_email import _parse_extras

    where = []
    params = []
    if rid:
        where.append("id = %s")
        params.append(rid)
    elif nombre:
        where.append("nombre_cliente ILIKE %s")
        params.append(f"%{nombre}%")
    else:
        return {"error": "Provide nombre or rid"}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT id, nombre_cliente, fecha, hora, extras_json, ingreso_extras, status
                    FROM all_appointments
                    WHERE {' AND '.join(where)}
                    ORDER BY fecha DESC LIMIT 5""",
                params,
            )
            cols = ["id","nombre_cliente","fecha","hora","extras_json","ingreso_extras","status"]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    result = []
    for row in rows:
        raw = row["extras_json"]
        parsed = _parse_extras(raw)
        result.append({
            "id": row["id"],
            "nombre": row["nombre_cliente"],
            "fecha": str(row["fecha"]),
            "hora": str(row["hora"] or ""),
            "status": row["status"],
            "ingreso_extras": row["ingreso_extras"],
            "extras_json_raw": raw,
            "extras_json_type": type(raw).__name__,
            "parsed_extras": parsed,
            "parsed_count": len(parsed),
        })
    return result


@admin_router.post("/api/admin/test-prebooking-notif/{rid}")
async def test_prebooking_notif(rid: int, x_admin_key: str = Header("")):
    """Resend the 1-hour pre-booking notification for a specific booking (for testing)."""
    _check_auth(x_admin_key)
    import asyncio
    from app.booking.signatures_email import send_pre_booking_notification
    from app.booking.db import count_previous_bookings

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id,
                       CASE WHEN COALESCE(source,'')='hotboat_web' AND COALESCE(TRIM(source_id),'')!=''
                            THEN TRIM(source_id) ELSE 'MANUAL-'||id::text END AS booking_ref,
                       nombre_cliente, telefono, email, fecha, hora,
                       NULLIF(num_personas,'')::integer,
                       ingreso_total, status,
                       COALESCE(source,'manual'),
                       COALESCE(customer_language,'es'),
                       extras_json,
                       COALESCE(ingreso_extras,0),
                       observaciones
                FROM all_appointments WHERE id = %s
            """, (rid,))
            row = cur.fetchone()

    if not row:
        return {"error": f"Booking {rid} not found"}

    cols = ["id","booking_ref","customer_name","customer_phone","customer_email",
            "booking_date","booking_time","num_people","total_price","status",
            "source","customer_language","extras","extras_total","notes"]
    booking = dict(zip(cols, row))
    for k in ("booking_date","booking_time"):
        if booking.get(k):
            booking[k] = str(booking[k])

    phone = booking.get("customer_phone","")
    prev = await asyncio.to_thread(count_previous_bookings, phone, rid)
    await asyncio.to_thread(send_pre_booking_notification, booking, prev)
    return {"ok": True, "rid": rid, "nombre": booking["customer_name"], "extras_parsed": len(__import__('app.booking.signatures_email', fromlist=['_parse_extras'])._parse_extras(booking["extras"]))}


@admin_router.post("/api/admin/test-signature-check/{rid}")
async def test_signature_check(rid: int, x_admin_key: str = Header("")):
    """Resend the T&C signature-status check email for a specific booking (for testing)."""
    _check_auth(x_admin_key)
    import asyncio
    from app.booking.signatures_email import send_signature_check_notification
    from app.booking.db import get_signatures_by_booking_ref, _booking_ref_sql

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, {_booking_ref_sql()}, nombre_cliente, fecha, hora,
                       NULLIF(num_personas,'')::integer, num_adultos, num_ninos, nombre_adultos
                FROM all_appointments WHERE id = %s
            """, (rid,))
            row = cur.fetchone()

    if not row:
        return {"error": f"Booking {rid} not found"}

    cols = ["id", "booking_ref", "customer_name", "booking_date", "booking_time",
            "num_personas", "num_adultos", "num_ninos", "nombre_adultos"]
    booking = dict(zip(cols, row))
    for k in ("booking_date", "booking_time"):
        if booking.get(k):
            booking[k] = str(booking[k])

    sigs = await asyncio.to_thread(get_signatures_by_booking_ref, booking["booking_ref"])
    await asyncio.to_thread(send_signature_check_notification, booking, sigs)
    return {"ok": True, "rid": rid, "booking_ref": booking["booking_ref"], "nombre": booking["customer_name"], "signed": len(sigs)}


@admin_router.post("/api/admin/test-signature-notify/{rid}")
async def test_signature_notify(rid: int, x_admin_key: str = Header("")):
    """Resend the per-signature 'X firmó, N de M pasajeros' email for a specific
    booking (for testing). Reuses the most recent real signature if one exists,
    otherwise a placeholder passenger — nothing is written to the DB."""
    _check_auth(x_admin_key)
    import asyncio
    from app.booking.signatures_email import notify_admin_new_signature
    from app.booking.db import get_signatures_by_booking_ref, _booking_ref_sql

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, {_booking_ref_sql()}, nombre_cliente, fecha, hora,
                       NULLIF(num_personas,'')::integer, num_adultos
                FROM all_appointments WHERE id = %s
            """, (rid,))
            row = cur.fetchone()

    if not row:
        return {"error": f"Booking {rid} not found"}

    cols = ["id", "booking_ref", "customer_name", "booking_date", "booking_time",
            "num_people", "num_adultos"]
    booking = dict(zip(cols, row))
    for k in ("booking_date", "booking_time"):
        if booking.get(k):
            booking[k] = str(booking[k])

    sigs = await asyncio.to_thread(get_signatures_by_booking_ref, booking["booking_ref"])
    sig = sigs[-1] if sigs else {
        "id": 0, "booking_ref": booking["booking_ref"], "passenger_name": "Cristian (prueba)",
        "passenger_email": "", "passenger_phone": "", "passenger_birthday": "",
    }
    await asyncio.to_thread(notify_admin_new_signature, sig, booking)
    return {"ok": True, "rid": rid, "booking_ref": booking["booking_ref"], "nombre": booking["customer_name"], "signed": len(sigs) or 1}


@admin_router.post("/api/admin/test-whatsapp-digest")
async def test_whatsapp_digest(days_ago: int = 0, x_admin_key: str = Header("")):
    """Run the 21:00 WhatsApp "conversations about to close" digest right
    now (for testing). days_ago=1 runs it for yesterday's conversations
    instead of today's — useful to sanity-check against a full day."""
    _check_auth(x_admin_key)
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from app.whatsapp.daily_digest import run_whatsapp_daily_digest
    target_date = datetime.now(ZoneInfo("America/Santiago")).date() - timedelta(days=days_ago)
    result = await asyncio.to_thread(run_whatsapp_daily_digest, target_date)
    return {"ok": True, **result}


@admin_router.post("/api/admin/test-post-visit-check/{rid}")
async def test_post_visit_check(rid: int, reminder: bool = False, x_admin_key: str = Header("")):
    """Resend the post-visit data-completeness check email for a specific booking (for testing)."""
    _check_auth(x_admin_key)
    import asyncio
    from app.booking.post_visit_check_email import send_post_visit_check_notification
    from app.booking.db import _booking_ref_sql

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, {_booking_ref_sql()}, nombre_cliente, telefono, email, fecha, hora,
                       NULLIF(num_personas,'')::integer, num_adultos, num_ninos,
                       nombre_adultos, nombre_ninos, ciudad_origen, como_supieron,
                       categoria_clientes, quien_atendio, COALESCE(pagos,'[]'::jsonb), ingreso_total, status
                FROM all_appointments WHERE id = %s
            """, (rid,))
            row = cur.fetchone()

    if not row:
        return {"error": f"Booking {rid} not found"}

    cols = ["id", "booking_ref", "customer_name", "customer_phone", "customer_email",
            "booking_date", "booking_time", "num_personas", "num_adultos", "num_ninos",
            "nombre_adultos", "nombre_ninos", "ciudad_origen", "como_supieron",
            "categoria_clientes", "quien_atendio", "pagos", "ingreso_total", "status"]
    booking = dict(zip(cols, row))
    for k in ("booking_date", "booking_time"):
        if booking.get(k):
            booking[k] = str(booking[k])

    await asyncio.to_thread(send_post_visit_check_notification, booking, reminder)
    return {"ok": True, "rid": rid, "booking_ref": booking["booking_ref"], "nombre": booking["customer_name"], "reminder": reminder}
