"""Deleting a medicine is a soft delete: it is hidden everywhere until restored."""

import pytest

import db
import logic
from tests.conftest import TODAY


def _id(conn, name="Paracetamol"):
    return db.find_medicine(conn, name)["id"]



def _deleted(conn, name="Paracetamol"):
    return logic.delete_medicine(conn, _id(conn, name), deleted_by="Ama")


def test_delete_marks_the_medicine_deleted(conn):
    logic.create_medicine(conn, "Paracetamol", "tablets")
    assert _deleted(conn) == "Paracetamol"
    med = db.find_medicine(conn, "Paracetamol")
    assert med is not None and med["deleted_at"] and med["deleted_by"] == "Ama"
    assert logic.find_live_medicine(conn, "Paracetamol") is None


def test_medicine_with_stock_and_log_can_be_deleted(conn, add, give):
    add(qty=100)
    give(qty=10)
    _deleted(conn)
    [row] = logic.deleted_medicine_rows(conn)
    assert (row["name"], row["stock"], row["deleted_by"]) == ("Paracetamol", 90, "Ama")
    assert len(logic.medicine_log(conn, row["id"])) == 2      # its log is still there


def test_deleted_medicine_is_hidden_everywhere(conn, add, give):
    add(qty=100)
    add(name="Ibuprofen", qty=5)
    give(qty=10, on="2026-06-10")
    _deleted(conn)
    assert [m["name"] for m in logic.medicine_rows(conn)] == ["Ibuprofen"]
    assert [b["medicine"] for b in logic.batch_rows(conn)] == ["Ibuprofen"]
    assert [r["medicine"] for r in logic.log_rows(conn)] == ["Ibuprofen"]
    assert [m["name"] for m in logic.search_medicines(conn, "")] == ["Ibuprofen"]
    assert logic.search_medicines(conn, "para") == []
    assert db.medicine_names(conn) == ["Ibuprofen"]
    data = logic.dashboard_data(conn, TODAY)
    assert data.medicine_count == 1 and data.dispensed_this_month == 0
    report = logic.monthly_report(conn, 2026, 6, TODAY)
    assert report.total_dispensed == 0 and [m["medicine"] for m in report.medicines] == ["Ibuprofen"]
    assert logic.last_entry(conn)[0]["medicine"] == "Ibuprofen"   # undo skips it


def test_deleted_medicine_cannot_be_used(conn, add):
    add(qty=100)
    _deleted(conn)
    for action in (lambda: add(qty=5),
                   lambda: logic.dispense(conn, "2026-06-10", "Paracetamol", 1, today=TODAY),
                   lambda: logic.remove_stock(conn, "2026-06-10", "Paracetamol", 1, "Expired",
                                              today=TODAY),
                   lambda: logic.create_medicine(conn, "paracetamol", "tablets")):
        with pytest.raises(logic.ValidationError, match="was deleted. Restore it"):
            action()
    assert logic.dispensable_batches(conn, "Paracetamol", TODAY) == []


def test_rename_to_a_deleted_name_is_refused(conn):
    logic.create_medicine(conn, "Paracetamol", "tablets")
    logic.create_medicine(conn, "Ibuprofen", "tablets")
    _deleted(conn)
    with pytest.raises(logic.ValidationError, match="A deleted medicine is already called"):
        logic.rename_medicine(conn, _id(conn, "Ibuprofen"), "Paracetamol")


def test_restore_brings_everything_back(conn, add, give):
    add(qty=100)
    give(qty=10)
    _deleted(conn)
    assert logic.restore_medicine(conn, _id(conn)) == "Paracetamol"
    assert logic.deleted_medicine_rows(conn) == []
    [row] = logic.medicine_rows(conn)
    assert (row["stock"], row["deleted_at"]) == (90, "")
    assert len(logic.log_rows(conn)) == 2
    give(qty=5)                                              # usable again
    assert db.medicine_stock(conn, _id(conn)) == 85


def test_delete_twice_and_restore_live_are_refused(conn):
    logic.create_medicine(conn, "Paracetamol", "tablets")
    with pytest.raises(logic.ValidationError, match="is not deleted"):
        logic.restore_medicine(conn, _id(conn))
    _deleted(conn)
    with pytest.raises(logic.ValidationError, match="already deleted"):
        _deleted(conn)


def test_missing_medicine(conn):
    with pytest.raises(logic.ValidationError, match="no longer exists"):
        logic.delete_medicine(conn, 999)
    with pytest.raises(logic.ValidationError, match="no longer exists"):
        logic.restore_medicine(conn, 999)


def test_version_8_database_gets_soft_delete_columns(tmp_path):
    path = tmp_path / "v8.db"
    conn = db.connect(path)
    logic.create_medicine(conn, "Paracetamol", "tablets")
    conn.execute("ALTER TABLE medicines DROP COLUMN deleted_at")
    conn.execute("ALTER TABLE medicines DROP COLUMN deleted_by")
    conn.execute("PRAGMA user_version = 8")
    conn.close()
    conn = db.connect(path)
    assert [m["name"] for m in logic.medicine_rows(conn)] == ["Paracetamol"]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    conn.close()


# --- the Edit Medicine pop-up ------------------------------------------------------

@pytest.fixture
def dialog_for(qapp, conn, monkeypatch):
    from ui import medicine as ui_medicine
    asked, infos = [], []
    monkeypatch.setattr(ui_medicine, "show_info", lambda parent, text, title="": infos.append(text))

    def make(name, answer=True):
        monkeypatch.setattr(ui_medicine, "ask_to_delete",
                            lambda parent, text, **k: asked.append((text, k)) or answer)
        row = next(r for r in logic.medicine_rows(conn) if r["name"] == name)
        return ui_medicine.EditMedicineDialog(conn, row, can_delete=lambda: True, user_name="Ama")
    make.asked, make.infos = asked, infos
    return make


def test_delete_button_enabled_when_medicine_has_log(dialog_for, add):
    add(qty=10)
    dialog = dialog_for("Paracetamol")
    assert dialog.delete_button.isEnabled()
    assert "Deleted Medicines page" in dialog.delete_button.toolTip()


def test_delete_asks_first_and_cancel_keeps_it(dialog_for, conn):
    logic.create_medicine(conn, "Paracetamol", "tablets")
    dialog = dialog_for("Paracetamol", answer=False)
    assert dialog.delete_button.isEnabled()
    dialog.delete_medicine()
    text, options = dialog_for.asked[0]
    assert "Delete 'Paracetamol'?" in text and "Deleted Medicines page" in text
    assert options.get("yes_text") == "Delete" and options.get("title") == "Delete medicine"
    assert logic.find_live_medicine(conn, "Paracetamol") is not None


def test_delete_confirmed(dialog_for, conn):
    from PySide6.QtWidgets import QDialog
    logic.create_medicine(conn, "Paracetamol", "tablets")
    dialog = dialog_for("Paracetamol", answer=True)
    dialog.delete_medicine()
    assert logic.find_live_medicine(conn, "Paracetamol") is None
    assert db.find_medicine(conn, "Paracetamol")["deleted_by"] == "Ama"
    assert dialog_for.infos == ["'Paracetamol' was deleted."]
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_delete_button_hidden_without_permission(qapp, conn):
    from ui.medicine import EditMedicineDialog
    logic.create_medicine(conn, "Paracetamol", "tablets")
    row = logic.medicine_rows(conn)[0]
    assert EditMedicineDialog(conn, row, can_delete=lambda: False).delete_button.isHidden()
    assert not EditMedicineDialog(conn, row, can_delete=lambda: True).delete_button.isHidden()


def test_permission_checked_again_when_deleting(dialog_for, conn, monkeypatch):
    from ui import medicine as ui_medicine
    logic.create_medicine(conn, "Paracetamol", "tablets")
    allowed = [True]
    errors = []
    monkeypatch.setattr(ui_medicine, "show_error", lambda parent, text, title="": errors.append(text))
    row = logic.medicine_rows(conn)[0]
    monkeypatch.setattr(ui_medicine, "ask_to_delete", lambda *a, **k: True)
    dialog = ui_medicine.EditMedicineDialog(conn, row, can_delete=lambda: allowed[0])
    allowed[0] = False                                   # the superadmin took it away meanwhile
    dialog.delete_medicine()
    assert errors == ["You no longer have permission to delete medicines."]
    assert logic.find_live_medicine(conn, "Paracetamol") is not None


def test_confirmation_mentions_stock(dialog_for, add):
    add(qty=10)
    dialog_for("Paracetamol", answer=False).delete_medicine()
    assert "It still has 10 tablets in stock." in dialog_for.asked[0][0]


# --- the Deleted Medicines page ------------------------------------------------------

def test_deleted_page_shows_log_and_restores(qapp, conn, add, monkeypatch):
    from ui import deleted as ui_deleted
    add(qty=10)
    _deleted(conn)
    monkeypatch.setattr(ui_deleted, "ask_yes_no", lambda *a, **k: True)
    monkeypatch.setattr(ui_deleted, "show_info", lambda *a, **k: None)
    page = ui_deleted.DeletedMedicinesPage(conn, can_restore=lambda: True)
    page.refresh()
    assert page.model.rowCount() == 1
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert page.log_model.rowCount() == 1 and page.restore_btn.isEnabled()
    page.restore()
    assert logic.find_live_medicine(conn, "Paracetamol") is not None


def test_restore_needs_permission(qapp, conn):
    from ui.deleted import DeletedMedicinesPage
    logic.create_medicine(conn, "Paracetamol", "tablets")
    _deleted(conn)
    page = DeletedMedicinesPage(conn, can_restore=lambda: False)
    page.refresh()
    page.view.setCurrentIndex(page.proxy.index(0, 0))
    assert not page.restore_btn.isEnabled()


def test_delete_confirmation_is_red_and_cancel_is_default(qapp):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QDialog, QPushButton
    from ui import theme
    from ui.widgets import ask_to_delete
    seen = {}

    def inspect():
        dialog = next(w for w in QApplication.topLevelWidgets()
                      if isinstance(w, QDialog) and w.isVisible())
        yes = dialog.findChild(QPushButton, "dangerConfirm")
        cancel = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Cancel")
        seen.update(red=theme.RED in yes.styleSheet(), default=cancel.isDefault())
        dialog.reject()

    QTimer.singleShot(0, inspect)
    assert ask_to_delete(None, "Delete 'X'?", title="Delete medicine") is False
    assert seen == {"red": True, "default": True}


# --- the Search page -------------------------------------------------------------

def _search_page(conn, monkeypatch, answer=True, allowed=True):
    from ui import medicine as ui_medicine
    from ui.search import SearchPage
    asked = []
    monkeypatch.setattr(ui_medicine, "ask_to_delete",
                        lambda parent, text, **k: asked.append((text, k)) or answer)
    monkeypatch.setattr(ui_medicine, "show_info", lambda *a, **k: None)
    page = SearchPage(conn, user_name="Ama", can_delete=lambda: allowed)
    page.refresh()
    page.result_view.setCurrentIndex(page.result_proxy.index(0, 0))
    return page, asked


def test_search_page_deletes_the_chosen_medicine(qapp, conn, add, monkeypatch):
    add(qty=10)
    page, asked = _search_page(conn, monkeypatch)
    assert not page.delete_med_btn.isHidden()
    changed = []
    page.data_changed.connect(lambda: changed.append(1))
    page._delete_medicine()
    assert "It still has 10 tablets in stock." in asked[0][0]
    assert asked[0][1].get("title") == "Delete medicine"
    assert logic.find_live_medicine(conn, "Paracetamol") is None
    assert db.find_medicine(conn, "Paracetamol")["deleted_by"] == "Ama"
    assert page.result_model.rowCount() == 0 and page.stack.currentIndex() == 0
    assert changed == [1]


def test_search_page_cancel_keeps_medicine(qapp, conn, add, monkeypatch):
    add(qty=10)
    page, _ = _search_page(conn, monkeypatch, answer=False)
    page._delete_medicine()
    assert logic.find_live_medicine(conn, "Paracetamol") is not None


def test_search_page_delete_hidden_without_permission(qapp, conn, add, monkeypatch):
    add(qty=10)
    page, _ = _search_page(conn, monkeypatch, allowed=False)
    assert page.delete_med_btn.isHidden()
