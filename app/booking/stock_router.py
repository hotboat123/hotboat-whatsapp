"""
Stock management router — /api/admin/stock/...
Handles: products CRUD, bill-of-materials per extra, stock adjustments,
         booking consumption (deducted after reservation date passes), low-stock alerts.
"""
import json
import logging
from typing import List, Optional

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from app.config import get_settings
from app.db.connection import get_connection
from app.email.send_email import send_email

logger = logging.getLogger(__name__)
stock_router = APIRouter()

ADMIN_NOTIFICATION_EMAIL = "hotboatnotification@gmail.com"


# ─────────────────────────── helpers ────────────────────────────────────────

def _check_auth(key: str):
    pass   # auth disabled — same as rest of admin


def _row_to_dict(cur, row):
    return dict(zip([d.name for d in cur.description], row))


_tables_ensured = False  # DDL solo debe correr una vez por proceso, no en cada request


def _ensure_tables():
    global _tables_ensured
    if _tables_ensured:
        return
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS stock_products (
                    id SERIAL PRIMARY KEY, name TEXT NOT NULL, category TEXT DEFAULT '',
                    unit TEXT DEFAULT 'unidad', current_stock NUMERIC,
                    min_stock NUMERIC DEFAULT 0, cost_per_unit NUMERIC DEFAULT 0,
                    notes TEXT DEFAULT '', is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS stock_movements (
                    id SERIAL PRIMARY KEY,
                    product_id INT REFERENCES stock_products(id),
                    product_name TEXT DEFAULT '', delta NUMERIC NOT NULL,
                    reason TEXT DEFAULT '', booking_ref TEXT DEFAULT '',
                    extra_slug TEXT DEFAULT '', notes TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_movements_product ON stock_movements(product_id);
                CREATE INDEX IF NOT EXISTS idx_movements_booking  ON stock_movements(booking_ref);
                ALTER TABLE all_appointments
                    ADD COLUMN IF NOT EXISTS stock_consumed_at TIMESTAMPTZ;
                -- Unidades de este producto que se descuentan por cada unidad vendida
                -- del extra (p. ej. "Super 8" puede venir en packs de 3 por porción).
                ALTER TABLE stock_products
                    ADD COLUMN IF NOT EXISTS consumption_qty NUMERIC DEFAULT 1;
                -- Columnas absorbidas de la antigua extras_visibility: cada fila de
                -- stock_products es ahora también el extra que ve el cliente.
                -- current_stock=NULL significa "sin control de inventario" (servicio,
                -- disponibilidad ilimitada) en vez de "cero stock".
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS slug TEXT UNIQUE;
                -- "ADD COLUMN IF NOT EXISTS ... UNIQUE" skips the constraint when the
                -- column already existed, and the extras endpoints rely on
                -- ON CONFLICT (slug) — so create the unique index explicitly.
                CREATE UNIQUE INDEX IF NOT EXISTS stock_products_slug_uniq ON stock_products (slug);
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS show_in_booking BOOLEAN NOT NULL DEFAULT FALSE;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 999;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS precio_venta INTEGER;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS description TEXT;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS icon TEXT;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS user_hidden BOOLEAN NOT NULL DEFAULT FALSE;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS name_en TEXT;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS name_pt TEXT;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS description_en TEXT;
                ALTER TABLE stock_products ADD COLUMN IF NOT EXISTS description_pt TEXT;
                ALTER TABLE tabla_catalog_items ADD COLUMN IF NOT EXISTS product_id INTEGER REFERENCES stock_products(id);
            """)
            conn.commit()
    _tables_ensured = True


def _apply_movement(cur, product_id: int, delta: float, reason: str,
                    booking_ref: str = "", extra_slug: str = "", notes: str = ""):
    """Apply delta to stock_products.current_stock and log the movement."""
    cur.execute("SELECT name FROM stock_products WHERE id=%s", (product_id,))
    row = cur.fetchone()
    pname = row[0] if row else ""
    cur.execute(
        "UPDATE stock_products SET current_stock=current_stock+%s, updated_at=NOW() WHERE id=%s",
        (delta, product_id)
    )
    cur.execute(
        """INSERT INTO stock_movements
           (product_id, product_name, delta, reason, booking_ref, extra_slug, notes)
           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (product_id, pname, delta, reason, booking_ref, extra_slug, notes)
    )


def _check_low_stock(conn):
    """Return list of products at or below min_stock.
    Excludes products linked to a deleted/hidden extra so alerts don't keep
    flagging items the user already removed."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT sp.id, sp.name, sp.category, sp.unit, sp.current_stock, sp.min_stock
            FROM stock_products sp
            WHERE sp.is_active AND sp.current_stock <= sp.min_stock AND sp.min_stock > 0
              AND NOT COALESCE(sp.user_hidden, FALSE)
            ORDER BY (sp.current_stock - sp.min_stock), sp.name
        """)
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _send_low_stock_alert(alerts: list):
    try:
        settings = get_settings()
        rows = "".join(f"""
            <tr>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#f1f5f9">{a['name']}</td>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#fbbf24;text-align:center">{a['current_stock']} {a['unit']}</td>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#94a3b8;text-align:center">{a['min_stock']} {a['unit']}</td>
            </tr>""" for a in alerts)
        html = f"""<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="font-family:Arial,sans-serif;background:#0b1120;margin:0;padding:24px">
<div style="background:#131c2e;border-radius:14px;max-width:520px;margin:auto;overflow:hidden">
  <div style="height:4px;background:linear-gradient(90deg,#ef4444,#f59e0b)"></div>
  <div style="padding:22px 26px">
    <h2 style="color:#f87171;margin:0 0 6px">⚠️ Stock bajo mínimo</h2>
    <p style="color:#94a3b8;margin:0 0 18px;font-size:14px">{len(alerts)} producto(s) necesitan reposición</p>
    <table width="100%" cellspacing="0" style="border-collapse:collapse">
      <tr style="background:#1e2d45">
        <th style="padding:8px 10px;text-align:left;color:#64748b;font-size:11px;text-transform:uppercase">Producto</th>
        <th style="padding:8px 10px;color:#64748b;font-size:11px;text-transform:uppercase">Stock actual</th>
        <th style="padding:8px 10px;color:#64748b;font-size:11px;text-transform:uppercase">Mínimo</th>
      </tr>
      {rows}
    </table>
  </div>
  <div style="padding:12px 26px 18px;color:#475569;font-size:12px;border-top:1px solid #1e2d45">
    HotBoat Chile · alerta automática de stock
  </div>
</div></body></html>"""
        from_addr = (settings.resend_from_confirmations or settings.email_from
                     or "reservas@reservas.hotboat.cl")
        result = send_email(
            to=ADMIN_NOTIFICATION_EMAIL,
            subject=f"⚠️ Stock bajo mínimo — {len(alerts)} producto(s)",
            html=html,
            from_address=from_addr,
            trigger="low_stock_alert",
        )
        if result["sent"]:
            logger.info("low_stock_alert sent for %d products", len(alerts))
        else:
            logger.error("low_stock_alert failed: %s", result["reason"])
    except Exception as e:
        logger.error("low_stock_alert failed: %s", e)


# ─────────────────────────── Products CRUD ──────────────────────────────────

class ProductBody(BaseModel):
    name: str
    category: str = ""
    unit: str = "unidad"
    current_stock: float = 0
    min_stock: float = 0
    cost_per_unit: float = 0
    notes: str = ""
    is_active: bool = True
    consumption_qty: float = 1


@stock_router.get("/api/admin/stock/products")
def list_products(only_inventory: bool = False, x_admin_key: str = Header("")):
    """Por defecto devuelve todas las filas (incluye extras tipo-servicio con
    current_stock=NULL) — usado también para cruzar cada extra con su fila de
    stock en el panel de Precios Extras. ?only_inventory=true filtra a solo
    inventario físico real, para la página de Stock del admin."""
    _check_auth(x_admin_key)
    _ensure_tables()
    with get_connection() as conn:
        with conn.cursor() as cur:
            where = "WHERE current_stock IS NOT NULL" if only_inventory else ""
            cur.execute(f"""
                SELECT id, name, category, unit, current_stock, min_stock,
                       cost_per_unit, notes, is_active, updated_at,
                       COALESCE(consumption_qty, 1) AS consumption_qty
                FROM stock_products {where} ORDER BY category, name
            """)
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            for r in rows:
                if r.get("updated_at"):
                    r["updated_at"] = str(r["updated_at"])
            return {"products": rows}


@stock_router.post("/api/admin/stock/products")
def create_product(body: ProductBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Insert with current_stock already set; log it without adding again
            cur.execute(
                """INSERT INTO stock_products
                   (name, category, unit, current_stock, min_stock, cost_per_unit, notes, is_active, consumption_qty)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (body.name, body.category, body.unit, body.current_stock,
                 body.min_stock, body.cost_per_unit, body.notes, body.is_active,
                 body.consumption_qty or 1)
            )
            new_id = cur.fetchone()[0]
            # Only log the movement — do NOT apply delta (stock already set by INSERT)
            if body.current_stock > 0:
                cur.execute(
                    """INSERT INTO stock_movements
                       (product_id, product_name, delta, reason, notes)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (new_id, body.name, body.current_stock, "purchase",
                     "Stock inicial al crear producto")
                )
            conn.commit()
    return {"ok": True, "id": new_id}


@stock_router.put("/api/admin/stock/products/{pid}")
def update_product(pid: int, body: ProductBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Read old stock and name to detect changes
            cur.execute("SELECT current_stock, name FROM stock_products WHERE id=%s", (pid,))
            row = cur.fetchone()
            old_stock = float(row[0]) if row else 0.0
            old_name = row[1] if row else None
            # Update all fields including current_stock
            cur.execute(
                """UPDATE stock_products
                   SET name=%s, category=%s, unit=%s, current_stock=%s, min_stock=%s,
                       cost_per_unit=%s, notes=%s, is_active=%s, consumption_qty=%s, updated_at=NOW()
                   WHERE id=%s""",
                (body.name, body.category, body.unit, body.current_stock,
                 body.min_stock, body.cost_per_unit, body.notes, body.is_active,
                 body.consumption_qty or 1, pid)
            )
            # Cascade name rename to movement history snapshots and tabla catalog
            if old_name and old_name != body.name:
                cur.execute(
                    "UPDATE stock_movements SET product_name = %s WHERE product_id = %s",
                    (body.name, pid)
                )
                cur.execute(
                    "UPDATE tabla_catalog_items SET ingredient = %s WHERE LOWER(ingredient) = LOWER(%s)",
                    (body.name, old_name)
                )
            # Log only if stock actually changed
            delta = round(body.current_stock - old_stock, 4)
            if delta != 0:
                cur.execute(
                    """INSERT INTO stock_movements
                       (product_id, product_name, delta, reason, notes)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (pid, body.name, delta, "manual",
                     "Ajuste manual desde panel de administración")
                )
            conn.commit()
    return {"ok": True}


class MinStockBody(BaseModel):
    min_stock: float = 0


@stock_router.patch("/api/admin/stock/products/{pid}/min")
def update_product_min(pid: int, body: MinStockBody, x_admin_key: str = Header("")):
    """Lightweight update of just the min_stock threshold (no movement logging)."""
    _check_auth(x_admin_key)
    new_min = max(0.0, float(body.min_stock or 0))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE stock_products SET min_stock=%s, updated_at=NOW() WHERE id=%s",
                (new_min, pid),
            )
            conn.commit()
    return {"ok": True, "id": pid, "min_stock": new_min}


class StockSetBody(BaseModel):
    current_stock: float = 0


@stock_router.patch("/api/admin/stock/products/{pid}/stock")
def set_product_stock(pid: int, body: StockSetBody, x_admin_key: str = Header("")):
    """Fija current_stock directamente — SIN registrar movimiento. Para
    correcciones manuales rápidas (recuento físico, error de tipeo, etc.)
    que no deben ensuciar el historial de consumo."""
    _check_auth(x_admin_key)
    new_stock = float(body.current_stock or 0)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE stock_products SET current_stock=%s, updated_at=NOW() WHERE id=%s",
                (new_stock, pid),
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Producto no encontrado")
            conn.commit()
    return {"ok": True, "id": pid, "current_stock": new_stock}


@stock_router.delete("/api/admin/stock/products/{pid}")
def delete_product(pid: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM stock_products WHERE id=%s", (pid,))
            conn.commit()
    return {"ok": True}


@stock_router.post("/api/admin/stock/dedup")
def dedup_products(x_admin_key: str = Header(""), apply: bool = False):
    """Merge duplicate stock_products that share the same name (case-insensitive).

    For each group of duplicates, the keeper is the row with a slug (i.e. the one
    actually wired to a bookable extra — pricing, icon, booking-flow visibility)
    over one without; among rows tied on that, the one with the most stock wins;
    remaining ties go to the lowest id. References in stock_movements and
    tabla_catalog_items are re-pointed to the keeper BEFORE the duplicate rows are
    deleted. Skips any group where more than one row is a live booking extra
    (show_in_booking=TRUE) — those are never auto-merged since deleting one would
    remove it from the customer-facing extras menu; resolve those manually.

    Defaults to a DRY RUN: pass ?apply=true to actually perform the merge.
    Always returns the plan so it can be previewed first.
    """
    _check_auth(x_admin_key)
    plan = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Identify duplicate name groups
            cur.execute("""
                SELECT LOWER(name) AS lname
                FROM stock_products
                GROUP BY LOWER(name)
                HAVING COUNT(*) > 1
            """)
            dup_names = [r[0] for r in cur.fetchall()]

            for lname in dup_names:
                cur.execute(
                    """SELECT id, name, current_stock, show_in_booking
                       FROM stock_products
                       WHERE LOWER(name) = %s
                       ORDER BY (slug IS NOT NULL) DESC, current_stock DESC NULLS LAST, id ASC""",
                    (lname,),
                )
                rows = cur.fetchall()
                if len(rows) < 2:
                    continue
                if any(r[3] for r in rows):
                    continue  # a booking extra is in this group — skip, resolve manually
                keeper_id, keeper_name = rows[0][0], rows[0][1]
                keeper_stock = float(rows[0][2]) if rows[0][2] is not None else None
                dupes = [{"id": r[0], "name": r[1], "stock": (float(r[2]) if r[2] is not None else None)} for r in rows[1:]]
                plan.append({
                    "name": keeper_name,
                    "keeper": {"id": keeper_id, "stock": keeper_stock},
                    "removed": dupes,
                })

                if apply:
                    dupe_ids = [d["id"] for d in dupes]
                    # Re-point all references to the keeper before deleting dupes
                    cur.execute(
                        "UPDATE stock_movements SET product_id=%s WHERE product_id = ANY(%s)",
                        (keeper_id, dupe_ids),
                    )
                    cur.execute(
                        "UPDATE tabla_catalog_items SET product_id=%s WHERE product_id = ANY(%s)",
                        (keeper_id, dupe_ids),
                    )
                    cur.execute(
                        "DELETE FROM stock_products WHERE id = ANY(%s)",
                        (dupe_ids,),
                    )

            if apply:
                conn.commit()

    return {
        "ok": True,
        "applied": apply,
        "groups": len(plan),
        "duplicates_removed": sum(len(g["removed"]) for g in plan),
        "plan": plan,
    }


# ─────────────────────────── Stock adjustment ───────────────────────────────

class AdjustBody(BaseModel):
    product_id: int
    delta: float
    reason: str = "manual"
    notes: str = ""


@stock_router.post("/api/admin/stock/adjust")
def adjust_stock(body: AdjustBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            _apply_movement(cur, body.product_id, body.delta,
                            body.reason, notes=body.notes)
            conn.commit()
        # Check low stock after adjustment
        alerts = _check_low_stock(conn)
    if alerts:
        _send_low_stock_alert(alerts)
    return {"ok": True}


# ─────────────────────────── Booking consumption ────────────────────────────
# Cada extra ES ahora una fila de stock_products (slug + consumption_qty),
# así que ya no existe una "receta" multi-producto por extra (extras_bom) — el
# consumo de un extra normal descuenta directo de su propia fila.

class ConsumeItem(BaseModel):
    extra_slug: str
    quantity: int = 1


class ConsumeBody(BaseModel):
    booking_ref: str
    extras: List[ConsumeItem]
    undo: bool = False   # if True, add stock back (return)


@stock_router.post("/api/admin/stock/consume")
def consume_for_booking(body: ConsumeBody, x_admin_key: str = Header("")):
    """
    Deduct (or return) stock for extras tied to a booking.
    Idempotent: if booking_ref was already consumed, it reverses first then re-applies.
    """
    _check_auth(x_admin_key)
    ref = body.booking_ref
    direction = -1 if not body.undo else 1   # undo=True → return stock

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Remove any previous movements for this booking (full replace strategy)
            cur.execute(
                "SELECT product_id, delta FROM stock_movements WHERE booking_ref=%s",
                (ref,)
            )
            prev = cur.fetchall()
            for product_id, old_delta in prev:
                # Reverse previous movement
                cur.execute(
                    "UPDATE stock_products SET current_stock=current_stock+%s, updated_at=NOW() WHERE id=%s",
                    (-old_delta, product_id)
                )
            cur.execute("DELETE FROM stock_movements WHERE booking_ref=%s", (ref,))

            for item in body.extras:
                # Solo extras con inventario real (current_stock NOT NULL) generan
                # movimiento — los de tipo servicio (disponibilidad ilimitada) no.
                cur.execute(
                    "SELECT id, COALESCE(consumption_qty, 1) FROM stock_products "
                    "WHERE slug=%s AND current_stock IS NOT NULL",
                    (item.extra_slug,)
                )
                row = cur.fetchone()
                if not row:
                    continue
                product_id, cqty = row
                actual_delta = direction * (float(cqty) * item.quantity)
                _apply_movement(cur, product_id, actual_delta, "booking",
                                ref, item.extra_slug,
                                f"Reserva {ref}" + (" (devolución)" if body.undo else ""))

            conn.commit()
        alerts = _check_low_stock(conn)

    if alerts:
        _send_low_stock_alert(alerts)
    return {"ok": True, "reverted_movements": len(prev)}


# ─────────────────────────── Low-stock alerts ───────────────────────────────

@stock_router.get("/api/admin/stock/alerts")
def get_alerts(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        return {"alerts": _check_low_stock(conn)}


@stock_router.get("/api/admin/stock/tabla-pending")
def get_tabla_pending(x_admin_key: str = Header("")):
    """Reservas con tabla pagada sin ingredientes elegidos — ver
    _check_missing_tabla_selection."""
    _check_auth(x_admin_key)
    with get_connection() as conn:
        return {"pending": _check_missing_tabla_selection(conn)}


# ─────────────────────────── Movement history ───────────────────────────────

@stock_router.delete("/api/admin/stock/movements/{movement_id}")
def delete_movement(movement_id: int, x_admin_key: str = Header("")):
    """Elimina un movimiento de stock puntual y revierte su efecto (recupera
    el producto consumido, o vuelve a descontar si era una devolución)."""
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT product_id, delta, product_name FROM stock_movements WHERE id=%s",
                (movement_id,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Movimiento no encontrado")
            product_id, delta, product_name = row
            cur.execute(
                "UPDATE stock_products SET current_stock=current_stock-%s, updated_at=NOW() WHERE id=%s",
                (delta, product_id),
            )
            cur.execute("DELETE FROM stock_movements WHERE id=%s", (movement_id,))
            conn.commit()
    return {"ok": True, "reverted_delta": -float(delta), "product_id": product_id, "product_name": product_name}


@stock_router.get("/api/admin/stock/movements")
def get_movements(product_id: Optional[int] = None, limit: int = 100,
                  x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            if product_id:
                cur.execute("""
                    SELECT id, product_id, product_name, delta, reason,
                           booking_ref, extra_slug, notes, created_at
                    FROM stock_movements WHERE product_id=%s
                    ORDER BY created_at DESC LIMIT %s
                """, (product_id, limit))
            else:
                cur.execute("""
                    SELECT id, product_id, product_name, delta, reason,
                           booking_ref, extra_slug, notes, created_at
                    FROM stock_movements
                    ORDER BY created_at DESC LIMIT %s
                """, (limit,))
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            for r in rows:
                if r.get("created_at"):
                    r["created_at"] = str(r["created_at"])

            # Enriquecer con "Nombre · Fecha" por reserva (también para movimientos viejos)
            refs = sorted({r["booking_ref"] for r in rows if r.get("booking_ref")})
            label_map = {}  # booking_ref -> (nombre, fecha)
            if refs:
                cur.execute(
                    "SELECT source_id, nombre_cliente, fecha FROM all_appointments WHERE source_id = ANY(%s)",
                    (refs,),
                )
                for sid, nm, dt in cur.fetchall():
                    if sid:
                        label_map.setdefault(sid, (nm, dt))
                aa_ref_by_id = {}
                for ref in refs:
                    if ref.startswith("AA-"):
                        try:
                            aa_ref_by_id[int(ref[3:])] = ref
                        except ValueError:
                            pass
                if aa_ref_by_id:
                    cur.execute(
                        "SELECT id, nombre_cliente, fecha FROM all_appointments WHERE id = ANY(%s)",
                        (list(aa_ref_by_id.keys()),),
                    )
                    for _id, nm, dt in cur.fetchall():
                        label_map.setdefault(aa_ref_by_id[_id], (nm, dt))
            for r in rows:
                nm_dt = label_map.get(r.get("booking_ref"))
                if nm_dt and nm_dt[0]:
                    r["reservation"] = f"{nm_dt[0]} · {str(nm_dt[1])[:10]}" if nm_dt[1] else str(nm_dt[0])
                else:
                    r["reservation"] = r.get("booking_ref") or ""
            return {"movements": rows}


# ─────────────────────────── Auto-consume past reservations ─────────────────

def _norm_name(s) -> str:
    """Normaliza un nombre para comparar ignorando tildes, mayúsculas y espacios
    de más. Ej: 'Castañas de Cajú ' y 'castanas de caju' → mismo valor."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.lower().split())


def _booking_paid_tabla(extras_json) -> bool:
    """True si la reserva realmente tiene una tabla de picoteo pagada/incluida
    en sus extras. El cliente puede completar el formulario de selección de
    tabla (queda en tabla_selections) sin que ese extra haya sido pagado ni
    incluido en la reserva final — en ese caso NO se debe descontar stock."""
    import json as _json2
    ej = extras_json
    if isinstance(ej, str):
        try:
            ej = _json2.loads(ej)
        except Exception:
            return False
    if isinstance(ej, dict):
        if any(str(k).startswith("tabla__") for k in ej.keys()):
            return True
        # Flat dict format: {slug: {qty, unit_price, ...}} — happens when the
        # tabla was added as a regular extra (e.g. via the admin's generic
        # extras editor) instead of through the dedicated /tabla/{ref} picker
        # flow, so the key is the plain slug ("tabla_de_picoteo") rather than
        # "tabla__{type}". Same qty>0 + name-match check as the "extras" list
        # branch below, just keyed on the dict key instead of an item's name.
        for k, v in ej.items():
            if str(k).startswith("tabla__") or not isinstance(v, dict):
                continue
            key_name = _norm_name(k)
            if "tabla" not in key_name and "picoteo" not in key_name:
                continue
            qty = v.get("quantity") or v.get("qty") or 1
            try:
                qty = float(qty)
            except (TypeError, ValueError):
                qty = 1
            if qty > 0:
                return True
        items = ej.get("extras") or []
    elif isinstance(ej, list):
        items = ej
    else:
        return False
    for e in items:
        if not isinstance(e, dict):
            continue
        name = _norm_name(e.get("name", ""))
        qty = e.get("quantity") or e.get("qty") or 1
        try:
            qty = float(qty)
        except (TypeError, ValueError):
            qty = 1
        if qty > 0 and ("tabla" in name or "picoteo" in name):
            return True
    return False


def _check_missing_tabla_selection(conn) -> list:
    """Reservas con tabla de picoteo pagada pero sin ingredientes elegidos
    todavía (nadie completó /tabla/{ref} ni el botón "Agregar Tabla" del
    admin) — no hay nada que descontar de stock para esas reservas hasta que
    se complete la selección. Antes esto se perdía en silencio: el job de
    auto-consumo igual marcaba la reserva como resuelta sin descontar nada.

    Filtra específicamente por la key actual 'tabla_de_picoteo' (el único
    slug real del catálogo hoy — ver stock_products) en vez de cualquier
    mención de "tabla"/"picoteo": reservas viejas migradas de booknetic usan
    una key legacy distinta ('tabla_N_personas') que nunca tuvo selección de
    ingredientes porque el picker no existía en ese sistema — no son
    reservas accionables hoy, así que no deben aparecer en esta alerta."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, source_id, fecha, hora, nombre_cliente, extras_json
            FROM all_appointments
            WHERE status IN ('confirmed', 'CONFIRMED', 'pending', 'PENDING')
              AND extras_json ? 'tabla_de_picoteo'
            ORDER BY fecha
        """)
        rows = cur.fetchall()

    pending = []
    with conn.cursor() as cur:
        for (row_id, source_id, fecha, hora, nombre, extras_json) in rows:
            if not _booking_paid_tabla(extras_json):
                continue
            ref = source_id or f"AA-{row_id}"
            cur.execute("SELECT 1 FROM tabla_selections WHERE booking_ref=%s", (ref,))
            if cur.fetchone() is None:
                pending.append({
                    "booking_id": row_id,
                    "booking_ref": ref,
                    "fecha": fecha.isoformat() if fecha else None,
                    "hora": str(hora)[:5] if hora else None,
                    "nombre_cliente": nombre,
                })
    return pending


def _consume_booking_extras(cur, booking_ref: str, extras_json, tabla_selection=None,
                            customer_name=None, booking_date=None):
    """Consume stock for one booking. Returns number of movements applied."""
    import json as _json
    # Etiqueta legible de la reserva para las notas del movimiento: "Nombre · Fecha".
    # Si falta el nombre, cae al código de reserva como respaldo.
    _who  = (str(customer_name).strip() if customer_name else "")
    _when = (str(booking_date)[:10] if booking_date else "")
    _res_label = " · ".join([p for p in (_who, _when) if p]) or booking_ref

    # Parse extras
    if isinstance(extras_json, str):
        try:
            extras_json = _json.loads(extras_json)
        except Exception:
            extras_json = {}
    if not isinstance(extras_json, dict):
        extras_json = {}

    items = []
    extracted_tabla_ingredients = []

    for slug, val in extras_json.items():
        if slug.startswith("tabla__"):
            # Tabla keys are handled via ingredient list, not BOM.
            # If tabla_selections DB lookup failed, fall back to elige_* in the dict.
            if not tabla_selection and isinstance(val, dict):
                elig1 = val.get("elige_1")
                elig2 = val.get("elige_2") or []
                elig3 = val.get("elige_3") or []
                if isinstance(elig2, str):
                    try:
                        elig2 = _json.loads(elig2)
                    except Exception:
                        elig2 = []
                if isinstance(elig3, str):
                    try:
                        elig3 = _json.loads(elig3)
                    except Exception:
                        elig3 = []
                if elig1:
                    extracted_tabla_ingredients.append(elig1)
                extracted_tabla_ingredients.extend([x for x in elig2 if x])
                extracted_tabla_ingredients.extend([x for x in elig3 if x])
            continue  # never add tabla__ to BOM items list

        qty = val
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            qty = 1
        if qty > 0:
            items.append({"extra_slug": slug, "quantity": qty})

    # Use DB-provided list first; fall back to what was embedded in extras_json
    all_tabla_ingredients = tabla_selection or extracted_tabla_ingredients or []

    movements = 0
    unmatched = []  # tabla ingredients that didn't match any stock_products row

    # Pre-load all product names once for close-match suggestions on misses
    all_product_names = []
    norm_to_pid = {}   # nombre normalizado (sin tildes/mayúsculas/espacios) → (product_id, consumption_qty)
    if all_tabla_ingredients:
        cur.execute("SELECT id, name, COALESCE(consumption_qty, 1) FROM stock_products")
        for _pid, _pname, _cqty in cur.fetchall():
            all_product_names.append(_pname)
            norm_to_pid.setdefault(_norm_name(_pname), (_pid, float(_cqty or 1)))

    # Tabla ingredients (chosen by client) — match tolerante a tildes/mayúsculas/espacios
    for ingredient_name in all_tabla_ingredients:
        match = norm_to_pid.get(_norm_name(ingredient_name))
        if match:
            pid, cqty = match
            _apply_movement(cur, pid, -cqty, "booking", booking_ref,
                            _norm_name(ingredient_name), f"Tabla de {_res_label} — {ingredient_name}")
            movements += 1
        else:
            # Name mismatch — log loudly with the closest product name so it's
            # easy to spot (e.g. "Castaña de caju" vs "Castañas de Cajú").
            import difflib
            close = difflib.get_close_matches(ingredient_name, all_product_names, n=1, cutoff=0.6)
            suggestion = close[0] if close else None
            logger.warning(
                "⚠️ Stock NO descontado para reserva %s: ingrediente '%s' no coincide "
                "con ningún producto en stock_products.%s",
                booking_ref, ingredient_name,
                f" ¿Quizás '{suggestion}'?" if suggestion else "",
            )
            unmatched.append({"ingredient": ingredient_name, "suggestion": suggestion})

    # Regular extras — deduct directly from the extra's own stock_products row.
    # Solo los que tienen inventario real (current_stock NOT NULL) generan
    # movimiento — los de tipo servicio (disponibilidad ilimitada) no.
    for item in items:
        cur.execute(
            "SELECT id, COALESCE(consumption_qty, 1) FROM stock_products "
            "WHERE slug=%s AND current_stock IS NOT NULL",
            (item["extra_slug"],)
        )
        row = cur.fetchone()
        if not row:
            continue
        product_id, cqty = row
        _apply_movement(cur, product_id, -(float(cqty) * item["quantity"]),
                        "booking", booking_ref, item["extra_slug"],
                        f"Reserva {_res_label} — {item['extra_slug']}")
        movements += 1
    return movements, unmatched


# A HotBoat trip lasts 2 hours; stock is consumed once the trip has ended.
TRIP_DURATION_HOURS = 2


def auto_consume_past_bookings() -> dict:
    """
    Deduct stock for confirmed/pending reservations that have ALREADY FINISHED
    (booking date + time + trip duration is in the past, Chile time) and whose
    stock has not been consumed yet.
    Called on startup and every ~15 min by the background scheduler, so a tabla
    is discounted shortly after that customer's reservation ends.
    Returns a summary dict.
    """
    import json as _json
    from datetime import datetime, time as _time, timedelta
    from zoneinfo import ZoneInfo

    CHILE_TZ = ZoneInfo("America/Santiago")
    now_chile = datetime.now(CHILE_TZ)
    today = now_chile.date().isoformat()
    consumed = []
    skipped = []
    not_finished = []
    unmatched_ingredients = []
    missing_tabla_selection = []

    def _has_finished(fecha_val, hora_val) -> bool:
        """True if booking date+time+duration is already in the past (Chile)."""
        if fecha_val is None:
            return False
        # Parse date
        try:
            d = fecha_val if hasattr(fecha_val, "year") else datetime.fromisoformat(str(fecha_val)).date()
        except Exception:
            return False
        # Parse time (default to end-of-day if missing, so it only fires next day)
        if hora_val is None:
            t = _time(23, 59)
        elif hasattr(hora_val, "hour"):
            t = hora_val
        else:
            try:
                parts = str(hora_val).split(":")
                t = _time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
            except Exception:
                t = _time(23, 59)
        start_dt = datetime.combine(d, t).replace(tzinfo=CHILE_TZ)
        end_dt = start_dt + timedelta(hours=TRIP_DURATION_HOURS)
        return now_chile >= end_dt

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                # all_appointments: single source of truth for all reservations
                cur.execute("""
                    SELECT id, source_id, fecha, hora, extras_json, stock_consumed_at, nombre_cliente
                    FROM all_appointments
                    WHERE fecha <= %s
                      AND status IN ('confirmed', 'CONFIRMED', 'pending', 'PENDING')
                      AND stock_consumed_at IS NULL
                """, (today,))
                all_rows = cur.fetchall()

            processed_refs = set()

            for table_name, rows in [("all_appointments", all_rows)]:
                for (row_id, source_id, fecha, hora, extras_json, _, customer_name) in rows:
                    ref = source_id or f"AA-{row_id}"
                    if ref in processed_refs:
                        continue
                    processed_refs.add(ref)

                    # Only consume once the reservation has actually ended
                    if not _has_finished(fecha, hora):
                        not_finished.append(ref)
                        continue

                    # Check if already consumed (via stock_movements)
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COUNT(*) FROM stock_movements WHERE booking_ref=%s AND reason='booking'",
                            (ref,)
                        )
                        already = cur.fetchone()[0]
                        if already > 0:
                            # Mark as consumed so we don't check again
                            cur.execute(
                                f"UPDATE {table_name} SET stock_consumed_at=NOW() WHERE id=%s",
                                (row_id,)
                            )
                            conn.commit()
                            skipped.append(ref)
                            continue

                        # Check for tabla selection — pero solo si la tabla fue
                        # realmente pagada/incluida en la reserva (el cliente puede
                        # haber llenado el formulario sin que se haya cobrado).
                        tabla_ingredients = []
                        if _booking_paid_tabla(extras_json):
                            cur.execute(
                                "SELECT tabla_type, elige_1, elige_2, elige_3 FROM tabla_selections WHERE booking_ref=%s",
                                (ref,)
                            )
                            tabla_row = cur.fetchone()
                            if tabla_row:
                                tabla_type, elige_1, elige_2, elige_3 = tabla_row
                                if elige_1:
                                    tabla_ingredients.append(elige_1)
                                if elige_2:
                                    try:
                                        elige_2 = _json.loads(elige_2) if isinstance(elige_2, str) else elige_2
                                    except Exception:
                                        elige_2 = []
                                    tabla_ingredients.extend(elige_2)
                                if elige_3:
                                    try:
                                        elige_3 = _json.loads(elige_3) if isinstance(elige_3, str) else elige_3
                                    except Exception:
                                        elige_3 = []
                                    tabla_ingredients.extend(elige_3)
                                # Snapshot exactly this selection into extras_json —
                                # it's what's about to be deducted from stock, so the
                                # reservation summary must show these same ingredients
                                # even if the client later resubmits a different
                                # (never-consumed) pick via /tabla/{ref}.
                                from app.booking.admin_router import write_tabla_extra
                                write_tabla_extra(cur, row_id, tabla_type, elige_1,
                                                   elige_2 if isinstance(elige_2, list) else [],
                                                   elige_3 if isinstance(elige_3, list) else [])
                            else:
                                # Tabla paid but nobody ever picked ingredients
                                # (e.g. added via the generic extras search
                                # instead of "Agregar Tabla") — flag it loudly
                                # instead of silently marking this booking
                                # resolved with nothing deducted for the tabla.
                                logger.warning(
                                    "⚠️ Tabla pagada sin ingredientes elegidos para reserva %s (%s) — "
                                    "usa 'Agregar Tabla' en la reserva y luego 'Re-descontar una reserva'.",
                                    ref, customer_name,
                                )
                                missing_tabla_selection.append({"booking_ref": ref, "customer_name": customer_name})

                        mvts, unmatched = _consume_booking_extras(cur, ref, extras_json, tabla_ingredients or None, customer_name, fecha)
                        if unmatched:
                            for u in unmatched:
                                unmatched_ingredients.append({"booking_ref": ref, **u})

                        # Mark as consumed
                        cur.execute(
                            f"UPDATE {table_name} SET stock_consumed_at=NOW() WHERE id=%s",
                            (row_id,)
                        )
                        conn.commit()

                        if mvts > 0:
                            consumed.append(ref)
                        else:
                            skipped.append(ref)

            alerts = _check_low_stock(conn)

        # Low-stock alert is NOT sent here; it's sent by the scheduler
        # only at 09:00 and 21:00 to avoid flooding the inbox every 15 min.
        if unmatched_ingredients:
            logger.warning(
                "⚠️ %d ingrediente(s) de tabla sin descontar por nombre que no coincide: %s",
                len(unmatched_ingredients), unmatched_ingredients
            )

        logger.info(
            "Stock auto-consume: %d consumed, %d skipped (no BOM), %d not finished yet, "
            "%d unmatched, %d missing tabla selection",
            len(consumed), len(skipped), len(not_finished), len(unmatched_ingredients),
            len(missing_tabla_selection)
        )
        return {
            "consumed": consumed,
            "skipped": skipped,
            "not_finished": not_finished,
            "unmatched_ingredients": unmatched_ingredients,
            "missing_tabla_selection": missing_tabla_selection,
            "low_stock_alerts": alerts,
        }

    except Exception as e:
        logger.error("auto_consume_past_bookings error: %s", e)
        return {"error": str(e), "consumed": [], "skipped": [], "low_stock_alerts": []}


_CONFIRMED = ('confirmed', 'paid', 'aprobado', 'CONFIRMED')


def check_and_alert_tabla_ingredients(send_email_alert: bool = True) -> dict:
    """
    Look at today's confirmed tabla bookings and alert if any ingredient
    is short. Called at 09:00 each morning so there's time to restock.
    send_email_alert=False lets a caller (the morning digest) read the
    shortfalls without triggering this function's own standalone email.
    """
    import json as _json
    from datetime import date

    today = date.today().isoformat()
    needed: dict[str, int] = {}   # ingredient_lower → total units needed today
    booking_count = 0

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT aa.id, aa.source_id, aa.extras_json,
                       ts.elige_1, ts.elige_2, ts.elige_3
                FROM all_appointments aa
                LEFT JOIN tabla_selections ts
                    ON ts.booking_ref = COALESCE(aa.source_id, 'AA-' || aa.id::text)
                WHERE aa.fecha = %s
                  AND aa.status = ANY(%s)
            """, (today, list(_CONFIRMED)))
            rows = cur.fetchall()

        for row_id, source_id, extras_json, elig1, elig2, elig3 in rows:
            ingredients = []

            # Primary: tabla_selections
            if elig1:
                ingredients.append(elig1)
            for field in (elig2, elig3):
                if field:
                    try:
                        parsed = _json.loads(field) if isinstance(field, str) else field
                        ingredients.extend([x for x in parsed if x])
                    except Exception:
                        pass

            # Fallback: elige_* embedded in extras_json["tabla__*"]
            if not ingredients and isinstance(extras_json, dict):
                for slug, val in extras_json.items():
                    if slug.startswith("tabla__") and isinstance(val, dict):
                        if val.get("elige_1"):
                            ingredients.append(val["elige_1"])
                        for fn in ("elige_2", "elige_3"):
                            fv = val.get(fn) or []
                            if isinstance(fv, str):
                                try:
                                    fv = _json.loads(fv)
                                except Exception:
                                    fv = []
                            ingredients.extend([x for x in fv if x])

            if ingredients:
                booking_count += 1
                for name in ingredients:
                    key = name.lower()
                    needed[key] = needed.get(key, 0) + 1

    if not needed:
        logger.info("Tabla ingredient check: no tablas today")
        return {"bookings_with_tabla": 0, "shortfalls": []}

    shortfalls = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            for name_lower, qty_needed in needed.items():
                cur.execute(
                    "SELECT name, current_stock, unit FROM stock_products WHERE LOWER(name)=%s LIMIT 1",
                    (name_lower,)
                )
                sp = cur.fetchone()
                current = sp[1] if sp else 0
                if current is None:
                    current = 0
                if current < qty_needed:
                    shortfalls.append({
                        "ingredient": sp[0] if sp else name_lower,
                        "needed":     qty_needed,
                        "current":    current,
                        "unit":       sp[2] if sp else "",
                        "falta":      qty_needed - current,
                    })

    if shortfalls:
        if send_email_alert:
            _send_tabla_shortfall_alert(shortfalls, booking_count, today)
    else:
        logger.info("Tabla ingredient check: all OK for %d bookings", booking_count)

    return {"bookings_with_tabla": booking_count, "shortfalls": shortfalls}


def _send_tabla_shortfall_alert(shortfalls: list, booking_count: int, today: str):
    try:
        settings = get_settings()
        rows_html = "".join(f"""
            <tr>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#f1f5f9">{s['ingredient']}</td>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#fbbf24;text-align:center">{s['current']} {s['unit']}</td>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#94a3b8;text-align:center">{s['needed']} {s['unit']}</td>
              <td style="padding:8px 10px;border-bottom:1px solid #1e2d45;color:#f87171;text-align:center;font-weight:700">-{s['falta']} {s['unit']}</td>
            </tr>""" for s in shortfalls)
        html = f"""<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="font-family:Arial,sans-serif;background:#0b1120;margin:0;padding:24px">
<div style="background:#131c2e;border-radius:14px;max-width:560px;margin:auto;overflow:hidden">
  <div style="height:4px;background:linear-gradient(90deg,#f59e0b,#ef4444)"></div>
  <div style="padding:22px 26px">
    <h2 style="color:#fbbf24;margin:0 0 4px">🥗 Ingredientes insuficientes para tablas de hoy</h2>
    <p style="color:#94a3b8;margin:0 0 18px;font-size:14px">
      {today} · {booking_count} reserva(s) con tabla · {len(shortfalls)} ingrediente(s) con stock insuficiente
    </p>
    <table width="100%" cellspacing="0" style="border-collapse:collapse">
      <tr style="background:#1e2d45">
        <th style="padding:8px 10px;text-align:left;color:#64748b;font-size:11px;text-transform:uppercase">Ingrediente</th>
        <th style="padding:8px 10px;color:#64748b;font-size:11px;text-transform:uppercase">Stock</th>
        <th style="padding:8px 10px;color:#64748b;font-size:11px;text-transform:uppercase">Necesario</th>
        <th style="padding:8px 10px;color:#64748b;font-size:11px;text-transform:uppercase">Falta</th>
      </tr>
      {rows_html}
    </table>
  </div>
  <div style="padding:12px 26px 18px;color:#475569;font-size:12px;border-top:1px solid #1e2d45">
    HotBoat Chile · alerta automática de stock
  </div>
</div></body></html>"""
        from_addr = (settings.resend_from_confirmations or settings.email_from
                     or "reservas@reservas.hotboat.cl")
        result = send_email(
            to=ADMIN_NOTIFICATION_EMAIL,
            subject=f"🥗 Faltan ingredientes para tablas de hoy ({today})",
            html=html,
            from_address=from_addr,
            trigger="tabla_shortfall_alert",
        )
        if result["sent"]:
            logger.info("Tabla shortfall alert sent: %d shortfalls for %s", len(shortfalls), today)
        else:
            logger.error("Tabla shortfall alert failed: %s", result["reason"])
    except Exception as e:
        logger.error("Tabla shortfall alert failed: %s", e)


@stock_router.post("/api/admin/stock/auto-consume-past")
def trigger_auto_consume(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    return auto_consume_past_bookings()


@stock_router.post("/api/admin/stock/reconsume/{booking_ref:path}")
def reconsume_booking(booking_ref: str, x_admin_key: str = Header("")):
    """Fuerza el re-descuento de stock de UNA reserva (tabla + extras).

    Revierte cualquier movimiento previo de esa reserva (devuelve el stock) y
    vuelve a descontar con la lógica completa (incluye matching tolerante de
    ingredientes). Útil cuando una reserva quedó marcada como consumida pero
    en realidad no descontó (p. ej. nombres que no calzaban antes del fix).
    """
    _check_auth(x_admin_key)
    import json as _json
    ref = (booking_ref or "").strip()
    if not ref:
        raise HTTPException(400, "booking_ref requerido")

    with get_connection() as conn:
        with conn.cursor() as cur:
            found_table = found_id = customer_name = extras_json = booking_date = None
            cur.execute(
                "SELECT id, nombre_cliente, extras_json, fecha FROM all_appointments "
                "WHERE source_id=%s OR id::text=%s ORDER BY id LIMIT 1",
                (ref, ref.replace("AA-", "").lstrip("0") or "0"),
            )
            r = cur.fetchone()
            if r:
                found_table, found_id, customer_name, extras_json, booking_date = "all_appointments", r[0], r[1], r[2], r[3]
            if not found_table:
                raise HTTPException(404, f"Reserva {ref!r} no encontrada")

            # 1) Revertir movimientos previos (devolver stock) e idempotencia
            cur.execute("SELECT product_id, delta FROM stock_movements WHERE booking_ref=%s", (ref,))
            prev = cur.fetchall()
            for product_id, old_delta in prev:
                cur.execute(
                    "UPDATE stock_products SET current_stock=current_stock-%s, updated_at=NOW() WHERE id=%s",
                    (old_delta, product_id),
                )
            reverted = len(prev)
            cur.execute("DELETE FROM stock_movements WHERE booking_ref=%s", (ref,))

            # 2) Ingredientes de la tabla — solo si realmente fue pagada/incluida
            tabla_ingredients = []
            if _booking_paid_tabla(extras_json):
                cur.execute("SELECT tabla_type, elige_1, elige_2, elige_3 FROM tabla_selections WHERE booking_ref=%s", (ref,))
                tr = cur.fetchone()
                if tr:
                    t_type, e1, e2, e3 = tr
                    if e1:
                        tabla_ingredients.append(e1)
                    parsed = {}
                    for name, fld in (("elige_2", e2), ("elige_3", e3)):
                        val = []
                        if fld:
                            try:
                                val = _json.loads(fld) if isinstance(fld, str) else fld
                            except Exception:
                                val = []
                        parsed[name] = val if isinstance(val, list) else []
                        tabla_ingredients.extend(parsed[name])
                    # Snapshot this selection into extras_json — see write_tabla_extra
                    # in admin_router.py for why this must match what's deducted.
                    from app.booking.admin_router import write_tabla_extra
                    write_tabla_extra(cur, found_id, t_type, e1, parsed["elige_2"], parsed["elige_3"])

            # 3) Re-descontar con la lógica completa (tabla + extras BOM)
            mvts, unmatched = _consume_booking_extras(cur, ref, extras_json, tabla_ingredients or None, customer_name, booking_date)

            # 4) Marcar como consumida
            cur.execute(f"UPDATE {found_table} SET stock_consumed_at=NOW() WHERE id=%s", (found_id,))
            conn.commit()

    return {
        "booking_ref": ref,
        "customer_name": customer_name,
        "reverted_movements": reverted,
        "applied_movements": mvts,
        "unmatched_ingredients": unmatched,
    }


@stock_router.post("/api/admin/stock/check-tabla-ingredients")
def trigger_tabla_check(x_admin_key: str = Header("")):
    """Manual trigger for the morning tabla ingredient check."""
    _check_auth(x_admin_key)
    return check_and_alert_tabla_ingredients()


@stock_router.get("/api/admin/stock/debug-booking/{booking_ref}")
def debug_booking_stock(booking_ref: str, x_admin_key: str = Header("")):
    """Dry-run: show what stock movements would be applied for one booking."""
    _check_auth(x_admin_key)
    import json as _json

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Fetch booking from all_appointments
            cur.execute("""
                SELECT id, source_id, nombre_cliente, fecha, status, extras_json,
                       stock_consumed_at
                FROM all_appointments
                WHERE (source_id = %s OR id::text = %s)
                ORDER BY id LIMIT 1
            """, (booking_ref, booking_ref.replace("AA-", "").lstrip("0") or "0"))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, f"Booking {booking_ref!r} not found")

            row_id, source_id, cliente, fecha, status, extras_json, consumed_at = row
            ref = source_id or f"AA-{row_id}"

            ej = extras_json
            if isinstance(ej, str):
                try:
                    ej = _json.loads(ej)
                except Exception:
                    ej = {}
            if not isinstance(ej, dict):
                ej = {}

            # Check tabla_selections
            cur.execute(
                "SELECT elige_1, elige_2, elige_3 FROM tabla_selections WHERE booking_ref=%s",
                (ref,)
            )
            tabla_row = cur.fetchone()
            tabla_ingredients_db = []
            if tabla_row:
                elig1, elig2, elig3 = tabla_row
                if elig1:
                    tabla_ingredients_db.append(elig1)
                for field in (elig2, elig3):
                    if field:
                        try:
                            tabla_ingredients_db.extend(
                                _json.loads(field) if isinstance(field, str) else field
                            )
                        except Exception:
                            pass

            # Extract from extras_json as fallback
            tabla_ingredients_json = []
            tabla_keys = []
            for slug, val in ej.items():
                if slug.startswith("tabla__") and isinstance(val, dict):
                    tabla_keys.append(slug)
                    for field_name in ("elige_1", "elige_2", "elige_3"):
                        fv = val.get(field_name) or []
                        if isinstance(fv, str) and field_name != "elige_1":
                            try:
                                fv = _json.loads(fv)
                            except Exception:
                                fv = []
                        if isinstance(fv, str):
                            fv = [fv]
                        tabla_ingredients_json.extend([x for x in fv if x])

            all_ingredients = tabla_ingredients_db or tabla_ingredients_json

            # Check which ingredients have stock products
            ingredient_results = []
            for name in all_ingredients:
                cur.execute(
                    "SELECT id, name, current_stock FROM stock_products WHERE LOWER(name)=%s LIMIT 1",
                    (name.lower(),)
                )
                sp = cur.fetchone()
                ingredient_results.append({
                    "ingredient": name,
                    "stock_product_found": sp is not None,
                    "stock_product_id": sp[0] if sp else None,
                    "stock_product_name": sp[1] if sp else None,
                    "current_stock": sp[2] if sp else None,
                    "would_deduct": sp is not None,
                })

            # Check regular extras against their own stock_products row
            bom_results = []
            for slug, val in ej.items():
                if slug.startswith("tabla__"):
                    continue
                cur.execute(
                    "SELECT id, COALESCE(consumption_qty, 1) FROM stock_products WHERE slug=%s",
                    (slug,)
                )
                sp_row = cur.fetchone()
                bom_results.append({
                    "extra_slug": slug,
                    "bom_found": sp_row is not None,
                    "bom_products": [{"product_id": sp_row[0], "qty": sp_row[1]}] if sp_row else [],
                })

            already_consumed_count = 0
            cur.execute(
                "SELECT COUNT(*) FROM stock_movements WHERE booking_ref=%s AND reason='booking'",
                (ref,)
            )
            already_consumed_count = cur.fetchone()[0]

    return {
        "booking_ref": ref,
        "cliente": cliente,
        "fecha": str(fecha),
        "status": status,
        "already_consumed": already_consumed_count > 0,
        "consumed_at": str(consumed_at) if consumed_at else None,
        "tabla_keys_in_extras_json": tabla_keys,
        "tabla_ingredients_from_db": tabla_ingredients_db,
        "tabla_ingredients_from_json": tabla_ingredients_json,
        "ingredients_used": all_ingredients,
        "ingredient_stock_check": ingredient_results,
        "regular_extras_stock": bom_results,
        "verdict": (
            "OK — se descontaría el stock de los ingredientes encontrados"
            if any(r["would_deduct"] for r in ingredient_results)
            else ("SIN TABLA en extras_json ni en tabla_selections"
                  if not all_ingredients
                  else "PROBLEMA — ingredientes encontrados pero ninguno tiene stock_product coincidente")
        ),
    }
