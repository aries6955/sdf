from datetime import date

from .inputs import int_or_none


class MeterRejected(Exception):
    pass


def _parse_base(level: str, phase: str, base_value, base_parts, fallback=None):
    if phase == "three":
        parts = tuple(int_or_none(x) for x in (base_parts or (None, None, None)))
        if all(p is None for p in parts):
            if fallback is not None:
                return fallback[0], fallback[1:]
            if level == "sub":
                raise MeterRejected("三相电表需分别填写三个基数")
            return None, (None, None, None)
        if any(p is None or p < 0 for p in parts):
            raise MeterRejected("三相电表需分别填写三个基数")
        return sum(parts), parts
    base_i = int_or_none(base_value)
    if base_i is not None and base_i < 0:
        raise MeterRejected("请填写不小于 0 的表基数")
    if level == "sub" and base_i is None:
        raise MeterRejected("请填写不小于 0 的表基数")
    return base_i, (None, None, None)


def _validate_parent(conn, level: str, main_meter_id, self_id: int | None = None) -> int | None:
    if level != "sub":
        return None
    main_id = int_or_none(main_meter_id)
    if not main_id:
        return None
    if self_id is not None and main_id == self_id:
        raise MeterRejected("所属总表不能是自己")
    parent = conn.execute("SELECT level FROM meters WHERE id=?", (main_id,)).fetchone()
    if not parent or parent["level"] != "main":
        raise MeterRejected("所属总表必须是一块总表")
    return main_id


def create(
    conn,
    *,
    name: str,
    meter_type: str,
    level: str,
    main_meter_id=None,
    phase: str = "single",
    installed_on: str = "",
    base_value=None,
    base_parts=None,
    note: str = "",
) -> int:
    if meter_type not in ("water", "electricity"):
        raise MeterRejected("类型只能是水或电")
    if level not in ("main", "sub"):
        raise MeterRejected("级别只能是总表或分表")
    clean_name = name.strip()
    if not clean_name:
        raise MeterRejected("请填写表名")
    clean_phase = phase if (meter_type == "electricity" and phase in ("single", "three")) else "single"
    clean_date = installed_on or date.today().isoformat()
    base_i, parts_i = _parse_base(level, clean_phase, base_value, base_parts)
    main_id = _validate_parent(conn, level, main_meter_id)
    cur = conn.execute(
        "INSERT INTO meters(name,meter_type,level,main_meter_id,phase,base_value,"
        "base_r1,base_r2,base_r3,installed_on,note) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            clean_name,
            meter_type,
            level,
            main_id,
            clean_phase,
            base_i,
            *parts_i,
            clean_date,
            note.strip(),
        ),
    )
    return cur.lastrowid


def update(
    conn,
    meter_id: int,
    *,
    name: str,
    meter_type: str = "",
    level: str = "",
    phase: str = "single",
    main_meter_id=None,
    installed_on: str = "",
    base_value=None,
    base_parts=None,
    note: str = "",
) -> None:
    clean_name = name.strip()
    if not clean_name:
        raise MeterRejected("请填写表名")
    m = conn.execute("SELECT * FROM meters WHERE id=?", (meter_id,)).fetchone()
    if not m:
        raise MeterRejected("表不存在")
    has_history = bool(
        conn.execute("SELECT 1 FROM readings WHERE meter_id=? LIMIT 1", (meter_id,)).fetchone()
    )
    new_type = meter_type if meter_type in ("water", "electricity") else m["meter_type"]
    new_level = level if level in ("main", "sub") else m["level"]
    new_phase = phase if (new_type == "electricity" and phase in ("single", "three")) else "single"
    if has_history and (
        new_type != m["meter_type"] or new_level != m["level"] or new_phase != m["phase"]
    ):
        raise MeterRejected("已有读数的表不能改类型、级别或制式;请换表重建")
    main_id = _validate_parent(conn, new_level, main_meter_id, self_id=meter_id)
    fallback = (m["base_value"], m["base_r1"], m["base_r2"], m["base_r3"])
    base_i, parts_i = _parse_base(new_level, new_phase, base_value, base_parts, fallback=fallback)
    conn.execute(
        "UPDATE meters SET name=?, meter_type=?, level=?, phase=?, main_meter_id=?, "
        "base_value=?, base_r1=?, base_r2=?, base_r3=?, "
        "installed_on=COALESCE(NULLIF(?,''),installed_on), note=? WHERE id=?",
        (
            clean_name,
            new_type,
            new_level,
            new_phase,
            main_id,
            base_i,
            *parts_i,
            installed_on,
            note.strip(),
            meter_id,
        ),
    )


def usage_flags(conn, meter_ids) -> dict[int, str]:
    meter_ids = list(meter_ids)
    if not meter_ids:
        return {}
    marks = ",".join("?" * len(meter_ids))
    hits: dict[int, str] = {}
    checks = (
        ("已有读数", f"SELECT DISTINCT meter_id AS mid FROM readings "
                   f"WHERE meter_id IN ({marks})"),
        ("已有缴费记录", f"SELECT DISTINCT meter_id AS mid FROM payments "
                       f"WHERE meter_id IN ({marks})"),
        ("已有换表记录", f"SELECT DISTINCT mid FROM ("
                       f"SELECT old_meter_id AS mid FROM meter_switches "
                       f"UNION ALL SELECT new_meter_id AS mid FROM meter_switches) "
                       f"WHERE mid IN ({marks})"),
        ("正在使用", f"SELECT id AS mid FROM meters WHERE id IN ({marks}) "
                   f"AND line_id IS NOT NULL"),
        ("下面还挂着分表", f"SELECT main_meter_id AS mid FROM meters "
                        f"WHERE main_meter_id IN ({marks})"),
    )
    for label, sql in checks:
        for r in conn.execute(sql, meter_ids):
            hits.setdefault(r["mid"], label)
    return hits


def in_use_reason(conn, meter_id: int) -> str:
    return usage_flags(conn, [meter_id]).get(meter_id, "")


def delete(conn, meter_id: int) -> None:
    if not conn.execute("SELECT 1 FROM meters WHERE id=?", (meter_id,)).fetchone():
        raise MeterRejected("表不存在")
    why = in_use_reason(conn, meter_id)
    if why:
        raise MeterRejected(f"该表{why},不能删除;在用的表请先换表")
    conn.execute("DELETE FROM meters WHERE id=?", (meter_id,))


def list_with_status(conn) -> list[dict]:
    rows = [
        dict(x)
        for x in conn.execute(
            "SELECT m.*, l.id AS line_id, h.name AS holder, h.id AS holder_id "
            "FROM meters m LEFT JOIN lines l ON l.id = m.line_id AND l.move_out_date IS NULL "
            "LEFT JOIN households h ON h.id = l.household_id "
            "ORDER BY m.level, m.meter_type, m.id"
        )
    ]
    history_ids = {r["meter_id"] for r in conn.execute("SELECT DISTINCT meter_id FROM readings")}
    flags = usage_flags(conn, [x["id"] for x in rows])
    for x in rows:
        x["has_history"] = x["id"] in history_ids
        x["can_delete"] = not flags.get(x["id"])
    return rows


def brief_list(conn) -> list[dict]:
    lasts = {
        r["meter_id"]: r
        for r in conn.execute(
            "SELECT * FROM readings r WHERE r.id = (SELECT r2.id FROM readings r2 "
            "WHERE r2.meter_id = r.meter_id ORDER BY r2.reading_date DESC, r2.id DESC "
            "LIMIT 1)")
    }
    rows = []
    for m in conn.execute(
        "SELECT m.*, l.id AS line_id, l.household_id, h.name AS holder "
        "FROM meters m LEFT JOIN lines l ON l.id = m.line_id AND l.move_out_date IS NULL "
        "LEFT JOIN households h ON h.id = l.household_id "
        "WHERE m.level='sub' AND m.retired_on IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM meters c WHERE c.main_meter_id = m.id) "
        "ORDER BY m.meter_type, m.id"
    ):
        d = dict(m)
        last = lasts.get(m["id"])
        if last:
            d["last_value"] = last["value"]
            d["last_parts"] = tuple(last[x] for x in ("r1", "r2", "r3"))
            d["last_source"] = "退租读数" if last["kind"] == "move_out" else "最近抄表"
        else:
            d["last_value"] = m["base_value"]
            d["last_parts"] = (m["base_r1"], m["base_r2"], m["base_r3"])
            d["last_source"] = "表基数"
        d["last_price"] = last["tenant_price"] if last else None
        rows.append(d)
    return rows


def assign_error(conn, meter) -> str | None:
    if meter["level"] != "sub":
        return f"「{meter['name']}」是总表,不能分配给租户"
    if meter["retired_on"]:
        return f"「{meter['name']}」已换下,不能分配"
    if meter["line_id"]:
        return f"「{meter['name']}」现在有人在用,请先给上一任退租"
    if conn.execute("SELECT 1 FROM meters WHERE main_meter_id=?", (meter["id"],)).fetchone():
        return f"「{meter['name']}」下面挂着分表,是总表口径,不能分配给租户"
    return None
