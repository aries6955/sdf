from .inputs import date_or_none, float_or_none, int_or_none


class PaymentRejected(Exception):
    pass


def record(
    conn,
    *,
    meter_id: int,
    payment_date: str,
    amount,
    reading_value=None,
    unit_price=None,
    note: str = "",
) -> float:
    value = float_or_none(amount)
    if value is None:
        raise PaymentRejected("请填写账单金额")
    day = date_or_none(payment_date)
    if day is None:
        raise PaymentRejected("请填写正确的缴费日期")
    meter = conn.execute("SELECT level FROM meters WHERE id=?", (meter_id,)).fetchone()
    if not meter or meter["level"] != "main":
        raise PaymentRejected("缴费只能记在总表上")
    rounded = round(value, 2)
    conn.execute(
        "INSERT INTO payments(meter_id,payment_date,reading_value,unit_price,amount,note) "
        "VALUES (?,?,?,?,?,?)",
        (
            meter_id,
            day,
            int_or_none(reading_value),
            float_or_none(unit_price),
            rounded,
            note.strip(),
        ),
    )
    return rounded


def delete(conn, payment_id: int) -> None:
    conn.execute("DELETE FROM payments WHERE id=?", (payment_id,))


def _filter(meter_id: int | None = None, meter_type: str = "",
            date_from: str = "", date_to: str = "") -> tuple[str, list]:
    where, params = [], []
    if meter_id:
        where.append("p.meter_id = ?")
        params.append(meter_id)
    if meter_type:
        where.append("m.meter_type = ?")
        params.append(meter_type)
    if date_from:
        where.append("p.payment_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("p.payment_date <= ?")
        params.append(date_to)
    return ("WHERE " + " AND ".join(where)) if where else "", params


def summary(conn, *, meter_id: int | None = None, meter_type: str = "",
            date_from: str = "", date_to: str = ""):
    clause, params = _filter(meter_id, meter_type, date_from, date_to)
    return conn.execute(
        f"SELECT COUNT(*) n, COALESCE(SUM(p.amount),0) s FROM payments p "
        f"JOIN meters m ON p.meter_id=m.id {clause}",
        params,
    ).fetchone()


def predecessors(conn, rows) -> dict[int, int | None]:
    meter_ids = {r["meter_id"] for r in rows if r["reading_value"] is not None}
    if not meter_ids:
        return {}
    seq = conn.execute(
        f"SELECT id, meter_id, reading_value FROM payments "
        f"WHERE meter_id IN ({','.join('?' * len(meter_ids))}) AND reading_value IS NOT NULL "
        "ORDER BY meter_id, payment_date, id",
        list(meter_ids),
    ).fetchall()
    prev_of: dict[int, int | None] = {}
    last: dict[int, int] = {}
    for r in seq:
        prev_of[r["id"]] = last.get(r["meter_id"])
        last[r["meter_id"]] = r["reading_value"]
    return {r["id"]: prev_of.get(r["id"]) for r in rows}


def list_page(
    conn,
    *,
    meter_id: int | None = None,
    meter_type: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int | None = None,
    offset: int = 0,
) -> list[dict]:
    clause, params = _filter(meter_id, meter_type, date_from, date_to)
    sql = (f"SELECT p.*, m.name AS meter_name, m.meter_type FROM payments p "
           f"JOIN meters m ON p.meter_id=m.id {clause} "
           "ORDER BY p.payment_date DESC, p.id DESC")
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = params + [limit, offset]
    rows = [dict(x) for x in conn.execute(sql, params)]
    prevs = predecessors(conn, rows)
    for x in rows:
        prev = prevs.get(x["id"])
        x["prev_reading"] = prev
        x["period_usage"] = (
            x["reading_value"] - prev
            if prev is not None and x["reading_value"] is not None
            else None
        )
    return rows


def latest_readings(conn, meter_ids: list[int]) -> dict[str, int | None]:
    out = {str(mid): None for mid in meter_ids}
    if not meter_ids:
        return out
    seq = conn.execute(
        f"SELECT meter_id, reading_value FROM payments "
        f"WHERE meter_id IN ({','.join('?' * len(meter_ids))}) AND reading_value IS NOT NULL "
        "ORDER BY meter_id, payment_date, id",
        list(meter_ids),
    ).fetchall()
    for r in seq:
        out[str(r["meter_id"])] = r["reading_value"]
    return out


def active_main_meters(conn) -> list[dict]:
    return [
        dict(x)
        for x in conn.execute(
            "SELECT * FROM meters WHERE level='main' AND retired_on IS NULL "
            "ORDER BY meter_type, id"
        )
    ]


def per_meter_totals(conn) -> list[dict]:
    return [
        dict(x)
        for x in conn.execute(
            "SELECT m.id, m.name, m.meter_type, COALESCE(SUM(p.amount),0) AS total "
            "FROM meters m LEFT JOIN payments p ON p.meter_id=m.id "
            "WHERE m.level='main' GROUP BY m.id ORDER BY m.meter_type, m.id"
        )
    ]
