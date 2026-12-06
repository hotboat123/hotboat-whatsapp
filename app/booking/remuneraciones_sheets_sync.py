"""Bidirectional sync between the Sistema de Remuneraciones and Google
Sheets — reuses the exact same spreadsheet/credentials as
app/booking/sheets_sync.py (GOOGLE_SERVICE_ACCOUNT_JSON +
GOOGLE_FLUJO_CAJA_SHEET_ID), adding five new tabs inside it instead of a
separate spreadsheet, so no extra setup/sharing is needed.

What's bidirectional and what's not:
- "Mensual": Leña is hand-typed, so it's read back and upserted into
  remuneraciones_costos_manuales. Ingresos/costos marcados/marketing/
  utilidad are computed and pushed every pass — editing them doesn't
  persist.
- "Roles": the 2 toggles + each role's N° personas/%/scorecard/sueldo
  base are hand-typed config, so they're read back into the
  remuneraciones_cascada operator_setting (see _pull_roles_config). The
  "Resultado del mes actual" block is computed and pushed every pass.
- "Trabajadores": Nombre/Rol/Fecha Ingreso/Fecha Salida/Activo are
  hand-typed, read back into remuneraciones_trabajadores (see
  _pull_trabajadores) — never deletes anyone, only creates/updates.
- "Semanal"/"Diario"/"Costos Detalle"/"Pagos y Vesting": fully computed,
  push-only — the per-categoría breakdown behind "costos marcados", and
  the per-trabajador payment/vesting ledger (see _build_pagos_vesting_rows).

No-ops cleanly (logs once, returns) when GOOGLE_SERVICE_ACCOUNT_JSON isn't
configured yet — same pattern as sheets_sync.py.
"""
import calendar as _cal
import logging
from collections import defaultdict
from datetime import date, timedelta
from typing import Dict

from app.config import get_settings
from app.db.connection import get_connection

logger = logging.getLogger(__name__)

TAB_MENSUAL = "Remuneraciones Mensual"
TAB_SEMANAL = "Remuneraciones Semanal"
TAB_DIARIO = "Remuneraciones Diario"
TAB_ROLES = "Remuneraciones Roles"
TAB_COSTOS_DETALLE = "Remuneraciones Costos Detalle"

HEADER_MENSUAL = ["Mes", "Ingresos", "Costos marcados", "Marketing", "Leña", "Otros manuales", "Utilidad estimada"]
HEADER_SEMANAL = ["Semana", "Ingresos", "Costos marcados", "Marketing", "Utilidad parcial"]
HEADER_DIARIO = ["Fecha", "Ingresos", "Costos marcados", "Marketing"]
HEADER_COSTOS_DETALLE = ["Mes", "Categoría 1", "Categoría 2", "Monto"]

# Columnas de pago por rol — se agregan al final de Mensual/Semanal/Diario
# (aplicando _calc_remuneraciones_cascada a los números de cada fila, no
# solo al mes actual). Agrupadas como columnas colapsables nativas de
# Sheets al crear la pestaña, para que Tomás pueda mostrarlas/ocultarlas.
HEADER_ROLES_PAGO = ["Pago Vendedor", "Pago Ayudante", "Pago Assistant Manager", "Pago Manager"]

# Etiquetas de la pestaña Roles — una fila por etiqueta en columna A. El
# pull busca por texto (no por posición), así Tomás puede reordenar filas
# sin romper el parseo.
_LABEL_BASE_VENDEDOR = "Base de cálculo del vendedor (venta/utilidad)"
_LABEL_MODO_AM_MANAGER = "Cómo cobran Assistant Manager y Manager (secuencial/mismo_monto)"
_ROLES_LABELS = {
    "vendedor": "Vendedor",
    "ayudante": "Ayudante",
    "assistant_manager": "Assistant Manager",
    "manager": "Manager",
}
HEADER_ROLES_TABLA = ["Rol", "N° de personas", "% del rol", "Scorecard", "Sueldo Base Mensual"]

TAB_TRABAJADORES = "Remuneraciones Trabajadores"
TAB_PAGOS_VESTING = "Remuneraciones Pagos y Vesting"
HEADER_TRABAJADORES = ["Nombre", "Rol", "Fecha Ingreso", "Fecha Salida", "Activo"]
HEADER_PAGOS_VESTING = [
    "Nombre", "Rol", "Período",
    "Total/Pago Período", "Sueldo Pagado", "Bono Calculado",
    "Pago Instantáneo (2/3)", "Pago Diferido (1/3)", "Fecha Pago Diferido", "Estado Diferido",
    "Pagado Real (Finanzas_HotBoat_5)", "Saldo Pendiente",
]
_ROLES_TRIMESTRALES = {"manager", "assistant_manager"}

# Leña column index in HEADER_MENSUAL (0-based) — kept in sync with that
# list on purpose, not derived, so a header reorder doesn't silently
# repoint the pull.
_COL_LENA = 4

MESES_ATRAS = 12  # ventana de la pestaña Mensual
DIAS_RECIENTES = 60  # ventana de Diario/Semanal

_client = None
_client_checked = False


def _months_ago(d: date, n: int) -> date:
    m = d.month - n
    y = d.year
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, 1)


def _get_spreadsheet():
    global _client, _client_checked
    settings = get_settings()
    if not settings.google_service_account_json or not settings.google_flujo_caja_sheet_id:
        if not _client_checked:
            logger.info("Remuneraciones sheet sync: GOOGLE_SERVICE_ACCOUNT_JSON/GOOGLE_FLUJO_CAJA_SHEET_ID no configurados — sync deshabilitado por ahora")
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
        return _client.open_by_key(settings.google_flujo_caja_sheet_id)
    except Exception as e:
        logger.error(f"Remuneraciones sheet sync: no se pudo abrir el Sheet: {e}")
        return None


def _get_or_create_tab(sh, title: str, header: list = None, group_cols: tuple = None):
    """group_cols=(start_idx, end_idx), 0-based half-open range: only
    applied on first creation (adding the same dimension group on every
    sync pass would just nest it deeper and deeper — see
    _ensure_column_group for the one-off retrofit path on tabs that
    already existed before this column was added)."""
    import gspread
    try:
        ws = sh.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=title, rows=200, cols=max(8, len(header or []) + 2))
        if header:
            ws.update("A1", [header])
        if group_cols:
            _ensure_column_group(sh, ws, *group_cols)
    return ws


def _ensure_column_group(sh, ws, start_idx: int, end_idx: int) -> None:
    """Adds a native collapsible column group over [start_idx, end_idx)
    (0-based) — only called right after creating a tab, never on a
    regular sync pass, so it can't accumulate nested groups. Cosmetic
    only; must never break the data push."""
    try:
        sh.batch_update({
            "requests": [{
                "addDimensionGroup": {
                    "range": {
                        "sheetId": ws.id,
                        "dimension": "COLUMNS",
                        "startIndex": start_idx,
                        "endIndex": end_idx,
                    }
                }
            }]
        })
    except Exception as e:
        logger.warning(f"Remuneraciones sheet sync: no se pudo agrupar columnas en {ws.title}: {e}")


def _manuales_desglosados_por_mes(d_from: date, d_to: date) -> Dict[str, dict]:
    sql = """
        SELECT to_char(mes, 'YYYY-MM'), concepto, COALESCE(SUM(monto), 0)
        FROM remuneraciones_costos_manuales
        WHERE mes >= date_trunc('month', %s::date) AND mes <= %s
        GROUP BY to_char(mes, 'YYYY-MM'), concepto
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to))
            rows = cur.fetchall()
    out: Dict[str, dict] = defaultdict(lambda: {"Leña": 0, "otros": 0})
    for mk, concepto, monto in rows:
        monto = int(monto or 0)
        if concepto == "Leña":
            out[mk]["Leña"] += monto
        else:
            out[mk]["otros"] += monto
    return out


def _pull_manuales(ws_mensual) -> int:
    """Lee la columna Leña de la pestaña Mensual (tal cual la dejó Tomás
    editando a mano) y la vuelca a remuneraciones_costos_manuales cuando
    difiere del valor actual en la BD."""
    try:
        values = ws_mensual.get_all_values()
    except Exception as e:
        logger.error(f"Remuneraciones sheet sync: no se pudo leer {TAB_MENSUAL}: {e}")
        return 0
    if not values:
        return 0

    updated = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for row in values[1:]:
                if not row or not row[0].strip():
                    continue
                mes_str = row[0].strip()
                try:
                    mes_date = date.fromisoformat(mes_str if len(mes_str) == 10 else f"{mes_str}-01")
                except ValueError:
                    continue
                mes_date = mes_date.replace(day=1)

                for concepto, col_idx in (("Leña", _COL_LENA),):
                    raw = row[col_idx].strip() if len(row) > col_idx else ""
                    digits = "".join(c for c in raw if c.isdigit())
                    sheet_val = int(digits) if digits else 0

                    cur.execute(
                        "SELECT monto FROM remuneraciones_costos_manuales WHERE mes=%s AND concepto=%s",
                        (mes_date, concepto),
                    )
                    existing = cur.fetchone()
                    db_val = int(existing[0]) if existing else 0
                    if sheet_val == db_val:
                        continue
                    if existing is None and sheet_val == 0:
                        continue  # nothing to create — both sides are effectively empty

                    cur.execute(
                        "INSERT INTO remuneraciones_costos_manuales (mes, concepto, monto) "
                        "VALUES (%s,%s,%s) "
                        "ON CONFLICT (mes, concepto) DO UPDATE SET monto=EXCLUDED.monto, updated_at=NOW()",
                        (mes_date, concepto, sheet_val),
                    )
                    updated += 1
        conn.commit()
    return updated


def _parse_pct(raw: str) -> float:
    cleaned = raw.replace("%", "").replace(",", ".").strip()
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


def _parse_int(raw: str) -> int:
    digits = "".join(c for c in raw if c.isdigit())
    return int(digits) if digits else 0


def _pull_roles_config(ws) -> int:
    """Lee la pestaña Roles por ETIQUETA en columna A (no por posición de
    fila, así Tomás puede reordenar sin romper el parseo) y la vuelca al
    operator_setting remuneraciones_cascada. Una etiqueta/rol que no
    aparece en la hoja conserva su valor actual en la BD — igual que
    clear_row en sheets_sync.py, nunca se borra nada por accidente."""
    from app.booking.remuneraciones_router import _get_cascada_config, _set_cascada_config, _ROLES_ORDEN

    try:
        values = ws.get_all_values()
    except Exception as e:
        logger.error(f"Remuneraciones sheet sync: no se pudo leer {TAB_ROLES}: {e}")
        return 0
    if not values:
        return 0

    cmap = {row[0].strip().lower(): row for row in values if row and row[0].strip()}
    current = _get_cascada_config()
    new_config = {
        "base_vendedor": current["base_vendedor"],
        "modo_am_manager": current["modo_am_manager"],
        "roles": {r: dict(current["roles"][r]) for r in _ROLES_ORDEN},
    }

    base_row = cmap.get(_LABEL_BASE_VENDEDOR.lower())
    if base_row and len(base_row) > 1 and base_row[1].strip().lower() in ("venta", "utilidad"):
        new_config["base_vendedor"] = base_row[1].strip().lower()

    modo_row = cmap.get(_LABEL_MODO_AM_MANAGER.lower())
    if modo_row and len(modo_row) > 1 and modo_row[1].strip().lower() in ("secuencial", "mismo_monto"):
        new_config["modo_am_manager"] = modo_row[1].strip().lower()

    for key, label in _ROLES_LABELS.items():
        row = cmap.get(label.lower())
        if not row:
            continue
        new_config["roles"][key] = {
            "n_personas": _parse_int(row[1]) if len(row) > 1 else 0,
            "pct": _parse_pct(row[2]) if len(row) > 2 else 0.0,
            "scorecard": _parse_pct(row[3]) if len(row) > 3 else 1.0,
            "sueldo_base": _parse_int(row[4]) if len(row) > 4 else 0,
        }

    if new_config != current:
        _set_cascada_config(new_config)
        return 1
    return 0


def _parse_fecha_dmy_or_iso(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    from datetime import datetime
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parse_bool_activo(raw: str) -> bool:
    raw = (raw or "").strip().lower()
    return raw not in ("false", "no", "0", "inactivo")


def _pull_trabajadores(ws) -> int:
    """Lee Nombre/Rol/Fecha Ingreso/Fecha Salida/Activo y crea/actualiza en
    remuneraciones_trabajadores — matchea por nombre (case-insensitive),
    nunca borra a nadie por una fila vacía o eliminada en la Sheet (mismo
    criterio que el resto del sync: solo crea/actualiza)."""
    from app.booking.remuneraciones_router import _ROLES_ORDEN

    try:
        values = ws.get_all_values()
    except Exception as e:
        logger.error(f"Remuneraciones sheet sync: no se pudo leer {TAB_TRABAJADORES}: {e}")
        return 0
    if not values:
        return 0

    updated = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for row in values[1:]:
                if not row or not row[0].strip():
                    continue
                nombre = row[0].strip()
                rol = (row[1].strip().lower().replace(" ", "_") if len(row) > 1 else "")
                if rol not in _ROLES_ORDEN:
                    continue
                fecha_ingreso = _parse_fecha_dmy_or_iso(row[2] if len(row) > 2 else "")
                if fecha_ingreso is None:
                    continue
                fecha_salida = _parse_fecha_dmy_or_iso(row[3] if len(row) > 3 else "")
                activo = _parse_bool_activo(row[4] if len(row) > 4 else "true")

                cur.execute(
                    "SELECT id, rol, fecha_ingreso, fecha_salida, activo FROM remuneraciones_trabajadores "
                    "WHERE lower(nombre) = lower(%s)", (nombre,),
                )
                existing = cur.fetchone()
                if existing is None:
                    cur.execute(
                        "INSERT INTO remuneraciones_trabajadores (nombre, rol, fecha_ingreso, fecha_salida, activo) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (nombre, rol, fecha_ingreso, fecha_salida, activo),
                    )
                    updated += 1
                else:
                    trabajador_id, rol_prev, ingreso_prev, salida_prev, activo_prev = existing
                    if (rol_prev, ingreso_prev, salida_prev, activo_prev) != (rol, fecha_ingreso, fecha_salida, activo):
                        cur.execute(
                            "UPDATE remuneraciones_trabajadores SET rol=%s, fecha_ingreso=%s, "
                            "fecha_salida=%s, activo=%s, updated_at=NOW() WHERE id=%s",
                            (rol, fecha_ingreso, fecha_salida, activo, trabajador_id),
                        )
                        if activo_prev and not activo:
                            cur.execute(
                                "UPDATE remuneraciones_bonos_trimestrales SET estado_diferido='perdido', updated_at=NOW() "
                                "WHERE trabajador_id=%s AND estado_diferido='pendiente'",
                                (trabajador_id,),
                            )
                        updated += 1
        conn.commit()
    return updated


def _build_pagos_vesting_rows() -> list:
    """Aplana remuneraciones_bonos_trimestrales/_mensuales + pago real
    (match por nombre en finanzas_movimientos) en filas listas para la
    Sheet — un trabajador por fila/período."""
    from app.booking.remuneraciones_router import (
        _pagos_reales_por_trabajador, _meses_del_trimestre, _sumar_meses, _mes_esta_activo,
        _ROL_PAGO_FIELD, _ROL_PAGO_FIELD_MENSUAL,
    )

    rows = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, nombre, rol, fecha_ingreso, fecha_salida FROM remuneraciones_trabajadores ORDER BY nombre"
            )
            trabajadores = cur.fetchall()

            for t_id, nombre, rol, fecha_ingreso, fecha_salida in trabajadores:
                trabajador = {"fecha_ingreso": fecha_ingreso, "fecha_salida": fecha_salida}
                if rol in _ROL_PAGO_FIELD:
                    cur.execute(
                        "SELECT anio, trimestre, total_trimestre, sueldo_pagado_trimestre, bono_trimestre, "
                        "pago_instantaneo, pago_diferido, fecha_pago_diferido, estado_diferido "
                        "FROM remuneraciones_bonos_trimestrales WHERE trabajador_id=%s ORDER BY anio, trimestre",
                        (t_id,),
                    )
                    for anio, trimestre, total, sueldo_pagado, bono, pago_inst, pago_dif, fecha_dif, estado in cur.fetchall():
                        meses_activos = [m for m in _meses_del_trimestre(anio, trimestre) if _mes_esta_activo(trabajador, m)]
                        if meses_activos:
                            d_from = meses_activos[0]
                            ultimo = meses_activos[-1]
                            d_to = date(ultimo.year, ultimo.month, _cal.monthrange(ultimo.year, ultimo.month)[1])
                            pagado_real = _pagos_reales_por_trabajador(nombre, d_from, d_to)
                        else:
                            pagado_real = 0
                        pago_dif_vigente = pago_dif if estado == "pendiente" else 0
                        saldo = (sueldo_pagado + pago_inst + pago_dif_vigente) - pagado_real
                        rows.append([
                            nombre, _ROLES_LABELS.get(rol, rol), f"{anio}-T{trimestre}",
                            total, sueldo_pagado, bono, pago_inst, pago_dif, str(fecha_dif), estado,
                            pagado_real, saldo,
                        ])
                elif rol in _ROL_PAGO_FIELD_MENSUAL:
                    cur.execute(
                        "SELECT mes, estimado_avance, final_recalculado, liquidacion "
                        "FROM remuneraciones_bonos_mensuales WHERE trabajador_id=%s ORDER BY mes",
                        (t_id,),
                    )
                    for mes, avance, final, liquidacion in cur.fetchall():
                        d_to = date(mes.year, mes.month, _cal.monthrange(mes.year, mes.month)[1])
                        pagado_real = _pagos_reales_por_trabajador(nombre, mes, d_to)
                        debido = final if final is not None else avance
                        rows.append([
                            nombre, _ROLES_LABELS.get(rol, rol), mes.strftime("%Y-%m"),
                            debido, "", "",
                            avance, (liquidacion if liquidacion is not None else 0),
                            str(_sumar_meses(mes, 1)), ("liquidado" if final is not None else "pendiente"),
                            pagado_real, debido - pagado_real,
                        ])
    return rows


def _pago_roles_cols(ventas_netas: float, utilidad_antes: float, config: dict) -> list:
    """Aplica _calc_remuneraciones_cascada a un período (día/semana/mes) y
    devuelve solo los 4 montos por rol, en el mismo orden que
    HEADER_ROLES_PAGO — usado para agregar esas columnas a Mensual/
    Semanal/Diario además del total ya existente."""
    from app.booking.remuneraciones_router import _calc_remuneraciones_cascada
    c = _calc_remuneraciones_cascada(ventas_netas, utilidad_antes, config)
    return [c["pago_vendedores"], c["pago_ayudantes"], c["pago_assistant_manager"], c["pago_manager"]]


_COLOR_HEADER_BG = {"red": 0.16, "green": 0.22, "blue": 0.28}
_COLOR_HEADER_TEXT = {"red": 1, "green": 1, "blue": 1}
_COLOR_EDITABLE_BG = {"red": 1, "green": 0.96, "blue": 0.78}
_COLOR_SECTION_BG = {"red": 0.88, "green": 0.90, "blue": 0.93}
_COLOR_RESULT_BG = {"red": 0.93, "green": 0.96, "blue": 1.0}
_COLOR_TOTALES_BG = {"red": 1.0, "green": 0.90, "blue": 0.63}


def _format_roles_tab(ws, rows: dict) -> None:
    """Colorea la pestaña Roles para que se distinga de un vistazo qué es
    config editable (amarillo), qué es resultado calculado (celeste) y
    cuáles son los 2 totales que más importan — puramente cosmético, nunca
    debe romper el push de datos si falla."""
    try:
        p_start, p_end = rows["params"]
        r_start, r_end = rows["roles"]
        res_start, res_end = rows["resultado"]
        t_start, t_end = rows["totales"]
        requests = [
            {"range": f"A{rows['header_params']}:B{rows['header_params']}", "format": {
                "backgroundColor": _COLOR_HEADER_BG,
                "textFormat": {"bold": True, "foregroundColor": _COLOR_HEADER_TEXT},
            }},
            {"range": f"A{p_start}:B{p_end}", "format": {
                "backgroundColor": _COLOR_EDITABLE_BG,
            }},
            {"range": f"A{rows['header_roles']}:E{rows['header_roles']}", "format": {
                "backgroundColor": _COLOR_HEADER_BG,
                "textFormat": {"bold": True, "foregroundColor": _COLOR_HEADER_TEXT},
            }},
            {"range": f"A{r_start}:E{r_end}", "format": {
                "backgroundColor": _COLOR_EDITABLE_BG,
            }},
            {"range": f"A{rows['header_resultado']}:E{rows['header_resultado']}", "format": {
                "backgroundColor": _COLOR_SECTION_BG,
                "textFormat": {"bold": True},
            }},
            {"range": f"A{res_start}:B{res_end}", "format": {
                "backgroundColor": _COLOR_RESULT_BG,
            }},
            {"range": f"A{t_start}:B{t_end}", "format": {
                "backgroundColor": _COLOR_TOTALES_BG,
                "textFormat": {"bold": True},
            }},
        ]
        if hasattr(ws, "batch_format"):
            ws.batch_format(requests)
        else:
            for req in requests:
                ws.format(req["range"], req["format"])
    except Exception as e:
        logger.warning(f"Remuneraciones sheet sync: no se pudo colorear {TAB_ROLES} (no afecta los datos): {e}")


def sync_once() -> dict:
    """Una pasada de reconciliación: primero jala ediciones de Gas/Leña
    desde la pestaña Mensual hacia la BD, luego recalcula y reescribe las
    tres pestañas completas con los números frescos."""
    sh = _get_spreadsheet()
    if sh is None:
        return {"skipped": True}

    from app.booking.remuneraciones_router import (
        _compute_resumen, _build_series_diaria, _rollup_semana,
        _get_cascada_config, _calc_remuneraciones_cascada, _ROLES_ORDEN,
        _costos_marcados_categorias_por_mes,
    )

    try:
        ws_mensual = _get_or_create_tab(sh, TAB_MENSUAL, HEADER_MENSUAL + HEADER_ROLES_PAGO,
                                         group_cols=(len(HEADER_MENSUAL), len(HEADER_MENSUAL) + len(HEADER_ROLES_PAGO)))
        ws_semanal = _get_or_create_tab(sh, TAB_SEMANAL, HEADER_SEMANAL + HEADER_ROLES_PAGO,
                                         group_cols=(len(HEADER_SEMANAL), len(HEADER_SEMANAL) + len(HEADER_ROLES_PAGO)))
        ws_diario = _get_or_create_tab(sh, TAB_DIARIO, HEADER_DIARIO + HEADER_ROLES_PAGO,
                                        group_cols=(len(HEADER_DIARIO), len(HEADER_DIARIO) + len(HEADER_ROLES_PAGO)))
        ws_roles = _get_or_create_tab(sh, TAB_ROLES)
        ws_costos_detalle = _get_or_create_tab(sh, TAB_COSTOS_DETALLE, HEADER_COSTOS_DETALLE)
        ws_trabajadores = _get_or_create_tab(sh, TAB_TRABAJADORES, HEADER_TRABAJADORES)
        ws_pagos_vesting = _get_or_create_tab(sh, TAB_PAGOS_VESTING, HEADER_PAGOS_VESTING)
    except Exception as e:
        logger.error(f"Remuneraciones sheet sync: no se pudieron preparar las pestañas: {e}")
        return {"error": str(e)}

    pulled = _pull_manuales(ws_mensual) + _pull_roles_config(ws_roles) + _pull_trabajadores(ws_trabajadores)
    config = _get_cascada_config()

    today = date.today()
    # El rango termina el último día del mes en curso (no "hoy") para que la
    # fila del mes actual calce exacto con el panel admin — ya se ven ahí
    # ingresos de reservas futuras dentro del mes ya pagadas por adelantado.
    d_to = date(today.year, today.month, _cal.monthrange(today.year, today.month)[1])
    try:
        d_from_mensual = _months_ago(d_to, MESES_ATRAS)
        resumen = _compute_resumen(d_from_mensual.isoformat(), d_to.isoformat())
        manuales = _manuales_desglosados_por_mes(d_from_mensual, d_to)

        mensual_rows = []
        for m in resumen["meses"]:
            desglose = manuales.get(m["mes"], {"Leña": 0, "otros": 0})
            pago = _pago_roles_cols(m["ingresos"], m["utilidad_estimada"], config)
            mensual_rows.append([
                f"'{m['mes']}", m["ingresos"], m["costos_marcados"], m["marketing"],
                desglose["Leña"], desglose["otros"], m["utilidad_estimada"],
            ] + pago)
        ws_mensual.clear()
        ws_mensual.update("A1", [HEADER_MENSUAL + HEADER_ROLES_PAGO] + mensual_rows, value_input_option="USER_ENTERED")

        costos_por_mes = _costos_marcados_categorias_por_mes(d_from_mensual, d_to)
        detalle_rows = []
        for mes in sorted(costos_por_mes):
            for cat in costos_por_mes[mes]:
                detalle_rows.append([f"'{mes}", cat["categoria_1"], cat["categoria_2"], cat["monto"]])
        ws_costos_detalle.clear()
        ws_costos_detalle.update("A1", [HEADER_COSTOS_DETALLE] + detalle_rows, value_input_option="USER_ENTERED")

        d_from_reciente = d_to - timedelta(days=DIAS_RECIENTES)
        dias = _build_series_diaria(d_from_reciente.isoformat(), d_to.isoformat())

        diario_rows = []
        for d in dias:
            utilidad_dia = d["ingresos"] - d["costos_marcados"] - d["marketing"]
            pago = _pago_roles_cols(d["ingresos"], utilidad_dia, config)
            diario_rows.append([d["fecha"], d["ingresos"], d["costos_marcados"], d["marketing"]] + pago)
        ws_diario.clear()
        ws_diario.update("A1", [HEADER_DIARIO + HEADER_ROLES_PAGO] + diario_rows, value_input_option="USER_ENTERED")

        semanas = _rollup_semana(dias)
        semana_rows = []
        for s in semanas:
            pago = _pago_roles_cols(s["ingresos"], s["utilidad_parcial"], config)
            semana_rows.append([
                f"{s['semana_inicio']} a {s['semana_fin']}", s["ingresos"], s["costos_marcados"],
                s["marketing"], s["utilidad_parcial"],
            ] + pago)
        ws_semanal.clear()
        ws_semanal.update("A1", [HEADER_SEMANAL + HEADER_ROLES_PAGO] + semana_rows, value_input_option="USER_ENTERED")

        d_from_mes_actual = date(today.year, today.month, 1)
        resumen_mes_actual = _compute_resumen(d_from_mes_actual.isoformat(), d_to.isoformat())
        ventas_netas = resumen_mes_actual["totales"]["ingresos"]
        utilidad_antes = resumen_mes_actual["totales"]["utilidad_estimada"]

        cascada = _calc_remuneraciones_cascada(ventas_netas, utilidad_antes, config)

        roles_rows = [["Parámetro", "Valor"]]
        row_header_params = len(roles_rows)
        roles_rows.append([_LABEL_BASE_VENDEDOR, config["base_vendedor"]])
        roles_rows.append([_LABEL_MODO_AM_MANAGER, config["modo_am_manager"]])
        row_params_start, row_params_end = row_header_params + 1, len(roles_rows)
        roles_rows.append([])
        roles_rows.append(HEADER_ROLES_TABLA)
        row_header_roles = len(roles_rows)
        for key in _ROLES_ORDEN:
            r = config["roles"][key]
            roles_rows.append([_ROLES_LABELS[key], r["n_personas"], r["pct"], r["scorecard"], r.get("sueldo_base", 0)])
        row_roles_start, row_roles_end = row_header_roles + 1, len(roles_rows)
        roles_rows.append([])
        roles_rows.append(["Resultado del mes actual (calculado, no editar)"])
        row_header_resultado = len(roles_rows)
        roles_rows.append(["Ventas netas", cascada["ventas_netas"]])
        roles_rows.append(["Utilidad antes de remuneraciones", cascada["utilidad_antes_remuneraciones"]])
        roles_rows.append(["Base de cálculo del vendedor", cascada["base_vendedor"]])
        roles_rows.append(["Pago a vendedores", cascada["pago_vendedores"]])
        roles_rows.append(["Queda tras vendedores", cascada["queda_tras_vendedores"]])
        roles_rows.append(["Pago a ayudantes", cascada["pago_ayudantes"]])
        roles_rows.append(["Queda tras ayudantes", cascada["queda_tras_ayudantes"]])
        roles_rows.append(["Pago Assistant Manager", cascada["pago_assistant_manager"]])
        roles_rows.append(["Base del Manager", cascada["base_manager"]])
        roles_rows.append(["Pago Manager", cascada["pago_manager"]])
        roles_rows.append(["Total remuneraciones", cascada["total_remuneraciones"]])
        row_total_remun = len(roles_rows)
        roles_rows.append(["Queda para el dueño", cascada["queda_para_dueno"]])
        row_queda_dueno = len(roles_rows)
        roles_rows.append(["Remuneraciones como % de la utilidad", cascada["remuneraciones_pct_utilidad"]])
        row_resultado_end = len(roles_rows)

        ws_roles.clear()
        ws_roles.update("A1", roles_rows, value_input_option="USER_ENTERED")
        _format_roles_tab(ws_roles, {
            "header_params": row_header_params, "params": (row_params_start, row_params_end),
            "header_roles": row_header_roles, "roles": (row_roles_start, row_roles_end),
            "header_resultado": row_header_resultado,
            "resultado": (row_header_resultado + 1, row_resultado_end),
            "totales": (row_total_remun, row_queda_dueno),
        })

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT nombre, rol, fecha_ingreso, fecha_salida, activo "
                    "FROM remuneraciones_trabajadores ORDER BY activo DESC, nombre"
                )
                trabajadores_db = cur.fetchall()
        trabajadores_rows = [
            [nombre, _ROLES_LABELS.get(rol, rol), str(ingreso), str(salida) if salida else "", "TRUE" if activo else "FALSE"]
            for nombre, rol, ingreso, salida, activo in trabajadores_db
        ]
        ws_trabajadores.clear()
        ws_trabajadores.update("A1", [HEADER_TRABAJADORES] + trabajadores_rows, value_input_option="USER_ENTERED")

        pagos_vesting_rows = _build_pagos_vesting_rows()
        ws_pagos_vesting.clear()
        ws_pagos_vesting.update("A1", [HEADER_PAGOS_VESTING] + pagos_vesting_rows, value_input_option="USER_ENTERED")
    except Exception as e:
        logger.error(f"Remuneraciones sheet sync: push falló: {e}")
        return {"pulled": pulled, "pushed": False, "error": str(e)}

    return {"pulled": pulled, "pushed": True}
