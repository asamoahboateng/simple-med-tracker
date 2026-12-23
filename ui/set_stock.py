"""ui/set_stock.py - The "Set Stock" dialog (stock count: enter what is on the shelf)."""

from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QSpinBox, QVBoxLayout,
)

import db
import logic
from ui import theme
from ui.widgets import (
    OptionalDateEdit, SearchComboBox, ask_yes_no, dialog_header, make_date_edit, show_error,
    show_info, style_dialog_buttons, to_py_date, to_qdate,
)

MAX_QTY = 10_000_000


class SetStockDialog(QDialog):
    """
    Pick a medicine, enter all the stock counted on hand and correct the expiry date
    if needed. Batches are never asked for: the difference goes to the first batch
    created and the expiry date to all of them (see logic.set_stock). Only the
    difference is saved (as a "Stock count" log entry), so it can be reversed. New
    medicines and batches are entered with Add Stock, not here.
    """

    def __init__(self, conn, parent=None, entered_by: str = ""):
        super().__init__(parent)
        self.conn = conn
        self.entered_by = entered_by
        self.batches: list[logic.BatchStock] = []
        self.setWindowTitle("Set Stock at Hand")
        self.setMinimumWidth(560)

        self.date_edit = make_date_edit(max_today=True)
        self.medicine_combo = SearchComboBox("Choose a medicine")
        self.medicine_combo.set_items(db.medicine_names(conn), keep_text=False)

        self.message = QLabel()          # how many batches, or why nothing can be counted
        self.message.setWordWrap(True)
        self.message.setStyleSheet(f"color: {theme.TEXT_MUTED};")

        self.qty_spin = QSpinBox()
        self.qty_spin.setRange(0, MAX_QTY)
        self.qty_spin.setGroupSeparatorShown(True)
        self.expiry_edit = OptionalDateEdit()
        self.change_expiry = QCheckBox()      # only shown when the batches have different dates
        self.change_expiry.toggled.connect(self._expiry_enabled)
        self.no_expiry = QCheckBox("No expiry date (equipment, devices...)")
        self.no_expiry.toggled.connect(self._expiry_enabled)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Optional, e.g. Monthly stock take")
        self.note_edit.setMaxLength(150)

        self.form = form = QFormLayout()
        form.addRow("Date counted:", self.date_edit)
        form.addRow("Medicine:", self.medicine_combo)
        form.addRow("", self.message)
        form.addRow("Quantity on hand:", self.qty_spin)
        form.addRow("", self.change_expiry)
        form.addRow("Expiry date:", self.expiry_edit)
        form.addRow("", self.no_expiry)
        form.addRow("Note:", self.note_edit)

        # On record -> Counted -> Difference, updated as the user types.
        compare = QFrame()
        compare.setObjectName("countCompare")
        compare.setStyleSheet(
            f"QFrame#countCompare {{ background: {theme.tint(theme.BLUE, 0.06)};"
            f" border: 1.5px dashed {theme.tint(theme.BLUE, 0.45)}; border-radius: 12px; }}"
            f" QLabel {{ background: transparent; border: none; }}")
        row = QHBoxLayout(compare)
        row.setContentsMargins(10, 10, 10, 10)
        self.record_value = self._tile(row, "On record")
        row.addWidget(self._arrow())
        self.counted_value = self._tile(row, "Counted")
        row.addWidget(self._arrow())
        self.diff_value = self._tile(row, "Difference")

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        style_dialog_buttons(buttons)
        save = buttons.button(QDialogButtonBox.Save)
        save.setText("Set stock")
        save.setStyleSheet(f"QPushButton {{ background: {theme.BLUE}; color: white; border: none; }}"
                           f" QPushButton:hover {{ background: {theme.BLUE_HOVER}; }}")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(14)
        layout.addWidget(dialog_header("Set Stock at Hand",
                                       "Enter the total quantity counted on hand",
                                       "\u2713", theme.BLUE))
        layout.addLayout(form)
        layout.addWidget(compare)
        layout.addWidget(buttons)

        self.medicine_combo.editTextChanged.connect(self._medicine_changed)
        self.qty_spin.valueChanged.connect(self._update_compare)
        self._medicine_changed()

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

    # --- the chosen medicine ------------------------------------------------
    def _current_medicine(self):
        name = self.medicine_combo.text()
        return logic.find_live_medicine(self.conn, name) if name else None

    def _medicine_changed(self, *_):
        """Start from what is on record, so only what is really different gets changed."""
        med = self._current_medicine()
        self.batches = logic.countable_batches(self.conn, med["name"]) if med else []
        self.on_record = sum(b.remaining for b in self.batches)
        expiries = sorted({b.expiry for b in self.batches})
        self.mixed_expiry = len(expiries) > 1

        if self.mixed_expiry:
            message = (f"{len(self.batches)} batches, expiring from "
                       f"{logic.expiry_label(expiries[0])} to {logic.expiry_label(expiries[-1])}.")
        elif len(self.batches) > 1:
            message = f"{len(self.batches)} batches with the same expiry date."
        elif med is not None:
            message = f"{med['name']} has no batches yet. Use Add Stock to enter one."
        else:
            message = "Unknown medicine. Choose one from the list."
        self.message.setText(message)
        self.form.setRowVisible(self.message,
                                bool(self.medicine_combo.text()) and len(self.batches) != 1)

        # Different dates are only replaced by one date when the user asks for it.
        self.change_expiry.setChecked(False)
        self.change_expiry.setText(f"Change the expiry date of all {len(self.batches)} batches")
        self.form.setRowVisible(self.change_expiry, self.mixed_expiry)

        never = bool(expiries) and not logic.has_expiry(expiries[0])
        self.no_expiry.setChecked(never)
        if expiries and not never:
            self.expiry_edit.setDate(to_qdate(expiries[0]))
        else:
            self.expiry_edit.clear_date()
        self.qty_spin.setValue(self.on_record)
        self.qty_spin.setEnabled(bool(self.batches))
        self._expiry_enabled()
        self._update_compare()
        self.adjustSize()

    def _expiry_enabled(self, *_):
        can_change = bool(self.batches) and (not self.mixed_expiry or self.change_expiry.isChecked())
        self.no_expiry.setEnabled(can_change)
        self.expiry_edit.setEnabled(can_change and not self.no_expiry.isChecked())

    def _update_compare(self, *_):
        known = bool(self.batches)
        counted = self.qty_spin.value()
        big = f"font-size: {theme.px(22)}px; font-weight: 700;"
        self.record_value.setText(f"{self.on_record:,}" if known else "-")
        self.record_value.setStyleSheet(f"{big} color: {theme.TEXT};")
        self.counted_value.setText(f"{counted:,}" if known else "-")
        self.counted_value.setStyleSheet(f"{big} color: {theme.BLUE};")
        change = counted - self.on_record if known else 0
        colour = theme.GREEN if change > 0 else theme.RED if change < 0 else theme.TEXT_MUTED
        sign = "+" if change > 0 else "\u2212"
        self.diff_value.setText(f"{sign}{abs(change):,} {self._current_medicine()['unit']}" if change
                                else "no change" if known else "-")
        self.diff_value.setStyleSheet(f"{big} color: {colour};")

    # --- save ---------------------------------------------------------------
    def _new_expiry(self) -> date | None:
        """The expiry date to give every batch, or None to leave them as they are."""
        if self.mixed_expiry and not self.change_expiry.isChecked():
            return None
        expiry = logic.NO_EXPIRY if self.no_expiry.isChecked() else self.expiry_edit.value()
        if expiry is None:
            raise logic.ValidationError(
                "Expiry date is required (or tick \"No expiry date\" for items that never expire).")
        return None if all(b.expiry == expiry for b in self.batches) else expiry

    def save(self):
        try:
            logic.require_text(self.medicine_combo.text(), "Medicine")
            if not self.batches:
                raise logic.ValidationError(self.message.text())
            med = self._current_medicine()
            expiry = self._new_expiry()
            counted = self.qty_spin.value()
            if counted == self.on_record and expiry is None:
                show_info(self, f"The count matches the record ({counted:,}). Nothing was changed.",
                          title="Stock matches")
                self.accept()
                return
            if not ask_yes_no(self, self._question(med, counted, expiry),
                              title="Set stock at hand", yes_text="Save", no_text="Go back"):
                return

            result = logic.set_stock(
                self.conn, to_py_date(self.date_edit.date()), med["name"], counted,
                expiry_date=expiry, note=self.note_edit.text(), entered_by=self.entered_by)
        except logic.ValidationError as exc:
            show_error(self, str(exc))
            return

        lines = [result.medicine_name]
        if result.change:
            lines.append(f"Was {result.previous:,}, now {result.counted:,} {result.unit} "
                         f"({result.change:+,})")
            if len(self.batches) > 1:
                lines += [f"  - Batch {batch_no}: {change:+,}"
                          for batch_no, change in result.batch_changes]
        if result.expiry_changed:
            of_all = f" of all {len(self.batches)} batches" if len(self.batches) > 1 else ""
            lines.append(f"Expiry date{of_all}: {logic.expiry_label(expiry)}")
        show_info(self, "\n".join(lines), title="Stock set")
        self.accept()

    def _question(self, med, counted: int, expiry: date | None) -> str:
        change = counted - self.on_record
        parts = [med["name"]]
        if change:
            word = "ADD" if change > 0 else "REMOVE"
            parts.append(f"On record {self.on_record:,}, counted {counted:,}. This will {word} "
                         f"{abs(change):,} {med['unit']} as a stock count entry. You can reverse it "
                         f"later with \"Undo this change\" in the Audit Log.")
        if expiry is not None:
            if len(self.batches) > 1:
                text = (f"The expiry date of ALL {len(self.batches)} batches will be set to "
                        f"{logic.expiry_label(expiry)}. Their old dates can't be put back "
                        f"with Undo.")
            else:
                text = (f"The expiry date will change from "
                        f"{logic.expiry_label(self.batches[0].expiry)} to "
                        f"{logic.expiry_label(expiry)}.")
            if logic.is_expired_on(expiry, date.today()):
                text += " This stock will count as EXPIRED."
            parts.append(text)
        return "\n\n".join(parts + ["Save?"])
