"""
ui/audit.py - Audit Log: every edit, delete and undo of a log entry, and every Set Stock
at Hand entry. A change can be undone from here (a deleted entry put back, an edit
reversed), and a stock at hand entry reversed.
"""

from datetime import date

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QVBoxLayout, QWidget,
)

import exports
import logic
from ui import theme
from ui.models import Column, RecordTableModel, TableProxy, make_table, use_pills
from ui.widgets import (
    Card, OptionalDateEdit, ask_yes_no, dialog_header, hint_label, make_button, page_header,
    page_layout, show_error, show_info, style_dialog_buttons,
)

AUDIT_COLUMNS = [
    Column("changed_at", "When"),
    Column("changed_by", "Changed by"),
    Column("action", "Action", "center"),
    Column("medicine", "Medicine"),
    Column("tx_type", "Entry type", "center"),
    Column("change", "Quantity", "right"),
    Column("unit", "Unit"),
    Column("reason", "Reason"),
    Column("tx_date", "Entry date"),
    Column("batch_no", "Batch No"),
    Column("patient_id", "Patient ID"),
    Column("prescriber", "Prescriber"),
    Column("entered_at", "Originally entered"),
    Column("entered_by", "Entered by"),
    Column("restored", "Undone"),
]

ACTION_WORDS = {logic.AUDIT_EDITED: "correction", logic.AUDIT_DELETED: "deletion",
                logic.AUDIT_UNDONE: "undo", logic.AUDIT_REVERSED: "stock at hand reversal"}


class ExpiryDialog(QDialog):
    """Asks for a batch's expiry date when a deleted entry's batch has to be made again."""

    def __init__(self, message: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Batch expiry date")
        self.setMinimumWidth(480)
        text = QLabel(message)
        text.setWordWrap(True)
        self.expiry_edit = OptionalDateEdit()
        self.no_expiry = QCheckBox("No expiry date (equipment, devices...)")
        self.no_expiry.toggled.connect(lambda on: self.expiry_edit.setEnabled(not on))
        form = QFormLayout()
        form.addRow("Expiry date:", self.expiry_edit)
        form.addRow("", self.no_expiry)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._check)
        buttons.rejected.connect(self.reject)
        style_dialog_buttons(buttons)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(14)
        layout.addWidget(dialog_header("Batch expiry date", "Needed to put the entry back",
                                       "\u21B6", theme.PRIMARY))
        layout.addWidget(text)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def value(self) -> date:
        return logic.NO_EXPIRY if self.no_expiry.isChecked() else self.expiry_edit.value()

    def _check(self):
        if self.value() is None:
            show_error(self, "Choose the expiry date, or tick \"No expiry date\".")
            return
        self.accept()


class AuditPage(QWidget):
    data_changed = Signal()

    def __init__(self, conn, parent=None, user_name: str = ""):
        super().__init__(parent)
        self.conn = conn
        self.user_name = user_name    # recorded in the audit log when a change is undone

        self.model = RecordTableModel(AUDIT_COLUMNS)
        self.proxy = TableProxy()
        self.proxy.filter_fn = self._row_matches
        self.view = make_table(self.model, self.proxy)
        self.view.setEditTriggers(self.view.EditTrigger.NoEditTriggers)
        use_pills(self.view, AUDIT_COLUMNS, "action", "tx_type")
        self.view.setAccessibleName("Changes")

        self.action_filter = QComboBox()
        self.action_filter.addItem("All changes", None)
        self.action_filter.addItem("Edited", logic.AUDIT_EDITED)
        self.action_filter.addItem("Deleted", logic.AUDIT_DELETED)
        self.action_filter.addItem("Undone", logic.AUDIT_UNDONE)
        self.action_filter.addItem("Restored", logic.AUDIT_RESTORED)
        self.action_filter.addItem("Stock at hand set", logic.AUDIT_STOCK_SET)
        self.action_filter.addItem("Stock at hand reversed", logic.AUDIT_REVERSED)
        self.search = QLineEdit()
        self.search.setPlaceholderText("\U0001F50D  Search medicine, person, reason...")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(260)
        self.count_label = hint_label("")
        self.count_label.setWordWrap(False)

        card = Card()
        filters = QHBoxLayout()
        filters.addWidget(self.action_filter)
        filters.addWidget(self.search, 1)
        card.body.addLayout(filters)
        card.body.addWidget(self.view, 1)
        self.undo_btn = make_button("Undo this change", "outline", icon_text="\u21B6")
        self.undo_btn.setToolTip("Put back a deleted entry, or reverse a correction")
        self.undo_btn.setEnabled(False)
        bottom = QHBoxLayout()
        bottom.addWidget(self.count_label)
        bottom.addStretch()
        bottom.addWidget(self.undo_btn)
        card.body.addLayout(bottom)

        excel_btn = make_button("Export Excel", icon_text="\U0001F4C4")
        csv_btn = make_button("Export CSV", icon_text="\U0001F4C4")
        self.reverse_btn = make_button("Reverse stock at hand", "danger", icon_text="\u21B6")
        self.reverse_btn.setToolTip("Select a STOCK SET row to put the stock back to what it was")
        self.reverse_btn.setEnabled(False)
        layout = page_layout(self)
        layout.addWidget(page_header(
            "Audit Log", "Every edit, delete, undo and stock at hand entry, newest first. "
            "Select one and click Undo or Reverse",
            self.reverse_btn, excel_btn, csv_btn))
        layout.addWidget(card, 1)

        self.action_filter.currentIndexChanged.connect(self._apply_filters)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.search.textChanged.connect(self._apply_filters)
        self.undo_btn.clicked.connect(self.undo_change)
        self.view.selectionModel().currentRowChanged.connect(self._update_undo_button)
        excel_btn.clicked.connect(lambda: self.export("xlsx"))
        csv_btn.clicked.connect(lambda: self.export("csv"))
        self.reverse_btn.clicked.connect(self.reverse_selected)

    def refresh(self):
        self.model.set_rows(logic.audit_rows(self.conn))
        self._apply_filters()
        self._update_undo_button()

    def _selected_row(self) -> dict | None:
        index = self.view.currentIndex()
        if not index.isValid():
            return None
        return self.model.row_dict(self.proxy.mapToSource(index).row())

    def _update_undo_button(self, *_):
        row = self._selected_row()
        self.undo_btn.setEnabled(row is not None and logic.can_restore_audit(row))
        self.reverse_btn.setEnabled(bool(row and row.get("can_reverse")))

    def undo_change(self):
        row = self._selected_row()
        if row is None or not logic.can_restore_audit(row):
            return
        what = (f"{logic.TYPE_NAMES.get(row['tx_type'], row['tx_type']).lower()} of "
                f"{row['old_quantity']:,} {row['unit']} {row['medicine']} ({row['tx_date']})")
        if row["action"] == logic.AUDIT_EDITED:
            question = (f"Undo this correction?\n\nThe {what} goes back from "
                        f"{row['new_quantity']:,} to {row['old_quantity']:,} {row['unit']}.")
        else:
            question = f"Undo this {ACTION_WORDS[row['action']]}?\n\nThe {what} is put back in the log."
        if not ask_yes_no(self, question, title="Undo change", yes_text="Undo", no_text="Cancel"):
            return
        expiry = None
        while True:
            try:
                count = logic.restore_audit(self.conn, row["id"], changed_by=self.user_name,
                                            expiry=expiry)
                break
            except logic.ExpiryNeededError as exc:
                dialog = ExpiryDialog(str(exc), self)
                if not dialog.exec():
                    return
                expiry = dialog.value()
            except logic.ValidationError as exc:
                show_error(self, str(exc))
                return
        done = ("The entry was corrected back." if row["action"] == logic.AUDIT_EDITED
                else "The entry was put back in the log." if count == 1
                else f"{count} entries were put back in the log.")
        show_info(self, done, title="Change undone")
        self.data_changed.emit()

    def reverse_selected(self):
        row = self._selected_row()
        if not row or not row.get("can_reverse"):
            return
        if not ask_yes_no(
                self,
                f"Reverse this stock at hand entry?\n\n"
                f"{row['medicine']}, batch {row['batch_no']} (dated {row['tx_date']})\n"
                f"{row['reason']}\nChange: {row['change']} {row['unit']}, "
                f"entered {row['entered_at']} by {row['entered_by'] or '-'}\n\n"
                f"The stock goes back to what it was before. This is recorded here as REVERSED.",
                title="Reverse stock at hand", yes_text="Reverse", no_text="Cancel"):
            return
        try:
            stock = logic.reverse_stock_count(self.conn, row["tx_id"], changed_by=self.user_name)
        except logic.ValidationError as exc:
            show_error(self, str(exc), title="Cannot reverse")
            return
        show_info(self, f"Reversed. {row['medicine']} stock is now {stock:,} {row['unit']}.",
                  title="Reversed")
        self.data_changed.emit()

    def _row_matches(self, row: dict) -> bool:
        action = self.action_filter.currentData()
        return not action or row["action"] == action

    def _apply_filters(self, *_):
        self.proxy.refilter()
        self.count_label.setText(
            f"Showing {self.proxy.rowCount():,} of {self.model.rowCount():,} changes")

    def export(self, kind: str):
        rows = self.proxy.visible_rows()
        if not rows:
            show_info(self, "There are no rows to export with the current filters.", "Export")
            return
        suggested = f"medtracker_audit_{date.today().isoformat()}.{kind}"
        file_filter = "Excel workbook (*.xlsx)" if kind == "xlsx" else "CSV file (*.csv)"
        path, _ = QFileDialog.getSaveFileName(self, "Export audit log", suggested, file_filter)
        if not path:
            return
        if not path.lower().endswith(f".{kind}"):
            path += f".{kind}"
        columns = [(c.key, c.header) for c in AUDIT_COLUMNS]
        try:
            saved = exports.export_table(rows, columns, path)
        except PermissionError:
            show_error(self, "Could not save the file. Is it open in Excel? Close it and try again.")
            return
        show_info(self, f"Exported {len(rows):,} rows to:\n{saved}", title="Export complete")
