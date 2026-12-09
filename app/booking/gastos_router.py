"""Gastos (expenses) router — receipt tracking with AI scan via Gemini Flash."""
import asyncio
import base64
import json
import logging
import os
import time
import unicodedata
from typing import List, Optional

import httpx
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from app.config import get_settings
from app.db.connection import get_connection

logger = logging.getLogger(__name__)
gastos_router = APIRouter()

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
GASTOS_IMG_DIR = os.path.join(STATIC_DIR, "images", "gastos")


def _check_auth(key: str):
    pass  # Auth disabled (same as admin_router)


def _ensure_tables():
    os.makedirs(GASTOS_IMG_DIR, exist_ok=True)
    sql = """
    CREATE TABLE IF NOT EXISTS gastos_categorias (
        id SERIAL PRIMARY KEY,
        nombre TEXT NOT NULL,
        nivel INTEGER NOT NULL DEFAULT 1,
        parent_id INTEGER REFERENCES gastos_categorias(id) ON DELETE CASCADE,
        keywords JSONB DEFAULT '[]',
        color TEXT DEFAULT '#6b7280',
        icono TEXT DEFAULT '📌',
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    ALTER TABLE gastos_categorias ADD COLUMN IF NOT EXISTS incluir_en_remuneraciones BOOLEAN DEFAULT FALSE;
    CREATE TABLE IF NOT EXISTS gastos (
        id SERIAL PRIMARY KEY,
        fecha DATE NOT NULL DEFAULT CURRENT_DATE,
        monto INTEGER NOT NULL DEFAULT 0,
        descripcion TEXT DEFAULT '',
        comercio TEXT DEFAULT '',
        imagen_path TEXT DEFAULT '',
        categoria1_id INTEGER REFERENCES gastos_categorias(id) ON DELETE SET NULL,
        categoria2_id INTEGER REFERENCES gastos_categorias(id) ON DELETE SET NULL,
        tipo_documento VARCHAR(20) DEFAULT 'boleta',
        incluir_en_utilidad BOOLEAN DEFAULT TRUE,
        notas TEXT DEFAULT '',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );
    ALTER TABLE gastos ADD COLUMN IF NOT EXISTS tipo_documento VARCHAR(20) DEFAULT 'boleta';
    ALTER TABLE gastos ADD COLUMN IF NOT EXISTS incluir_en_utilidad BOOLEAN DEFAULT TRUE;
    ALTER TABLE gastos ADD COLUMN IF NOT EXISTS creado_por TEXT DEFAULT '';
    CREATE INDEX IF NOT EXISTS idx_gastos_fecha ON gastos(fecha);
    CREATE INDEX IF NOT EXISTS idx_gastos_cat1 ON gastos(categoria1_id);
    CREATE TABLE IF NOT EXISTS gastos_items (
        id SERIAL PRIMARY KEY,
        gasto_id INTEGER NOT NULL REFERENCES gastos(id) ON DELETE CASCADE,
        descripcion TEXT NOT NULL DEFAULT '',
        monto INTEGER NOT NULL DEFAULT 0,
        categoria1_id INTEGER REFERENCES gastos_categorias(id) ON DELETE SET NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_gastos_items_gasto ON gastos_items(gasto_id);
    ALTER TABLE gastos_items ADD COLUMN IF NOT EXISTS categoria2_id INTEGER REFERENCES gastos_categorias(id) ON DELETE SET NULL;
    ALTER TABLE gastos_items ADD COLUMN IF NOT EXISTS incluir_en_remuneraciones BOOLEAN NOT NULL DEFAULT TRUE;
    ALTER TABLE gastos_items ADD COLUMN IF NOT EXISTS iva_incluido BOOLEAN;
    -- "monto" sigue siendo el TOTAL de la línea (cantidad × precio unitario) —
    -- no cambia de significado en ningún lado que ya lo usa (Flujo de Caja,
    -- exclusión de ítems, etc.). "cantidad" es nueva: permite mostrar/derivar
    -- el precio UNITARIO (monto/cantidad) para no confundir una compra de
    -- varias unidades con el precio de una sola (ver Costos de Insumos).
    ALTER TABLE gastos_items ADD COLUMN IF NOT EXISTS cantidad NUMERIC NOT NULL DEFAULT 1;
    ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS boletado BOOLEAN DEFAULT FALSE;
    ALTER TABLE all_appointments ADD COLUMN IF NOT EXISTS incluir_en_utilidad BOOLEAN DEFAULT TRUE;
    CREATE TABLE IF NOT EXISTS gastos_origenes (
        id SERIAL PRIMARY KEY,
        nombre TEXT NOT NULL UNIQUE,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE TABLE IF NOT EXISTS admin_gasto_pending (
        phone_number TEXT PRIMARY KEY,
        payload      JSONB NOT NULL,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
        _seed_default_categories()
        _seed_default_origenes()
    except Exception as e:
        logger.error(f"gastos _ensure_tables: {e}")


def _seed_default_origenes():
    """Seeded once from the real distinct Origen values in flujo_caja_actual
    (the ETL-synced ledger) — same "materialize the owner's real vocabulary"
    treatment as _seed_default_categories, per his explicit request."""
    DEFAULTS = ["Banco Estado", "Banco Chile", "Banco Chile Crédito", "MercadoPago", "Tenpo", "Efectivo"]
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                for nombre in DEFAULTS:
                    cur.execute(
                        "INSERT INTO gastos_origenes (nombre) VALUES (%s) ON CONFLICT (nombre) DO NOTHING",
                        (nombre,),
                    )
            conn.commit()
    except Exception as e:
        logger.error(f"gastos seed origenes: {e}")


def _seed_default_categories():
    # nivel=1 categories: (nombre, color, icono, keywords)
    LEVEL1 = [
        ("Combustible",    "#ef4444", "⛽", ["bencina", "combustible", "copec", "shell", "petrobras", "axion", "gasolinera", "diésel", "diesel", "lubricante", "aceite motor"]),
        ("Mantenimiento",  "#f97316", "🔧", ["mantención", "reparación", "taller", "repuesto", "ferretería", "herramienta", "pintura", "antifouling", "impeller", "filtro"]),
        ("Marketing",      "#8b5cf6", "📣", ["publicidad", "instagram", "facebook", "google", "meta", "diseño", "imprenta", "flyer", "fotografía", "video", "drone"]),
        ("Costos Variables","#ef4444", "📊", []),
        ("Servicios",      "#0ea5e9", "💡", ["agua", "luz", "electricidad", "internet", "teléfono", "básico", "sanitario", "enel", "entel", "movistar", "aguas andinas", "esval"]),
        ("Suministros",    "#f59e0b", "🛒", ["materiales", "insumos", "limpieza", "útiles", "papelería", "producto", "chaleco", "extintor", "botiquín"]),
        ("Remuneraciones", "#ec4899", "👥", ["sueldo", "salario", "honorario", "gratificación", "remuneración", "liquidación", "bono personal", "finiquito"]),
        ("Arriendo/Marina","#14b8a6", "⚓", ["arriendo", "muelle", "marina", "bodega", "oficina", "puerto", "molo", "boya", "fondeo"]),
        ("Seguros",        "#6366f1", "🛡️", ["seguro", "póliza", "responsabilidad civil", "seguro embarcación", "seguro náutico", "hull"]),
        ("Bancario",       "#84cc16", "💳", ["comisión", "transbank", "mercadopago", "banco", "cuota bancaria", "mantención cuenta", "cargo bancario"]),
        ("Otros",          "#6b7280", "📌", []),
    ]
    # nivel=2 subcategories: {parent_nombre: [(nombre, color, icono, keywords)]}
    LEVEL2: dict = {
        "Combustible": [
            ("Bencina",           "#ef4444", "⛽", ["bencina", "95", "97", "gasolina"]),
            ("Diésel",            "#dc2626", "⛽", ["diésel", "diesel"]),
            ("Aceite/Lubricante", "#f97316", "🛢️", ["aceite", "lubricante", "grasa"]),
        ],
        "Mantenimiento": [
            ("Motor",          "#f97316", "⚙️", ["motor", "impeller", "banda", "filtro", "bujía"]),
            ("Casco/Pintura",  "#f97316", "🎨", ["casco", "pintura", "antifouling", "fibra"]),
            ("Equipamiento",   "#f97316", "⚓", ["ancla", "cadena", "manguera", "cuerda", "amarre"]),
            ("Electrónica",    "#f97316", "📡", ["gps", "radio", "batería", "alternador", "fusible"]),
        ],
        "Marketing": [
            ("Redes Sociales",  "#8b5cf6", "📱", ["instagram", "facebook", "meta ads", "tiktok"]),
            ("Google Ads",      "#8b5cf6", "🔍", ["google ads", "google"]),
            ("Fotografía/Video","#8b5cf6", "📸", ["fotografía", "video", "drone", "fotógrafo"]),
            ("Impreso",         "#8b5cf6", "🖨️", ["imprenta", "flyer", "banner", "tarjeta"]),
        ],
        # "Costos Variables" (an owner-added, not seed-added, nivel=1 category
        # representing day-to-day variable spend) groups what Alimentación
        # used to be its own top-level category — Alimentación and Extras
        # (tabla/picoteo ingredients) are siblings here, not one subsuming
        # the other, since the same supermarket run can feed either.
        "Costos Variables": [
            ("Alimentación",      "#22c55e", "🍽️", ["supermercado", "restaurant", "comida", "almuerzo", "jumbo", "lider", "unimarc", "santa isabel"]),
            ("Extras",            "#d946ef", "🧺", ["tabla", "picoteo", "queso", "cream cheese", "jamón", "salame", "aceituna", "vino", "extras", "velas", "globos", "decoración"]),
            ("Colación personal", "#22c55e", "🍱", ["colación", "almuerzo personal"]),
            ("Provisiones viaje", "#22c55e", "🧃", ["provisiones", "snack", "bebida", "agua pasajeros"]),
        ],
        "Servicios": [
            ("Electricidad",      "#0ea5e9", "⚡", ["luz", "electricidad", "enel", "chilectra"]),
            ("Agua",              "#0ea5e9", "💧", ["agua", "aguas andinas", "esval"]),
            ("Internet/Telefonía","#0ea5e9", "📶", ["internet", "teléfono", "celular", "entel", "movistar", "wom"]),
        ],
        "Suministros": [
            ("Limpieza",           "#f59e0b", "🧹", ["limpieza", "cloro", "detergente", "escoba"]),
            ("Seguridad náutica",  "#f59e0b", "🧤", ["chaleco", "extintor", "botiquín", "bengala"]),
            ("Papelería",          "#f59e0b", "📋", ["papelería", "papel", "tinta", "útiles oficina"]),
        ],
        "Remuneraciones": [
            ("Sueldo base",    "#ec4899", "💵", ["sueldo", "salario"]),
            ("Honorarios",     "#ec4899", "📄", ["honorario", "boleta honorarios"]),
            ("Gratificaciones","#ec4899", "🎁", ["gratificación", "aguinaldo", "finiquito"]),
        ],
        "Arriendo/Marina": [
            ("Muelle/Marina",  "#14b8a6", "⚓", ["muelle", "marina", "boya", "fondeo", "puerto"]),
            ("Bodega/Oficina", "#14b8a6", "🏠", ["bodega", "oficina", "arriendo local"]),
        ],
        "Seguros": [
            ("Seguro embarcación","#6366f1", "⛵", ["seguro bote", "seguro embarcación"]),
            ("Resp. Civil",       "#6366f1", "🤝", ["responsabilidad civil", "rc", "seguro pasajeros"]),
        ],
        "Bancario": [
            ("Transbank",   "#84cc16", "💳", ["transbank"]),
            ("MercadoPago", "#84cc16", "💳", ["mercadopago", "mp"]),
            ("Banco",       "#84cc16", "🏦", ["banco", "cuota bancaria", "mantención cuenta"]),
        ],
    }
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                # Get existing names to avoid duplicates
                cur.execute("SELECT nombre, id, nivel FROM gastos_categorias")
                existing = {(r[0], r[2]): r[1] for r in cur.fetchall()}

                # Insert missing nivel=1
                for nombre, color, icono, kws in LEVEL1:
                    if (nombre, 1) not in existing:
                        cur.execute(
                            "INSERT INTO gastos_categorias (nombre, nivel, color, icono, keywords) "
                            "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                            (nombre, 1, color, icono, json.dumps(kws, ensure_ascii=False)),
                        )
                        existing[(nombre, 1)] = cur.fetchone()[0]

                # Insert missing nivel=2
                for parent_nombre, subs in LEVEL2.items():
                    parent_id = existing.get((parent_nombre, 1))
                    if not parent_id:
                        continue
                    for nombre, color, icono, kws in subs:
                        if (nombre, 2) not in existing:
                            cur.execute(
                                "INSERT INTO gastos_categorias (nombre, nivel, parent_id, color, icono, keywords) "
                                "VALUES (%s,%s,%s,%s,%s,%s)",
                                (nombre, 2, parent_id, color, icono, json.dumps(kws, ensure_ascii=False)),
                            )
                            existing[(nombre, 2)] = -1  # mark as inserted
            conn.commit()
    except Exception as e:
        logger.error(f"gastos seed categories: {e}")


def _match_category(text: str, categorias: list) -> Optional[int]:
    txt = text.lower()
    for cat in categorias:
        if cat["nivel"] != 1:
            continue
        kws = cat.get("keywords") or []
        if isinstance(kws, str):
            kws = json.loads(kws)
        for kw in kws:
            if kw and kw.lower() in txt:
                return cat["id"]
    return None


def _match_category_with_sub(texts: list, categorias: list) -> tuple:
    """Like _match_category, but tries nivel=2 (subcategory) keywords first —
    checked against each text in `texts` in order, most specific first (e.g.
    an item's own description before the whole receipt's comercio name).
    A specific product keyword ("queso", "tabla") is a much stronger signal
    for which subcategory a variable cost belongs to than the comercio name
    alone (a generic supermarket keyword like "lider" would otherwise always
    win and push everything into the same top-level bucket). Returns
    (categoria1_id, categoria2_id); falls back to the existing nivel=1-only
    match (categoria2_id=None) over the combined texts if no subcategory
    keyword hits anywhere."""
    for text in texts:
        txt = (text or "").lower()
        if not txt:
            continue
        for cat in categorias:
            if cat["nivel"] != 2:
                continue
            kws = cat.get("keywords") or []
            if isinstance(kws, str):
                kws = json.loads(kws)
            for kw in kws:
                if kw and kw.lower() in txt:
                    return cat["parent_id"], cat["id"]
    combined = " ".join(t for t in texts if t)
    return _match_category(combined, categorias), None


# ── Admin gasto-from-WhatsApp confirmation flow ─────────────────────────────
# A photo from an admin number (see webhook.py:_is_admin_number) doesn't
# create the gasto immediately anymore — it's scanned, a summary (amount,
# category, tipo_documento) is held here keyed by phone_number, and the next
# text reply from that same number either confirms it as-is, edits a field,
# or cancels it. See webhook.py:_handle_admin_gasto_reply for the command
# parsing. TTL below guards against a stray unrelated text minutes/hours
# later being misread as a reply to a long-forgotten scan.
_PENDING_GASTO_TTL_MINUTES = 20


def save_pending_gasto(phone_number: str, payload: dict) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO admin_gasto_pending (phone_number, payload, created_at) "
                "VALUES (%s, %s, NOW()) "
                "ON CONFLICT (phone_number) DO UPDATE SET payload=EXCLUDED.payload, created_at=NOW()",
                (phone_number, json.dumps(payload, default=str)),
            )
        conn.commit()


def get_pending_gasto(phone_number: str) -> Optional[dict]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload FROM admin_gasto_pending "
                "WHERE phone_number=%s AND created_at > NOW() - INTERVAL '20 minutes'",
                (phone_number,),
            )
            row = cur.fetchone()
    if not row:
        return None
    payload = row[0]
    return payload if isinstance(payload, dict) else json.loads(payload)


def clear_pending_gasto(phone_number: str) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM admin_gasto_pending WHERE phone_number=%s", (phone_number,))
        conn.commit()


def get_categoria_by_id(cat_id: Optional[int]) -> Optional[dict]:
    if not cat_id:
        return None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nombre, parent_id FROM gastos_categorias WHERE id=%s", (cat_id,))
            row = cur.fetchone()
    return {"id": row[0], "nombre": row[1], "parent_id": row[2]} if row else None


def _fold(s: str) -> str:
    """Lowercase + strip accents, for matching text typed on a phone (which
    may or may not have the right accent) against DB names that do."""
    return "".join(c for c in unicodedata.normalize("NFKD", (s or "").lower()) if not unicodedata.combining(c))


def resolve_origen_by_name(name: str) -> Optional[str]:
    """Accent/case-insensitive lookup against gastos_origenes — exact match
    first, then substring either direction. Returns the stored nombre
    (correct casing) or None if nothing matches, so the caller can decide
    whether to fall back to the raw text or ask the user to try another
    name."""
    name = (name or "").strip()
    if not name:
        return None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT nombre FROM gastos_origenes")
            rows = [r[0] for r in cur.fetchall()]
    name_folded = _fold(name)
    for nombre in rows:
        if _fold(nombre) == name_folded:
            return nombre
    for nombre in rows:
        if name_folded in _fold(nombre) or _fold(nombre) in name_folded:
            return nombre
    return None


def _build_items_for_gasto(body: "GastoCreate") -> list:
    """Builds the authoritative per-line-item list for a gasto: the
    AI-scanned (or manually entered) items if present, else a single item
    synthesized from the receipt's own comercio/monto/categoría so every
    gasto always has >=1 item. This same list feeds both `gastos_items`
    (price-history tracking, see list_gastos_insumos) and
    flujo_caja_movimientos (the bank ledger) — kept as one function so the
    two never see a different item breakdown for the same gasto."""
    if body.items:
        return [
            {"descripcion": it.descripcion or body.comercio, "monto": it.monto,
             "cantidad": it.cantidad or 1,
             "categoria_1": it.categoria_1, "categoria_2": it.categoria_2,
             "incluir_en_remuneraciones": it.incluir_en_remuneraciones,
             "iva_incluido": it.iva_incluido}
            for it in body.items
        ]
    cat1_nombre, cat2_nombre = "", ""
    cat_ids = [i for i in (body.categoria1_id, body.categoria2_id) if i]
    if cat_ids:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, nombre FROM gastos_categorias WHERE id = ANY(%s)", (cat_ids,))
                names = dict(cur.fetchall())
        cat1_nombre = names.get(body.categoria1_id, "") or ""
        cat2_nombre = names.get(body.categoria2_id, "") or ""
    return [{"descripcion": body.comercio, "monto": body.monto,
             "categoria_1": cat1_nombre, "categoria_2": cat2_nombre,
             "incluir_en_remuneraciones": True, "iva_incluido": None}]


def _save_gastos_items(gasto_id: int, items: list) -> None:
    """Replace-all: delete this gasto's existing gastos_items rows and
    insert the current list. Each item's categoria_1/categoria_2 (name
    strings, same shape flujo_caja's items use) are resolved to
    gastos_categorias ids for the gastos_items FKs."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM gastos_items WHERE gasto_id=%s", (gasto_id,))
            for item in items:
                descripcion = (item.get("descripcion") or "").strip()
                monto = item.get("monto") or 0
                cantidad = item.get("cantidad") or 1
                cat1_name = (item.get("categoria_1") or "").strip()
                cat2_name = (item.get("categoria_2") or "").strip()
                cat1_id = None
                if cat1_name:
                    match = resolve_category_by_name(cat1_name, nivel=1)
                    cat1_id = match["id"] if match else None
                cat2_id = None
                if cat2_name:
                    match2 = resolve_category_by_name(cat2_name, nivel=2, parent_id=cat1_id)
                    cat2_id = match2["id"] if match2 else None
                incluir = item.get("incluir_en_remuneraciones", True)
                if incluir is None:
                    incluir = True
                iva_incluido = item.get("iva_incluido")
                cur.execute(
                    "INSERT INTO gastos_items (gasto_id, descripcion, monto, cantidad, categoria1_id, categoria2_id, "
                    "incluir_en_remuneraciones, iva_incluido) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (gasto_id, descripcion, monto, cantidad, cat1_id, cat2_id, incluir, iva_incluido),
                )
        conn.commit()


def resolve_category_by_name(name: str, nivel: int, parent_id: Optional[int] = None) -> Optional[dict]:
    """Accent/case-insensitive lookup against gastos_categorias — exact
    match first, then substring either direction (so "banco" matches
    "Bancario", "inversion empresa fabrica" matches "Inversión Empresa
    Fábrica" even without the accents, and "mantenimiento de motor" matches
    "Motor"). None if nothing matches."""
    name = (name or "").strip()
    if not name:
        return None
    with get_connection() as conn:
        with conn.cursor() as cur:
            if parent_id:
                cur.execute("SELECT id, nombre FROM gastos_categorias WHERE nivel=%s AND parent_id=%s", (nivel, parent_id))
            else:
                cur.execute("SELECT id, nombre FROM gastos_categorias WHERE nivel=%s", (nivel,))
            rows = cur.fetchall()
    name_folded = _fold(name)
    for cat_id, nombre in rows:
        if _fold(nombre) == name_folded:
            return {"id": cat_id, "nombre": nombre}
    for cat_id, nombre in rows:
        if name_folded in _fold(nombre) or _fold(nombre) in name_folded:
            return {"id": cat_id, "nombre": nombre}
    return None


# ── Models ─────────────────────────────────────────────────────────────────────

IVA = 1.19

def monto_neto(monto: int, tipo_documento: str) -> int:
    """Net amount after IVA. Facturas give IVA credit → neto = monto/1.19. Boleta/sin doc: neto = monto."""
    if tipo_documento == "factura":
        return round(monto / IVA)
    return monto


class GastoItemIn(BaseModel):
    descripcion: str = ""
    monto: int = 0  # total de la línea (cantidad × precio unitario)
    cantidad: float = 1
    categoria_1: str = ""
    categoria_2: str = ""
    incluir_en_remuneraciones: bool = True
    iva_incluido: Optional[bool] = None


class GastoCreate(BaseModel):
    fecha: str
    monto: int
    descripcion: str = ""
    comercio: str = ""
    imagen_base64: str = ""
    imagen_mime: str = "image/jpeg"
    categoria1_id: Optional[int] = None
    categoria2_id: Optional[int] = None
    tipo_documento: str = "boleta"  # boleta | factura | sin_documento
    incluir_en_utilidad: bool = True
    notas: str = ""
    origen: str = ""  # cuenta/banco de origen (para el ledger Flujo de Caja)
    items: List[GastoItemIn] = []  # productos de una boleta con varios ítems


class CategoriaCreate(BaseModel):
    nombre: str
    nivel: int = 1
    parent_id: Optional[int] = None
    keywords: list = []
    color: str = "#6b7280"
    icono: str = "📌"


class ScanRequest(BaseModel):
    imagen_base64: str
    mime_type: str = "image/jpeg"


# ── Categorías ─────────────────────────────────────────────────────────────────

@gastos_router.get("/api/admin/gastos/categorias")
async def list_categorias(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, nombre, nivel, parent_id, keywords, color, icono "
                "FROM gastos_categorias ORDER BY nivel, nombre"
            )
            rows = cur.fetchall()
    return {"ok": True, "categorias": [
        {"id": r[0], "nombre": r[1], "nivel": r[2], "parent_id": r[3],
         "keywords": r[4] if isinstance(r[4], list) else json.loads(r[4] or "[]"),
         "color": r[5], "icono": r[6]}
        for r in rows
    ]}


@gastos_router.post("/api/admin/gastos/categorias")
async def create_categoria(body: CategoriaCreate, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    kws_json = json.dumps(body.keywords, ensure_ascii=False)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO gastos_categorias (nombre, nivel, parent_id, keywords, color, icono) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                (body.nombre, body.nivel, body.parent_id, kws_json, body.color, body.icono),
            )
            (new_id,) = cur.fetchone()
        conn.commit()
    return {"ok": True, "id": new_id}


@gastos_router.put("/api/admin/gastos/categorias/{cat_id}")
async def update_categoria(cat_id: int, body: CategoriaCreate, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    kws_json = json.dumps(body.keywords, ensure_ascii=False)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE gastos_categorias SET nombre=%s, nivel=%s, parent_id=%s, "
                "keywords=%s, color=%s, icono=%s WHERE id=%s",
                (body.nombre, body.nivel, body.parent_id, kws_json, body.color, body.icono, cat_id),
            )
        conn.commit()
    return {"ok": True}


@gastos_router.delete("/api/admin/gastos/categorias/{cat_id}")
async def delete_categoria(cat_id: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM gastos_categorias WHERE id=%s", (cat_id,))
        conn.commit()
    return {"ok": True}


# ── Orígenes (cuenta/banco) ──────────────────────────────────────────────────

class OrigenCreate(BaseModel):
    nombre: str


@gastos_router.get("/api/admin/gastos/origenes")
async def list_origenes(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nombre FROM gastos_origenes ORDER BY nombre")
            rows = cur.fetchall()
    return {"ok": True, "origenes": [{"id": r[0], "nombre": r[1]} for r in rows]}


@gastos_router.post("/api/admin/gastos/origenes")
async def create_origen(body: OrigenCreate, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    nombre = body.nombre.strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="Ingresá un nombre")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO gastos_origenes (nombre) VALUES (%s) "
                "ON CONFLICT (nombre) DO UPDATE SET nombre=EXCLUDED.nombre RETURNING id",
                (nombre,),
            )
            (new_id,) = cur.fetchone()
        conn.commit()
    return {"ok": True, "id": new_id}


@gastos_router.delete("/api/admin/gastos/origenes/{origen_id}")
async def delete_origen(origen_id: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM gastos_origenes WHERE id=%s", (origen_id,))
        conn.commit()
    return {"ok": True}


# ── AI Scan ────────────────────────────────────────────────────────────────────

@gastos_router.post("/api/admin/gastos/scan")
async def scan_receipt(body: ScanRequest, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    settings = get_settings()
    api_key = settings.gemini_api_key
    if not api_key:
        raise HTTPException(status_code=503, detail="GEMINI_API_KEY no configurado en Railway")

    prompt = (
        "Analiza esta boleta o ticket de Chile. Extrae: "
        "1) monto total pagado en CLP (número entero, sin puntos ni símbolo $), "
        "2) nombre del comercio o negocio, "
        "3) fecha de la boleta en formato YYYY-MM-DD (null si no es visible), "
        "4) si la boleta detalla varios productos/artículos distintos (como una factura de ferretería "
        "o un supermercado con una línea por producto), una lista 'items' con un objeto por producto: "
        "su descripción (nombre del artículo tal como aparece), la cantidad de unidades compradas de "
        "ese producto ('cantidad') y 'monto', que es SIEMPRE el total de esa línea (cantidad × precio "
        "unitario), nunca el precio de una sola unidad si se compró más de una. En las boletas chilenas "
        "de supermercado, cuando un producto se compró en más de 1 unidad aparece en DOS líneas: la "
        "primera con el código y nombre del producto, y justo debajo una segunda línea con el patrón "
        "'cantidad (con 3 decimales), espacios, la letra \"X\", espacios, precio_unitario, espacios, y "
        "finalmente el total' — ese total final está en la misma columna \"valor\" donde también cae el "
        "monto de los productos de 1 sola unidad (ej. la segunda línea se ve como '2.000      X        "
        "2.512' más a la izquierda, con '5.025' al final de esa misma línea en la columna de valores). "
        "En ese caso 'cantidad' es ese primer número con 3 decimales (2.000 = 2 unidades) y 'monto' es "
        "el total al final de ESA MISMA línea, no el precio unitario de al lado de la 'X'. Si un "
        "producto NO tiene esa segunda línea, es 1 unidad y 'monto' es el único valor que aparece junto "
        "a su nombre. Si la boleta es de un solo producto o no se distinguen líneas, deja 'items' como "
        "lista vacía []. "
        "Responde SOLO con JSON válido sin texto ni comillas adicionales: "
        '{"monto": 12500, "comercio": "Copec Av. Principal", "fecha": "2024-01-15", '
        '"items": [{"descripcion": "Bencina 95", "cantidad": 1, "monto": 12500}, '
        '{"descripcion": "Mermelada Cuca", "cantidad": 2, "monto": 7546}]}'
    )

    # Re-compress image before sending. 800px was too small to read a dense
    # supermarket receipt's quantity column (cantidad kept coming back as 1
    # even when the line clearly showed "2x") — 1400px + higher JPEG quality
    # trades a bit more token cost for legibility on long itemized receipts.
    try:
        from PIL import Image as PilImage
        import io
        img_bytes = base64.b64decode(body.imagen_base64)
        pil_img = PilImage.open(io.BytesIO(img_bytes)).convert("RGB")
        MAX_SCAN_PX = 1400
        w, h = pil_img.size
        if w > MAX_SCAN_PX or h > MAX_SCAN_PX:
            scale = MAX_SCAN_PX / max(w, h)
            pil_img = pil_img.resize((int(w * scale), int(h * scale)), PilImage.LANCZOS)
        buf = io.BytesIO()
        pil_img.save(buf, format="JPEG", quality=78, optimize=True)
        scan_b64 = base64.b64encode(buf.getvalue()).decode()
    except Exception:
        scan_b64 = body.imagen_base64

    payload = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": scan_b64}},
                {"text": prompt},
            ]
        }],
        "generationConfig": {"maxOutputTokens": 1200, "temperature": 0},
    }

    extracted = None
    last_body = ""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent?key={api_key}",
                json=payload,
                headers={"content-type": "application/json"},
            )
            last_body = resp.text[:400]
            resp.raise_for_status()
            data = resp.json()
            try:
                usage = data.get("usageMetadata", {}) or {}
                from app.bot.ai_usage import log_usage
                log_usage(
                    provider="gemini",
                    model="gemini-3.1-flash-lite",
                    call_type="vision",
                    prompt_tokens=usage.get("promptTokenCount"),
                    completion_tokens=usage.get("candidatesTokenCount"),
                    total_tokens=usage.get("totalTokenCount"),
                )
            except Exception as e:
                logger.warning(f"Gemini scan usage logging skipped: {e}")
            raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if raw_text.startswith("```"):
                raw_text = raw_text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            extracted = json.loads(raw_text)
            logger.info("Gemini scan OK")
    except httpx.HTTPStatusError as e:
        logger.error(f"Gemini API error {e.response.status_code}: {last_body}")
        status = e.response.status_code
        if status == 400 and "API_KEY" in last_body.upper():
            raise HTTPException(status_code=502, detail="GEMINI_API_KEY inválida — verificá la key en Railway")
        if status == 429:
            raise HTTPException(status_code=429, detail=f"Límite de Gemini (429): {last_body[:300]}")
        raise HTTPException(status_code=502, detail=f"Error de Gemini ({status}): {last_body[:200]}")
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        logger.error(f"Gemini parse error: {e} — raw: {last_body[:200]}")
        raise HTTPException(status_code=502, detail="Gemini respondió en formato inesperado")
    except httpx.HTTPError as e:
        logger.error(f"Gemini http error: {e}")
        raise HTTPException(status_code=502, detail=f"Error de red al conectar con Gemini: {e}")

    # Keyword-based category matching (both levels — see _match_category_with_sub)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nombre, nivel, parent_id, keywords FROM gastos_categorias")
            cats = [{"id": r[0], "nombre": r[1], "nivel": r[2], "parent_id": r[3], "keywords": r[4]} for r in cur.fetchall()]

    raw_items_for_match = extracted.get("items") or []
    item_texts = [it.get("descripcion", "") for it in raw_items_for_match if isinstance(it, dict)]
    whole_receipt_text = f"{extracted.get('comercio', '')} {extracted.get('descripcion', '')}"
    cat1_id, cat2_id = _match_category_with_sub(item_texts + [whole_receipt_text], cats)

    # Flujo de Caja ledger suggestion (separate category vocabulary, learned
    # from what's been saved for this comercio before — see flujo_caja_router.py)
    flujo_caja_categoria_1, flujo_caja_categoria_2 = "", ""
    try:
        from app.booking.flujo_caja_router import lookup_producto_default
        fc_suggestion = lookup_producto_default(extracted.get("comercio", ""))
        if fc_suggestion:
            flujo_caja_categoria_1 = fc_suggestion.get("categoria_1", "") or ""
            flujo_caja_categoria_2 = fc_suggestion.get("categoria_2", "") or ""
    except Exception as e:
        logger.warning(f"flujo_caja producto-default lookup skipped: {e}")

    # Per-item category suggestion — a boleta with several distinct products
    # (e.g. a ferretería factura, one line per part) gets its own suggested
    # categoria1_id per line, resolved from whatever's already been learned
    # for that exact product description (see flujo_caja_router.py).
    items_out = []
    raw_items = extracted.get("items") or []
    if isinstance(raw_items, list) and raw_items:
        cats_by_name_nivel = {((c["nombre"] or "").strip().lower(), c["nivel"]): c["id"] for c in cats}
        try:
            from app.booking.flujo_caja_router import lookup_producto_default as _lookup
        except Exception:
            _lookup = None
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            desc = (item.get("descripcion") or "").strip()
            monto_item = item.get("monto")
            try:
                cantidad_item = float(item.get("cantidad") or 1)
            except (TypeError, ValueError):
                cantidad_item = 1
            if cantidad_item <= 0:
                cantidad_item = 1
            cat1_item_id, cat2_item_id = None, None
            if _lookup and desc:
                try:
                    sug = _lookup(desc)
                    if sug and sug.get("categoria_1"):
                        cat1_item_id = cats_by_name_nivel.get((sug["categoria_1"].strip().lower(), 1))
                    if sug and sug.get("categoria_2"):
                        cat2_item_id = cats_by_name_nivel.get((sug["categoria_2"].strip().lower(), 2))
                except Exception:
                    pass
            if not cat1_item_id and desc:
                cat1_item_id, cat2_item_id = _match_category_with_sub([desc], cats)
            items_out.append({
                "descripcion": desc, "monto": monto_item, "cantidad": cantidad_item,
                "categoria1_id": cat1_item_id, "categoria2_id": cat2_item_id,
            })

    return {
        "ok": True,
        "monto": extracted.get("monto"),
        "comercio": extracted.get("comercio", ""),
        "fecha": extracted.get("fecha"),
        "categoria1_id": cat1_id,
        "categoria2_id": cat2_id,
        "flujo_caja_categoria_1": flujo_caja_categoria_1,
        "flujo_caja_categoria_2": flujo_caja_categoria_2,
        "items": items_out,
    }


# ── Gastos CRUD ────────────────────────────────────────────────────────────────

@gastos_router.get("/api/admin/gastos")
async def list_gastos(year: int = 0, month: int = 0, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    conditions, params = [], []
    if year:
        conditions.append("EXTRACT(YEAR FROM g.fecha) = %s")
        params.append(year)
    if month:
        conditions.append("EXTRACT(MONTH FROM g.fecha) = %s")
        params.append(month)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    sql = f"""
        SELECT g.id, g.fecha, g.monto, g.descripcion, g.comercio, g.imagen_path,
               g.categoria1_id, c1.nombre, c1.color, c1.icono,
               g.categoria2_id, c2.nombre, c2.color, c2.icono,
               g.notas, g.created_at, COALESCE(g.tipo_documento, 'boleta'),
               COALESCE(g.incluir_en_utilidad, TRUE), COALESCE(g.creado_por, '')
        FROM gastos g
        LEFT JOIN gastos_categorias c1 ON g.categoria1_id = c1.id
        LEFT JOIN gastos_categorias c2 ON g.categoria2_id = c2.id
        {where}
        ORDER BY g.fecha DESC, g.id DESC
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    items_by_gasto: dict = {}
    gasto_ids = [r[0] for r in rows]
    if gasto_ids:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT gi.gasto_id, gi.id, gi.descripcion, gi.monto, gi.categoria1_id, "
                    "c1.nombre, c1.color, c1.icono, gi.categoria2_id, c2.nombre, "
                    "COALESCE(gi.incluir_en_remuneraciones, TRUE), gi.iva_incluido, "
                    "COALESCE(gi.cantidad, 1) "
                    "FROM gastos_items gi "
                    "LEFT JOIN gastos_categorias c1 ON gi.categoria1_id = c1.id "
                    "LEFT JOIN gastos_categorias c2 ON gi.categoria2_id = c2.id "
                    "WHERE gi.gasto_id = ANY(%s) ORDER BY gi.id",
                    (gasto_ids,),
                )
                for r in cur.fetchall():
                    cantidad = float(r[12] or 1)
                    monto = r[3] or 0
                    items_by_gasto.setdefault(r[0], []).append({
                        "id": r[1], "descripcion": r[2] or "", "monto": monto,
                        "cantidad": cantidad, "monto_unitario": round(monto / cantidad) if cantidad else monto,
                        "categoria1_id": r[4], "categoria1_nombre": r[5] or "",
                        "categoria1_color": r[6] or "#6b7280", "categoria1_icono": r[7] or "📌",
                        "categoria2_id": r[8], "categoria2_nombre": r[9] or "",
                        "incluir_en_remuneraciones": r[10], "iva_incluido": r[11],
                    })

    def _build_row(r):
        m = r[2] or 0
        tdoc = r[16] or "boleta"
        neto = monto_neto(m, tdoc)
        return {
            "id": r[0], "fecha": str(r[1]), "monto": m,
            "monto_neto": neto,
            "iva_credito": (m - neto) if tdoc == "factura" else 0,
            "tipo_documento": tdoc,
            "incluir_en_utilidad": r[17] if r[17] is not None else True,
            "descripcion": r[3] or "", "comercio": r[4] or "",
            "imagen_path": r[5] or "",
            "categoria1_id": r[6],
            "categoria1_nombre": r[7] or "",
            "categoria1_color": r[8] or "#6b7280",
            "categoria1_icono": r[9] or "📌",
            "categoria2_id": r[10],
            "categoria2_nombre": r[11] or "",
            "categoria2_color": r[12] or "#6b7280",
            "categoria2_icono": r[13] or "📌",
            "notas": r[14] or "",
            "created_at": r[15].isoformat() if r[15] else "",
            "creado_por": r[18] or "",
            "items": items_by_gasto.get(r[0], []),
        }

    return {"ok": True, "gastos": [_build_row(r) for r in rows]}


async def _create_gasto_internal(body: "GastoCreate", creado_por: str) -> dict:
    """Does the actual INSERT + items/ledger side effects for a new gasto.
    Split out from the POST route handler so the WhatsApp flow
    (webhook.py's _finalize_pending_gasto) can pass an already-resolved
    uploader name (from the sender's phone) instead of an x-admin-key
    header, which it doesn't have."""
    imagen_path = ""
    if body.imagen_base64:
        try:
            os.makedirs(GASTOS_IMG_DIR, exist_ok=True)
            img_data = base64.b64decode(body.imagen_base64)
            ext = ".png" if "png" in body.imagen_mime else ".jpg"
            filename = f"gasto_{int(time.time() * 1000)}{ext}"
            with open(os.path.join(GASTOS_IMG_DIR, filename), "wb") as fh:
                fh.write(img_data)
            imagen_path = f"/static/images/gastos/{filename}"
        except Exception as e:
            logger.error(f"Error saving gasto image: {e}")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO gastos (fecha, monto, descripcion, comercio, imagen_path, "
                "categoria1_id, categoria2_id, tipo_documento, incluir_en_utilidad, notas, creado_por) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (body.fecha, body.monto, body.descripcion, body.comercio,
                 imagen_path, body.categoria1_id, body.categoria2_id,
                 body.tipo_documento, body.incluir_en_utilidad, body.notas, creado_por),
            )
            (new_id,) = cur.fetchone()
        conn.commit()

    items = _build_items_for_gasto(body)
    _save_gastos_items(new_id, items)

    try:
        from app.booking.flujo_caja_router import create_movimientos_from_gasto
        create_movimientos_from_gasto(
            gasto_id=new_id, fecha=body.fecha, notas=body.notas, tipo_documento=body.tipo_documento,
            origen=body.origen, items=items,
        )
    except Exception as e:
        logger.warning(f"flujo_caja movimiento skipped for gasto {new_id}: {e}")

    return {"ok": True, "id": new_id, "imagen_path": imagen_path}


@gastos_router.post("/api/admin/gastos")
async def create_gasto(body: GastoCreate, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    from app.booking.admin_router import resolve_admin_name
    creado_por = resolve_admin_name(x_admin_key)
    return await _create_gasto_internal(body, creado_por)


@gastos_router.put("/api/admin/gastos/{gasto_id}")
async def update_gasto(gasto_id: int, body: GastoCreate, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    imagen_path = None
    if body.imagen_base64:
        try:
            os.makedirs(GASTOS_IMG_DIR, exist_ok=True)
            img_data = base64.b64decode(body.imagen_base64)
            ext = ".png" if "png" in body.imagen_mime else ".jpg"
            filename = f"gasto_{int(time.time() * 1000)}{ext}"
            with open(os.path.join(GASTOS_IMG_DIR, filename), "wb") as fh:
                fh.write(img_data)
            imagen_path = f"/static/images/gastos/{filename}"
        except Exception as e:
            logger.error(f"Error saving gasto image: {e}")

    with get_connection() as conn:
        with conn.cursor() as cur:
            if imagen_path:
                cur.execute(
                    "UPDATE gastos SET fecha=%s, monto=%s, descripcion=%s, comercio=%s, "
                    "imagen_path=%s, categoria1_id=%s, categoria2_id=%s, "
                    "tipo_documento=%s, incluir_en_utilidad=%s, notas=%s, updated_at=NOW() "
                    "WHERE id=%s",
                    (body.fecha, body.monto, body.descripcion, body.comercio,
                     imagen_path, body.categoria1_id, body.categoria2_id,
                     body.tipo_documento, body.incluir_en_utilidad, body.notas, gasto_id),
                )
            else:
                cur.execute(
                    "UPDATE gastos SET fecha=%s, monto=%s, descripcion=%s, comercio=%s, "
                    "categoria1_id=%s, categoria2_id=%s, "
                    "tipo_documento=%s, incluir_en_utilidad=%s, notas=%s, updated_at=NOW() "
                    "WHERE id=%s",
                    (body.fecha, body.monto, body.descripcion, body.comercio,
                     body.categoria1_id, body.categoria2_id,
                     body.tipo_documento, body.incluir_en_utilidad, body.notas, gasto_id),
                )
        conn.commit()

    items = _build_items_for_gasto(body)
    _save_gastos_items(gasto_id, items)

    # Resync the Flujo de Caja ledger rows for this gasto so an edit (added/
    # removed/recategorized item) doesn't leave stale movimientos behind —
    # same cleanup delete_gasto() does below, then recreate from scratch.
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM flujo_caja_movimientos WHERE gasto_id=%s", (gasto_id,))
                old_fc_ids = [r[0] for r in cur.fetchall()]
        if old_fc_ids:
            from app.booking.sheets_sync import clear_row
            for fc_id in old_fc_ids:
                try:
                    clear_row(fc_id)
                except Exception as e:
                    logger.warning(f"Sheets clear skipped while updating gasto {gasto_id}: {e}")
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM flujo_caja_movimientos WHERE id = ANY(%s)", (old_fc_ids,))
                conn.commit()

        from app.booking.flujo_caja_router import create_movimientos_from_gasto
        create_movimientos_from_gasto(
            gasto_id=gasto_id, fecha=body.fecha, notas=body.notas, tipo_documento=body.tipo_documento,
            origen=body.origen, items=items,
        )
    except Exception as e:
        logger.warning(f"flujo_caja movimiento resync skipped for gasto {gasto_id}: {e}")

    return {"ok": True}


@gastos_router.delete("/api/admin/gastos/{gasto_id}")
async def delete_gasto(gasto_id: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT imagen_path FROM gastos WHERE id=%s", (gasto_id,))
            row = cur.fetchone()
            if row and row[0]:
                rel = row[0].replace("/static/", "", 1)
                full_path = os.path.join(STATIC_DIR, rel)
                if os.path.exists(full_path):
                    try:
                        os.remove(full_path)
                    except Exception:
                        pass
            # A gasto can have one or more flujo_caja_movimientos rows (one
            # per line item) — the FK is ON DELETE SET NULL, so without this
            # they'd survive as orphaned ledger rows instead of disappearing
            # together with the gasto they came from.
            cur.execute("SELECT id FROM flujo_caja_movimientos WHERE gasto_id=%s", (gasto_id,))
            fc_ids = [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM gastos WHERE id=%s", (gasto_id,))
        conn.commit()

    if fc_ids:
        try:
            from app.booking.sheets_sync import clear_row
            for fc_id in fc_ids:
                clear_row(fc_id)
        except Exception as e:
            logger.warning(f"Sheets clear skipped while deleting gasto {gasto_id}: {e}")
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM flujo_caja_movimientos WHERE id = ANY(%s)", (fc_ids,))
            conn.commit()

    return {"ok": True}


class GastoItemFlags(BaseModel):
    incluir_en_remuneraciones: Optional[bool] = None
    iva_incluido: Optional[bool] = None


@gastos_router.patch("/api/admin/gastos/items/{item_id}")
async def update_gasto_item_flags(item_id: int, body: GastoItemFlags, x_admin_key: str = Header("")):
    """Toggle a single gastos_item's incluir_en_remuneraciones/iva_incluido
    without resaving the whole gasto (update_gasto's _save_gastos_items
    does a delete-all/insert-all of items, too heavy for one checkbox) —
    used by both the Gastos form and the Remuneraciones boleta-detail
    modal so the two stay on one persistence path."""
    _check_auth(x_admin_key)
    updates, params = [], []
    if body.incluir_en_remuneraciones is not None:
        updates.append("incluir_en_remuneraciones=%s")
        params.append(body.incluir_en_remuneraciones)
    if "iva_incluido" in body.model_fields_set:
        updates.append("iva_incluido=%s")
        params.append(body.iva_incluido)
    if not updates:
        raise HTTPException(status_code=400, detail="Nothing to update")
    params.append(item_id)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE gastos_items SET {', '.join(updates)} WHERE id=%s", params)
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Item no encontrado")
        conn.commit()
    return {"ok": True}


# ── Costos de Insumos (price-history per product/provider) ────────────────

@gastos_router.get("/api/admin/gastos/insumos")
async def list_gastos_insumos(q: str = "", year: int = 0, month: int = 0, x_admin_key: str = Header("")):
    """Flat list of every gasto line item ever saved, with its parent
    receipt's provider (comercio) and date — a product's price history is
    just this list grouped by producto/proveedor, done client-side (same
    pattern as the Gastos KPI cards). `q` is an optional accent/case-
    insensitive substring filter on descripcion, applied in Python since the
    dataset here is small and this avoids a Postgres unaccent dependency."""
    _check_auth(x_admin_key)
    conditions, params = [], []
    if year:
        conditions.append("EXTRACT(YEAR FROM g.fecha) = %s")
        params.append(year)
    if month:
        conditions.append("EXTRACT(MONTH FROM g.fecha) = %s")
        params.append(month)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    sql = f"""
        SELECT gi.id, gi.gasto_id, gi.descripcion, gi.monto, g.comercio, g.fecha,
               gi.categoria1_id, c1.nombre, c1.color, c1.icono, gi.categoria2_id, c2.nombre,
               COALESCE(gi.cantidad, 1)
        FROM gastos_items gi
        JOIN gastos g ON gi.gasto_id = g.id
        LEFT JOIN gastos_categorias c1 ON gi.categoria1_id = c1.id
        LEFT JOIN gastos_categorias c2 ON gi.categoria2_id = c2.id
        {where}
        ORDER BY g.fecha DESC, gi.id DESC
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    q_folded = _fold(q) if q else ""
    out = []
    for r in rows:
        descripcion = r[2] or ""
        if q_folded and q_folded not in _fold(descripcion):
            continue
        monto = r[3] or 0
        cantidad = float(r[12] or 1)
        out.append({
            "id": r[0], "gasto_id": r[1], "descripcion": descripcion, "monto": monto,
            "cantidad": cantidad, "monto_unitario": round(monto / cantidad) if cantidad else monto,
            "proveedor": r[4] or "", "fecha": str(r[5]) if r[5] else None,
            "categoria1_id": r[6], "categoria1_nombre": r[7] or "",
            "categoria1_color": r[8] or "#6b7280", "categoria1_icono": r[9] or "📌",
            "categoria2_id": r[10], "categoria2_nombre": r[11] or "",
        })
    return {"ok": True, "items": out}
