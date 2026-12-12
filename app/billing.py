"""计费:账期沿「计量线」连续计算。

一条线 = 一个租户、一路水电、从入户读数到退租读数。
线内的账期由读数划界:入户读数开第一条,每次抄表结一条,退租读数结最后一条。

换表不切断账期:旧表终读数(switch_out)与新表基数(switch_base)记在同一条线上,
用量按表分段累加 —— 旧表段 (终读数 − 上次读数) + 新表段 (本次读数 − 新表基数)。
"""

import statistics

from .ledger import ledger_view
from .reading_index import latest_meter_names, readings_by_line, readings_on_line

BOUNDARY_KINDS = ("move_in", "periodic", "move_out")

ANOMALY_MIN_HISTORY = 3
ANOMALY_Z = 2.0
ANOMALY_RATIO = 1.3
ANOMALY_FLOOR = {"water": 2, "electricity": 10}


def get_line(conn, line_id: int):
    return conn.execute("SELECT * FROM lines WHERE id = ?", (line_id,)).fetchone()


def segment_usage(rows, start_row, end_row) -> int:
    """start_row 之后到 end_row(含)的用量,跨表分段累加。"""
    usage = 0
    cur_meter = start_row["meter_id"]
    cur_value = start_row["value"]
    started = False
    for r in rows:
        if not started:
            if r["id"] == start_row["id"]:
                started = True
            continue
        if r["meter_id"] == cur_meter:
            usage += r["value"] - cur_value
        cur_meter = r["meter_id"]
        cur_value = r["value"]
        if r["id"] == end_row["id"]:
            break
    return usage


def _period(rows, prev, cur) -> dict:
    usage = segment_usage(rows, prev, cur)
    return {
        "line_id": cur["line_id"],
        "reading_id": cur["id"],
        "start": prev["reading_date"],
        "end": cur["reading_date"],
        "usage": usage,
        "unit_price": cur["tenant_price"],
        "amount": round(usage * cur["tenant_price"], 2),
        # 账期两端的表读数,供统计页展示;跨表分段时两者取自不同的表。
        # 三相表同时带出分相,否则只看得到合计,无法核对。
        "start_value": prev["value"],
        "end_value": cur["value"],
        "start_r1": prev["r1"], "start_r2": prev["r2"], "start_r3": prev["r3"],
        "end_r1": cur["r1"], "end_r2": cur["r2"], "end_r3": cur["r3"],
    }


def periods_for_line(conn, line_id: int) -> list[dict]:
    """一条线的全部账期。账期只由边界读数(move_in/periodic/move_out)切分。"""
    return _periods_from(readings_on_line(conn, line_id))


def _periods_from(rows) -> list[dict]:
    """一条线已按 (日期, id) 升序的读数序列 → 全部账期。"""
    boundary = [r for r in rows if r["kind"] in BOUNDARY_KINDS]
    return [_period(rows, prev, cur) for prev, cur in zip(boundary, boundary[1:])]


def all_periods(conn, meter_type: str = None, household_id: int = None,
                date_from: str = "", date_to: str = "",
                settled: dict = None, line_id: int = None) -> list[dict]:
    """全部账期,带租户、表、线信息。

    每一期已经带上该期的 ``paid`` / ``outstanding`` / ``settled`` —— 口径与台账同一处推导。
    页面只负责筛选与排版,不再自己决定「没配上对时该显什么」。
    """
    sql = ("SELECT l.id AS line_id, l.household_id, l.meter_type, l.label, "
           "h.name AS household_name FROM lines l "
           "JOIN households h ON l.household_id = h.id")
    where, params = [], []
    if meter_type:
        where.append("l.meter_type = ?")
        params.append(meter_type)
    if household_id is not None:
        where.append("l.household_id = ?")
        params.append(household_id)
    if line_id is not None:
        where.append("l.id = ?")
        params.append(line_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    lines = [dict(x) for x in conn.execute(sql + " ORDER BY l.id", params)]
    names = latest_meter_names(conn)
    if settled is None:
        settled = ledger_view(conn)["by_key"]
    seqs = readings_by_line(conn, [x["line_id"] for x in lines])
    rows = []
    for line in lines:
        name = line["label"] or names.get(line["line_id"], "")
        for p in _periods_from(seqs.get(line["line_id"], [])):
            if date_from and p["end"] < date_from:
                continue
            if date_to and p["end"] > date_to:
                continue
            s = settled.get((p["line_id"], p["end"]))
            rows.append({**p, "household_id": line["household_id"],
                         "household_name": line["household_name"],
                         "meter_type": line["meter_type"], "label": line["label"],
                         "display_name": name,
                         "meter_name": names.get(line["line_id"], ""),
                         "paid": s["paid"] if s else 0.0,
                         "outstanding": s["outstanding"] if s else round(p["amount"], 2),
                         "settled": s["settled"] if s else False})
    rows.sort(key=lambda r: (r["end"], r["line_id"]))
    return rows


def period_of(conn, line_id: int, period_end: str):
    """该线以 period_end 收尾的那一期应收记录;没有则 None。"""
    return conn.execute(
        "SELECT * FROM receivables WHERE line_id=? AND period_end=?",
        (line_id, period_end)).fetchone()


def recompute_line(conn, line_id: int) -> None:
    """按当前读数重算该线的全部账期。

    账期是从读数推导出来的,所以任何读数变动(新增、补录到中间、修改、撤回)
    都只是"重算一遍",不需要单独的增删逻辑。已收的款项按账期先后重新冲抵。
    """
    line = get_line(conn, line_id)
    if line is None:
        return
    periods = periods_for_line(conn, line_id)
    keep = [p["end"] for p in periods]
    for p in periods:
        exists = conn.execute(
            "SELECT id FROM receivables WHERE line_id=? AND period_end=?",
            (line_id, p["end"])).fetchone()
        if exists:
            conn.execute(
                "UPDATE receivables SET household_id=?, period_start=?, usage_amount=?, "
                "unit_price=?, amount=? WHERE id=?",
                (line["household_id"], p["start"], p["usage"], p["unit_price"], p["amount"],
                 exists["id"]))
        else:
            conn.execute(
                "INSERT INTO receivables(line_id, household_id, period_start, period_end, "
                "usage_amount, unit_price, amount, created_at) "
                "VALUES (?,?,?,?,?,?,?,date('now'))",
                (line_id, line["household_id"], p["start"], p["end"], p["usage"],
                 p["unit_price"], p["amount"]))
    if keep:
        marks = ",".join("?" * len(keep))
        conn.execute(
            f"DELETE FROM receivables WHERE line_id=? AND period_end NOT IN ({marks})",
            [line_id, *keep])
    else:
        conn.execute("DELETE FROM receivables WHERE line_id=?", (line_id,))


def latest_usage(conn, periods=None) -> list[dict]:
    if periods is None:
        periods = all_periods(conn)
    latest = {}
    for p in periods:
        prev = latest.get(p["line_id"])
        if prev is None or p["end"] > prev["end"]:
            latest[p["line_id"]] = p
    sums = {}
    for p in latest.values():
        row = sums.setdefault(p["household_id"], {
            "household_id": p["household_id"],
            "household_name": p["household_name"], "water": 0, "electricity": 0, "end": ""})
        row[p["meter_type"]] += p["usage"]
        row["end"] = max(row["end"], p["end"])
    return sorted(sums.values(), key=lambda x: x["household_name"])


def usage_chart(conn, periods=None) -> list[dict]:
    rows = latest_usage(conn, periods)
    anomalies = {(a["household_id"], a["meter_type"]): a
                 for a in usage_anomalies(conn, periods)}
    tops = {t: max((x[t] for x in rows), default=0) for t in ("water", "electricity")}
    out = []
    for x in rows:
        item = {"name": x["household_name"], "end": x["end"]}
        for meter_type in ("water", "electricity"):
            item[meter_type] = {
                "usage": x[meter_type],
                "pct": round(x[meter_type] * 100 / tops[meter_type], 1) if tops[meter_type] else 0,
                "anomaly": anomalies.get((x["household_id"], meter_type)),
            }
        out.append(item)
    return sorted(out, key=lambda b: (
        -(b["water"]["usage"] + b["electricity"]["usage"]), b["name"]))


def _is_usage_anomaly(usage: int, history: list[int], meter_type: str) -> bool:
    mean = statistics.fmean(history)
    gap = usage - mean
    if gap < ANOMALY_FLOOR[meter_type] or usage <= mean * ANOMALY_RATIO:
        return False
    sd = statistics.pstdev(history)
    return sd == 0 or gap / sd >= ANOMALY_Z


def usage_anomalies(conn, periods=None) -> list[dict]:
    if periods is None:
        periods = all_periods(conn)
    open_ids = {x["id"] for x in conn.execute(
        "SELECT id FROM lines WHERE move_out_date IS NULL")}
    seq = {}
    for p in periods:
        if p["line_id"] in open_ids:
            seq.setdefault(p["line_id"], []).append(p)
    out = []
    for line_periods in seq.values():
        if len(line_periods) < ANOMALY_MIN_HISTORY + 1:
            continue
        cur, hist = line_periods[-1], [p["usage"] for p in line_periods[:-1]]
        if not _is_usage_anomaly(cur["usage"], hist, cur["meter_type"]):
            continue
        mean = statistics.fmean(hist)
        out.append({
            "household_id": cur["household_id"],
            "household_name": cur["household_name"],
            "meter_type": cur["meter_type"],
            "line_name": cur["display_name"] or "—",
            "end": cur["end"],
            "usage": cur["usage"],
            "mean": round(mean, 1),
            "factor": round(cur["usage"] / mean, 2) if mean else None,
        })
    return sorted(out, key=lambda x: -(x["factor"] or 0))


def vacancy_usage(conn, date_from: str = "", date_to: str = "") -> list[dict]:
    """空档期用量:同一块表上,两任租户之间无人使用的区间。归房东,不收费。"""
    seqs = {}
    for r in conn.execute(
        "SELECT r.*, m.name AS meter_name FROM readings r "
        "JOIN meters m ON m.id = r.meter_id WHERE m.level='sub' "
        "ORDER BY m.meter_type, r.meter_id, r.reading_date, r.id"):
        seqs.setdefault(r["meter_id"], []).append(r)
    rows = []
    for seq in seqs.values():
        for prev, cur in zip(seq, seq[1:]):
            if cur["kind"] != "move_in":
                continue
            if prev["line_id"] == cur["line_id"]:
                continue
            gap = cur["value"] - prev["value"]
            if gap <= 0:
                continue
            if date_from and cur["reading_date"] < date_from:
                continue
            if date_to and cur["reading_date"] > date_to:
                continue
            rows.append({"meter_name": cur["meter_name"], "start": prev["reading_date"],
                         "end": cur["reading_date"], "usage": gap})
    return rows
