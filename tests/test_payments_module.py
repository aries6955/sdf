import pytest

import app.db as db
from app import meters, payments


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "payments.sqlite3")
    db.init_db()
    c = db.connect()
    main_id = meters.create(c, name="总水", meter_type="water", level="main")
    sub_id = meters.create(c, name="分水", meter_type="water", level="sub", base_value=0)
    yield c, main_id, sub_id
    c.close()


def test_record_validates_main_meter_date_and_amount(env):
    c, main_id, sub_id = env
    with pytest.raises(payments.PaymentRejected):
        payments.record(c, meter_id=main_id, payment_date="2025-02-01", amount="")
    with pytest.raises(payments.PaymentRejected):
        payments.record(c, meter_id=main_id, payment_date="2025-13-40", amount="100")
    with pytest.raises(payments.PaymentRejected):
        payments.record(c, meter_id=sub_id, payment_date="2025-02-01", amount="100")

    got = payments.record(
        c,
        meter_id=main_id,
        payment_date="2025-02-01",
        amount="123.456",
        reading_value="5000",
        unit_price="4.2",
    )
    assert got == 123.46


def test_list_page_computes_batched_predecessors_and_latest(env):
    c, main_id, _ = env
    payments.record(
        c,
        meter_id=main_id,
        payment_date="2025-01-05",
        amount="200",
        reading_value="1000",
    )
    payments.record(
        c,
        meter_id=main_id,
        payment_date="2025-02-05",
        amount="300",
        reading_value="1080",
    )
    payments.record(
        c,
        meter_id=main_id,
        payment_date="2025-02-20",
        amount="50",
    )
    rows = payments.list_page(c, meter_id=main_id, limit=10, offset=0)
    assert [r["period_usage"] for r in rows] == [None, 80, None]
    assert rows[1]["prev_reading"] == 1000
    assert payments.latest_readings(c, [main_id]) == {str(main_id): 1080}

    payments.delete(c, rows[0]["id"])
    agg = payments.summary(c, meter_id=main_id)
    assert (agg["n"], agg["s"]) == (2, 500.0)
