"""Undoing a change from the Audit Log: deleted entries come back, corrections are reversed."""

import sqlite3

import pytest

import db
import logic


def _rows(conn):
    return sorted(logic.log_rows(conn), key=lambda r: r["id"])


def _stock(conn, name="Paracetamol"):
    return db.medicine_stock(conn, db.find_medicine(conn, name)["id"])


def _latest_audit(conn, action):
    return next(a for a in logic.audit_rows(conn) if a["action"] == action)


def test_deleted_dispensing_comes_back_in_place(conn, add, give):
    add(qty=100)
    give(qty=10, patient="P1")
    give(qty=20, patient="P2")
    before = _rows(conn)
    logic.delete_entry(conn, before[1]["id"], changed_by="Kofi")
    assert _stock(conn) == 80

    audit = _latest_audit(conn, logic.AUDIT_DELETED)
    assert logic.restore_audit(conn, audit["id"], changed_by="Ama") == 1
    after = _rows(conn)
    assert [(r["id"], r["quantity"], r["balance_after"], r["patient_id"], r["entry_group"])
            for r in after] == [(r["id"], r["quantity"], r["balance_after"], r["patient_id"],
                                 r["entry_group"]) for r in before]
    assert _stock(conn) == 70

    audits = logic.audit_rows(conn)
    assert audits[0]["action"] == logic.AUDIT_RESTORED
    assert audits[0]["changed_by"] == "Ama" and audits[0]["change"] == "removed → 10"
    original = next(a for a in audits if a["id"] == audit["id"])
    assert original["restored_by"] == "Ama" and original["restored"].startswith("Undone ")
    assert not logic.can_restore_audit(original) and not logic.can_restore_audit(audits[0])


def test_cannot_restore_twice(conn, add, give):
    add(qty=100)
    give(qty=10)
    logic.delete_entry(conn, _rows(conn)[1]["id"])
    audit = _latest_audit(conn, logic.AUDIT_DELETED)
    logic.restore_audit(conn, audit["id"])
    with pytest.raises(logic.ValidationError, match="already undone"):
        logic.restore_audit(conn, audit["id"])
    restored = _latest_audit(conn, logic.AUDIT_RESTORED)
    with pytest.raises(logic.ValidationError, match="can't be undone"):
        logic.restore_audit(conn, restored["id"])


def test_deleted_stock_in_recreates_its_batch(conn, add):
    add(qty=10, batch="A")
    add(qty=5, batch="NEW", expiry="2028-02-29")
    logic.delete_entry(conn, _rows(conn)[1]["id"])
    assert [b["batch_no"] for b in logic.batch_rows(conn)] == ["A"]
    logic.restore_audit(conn, _latest_audit(conn, logic.AUDIT_DELETED)["id"])
    batch = next(b for b in logic.batch_rows(conn) if b["batch_no"] == "NEW")
    assert (batch["expiry"], batch["remaining"]) == ("2028-02-29", 5)


def test_removal_reason_comes_back(conn, add):
    add(qty=10)
    logic.remove_stock(conn, "2026-06-10", "Paracetamol", 3, "Damaged", today=logic.date(2026, 6, 15))
    logic.delete_entry(conn, _rows(conn)[1]["id"])
    logic.restore_audit(conn, _latest_audit(conn, logic.AUDIT_DELETED)["id"])
    assert _rows(conn)[1]["reason"] == "Damaged"


def test_restore_refused_when_stock_was_used_since(conn, add, give):
    add(qty=10)
    give(qty=10, patient="P1")
    logic.delete_entry(conn, _rows(conn)[1]["id"])
    give(qty=10, patient="P2")                       # the stock went to someone else
    audit = _latest_audit(conn, logic.AUDIT_DELETED)
    with pytest.raises(logic.InsufficientStockError, match="doesn't have enough stock"):
        logic.restore_audit(conn, audit["id"])
    assert len(_rows(conn)) == 2 and _stock(conn) == 0
    assert not db.get_audit(conn, audit["id"])["restored_at"]


def test_undone_split_entry_comes_back_whole(conn, add, give):
    add(qty=10, batch="A", expiry="2026-09-30")
    add(qty=10, batch="B", expiry="2027-09-30")
    give(qty=15)
    logic.undo_last_entry(conn, changed_by="Ama")
    assert _stock(conn) == 20
    audit = _latest_audit(conn, logic.AUDIT_UNDONE)
    assert logic.restore_audit(conn, audit["id"]) == 2
    assert _stock(conn) == 5
    assert all(a["restored_at"] for a in logic.audit_rows(conn) if a["action"] == logic.AUDIT_UNDONE)


def test_edit_is_reversed(conn, add, give):
    add(qty=100)
    give(qty=10)
    tx = _rows(conn)[1]
    logic.edit_quantity(conn, tx["id"], 15, changed_by="Kofi")
    audit = _latest_audit(conn, logic.AUDIT_EDITED)
    logic.restore_audit(conn, audit["id"], changed_by="Ama")
    assert _rows(conn)[1]["quantity"] == 10 and _stock(conn) == 90
    restored = _latest_audit(conn, logic.AUDIT_RESTORED)
    assert restored["change"] == "15 → 10"


def test_edit_not_reversed_when_changed_again(conn, add, give):
    add(qty=100)
    give(qty=10)
    tx = _rows(conn)[1]
    logic.edit_quantity(conn, tx["id"], 15)
    first = _latest_audit(conn, logic.AUDIT_EDITED)
    logic.edit_quantity(conn, tx["id"], 12)
    with pytest.raises(logic.ValidationError, match="changed again since"):
        logic.restore_audit(conn, first["id"])


def test_restore_into_deleted_medicine_is_refused(conn, add, give):
    add(qty=100)
    give(qty=10)
    logic.delete_entry(conn, _rows(conn)[1]["id"])
    logic.delete_medicine(conn, db.find_medicine(conn, "Paracetamol")["id"])
    with pytest.raises(logic.ValidationError, match="was deleted. Restore it"):
        logic.restore_audit(conn, _latest_audit(conn, logic.AUDIT_DELETED)["id"])


def test_old_audit_row_asks_for_expiry_when_batch_is_gone(tmp_path):
    """An entry deleted before version 9: the audit row has no expiry, ids or entry group."""
    path = tmp_path / "v8.db"
    conn = db.connect(path)
    logic.add_stock(conn, "2026-06-01", "Paracetamol", 10, "OLD", "2027-05-31",
                    unit="tablets", today=logic.date(2026, 6, 15))
    tx_id = _rows(conn)[0]["id"]
    logic.delete_entry(conn, tx_id, changed_by="Kofi")
    conn.execute("UPDATE audit_log SET medicine_id = NULL, batch_id = NULL, expiry = '', "
                  "entry_group = ''")
    audit_id = logic.audit_rows(conn)[0]["id"]
    with pytest.raises(logic.ExpiryNeededError):
        logic.restore_audit(conn, audit_id)
    logic.restore_audit(conn, audit_id, expiry="2027-05-31")
    [row] = _rows(conn)
    assert (row["id"], row["batch_no"], row["expiry"], row["quantity"]) == (
        tx_id, "OLD", "2027-05-31", 10)
    conn.close()


def test_version_8_audit_log_is_upgraded(tmp_path):
    path = tmp_path / "v8.db"
    old = sqlite3.connect(path)
    v8 = db.AUDIT_TABLE.replace(", 'RESTORED'", "").split("-- What it takes")[0]
    v8 = v8.rstrip().rstrip(",") + "\n);"
    old.executescript(v8)
    old.execute("INSERT INTO audit_log (changed_at, changed_by, action, tx_id, tx_date, tx_type, "
                "medicine, unit, batch_no, old_quantity, entered_at) VALUES "
                "('2026-06-01 10:00:00', 'Kofi', 'DELETED', 7, '2026-06-01', 'STOCK_IN', "
                "'Paracetamol', 'tablets', 'B1', 10, '2026-06-01 09:00:00')")
    old.commit()
    old.close()
    conn = db.connect(path)
    [row] = logic.audit_rows(conn)
    assert (row["id"], row["tx_id"], row["restored_at"], row["expiry"]) == (1, 7, "", "")
    assert logic.can_restore_audit(row)
    conn.close()


# --- the Audit Log page ---------------------------------------------------------------

def test_audit_page_undo_button(qapp, conn, add, give, monkeypatch):
    from ui import audit as ui_audit
    add(qty=100)
    give(qty=10)
    logic.delete_entry(conn, _rows(conn)[1]["id"])
    asked, infos = [], []
    monkeypatch.setattr(ui_audit, "ask_yes_no", lambda p, text, **k: asked.append(text) or True)
    monkeypatch.setattr(ui_audit, "show_info", lambda p, text, **k: infos.append(text))
    page = ui_audit.AuditPage(conn, user_name="Ama")
    changed = []
    page.data_changed.connect(lambda: changed.append(1))
    page.refresh()
    assert not page.undo_btn.isEnabled()
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert page.undo_btn.isEnabled()
    page.undo_change()
    assert "Undo this deletion?" in asked[0]
    assert infos == ["The entry was put back in the log."] and changed == [1]
    assert _stock(conn) == 90
    page.refresh()
    page.view.setCurrentIndex(page.proxy.index(0, 0))      # the RESTORED row
    assert not page.undo_btn.isEnabled()
