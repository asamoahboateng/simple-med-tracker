"""Set Stock: record a stock count; only the difference is saved, and it can be reversed."""

import pytest

import db
import logic
from tests.conftest import TODAY


def _stock(conn, name="Paracetamol"):
    return db.medicine_stock(conn, db.find_medicine(conn, name)["id"])


def count(conn, qty, batch="B001", expiry="2027-01-31", on="2026-06-12", name="Paracetamol",
          **kw):
    return logic.set_stock(conn, on, name, qty, batch, expiry, today=TODAY, entered_by="Ama", **kw)


def _last(conn):
    return max(logic.log_rows(conn), key=lambda r: r["id"])


def test_count_lower_than_recorded_saves_a_removal(conn, add):
    add(qty=100)
    result = count(conn, 92)
    assert (result.previous, result.counted, result.change, result.new_stock) == (100, 92, -8, 92)
    row = _last(conn)
    assert (row["type"], row["quantity"], row["balance_after"], row["entered_by"]) == (
        logic.REMOVED, 8, 92, "Ama")
    assert row["reason"] == "Stock count: counted 92, was 100"
    assert logic.is_stock_count(row)


def test_count_higher_than_recorded_saves_stock_in_but_not_a_delivery(conn, add):
    add(qty=100)
    count(conn, 105, note="Found a box in the store room")
    row = _last(conn)
    assert (row["type"], row["quantity"]) == (logic.STOCK_IN, 5)
    assert row["reason"].endswith("Found a box in the store room")
    assert _stock(conn) == 105
    batch = logic.batch_rows(conn)[0]
    assert batch["deliveries"] == 1                       # the count is not a delivery
    assert len(logic.batch_deliveries(conn, batch["id"])) == 1
    assert logic.monthly_report(conn, 2026, 6, today=TODAY).deliveries == 1


def test_matching_count_saves_nothing(conn, add):
    add(qty=100)
    result = count(conn, 100)
    assert result.change == 0 and len(logic.log_rows(conn)) == 1


def test_count_only_touches_the_chosen_batch(conn, add):
    add(qty=100, batch="A")
    add(qty=50, batch="B", expiry="2027-06-30")
    count(conn, 0, batch="a")
    remaining = {b["batch_no"]: b["remaining"] for b in logic.batch_rows(conn)}
    assert remaining == {"A": 0, "B": 50}


def test_count_of_new_medicine_and_batch(conn):
    with pytest.raises(logic.ValidationError, match="Unit"):
        count(conn, 30, name="Amoxicillin")
    result = count(conn, 30, name="Amoxicillin", unit="capsules", reorder_level=5)
    assert result.created_medicine and result.created_batch
    assert _stock(conn, "Amoxicillin") == 30


def test_count_checks(conn, add):
    add(qty=10)
    with pytest.raises(logic.ValidationError, match="0 or more"):
        count(conn, -1)
    with pytest.raises(logic.ValidationError, match="future"):
        count(conn, 5, on="2026-06-16")
    assert _stock(conn) == 10


def test_count_can_be_reversed_with_an_audit_record(conn, add):
    add(qty=100)
    count(conn, 90)
    logic.delete_entry(conn, _last(conn)["id"], changed_by="Kofi", reason="Miscounted")
    assert _stock(conn) == 100
    [audit] = logic.audit_rows(conn)
    assert (audit["action"], audit["changed_by"], audit["old_quantity"]) == (
        logic.AUDIT_DELETED, "Kofi", 10)
    count(conn, 95)
    logic.undo_last_entry(conn)
    assert _stock(conn) == 100


def test_stock_at_hand_shows_in_audit_log_and_can_be_reversed(conn, add, give):
    add(qty=100)
    give(qty=30, batch="B001")
    count(conn, 60)
    [row] = [r for r in logic.audit_rows(conn) if r["can_reverse"]]
    assert (row["action"], row["change"], row["changed_by"]) == (logic.AUDIT_STOCK_SET, "−10", "Ama")

    logic.reverse_stock_count(conn, row["tx_id"], changed_by="Kofi")
    assert _stock(conn) == 70
    [audit] = logic.audit_rows(conn)
    assert (audit["action"], audit["changed_by"], audit["can_reverse"]) == (
        logic.AUDIT_REVERSED, "Kofi", False)
    assert "counted 60, was 70" in audit["reason"]
    with pytest.raises(logic.ValidationError, match="no longer exists"):
        logic.reverse_stock_count(conn, row["tx_id"])


def test_only_stock_at_hand_entries_can_be_reversed(conn, add):
    add(qty=100)
    with pytest.raises(logic.ValidationError, match="Only a Set Stock"):
        logic.reverse_stock_count(conn, logic.log_rows(conn)[0]["id"])


def test_a_reversal_can_be_undone_from_the_audit_log(conn, add):
    add(qty=100)
    count(conn, 90)
    [row] = [r for r in logic.audit_rows(conn) if r["can_reverse"]]
    assert not logic.can_restore_audit(row)          # a live count is reversed, not "undone"
    logic.reverse_stock_count(conn, row["tx_id"], changed_by="Kofi")
    [reversed_row] = logic.audit_rows(conn)
    assert logic.can_restore_audit(reversed_row)
    logic.restore_audit(conn, reversed_row["id"], changed_by="Kofi")
    assert _stock(conn) == 90
