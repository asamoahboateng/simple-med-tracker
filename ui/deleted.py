"""
ui/deleted.py - Deleted Medicines: medicines that were deleted (soft delete), with their log.
A medicine can be restored from here, with all its batches and log as they were.
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QSplitter, QStackedWidget, QWidget

import logic
from ui import theme
from ui.log import LOG_COLUMNS
from ui.models import Column, RecordTableModel, TableProxy, int_fmt, make_table, use_pills
from ui.widgets import (
    Card, ask_yes_no, focus_key, hint_label, make_button, page_header, page_layout, show_error,
    show_info,
)

DELETED_COLUMNS = [
    Column("name", "Medicine"),
    Column("unit", "Unit"),
    Column("stock", "Stock", "right", int_fmt),
    Column("deleted_at", "Deleted"),
    Column("deleted_by", "Deleted by"),
    Column("note", "Note"),
]
# The log of one medicine: no Medicine column, read-only.
DELETED_LOG_COLUMNS = [Column(c.key, c.header, c.align, c.fmt) for c in LOG_COLUMNS
                       if c.key != "medicine"]


class DeletedMedicinesPage(QWidget):
    data_changed = Signal()

    def __init__(self, conn, parent=None, can_restore=lambda: False):
        super().__init__(parent)
        self.conn = conn
        self.can_restore = can_restore   # same permission as deleting medicines (asked fresh)

        self.model = RecordTableModel(DELETED_COLUMNS)
        self.proxy = TableProxy()
        self.view = make_table(self.model, self.proxy)
        self.view.setEditTriggers(self.view.EditTrigger.NoEditTriggers)
        self.view.setAccessibleName("Deleted medicines")
        self.count_label = hint_label("")
        self.restore_btn = make_button("Restore medicine", "primary", icon_text="↶")
        self.restore_btn.setToolTip("Bring the selected medicine back, with its batches and log")
        self.restore_btn.setEnabled(False)

        list_card = Card("Deleted medicines")
        list_card.header.addWidget(self.restore_btn)
        list_card.body.addWidget(self.view, 1)
        list_card.body.addWidget(self.count_label)

        self.log_model = RecordTableModel(DELETED_LOG_COLUMNS)
        self.log_view = make_table(self.log_model, TableProxy())
        self.log_view.setEditTriggers(self.log_view.EditTrigger.NoEditTriggers)
        self.log_view.setAccessibleName("Log entries")
        use_pills(self.log_view, DELETED_LOG_COLUMNS, "type")
        self.log_card = Card("Log")
        self.log_card.body.addWidget(self.log_view)

        empty = QLabel("Click a deleted medicine to see its log.")
        empty.setAlignment(Qt.AlignCenter)
        empty.setWordWrap(True)
        empty.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: {theme.px(15)}px;")
        self.right = QStackedWidget()
        self.right.addWidget(empty)
        self.right.addWidget(self.log_card)

        splitter = QSplitter(Qt.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(list_card)
        splitter.addWidget(self.right)
        splitter.setSizes([300, 500])

        layout = page_layout(self)
        layout.addWidget(page_header(
            "Deleted Medicines",
            "Hidden from stock, search, the log and reports until restored"))
        layout.addWidget(splitter, 1)

        self.view.selectionModel().currentRowChanged.connect(self._chosen)
        self.view.doubleClicked.connect(lambda _index: self.log_view.setFocus(Qt.OtherFocusReason))
        self.restore_btn.clicked.connect(self.restore)
        focus_key(self, "Alt+M", self.view)
        focus_key(self, "Alt+L", self.log_view)

    def refresh(self):
        self.model.set_rows(logic.deleted_medicine_rows(self.conn))
        count = self.model.rowCount()
        self.count_label.setText(f"{count:,} deleted medicine{'s' if count != 1 else ''}")
        self._show(None)

    def _selected(self) -> dict | None:
        index = self.view.currentIndex()
        if not index.isValid():
            return None
        return self.model.row_dict(self.proxy.mapToSource(index).row())

    def _chosen(self, *_):
        row = self._selected()
        self._show(row)

    def _show(self, row: dict | None):
        self.restore_btn.setEnabled(row is not None and self.can_restore())
        if not self.can_restore():
            self.restore_btn.setToolTip("Only those allowed to delete medicines can restore them")
        if row is None:
            self.right.setCurrentIndex(0)
            return
        log = logic.medicine_log(self.conn, row["id"])
        self.log_model.set_rows(log)
        self.log_card.title_label.setText(f"Log of {row['name']} ({len(log):,})")
        self.right.setCurrentIndex(1)

    def restore(self):
        row = self._selected()
        if row is None:
            return
        if not self.can_restore():
            show_error(self, "You don't have permission to restore medicines.")
            return
        if not ask_yes_no(self, f"Restore '{row['name']}'?\n\nIt comes back in stock, search, "
                          f"the log and reports, with all its batches and log entries.",
                          title="Restore medicine", yes_text="Restore", no_text="Cancel"):
            return
        try:
            name = logic.restore_medicine(self.conn, row["id"])
        except logic.ValidationError as exc:
            show_error(self, str(exc))
            return
        show_info(self, f"'{name}' was restored.", title="Medicine restored")
        self.data_changed.emit()
