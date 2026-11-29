import pytest

import app.db as db
from app import meters, readings, tenancy


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "meters.sqlite3")
    db.init_db()
    c = db.connect()
    yield c
    c.close()


def test_create_main_allows_blank_base_and_sub_requires_non_negative(conn):
    main_id = meters.create(conn, name="总电", meter_type="electricity", level="main")
    row = conn.execute("SELECT * FROM meters WHERE id=?", (main_id,)).fetchone()
    assert row["base_value"] is None

    with pytest.raises(meters.MeterRejected):
        meters.create(conn, name="空基数分表", meter_type="water", level="sub")

    with pytest.raises(meters.MeterRejected):
        meters.create(
            conn,
            name="负基数三相",
            meter_type="electricity",
            level="sub",
            phase="three",
            base_parts=(10, -1, 0),
        )


def test_create_and_update_validate_parent_and_history_lock(conn):
    main_id = meters.create(conn, name="总水", meter_type="water", level="main")
    sub_id = meters.create(
        conn,
        name="101水",
        meter_type="water",
        level="sub",
        main_meter_id=main_id,
        base_value=10,
    )
    with pytest.raises(meters.MeterRejected):
        meters.create(
            conn,
            name="错父表",
            meter_type="water",
            level="sub",
            main_meter_id=sub_id,
            base_value=0,
        )
    with pytest.raises(meters.MeterRejected):
        meters.update(conn, sub_id, name="自指", level="sub", main_meter_id=sub_id, base_value=10)

    hh = conn.execute("INSERT INTO households(name) VALUES ('甲')").lastrowid
    meter_row = tenancy.meter(conn, sub_id)
    tenancy.move_in(
        conn,
        household_id=hh,
        start_date="2025-01-01",
        seats=[(meter_row, (10, None, None, None), 5.0, "")],
    )
    with pytest.raises(meters.MeterRejected):
        meters.update(
            conn,
            sub_id,
            name="改类型",
            meter_type="electricity",
            level="sub",
            phase="single",
            base_value=10,
        )
    meters.update(
        conn,
        sub_id,
        name="101水新名",
        meter_type="water",
        level="sub",
        phase="single",
        base_value=12,
    )
    assert tenancy.meter(conn, sub_id)["name"] == "101水新名"


def test_delete_rejects_used_meter_and_allows_blank(conn):
    main_id = meters.create(conn, name="总水", meter_type="water", level="main")
    blank_id = meters.create(conn, name="空白分表", meter_type="water", level="sub", base_value=0)
    meters.delete(conn, blank_id)
    assert tenancy.meter(conn, blank_id) is None

    sub_id = meters.create(
        conn,
        name="挂载分表",
        meter_type="water",
        level="sub",
        main_meter_id=main_id,
        base_value=0,
    )
    with pytest.raises(meters.MeterRejected) as err:
        meters.delete(conn, main_id)
    assert "下面还挂着分表" in str(err.value)

    hh = conn.execute("INSERT INTO households(name) VALUES ('甲')").lastrowid
    tenancy.move_in(
        conn,
        household_id=hh,
        start_date="2025-01-01",
        seats=[(tenancy.meter(conn, sub_id), (0, None, None, None), 5.0, "")],
    )
    readings.insert(
        conn,
        kind="periodic",
        line_id=tenancy.meter(conn, sub_id)["line_id"],
        meter_id=sub_id,
        reading_date="2025-02-01",
        parts=(15, None, None, None),
    )
    assert meters.in_use_reason(conn, sub_id) == "已有读数"
    with pytest.raises(meters.MeterRejected):
        meters.delete(conn, sub_id)


def test_brief_list_excludes_summary_sub_meters_and_reports_last_source(conn):
    summary_id = meters.create(conn, name="汇总表", meter_type="water", level="sub", base_value=0)
    child_id = meters.create(
        conn,
        name="子分表",
        meter_type="water",
        level="sub",
        base_value=25,
    )
    conn.execute("UPDATE meters SET main_meter_id=? WHERE id=?", (summary_id, child_id))

    brief = {m["name"]: m for m in meters.brief_list(conn)}
    assert "汇总表" not in brief
    assert brief["子分表"]["last_value"] == 25
    assert brief["子分表"]["last_source"] == "表基数"
    assert meters.assign_error(conn, tenancy.meter(conn, summary_id)) is not None
