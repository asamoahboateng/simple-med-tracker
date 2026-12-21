"""ui/set_stock.py - The "Set Stock" dialog (stock count: enter what is on the shelf)."""

from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QRadioButton, QSpinBox, QVBoxLayout, QWidget,
)

import db
import logic
from ui import theme
from ui.widgets import (
    SearchComboBox, ask_yes_no, dialog_header, make_date_edit, show_error, show_info,
    style_dialog_buttons, to_py_date,
)

MAX_QTY = 10_000_000
MAX_RADIO_BATCHES = 4        # more batches than this are listed in a dropdown


class SetStockDialog(QDialog):
    """
    Pick a medicine and one of its existing batches, and enter the stock counted on
    hand. Only the difference is saved (as a "Stock count" log entry), so it can be
    reversed. New medicines and batches are entered with Add Stock, not here.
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

        # The batches: radio buttons when there are few, otherwise a dropdown.
        self.batch_message = QLabel()
        self.batch_message.setWordWrap(True)
        self.batch_message.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        self.batch_radios = QWidget()
        self.radio_layout = QVBoxLayout(self.batch_radios)
        self.radio_layout.setContentsMargins(0, 0, 0, 0)
        self.radio_layout.setSpacing(4)
        self.radio_group = QButtonGroup(self)
        self.batch_combo = QComboBox()
        self.batch_combo.setPlaceholderText("Choose a batch")
        batch_box = QWidget()
        batch_layout = QVBoxLayout(batch_box)
        batch_layout.setContentsMargins(0, 0, 0, 0)
        for widget in (self.batch_message, self.batch_radios, self.batch_combo):
            batch_layout.addWidget(widget)

        self.qty_spin = QSpinBox()
        self.qty_spin.setRange(0, MAX_QTY)
        self.qty_spin.setGroupSeparatorShown(True)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Optional, e.g. Monthly stock take")
        self.note_edit.setMaxLength(150)

        form = QFormLayout()
        form.addRow("Date counted:", self.date_edit)
        form.addRow("Medicine:", self.medicine_combo)
        form.addRow("Batch:", batch_box)
        form.addRow("Quantity on hand:", self.qty_spin)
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
                                       "Enter the quantity counted on hand for a batch",
                                       "\u2713", theme.BLUE))
        layout.addLayout(form)
        layout.addWidget(compare)
        layout.addWidget(buttons)

        self.medicine_combo.editTextChanged.connect(self._medicine_changed)
        self.radio_group.buttonToggled.connect(self._update_compare)
        self.batch_combo.currentIndexChanged.connect(self._update_compare)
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

    # --- batches ------------------------------------------------------------
    def _current_medicine(self):
        name = self.medicine_combo.text()
        return logic.find_live_medicine(self.conn, name) if name else None

    def _medicine_changed(self, *_):
        """List the medicine's batches; a single batch is chosen automatically."""
        med = self._current_medicine()
        self.batches = logic.countable_batches(self.conn, med["name"]) if med else []
        use_radios = 0 < len(self.batches) <= MAX_RADIO_BATCHES

        for button in self.radio_group.buttons():
            self.radio_group.removeButton(button)
            self.radio_layout.removeWidget(button)
            button.hide()
            button.deleteLater()
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        for index, batch in enumerate(self.batches):
            text = self._batch_text(batch, med["unit"])
            if use_radios:
                button = QRadioButton(text.replace("&", "&&"))
                self.radio_group.addButton(button, index)
                self.radio_layout.addWidget(button)
            else:
                self.batch_combo.addItem(text)
        self.batch_combo.setCurrentIndex(-1)
        self.batch_combo.blockSignals(False)
        if len(self.batches) == 1:
            self.radio_group.button(0).setChecked(True)

        if med is not None:
            message = f"{med['name']} has no batches yet. Use Add Stock to enter one."
        elif self.medicine_combo.text():
            message = "Unknown medicine. Choose one from the list."
        else:
            message = "Select a medicine to see its batches."
        self.batch_message.setText(message)
        self.batch_message.setVisible(not self.batches)
        self.batch_radios.setVisible(use_radios)
        self.batch_combo.setVisible(len(self.batches) > MAX_RADIO_BATCHES)
        self._update_compare()
        self.adjustSize()

    @staticmethod
    def _batch_text(batch, unit: str) -> str:
        expired = "  -  EXPIRED" if logic.is_expired_on(batch.expiry, date.today()) else ""
        return (f"{batch.batch_no}  -  {logic.expiry_phrase(batch.expiry)}  -  "
                f"{batch.remaining:,} {unit} on record{expired}")

    def _selected_batch(self):
        index = (self.batch_combo.currentIndex() if len(self.batches) > MAX_RADIO_BATCHES
                 else self.radio_group.checkedId())
        return self.batches[index] if 0 <= index < len(self.batches) else None

    def _update_compare(self, *_):
        batch = self._selected_batch()
        counted = self.qty_spin.value()
        big = f"font-size: {theme.px(22)}px; font-weight: 700;"
        self.counted_value.setText(f"{counted:,}")
        self.counted_value.setStyleSheet(f"{big} color: {theme.BLUE};")
        self.record_value.setText(f"{batch.remaining:,}" if batch else "-")
        self.record_value.setStyleSheet(f"{big} color: {theme.TEXT};")
        change = counted - batch.remaining if batch else 0
        colour = theme.GREEN if change > 0 else theme.RED if change < 0 else theme.TEXT_MUTED
        sign = "+" if change > 0 else "\u2212"
        unit = self._current_medicine()["unit"] if batch else ""
        self.diff_value.setText(f"{sign}{abs(change):,} {unit}" if change
                                else "no change" if batch else "-")
        self.diff_value.setStyleSheet(f"{big} color: {colour};")

    # --- save ---------------------------------------------------------------
    def save(self):
        try:
            logic.require_text(self.medicine_combo.text(), "Medicine")
            med = self._current_medicine()
            if not self.batches:
                raise logic.ValidationError(self.batch_message.text())
            batch = self._selected_batch()
            if batch is None:
                raise logic.ValidationError("Choose the batch that was counted.")
            counted = self.qty_spin.value()
            change = counted - batch.remaining
            if change == 0:
                show_info(self, f"The count matches the record ({counted:,}). Nothing was changed.",
                          title="Stock matches")
                self.accept()
                return
            word = "ADD" if change > 0 else "REMOVE"
            if not ask_yes_no(
                    self,
                    f"Batch {batch.batch_no}: on record {batch.remaining:,}, counted {counted:,}.\n\n"
                    f"This will {word} {abs(change):,} {med['unit']} as a stock count entry.\n"
                    f"You can reverse it later with \"Undo this change\" in the Audit Log.\n\nSave?",
                    title="Set stock at hand", yes_text="Save", no_text="Go back"):
                return

            result = logic.set_stock(
                self.conn, to_py_date(self.date_edit.date()), med["name"], counted, batch.batch_no,
                note=self.note_edit.text(), entered_by=self.entered_by)
        except logic.ValidationError as exc:
            show_error(self, str(exc))
            return

        sign = "+" if result.change > 0 else "-"
        show_info(self, f"{result.medicine_name}, batch {result.batch_no}\n"
                        f"Was {result.previous:,}, now {result.counted:,} "
                        f"({sign}{abs(result.change):,})\n\n"
                        f"Total stock: {result.new_stock:,} {result.unit}", title="Stock set")
        self.accept()
