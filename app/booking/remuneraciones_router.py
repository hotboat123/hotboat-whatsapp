"""Sistema de Remuneraciones: utilidad real estimada por mes (ingresos reales
sin IVA − costos marcados de Flujo de Caja por categoría − marketing −
costos manuales como leña) y la remuneración real que resulta de aplicarla
a la cascada por rol (Vendedor → Ayudante → Assistant Manager → Manager),
verificada contra la hoja de referencia de Tomás ("Remun_Pct") — ver
_calc_remuneraciones_cascada().

"Costos marcados" suma flujo_caja_movimientos (ver
_costos_marcados_por_dia) — la planilla que Tomás realmente usa día a día
— no el módulo Gastos aparte (gastos_categorias), que casi no tiene datos
reales.

Reutiliza deliberadamente el motor de ingresos/marketing ya construido en
financial_router.py (mismas funciones que alimentan el P&L) en vez de
recalcular ingresos desde cero — ver _compute_resumen().
"""
import calendar as _cal
import json
import logging
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel

from app.db.connection import get_connection
from app.booking.operator_settings import get_setting, set_setting

logger = logging.getLogger(__name__)
remuneraciones_router = APIRouter()

# Tolerancia (en pesos) al emparejar un movimiento bancario con una boleta de
# Gastos por fecha exacta + monto — absorbe diferencias de centavos/comisión
# entre el monto cobrado (TEF/tarjeta) y el total de la boleta. Única fuente
# de verdad: la usan tanto el endpoint de drill-down como el descuento de
# ítems excluidos en "costos marcados".
COSTOS_BOLETA_TOLERANCIA_MONTO = 100

# IVA Chile (19%) — un movimiento marcado "factura" en la columna "Facturado o
# IVA" (texto libre sincronizado desde el Sheet, ver finanzas_movimientos_sync.py)
# lleva IVA recuperable: Tomás lo recupera después vía crédito fiscal, así que el
# costo real para la cascada de remuneraciones es el monto sin ese 19%. Un
# movimiento "boleta" (o la columna vacía, para no alterar datos históricos sin
# marcar) es consumo final sin crédito fiscal — se deja el monto completo.
IVA_RATE = 0.19


def _iva_strip_sql(expr: str) -> str:
    """Envuelve una expresión SQL de monto (en pesos) para una fila de
    finanzas_movimientos (alias fm): si fm.facturado_o_iva empieza con
    "factura" (sin distinguir mayúsculas), le resta el IVA recuperable;
    si no, la deja igual."""
    return (
        f"(CASE WHEN starts_with(LOWER(COALESCE(fm.facturado_o_iva,'')), 'factura') "
        f"THEN ROUND(({expr}) / {1 + IVA_RATE}) ELSE ({expr}) END)"
    )


# Tomás ya anota a mano, en la observación del movimiento bancario, el monto
# total real de la boleta cuando este movimiento es solo la porción de una
# categoría de una boleta más grande repartida entre varias filas/categorías
# (ej. "Boleta $199.462 (tabla gastos): Extras" o "...(monto boleta
# $21.410)..." — el resto quedó categorizado en otra fila). El cruce por
# fecha+monto contra `gastos` falla en esos casos porque fm.cargos es solo
# la porción, no el total de la boleta — este patrón lee ese total ya
# escrito para poder cruzarlo también.
_BOLETA_OBS_MONTO_RE = re.compile(r'boleta[^$\n]{0,40}\$\s*([\d][\d.,]*)', re.IGNORECASE)


def _parse_monto_boleta_from_obs(observaciones: Optional[str]) -> Optional[int]:
    if not observaciones:
        return None
    m = _BOLETA_OBS_MONTO_RE.search(observaciones)
    if not m:
        return None
    try:
        return int(re.sub(r'[.,]', '', m.group(1)))
    except ValueError:
        return None


def _check_auth(key: str):
    pass  # Auth disabled (same as gastos_router/admin_router)


def _ensure_tables():
    sql = """
    CREATE TABLE IF NOT EXISTS remuneraciones_costos_manuales (
        id SERIAL PRIMARY KEY,
        mes DATE NOT NULL,
        concepto TEXT NOT NULL,
        monto INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE (mes, concepto)
    );
    CREATE INDEX IF NOT EXISTS idx_remuneraciones_costos_mes ON remuneraciones_costos_manuales(mes);

    CREATE TABLE IF NOT EXISTS finanzas_categoria_flags (
        id SERIAL PRIMARY KEY,
        categoria_1 TEXT NOT NULL DEFAULT '',
        categoria_2 TEXT NOT NULL DEFAULT '',
        incluir_en_remuneraciones BOOLEAN NOT NULL DEFAULT FALSE,
        UNIQUE (categoria_1, categoria_2)
    );

    CREATE TABLE IF NOT EXISTS remuneraciones_trabajadores (
        id SERIAL PRIMARY KEY,
        nombre TEXT NOT NULL,
        rol TEXT NOT NULL,
        fecha_ingreso DATE NOT NULL,
        fecha_salida DATE,
        activo BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS remuneraciones_bonos_trimestrales (
        id SERIAL PRIMARY KEY,
        trabajador_id INTEGER NOT NULL REFERENCES remuneraciones_trabajadores(id) ON DELETE CASCADE,
        anio INTEGER NOT NULL,
        trimestre INTEGER NOT NULL,
        total_trimestre INTEGER NOT NULL,
        sueldo_pagado_trimestre INTEGER NOT NULL,
        bono_trimestre INTEGER NOT NULL,
        pago_instantaneo INTEGER NOT NULL,
        pago_diferido INTEGER NOT NULL,
        fecha_pago_diferido DATE NOT NULL,
        estado_diferido TEXT NOT NULL DEFAULT 'pendiente',
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE (trabajador_id, anio, trimestre)
    );

    CREATE TABLE IF NOT EXISTS remuneraciones_bonos_mensuales (
        id SERIAL PRIMARY KEY,
        trabajador_id INTEGER NOT NULL REFERENCES remuneraciones_trabajadores(id) ON DELETE CASCADE,
        mes DATE NOT NULL,
        estimado_avance INTEGER NOT NULL,
        final_recalculado INTEGER,
        liquidacion INTEGER,
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE (trabajador_id, mes)
    );
    """
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
        logger.info("✅ remuneraciones_costos_manuales table ready")
    except Exception as e:
        logger.error(f"remuneraciones _ensure_tables: {e}")


# ── Categorías de Finanzas_HotBoat_5 marcadas para remuneraciones ────────────
# "Costos marcados" suma finanzas_movimientos (la planilla real de Tomás,
# "Finanzas_HotBoat_5" → pestaña "Movimientos", ingerida por
# finanzas_movimientos_sync.py) — no gastos_categorias (casi sin datos
# reales) ni flujo_caja_movimientos (la Sheet vieja que ya no mantiene).
# categoria_1/categoria_2 es texto libre, así que el flag vive en su
# propia tabla (finanzas_categoria_flags).

# Categorías que SÍ son "Operación" en la planilla de Tomás pero no deben
# contar como costo marcado: Marketing ya se resta automático desde
# Google/Meta Ads (contarlo aquí también lo duplicaría), y Remuneraciones
# es el registro de lo que YA se pagó — contarlo sería circular (restaría
# de la utilidad el pago que este mismo sistema está calculando).
_CATEGORIAS_EXCLUIDAS_DEFAULT = {"marketing", "remuneraciones"}


@remuneraciones_router.get("/api/admin/remuneraciones/categorias")
async def list_categorias_flags(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Cualquier par (categoria_1, categoria_2) real que todavía no
            # tenga fila de flag entra con un default inteligente: TRUE si
            # Finanzas_HotBoat_5 ya la clasificó "Operación" (vía su propia
            # columna calculada tipo_de_flujo) y tiene algún cargo real, y
            # no es Marketing/Remuneraciones; FALSE en cualquier otro caso
            # (Financiamiento, Inversión, o las 2 exclusiones).
            cur.execute(
                "SELECT categoria_1, categoria_2, "
                "bool_or(tipo_de_flujo = 'Operación' AND cargos > 0) "
                "FROM finanzas_movimientos "
                "WHERE categoria_1 != '' OR categoria_2 != '' "
                "GROUP BY categoria_1, categoria_2"
            )
            for cat1, cat2, es_operacion in cur.fetchall():
                default_true = bool(es_operacion) and cat1.strip().lower() not in _CATEGORIAS_EXCLUIDAS_DEFAULT
                cur.execute(
                    "INSERT INTO finanzas_categoria_flags (categoria_1, categoria_2, incluir_en_remuneraciones) "
                    "VALUES (%s, %s, %s) ON CONFLICT (categoria_1, categoria_2) DO NOTHING",
                    (cat1, cat2, default_true),
                )
            cur.execute(
                "SELECT id, categoria_1, categoria_2, incluir_en_remuneraciones "
                "FROM finanzas_categoria_flags ORDER BY categoria_1, categoria_2"
            )
            rows = cur.fetchall()
        conn.commit()
    return {"ok": True, "categorias": [
        {"id": r[0], "categoria_1": r[1], "categoria_2": r[2], "incluir_en_remuneraciones": r[3]}
        for r in rows
    ]}


class CategoriaFlag(BaseModel):
    id: int
    incluir_en_remuneraciones: bool


class CategoriaFlagsBody(BaseModel):
    flags: List[CategoriaFlag]


@remuneraciones_router.put("/api/admin/remuneraciones/categorias")
async def save_categorias_flags(body: CategoriaFlagsBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            for f in body.flags:
                cur.execute(
                    "UPDATE finanzas_categoria_flags SET incluir_en_remuneraciones=%s WHERE id=%s",
                    (f.incluir_en_remuneraciones, f.id),
                )
        conn.commit()
    return {"ok": True}


class NuevaCategoriaBody(BaseModel):
    categoria_1: str = ""
    categoria_2: str = ""


@remuneraciones_router.post("/api/admin/remuneraciones/categorias")
async def crear_categoria_flag(body: NuevaCategoriaBody, x_admin_key: str = Header("")):
    """Pre-registra una categoría de Finanzas_HotBoat_5 (ej. "Costos Fijos"
    / "Agua") antes de que exista ningún movimiento con ese nombre — el
    descubrimiento automático en GET .../categorias solo encuentra pares
    que ya tienen al menos un movimiento real, así que esto cubre
    categorías que Tomás quiere dejar listas de antemano. Queda marcada
    TRUE de entrada (si la está agregando a mano, es porque quiere que
    cuente); puede desmarcarla después como cualquier otra."""
    _check_auth(x_admin_key)
    cat1 = body.categoria_1.strip()
    cat2 = body.categoria_2.strip()
    if not cat1 and not cat2:
        raise HTTPException(400, "categoria_1 o categoria_2 requerido")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO finanzas_categoria_flags (categoria_1, categoria_2, incluir_en_remuneraciones) "
                "VALUES (%s, %s, TRUE) "
                "ON CONFLICT (categoria_1, categoria_2) DO UPDATE SET incluir_en_remuneraciones = TRUE "
                "RETURNING id",
                (cat1, cat2),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
    return {"ok": True, "id": new_id, "categoria_1": cat1, "categoria_2": cat2}


# ── Costos manuales (gas, leña, etc.) ────────────────────────────────────────

@remuneraciones_router.get("/api/admin/remuneraciones/costos-manuales")
async def list_costos_manuales(year: int = Query(...), x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, mes, concepto, monto FROM remuneraciones_costos_manuales "
                "WHERE EXTRACT(YEAR FROM mes) = %s ORDER BY mes, concepto",
                (year,),
            )
            rows = cur.fetchall()
    return {"ok": True, "costos": [
        {"id": r[0], "mes": str(r[1]), "concepto": r[2], "monto": r[3]} for r in rows
    ]}


class CostoManualBody(BaseModel):
    mes: str  # 'YYYY-MM' o 'YYYY-MM-DD'
    concepto: str
    monto: int = 0


@remuneraciones_router.put("/api/admin/remuneraciones/costos-manuales")
async def save_costo_manual(body: CostoManualBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    raw = body.mes.strip()
    try:
        mes_date = date.fromisoformat(raw if len(raw) == 10 else f"{raw}-01")
    except ValueError:
        raise HTTPException(400, "mes inválido, usar YYYY-MM o YYYY-MM-DD")
    mes_date = mes_date.replace(day=1)
    concepto = body.concepto.strip()
    if not concepto:
        raise HTTPException(400, "concepto requerido")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO remuneraciones_costos_manuales (mes, concepto, monto) "
                "VALUES (%s,%s,%s) "
                "ON CONFLICT (mes, concepto) DO UPDATE SET monto=EXCLUDED.monto, updated_at=NOW()",
                (mes_date, concepto, body.monto),
            )
        conn.commit()
    return {"ok": True}


@remuneraciones_router.delete("/api/admin/remuneraciones/costos-manuales/{costo_id}")
async def delete_costo_manual(costo_id: int, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM remuneraciones_costos_manuales WHERE id=%s", (costo_id,))
        conn.commit()
    return {"ok": True}


# ── Costos fijos que se esperan cada mes (ej. agua, leña) ───────────────────
# Lista configurable de conceptos que Tomás carga a mano en "Costos
# manuales" — el panel admin la usa para avisar en rojo si el mes
# seleccionado todavía no tiene un registro para alguno de ellos.
_COSTOS_FIJOS_ESPERADOS_KEY = "remuneraciones_costos_fijos_esperados"
_COSTOS_FIJOS_ESPERADOS_DEFAULT = ["Agua", "Leña"]


@remuneraciones_router.get("/api/admin/remuneraciones/costos-fijos-esperados")
async def get_costos_fijos_esperados(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    raw = get_setting(_COSTOS_FIJOS_ESPERADOS_KEY, "")
    try:
        conceptos = json.loads(raw) if raw else list(_COSTOS_FIJOS_ESPERADOS_DEFAULT)
        if not isinstance(conceptos, list):
            conceptos = list(_COSTOS_FIJOS_ESPERADOS_DEFAULT)
    except Exception:
        conceptos = list(_COSTOS_FIJOS_ESPERADOS_DEFAULT)
    return {"ok": True, "conceptos": conceptos}


class CostosFijosEsperadosBody(BaseModel):
    conceptos: List[str]


@remuneraciones_router.put("/api/admin/remuneraciones/costos-fijos-esperados")
async def save_costos_fijos_esperados(body: CostosFijosEsperadosBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    conceptos = [c.strip() for c in body.conceptos if c.strip()]
    set_setting(_COSTOS_FIJOS_ESPERADOS_KEY, json.dumps(conceptos))
    return {"ok": True, "conceptos": conceptos}


# ── Configuración de la cascada de remuneraciones por rol ───────────────────
# Reemplaza el modelo de trabajadores-nombrados-con-tramos por el modelo real
# de Tomás: 4 roles fijos (Vendedor → Ayudante → Assistant Manager → Manager)
# donde cada uno cobra un % sobre lo que va quedando de la utilidad tras el
# rol anterior — verificado contra su hoja de referencia "Remun_Pct".

_ROLES_ORDEN = ["vendedor", "ayudante", "assistant_manager", "manager"]
_ROLES_DEFAULT = {r: {"n_personas": 0, "pct": 0.0, "scorecard": 1.0, "sueldo_base": 0} for r in _ROLES_ORDEN}
_CASCADA_DEFAULT = {
    "base_vendedor": "venta",
    "modo_am_manager": "secuencial",
    "roles": _ROLES_DEFAULT,
}


def _get_cascada_config() -> dict:
    raw = get_setting("remuneraciones_cascada", "")
    if not raw:
        return json.loads(json.dumps(_CASCADA_DEFAULT))
    try:
        data = json.loads(raw)
    except Exception:
        return json.loads(json.dumps(_CASCADA_DEFAULT))
    roles = {**_ROLES_DEFAULT, **(data.get("roles") or {})}
    return {
        "base_vendedor": data.get("base_vendedor") or "venta",
        "modo_am_manager": data.get("modo_am_manager") or "secuencial",
        "roles": {r: {**_ROLES_DEFAULT[r], **(roles.get(r) or {})} for r in _ROLES_ORDEN},
    }


def _set_cascada_config(config: dict) -> bool:
    return set_setting("remuneraciones_cascada", json.dumps(config, ensure_ascii=False))


class RoleConfig(BaseModel):
    n_personas: int = 0
    pct: float = 0
    scorecard: float = 1.0
    sueldo_base: int = 0  # sueldo fijo mensual del rol (solo relevante para Manager/Assistant Manager — ver seguimiento de pagos y vesting)


class CascadaConfigBody(BaseModel):
    base_vendedor: str = "venta"  # "venta" | "utilidad"
    modo_am_manager: str = "secuencial"  # "secuencial" | "mismo_monto"
    roles: Dict[str, RoleConfig]


@remuneraciones_router.get("/api/admin/remuneraciones/config")
async def get_cascada_config(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    return {"ok": True, "config": _get_cascada_config()}


@remuneraciones_router.put("/api/admin/remuneraciones/config")
async def save_cascada_config(body: CascadaConfigBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    base_vendedor = body.base_vendedor if body.base_vendedor in ("venta", "utilidad") else "venta"
    modo = body.modo_am_manager if body.modo_am_manager in ("secuencial", "mismo_monto") else "secuencial"
    config = {
        "base_vendedor": base_vendedor,
        "modo_am_manager": modo,
        "roles": {r: {**_ROLES_DEFAULT[r], **(body.roles.get(r).dict() if r in body.roles else {})} for r in _ROLES_ORDEN},
    }
    _set_cascada_config(config)
    return {"ok": True, "config": config}


def _calc_remuneraciones_cascada(ventas_netas: float, utilidad_antes: float, config: dict) -> dict:
    """Cascada secuencial verificada contra la hoja de referencia de Tomás
    (Remun_Pct): cada rol cobra su % sobre lo que va quedando de la
    UTILIDAD tras el rol anterior (no sobre la base de ventas elegida para
    el vendedor — esa base solo decide cuánto cobra el vendedor mismo)."""
    roles = config.get("roles") or {}

    def _r(key):
        cfg = roles.get(key) or {}
        return (
            float(cfg.get("n_personas", 0) or 0),
            float(cfg.get("pct", 0) or 0) / 100,
            float(cfg.get("scorecard", 1.0) or 0),
        )

    base_vendedor = ventas_netas if config.get("base_vendedor") == "venta" else utilidad_antes

    n_v, pct_v, sc_v = _r("vendedor")
    pago_vendedores = n_v * pct_v * base_vendedor * sc_v
    queda_tras_vendedores = utilidad_antes - pago_vendedores

    n_a, pct_a, sc_a = _r("ayudante")
    pago_ayudantes = n_a * pct_a * queda_tras_vendedores * sc_a
    queda_tras_ayudantes = queda_tras_vendedores - pago_ayudantes

    n_am, pct_am, sc_am = _r("assistant_manager")
    pago_am = n_am * pct_am * queda_tras_ayudantes * sc_am

    if config.get("modo_am_manager") == "mismo_monto":
        base_manager = queda_tras_ayudantes
    else:
        base_manager = queda_tras_ayudantes - pago_am

    n_m, pct_m, sc_m = _r("manager")
    pago_manager = n_m * pct_m * base_manager * sc_m

    total = pago_vendedores + pago_ayudantes + pago_am + pago_manager
    queda_dueno = utilidad_antes - total
    pct_utilidad = (total / utilidad_antes * 100) if utilidad_antes else 0.0

    return {
        "ventas_netas": round(ventas_netas),
        "utilidad_antes_remuneraciones": round(utilidad_antes),
        "base_vendedor": round(base_vendedor),
        "pago_vendedores": round(pago_vendedores),
        "queda_tras_vendedores": round(queda_tras_vendedores),
        "pago_ayudantes": round(pago_ayudantes),
        "queda_tras_ayudantes": round(queda_tras_ayudantes),
        "pago_assistant_manager": round(pago_am),
        "base_manager": round(base_manager),
        "pago_manager": round(pago_manager),
        "total_remuneraciones": round(total),
        "queda_para_dueno": round(queda_dueno),
        "remuneraciones_pct_utilidad": round(pct_utilidad, 1),
    }


# ── Cálculo de utilidad real estimada ────────────────────────────────────────

def _costos_marcados_por_dia(d_from: date, d_to: date) -> Dict[str, int]:
    """Suma finanzas_movimientos (el ledger real de Tomás, ingerido desde
    "Finanzas_HotBoat_5" → "Movimientos" por finanzas_movimientos_sync.py)
    cuyo par (categoria_1, categoria_2) está marcado
    incluir_en_remuneraciones, agrupado por día — base única para las
    vistas diaria/semanal/mensual (ver _build_series_diaria).

    Por movimiento se resta el monto de los ítems de su boleta (Gastos)
    marcados como NO considerados (ver toggle "Considerar como gasto" en
    el drill-down de boleta) — la boleta se empareja por fecha exacta +
    monto con tolerancia ±$100 (COSTOS_BOLETA_TOLERANCIA_MONTO, mismo
    criterio que /api/admin/remuneraciones/boleta-por-movimiento). Nunca
    se escribe nada de vuelta en finanzas_movimientos: el ajuste se
    recalcula al vuelo en cada consulta.

    Además, si el movimiento viene marcado "factura" en la columna
    "Facturado o IVA" se le resta el IVA recuperable (ver _iva_strip_sql) —
    el mismo ajuste, en el mismo orden (primero se descuenta lo excluido,
    después el IVA), que usan _costos_marcados_categorias_por_mes y
    _costos_marcados_excluido_total para que el desglose del panel admin
    cuadre exactamente con este total real."""
    sql = f"""
        SELECT to_char(fm.fecha, 'YYYY-MM-DD') AS dia,
               COALESCE(SUM({_iva_strip_sql('GREATEST(fm.cargos - COALESCE(excl.excluido, 0), 0)')}), 0)
        FROM finanzas_movimientos fm
        JOIN finanzas_categoria_flags f
          ON fm.categoria_1 = f.categoria_1 AND fm.categoria_2 = f.categoria_2
        LEFT JOIN LATERAL (
            SELECT g.id
            FROM gastos g
            WHERE g.fecha = fm.fecha AND ABS(g.monto - fm.cargos) <= {COSTOS_BOLETA_TOLERANCIA_MONTO}
            ORDER BY ABS(g.monto - fm.cargos), g.id
            LIMIT 1
        ) gm ON TRUE
        LEFT JOIN (
            SELECT gasto_id, SUM(monto) AS excluido
            FROM gastos_items
            WHERE incluir_en_remuneraciones = FALSE
            GROUP BY gasto_id
        ) excl ON excl.gasto_id = gm.id
        WHERE fm.fecha BETWEEN %s AND %s
          AND fm.cargos IS NOT NULL AND fm.cargos > 0
          AND f.incluir_en_remuneraciones = TRUE
        GROUP BY dia
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to))
            return {r[0]: int(r[1] or 0) for r in cur.fetchall()}


def _costos_marcados_categorias_por_mes(d_from: date, d_to: date) -> Dict[str, List[dict]]:
    """Mismo filtro que _costos_marcados_por_dia, pero agrupado por mes y
    por (categoria_1, categoria_2) en vez de sumar todo junto — el
    desglose que explica de qué está hecho "costos marcados" en el panel
    admin y en la Sheet. Las 2 columnas se devuelven por separado (no un
    solo "nombre") porque la misma categoria_2 bajo distinto categoria_1
    es algo distinto (ej. "Alimentación" aparece tanto bajo "Costos
    Variables" como bajo "Sueldos").

    Devuelve el monto BRUTO (sin descontar ítems excluidos de boletas) —
    el panel admin resta el total de _costos_marcados_excluido_total aparte
    como una fila explícita ("Total costos" − "Costos descontados" = el
    neto que sí usa la cascada de remuneraciones, vía
    _costos_marcados_por_dia, que sí descuenta).

    También devuelve "monto_facturado": el mismo bruto pero con el IVA
    recuperable ya restado en los movimientos marcados "factura" (ver
    _iva_strip_sql) — la columna "Monto facturado" del panel admin, al
    lado de "Monto total"."""
    sql = f"""
        SELECT to_char(fm.fecha, 'YYYY-MM') AS mes,
               fm.categoria_1 AS categoria_1,
               fm.categoria_2 AS categoria_2,
               COALESCE(SUM(fm.cargos), 0) AS monto,
               COALESCE(SUM({_iva_strip_sql('fm.cargos')}), 0) AS monto_facturado
        FROM finanzas_movimientos fm
        JOIN finanzas_categoria_flags f
          ON fm.categoria_1 = f.categoria_1 AND fm.categoria_2 = f.categoria_2
        WHERE fm.fecha BETWEEN %s AND %s
          AND fm.cargos IS NOT NULL AND fm.cargos > 0
          AND f.incluir_en_remuneraciones = TRUE
        GROUP BY mes, fm.categoria_1, fm.categoria_2
        ORDER BY mes, monto DESC
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to))
            rows = cur.fetchall()
    out: Dict[str, List[dict]] = defaultdict(list)
    for mes, categoria_1, categoria_2, monto, monto_facturado in rows:
        out[mes].append({
            "categoria_1": categoria_1, "categoria_2": categoria_2,
            "monto": int(monto or 0), "monto_facturado": int(monto_facturado or 0),
        })
    return out


def _costos_marcados_excluido_total(d_from: date, d_to: date) -> int:
    """Suma, dentro del mismo universo de movimientos que
    _costos_marcados_por_dia (marcado incluir_en_remuneraciones por
    categoría), cuánto se restó por ítems de boleta marcados como
    no-considerados — el monto efectivamente descontado, acotado a nunca
    exceder el cargo del movimiento (mismo LEAST/GREATEST que el cálculo
    real, para que esta cifra más el total ya neto sumen el bruto).

    Al igual que el resto de "costos marcados", a los movimientos "factura"
    se les resta el IVA recuperable (_iva_strip_sql) sobre lo excluido —
    necesario para que "Monto facturado" − "Costos descontados" dé
    exactamente el mismo "Total costos neto" que calcula de verdad
    _costos_marcados_por_dia (dividir y restar son operaciones lineales
    para un mismo movimiento con un mismo factor, así que el orden no
    cambia el resultado)."""
    sql = f"""
        SELECT COALESCE(SUM({_iva_strip_sql('LEAST(fm.cargos, COALESCE(excl.excluido, 0))')}), 0)
        FROM finanzas_movimientos fm
        JOIN finanzas_categoria_flags f
          ON fm.categoria_1 = f.categoria_1 AND fm.categoria_2 = f.categoria_2
        LEFT JOIN LATERAL (
            SELECT g.id
            FROM gastos g
            WHERE g.fecha = fm.fecha AND ABS(g.monto - fm.cargos) <= {COSTOS_BOLETA_TOLERANCIA_MONTO}
            ORDER BY ABS(g.monto - fm.cargos), g.id
            LIMIT 1
        ) gm ON TRUE
        LEFT JOIN (
            SELECT gasto_id, SUM(monto) AS excluido
            FROM gastos_items
            WHERE incluir_en_remuneraciones = FALSE
            GROUP BY gasto_id
        ) excl ON excl.gasto_id = gm.id
        WHERE fm.fecha BETWEEN %s AND %s
          AND fm.cargos IS NOT NULL AND fm.cargos > 0
          AND f.incluir_en_remuneraciones = TRUE
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to))
            return int(cur.fetchone()[0] or 0)


def _costos_manuales_por_mes(d_from: date, d_to: date) -> Dict[str, int]:
    sql = """
        SELECT to_char(mes, 'YYYY-MM'), COALESCE(SUM(monto), 0)
        FROM remuneraciones_costos_manuales
        WHERE mes >= date_trunc('month', %s::date) AND mes <= %s
        GROUP BY mes
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to))
            return {r[0]: int(r[1] or 0) for r in cur.fetchall()}


def _build_series_diaria(date_from: str, date_to: str) -> List[dict]:
    """Serie diaria de ingresos/costos marcados/marketing — base única que
    alimenta las tres granularidades (día/semana/mes), reutilizando el mismo
    motor del P&L (_build_pnl_days/_strip_iva_from_pnl_days en
    financial_router.py) + marketing ya auto-ingestado, para que los tres
    niveles siempre calcen exactamente entre sí."""
    from app.booking.financial_router import (
        _get_commissions, _get_bookings_range, _get_marketing_costs_range,
        _get_google_ads_costs_range, _get_gift_cards_pnl_range,
        _build_pnl_days, _strip_iva_from_pnl_days,
    )

    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")

    commissions = _get_commissions()
    bookings = _get_bookings_range(d_from, d_to)
    marketing = _get_marketing_costs_range(d_from, d_to)
    marketing_google = _get_google_ads_costs_range(d_from, d_to)
    gift_cards = _get_gift_cards_pnl_range(d_from, d_to)

    days = _build_pnl_days(bookings, marketing, commissions, d_from, d_to, gift_cards, marketing_google)
    _strip_iva_from_pnl_days(days)

    costos_by_day = _costos_marcados_por_dia(d_from, d_to)

    dias = []
    for day_str, d in sorted(days.items()):
        if not (date_from <= day_str <= date_to):
            continue
        # Reescala el desglose reserva/aloj/exp/extra (que suma al bruto tras
        # descuentos) para que sume exacto a "ingresos" (net_income, que
        # también descuenta comisión de medio de pago) — así las tarjetas de
        # desglose siempre calzan con el total mostrado arriba.
        bruto = d["ingreso_reserva"] + d["ingreso_aloj"] + d["ingreso_exp"] + d["ingreso_extra"]
        factor = (d["net_income"] / bruto) if bruto else 0.0
        dias.append({
            "fecha": day_str,
            "ingresos": d["net_income"],
            "ingreso_reserva": round(d["ingreso_reserva"] * factor),
            "ingreso_aloj":    round(d["ingreso_aloj"] * factor),
            "ingreso_exp":     round(d["ingreso_exp"] * factor),
            "ingreso_extra":   round(d["ingreso_extra"] * factor),
            "costos_marcados": costos_by_day.get(day_str, 0),
            "marketing": d["marketing"],
            "marketing_meta":   d.get("marketing_meta", 0),
            "marketing_google": d.get("marketing_google", 0),
        })
    return dias


def _rollup_mes(dias: List[dict]) -> List[dict]:
    acc: Dict[str, dict] = defaultdict(lambda: {
        "ingresos": 0, "ingreso_reserva": 0, "ingreso_aloj": 0, "ingreso_exp": 0, "ingreso_extra": 0,
        "costos_marcados": 0, "marketing": 0, "marketing_meta": 0, "marketing_google": 0,
    })
    for d in dias:
        mk = d["fecha"][:7]
        acc[mk]["ingresos"] += d["ingresos"]
        acc[mk]["ingreso_reserva"] += d["ingreso_reserva"]
        acc[mk]["ingreso_aloj"] += d["ingreso_aloj"]
        acc[mk]["ingreso_exp"] += d["ingreso_exp"]
        acc[mk]["ingreso_extra"] += d["ingreso_extra"]
        acc[mk]["costos_marcados"] += d["costos_marcados"]
        acc[mk]["marketing"] += d["marketing"]
        acc[mk]["marketing_meta"] += d["marketing_meta"]
        acc[mk]["marketing_google"] += d["marketing_google"]
    return [{"mes": mk, **acc[mk]} for mk in sorted(acc)]


def _week_start(day_str: str) -> str:
    d = date.fromisoformat(day_str)
    return (d - timedelta(days=d.weekday())).isoformat()


def _rollup_semana(dias: List[dict]) -> List[dict]:
    acc: Dict[str, dict] = defaultdict(lambda: {"ingresos": 0, "costos_marcados": 0, "marketing": 0})
    for d in dias:
        acc[_week_start(d["fecha"])]["ingresos"] += d["ingresos"]
        acc[_week_start(d["fecha"])]["costos_marcados"] += d["costos_marcados"]
        acc[_week_start(d["fecha"])]["marketing"] += d["marketing"]
    semanas = []
    for wk in sorted(acc):
        v = acc[wk]
        semanas.append({
            "semana_inicio": wk,
            "semana_fin": (date.fromisoformat(wk) + timedelta(days=6)).isoformat(),
            "ingresos": v["ingresos"],
            "costos_marcados": v["costos_marcados"],
            "marketing": v["marketing"],
            "utilidad_parcial": v["ingresos"] - v["costos_marcados"] - v["marketing"],
        })
    return semanas


def _meses_con_manuales(meses_base: List[dict], d_from: date, d_to: date) -> tuple:
    manuales_by_month = _costos_manuales_por_mes(d_from, d_to)
    meses = []
    seen = set()
    for m in meses_base:
        manual = manuales_by_month.get(m["mes"], 0)
        meses.append({
            **m, "costos_manuales": manual,
            "utilidad_estimada": m["ingresos"] - m["costos_marcados"] - m["marketing"] - manual,
        })
        seen.add(m["mes"])
    for mk, manual in manuales_by_month.items():
        if mk not in seen:
            meses.append({
                "mes": mk, "ingresos": 0,
                "ingreso_reserva": 0, "ingreso_aloj": 0, "ingreso_exp": 0, "ingreso_extra": 0,
                "costos_marcados": 0, "marketing": 0, "marketing_meta": 0, "marketing_google": 0,
                "costos_manuales": manual, "utilidad_estimada": -manual,
            })
    meses.sort(key=lambda m: m["mes"])
    totales = {
        "ingresos": sum(m["ingresos"] for m in meses),
        "ingreso_reserva": sum(m.get("ingreso_reserva", 0) for m in meses),
        "ingreso_aloj": sum(m.get("ingreso_aloj", 0) for m in meses),
        "ingreso_exp": sum(m.get("ingreso_exp", 0) for m in meses),
        "ingreso_extra": sum(m.get("ingreso_extra", 0) for m in meses),
        "costos_marcados": sum(m["costos_marcados"] for m in meses),
        "marketing": sum(m["marketing"] for m in meses),
        "marketing_meta": sum(m.get("marketing_meta", 0) for m in meses),
        "marketing_google": sum(m.get("marketing_google", 0) for m in meses),
        "costos_manuales": sum(m["costos_manuales"] for m in meses),
        "utilidad_estimada": sum(m["utilidad_estimada"] for m in meses),
    }
    return meses, totales


def _compute_resumen(date_from: str, date_to: str) -> dict:
    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")
    dias = _build_series_diaria(date_from, date_to)
    meses, totales = _meses_con_manuales(_rollup_mes(dias), d_from, d_to)
    return {"date_from": date_from, "date_to": date_to, "meses": meses, "totales": totales}


@remuneraciones_router.get("/api/admin/remuneraciones/resumen")
async def get_resumen(
    date_from: str = Query(...),
    date_to: str = Query(...),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    data = _compute_resumen(date_from, date_to)
    return {"ok": True, **data}


@remuneraciones_router.get("/api/admin/remuneraciones/resumen-completo")
async def get_resumen_completo(
    date_from: str = Query(...),
    date_to: str = Query(...),
    x_admin_key: str = Header(""),
):
    """Mismo cálculo que /resumen, pero devuelve también el desglose diario
    y semanal — lo consume remuneraciones_sheets_sync.py; el panel admin no
    lo necesita."""
    _check_auth(x_admin_key)
    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")
    dias = _build_series_diaria(date_from, date_to)
    semanas = _rollup_semana(dias)
    meses, totales = _meses_con_manuales(_rollup_mes(dias), d_from, d_to)
    return {
        "ok": True, "date_from": date_from, "date_to": date_to,
        "dias": dias, "semanas": semanas, "meses": meses, "totales": totales,
    }


@remuneraciones_router.get("/api/admin/remuneraciones/costos-marcados-desglose")
async def get_costos_marcados_desglose(
    date_from: str = Query(...),
    date_to: str = Query(...),
    x_admin_key: str = Header(""),
):
    """Desglose por (categoria_1, categoria_2) de \"costos marcados\"
    dentro del rango — suma todos los meses del rango (para el panel
    admin, date_from/date_to son siempre un único mes)."""
    _check_auth(x_admin_key)
    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")
    por_mes = _costos_marcados_categorias_por_mes(d_from, d_to)
    totales_cat: Dict[tuple, dict] = defaultdict(lambda: {"monto": 0, "monto_facturado": 0})
    for filas in por_mes.values():
        for r in filas:
            totales_cat[(r["categoria_1"], r["categoria_2"])]["monto"] += r["monto"]
            totales_cat[(r["categoria_1"], r["categoria_2"])]["monto_facturado"] += r["monto_facturado"]
    categorias = sorted(
        ({"categoria_1": k[0], "categoria_2": k[1], **v} for k, v in totales_cat.items()),
        key=lambda r: -r["monto"],
    )
    total_excluido = _costos_marcados_excluido_total(d_from, d_to)
    return {
        "ok": True, "categorias": categorias,
        "total": sum(c["monto"] for c in categorias),
        "total_facturado": sum(c["monto_facturado"] for c in categorias),
        "total_excluido": total_excluido,
    }


@remuneraciones_router.get("/api/admin/remuneraciones/costos-descontados")
async def get_costos_descontados(
    date_from: str = Query(...),
    date_to: str = Query(...),
    x_admin_key: str = Header(""),
):
    """Detalle ítem por ítem de lo que se marcó "no considerar" en alguna
    boleta y por eso se restó de Costos Variables (ver
    _costos_marcados_excluido_total) — para el drill-down de "Costos
    descontados" debajo del Total costos en el panel admin."""
    _check_auth(x_admin_key)
    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")
    sql = f"""
        SELECT fm.fecha, fm.categoria_1, fm.categoria_2, gi.descripcion, gi.monto
        FROM finanzas_movimientos fm
        JOIN finanzas_categoria_flags f
          ON fm.categoria_1 = f.categoria_1 AND fm.categoria_2 = f.categoria_2
        JOIN LATERAL (
            SELECT g.id
            FROM gastos g
            WHERE g.fecha = fm.fecha AND ABS(g.monto - fm.cargos) <= {COSTOS_BOLETA_TOLERANCIA_MONTO}
            ORDER BY ABS(g.monto - fm.cargos), g.id
            LIMIT 1
        ) gm ON TRUE
        JOIN gastos_items gi ON gi.gasto_id = gm.id AND gi.incluir_en_remuneraciones = FALSE
        WHERE fm.fecha BETWEEN %s AND %s
          AND fm.cargos IS NOT NULL AND fm.cargos > 0
          AND f.incluir_en_remuneraciones = TRUE
        ORDER BY fm.fecha, gi.id
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to))
            rows = cur.fetchall()
    detalle = [
        {
            "fecha": str(r[0]), "categoria_1": r[1], "categoria_2": r[2],
            "descripcion": r[3] or "", "monto": int(r[4] or 0),
        }
        for r in rows
    ]
    return {"ok": True, "detalle": detalle, "total": sum(d["monto"] for d in detalle)}


@remuneraciones_router.get("/api/admin/remuneraciones/costos-marcados-movimientos")
async def get_costos_marcados_movimientos(
    date_from: str = Query(...),
    date_to: str = Query(...),
    categoria_1: str = Query(...),
    categoria_2: str = Query(""),
    x_admin_key: str = Header(""),
):
    """Movimientos individuales detrás de una fila del desglose de costos
    marcados — para el clic-para-expandir del panel admin. "monto" ya viene
    neto de los ítems que se marcaron como no-considerados en la boleta
    emparejada (ver COSTOS_BOLETA_TOLERANCIA_MONTO); "monto_cargos"/"excluido"
    se incluyen aparte para que la fila se explique sola cuando hay un ajuste.
    "monto_facturado" es ese mismo neto con el IVA recuperable restado si el
    movimiento viene marcado "factura" (ver _iva_strip_sql) — mismo ajuste,
    fila por fila, que ya se ve agregado en el desglose por categoría."""
    _check_auth(x_admin_key)
    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")
    sql = f"""
        SELECT fm.fecha, fm.descripcion, fm.observaciones, fm.categoria_1, fm.categoria_2,
               fm.cargos, COALESCE(excl.excluido, 0), (gm.id IS NOT NULL) AS tiene_boleta,
               {_iva_strip_sql('GREATEST(fm.cargos - COALESCE(excl.excluido, 0), 0)')} AS monto_facturado
        FROM finanzas_movimientos fm
        LEFT JOIN LATERAL (
            SELECT g.id
            FROM gastos g
            WHERE g.fecha = fm.fecha AND ABS(g.monto - fm.cargos) <= {COSTOS_BOLETA_TOLERANCIA_MONTO}
            ORDER BY ABS(g.monto - fm.cargos), g.id
            LIMIT 1
        ) gm ON TRUE
        LEFT JOIN (
            SELECT gasto_id, SUM(monto) AS excluido
            FROM gastos_items
            WHERE incluir_en_remuneraciones = FALSE
            GROUP BY gasto_id
        ) excl ON excl.gasto_id = gm.id
        WHERE fm.fecha BETWEEN %s AND %s AND fm.categoria_1 = %s AND fm.categoria_2 = %s
          AND fm.cargos IS NOT NULL AND fm.cargos > 0
        ORDER BY fm.fecha
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (d_from, d_to, categoria_1, categoria_2))
            rows = cur.fetchall()
            out = []
            for r in rows:
                fecha_r, cargos, observaciones = r[0], int(r[5] or 0), r[2]
                tiene_boleta = bool(r[7])
                # El cruce de arriba sólo prueba fm.cargos — si no encontró
                # nada pero la observación trae el monto total real de la
                # boleta (ver _parse_monto_boleta_from_obs), se reintenta con
                # ese monto sólo para corregir el indicador 🧾 verde/rojo;
                # "excluido"/"monto"/"monto_facturado" quedan intactos (son
                # los que alimentan la utilidad estimada, y esa boleta sigue
                # sin un ítem propio marcado excluir-de-remuneraciones aquí).
                if not tiene_boleta:
                    monto_obs = _parse_monto_boleta_from_obs(observaciones)
                    if monto_obs is not None and monto_obs != cargos:
                        cur.execute(
                            "SELECT 1 FROM gastos WHERE fecha=%s AND ABS(monto - %s) <= %s LIMIT 1",
                            (fecha_r, monto_obs, COSTOS_BOLETA_TOLERANCIA_MONTO),
                        )
                        tiene_boleta = cur.fetchone() is not None
                out.append({
                    "fecha": str(r[0]), "descripcion": r[1], "observaciones": r[2],
                    "categoria_1": r[3], "categoria_2": r[4],
                    "monto": max(cargos - int(r[6] or 0), 0),
                    "monto_cargos": cargos, "excluido": int(r[6] or 0),
                    "tiene_boleta": tiene_boleta, "monto_facturado": int(r[8] or 0),
                })
    return {"ok": True, "movimientos": out}


@remuneraciones_router.get("/api/admin/remuneraciones/boleta-por-movimiento")
async def get_boleta_por_movimiento(
    fecha: str = Query(...),
    monto: int = Query(...),
    observaciones: str = Query(""),
    x_admin_key: str = Header(""),
):
    """Boleta(s) de Gastos que calzan con un movimiento bancario de
    finanzas_movimientos, por coincidencia de fecha EXACTA + monto total
    con una tolerancia chica (± $100, para absorber comisiones/redondeos
    de TEF/tarjeta que hacen que el monto cobrado no sea idéntico al de la
    boleta) — nunca se persiste nada en finanzas_movimientos (se trunca y
    reinserta entera en cada sync del Sheet, ver finanzas_movimientos_sync.py,
    así que cualquier id guardado ahí se perdería solo); el emparejamiento
    se recalcula siempre al vuelo.
    Si `monto` (el cargo bancario de este movimiento) no encuentra nada pero
    la observación trae el monto total real de la boleta (ver
    _parse_monto_boleta_from_obs — pasa cuando este movimiento es sólo la
    porción de una categoría de una boleta repartida entre varias filas),
    se reintenta con ese monto.
    0 boletas: el frontend ofrece crear una nueva prellenada con esta
    fecha/monto. 2+: se devuelven todas (más cercana primero) para que el
    usuario elija cuál ver."""
    _check_auth(x_admin_key)
    try:
        d = date.fromisoformat(fecha)
    except ValueError:
        raise HTTPException(400, "Invalid date format, use YYYY-MM-DD")
    candidatos = []
    monto_obs = _parse_monto_boleta_from_obs(observaciones)
    if monto_obs is not None:
        candidatos.append(monto_obs)
    if monto not in candidatos:
        candidatos.append(monto)
    with get_connection() as conn:
        with conn.cursor() as cur:
            gastos_rows = []
            for candidato in candidatos:
                cur.execute(
                    "SELECT g.id, g.fecha, g.monto, g.descripcion, g.comercio, g.tipo_documento "
                    "FROM gastos g WHERE g.fecha=%s AND ABS(g.monto - %s) <= %s "
                    "ORDER BY ABS(g.monto - %s), g.id",
                    (d, candidato, COSTOS_BOLETA_TOLERANCIA_MONTO, candidato),
                )
                gastos_rows = cur.fetchall()
                if gastos_rows:
                    break
            gastos_ids = [r[0] for r in gastos_rows]
            items_by_gasto: Dict[int, list] = defaultdict(list)
            if gastos_ids:
                cur.execute(
                    "SELECT gi.gasto_id, gi.id, gi.descripcion, gi.monto, "
                    "COALESCE(gi.incluir_en_remuneraciones, TRUE), gi.iva_incluido "
                    "FROM gastos_items gi WHERE gi.gasto_id = ANY(%s) ORDER BY gi.id",
                    (gastos_ids,),
                )
                for r in cur.fetchall():
                    items_by_gasto[r[0]].append({
                        "id": r[1], "descripcion": r[2] or "", "monto": r[3] or 0,
                        "incluir_en_remuneraciones": r[4], "iva_incluido": r[5],
                    })
                # El OCR de gastos_items no sabe de categorías — pero Tomás ya
                # categoriza cada producto (fecha+monto) en flujo_caja_movimientos
                # (p.ej. "Sueldo Tom" para consumo personal). Si ese producto
                # calza con un ítem de la boleta, usamos esa categoría para
                # corregir el desglose (sólo para marcarlo NO considerado —
                # nunca al revés, no pisa un incluir_en_remuneraciones ya en
                # FALSE), igual que el resto del sistema sólo suma categorías
                # con finanzas_categoria_flags.incluir_en_remuneraciones=TRUE.
                fechas_by_gasto = {r[0]: r[1] for r in gastos_rows}
                montos_items = sorted({it["monto"] for items in items_by_gasto.values() for it in items})
                fechas_items = sorted(set(fechas_by_gasto.values()))
                if montos_items:
                    cur.execute(
                        "SELECT fecha, cargos, categoria_1, categoria_2 FROM flujo_caja_movimientos "
                        "WHERE fecha = ANY(%s) AND cargos = ANY(%s) "
                        "AND (categoria_1 != '' OR categoria_2 != '')",
                        (fechas_items, montos_items),
                    )
                    cat_por_fecha_monto = {}
                    for fm_fecha, fm_cargos, cat1, cat2 in cur.fetchall():
                        cat_por_fecha_monto.setdefault((fm_fecha, fm_cargos), (cat1, cat2))
                    if cat_por_fecha_monto:
                        cur.execute("SELECT categoria_1, categoria_2, incluir_en_remuneraciones FROM finanzas_categoria_flags")
                        flags = {(c1, c2): incl for c1, c2, incl in cur.fetchall()}
                        for gid, items in items_by_gasto.items():
                            fecha_g = fechas_by_gasto.get(gid)
                            for it in items:
                                cat = cat_por_fecha_monto.get((fecha_g, it["monto"]))
                                if cat and flags.get(cat) is False:
                                    it["incluir_en_remuneraciones"] = False
                                    it["categoria_1"], it["categoria_2"] = cat
    gastos = [
        {
            "id": r[0], "fecha": str(r[1]), "monto": r[2], "descripcion": r[3] or "",
            "comercio": r[4] or "", "tipo_documento": r[5] or "boleta",
            "items": items_by_gasto.get(r[0], []),
        }
        for r in gastos_rows
    ]
    return {"ok": True, "gastos": gastos}


@remuneraciones_router.post("/api/admin/remuneraciones/sheets-sync")
async def trigger_sheets_sync(x_admin_key: str = Header("")):
    """Dispara una pasada de sync con Google Sheets ahora mismo, sin esperar
    al scheduler de 90s en app/main.py — útil para probar/forzar un push."""
    _check_auth(x_admin_key)
    from app.booking.remuneraciones_sheets_sync import sync_once
    result = sync_once()
    return {"ok": True, **result}


@remuneraciones_router.post("/api/admin/remuneraciones/finanzas-sync")
async def trigger_finanzas_sync(x_admin_key: str = Header("")):
    """Dispara una re-ingesta de Finanzas_HotBoat_5 → Movimientos ahora
    mismo, sin esperar al scheduler de 5 min — útil para probar/forzar un
    pull."""
    _check_auth(x_admin_key)
    from app.booking.finanzas_movimientos_sync import sync_once
    result = sync_once()
    return {"ok": True, **result}


# ── Remuneraciones reales del mes (cascada por rol) ──────────────────────────

@remuneraciones_router.get("/api/admin/remuneraciones/simular")
async def simular_cascada(
    ventas_netas: float = Query(...),
    utilidad_antes: float = Query(...),
    x_admin_key: str = Header(""),
):
    """Corre la cascada de remuneraciones (misma fórmula y % vigentes que el
    mes real, vía _get_cascada_config) sobre un (ventas_netas, utilidad_antes)
    hipotético — usado por el Simulador de escenarios dentro de
    Remuneraciones. No lee datos reales ni escribe nada; es puro cálculo
    sobre la config de roles ya existente, para que un cambio de % ahí se
    refleje también en el simulador sin mantener una segunda copia."""
    _check_auth(x_admin_key)
    config = _get_cascada_config()
    return {"ok": True, **_calc_remuneraciones_cascada(ventas_netas, utilidad_antes, config)}


@remuneraciones_router.get("/api/admin/remuneraciones/bonos")
async def get_bonos(
    year: int = Query(...),
    month: int = Query(...),
    x_admin_key: str = Header(""),
):
    _check_auth(x_admin_key)
    d_from = date(year, month, 1)
    d_to = date(year, month, _cal.monthrange(year, month)[1])
    resumen = _compute_resumen(d_from.isoformat(), d_to.isoformat())
    ventas_netas = resumen["totales"]["ingresos"]
    utilidad_antes = resumen["totales"]["utilidad_estimada"]
    config = _get_cascada_config()
    cascada = _calc_remuneraciones_cascada(ventas_netas, utilidad_antes, config)
    return {"ok": True, "year": year, "month": month, **cascada}


# ── Seguimiento de pagos y vesting por trabajador ────────────────────────────
# El vesting es por PERSONA, no por rol (un rol puede cambiar de persona con
# el tiempo) — este registro es independiente del rol-config de arriba.
#
# Manager/Assistant Manager: esquema TRIMESTRAL. Sueldo base fijo mensual
# (config.roles[rol].sueldo_base) siempre pagado; cada trimestre calendario,
# "Total Trimestre" = suma de pago_manager/pago_assistant_manager (cascada ya
# existente) de los meses activos del trimestre; "Bono Trimestre" = max(0,
# Total Trimestre − 3×sueldo_base) — si da negativo se trata como $0 ese
# trimestre, sin arrastre a trimestres futuros (decisión de Tomás). De ese
# bono, 2/3 se paga de inmediato y 1/3 queda diferido (6 meses Manager / 3
# meses Assistant Manager) — se pierde si la persona renuncia antes.
#
# Vendedor/Ayudante: esquema MENSUAL. 2/3 del cálculo se fija como avance al
# cierre de cada mes; al mes siguiente se recalcula con datos ya firmes y se
# liquida la diferencia — sin pérdida por renuncia (solo ajuste contable).

_ROL_PAGO_FIELD = {"manager": "pago_manager", "assistant_manager": "pago_assistant_manager"}
_ROL_DEFERRAL_MESES = {"manager": 6, "assistant_manager": 3}
_ROL_PAGO_FIELD_MENSUAL = {"vendedor": "pago_vendedores", "ayudante": "pago_ayudantes"}


def _sumar_meses(d: date, n: int) -> date:
    total = d.month - 1 + n
    y = d.year + total // 12
    m = total % 12 + 1
    ultimo_dia = _cal.monthrange(y, m)[1]
    return date(y, m, min(d.day, ultimo_dia))


def _meses_del_trimestre(anio: int, trimestre: int) -> List[date]:
    primer_mes = (trimestre - 1) * 3 + 1
    return [date(anio, primer_mes + i, 1) for i in range(3)]


def _mes_esta_activo(trabajador: dict, mes: date) -> bool:
    ultimo_dia = date(mes.year, mes.month, _cal.monthrange(mes.year, mes.month)[1])
    if trabajador["fecha_ingreso"] > ultimo_dia:
        return False
    if trabajador["fecha_salida"] and trabajador["fecha_salida"] < mes:
        return False
    return True


@remuneraciones_router.get("/api/admin/remuneraciones/trabajadores")
async def list_trabajadores(x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, nombre, rol, fecha_ingreso, fecha_salida, activo "
                "FROM remuneraciones_trabajadores ORDER BY activo DESC, nombre"
            )
            rows = cur.fetchall()
    return {"ok": True, "trabajadores": [
        {"id": r[0], "nombre": r[1], "rol": r[2], "fecha_ingreso": str(r[3]),
         "fecha_salida": str(r[4]) if r[4] else None, "activo": r[5]}
        for r in rows
    ]}


class TrabajadorBody(BaseModel):
    nombre: str
    rol: str
    fecha_ingreso: str
    fecha_salida: Optional[str] = None
    activo: bool = True


def _parse_trabajador_body(body: "TrabajadorBody") -> dict:
    if body.rol not in _ROLES_ORDEN:
        raise HTTPException(400, f"rol inválido, debe ser uno de {_ROLES_ORDEN}")
    try:
        fecha_ingreso = date.fromisoformat(body.fecha_ingreso)
    except ValueError:
        raise HTTPException(400, "fecha_ingreso inválida, usar YYYY-MM-DD")
    fecha_salida = None
    if body.fecha_salida:
        try:
            fecha_salida = date.fromisoformat(body.fecha_salida)
        except ValueError:
            raise HTTPException(400, "fecha_salida inválida, usar YYYY-MM-DD")
    nombre = body.nombre.strip()
    if not nombre:
        raise HTTPException(400, "nombre requerido")
    return {"nombre": nombre, "rol": body.rol, "fecha_ingreso": fecha_ingreso,
            "fecha_salida": fecha_salida, "activo": body.activo}


@remuneraciones_router.post("/api/admin/remuneraciones/trabajadores")
async def crear_trabajador(body: TrabajadorBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    t = _parse_trabajador_body(body)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO remuneraciones_trabajadores (nombre, rol, fecha_ingreso, fecha_salida, activo) "
                "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (t["nombre"], t["rol"], t["fecha_ingreso"], t["fecha_salida"], t["activo"]),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
    return {"ok": True, "id": new_id}


@remuneraciones_router.put("/api/admin/remuneraciones/trabajadores/{trabajador_id}")
async def actualizar_trabajador(trabajador_id: int, body: TrabajadorBody, x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    t = _parse_trabajador_body(body)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE remuneraciones_trabajadores SET nombre=%s, rol=%s, fecha_ingreso=%s, "
                "fecha_salida=%s, activo=%s, updated_at=NOW() WHERE id=%s",
                (t["nombre"], t["rol"], t["fecha_ingreso"], t["fecha_salida"], t["activo"], trabajador_id),
            )
            if not t["activo"]:
                # Forfeiture: cualquier pago diferido todavía pendiente se pierde al renunciar,
                # sin importar si su fecha_pago_diferido ya pasó o no.
                cur.execute(
                    "UPDATE remuneraciones_bonos_trimestrales SET estado_diferido='perdido', updated_at=NOW() "
                    "WHERE trabajador_id=%s AND estado_diferido='pendiente'",
                    (trabajador_id,),
                )
        conn.commit()
    return {"ok": True}


def _calcular_trimestre(trabajador: dict, anio: int, trimestre: int, config: dict) -> Optional[dict]:
    rol = trabajador["rol"]
    if rol not in _ROL_PAGO_FIELD:
        return None
    meses = [m for m in _meses_del_trimestre(anio, trimestre) if _mes_esta_activo(trabajador, m)]
    if not meses:
        return None
    sueldo_base = int((config["roles"].get(rol) or {}).get("sueldo_base", 0) or 0)
    total_trimestre = 0
    for mes in meses:
        d_to = date(mes.year, mes.month, _cal.monthrange(mes.year, mes.month)[1])
        resumen = _compute_resumen(mes.isoformat(), d_to.isoformat())
        cascada = _calc_remuneraciones_cascada(
            resumen["totales"]["ingresos"], resumen["totales"]["utilidad_estimada"], config,
        )
        total_trimestre += cascada[_ROL_PAGO_FIELD[rol]]
    sueldo_pagado = sueldo_base * len(meses)
    bono_trimestre = max(0, round(total_trimestre - sueldo_pagado))
    pago_instantaneo = round(bono_trimestre * 2 / 3)
    pago_diferido = bono_trimestre - pago_instantaneo
    ultimo_mes = _meses_del_trimestre(anio, trimestre)[2]
    fin_trimestre = date(ultimo_mes.year, ultimo_mes.month, _cal.monthrange(ultimo_mes.year, ultimo_mes.month)[1])
    fecha_pago_diferido = _sumar_meses(fin_trimestre, _ROL_DEFERRAL_MESES[rol])
    return {
        "total_trimestre": round(total_trimestre),
        "sueldo_pagado_trimestre": sueldo_pagado,
        "bono_trimestre": bono_trimestre,
        "pago_instantaneo": pago_instantaneo,
        "pago_diferido": pago_diferido,
        "fecha_pago_diferido": fecha_pago_diferido,
    }


def _upsert_trimestre(trabajador_id: int, anio: int, trimestre: int, calc: dict) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO remuneraciones_bonos_trimestrales "
                "(trabajador_id, anio, trimestre, total_trimestre, sueldo_pagado_trimestre, "
                "bono_trimestre, pago_instantaneo, pago_diferido, fecha_pago_diferido) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (trabajador_id, anio, trimestre) DO UPDATE SET "
                "total_trimestre=EXCLUDED.total_trimestre, "
                "sueldo_pagado_trimestre=EXCLUDED.sueldo_pagado_trimestre, "
                "bono_trimestre=EXCLUDED.bono_trimestre, "
                "pago_instantaneo=EXCLUDED.pago_instantaneo, "
                "pago_diferido=EXCLUDED.pago_diferido, "
                "fecha_pago_diferido=EXCLUDED.fecha_pago_diferido, "
                "updated_at=NOW() "
                "WHERE remuneraciones_bonos_trimestrales.estado_diferido != 'perdido'",
                (trabajador_id, anio, trimestre, calc["total_trimestre"], calc["sueldo_pagado_trimestre"],
                 calc["bono_trimestre"], calc["pago_instantaneo"], calc["pago_diferido"], calc["fecha_pago_diferido"]),
            )
        conn.commit()


def _calcular_mes_trabajador(trabajador: dict, mes: date, config: dict) -> Optional[dict]:
    rol = trabajador["rol"]
    if rol not in _ROL_PAGO_FIELD_MENSUAL or not _mes_esta_activo(trabajador, mes):
        return None
    d_to = date(mes.year, mes.month, _cal.monthrange(mes.year, mes.month)[1])
    resumen = _compute_resumen(mes.isoformat(), d_to.isoformat())
    cascada = _calc_remuneraciones_cascada(
        resumen["totales"]["ingresos"], resumen["totales"]["utilidad_estimada"], config,
    )
    return {"pago_mes": cascada[_ROL_PAGO_FIELD_MENSUAL[rol]]}


def _upsert_mes_trabajador(trabajador_id: int, mes: date, estimado_avance: int = None, final_recalculado: int = None) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            if final_recalculado is not None:
                cur.execute(
                    "SELECT estimado_avance FROM remuneraciones_bonos_mensuales WHERE trabajador_id=%s AND mes=%s",
                    (trabajador_id, mes),
                )
                row = cur.fetchone()
                avance_previo = row[0] if row else 0
                liquidacion = round(final_recalculado - avance_previo)
                cur.execute(
                    "INSERT INTO remuneraciones_bonos_mensuales "
                    "(trabajador_id, mes, estimado_avance, final_recalculado, liquidacion) "
                    "VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT (trabajador_id, mes) DO UPDATE SET "
                    "final_recalculado=EXCLUDED.final_recalculado, liquidacion=EXCLUDED.liquidacion, updated_at=NOW()",
                    (trabajador_id, mes, avance_previo, round(final_recalculado), liquidacion),
                )
            else:
                cur.execute(
                    "INSERT INTO remuneraciones_bonos_mensuales (trabajador_id, mes, estimado_avance) "
                    "VALUES (%s,%s,%s) ON CONFLICT (trabajador_id, mes) DO NOTHING",
                    (trabajador_id, mes, round(estimado_avance)),
                )
        conn.commit()


def _recalcular_trabajador(trabajador: dict, config: dict) -> int:
    rol = trabajador["rol"]
    hoy = date.today()
    actualizados = 0
    if rol in _ROL_PAGO_FIELD:
        anio, trimestre = trabajador["fecha_ingreso"].year, (trabajador["fecha_ingreso"].month - 1) // 3 + 1
        trimestre_actual = (hoy.month - 1) // 3 + 1
        while (anio, trimestre) <= (hoy.year, trimestre_actual):
            calc = _calcular_trimestre(trabajador, anio, trimestre, config)
            if calc:
                _upsert_trimestre(trabajador["id"], anio, trimestre, calc)
                actualizados += 1
            trimestre += 1
            if trimestre > 4:
                trimestre, anio = 1, anio + 1
    elif rol in _ROL_PAGO_FIELD_MENSUAL:
        mes = date(trabajador["fecha_ingreso"].year, trabajador["fecha_ingreso"].month, 1)
        mes_actual = date(hoy.year, hoy.month, 1)
        while mes <= mes_actual:
            calc = _calcular_mes_trabajador(trabajador, mes, config)
            if calc:
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT final_recalculado FROM remuneraciones_bonos_mensuales "
                            "WHERE trabajador_id=%s AND mes=%s",
                            (trabajador["id"], mes),
                        )
                        existing = cur.fetchone()
                if existing is None:
                    _upsert_mes_trabajador(trabajador["id"], mes, estimado_avance=calc["pago_mes"] * 2 / 3)
                    actualizados += 1
                elif existing[0] is None and mes < mes_actual:
                    _upsert_mes_trabajador(trabajador["id"], mes, final_recalculado=calc["pago_mes"])
                    actualizados += 1
            mes = _sumar_meses(mes, 1)
    return actualizados


def _recalcular_pagos() -> dict:
    config = _get_cascada_config()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nombre, rol, fecha_ingreso, fecha_salida, activo FROM remuneraciones_trabajadores")
            rows = cur.fetchall()
    trabajadores = [
        {"id": r[0], "nombre": r[1], "rol": r[2], "fecha_ingreso": r[3], "fecha_salida": r[4], "activo": r[5]}
        for r in rows
    ]
    total_actualizados = sum(_recalcular_trabajador(t, config) for t in trabajadores)
    return {"trabajadores": len(trabajadores), "periodos_actualizados": total_actualizados}


def _pagos_reales_por_trabajador(nombre: str, d_from: date, d_to: date) -> int:
    """Suma movimientos de Finanzas_HotBoat_5 cuyo texto (Categoría 2,
    Descripción u Observaciones) menciona el nombre de la persona —
    convención de texto libre que Tomás adopta al anotar sus pagos
    reales, no requiere una columna dedicada."""
    like = f"%{nombre}%"
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(cargos), 0) FROM finanzas_movimientos "
                "WHERE cargos > 0 AND fecha BETWEEN %s AND %s "
                "AND (categoria_2 ILIKE %s OR descripcion ILIKE %s OR observaciones ILIKE %s)",
                (d_from, d_to, like, like, like),
            )
            return int(cur.fetchone()[0] or 0)


@remuneraciones_router.post("/api/admin/remuneraciones/pagos-recalcular")
async def trigger_pagos_recalcular(x_admin_key: str = Header("")):
    """Recalcula (backfill desde la fecha de ingreso de cada trabajador)
    los ledgers trimestrales/mensuales — idempotente, seguro de repetir."""
    _check_auth(x_admin_key)
    result = _recalcular_pagos()
    return {"ok": True, **result}


def _detalle_mes(mes: date, rol: Optional[str], config: dict) -> dict:
    """Desglose auditable de un mes: ingresos/costos/utilidad (motor
    compartido con el PNL) + pago del rol ese mes + el corte semanal
    dentro del mes — para el drill-down de Pagos y Vesting."""
    d_to = date(mes.year, mes.month, _cal.monthrange(mes.year, mes.month)[1])
    resumen = _compute_resumen(mes.isoformat(), d_to.isoformat())
    m = resumen["meses"][0] if resumen["meses"] else {
        "ingresos": 0, "costos_marcados": 0, "marketing": 0, "costos_manuales": 0, "utilidad_estimada": 0,
    }
    pago_rol = None
    if rol:
        cascada = _calc_remuneraciones_cascada(resumen["totales"]["ingresos"], resumen["totales"]["utilidad_estimada"], config)
        pago_rol = cascada[_ROL_PAGO_FIELD.get(rol) or _ROL_PAGO_FIELD_MENSUAL.get(rol)]
    dias = _build_series_diaria(mes.isoformat(), d_to.isoformat())
    return {
        "mes": mes.strftime("%Y-%m"),
        "ingresos": m.get("ingresos", 0),
        "costos_marcados": m.get("costos_marcados", 0),
        "marketing": m.get("marketing", 0),
        "costos_manuales": m.get("costos_manuales", 0),
        "utilidad_estimada": m.get("utilidad_estimada", 0),
        "pago_rol": pago_rol,
        "semanas": _rollup_semana(dias),
    }


@remuneraciones_router.get("/api/admin/remuneraciones/pagos-resumen")
async def get_pagos_resumen(trabajador_id: int = Query(...), x_admin_key: str = Header("")):
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, nombre, rol, fecha_ingreso, fecha_salida, activo "
                "FROM remuneraciones_trabajadores WHERE id=%s", (trabajador_id,),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(404, "trabajador no encontrado")
    trabajador = {"id": row[0], "nombre": row[1], "rol": row[2], "fecha_ingreso": row[3],
                  "fecha_salida": row[4], "activo": row[5]}

    config = _get_cascada_config()
    periodos = []
    if trabajador["rol"] in _ROL_PAGO_FIELD:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT anio, trimestre, total_trimestre, sueldo_pagado_trimestre, bono_trimestre, "
                    "pago_instantaneo, pago_diferido, fecha_pago_diferido, estado_diferido "
                    "FROM remuneraciones_bonos_trimestrales WHERE trabajador_id=%s ORDER BY anio, trimestre",
                    (trabajador_id,),
                )
                rows = cur.fetchall()
        for r in rows:
            anio, trimestre = r[0], r[1]
            meses_activos = [m for m in _meses_del_trimestre(anio, trimestre) if _mes_esta_activo(trabajador, m)]
            if meses_activos:
                d_from = meses_activos[0]
                ultimo = meses_activos[-1]
                d_to = date(ultimo.year, ultimo.month, _cal.monthrange(ultimo.year, ultimo.month)[1])
                pagado_real = _pagos_reales_por_trabajador(trabajador["nombre"], d_from, d_to)
            else:
                pagado_real = 0
            pago_diferido_vigente = r[6] if r[8] == "pendiente" else 0
            periodos.append({
                "periodo": f"{anio}-T{trimestre}",
                "total_trimestre": r[2], "sueldo_pagado_trimestre": r[3], "bono_trimestre": r[4],
                "pago_instantaneo": r[5], "pago_diferido": r[6],
                "fecha_pago_diferido": str(r[7]), "estado_diferido": r[8],
                "pagado_real": pagado_real,
                "saldo_pendiente": (r[3] + r[5] + pago_diferido_vigente) - pagado_real,
                "detalle_meses": [_detalle_mes(m, trabajador["rol"], config) for m in meses_activos],
            })
    elif trabajador["rol"] in _ROL_PAGO_FIELD_MENSUAL:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT mes, estimado_avance, final_recalculado, liquidacion "
                    "FROM remuneraciones_bonos_mensuales WHERE trabajador_id=%s ORDER BY mes",
                    (trabajador_id,),
                )
                rows = cur.fetchall()
        for r in rows:
            mes = r[0]
            d_to = date(mes.year, mes.month, _cal.monthrange(mes.year, mes.month)[1])
            pagado_real = _pagos_reales_por_trabajador(trabajador["nombre"], mes, d_to)
            debido = r[2] if r[2] is not None else r[1]
            periodos.append({
                "periodo": mes.strftime("%Y-%m"),
                "estimado_avance": r[1], "final_recalculado": r[2], "liquidacion": r[3],
                "pagado_real": pagado_real,
                "saldo_pendiente": debido - pagado_real,
                "detalle_meses": [_detalle_mes(mes, trabajador["rol"], config)],
            })

    return {"ok": True, "trabajador": {
        "id": trabajador["id"], "nombre": trabajador["nombre"], "rol": trabajador["rol"],
        "fecha_ingreso": str(trabajador["fecha_ingreso"]),
        "fecha_salida": str(trabajador["fecha_salida"]) if trabajador["fecha_salida"] else None,
        "activo": trabajador["activo"],
    }, "periodos": periodos}


@remuneraciones_router.get("/api/admin/remuneraciones/pagos-resumen-todos")
async def get_pagos_resumen_todos(x_admin_key: str = Header("")):
    """Saldo pendiente acumulado de CADA trabajador (todos los roles, todos
    los períodos ya calculados) — para la vista "cuánto se le debe a cada
    uno" que ven todos los trabajadores, no solo el seleccionado en el
    desplegable. Reutiliza los ledgers ya guardados (no recalcula la
    cascada) para que sea rápido con muchos trabajadores."""
    _check_auth(x_admin_key)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, nombre, rol, fecha_ingreso, fecha_salida, activo "
                "FROM remuneraciones_trabajadores ORDER BY activo DESC, nombre"
            )
            trabajadores = [
                {"id": r[0], "nombre": r[1], "rol": r[2], "fecha_ingreso": r[3], "fecha_salida": r[4], "activo": r[5]}
                for r in cur.fetchall()
            ]

    resultado = []
    for t in trabajadores:
        total_debido = 0
        diferido_pendiente = 0
        if t["rol"] in _ROL_PAGO_FIELD:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT sueldo_pagado_trimestre, pago_instantaneo, pago_diferido, estado_diferido "
                        "FROM remuneraciones_bonos_trimestrales WHERE trabajador_id=%s",
                        (t["id"],),
                    )
                    rows = cur.fetchall()
            for sueldo, instantaneo, diferido, estado in rows:
                total_debido += sueldo + instantaneo + (diferido if estado == "pendiente" else 0)
                if estado == "pendiente":
                    diferido_pendiente += diferido
        elif t["rol"] in _ROL_PAGO_FIELD_MENSUAL:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT estimado_avance, final_recalculado "
                        "FROM remuneraciones_bonos_mensuales WHERE trabajador_id=%s",
                        (t["id"],),
                    )
                    rows = cur.fetchall()
            for estimado, final in rows:
                total_debido += final if final is not None else estimado

        d_from = t["fecha_ingreso"]
        d_to = t["fecha_salida"] or date.today()
        pagado_real = _pagos_reales_por_trabajador(t["nombre"], d_from, d_to) if d_to >= d_from else 0
        resultado.append({
            "id": t["id"], "nombre": t["nombre"], "rol": t["rol"], "activo": t["activo"],
            "total_debido": round(total_debido),
            "diferido_pendiente": round(diferido_pendiente),
            "pagado_real": pagado_real,
            "saldo_pendiente": round(total_debido) - pagado_real,
        })
    return {"ok": True, "trabajadores": resultado}


_PROYECCION_HORIZONTE_MESES = 12


@remuneraciones_router.get("/api/admin/remuneraciones/pagos-proyeccion")
async def get_pagos_proyeccion(x_admin_key: str = Header("")):
    """Serie mensual de pagos — pasados ya calculados + proyección a futuro
    — por trabajador, para el histograma "cuánto se le paga a cada uno, mes
    a mes". Cada mes se parte en dos capas apilables:
    - "sueldo": el sueldo base fijo (Manager/Assistant Manager) — se conoce
      de antemano, así que se proyecta hacia adelante (horizonte fijo)
      incluso para meses que todavía no se han calculado.
    - "bono": pago instantáneo al cierre del trimestre + pago diferido en
      su fecha de vesting (Manager/Assistant Manager), o avance/liquidación
      mensual (Vendedor/Ayudante) — depende de la utilidad real, así que
      solo existe para meses YA calculados (no se proyecta a futuro)."""
    _check_auth(x_admin_key)
    config = _get_cascada_config()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, nombre, rol, fecha_ingreso, fecha_salida, activo "
                "FROM remuneraciones_trabajadores ORDER BY activo DESC, nombre"
            )
            trabajadores = [
                {"id": r[0], "nombre": r[1], "rol": r[2], "fecha_ingreso": r[3], "fecha_salida": r[4], "activo": r[5]}
                for r in cur.fetchall()
            ]

    hoy = date.today()
    mes_actual = date(hoy.year, hoy.month, 1)

    series = []
    meses_set = set()
    for t in trabajadores:
        sueldo_por_mes: Dict[str, int] = defaultdict(int)
        bono_por_mes: Dict[str, int] = defaultdict(int)
        ultimo_mes_cubierto = None

        if t["rol"] in _ROL_PAGO_FIELD:
            sueldo_base = int((config["roles"].get(t["rol"]) or {}).get("sueldo_base", 0) or 0)
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT anio, trimestre, pago_instantaneo, pago_diferido, "
                        "fecha_pago_diferido, estado_diferido "
                        "FROM remuneraciones_bonos_trimestrales WHERE trabajador_id=%s",
                        (t["id"],),
                    )
                    rows = cur.fetchall()
            for anio, trimestre, instantaneo, diferido, fecha_diferido, estado in rows:
                meses_activos = [m for m in _meses_del_trimestre(anio, trimestre) if _mes_esta_activo(t, m)]
                for m in meses_activos:
                    sueldo_por_mes[m.strftime("%Y-%m")] += sueldo_base
                    if ultimo_mes_cubierto is None or m > ultimo_mes_cubierto:
                        ultimo_mes_cubierto = m
                if meses_activos:
                    bono_por_mes[meses_activos[-1].strftime("%Y-%m")] += instantaneo
                if estado == "pendiente" and diferido:
                    bono_por_mes[fecha_diferido.strftime("%Y-%m")] += diferido
                    fecha_diferido_mes = date(fecha_diferido.year, fecha_diferido.month, 1)
                    if ultimo_mes_cubierto is None or fecha_diferido_mes > ultimo_mes_cubierto:
                        ultimo_mes_cubierto = fecha_diferido_mes
            # Proyección a futuro: el sueldo base es conocido de antemano
            # aunque el trimestre todavía no se calcule — el bono no (depende
            # de la utilidad real), así que queda en $0 para esos meses.
            if t["activo"] and sueldo_base > 0:
                inicio_ingreso = date(t["fecha_ingreso"].year, t["fecha_ingreso"].month, 1)
                proximo = _sumar_meses(ultimo_mes_cubierto, 1) if ultimo_mes_cubierto else max(inicio_ingreso, mes_actual)
                for _ in range(_PROYECCION_HORIZONTE_MESES):
                    if not _mes_esta_activo(t, proximo):
                        break
                    sueldo_por_mes[proximo.strftime("%Y-%m")] += sueldo_base
                    proximo = _sumar_meses(proximo, 1)
        elif t["rol"] in _ROL_PAGO_FIELD_MENSUAL:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT mes, estimado_avance, final_recalculado "
                        "FROM remuneraciones_bonos_mensuales WHERE trabajador_id=%s",
                        (t["id"],),
                    )
                    rows = cur.fetchall()
            for mes, estimado, final in rows:
                monto = final if final is not None else estimado
                bono_por_mes[mes.strftime("%Y-%m")] += monto
        else:
            continue

        meses_set.update(sueldo_por_mes.keys())
        meses_set.update(bono_por_mes.keys())
        series.append({
            "id": t["id"], "nombre": t["nombre"], "rol": t["rol"], "activo": t["activo"],
            "sueldo_por_mes": sueldo_por_mes, "bono_por_mes": bono_por_mes,
        })

    meses = sorted(meses_set)
    for s in series:
        s["sueldo"] = [s["sueldo_por_mes"].get(m, 0) for m in meses]
        s["bono"] = [s["bono_por_mes"].get(m, 0) for m in meses]
        del s["sueldo_por_mes"]
        del s["bono_por_mes"]
    return {"ok": True, "meses": meses, "mes_actual": mes_actual.strftime("%Y-%m"), "series": series}
