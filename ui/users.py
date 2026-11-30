"""ui/users.py - Users: approve new accounts, revoke or restore access, roles and passwords."""

from PySide6.QtCore import QRectF, QSettings, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QListView, QStackedWidget, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)

import auth
from ui import theme
from ui.models import GREY, STATUS_COLOURS, Column, RecordTableModel, TableProxy, make_table, use_pills
from ui.widgets import (
    Card, ask_yes_no, hint_label, make_button, page_header, page_layout, show_error, show_info,
    style_dialog_buttons,
)

USER_COLUMNS = [
    Column("full_name", "Name"),
    Column("username", "Username"),
    Column("role_name", "Role"),
    Column("status_name", "Status", "center"),
    Column("pin_text", "Sign-in code", "center"),
    Column("delete_text", "Can delete medicines", "center"),
    Column("created_at", "Registered"),
    Column("decided_by", "Approved / revoked by"),
    Column("decided_at", "On"),
]

CARD_WIDTH, CARD_HEIGHT = 280, 132


def _settings() -> QSettings:
    return QSettings("MedTracker", "MedTracker")


FILTERS = [("Everyone", None), ("Awaiting approval", auth.PENDING), ("Active", auth.ACTIVE),
           ("Revoked", auth.REVOKED)]


class PasswordDialog(QDialog):
    """Ask for a new password (or 6-digit code) twice, optionally with the current password."""

    def __init__(self, title: str, intro: str, parent=None, ask_current: bool = False,
                 code: bool = False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        self.current = QLineEdit()
        self.password = QLineEdit()
        self.confirm = QLineEdit()
        for edit in (self.current, self.password, self.confirm):
            edit.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText(f"{auth.PIN_LENGTH} digits, or leave empty to remove"
                                         if code else f"At least {auth.MIN_PASSWORD} characters")
        if code:
            for edit in (self.password, self.confirm):
                edit.setMaxLength(auth.PIN_LENGTH)
        form = QFormLayout()
        if ask_current:
            form.addRow("Your password:" if code else "Current password:", self.current)
        form.addRow("New code:" if code else "New password:", self.password)
        form.addRow("Confirm:", self.confirm)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        style_dialog_buttons(buttons)
        layout = QVBoxLayout(self)
        text = QLabel(intro)
        text.setWordWrap(True)
        layout.addWidget(text)
        layout.addLayout(form)
        layout.addWidget(buttons)


class UserCardDelegate(QStyledItemDelegate):
    """Draws one user as a card: initials, name, username, role, status pill and permissions."""

    def __init__(self, row_for, parent=None):
        super().__init__(parent)
        self.row_for = row_for          # index -> the user's row dict

    def sizeHint(self, option, index):
        return QSize(theme.px(CARD_WIDTH), theme.px(CARD_HEIGHT))

    def paint(self, painter: QPainter, option, index):
        row = self.row_for(index)
        selected = bool(option.state & QStyle.State_Selected)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        card = QRectF(option.rect).adjusted(4, 4, -4, -4)
        painter.setPen(QPen(QColor(theme.ACCENT if selected else theme.BORDER), 2 if selected else 1))
        fill = QColor(theme.ACCENT if selected else theme.SURFACE)
        if selected:
            fill.setAlphaF(0.08)
        painter.setBrush(fill)
        painter.drawRoundedRect(card, 10, 10)

        pad = theme.px(14)
        size = theme.px(44)
        avatar = QRectF(card.x() + pad, card.y() + pad, size, size)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(theme.ACCENT))
        painter.drawEllipse(avatar)
        initials = "".join(part[0] for part in row["full_name"].split()[:2]).upper() or "?"
        font = QFont(option.font)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("white"))
        painter.drawText(avatar, Qt.AlignCenter, initials)

        left = avatar.right() + theme.px(12)
        width = card.right() - pad - left
        metrics = painter.fontMetrics()
        line = metrics.height() + 2
        painter.setPen(QColor(theme.TEXT))
        painter.drawText(QRectF(left, avatar.y(), width, line), Qt.AlignLeft | Qt.AlignVCenter,
                         metrics.elidedText(row["full_name"], Qt.ElideRight, int(width)))
        font.setBold(False)
        painter.setFont(font)
        painter.setPen(QColor(theme.TEXT_MUTED))
        painter.drawText(QRectF(left, avatar.y() + line, width, line), Qt.AlignLeft | Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(f"@{row['username']} · {row['role_name']}",
                                                          Qt.ElideRight, int(width)))

        small = QFont(option.font)
        small.setPointSizeF(max(small.pointSizeF() - 1.5, 8))
        small.setBold(True)
        painter.setFont(small)
        metrics = painter.fontMetrics()
        colours = STATUS_COLOURS.get(row["status_name"]) or GREY
        height = metrics.height() + 6
        pill = QRectF(card.x() + pad, avatar.bottom() + theme.px(12),
                      metrics.horizontalAdvance(row["status_name"]) + 20, height)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(colours[0]))
        painter.drawRoundedRect(pill, height / 2, height / 2)
        painter.setPen(QColor(colours[1]))
        painter.drawText(pill, Qt.AlignCenter, row["status_name"])

        small.setBold(False)
        painter.setFont(small)
        painter.setPen(QColor(theme.TEXT_MUTED))
        details = f"Sign-in code: {row['pin_text']}   Can delete: {row['delete_text']}"
        painter.drawText(QRectF(card.x() + pad, pill.bottom() + 4, card.width() - 2 * pad, height),
                         Qt.AlignLeft | Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(details, Qt.ElideRight,
                                                          int(card.width() - 2 * pad)))
        painter.restore()


class UsersPage(QWidget):
    data_changed = Signal()

    def __init__(self, conn, user: auth.User, parent=None):
        super().__init__(parent)
        self.conn = conn
        self.user = user

        self.model = RecordTableModel(USER_COLUMNS)
        self.proxy = TableProxy()
        self.filter = QComboBox()
        for label, status in FILTERS:
            self.filter.addItem(label, status)
        self.proxy.filter_fn = lambda row: (self.filter.currentData() is None
                                            or row["status"] == self.filter.currentData())
        self.filter.currentIndexChanged.connect(self._refilter)
        self.view = make_table(self.model, self.proxy)
        self.view.setObjectName("usersTable")
        use_pills(self.view, USER_COLUMNS, "status_name")
        self.view.selectionModel().selectionChanged.connect(self._update_buttons)
        self.view.doubleClicked.connect(lambda _index: self.approve())

        # The same users as cards, sharing the table's selection so the buttons work in both.
        self.cards = QListView()
        self.cards.setObjectName("usersCards")
        self.cards.setViewMode(QListView.IconMode)
        self.cards.setResizeMode(QListView.Adjust)
        self.cards.setMovement(QListView.Static)
        self.cards.setUniformItemSizes(True)
        self.cards.setSpacing(4)
        self.cards.setModel(self.proxy)
        self.cards.setSelectionModel(self.view.selectionModel())
        self.cards.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.cards.setSelectionMode(QAbstractItemView.SingleSelection)
        self.cards.setItemDelegate(UserCardDelegate(
            lambda index: self.model.row_dict(self.proxy.mapToSource(index).row()), self.cards))
        self.cards.doubleClicked.connect(lambda _index: self.approve())
        self.stack = QStackedWidget()
        self.stack.addWidget(self.cards)
        self.stack.addWidget(self.view)
        self.view_btn = make_button("")
        self.view_btn.clicked.connect(lambda: self._show_view(
            "cards" if self.stack.currentWidget() is self.view else "list"))
        self._show_view(_settings().value("users/view", "cards"), remember=False)

        self.approve_btn = make_button("Approve", "primary")
        self.revoke_btn = make_button("Revoke access", "danger")
        self.role_btn = make_button("Make user admin")
        self.delete_btn = make_button("Allow deleting medicines")
        self.delete_btn.setToolTip("Only medicines with no stock and nothing in the log can be "
                                   "deleted. The superadmin can always delete them.")
        self.delete_btn.clicked.connect(self.toggle_delete_permission)
        self.password_btn = make_button("Set new password")
        self.pin_btn = make_button("Remove sign-in code")
        self.pin_btn.setToolTip("Use this if someone else may know their 6-digit code. "
                                "They can still sign in with their password.")
        self.pin_btn.clicked.connect(self.remove_pin)
        self.approve_btn.clicked.connect(self.approve)
        self.revoke_btn.clicked.connect(self.revoke)
        self.role_btn.clicked.connect(self.toggle_role)
        self.password_btn.clicked.connect(self.set_password)
        self.role_btn.setVisible(user.role == auth.SUPERADMIN)
        self.delete_btn.setVisible(user.role == auth.SUPERADMIN)

        card = Card("Accounts")
        if user.role == auth.USERADMIN:
            note = hint_label("   As a user admin you can manage regular users. "
                              "Only the superadmin can change administrators.")
            note.setWordWrap(False)
            card.header.insertWidget(1, note)
        card.header.addWidget(self.filter)
        card.header.addWidget(self.view_btn)
        card.body.addWidget(self.stack)
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 4, 0, 0)
        for button in (self.approve_btn, self.revoke_btn, self.role_btn, self.delete_btn,
                       self.password_btn, self.pin_btn):
            bar.addWidget(button)
        bar.addStretch()
        card.body.addLayout(bar)

        self.header = page_header("Users", "")
        layout = page_layout(self)
        layout.addWidget(self.header)
        layout.addWidget(card, 1)
        self._update_buttons()

    def _show_view(self, which: str, remember: bool = True):
        """Show the users as "cards" or as a "list" (the table); the button offers the other."""
        list_view = which == "list"
        self.stack.setCurrentWidget(self.view if list_view else self.cards)
        self.view_btn.setText("▦  Card view" if list_view else "☰  List view")
        if remember:
            _settings().setValue("users/view", "list" if list_view else "cards")

    # --- data ------------------------------------------------------------------
    def refresh(self):
        rows = auth.user_rows(self.conn)
        self.model.set_rows(rows)
        pending = sum(r["status"] == auth.PENDING for r in rows)
        self.header.subtitle_label.setText(
            (f"{pending} account{'s' if pending != 1 else ''} awaiting approval. "
             if pending else "") + "Approve new accounts and manage who can use MedTracker.")
        self._update_buttons()

    def _refilter(self):
        self.proxy.refilter()
        self._update_buttons()

    def _selected(self) -> dict | None:
        rows = self.view.selectionModel().selectedRows()
        if not rows:
            return None
        return self.model.row_dict(self.proxy.mapToSource(rows[0]).row())

    def _update_buttons(self, *_):
        row = self._selected()
        manageable = row is not None and auth.can_manage(self.user, row)
        status = row["status"] if row else None
        self.approve_btn.setText("Restore access" if status == auth.REVOKED else "Approve")
        self.approve_btn.setEnabled(manageable and status in (auth.PENDING, auth.REVOKED))
        self.revoke_btn.setEnabled(manageable and status in (auth.PENDING, auth.ACTIVE))
        self.password_btn.setEnabled(manageable)
        self.pin_btn.setEnabled(manageable and row["has_pin"])
        self.role_btn.setEnabled(manageable and status == auth.ACTIVE)
        self.role_btn.setText("Make regular user" if row and row["role"] == auth.USERADMIN
                              else "Make user admin")
        self.delete_btn.setEnabled(manageable and status == auth.ACTIVE)
        self.delete_btn.setText("Stop deleting medicines" if row and row["can_delete"]
                                else "Allow deleting medicines")

    def _done(self):
        self.refresh()
        self.data_changed.emit()

    # --- actions ---------------------------------------------------------------
    def approve(self):
        row = self._selected()
        if row is None or row["status"] == auth.ACTIVE or not auth.can_manage(self.user, row):
            return
        try:
            auth.approve(self.conn, self.user, row["id"])
        except auth.AuthError as exc:
            show_error(self, str(exc))
            return
        self._done()

    def revoke(self):
        row = self._selected()
        if row is None:
            return
        if not ask_yes_no(self, f"Revoke access for {row['full_name']} ({row['username']})?\n\n"
                                f"They won't be able to sign in until access is restored. "
                                f"Their past entries are kept.",
                          title="Revoke access", yes_text="Revoke access", no_text="Cancel"):
            return
        try:
            auth.revoke(self.conn, self.user, row["id"])
        except auth.AuthError as exc:
            show_error(self, str(exc))
            return
        self._done()

    def toggle_role(self):
        row = self._selected()
        if row is None:
            return
        new_role = auth.USER if row["role"] == auth.USERADMIN else auth.USERADMIN
        try:
            auth.set_role(self.conn, self.user, row["id"], new_role)
        except auth.AuthError as exc:
            show_error(self, str(exc))
            return
        self._done()

    def toggle_delete_permission(self):
        row = self._selected()
        if row is None:
            return
        try:
            auth.set_delete_permission(self.conn, self.user, row["id"], not row["can_delete"])
        except auth.AuthError as exc:
            show_error(self, str(exc))
            return
        self._done()

    def remove_pin(self):
        row = self._selected()
        if row is None or not ask_yes_no(
                self, f"Remove the 6-digit sign-in code for {row['full_name']}?\n\n"
                      f"They can still sign in with their password and set a new code.",
                title="Remove sign-in code", yes_text="Remove code", no_text="Cancel"):
            return
        try:
            auth.remove_pin(self.conn, self.user, row["id"])
        except auth.AuthError as exc:
            show_error(self, str(exc))
            return
        self._done()

    def set_password(self):
        row = self._selected()
        if row is None:
            return
        dialog = PasswordDialog("Set new password",
                                f"Choose a new password for {row['full_name']} and tell them "
                                f"what it is. They can change it after signing in.", self)
        while dialog.exec():
            try:
                auth.set_password(self.conn, self.user, row["id"], dialog.password.text(),
                                  dialog.confirm.text())
            except auth.AuthError as exc:
                show_error(self, str(exc))
                continue
            show_info(self, f"The password for {row['full_name']} was changed.",
                      title="Password changed")
            return
