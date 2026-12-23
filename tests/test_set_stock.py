"""Set Stock: record a stock count; only the difference is saved, and it can be reversed."""

import pytest
from PySide6.QtCore import QDate

import db
import logic
from tests.conftest import TODAY


def _stock(conn, name="Paracetamol"):
    return db.medicine_stock(conn, db.find_medicine(conn, name)["id"])


def count(conn, qty, batch="B001", on="2026-06-12", name="Paracetamol", **kw):
    return logic.set_stock(conn, on, name, qty, batch, today=TODAY, entered_by="Ama", **kw)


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


def test_count_never_creates_a_medicine_or_batch(conn, add):
    add(qty=100)
    with pytest.raises(logic.ValidationError, match="no batch 'NEW1'"):
        count(conn, 30, batch="NEW1")
    with pytest.raises(logic.ValidationError, match="not in the medicine list"):
        count(conn, 30, name="Amoxicillin")
    assert [b["batch_no"] for b in logic.batch_rows(conn)] == ["B001"]
    assert db.find_medicine(conn, "Amoxicillin") is None


def test_countable_batches_include_empty_and_expired_ones(conn, add):
    add(qty=10, batch="EMPTY", expiry="2026-12-31")
    add(qty=20, batch="LATE", expiry="2028-01-31")
    add(qty=30, batch="EXPIRED", expiry="2026-06-05")
    add(qty=5, batch="OTHER", name="Ibuprofen")
    count(conn, 0, batch="EMPTY")
    assert [(b.batch_no, b.remaining) for b in logic.countable_batches(conn, "paracetamol")] == [
        ("EXPIRED", 30), ("LATE", 20), ("EMPTY", 0)]
    assert logic.countable_batches(conn, "Unknown") == []


def test_count_can_correct_the_expiry_date(conn, add):
    add(qty=100)
    result = count(conn, 90, expiry_date="2028-05-31", note="Shelf check")
    assert (result.previous_expiry.isoformat(), result.expiry.isoformat()) == (
        "2027-01-31", "2028-05-31")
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


def test_dialog_lists_up_to_four_batches_as_radio_buttons(conn, add, dialog):
    for n in range(4):
        add(qty=10 + n, batch=f"B{n}")
    window = dialog()
    buttons = window.radio_group.buttons()
    assert len(buttons) == 4 and "B0" in buttons[0].text() and "10 tablets" in buttons[0].text()
    assert not window.batch_radios.isHidden() and window.batch_combo.isHidden()

    window.save()                                     # nothing chosen yet
    assert window.shown == ["Choose the batch that was counted."]
    assert not window.expiry_edit.isEnabled()
    buttons[2].click()
    assert window.record_value.text() == "12" and window.qty_spin.value() == 12
    assert window.expiry_edit.isEnabled()
    window.qty_spin.setValue(7)
    window.save()
    assert {b["batch_no"]: b["remaining"] for b in logic.batch_rows(conn)} == {
        "B0": 10, "B1": 11, "B2": 7, "B3": 13}


def test_dialog_lists_five_batches_in_a_dropdown(conn, add, dialog):
    for n in range(5):
        add(qty=10 + n, batch=f"B{n}")
    window = dialog()
    assert window.batch_combo.count() == 5 and window.batch_combo.currentIndex() == -1
    assert window.batch_radios.isHidden() and not window.batch_combo.isHidden()
    window.batch_combo.setCurrentIndex(4)
    window.qty_spin.setValue(20)
    window.expiry_edit.setDate(QDate(2029, 3, 31))
    window.save()
    assert db.batch_stock(conn, window.batches[4].batch_id) == 20
    assert {b["batch_no"]: b["expiry"] for b in logic.batch_rows(conn)} == {
        "B0": "2027-01-31", "B1": "2027-01-31", "B2": "2027-01-31", "B3": "2027-01-31",
        "B4": "2029-03-31"}


def test_dialog_batches_follow_the_medicine(conn, add, dialog):
    for n in range(5):
        add(batch=f"B{n}")
    add(qty=8, batch="IBU", name="Ibuprofen")
    logic.create_medicine(conn, "Aspirin", "tablets")
    window = dialog()
    window.medicine_combo.setEditText("Ibuprofen")
    assert window.batch_box.isHidden()                # one batch: not shown, already in use
    assert window.record_value.text() == "8" and window.qty_spin.value() == 8
    for name, message in (("Aspirin", "no batches yet"), ("Nothing", "Unknown medicine")):
        window.medicine_combo.setEditText(name)
        assert window.radio_group.buttons() == [] and window._selected_batch() is None
        assert message in window.message.text() and window.record_value.text() == "-"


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
