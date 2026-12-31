"""Client-facing + admin endpoints for tabla (food board) feature."""
import json as _json
import logging
import os
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

logger = logging.getLogger(__name__)
tabla_router = APIRouter()

TABLA_HTML_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "tabla.html")

TABLA_CATALOG = {
    "salada": {
        "label": "Tabla Salada",
        "emoji": "🧀",
        "tier1": ["Aceitunas drvillanas 200gr", "Hummus Buka 220g", "Papas Lay's 150g"],
        "tier2": ["Jamón serrano", "Salame premium", "Castañas de Cajú", "Cranberries 150gr",
                  "Pepinillos 200gr", "Queso crema + soya y sésamo", "Grisines"],
        "tier3": ["Maní 150gr", "Crackers 90gr", "Super 8", "Galletas obsesión"],
    },
    "dulce": {
        "label": "Tabla Dulce",
        "emoji": "🍫",
        "tier1": ["Chocolate sahnenuss 90gr"],
        "tier2": ["Queso crema + mermelada pimentón", "Galletas Chip Choco 150gr"],
        "tier3": ["Alfajor entrelagos", "Super 8", "Galletas obsesión"],
    },
    "arma": {
        "label": "Arma tu Tabla",
        "emoji": "🎨",
        "tier1": ["Aceitunas sevillanas 200gr", "Hummus Buka 220g", "Papas Lay's 150g",
                  "Chocolate sahnenuss 90gr"],
        "tier2": ["Salame premium", "Castañas de Cajú", "Cranberries 150gr", "Pepinillos 200gr",
                  "Queso crema + mermelada pimentón", "Queso crema + soya y sésamo", "Grisines 120gr"],
        "tier3": ["Chocolate vegano 140gr", "Maní 150gr", "Alfajor entrelagos",
                  "Crackers 90gr", "Super 8", "Galletas obsesión"],
    },
    "vegana": {
        "label": "Tabla Vegana",
        "emoji": "🥑",
        "tier1": ["Aceitunas sevillanas 200gr", "Hummus Buka 220g"],
        "tier2": ["Castañas de Cajú", "Cranberries 150gr", "Pepinillos 200gr", "Grisines 120gr"],
        "tier3": ["Chocolate vegano 140gr", "Maní 150gr", "Crackers 90gr"],
    },
}

DEFAULT_PRICE = 25000


def _get_tabla_price() -> int:
    """Precio de la tabla = precio del extra 'tabla de picoteo' configurado en la
    app (stock_products.precio_venta, vía su slug). Cae a DEFAULT_PRICE si no está."""
    try:
        from app.db.connection import get_connection
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT precio_venta FROM stock_products
                       WHERE slug = 'tabla_de_picoteo'
                         AND precio_venta IS NOT NULL AND precio_venta > 0
                       LIMIT 1"""
                )
                row = cur.fetchone()
                if row and row[0]:
                    return int(row[0])
    except Exception:
        pass
    return DEFAULT_PRICE

# All unique ingredients across all tabla types with their purchase cost (CLP)
# Prices from supplier catalog. show_in_booking=False so they don't appear
# in the regular booking extras dropdown — only used in tabla flow + stock.
_TABLA_INGREDIENTS = [
    ("Aceitunas drvillanas 200gr",          3090, "🫒"),
    ("Aceitunas sevillanas 200gr",          3090, "🫒"),
    ("Hummus Buka 220g",                    2595, "🥙"),
    ("Papas Lay's 150g",                    2499, "🍟"),
    ("Galletas Chip Choco 150gr",           2599, "🍪"),
    ("Chocolate sahnenuss 90gr",            2495, "🍫"),
    ("Jamón serrano",                       2100, "🥩"),
    ("Salame premium",                      2100, "🍖"),
    ("Castañas de Cajú",                     2100, "🥜"),
    ("Queso crema + mermelada pimentón",    2000, "🧀"),
    ("Cranberries 150gr",                   1990, "🫐"),
    ("Pepinillos 200gr",                    1799, "🥒"),
    ("Queso crema + soya y sésamo",         1750, "🧀"),
    ("Grisines",                            1690, "🥖"),
    ("Grisines 120gr",                      1690, "🥖"),
    ("Chocolate vegano 140gr",              1248, "🍫"),
    ("Maní 150gr",                           999, "🥜"),
    ("Galletas obsesión",                    999, "🍪"),
    ("Alfajor entrelagos",                   998, "🍬"),
    ("Crackers 90gr",                        799, "🍘"),
    ("Super 8",                              399, "🍫"),
]


def _ensure_tabla_table() -> None:
    """Create tabla_selections table if it doesn't exist yet (idempotent)."""
    from app.db.connection import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tabla_selections (
                  id           SERIAL PRIMARY KEY,
                  booking_ref  VARCHAR(50) UNIQUE NOT NULL,
                  tabla_type   VARCHAR(50),
                  elige_1      TEXT,
                  elige_2      JSONB DEFAULT '[]',
                  elige_3      JSONB DEFAULT '[]',
                  completed_at TIMESTAMP WITH TIME ZONE,
                  created_at   TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_tabla_booking_ref ON tabla_selections(booking_ref);
            """)
            conn.commit()


def _ensure_catalog_table() -> None:
    """Create tabla_catalog_items table if not exists (idempotent)."""
    from app.db.connection import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tabla_catalog_items (
                  id          SERIAL PRIMARY KEY,
                  tabla_type  VARCHAR(50) NOT NULL,
                  tier        INTEGER NOT NULL CHECK (tier IN (1, 2, 3)),
                  ingredient  TEXT NOT NULL,
                  sort_order  INTEGER DEFAULT 0,
                  product_id  INTEGER REFERENCES stock_products(id),
                  UNIQUE (tabla_type, tier, ingredient)
                );
                CREATE INDEX IF NOT EXISTS idx_tci_type ON tabla_catalog_items(tabla_type, tier);

                -- Tombstones: ingredients deliberately removed by the admin.
                -- _seed_catalog_defaults() consults this so deleted ingredients
                -- are not re-inserted from the hardcoded TABLA_CATALOG on restart.
                CREATE TABLE IF NOT EXISTS tabla_catalog_deletions (
                  tabla_type  VARCHAR(50) NOT NULL,
                  tier        INTEGER NOT NULL,
                  ingredient_lower TEXT NOT NULL,
                  deleted_at  TIMESTAMPTZ DEFAULT NOW(),
                  PRIMARY KEY (tabla_type, tier, ingredient_lower)
                );
            """)
            conn.commit()


def _seed_catalog_defaults() -> None:
    """Seed the DB catalog from hardcoded TABLA_CATALOG defaults.
    Runs a name-normalization migration first so any renamed ingredients
    are kept in sync before seeding new rows."""
    from app.db.connection import get_connection

    # Canonical renames: any old variant → current name.
    # Applied to both tabla_catalog_items and stock_products so the names
    # stay in sync regardless of what was typed in the admin panel.
    RENAMES = {
        "cajú premium":       "Castañas de Cajú",
        "caju premium":       "Castañas de Cajú",
        "castaña de caju":    "Castañas de Cajú",
        "castaña de cajú":    "Castañas de Cajú",
        "castañas de caju":   "Castañas de Cajú",
        "castaña de cahu":    "Castañas de Cajú",
        "castañas de cahu":   "Castañas de Cajú",
        "castaña de kahoot":  "Castañas de Cajú",
        "castañas de kahoot": "Castañas de Cajú",
    }

    rows = []
    for t_type, cat in TABLA_CATALOG.items():
        for tier_num, key in ((1, "tier1"), (2, "tier2"), (3, "tier3")):
            for i, ing in enumerate(cat[key]):
                rows.append((t_type, tier_num, ing, i))

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Apply renames to keep both tables consistent
            for old_lower, new_name in RENAMES.items():
                cur.execute(
                    "UPDATE tabla_catalog_items SET ingredient = %s"
                    " WHERE LOWER(ingredient) = %s AND ingredient != %s",
                    (new_name, old_lower, new_name),
                )
                cur.execute(
                    "UPDATE stock_products SET name = %s, updated_at = NOW()"
                    " WHERE LOWER(name) = %s AND name != %s",
                    (new_name, old_lower, new_name),
                )

            # Load admin deletions so we don't re-seed removed ingredients
            cur.execute(
                "SELECT tabla_type, tier, ingredient_lower FROM tabla_catalog_deletions"
            )
            deleted = {(r[0], r[1], r[2]) for r in cur.fetchall()}

            # name -> stock_products.id, to keep the product_id FK in sync
            cur.execute("SELECT id, name FROM stock_products")
            name_to_pid = {}
            for pid, pname in cur.fetchall():
                name_to_pid.setdefault((pname or "").lower(), pid)

            # Seed canonical names, skipping anything the admin deleted
            for t_type, tier_num, ing, sort_order in rows:
                if (t_type, tier_num, ing.lower()) in deleted:
                    continue
                cur.execute(
                    """INSERT INTO tabla_catalog_items (tabla_type, tier, ingredient, sort_order, product_id)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (tabla_type, tier, ingredient) DO UPDATE
                           SET sort_order = EXCLUDED.sort_order,
                               product_id = COALESCE(tabla_catalog_items.product_id, EXCLUDED.product_id)""",
                    (t_type, tier_num, ing, sort_order, name_to_pid.get(ing.lower())),
                )
        conn.commit()


def _out_of_stock_ingredients() -> set:
    """Return a set of lowercased ingredient names that are out of stock across
    ALL matching stock products. Matching mirrors the deduction logic, which
    looks up stock_products by LOWER(name). When duplicate products share a
    name, the ingredient is considered out of stock only if every duplicate is
    depleted (MAX current_stock <= 0) — so a name with stock in any row stays."""
    from app.db.connection import get_connection

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT LOWER(name)
                    FROM stock_products
                    GROUP BY LOWER(name)
                    HAVING MAX(current_stock) <= 0
                """)
                return {r[0] for r in cur.fetchall()}
    except Exception as e:
        logger.warning("_out_of_stock_ingredients skipped: %s", e)
        return set()


def _filter_catalog_by_stock(catalog: dict) -> dict:
    """Remove ingredients whose linked stock product is out of stock.
    Builds fresh lists to avoid mutating TABLA_CATALOG defaults."""
    out = _out_of_stock_ingredients()
    if not out:
        return catalog
    result = {}
    for t_type, cat in catalog.items():
        new_cat = {**cat}
        for key in ("tier1", "tier2", "tier3"):
            if key in new_cat:
                new_cat[key] = [ing for ing in new_cat[key] if ing.lower() not in out]
        result[t_type] = new_cat
    return result


def _get_catalog_from_db(filter_stock: bool = True) -> dict:
    """Return catalog in same format as TABLA_CATALOG, reading from DB.
    Falls back to hardcoded TABLA_CATALOG if DB not ready or empty.
    When filter_stock=True (default), ingredients whose linked stock product is
    at 0 are removed so out-of-stock items don't appear in the tabla picker."""
    from app.db.connection import get_connection

    catalog = None
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT tabla_type, tier, ingredient FROM tabla_catalog_items ORDER BY tabla_type, tier, sort_order, ingredient"
                )
                rows = cur.fetchall()
        if rows:
            catalog = {k: {**v, "tier1": [], "tier2": [], "tier3": []} for k, v in TABLA_CATALOG.items()}
            for t_type, tier_num, ing in rows:
                if t_type in catalog:
                    catalog[t_type][f"tier{tier_num}"].append(ing)
    except Exception as e:
        logger.warning("_get_catalog_from_db fallback to hardcoded: %s", e)

    if catalog is None:
        # DB table empty or unavailable — use hardcoded defaults so the picker always works
        catalog = {k: {**v} for k, v in TABLA_CATALOG.items()}

    if filter_stock:
        catalog = _filter_catalog_by_stock(catalog)
    return catalog


def _seed_tabla_products() -> None:
    """Ensure each tabla ingredient exists as a stock_products row, hidden from
    the regular booking extras dropdown (show_in_booking=False) but tagged with
    a cost/icon/slug so it participates in low-stock tracking. Matches an
    existing row by name first so it's reused instead of creating a duplicate
    physical product; never overwrites current_stock or an admin-edited
    icon/cost. Also seeds the master 'Tabla de picoteo' booking extra."""
    from app.db.connection import get_connection
    from app.booking.stock_router import _ensure_tables as _ensure_stock_tables
    from app.booking.admin_router import _slugify_extra

    _ensure_stock_tables()

    with get_connection() as conn:
        with conn.cursor() as cur:
            for name, cost, icon in _TABLA_INGREDIENTS:
                cur.execute("SELECT id, slug FROM stock_products WHERE LOWER(name)=%s LIMIT 1", (name.lower(),))
                row = cur.fetchone()
                if row:
                    pid, existing_slug = row
                    cur.execute(
                        """UPDATE stock_products
                           SET slug = COALESCE(slug, %s),
                               cost_per_unit = COALESCE(NULLIF(cost_per_unit, 0), %s),
                               icon = COALESCE(NULLIF(icon, ''), %s)
                           WHERE id = %s""",
                        (_slugify_extra(name), cost, icon, pid),
                    )
                else:
                    cur.execute(
                        """INSERT INTO stock_products
                               (name, category, unit, current_stock, min_stock, cost_per_unit,
                                notes, is_active, consumption_qty, slug, show_in_booking, sort_order)
                           VALUES (%s, 'Tablas', 'unidad', 0, 0, %s, '', TRUE, 1, %s, FALSE, 900)
                           ON CONFLICT (slug) DO NOTHING""",
                        (name, cost, _slugify_extra(name)),
                    )

            # Seed the master "Tabla de picoteo" booking extra — always restore/update
            cur.execute("SELECT id FROM stock_products WHERE slug='tabla_de_picoteo'")
            row = cur.fetchone()
            if row:
                cur.execute(
                    """UPDATE stock_products SET
                           show_in_booking = TRUE,
                           user_hidden     = FALSE,
                           cost_per_unit   = 10000,
                           precio_venta    = 25000,
                           icon            = COALESCE(NULLIF(icon, ''), '🧺'),
                           sort_order      = 80,
                           updated_at      = NOW()
                       WHERE id = %s""",
                    (row[0],),
                )
            else:
                cur.execute(
                    """INSERT INTO stock_products
                           (name, category, unit, current_stock, min_stock, cost_per_unit,
                            notes, is_active, consumption_qty, slug, show_in_booking,
                            sort_order, precio_venta, icon)
                       VALUES ('Tabla de picoteo', 'Extras (sin stock)', 'unidad', NULL, 0, 10000,
                               '', TRUE, 1, 'tabla_de_picoteo', TRUE, 80, 25000, '🧺')"""
                )
        conn.commit()
    logger.info("Tabla ingredients seeded into stock_products (%d products)", len(_TABLA_INGREDIENTS))


def _tabla_html() -> str:
    with open(TABLA_HTML_PATH, "r", encoding="utf-8") as f:
        return f.read()


def _resolve_booking(booking_ref: str) -> Optional[dict]:
    from app.db.connection import get_connection

    if not booking_ref:
        return None
    if booking_ref.upper().startswith("AA-"):
        try:
            apt_id = int(booking_ref[3:])
        except ValueError:
            return None
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT nombre_cliente, fecha, hora, num_personas, email FROM all_appointments WHERE id=%s",
                    (apt_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                return {
                    "customer_name": row[0] or "",
                    "booking_date": str(row[1]) if row[1] else "",
                    "booking_time": str(row[2])[:5] if row[2] else "",
                    "num_people": row[3],
                    "customer_email": row[4] or "",
                    "booking_ref": booking_ref,
                }
    from app.booking.db import get_booking_by_ref
    b = get_booking_by_ref(booking_ref)
    if b:
        return {
            "customer_name": b.get("customer_name") or "",
            "booking_date": str(b.get("booking_date") or ""),
            "booking_time": str(b.get("booking_time") or "")[:5],
            "num_people": b.get("num_people"),
            "customer_email": b.get("customer_email") or "",
            "booking_ref": booking_ref,
        }
    return None


def _get_apt_id(booking_ref: str) -> Optional[int]:
    from app.db.connection import get_connection

    if booking_ref.upper().startswith("AA-"):
        try:
            return int(booking_ref[3:])
        except ValueError:
            return None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM all_appointments WHERE source='hotboat_web' AND source_id=%s LIMIT 1",
                (booking_ref,),
            )
            row = cur.fetchone()
            return row[0] if row else None


class TablaPayload(BaseModel):
    tabla_type: str
    elige_1: str
    elige_2: List[str]
    elige_3: List[str]
    price: Optional[int] = DEFAULT_PRICE


@tabla_router.get("/tabla/{booking_ref:path}", response_class=HTMLResponse)
async def serve_tabla_form(booking_ref: str):
    try:
        return HTMLResponse(content=_tabla_html())
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Página de tabla no encontrada")


@tabla_router.get("/api/tabla/catalog")
async def get_tabla_catalog():
    return {"catalog": _get_catalog_from_db(), "default_price": _get_tabla_price()}


@tabla_router.get("/api/tabla/{booking_ref}/info")
async def get_tabla_info(booking_ref: str):
    from app.db.connection import get_connection

    if booking_ref.lower() == "demo":
        return {
            "booking_ref": "demo",
            "customer_name": None,
            "booking_date": None,
            "booking_time": None,
            "catalog": _get_catalog_from_db(),
            "default_price": _get_tabla_price(),
            "existing": None,
            "is_demo": True,
        }

    booking = _resolve_booking(booking_ref)
    if not booking:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")

    existing = None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tabla_type, elige_1, elige_2, elige_3, completed_at FROM tabla_selections WHERE booking_ref=%s",
                (booking_ref,),
            )
            row = cur.fetchone()
            if row:
                existing = {
                    "tabla_type": row[0],
                    "elige_1": row[1],
                    "elige_2": row[2] if row[2] is not None else [],
                    "elige_3": row[3] if row[3] is not None else [],
                    "completed_at": str(row[4]) if row[4] else None,
                }

    return {
        "booking_ref": booking["booking_ref"],
        "customer_name": booking["customer_name"],
        "booking_date": booking["booking_date"],
        "booking_time": booking["booking_time"],
        "catalog": _get_catalog_from_db(),
        "default_price": _get_tabla_price(),
        "existing": existing,
    }


def _has_tabla_extra(extras_json) -> bool:
    """Mirrors transporte_notifications._has_transporte_extra: true if the
    booking has a tabla item in extras_json, whether still the generic
    pre-selection key (e.g. 'tabla_de_picoteo') or the resolved
    'tabla__<type>' key written by write_tabla_extra() once chosen."""
    from app.booking.admin_router import _normalize_extras_to_dict

    flat = _normalize_extras_to_dict(extras_json)
    for key, val in flat.items():
        name = (val.get("name") if isinstance(val, dict) else "") or ""
        haystack = f"{key} {name}".lower()
        if "tabla" in haystack:
            return True
    return False


def get_bookings_missing_tabla_selection(fecha) -> List[dict]:
    """Bookings on `fecha` that have a tabla extra but whose client never
    finished choosing ingredients (no completed tabla_selections row) —
    same day-before reminder pattern as
    transporte_notifications.get_bookings_needing_transportista."""
    from app.db.connection import get_connection

    out: List[dict] = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT aa.id, aa.source, aa.source_id, aa.nombre_cliente,
                       aa.telefono, aa.fecha, aa.hora, aa.extras_json
                FROM all_appointments aa
                WHERE aa.fecha = %s
                  AND aa.status = 'confirmed'
            """, (fecha,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

            for r in rows:
                if not _has_tabla_extra(r["extras_json"]):
                    continue
                booking_ref = (
                    r["source_id"] if r.get("source") == "hotboat_web" and r.get("source_id")
                    else f"AA-{r['id']}"
                )
                cur.execute(
                    "SELECT 1 FROM tabla_selections WHERE booking_ref=%s AND completed_at IS NOT NULL",
                    (booking_ref,),
                )
                if cur.fetchone():
                    continue
                r["booking_ref"] = booking_ref
                out.append(r)
    return out


@tabla_router.post("/api/tabla/{booking_ref}")
async def submit_tabla(booking_ref: str, payload: TablaPayload):
    from app.db.connection import get_connection

    if booking_ref.lower() == "demo":
        return {"status": "ok", "demo": True}

    booking = _resolve_booking(booking_ref)
    if not booking:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")

    # Validate against the full catalog (not stock-filtered) so a valid
    # ingredient name isn't rejected just because it momentarily ran out.
    live_catalog = _get_catalog_from_db(filter_stock=False)
    if payload.tabla_type not in live_catalog:
        raise HTTPException(status_code=400, detail="Tipo de tabla inválido")

    cat = live_catalog[payload.tabla_type]
    if payload.elige_1 not in cat["tier1"]:
        raise HTTPException(status_code=400, detail="Ingrediente tier 1 inválido")
    if len(payload.elige_2) != 2 or not all(i in cat["tier2"] for i in payload.elige_2):
        raise HTTPException(status_code=400, detail="Selección tier 2 inválida (necesita exactamente 2)")
    if len(payload.elige_3) != 3 or not all(i in cat["tier3"] for i in payload.elige_3):
        raise HTTPException(status_code=400, detail="Selección tier 3 inválida (necesita exactamente 3)")

    price = payload.price if payload.price and payload.price > 0 else _get_tabla_price()
    now = datetime.now(timezone.utc)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tabla_selections (booking_ref, tabla_type, elige_1, elige_2, elige_3, completed_at)
                VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s)
                ON CONFLICT (booking_ref) DO UPDATE SET
                  tabla_type   = EXCLUDED.tabla_type,
                  elige_1      = EXCLUDED.elige_1,
                  elige_2      = EXCLUDED.elige_2,
                  elige_3      = EXCLUDED.elige_3,
                  completed_at = EXCLUDED.completed_at
                """,
                (
                    booking_ref,
                    payload.tabla_type,
                    payload.elige_1,
                    _json.dumps(payload.elige_2, ensure_ascii=False),
                    _json.dumps(payload.elige_3, ensure_ascii=False),
                    now,
                ),
            )

            apt_id = _get_apt_id(booking_ref)
            if apt_id:
                tabla_key = f"tabla__{payload.tabla_type}"
                tabla_val = {
                    "qty": 1,
                    "unit_price": price,
                    "name": f"{cat['emoji']} {cat['label']}",
                    "tabla_type": payload.tabla_type,
                    "elige_1": payload.elige_1,
                    "elige_2": payload.elige_2,
                    "elige_3": payload.elige_3,
                }
                # extras_json on a hotboat_web booking an admin has never opened
                # yet is still the RAW {"extras": [...], "price_per_person": N}
                # shape the booking flow writes (see _normalize_extras_to_dict
                # in admin_router.py) — merging {tabla_key: tabla_val} into it
                # with raw jsonb_each/jsonb_object_agg used to add it as a
                # stray sibling key next to "extras"/"price_per_person"
                # instead of a real item, invisible to admin-bookings.html's
                # extras editor (which only reads inside "extras"), so it got
                # silently dropped the next time an admin saved anything else
                # on that reservation. Normalizing first — same flattening the
                # admin save path already does — keeps extras_json a single
                # clean {key:{...}} dict from here on.
                from app.booking.admin_router import _normalize_extras_to_dict

                cur.execute(f"SELECT extras_json FROM all_appointments WHERE id=%s", (apt_id,))
                _row = cur.fetchone()
                current_extras = _normalize_extras_to_dict(_row[0]) if _row else {}
                # Also drop the generic pre-selection key ('tabla_de_picoteo', added
                # before ingredients were chosen — e.g. via the admin's "Agregar
                # Tabla (sin elegir aún)" button, or bought as a plain extra at web
                # checkout) — otherwise it survives alongside the newly-resolved
                # tabla__<type> key and the tabla gets counted twice in the total.
                current_extras = {k: v for k, v in current_extras.items()
                                   if not k.startswith('tabla__') and k != 'tabla_de_picoteo'}
                current_extras[tabla_key] = tabla_val
                cur.execute(
                    "UPDATE all_appointments SET extras_json = %s::jsonb WHERE id = %s",
                    (_json.dumps(current_extras, ensure_ascii=False), apt_id),
                )
        conn.commit()

    return {"ok": True, "tabla_type": payload.tabla_type}


# ── Admin: Tabla Catalog CRUD ─────────────────────────────────────────────────

@tabla_router.get("/api/admin/tabla/catalog")
async def admin_get_catalog():
    from app.db.connection import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, tabla_type, tier, ingredient, sort_order
                FROM tabla_catalog_items
                ORDER BY tabla_type, tier, sort_order, ingredient
            """)
            rows = [{"id": r[0], "tabla_type": r[1], "tier": r[2], "ingredient": r[3], "sort_order": r[4]}
                    for r in cur.fetchall()]
    # Also return labels/emojis from hardcoded TABLA_CATALOG
    types_meta = {k: {"label": v["label"], "emoji": v["emoji"]} for k, v in TABLA_CATALOG.items()}
    return {"items": rows, "types_meta": types_meta}


@tabla_router.get("/api/admin/tabla/stock-debug")
async def admin_tabla_stock_debug():
    """Diagnostic (read-only): for every tabla ingredient, show which stock_products
    rows match by LOWER(name), their stock, and whether the picker currently hides
    it. Also lists duplicate stock_products (same name appearing more than once).
    Open directly in the browser at /api/admin/tabla/stock-debug."""
    from app.db.connection import get_connection

    out_set = _out_of_stock_ingredients()

    with get_connection() as conn:
        with conn.cursor() as cur:
            # All distinct ingredient names used in the catalog
            cur.execute("SELECT DISTINCT ingredient FROM tabla_catalog_items ORDER BY ingredient")
            ingredients = [r[0] for r in cur.fetchall()]

            # All stock products grouped by lowercased name → list of (id, name, stock)
            cur.execute("SELECT id, name, current_stock FROM stock_products ORDER BY LOWER(name), id")
            by_name = {}
            for pid, name, stock in cur.fetchall():
                by_name.setdefault((name or "").lower(), []).append(
                    {"id": pid, "name": name, "stock": float(stock)}
                )

    ingredient_report = []
    for ing in ingredients:
        matches = by_name.get(ing.lower(), [])
        ingredient_report.append({
            "ingredient": ing,
            "matched_products": matches,
            "has_stock_link": bool(matches),
            "max_stock": max((m["stock"] for m in matches), default=None),
            "hidden_in_picker": ing.lower() in out_set,
        })

    duplicates = {
        name: rows for name, rows in by_name.items() if len(rows) > 1
    }

    return {
        "ingredients": ingredient_report,
        "duplicate_products": duplicates,
        "out_of_stock_names": sorted(out_set),
    }


@tabla_router.post("/api/admin/tabla/catalog/item")
async def admin_add_catalog_item(request: Request):
    from app.db.connection import get_connection

    body = await request.json()
    tabla_type = (body.get("tabla_type") or "").strip()
    tier = int(body.get("tier") or 0)
    ingredient = (body.get("ingredient") or "").strip()

    if tabla_type not in TABLA_CATALOG:
        raise HTTPException(status_code=400, detail="Tipo de tabla inválido")
    if tier not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="Tier debe ser 1, 2 o 3")
    if not ingredient:
        raise HTTPException(status_code=400, detail="Ingrediente requerido")

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Re-adding clears any prior tombstone for this exact ingredient
            cur.execute(
                "DELETE FROM tabla_catalog_deletions"
                " WHERE tabla_type=%s AND tier=%s AND ingredient_lower=%s",
                (tabla_type, tier, ingredient.lower()),
            )
            cur.execute("SELECT id FROM stock_products WHERE LOWER(name)=%s LIMIT 1", (ingredient.lower(),))
            product_row = cur.fetchone()
            cur.execute(
                """INSERT INTO tabla_catalog_items (tabla_type, tier, ingredient, sort_order, product_id)
                   VALUES (%s, %s, %s,
                     COALESCE((SELECT MAX(sort_order)+1 FROM tabla_catalog_items
                               WHERE tabla_type=%s AND tier=%s), 0),
                     %s)
                   ON CONFLICT (tabla_type, tier, ingredient) DO NOTHING
                   RETURNING id""",
                (tabla_type, tier, ingredient, tabla_type, tier,
                 product_row[0] if product_row else None),
            )
            row = cur.fetchone()
        conn.commit()
    return {"ok": True, "id": row[0] if row else None}


@tabla_router.delete("/api/admin/tabla/catalog/item/{item_id}")
async def admin_delete_catalog_item(item_id: int):
    from app.db.connection import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Record a tombstone so the seed won't re-add this ingredient on restart
            cur.execute(
                "SELECT tabla_type, tier, ingredient FROM tabla_catalog_items WHERE id=%s",
                (item_id,),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    """INSERT INTO tabla_catalog_deletions (tabla_type, tier, ingredient_lower)
                       VALUES (%s, %s, %s)
                       ON CONFLICT DO NOTHING""",
                    (row[0], row[1], (row[2] or "").lower()),
                )
            cur.execute("DELETE FROM tabla_catalog_items WHERE id=%s", (item_id,))
        conn.commit()
    return {"ok": True}


@tabla_router.put("/api/admin/tabla/catalog/item/{item_id}")
async def admin_move_catalog_item(item_id: int, request: Request):
    """Move ingredient to a different tabla_type or tier."""
    from app.db.connection import get_connection

    body = await request.json()
    tabla_type = (body.get("tabla_type") or "").strip()
    tier = int(body.get("tier") or 0)

    if tabla_type and tabla_type not in TABLA_CATALOG:
        raise HTTPException(status_code=400, detail="Tipo de tabla inválido")
    if tier and tier not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="Tier inválido")

    sets = []
    vals = []
    if tabla_type:
        sets.append("tabla_type=%s"); vals.append(tabla_type)
    if tier:
        sets.append("tier=%s"); vals.append(tier)
    if not sets:
        raise HTTPException(status_code=400, detail="Nada que actualizar")

    vals.append(item_id)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE tabla_catalog_items SET {', '.join(sets)} WHERE id=%s",
                vals,
            )
        conn.commit()
    return {"ok": True}
