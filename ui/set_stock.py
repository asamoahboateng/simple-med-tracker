"""ui/set_stock.py - The "Set Stock" dialog (stock count: enter what is on the shelf)."""

from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout,
)

import db
import logic
from ui import theme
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
    ICON = "\u2713"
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

        # On record -> Counted -> Difference, updated as the user types.
        self.compare = QFrame()
        self.compare.setObjectName("countCompare")
        self.compare.setStyleSheet(
            f"QFrame#countCompare {{ background: {theme.tint(theme.BLUE, 0.06)};"
            f" border: 1.5px dashed {theme.tint(theme.BLUE, 0.45)}; border-radius: 12px; }}"
            f" QLabel {{ background: transparent; border: none; }}")
        row = QHBoxLayout(self.compare)
        row.setContentsMargins(10, 10, 10, 10)
        self.record_value = self._tile(row, "On record")
        row.addWidget(self._arrow())
        self.counted_value = self._tile(row, "Counted")
        row.addWidget(self._arrow())
        self.diff_value = self._tile(row, "Difference")
        layout = self.layout()
        layout.insertWidget(layout.count() - 1, self.compare)

        save = self.findChild(QDialogButtonBox).button(QDialogButtonBox.Save)
        save.setText("Set stock")
        save.setStyleSheet(f"QPushButton {{ background: {theme.BLUE}; color: white; border: none; }}"
                           f" QPushButton:hover {{ background: {theme.BLUE_HOVER}; }}")
        self.qty_spin.valueChanged.connect(self._update_compare)
        self.medicine_combo.editTextChanged.connect(self._update_compare)
        self.batch_edit.textChanged.connect(self._update_compare)
        self._update_compare()

    def accent(self) -> str:
        return theme.BLUE

    @staticmethod
    def _tile(row: QHBoxLayout, caption: str) -> QLabel:
        box = QVBoxLayout()
        box.setSpacing(2)
        cap = QLabel(caption.upper())
        cap.setAlignment(Qt.AlignCenter)
        cap.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: {theme.px(11)}px;"
                          f" font-weight: 700; letter-spacing: 1px;")
        value = QLabel("-")
        value.setAlignment(Qt.AlignCenter)
        box.addWidget(cap)
        box.addWidget(value)
        row.addLayout(box, 1)
        return value

    @staticmethod
    def _arrow() -> QLabel:
        arrow = QLabel("\u2192")
        arrow.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: {theme.px(18)}px;")
        return arrow

    def _update_compare(self, *_):
        med, batch = self._batch_on_record()
        on_record = db.batch_stock(self.conn, batch["id"]) if batch else 0
        counted = self.qty_spin.value()
        change = counted - on_record
        unit = med["unit"] if med else ""
        big = f"font-size: {theme.px(22)}px; font-weight: 700;"
        self.record_value.setText(f"{on_record:,}" if batch else "new" if self.batch_edit.text().strip()
                                  else "-")
        self.record_value.setStyleSheet(f"{big} color: {theme.TEXT};")
        self.counted_value.setText(f"{counted:,}")
        self.counted_value.setStyleSheet(f"{big} color: {theme.BLUE};")
        colour = theme.GREEN if change > 0 else theme.RED if change < 0 else theme.TEXT_MUTED
        sign = "+" if change > 0 else "\u2212" if change < 0 else ""
        self.diff_value.setText(f"{sign}{abs(change):,} {unit}".strip() if change else "no change")
        self.diff_value.setStyleSheet(f"{big} color: {colour};")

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
