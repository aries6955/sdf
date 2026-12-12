from .inputs import date_or_none, float_or_none, int_or_none
from .readings import phase_mismatch


class PaymentRejected(Exception):
    pass


def _parts_of(row):
    if row is None or row["r1"] is None:
        return None
    return tuple(row[x] for x in ("r1", "r2", "r3"))


def record(
    conn,
    *,
    meter_id: int,
    payment_date: str,
    amount,
    reading_value=None,
    reading_parts=None,
    unit_price=None,
    note: str = "",
) -> float:
    value = float_or_none(amount)
    if value is None:
        raise PaymentRejected("请填写账单金额")
    price = float_or_none(unit_price)
    if price is None or price < 0:
        raise PaymentRejected("请填写账单单价")
    day = date_or_none(payment_date)
    if day is None:
        raise PaymentRejected("请填写正确的缴费日期")
    meter = conn.execute("SELECT * FROM meters WHERE id=?", (meter_id,)).fetchone()
    if not meter or meter["level"] != "main":
        raise PaymentRejected("缴费只能记在总表上")
    if meter["phase"] == "three":
        parts = tuple(int_or_none(x) for x in (reading_parts or (None, None, None)))
        if len(parts) != 3 or any(p is None or p < 0 for p in parts):
            raise PaymentRejected("三相电表需分别填写 A/B/C 三个读数")
        value_reading = sum(parts)
    else:
        parts = (None, None, None)
        value_reading = int_or_none(reading_value)
        if value_reading is None or value_reading < 0:
            raise PaymentRejected("请填写账单读数")
    prev = conn.execute(
        "SELECT reading_value, r1, r2, r3 FROM payments WHERE meter_id=? AND payment_date<?"
        " ORDER BY payment_date DESC, id DESC LIMIT 1", (meter_id, day)).fetchone()
    if prev is None:
        prev_reading, prev_parts = installed_baseline(meter)
    else:
        prev_reading = prev["reading_value"]
        prev_parts = (prev["r1"], prev["r2"], prev["r3"])
    if prev_reading is not None and value_reading < prev_reading:
        raise PaymentRejected(
            f"账单读数 {value_reading} 小于上次读数 {prev_reading},请核对")
    msg = phase_mismatch(parts, prev_parts)
    if msg:
        raise PaymentRejected(f"{msg},请核对")
    nxt = conn.execute(
        "SELECT reading_value, r1, r2, r3 FROM payments WHERE meter_id=? AND payment_date>?"
        " ORDER BY payment_date, id LIMIT 1", (meter_id, day)).fetchone()
    if nxt is not None and nxt["reading_value"] is not None \
            and value_reading > nxt["reading_value"]:
        raise PaymentRejected(
            f"账单读数 {value_reading} 大于后一条读数 {nxt['reading_value']},请核对")
    msg = phase_mismatch(parts, (nxt["r1"], nxt["r2"], nxt["r3"]), higher=True) \
        if nxt is not None else None
    if msg:
        raise PaymentRejected(f"{msg},请核对")

    rounded = round(value, 2)
    conn.execute(
        "INSERT INTO payments(meter_id,payment_date,reading_value,r1,r2,r3,unit_price,amount,note) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            meter_id,
            day,
            value_reading,
            *parts,
            price,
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


def predecessors(conn, rows) -> dict[int, object]:
    meter_ids = {r["meter_id"] for r in rows if r["reading_value"] is not None}
    if not meter_ids:
        return {}
    seq = conn.execute(
        f"SELECT id, meter_id, reading_value, r1, r2, r3 FROM payments "
        f"WHERE meter_id IN ({','.join('?' * len(meter_ids))}) AND reading_value IS NOT NULL "
        "ORDER BY meter_id, payment_date, id",
        list(meter_ids),
    ).fetchall()
    prev_of: dict[int, object] = {}
    last: dict[int, object] = {}
    for r in seq:
        prev_of[r["id"]] = last.get(r["meter_id"])
        last[r["meter_id"]] = r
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
        prev_value = prev["reading_value"] if prev is not None else None
        x["prev_reading"] = prev_value
        x["reading_parts"] = _parts_of(x)
        x["prev_parts"] = _parts_of(prev)
        x["period_usage"] = (
            x["reading_value"] - prev_value
            if prev_value is not None and x["reading_value"] is not None
            else None
        )
    return rows


def latest_context(conn, meter_ids: list[int]) -> dict[str, dict]:
    out = {str(mid): {"reading": None, "parts": None, "price": None} for mid in meter_ids}
    if not meter_ids:
        return out
    seq = conn.execute(
        f"SELECT meter_id, reading_value, r1, r2, r3, unit_price FROM payments "
        f"WHERE meter_id IN ({','.join('?' * len(meter_ids))}) "
        "ORDER BY meter_id, payment_date, id",
        list(meter_ids),
    ).fetchall()
    for r in seq:
        ctx = out[str(r["meter_id"])]
        if r["unit_price"] is not None:
            ctx["price"] = r["unit_price"]
        if r["reading_value"] is not None:
            ctx["reading"] = r["reading_value"]
            ctx["parts"] = _parts_of(r)
    return out


def installed_baseline(meter) -> tuple[int | None, list[int] | None]:
    parts = [meter[f"base_r{i}"] for i in (1, 2, 3)]
    return meter["base_value"], (parts if any(p is not None for p in parts) else None)


def latest_readings(conn, meter_ids: list[int]) -> dict[str, int | None]:
    return {k: v["reading"] for k, v in latest_context(conn, meter_ids).items()}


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
