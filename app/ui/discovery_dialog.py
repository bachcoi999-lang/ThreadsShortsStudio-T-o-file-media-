from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.models import DiscoveredPost

COL_AUTHOR, COL_LIKES, COL_PREVIEW, COL_URL = range(4)
HEADERS = ["Tác giả", "Lượt thích", "Nội dung xem trước", "URL"]


class DiscoveryDialog(QDialog):
    """Cho người dùng chọn 1 bài đăng trong danh sách đã khám phá."""

    def __init__(self, posts: list[DiscoveredPost], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Khám phá bài đăng")
        self.resize(980, 560)

        self._posts = list(posts)
        self._selected: DiscoveredPost | None = None

        self._search = QLineEdit()
        self._search.setPlaceholderText("Tìm nhanh theo tác giả, nội dung hoặc URL...")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._apply_filter)

        self._count_label = QLabel()
        self._count_label.setStyleSheet("color: #7A828E;")

        self._table = QTableWidget(0, len(HEADERS))
        self._table.setHorizontalHeaderLabels(HEADERS)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setAlternatingRowColors(True)
        self._table.setWordWrap(False)
        self._table.verticalHeader().setVisible(False)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(COL_AUTHOR, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COL_LIKES, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COL_PREVIEW, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_URL, QHeaderView.ResizeMode.Interactive)
        self._table.setColumnWidth(COL_URL, 260)
        self._table.itemSelectionChanged.connect(self._update_buttons)
        self._table.cellDoubleClicked.connect(lambda _r, _c: self._accept_selection())

        self._choose_btn = QPushButton("Chọn bài này")
        self._choose_btn.setDefault(True)
        self._choose_btn.setEnabled(False)
        self._choose_btn.clicked.connect(self._accept_selection)
        close_btn = QPushButton("Đóng")
        close_btn.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(self._count_label)
        buttons.addStretch(1)
        buttons.addWidget(self._choose_btn)
        buttons.addWidget(close_btn)

        layout = QVBoxLayout(self)
        layout.addWidget(self._search)
        layout.addWidget(self._table, 1)
        layout.addLayout(buttons)

        self._populate()
        self._apply_filter()

    def selected_post(self) -> DiscoveredPost | None:
        """Bài người dùng đã xác nhận chọn (None nếu đóng hộp thoại mà không chọn)."""
        return self._selected

    def _populate(self) -> None:
        self._table.setSortingEnabled(False)
        self._table.setRowCount(len(self._posts))
        for row, post in enumerate(self._posts):
            preview = " ".join((post.preview_text or "").split())

            author = QTableWidgetItem(post.author)
            author.setData(Qt.ItemDataRole.UserRole, row)
            likes = QTableWidgetItem()
            likes.setData(Qt.ItemDataRole.DisplayRole, int(post.likes))
            likes.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            text = QTableWidgetItem(preview)
            text.setToolTip(post.preview_text or "")
            url = QTableWidgetItem(post.post_url)
            url.setToolTip(post.post_url)

            self._table.setItem(row, COL_AUTHOR, author)
            self._table.setItem(row, COL_LIKES, likes)
            self._table.setItem(row, COL_PREVIEW, text)
            self._table.setItem(row, COL_URL, url)
        self._table.setSortingEnabled(True)
        self._table.sortByColumn(COL_LIKES, Qt.SortOrder.DescendingOrder)

    def _apply_filter(self) -> None:
        keyword = self._search.text().strip().lower()
        visible = 0
        for row in range(self._table.rowCount()):
            match = not keyword
            if not match:
                for col in range(self._table.columnCount()):
                    cell = self._table.item(row, col)
                    if cell is not None and keyword in cell.text().lower():
                        match = True
                        break
            self._table.setRowHidden(row, not match)
            if match:
                visible += 1
        current = self._table.currentRow()
        if current >= 0 and self._table.isRowHidden(current):
            self._table.clearSelection()
            self._table.setCurrentCell(-1, -1)
        self._count_label.setText(f"Hiển thị {visible}/{len(self._posts)} bài")
        self._update_buttons()

    def _current_post(self) -> DiscoveredPost | None:
        rows = self._table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        if self._table.isRowHidden(row):
            return None
        author_cell = self._table.item(row, COL_AUTHOR)
        if author_cell is None:
            return None
        index = author_cell.data(Qt.ItemDataRole.UserRole)
        if isinstance(index, int) and 0 <= index < len(self._posts):
            return self._posts[index]
        return None

    def _update_buttons(self) -> None:
        self._choose_btn.setEnabled(self._current_post() is not None)

    def _accept_selection(self) -> None:
        post = self._current_post()
        if post is None:
            return
        self._selected = post
        self.accept()
