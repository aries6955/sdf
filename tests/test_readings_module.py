"""读数录入模块的 interface 测试:直接跨 module 的 seam,不经 HTTP,不查库表。

四个拒绝(三相缺相 / 读数倒退 / 日期撞位 / 已收款锁定)与三个放行(常规抄表 / 补录到中间 / 三相读数)。
"""

import pytest

import app.db as db
from app import readings
from app.billing import all_periods


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "reading.sqlite3")
    db.init_db()
    c = db.connect()
    c.execute("INSERT INTO households(name) VALUES ('甲')")
    hh = c.execute("SELECT id FROM households").fetchone()["id"]
    c.execute("INSERT INTO meters(name,meter_type,level,phase,base_value) "
              "VALUES ('单相','water','sub','single',100)")
    c.execute("INSERT INTO meters(name,meter_type,level,phase,base_value) "
              "VALUES ('三相','electricity','sub','three',0)")
    single = c.execute("SELECT id FROM meters WHERE name='单相'").fetchone()["id"]
    three = c.execute("SELECT id FROM meters WHERE name='三相'").fetchone()["id"]
    line_s = c.execute("INSERT INTO lines(household_id,meter_type,move_in_date,move_in_value) "
                       "VALUES (?,?,?,?)", (hh, "water", "2025-01-01", 100)).lastrowid
    line_t = c.execute("INSERT INTO lines(household_id,meter_type,move_in_date,move_in_value) "
                       "VALUES (?,?,?,?)", (hh, "electricity", "2025-01-01", 0)).lastrowid
    c.execute("UPDATE meters SET line_id=? WHERE id=?", (line_s, single))
    c.execute("UPDATE meters SET line_id=? WHERE id=?", (line_t, three))
    for lid, mid, parts in ((line_s, single, (100, None, None, None)),
                            (line_t, three, (0, 0, 0, 0))):
        readings.insert(c, kind="move_in", line_id=lid, meter_id=mid,
                        reading_date="2025-01-01", parts=parts, price=10.0)
    c.commit()
    yield c, {"hh": hh, "single": single, "three": three, "line_s": line_s, "line_t": line_t}
    c.close()


def test_three_phase_missing_a_part_is_rejected(conn):
    with pytest.raises(readings.ReadingRejected):
        readings.parts_of({"value_1": "10", "value_2": "20"}, {"phase": "three"})


def test_reading_below_previous_is_rejected(conn):
    c, ids = conn
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-02-01", parts=(130, None, None, None))
    with pytest.raises(readings.ReadingRejected) as err:
        readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                        reading_date="2025-03-01", parts=(120, None, None, None))
    assert "小于前一条读数" in str(err.value)


def test_reading_date_collision_is_rejected(conn):
    c, ids = conn
    with pytest.raises(readings.ReadingRejected) as err:
        readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                        reading_date="2025-01-01", parts=(110, None, None, None))
    assert "需晚于前一条读数" in str(err.value)


def test_locked_period_rejects_backfill(conn):
    c, ids = conn
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-03-01", parts=(160, None, None, None))
    c.execute("INSERT INTO receipts(household_id,entry_date,amount,kind) VALUES (?,?,?,?)",
              (ids["hh"], "2025-03-05", 600.0, "receipt"))
    with pytest.raises(readings.ReadingRejected) as err:
        readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                        reading_date="2025-02-01", parts=(130, None, None, None))
    assert "已收款" in str(err.value)


def test_plain_reading_records_a_period(conn):
    c, ids = conn
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-02-01", parts=(130, None, None, None))
    periods = all_periods(c)
    assert [(p["start"], p["end"], p["usage"], p["amount"]) for p in periods] == [
        ("2025-01-01", "2025-02-01", 30, 300.0)]


def test_backfill_into_middle_is_accepted(conn):
    c, ids = conn
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-03-01", parts=(160, None, None, None))
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-02-01", parts=(130, None, None, None))
    usages = [p["usage"] for p in all_periods(c)]
    assert usages == [30, 30]


def test_three_phase_parts_are_summed(conn):
    c, ids = conn
    meter = c.execute("SELECT * FROM meters WHERE name='三相'").fetchone()
    parts = readings.parts_of({"value_1": "10", "value_2": "20", "value_3": "40"}, meter)
    assert parts == (70, 10, 20, 40)
    readings.insert(c, kind="periodic", line_id=ids["line_t"], meter_id=ids["three"],
                    reading_date="2025-02-01", parts=parts)
    row = c.execute("SELECT value, r1, r2, r3 FROM readings WHERE kind='periodic'").fetchone()
    assert (row["value"], row["r1"], row["r2"], row["r3"]) == (70, 10, 20, 40)
    assert all_periods(c, meter_type="electricity")[0]["usage"] == 70


# ---------- 返回值即账期(卡 2) ----------

def test_periodic_insert_returns_its_period(conn):
    """抄表当场得到账期,调用方不必回头再查应收表(ADR-0015)。"""
    c, ids = conn
    got = readings.insert(c, kind="periodic", line_id=ids["line_s"],
                          meter_id=ids["single"], reading_date="2025-02-01",
                          parts=(130, None, None, None))
    assert got["period"]["period_end"] == "2025-02-01"
    assert got["period"]["usage_amount"] == 30
    assert got["period"]["amount"] == 300.0


def test_only_boundary_kinds_return_a_period(conn):
    """换表内部读数不划账期,所以不返回账期。"""
    c, ids = conn
    got = readings.insert(c, kind="switch_out", line_id=ids["line_s"],
                          meter_id=ids["single"], reading_date="2025-05-01",
                          parts=(200, None, None, None))
    assert got["period"] is None


# ---------- 读数查询(卡 1) ----------

def test_last_of_meter_is_per_meter_not_per_line(conn):
    """换表后按表取上一条,不能拿到另一块表上的读数。"""
    from app.reading_index import last_of_line, last_of_meter

    c, ids = conn
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-02-01", parts=(130, None, None, None))
    readings.insert(c, kind="periodic", line_id=ids["line_s"], meter_id=ids["single"],
                    reading_date="2025-03-01", parts=(160, None, None, None))
    assert last_of_line(c, ids["line_s"])["value"] == 160
    assert last_of_meter(c, ids["single"])["value"] == 160
    # up_to 含当天,排除自己是靠 exclude_id
    assert last_of_meter(c, ids["single"], up_to="2025-02-01")["value"] == 130
    assert last_of_meter(c, ids["single"], up_to="2025-01-15")["value"] == 100


def test_open_line_snapshots_fallback_and_order(conn):
    from app.reading_index import open_line_snapshots

    c, ids = conn
    c.execute("UPDATE meters SET base_r1=10, base_r2=20, base_r3=30 WHERE id=?", (ids["three"],))
    c.execute("UPDATE readings SET r1=NULL, r2=NULL, r3=NULL WHERE line_id=?", (ids["line_t"],))
    readings.insert(
        c,
        kind="periodic",
        line_id=ids["line_s"],
        meter_id=ids["single"],
        reading_date="2025-02-01",
        parts=(130, None, None, None),
    )
    lines, by_hh = open_line_snapshots(c)
    assert [ln["id"] for ln in lines] == [ids["line_t"], ids["line_s"]]
    three_snap = lines[0]
    assert three_snap["last_parts"] == (10, 20, 30)
    assert three_snap["last_parts_source"] == "装表读数"
    assert len(by_hh[ids["hh"]]) == 2


def test_history_page_excludes_switch_base_and_attaches_prev(conn):
    from app.reading_index import history_count, history_page

    c, ids = conn
    readings.insert(
        c,
        kind="switch_base",
        line_id=ids["line_s"],
        meter_id=ids["single"],
        reading_date="2025-01-15",
        parts=(100, None, None, None),
    )
    readings.insert(
        c,
        kind="periodic",
        line_id=ids["line_s"],
        meter_id=ids["single"],
        reading_date="2025-02-01",
        parts=(135, None, None, None),
    )
    assert history_count(c, line_id=ids["line_s"]) == 2
    page = history_page(c, line_id=ids["line_s"], limit=10, offset=0)
    assert [r["value"] for r in page] == [135, 100]
    assert page[0]["prev_value"] == 100
