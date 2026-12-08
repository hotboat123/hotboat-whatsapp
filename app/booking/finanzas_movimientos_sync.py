"""Read-only, one-way ingestion of Tomás's real finance ledger
("Finanzas_HotBoat_5" spreadsheet, "Movimientos" tab) into
finanzas_movimientos — this is the spreadsheet Tomás actually maintains
day to day (2800+ rows), not the older "Flujo de Caja HotBoat" one that
app/booking/sheets_sync.py syncs bidirectionally.

The app NEVER writes back to this spreadsheet. Each pass re-reads the
whole "Movimientos" tab and replaces the table's contents wholesale
(truncate + bulk insert) — simpler and safer than incremental upsert
since this is strictly one-directional and ~2800 rows is cheap to
regenerate every pass.

"Movimientos" already computes its own "Tipo de flujo" column
(Operación/Financiamiento/Inversión) via spreadsheet formulas driven by
its "Mapeo" tab, so remuneraciones_router.py's "costos marcados" filters
on tipo_de_flujo='Operación' AND cargos>0 directly — no need to also
ingest "Mapeo".

No-ops cleanly (logs once, returns) when GOOGLE_SERVICE_ACCOUNT_JSON isn't
configured yet — same pattern as sheets_sync.py.
"""
import logging
from datetime import date, datetime

from app.config import get_settings
from app.db.connection import get_connection

logger = logging.getLogger(__name__)

TAB_MOVIMIENTOS = "Movimientos"

_client = None
_client_checked = False


def _ensure_tables():
    sql = """
    CREATE TABLE IF NOT EXISTS finanzas_movimientos (
        id SERIAL PRIMARY KEY,
        fecha DATE,
        descripcion TEXT DEFAULT '',
        observaciones TEXT DEFAULT '',
        cargos INTEGER,
        abonos INTEGER,
        categoria_1 TEXT DEFAULT '',
        categoria_2 TEXT DEFAULT '',
        tipo_de_flujo TEXT DEFAULT '',
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_finanzas_mov_fecha ON finanzas_movimientos(fecha);
    ALTER TABLE finanzas_movimientos ADD COLUMN IF NOT EXISTS observaciones TEXT DEFAULT '';
    -- "Facturado o IVA" (texto libre: "factura"/"boleta") agregada por Tomás en
    -- la pestaña Movimientos — usada por remuneraciones_router.py para saber
    -- qué costos llevan IVA recuperable al calcular "costos marcados".
    ALTER TABLE finanzas_movimientos ADD COLUMN IF NOT EXISTS facturado_o_iva TEXT DEFAULT '';
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
        logger.info("✅ finanzas_movimientos table ready")
    except Exception as e:
        logger.error(f"finanzas_movimientos_sync _ensure_tables: {e}")


def _get_spreadsheet():
    global _client, _client_checked
    settings = get_settings()
    if not settings.google_service_account_json or not settings.google_finanzas_sheet_id:
        if not _client_checked:
            logger.info("Finanzas sync: GOOGLE_SERVICE_ACCOUNT_JSON/GOOGLE_FINANZAS_SHEET_ID no configurados — sync deshabilitado por ahora")
            _client_checked = True
        return None
    _client_checked = True
    try:
        if _client is None:
            import gspread
            from google.oauth2.service_account import Credentials
            import json as _json
            info = _json.loads(settings.google_service_account_json)
            scopes = ["https://www.googleapis.com/auth/spreadsheets"]
            creds = Credentials.from_service_account_info(info, scopes=scopes)
            _client = gspread.authorize(creds)
        return _client.open_by_key(settings.google_finanzas_sheet_id)
    except Exception as e:
        logger.error(f"Finanzas sync: no se pudo abrir el Sheet: {e}")
        return None


def _parse_fecha(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parse_monto(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    negative = raw.startswith("(") and raw.endswith(")")
    digits = "".join(c for c in raw if c.isdigit())
    if not digits:
        return None
    val = int(digits)
    return -val if negative else val


def sync_once() -> dict:
    sh = _get_spreadsheet()
    if sh is None:
        return {"skipped": True}

    try:
        ws = sh.worksheet(TAB_MOVIMIENTOS)
        values = ws.get_all_values()
    except Exception as e:
        logger.error(f"Finanzas sync: no se pudo leer {TAB_MOVIMIENTOS}: {e}")
        return {"error": str(e)}

    if not values:
        return {"rows": 0}

    header = [h.strip() for h in values[0]]
    idx = {h: i for i, h in enumerate(header)}
    required = ["Fecha", "Descripción", "Cargos", "Abonos", "Categoría 1", "Categoría_2", "Tipo de flujo", "Observaciones"]
    missing = [c for c in required if c not in idx]
    if missing:
        logger.error(f"Finanzas sync: faltan columnas esperadas en {TAB_MOVIMIENTOS}: {missing}")
        return {"error": f"missing columns: {missing}"}
    # Opcional: no todas las hojas la tienen todavía, así que no bloquea el sync si falta.
    has_facturado_col = "Facturado o IVA" in idx

    def _cell(row, name):
        i = idx[name]
        return row[i] if i < len(row) else ""

    rows_to_insert = []
    for row in values[1:]:
        if not row or not any(c.strip() for c in row):
            continue
        fecha = _parse_fecha(_cell(row, "Fecha"))
        if fecha is None:
            continue
        rows_to_insert.append((
            fecha,
            _cell(row, "Descripción").strip(),
            _cell(row, "Observaciones").strip(),
            _parse_monto(_cell(row, "Cargos")),
            _parse_monto(_cell(row, "Abonos")),
            _cell(row, "Categoría 1").strip(),
            _cell(row, "Categoría_2").strip(),
            _cell(row, "Tipo de flujo").strip(),
            _cell(row, "Facturado o IVA").strip() if has_facturado_col else "",
        ))

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("TRUNCATE finanzas_movimientos RESTART IDENTITY")
                cur.executemany(
                    "INSERT INTO finanzas_movimientos "
                    "(fecha, descripcion, observaciones, cargos, abonos, categoria_1, categoria_2, tipo_de_flujo, facturado_o_iva) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    rows_to_insert,
                )
            conn.commit()
    except Exception as e:
        logger.error(f"Finanzas sync: no se pudo escribir en la BD: {e}")
        return {"error": str(e)}

    return {"rows": len(rows_to_insert)}
