from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.models import ItemStatus, StoryProject

STATUS_TEXT: dict[ItemStatus, str] = {
    ItemStatus.PENDING: "Chưa xử lý",
    ItemStatus.PROCESSING: "Đang xử lý",
    ItemStatus.DONE: "Hoàn thành",
    ItemStatus.ERROR: "Có lỗi",
}

STATUS_COLOR: dict[ItemStatus, str] = {
    ItemStatus.PENDING: "#7A828E",
    ItemStatus.PROCESSING: "#2F6FEB",
    ItemStatus.DONE: "#2E9A55",
    ItemStatus.ERROR: "#D6453D",
}


def _coerce_status(value: object) -> ItemStatus:
    try:
        return ItemStatus(value)
    except ValueError:
        return ItemStatus.PENDING


class _ItemRow(QWidget):
    """Một dòng: tên mục bên trái, trạng thái (có màu) bên phải."""

    def __init__(self, label: str, status: object, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        self._name = QLabel(label)
        self._name.setStyleSheet("font-weight: 600; color: #1F2328;")
        self._status = QLabel()
        self._status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._name, 1)
        layout.addWidget(self._status)
        self.set_status(status)

    def set_status(self, status: object) -> None:
        st = _coerce_status(status)
        self._status.setText(STATUS_TEXT[st])
        self._status.setStyleSheet(f"color: {STATUS_COLOR[st]};")


class ItemListPanel(QWidget):
    """Danh sách 6 mục (Post, Comment 01..05) kèm trạng thái."""

    item_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project: StoryProject | None = None

        title = QLabel("Các mục")
        title.setStyleSheet("font-weight: 700; font-size: 11pt; color: #1F2328;")

        self._list = QListWidget()
        self._list.setStyleSheet(
            "QListWidget { background: #FFFFFF; border: 1px solid #D0D5DD; border-radius: 6px; }"
            "QListWidget::item { border-bottom: 1px solid #EEF0F3; }"
            "QListWidget::item:selected { background: #E6EEFF; }"
        )
        self._list.currentItemChanged.connect(self._on_current_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 4, 8)
        layout.addWidget(title)
        layout.addWidget(self._list, 1)

    def set_project(self, project: StoryProject) -> None:
        """Nạp lại danh sách. Giữ nguyên mục đang chọn (nếu còn) và KHÔNG phát signal."""
        previous_id = self.current_item_id()
        self._project = project

        self._list.blockSignals(True)
        self._list.clear()
        restore_row = -1
        for row, item in enumerate(project.items):
            list_item = QListWidgetItem()
            list_item.setData(Qt.ItemDataRole.UserRole, item.item_id)
            widget = _ItemRow(item.label, item.status)
            list_item.setSizeHint(QSize(0, widget.sizeHint().height() + 4))
            self._list.addItem(list_item)
            self._list.setItemWidget(list_item, widget)
            if previous_id is not None and item.item_id == previous_id:
                restore_row = row
        if restore_row >= 0:
            self._list.setCurrentRow(restore_row)
        self._list.blockSignals(False)

    def select_item(self, item_id: str) -> None:
        """Chọn mục theo item_id và luôn phát `item_selected` (kể cả khi đã chọn sẵn)."""
        for row in range(self._list.count()):
            if self._list.item(row).data(Qt.ItemDataRole.UserRole) == item_id:
                self._list.blockSignals(True)
                self._list.setCurrentRow(row)
                self._list.blockSignals(False)
                self.item_selected.emit(item_id)
                return

    def current_item_id(self) -> str | None:
        current = self._list.currentItem()
        if current is None:
            return None
        return current.data(Qt.ItemDataRole.UserRole)

    def _on_current_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if current is None:
            return
        item_id = current.data(Qt.ItemDataRole.UserRole)
        if item_id:
            self.item_selected.emit(item_id)
