"""Bidirectional sync between flujo_caja_movimientos and a Google Sheet.

No-ops cleanly (logs once, returns) when GOOGLE_SERVICE_ACCOUNT_JSON isn't
configured yet — the DB/API side of the ledger works standalone; this just
doesn't push/pull until credentials exist. See gastos_router.py's
GEMINI_API_KEY check for the same pattern.
"""
import json
import logging
import re
from typing import Optional

from app.config import get_settings
from app.db.connection import get_connection

logger = logging.getLogger(__name__)

# Column layout (A-I), as Tomás restructured it on 2026-12-09 — replaces the
# old A-J layout (which had Abonos/Saldo/Facturado o IVA/Origen; all dropped:
# Abonos/Saldo weren't read by anything, "Facturado o IVA" here was only
# informational for this sheet (Remuneraciones' own IVA calc reads a column
# of the same name in finanzas_movimientos, a completely different
# Sheet/table — unaffected by dropping it here), and Origen doesn't come
# printed on a boleta).
#
# "Monto unitario" (C) and "Monto boleta" (H) are computed, push-only — never
# parsed back from the sheet (None in SHEET_COLUMNS, same gap convention the
# old "Saldo" column used). "Cantidad" (D) IS bidirectional now: Tomás can
# correct a wrong AI-scanned quantity by hand in the sheet.
SHEET_COLUMNS = [
    "fecha", "descripcion", None, "cantidad", "cargos",
    "categoria_1", "categoria_2", None, "observaciones",
]
LAST_COL = "I"
MONTO_UNITARIO_IDX = 2  # column C — 0-based index into the row array
MONTO_BOLETA_IDX = 7    # column H

_client = None
_client_checked = False


def _get_sheet():
    """Return the target worksheet, or None if credentials aren't configured."""
    global _client, _client_checked
    settings = get_settings()
    if not settings.google_service_account_json or not settings.google_flujo_caja_sheet_id:
        if not _client_checked:
            logger.info("Sheets sync: GOOGLE_SERVICE_ACCOUNT_JSON/GOOGLE_FLUJO_CAJA_SHEET_ID no configurados — sync deshabilitado por ahora")
            _client_checked = True
        return None
    _client_checked = True
    try:
        if _client is None:
            import gspread
            from google.oauth2.service_account import Credentials
            info = json.loads(settings.google_service_account_json)
            scopes = ["https://www.googleapis.com/auth/spreadsheets"]
            creds = Credentials.from_service_account_info(info, scopes=scopes)
            _client = gspread.authorize(creds)
        sh = _client.open_by_key(settings.google_flujo_caja_sheet_id)
        return sh.sheet1
    except Exception as e:
        logger.error(f"Sheets sync: no se pudo abrir el Sheet: {e}")
        return None


def _row_values(mov: dict, monto_unitario=None, monto_boleta=None) -> list:
    """Build the A:I row array. monto_unitario/monto_boleta are computed
    values inserted at their fixed column slots — they're never part of
    `mov` itself (mov only carries the bidirectional DB fields), so a plain
    _row_values(mov) call (no computed args) always leaves those two cells
    blank, which is exactly what the pull-side identity check
    (_cells_equal) wants: it must never fire just because a computed cell
    changed."""
    def fmt(v):
        if v is None:
            return ""
        return str(v)
    out = [fmt(mov.get(col, "")) if col else "" for col in SHEET_COLUMNS]
    if monto_unitario is not None:
        out[MONTO_UNITARIO_IDX] = fmt(monto_unitario)
    if monto_boleta is not None:
        out[MONTO_BOLETA_IDX] = fmt(monto_boleta)
    return out


def push_row(mov_id: int) -> None:
    """Write one flujo_caja_movimientos row to its Sheet row (append if new)."""
    ws = _get_sheet()
    if ws is None:
        return
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT fm.id, fm.fecha, fm.cargos, fm.categoria_1, fm.categoria_2, "
                    "fm.descripcion, fm.observaciones, fm.sheet_row, g.monto, "
                    "COALESCE(fm.cantidad, 1) "
                    "FROM flujo_caja_movimientos fm LEFT JOIN gastos g ON g.id = fm.gasto_id "
                    "WHERE fm.id=%s", (mov_id,)
                )
                r = cur.fetchone()
                if not r:
                    return
                cargos = r[2] or 0
                cantidad = float(r[9] or 1)
                mov = {
                    "fecha": r[1], "cargos": cargos, "cantidad": cantidad,
                    "categoria_1": r[3], "categoria_2": r[4],
                    "descripcion": r[5], "observaciones": r[6],
                }
                sheet_row = r[7]
                monto_boleta = r[8]
                monto_unitario = round(cargos / cantidad) if cantidad else cargos
                values = _row_values(mov, monto_unitario=monto_unitario, monto_boleta=monto_boleta)

                if sheet_row:
                    ws.update(f"A{sheet_row}:{LAST_COL}{sheet_row}", [values])
                else:
                    # table_range acota la "tabla" a A:I — sin esto, append_row
                    # la autodetecta, y con las columnas computadas ya escritas
                    # en otras filas puede confundir el ancho real y pegar la
                    # fila nueva corrida (pasó antes con un layout distinto).
                    resp = ws.append_row(values, value_input_option="USER_ENTERED",
                                          table_range=f"A1:{LAST_COL}1")
                    # Lee la fila real donde quedó escrita del propio response
                    # de la API (updates.updatedRange, ej. "Sheet1!A163:I163") —
                    # NUNCA re-leer con get_all_values() para inferirla: un
                    # rango "usado" de la hoja más grande que el contenido real
                    # (filas en blanco que cuentan igual para la API) hace que
                    # todos los pushes calculen la MISMA fila fantasma, pisando
                    # el mismo rango una y otra vez (pasó entre el 2026-12-11 y
                    # el 2026-12-17 — ver resync histórico de ese período).
                    updated_range = (resp or {}).get("updates", {}).get("updatedRange", "")
                    m = re.search(r"![A-Z]+(\d+)", updated_range)
                    sheet_row = int(m.group(1)) if m else len(ws.get_all_values())

                # sheet_snapshot solo guarda los campos bidireccionales (los
                # que de verdad puede editar un humano) — _row_values(mov) sin
                # los computed args, para que _cells_equal() nunca confunda un
                # cambio real con uno que solo movió monto_unitario/boleta.
                cur.execute(
                    "UPDATE flujo_caja_movimientos SET sheet_row=%s, "
                    "sheet_snapshot=%s, pushed_at=NOW() WHERE id=%s",
                    (sheet_row, json.dumps(mov, default=str), mov_id),
                )
            conn.commit()
    except Exception as e:
        logger.error(f"Sheets push_row({mov_id}) failed: {e}")


def clear_row(mov_id: int) -> None:
    """Blank out a Sheet row on delete — never remove it (would shift every
    other row's stored sheet_row out from under it)."""
    ws = _get_sheet()
    if ws is None:
        return
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT sheet_row FROM flujo_caja_movimientos WHERE id=%s", (mov_id,))
                r = cur.fetchone()
        if r and r[0]:
            ws.update(f"A{r[0]}:{LAST_COL}{r[0]}", [[""] * len(SHEET_COLUMNS)])
    except Exception as e:
        logger.error(f"Sheets clear_row({mov_id}) failed: {e}")


def _cells_equal(a: dict, b: dict) -> bool:
    return _row_values(a) == _row_values(b)


def _parse_amount(raw: str) -> Optional[int]:
    """Strip $, spaces, and thousands separators (',' or '.') — the sheet
    may hold hand-typed currency text like "$6,970" or "6.970"; CLP has no
    cents, so keep only the digits."""
    raw = (raw or "").strip()
    if not raw:
        return None
    digits = "".join(c for c in raw if c.isdigit())
    return int(digits) if digits else None


def _parse_qty(raw: str) -> Optional[float]:
    """Cantidad admite decimales (ej. 1.5 kg) — coma o punto, lo que Tomás
    haya tipeado a mano."""
    raw = (raw or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_sheet_date(raw: str) -> Optional[str]:
    """ISO (our own pushes write this) first, then D/M/YYYY (Chilean hand
    entry) — explicit dayfirst so Postgres's default MDY parsing never
    silently swaps day/month on a human-typed date."""
    raw = (raw or "").strip()
    if not raw:
        return None
    from datetime import datetime
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    logger.warning(f"Sheets sync: fecha '{raw}' no se pudo parsear, se deja NULL")
    return None


def sync_once() -> dict:
    """One reconciliation pass: pull manual Sheet edits into the DB, then
    push any DB-side changes that haven't reached the Sheet yet."""
    ws = _get_sheet()
    if ws is None:
        return {"skipped": True}

    pulled = 0
    pushed = 0
    try:
        all_values = ws.get_all_values()
    except Exception as e:
        logger.error(f"Sheets sync_once: no se pudo leer el Sheet: {e}")
        return {"error": str(e)}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, sheet_row, sheet_snapshot, fecha, cargos, cantidad, "
                "categoria_1, categoria_2, descripcion, observaciones, updated_at "
                "FROM flujo_caja_movimientos"
            )
            rows = cur.fetchall()
            by_sheet_row = {r[1]: r for r in rows if r[1]}

            # 1) Sheet → DB: any data row (2+) that differs from its last-known
            # snapshot. Deliberately does NOT set pushed_at here (only
            # updated_at) — so step 2 below picks the row back up and calls
            # push_row(), which recomputes monto_unitario from the (possibly
            # just-edited) cantidad/cargos and writes the canonical row back.
            for idx, row_vals in enumerate(all_values[1:], start=2):
                if not any(c.strip() for c in row_vals[:2]):
                    continue  # blank Fecha AND Descripción (columns A, B) — not a real row yet
                sheet_mov = {col: (row_vals[i] if i < len(row_vals) else "") for i, col in enumerate(SHEET_COLUMNS) if col}

                existing = by_sheet_row.get(idx)
                if existing:
                    snapshot = existing[2] if isinstance(existing[2], dict) else (json.loads(existing[2]) if existing[2] else {})
                    if _cells_equal(sheet_mov, snapshot):
                        continue  # unchanged since last sync

                parsed_fecha = _parse_sheet_date(sheet_mov["fecha"])
                parsed_cargos = _parse_amount(sheet_mov["cargos"])
                parsed_cantidad = _parse_qty(sheet_mov["cantidad"]) or 1

                if existing:
                    cur.execute(
                        "UPDATE flujo_caja_movimientos SET fecha=%s, cargos=%s, cantidad=%s, "
                        "categoria_1=%s, categoria_2=%s, descripcion=%s, observaciones=%s, "
                        "sheet_snapshot=%s, updated_at=NOW() "
                        "WHERE id=%s",
                        (parsed_fecha, parsed_cargos, parsed_cantidad,
                         sheet_mov["categoria_1"], sheet_mov["categoria_2"], sheet_mov["descripcion"],
                         sheet_mov["observaciones"],
                         json.dumps(sheet_mov), existing[0]),
                    )
                else:
                    cur.execute(
                        "INSERT INTO flujo_caja_movimientos "
                        "(fecha, cargos, cantidad, categoria_1, categoria_2, descripcion, "
                        "observaciones, sheet_row, sheet_snapshot) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (parsed_fecha, parsed_cargos, parsed_cantidad,
                         sheet_mov["categoria_1"], sheet_mov["categoria_2"], sheet_mov["descripcion"],
                         sheet_mov["observaciones"],
                         idx, json.dumps(sheet_mov)),
                    )
                pulled += 1
            conn.commit()

            # 2) DB → Sheet: rows changed since their last push (no sheet_row,
            # or updated_at moved past pushed_at — includes rows step 1 just
            # pulled, since those never got pushed_at bumped).
            cur.execute(
                "SELECT id FROM flujo_caja_movimientos WHERE sheet_row IS NULL "
                "OR updated_at > COALESCE(pushed_at, 'epoch')"
            )
            to_push = [r[0] for r in cur.fetchall()]

    for mov_id in to_push:
        push_row(mov_id)
        pushed += 1

    return {"pulled": pulled, "pushed": pushed}


def resync_all_rows() -> dict:
    """One-off: re-escribe A:I completo para TODAS las filas ya sincronizadas,
    directo desde la BD — para cuando el layout del Sheet cambió (columnas
    reordenadas/eliminadas a mano) o quedó corrido por algún bug de escritura.
    Idempotente. Una sola llamada batched (ver backfill_monto_boleta en
    versiones anteriores de este archivo: escrituras individuales pegan en el
    cupo de "Write requests per minute" de Sheets apenas hay más de un puñado
    de filas)."""
    ws = _get_sheet()
    if ws is None:
        return {"skipped": True}

    # Limpia encabezados sueltos en J1:M1 que quedaron del layout A-J/K-M
    # anterior — ahora son columnas sin uso, ya no forman parte de A:I.
    try:
        stray = ws.get("J1:M1")
        if stray and any((c or "").strip() for c in stray[0]):
            ws.update("J1:M1", [[""] * 4])
    except Exception as e:
        logger.warning(f"resync_all_rows: no se pudo limpiar J1:M1: {e}")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT fm.sheet_row, fm.fecha, fm.cargos, fm.categoria_1, fm.categoria_2, "
                "fm.descripcion, fm.observaciones, g.monto, COALESCE(fm.cantidad, 1) "
                "FROM flujo_caja_movimientos fm LEFT JOIN gastos g ON g.id = fm.gasto_id "
                "WHERE fm.sheet_row IS NOT NULL ORDER BY fm.sheet_row"
            )
            rows = cur.fetchall()
    if not rows:
        return {"rows_written": 0, "rows_total": 0}

    data = []
    for sheet_row, fecha, cargos, cat1, cat2, descripcion, obs, monto_boleta, cantidad in rows:
        cargos = cargos or 0
        cantidad = float(cantidad or 1)
        mov = {
            "fecha": fecha, "cargos": cargos, "cantidad": cantidad,
            "categoria_1": cat1, "categoria_2": cat2,
            "descripcion": descripcion, "observaciones": obs,
        }
        monto_unitario = round(cargos / cantidad) if cantidad else cargos
        values = _row_values(mov, monto_unitario=monto_unitario, monto_boleta=monto_boleta)
        data.append({"range": f"A{sheet_row}:{LAST_COL}{sheet_row}", "values": [values]})
    try:
        ws.batch_update(data)
        return {"rows_written": len(rows), "rows_total": len(rows)}
    except Exception as e:
        logger.error(f"resync_all_rows: batch_update falló: {e}")
        return {"rows_written": 0, "rows_total": len(rows), "error": str(e)}
