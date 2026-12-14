"""ui/set_stock.py - The "Set Stock" dialog (stock count: enter what is on the shelf)."""

from datetime import date

from PySide6.QtWidgets import QLineEdit

import db
import logic
from ui.add_stock import AddStockDialog
from ui.widgets import ask_yes_no, show_error, show_info, to_py_date


class SetStockDialog(AddStockDialog):
    """
    Same form as Add Stock, but the quantity is the stock counted on hand for the
    batch. Only the difference is saved (as a "Stock count" log entry), so it can
    be deleted from the log to reverse it.
    """
    TITLE = "Set Stock at Hand"
    SUBTITLE = "Enter the quantity counted on hand for a batch"
    ICON = "="
    DATE_LABEL = "Date counted:"
    QTY_LABEL = "Quantity on hand:"
    QTY_MIN = 0

    def __init__(self, conn, parent=None, entered_by: str = ""):
        super().__init__(conn, parent, entered_by)
        self.qty_spin.setValue(0)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Optional, e.g. Monthly stock take")
        self.note_edit.setMaxLength(150)
        self.form.addRow("Note:", self.note_edit)

    def _batch_on_record(self):
        med = self._current_medicine()
        batch_no = self.batch_edit.text().strip()
        batch = db.find_batch(self.conn, med["id"], batch_no) if med and batch_no else None
        return med, batch

    def _batch_changed(self, _text=None):
        super()._batch_changed(_text)
        med, batch = self._batch_on_record()
        if batch is not None:
            on_record = db.batch_stock(self.conn, batch["id"])
            self.batch_hint.setText(
                f"Existing batch - on record: {on_record:,} {med['unit']}, "
                f"{logic.expiry_phrase(batch['expiry_date'])}.")
        elif med is not None and self.batch_edit.text().strip():
            self.batch_hint.setText("New batch for this medicine - it will be created.")
        self.form.setRowVisible(self.batch_hint, bool(self.batch_hint.text()) and
                                bool(self.batch_edit.text().strip()) and med is not None)

    def save(self):
        try:
            name = logic.require_text(self.medicine_combo.text(), "Medicine")
            batch_no = logic.require_text(self.batch_edit.text(), "Batch number")
            expiry = None if self.no_expiry.isChecked() else self.expiry_edit.value()
            if expiry is None and not self.no_expiry.isChecked():
                raise logic.ValidationError(
                    "Expiry date is required (or tick \"No expiry date\" for items that never expire).")
            count_date: date = to_py_date(self.date_edit.date())
            counted = self.qty_spin.value()

            med, batch = self._batch_on_record()
            on_record = db.batch_stock(self.conn, batch["id"]) if batch else 0
            change = counted - on_record
            if change == 0:
                show_info(self, f"The count matches the record ({counted:,}). Nothing was changed.",
                          title="Stock matches")
                self.accept()
                return
            unit = med["unit"] if med else self.unit_combo.currentText()
            word = "ADD" if change > 0 else "REMOVE"
            if not ask_yes_no(
                    self,
                    f"Batch {batch_no}: on record {on_record:,}, counted {counted:,}.\n\n"
                    f"This will {word} {abs(change):,} {unit} as a stock count entry.\n"
                    f"You can reverse it later by deleting the entry in the Log.\n\nSave?",
                    title="Set stock at hand", yes_text="Save", no_text="Go back"):
                return

            result = logic.set_stock(
                self.conn, count_date, name, counted, batch_no, expiry,
                unit=self.unit_combo.currentText(), reorder_level=self.reorder_spin.value(),
                note=self.note_edit.text(), entered_by=self.entered_by)
        except logic.ValidationError as exc:
            show_error(self, str(exc))
            return

        sign = "+" if result.change > 0 else "-"
        lines = [f"{result.medicine_name}, batch {result.batch_no}",
                 f"Was {result.previous:,}, now {result.counted:,} ({sign}{abs(result.change):,})", "",
                 f"Total stock: {result.new_stock:,} {result.unit}"]
        if result.created_medicine:
            lines.insert(0, "New medicine created.\n")
        show_info(self, "\n".join(lines), title="Stock set")
        self.accept()
