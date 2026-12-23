"""Set Stock: record a stock count; only the difference is saved, and it can be reversed."""

import pytest
from PySide6.QtCore import QDate

import db
import logic
from tests.conftest import TODAY


def _stock(conn, name="Paracetamol"):
    return db.medicine_stock(conn, db.find_medicine(conn, name)["id"])


def count(conn, qty, on="2026-06-12", name="Paracetamol", **kw):
    return logic.set_stock(conn, on, name, qty, today=TODAY, entered_by="Ama", **kw)


def _last(conn):
    return max(logic.log_rows(conn), key=lambda r: r["id"])


def test_count_lower_than_recorded_saves_a_removal(conn, add):
    add(qty=100)
    result = count(conn, 92)
    assert (result.previous, result.counted, result.change) == (100, 92, -8)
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


def _remaining(conn):
    return {b["batch_no"]: b["remaining"] for b in logic.batch_rows(conn)}


def test_the_difference_goes_to_the_first_batch_created(conn, add):
    add(qty=100, batch="FIRST", expiry="2028-01-31")
    add(qty=150, batch="SECOND", expiry="2027-01-31")      # expires sooner, created later
    result = count(conn, 240)
    assert (result.previous, result.change, result.batch_changes) == (250, -10, [("FIRST", -10)])
    assert _remaining(conn) == {"FIRST": 90, "SECOND": 150}
    count(conn, 300)
    assert _remaining(conn) == {"FIRST": 150, "SECOND": 150}


def test_first_created_goes_by_creation_time_not_id(conn, add):
    add(qty=10, batch="SYNCED-LATER")
    add(qty=10, batch="OLDER")
    conn.execute("UPDATE batches SET created_at = '2020-01-01 08:00:00' WHERE batch_no = 'OLDER'")
    assert count(conn, 25).batch_changes == [("OLDER", 5)]


def test_a_large_reduction_continues_with_the_next_batches(conn, add):
    for batch in ("A", "B", "C"):
        add(qty=100, batch=batch)
    result = count(conn, 130)
    assert result.batch_changes == [("A", -100), ("B", -70)]
    assert _remaining(conn) == {"A": 0, "B": 30, "C": 100}
    rows = sorted(logic.log_rows(conn), key=lambda r: r["id"])[-2:]
    assert [r["balance_after"] for r in rows] == [200, 130]

    # Undoing either row reverses the whole count, and undoing that puts it all back.
    [first, _] = [r for r in logic.audit_rows(conn) if r["can_reverse"]]
    assert logic.reverse_stock_count(conn, first["tx_id"], changed_by="Kofi") == 300
    assert _remaining(conn) == {"A": 100, "B": 100, "C": 100}
    reversed_rows = logic.audit_rows(conn)
    assert [r["action"] for r in reversed_rows] == [logic.AUDIT_REVERSED] * 2
    assert logic.restore_audit(conn, reversed_rows[0]["id"], changed_by="Kofi") == 2
    assert _remaining(conn) == {"A": 0, "B": 30, "C": 100}


def test_count_never_creates_a_medicine_or_batch(conn, add):
    with pytest.raises(logic.ValidationError, match="not in the medicine list"):
        count(conn, 30, name="Amoxicillin")
    assert db.find_medicine(conn, "Amoxicillin") is None
    logic.create_medicine(conn, "Aspirin", "tablets")
    with pytest.raises(logic.ValidationError, match="no batches yet"):
        count(conn, 30, name="Aspirin")
    assert logic.batch_rows(conn) == []


def test_expiry_date_changes_on_all_batches(conn, add):
    add(qty=10, batch="A", expiry="2027-01-31")
    add(qty=10, batch="B", expiry="2028-01-31")
    add(qty=10, batch="OTHER", expiry="2027-06-30", name="Ibuprofen")
    count(conn, 25)                                   # no date given: all left as they are
    assert {b["expiry"] for b in logic.medicine_batches(
        conn, db.find_medicine(conn, "Paracetamol")["id"])} == {"2027-01-31", "2028-01-31"}
    assert count(conn, 25, expiry_date="2029-05-31").expiry_changed
    assert {b["batch_no"]: b["expiry"] for b in logic.batch_rows(conn)} == {
        "A": "2029-05-31", "B": "2029-05-31", "OTHER": "2027-06-30"}


def test_count_can_correct_the_expiry_date(conn, add):
    add(qty=100)
    result = count(conn, 90, expiry_date="2028-05-31", note="Shelf check")
    assert result.expiry_changed and result.previous_expiries == [logic.to_date("2027-01-31")]
    assert logic.batch_rows(conn)[0]["expiry"] == "2028-05-31"
    assert _last(conn)["reason"] == ("Stock count: counted 90, was 100 - expiry changed from "
                                     "2027-01-31 to 2028-05-31 - Shelf check")

    count(conn, 90, expiry_date=logic.NO_EXPIRY)      # only the expiry: no log entry
    assert len(logic.log_rows(conn)) == 2 and _stock(conn) == 90
    assert not logic.has_expiry(logic.batch_rows(conn)[0]["expiry"])
    count(conn, 80)                                   # not given: left as it is
    assert not logic.has_expiry(logic.batch_rows(conn)[0]["expiry"])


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
    assert logic.can_restore_audit(row)              # Undo this change reverses it
    logic.reverse_stock_count(conn, row["tx_id"], changed_by="Kofi")
    [reversed_row] = logic.audit_rows(conn)
    assert logic.can_restore_audit(reversed_row)
    logic.restore_audit(conn, reversed_row["id"], changed_by="Kofi")
    assert _stock(conn) == 90


# --- the dialog -------------------------------------------------------------

@pytest.fixture
def dialog(conn, isolated_settings, monkeypatch):
    from ui import set_stock

    shown = []
    monkeypatch.setattr(set_stock, "show_error", lambda _p, text, **kw: shown.append(text))
    monkeypatch.setattr(set_stock, "show_info", lambda _p, text, **kw: shown.append(text))
    monkeypatch.setattr(set_stock, "ask_yes_no", lambda *a, **kw: True)

    def _open(medicine="Paracetamol"):
        window = set_stock.SetStockDialog(conn, entered_by="Ama")
        window.medicine_combo.setEditText(medicine)
        window.shown = shown
        return window
    return _open


def test_dialog_counts_all_batches_together(conn, add, dialog):
    add(qty=100, batch="A")
    add(qty=150, batch="B")
    window = dialog()
    assert window.record_value.text() == "250" and window.qty_spin.value() == 250
    assert "2 batches" in window.message.text() and window.change_expiry.isHidden()
    window.qty_spin.setValue(240)
    window.expiry_edit.setDate(QDate(2029, 3, 31))
    window.save()
    assert "Batch A: -10" in window.shown[-1] and "all 2 batches: 2029-03-31" in window.shown[-1]
    assert _remaining(conn) == {"A": 90, "B": 150}
    assert {b["expiry"] for b in logic.batch_rows(conn)} == {"2029-03-31"}


def test_dialog_keeps_different_expiry_dates_unless_asked(conn, add, dialog):
    add(qty=100, batch="A", expiry="2028-01-31")
    add(qty=150, batch="B", expiry="2027-01-31")
    window = dialog()
    assert not window.change_expiry.isHidden() and not window.expiry_edit.isEnabled()
    window.qty_spin.setValue(255)
    window.save()
    assert {b["batch_no"]: b["expiry"] for b in logic.batch_rows(conn)} == {
        "A": "2028-01-31", "B": "2027-01-31"}

    window = dialog()
    window.change_expiry.setChecked(True)
    assert window.expiry_edit.isEnabled()
    window.save()                                     # the soonest date is suggested
    assert {b["expiry"] for b in logic.batch_rows(conn)} == {"2027-01-31"}
    assert _remaining(conn) == {"A": 105, "B": 150}


def test_dialog_follows_the_medicine(conn, add, dialog):
    add(batch="A", expiry="2028-01-31")
    add(batch="B", expiry="2027-01-31")
    add(qty=8, batch="IBU", name="Ibuprofen")
    logic.create_medicine(conn, "Aspirin", "tablets")
    window = dialog()
    window.change_expiry.setChecked(True)
    window.medicine_combo.setEditText("Ibuprofen")
    assert window.message.isHidden() and window.change_expiry.isHidden()
    assert window.record_value.text() == "8" and window.expiry_edit.isEnabled()
    for name, message in (("Aspirin", "no batches yet"), ("Nothing", "Unknown medicine")):
        window.medicine_combo.setEditText(name)
        assert message in window.message.text() and window.record_value.text() == "-"
        assert not window.qty_spin.isEnabled() and not window.expiry_edit.isEnabled()


def test_dialog_changes_only_the_expiry_of_a_single_batch(conn, add, dialog):
    add(qty=100)
    window = dialog()
    assert window.expiry_edit.value().isoformat() == "2027-01-31"
    window.expiry_edit.setDate(QDate(2028, 5, 31))
    window.save()
    assert "Expiry date: 2028-05-31" in window.shown[-1] and "B001" not in window.shown[-1]
    [batch] = logic.batch_rows(conn)
    assert (batch["expiry"], batch["remaining"]) == ("2028-05-31", 100)
    assert len(logic.log_rows(conn)) == 1


def test_dialog_no_expiry_date(conn, add, dialog):
    add(qty=100, expiry=None)
    window = dialog()
    assert window.no_expiry.isChecked() and not window.expiry_edit.isEnabled()
    window.save()
    assert "Nothing was changed" in window.shown[-1]
    window = dialog()
    window.no_expiry.setChecked(False)                # now a date is needed
    window.save()
    assert "Expiry date is required" in window.shown[-1]
