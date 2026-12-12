from __future__ import annotations

import math
import logging
import random
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.config import SETTINGS_PATH, load_settings, save_settings
from app.core.project_manager import ProjectManager
from app.core.rvc_postprocess import (
    RvcManager,
    config_from_settings,
    rvc_process_files,
)
from app.core.rvc_client import list_indexes, list_models
from app.core.text_normalizer import NormalizationResult, TextNormalizer
from app.core.tts_engine import EdgeTTSEngine, TTSEngine, TTSCancelledError, VoiceInfo
from app.core.threads_service import (
    PostFetchResult,
    ThreadsAuthRequiredError,
    ThreadsNotFoundError,
    ThreadsService,
    select_weighted_comments,
)
from app.models import (
    AppSettings,
    CommentCandidate,
    ContentItem,
    DiscoveredPost,
    ItemStatus,
    StoryProject,
    VoiceConfig,
)
from app.ui.discovery_dialog import DiscoveryDialog
from app.ui.editor_panel import EditorPanel
from app.ui.item_list_panel import ItemListPanel
from app.ui.threads_worker import ThreadsTaskThread

WANTED_COMMENTS = 5
logger = logging.getLogger(__name__)


def normalize_threads_url(text: str) -> str | None:
    """Trả về URL hợp lệ của bài Threads, hoặc None nếu link không đúng dạng."""
    url = (text or "").strip()
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    lowered = url.lower()
    if ("threads.com" in lowered or "threads.net" in lowered) and "/post/" in lowered:
        return url
    return None


class ThreadsAccountDialog(QDialog):
    """Hộp thoại gọn hiện trạng thái phiên và 3 hành động tài khoản Threads."""

    LOGIN = "login"
    CHECK = "check"
    LOGOUT = "logout"

    def __init__(self, has_profile: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Tài khoản Threads")
        self.action: str | None = None

        if has_profile:
            status = QLabel("Phiên: ĐÃ có hồ sơ đăng nhập lưu sẵn (chưa chắc còn hiệu lực).")
            status.setStyleSheet("color: #2E9A55; font-weight: 600;")
        else:
            status = QLabel("Phiên: CHƯA có hồ sơ đăng nhập.")
            status.setStyleSheet("color: #D6453D; font-weight: 600;")
        status.setWordWrap(True)

        login_btn = QPushButton("Mở trình duyệt đăng nhập")
        check_btn = QPushButton("Kiểm tra phiên hiện tại")
        logout_btn = QPushButton("Đăng xuất && Xóa phiên")
        close_btn = QPushButton("Đóng")
        check_btn.setEnabled(has_profile)
        logout_btn.setEnabled(has_profile)

        login_btn.clicked.connect(lambda: self._choose(self.LOGIN))
        check_btn.clicked.connect(lambda: self._choose(self.CHECK))
        logout_btn.clicked.connect(lambda: self._choose(self.LOGOUT))
        close_btn.clicked.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(status)
        layout.addWidget(login_btn)
        layout.addWidget(check_btn)
        layout.addWidget(logout_btn)
        layout.addWidget(close_btn)
        self.setMinimumWidth(380)

    def _choose(self, action: str) -> None:
        self.action = action
        self.accept()


class MainWindow(QMainWindow):
    _tts_progress = Signal(int, int, str)
    _rvc_state_changed = Signal(str)
    _rvc_status_changed = Signal(str)
    _rvc_progress = Signal(int, int, str)

    def __init__(
        self,
        project_manager: ProjectManager | None = None,
        settings_path: Path | None = None,
        threads_service: ThreadsService | None = None,
        tts_engine: TTSEngine | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Threads Shorts Studio")
        self.resize(1280, 800)

        self._pm = project_manager or ProjectManager()
        self._threads = threads_service if threads_service is not None else ThreadsService()
        self._tts: TTSEngine = tts_engine if tts_engine is not None else EdgeTTSEngine()
        self._settings_path = Path(settings_path) if settings_path is not None else SETTINGS_PATH
        self._settings: AppSettings = load_settings(self._settings_path)
        self._rvc_manager = RvcManager()
        self._project: StoryProject | None = None

        self._busy = False
        self._task_thread: ThreadsTaskThread | None = None
        self._voice_thread: ThreadsTaskThread | None = None
        self._voice_cancel_event: threading.Event | None = None
        self._on_task_success: Callable[[Any], None] | None = None
        self._on_task_error: Callable[[Exception], None] | None = None
        self._close_when_idle = False
        self._rvc_shutdown_done = False
        self._rvc_shutdown_thread: ThreadsTaskThread | None = None
        self._rvc_log_handler: logging.FileHandler | None = None
        self._rvc_lifecycle_queue: list[Callable[[], Any]] = []
        self._rvc_lifecycle_thread: ThreadsTaskThread | None = None
        self._rvc_lifecycle_pending = False
        self._rvc_close_requested = False
        self._rvc_models: list[str] = []
        self._rvc_indexes: list[str] = []

        self._lockable: list[QWidget] = []
        self._build_ui()
        self._tts_progress.connect(self._on_tts_progress)
        self._rvc_state_changed.connect(self._on_rvc_state_changed)
        self._rvc_status_changed.connect(self.statusBar().showMessage)
        self._rvc_progress.connect(self._on_rvc_progress)
        self._editor.set_rvc_enabled(self._settings.rvc_enabled)
        self._editor.set_rvc_state(self._rvc_manager.state)
        self._refresh_rvc_assets()
        self._editor.set_lead_in_enabled(self._settings.prepend_lead_in)
        self._init_story()
        self._init_voices(sync_only=(tts_engine is not None))

    @property
    def project(self) -> StoryProject | None:
        return self._project

    @property
    def item_list_panel(self) -> ItemListPanel:
        return self._item_list

    @property
    def editor_panel(self) -> EditorPanel:
        return self._editor

    @property
    def is_busy(self) -> bool:
        return self._busy

    def _build_ui(self) -> None:
        self._story_combo = QComboBox()
        self._story_combo.setMinimumWidth(220)
        self._story_combo.activated.connect(self._on_story_activated)
        self._new_story_btn = QPushButton("Tạo Story mới")
        self._new_story_btn.clicked.connect(self._on_new_story)
        self._delete_story_btn = QPushButton("Xóa Story")
        self._delete_story_btn.clicked.connect(self._on_delete_story)
        self._restore_story_btn = QPushButton("Khôi phục Story")
        self._restore_story_btn.clicked.connect(self._on_restore_story)
        story_box = QGroupBox("Story")
        story_layout = QHBoxLayout(story_box)
        story_layout.addWidget(self._story_combo)
        story_layout.addWidget(self._new_story_btn)
        story_layout.addWidget(self._delete_story_btn)
        story_layout.addWidget(self._restore_story_btn)

        self._account_btn = QPushButton("Tài khoản Threads")
        self._account_btn.clicked.connect(self._on_threads_account)
        self._url_btn = QPushButton("Nhập URL")
        self._url_btn.clicked.connect(self._on_enter_url)
        self._discover_btn = QPushButton("Khám phá bài đăng")
        self._discover_btn.clicked.connect(self._on_discover)
        threads_box = QGroupBox("Threads")
        threads_layout = QHBoxLayout(threads_box)
        for btn in (self._account_btn, self._url_btn, self._discover_btn):
            threads_layout.addWidget(btn)

        self._normalize_btn = QPushButton("Chuẩn hóa văn bản")
        self._normalize_btn.clicked.connect(self._on_normalize_texts)
        self._mp3_btn = QPushButton("Tạo 6 MP3")
        self._mp3_btn.clicked.connect(self._on_generate_all_audio)
        self._cancel_audio_btn = QPushButton("Hủy tạo MP3")
        self._cancel_audio_btn.clicked.connect(self._cancel_audio_generation)
        self._cancel_audio_btn.setVisible(False)
        self._audio_progress = QProgressBar()
        self._audio_progress.setRange(0, 1)
        self._audio_progress.setValue(0)
        self._audio_progress.setFormat("%v/%m MP3")
        self._audio_progress.setMinimumWidth(130)
        self._audio_progress.setVisible(False)
        batch_box = QGroupBox("Xử lý hàng loạt")
        batch_layout = QHBoxLayout(batch_box)
        batch_layout.addWidget(self._normalize_btn)
        batch_layout.addWidget(self._mp3_btn)
        batch_layout.addWidget(self._audio_progress)
        batch_layout.addWidget(self._cancel_audio_btn)

        self._choose_dir_btn = QPushButton("Chọn thư mục Edit...")
        self._choose_dir_btn.clicked.connect(self._choose_edit_dir)
        self._export_btn = QPushButton("Save to Edit / Export Edit Files")
        self._export_btn.clicked.connect(self._export_to_edit)
        export_box = QGroupBox("Xuất dữ liệu")
        export_layout = QHBoxLayout(export_box)
        export_layout.addWidget(self._choose_dir_btn)
        export_layout.addWidget(self._export_btn)

        self._lockable = [
            self._story_combo,
            self._new_story_btn,
            self._delete_story_btn,
            self._restore_story_btn,
            self._account_btn,
            self._url_btn,
            self._discover_btn,
            self._normalize_btn,
            self._mp3_btn,
            self._choose_dir_btn,
            self._export_btn,
        ]

        top_row1 = QHBoxLayout()
        top_row1.addWidget(story_box)
        top_row1.addWidget(threads_box)
        top_row1.addStretch(1)
        top_row2 = QHBoxLayout()
        top_row2.addWidget(batch_box)
        top_row2.addWidget(export_box)
        top_row2.addStretch(1)

        self._item_list = ItemListPanel()
        self._item_list.setMinimumWidth(220)
        self._item_list.item_selected.connect(self._on_item_selected)

        self._editor = EditorPanel(self._pm)
        self._editor.item_changed.connect(self._on_item_changed)
        self._editor.retake_image_requested.connect(self._on_retake_image)
        self._editor.swap_comment_requested.connect(self._on_swap_comment)
        self._editor.regenerate_audio_requested.connect(self._on_regenerate_audio)
        self._editor.lead_in_changed.connect(self._on_lead_in_changed)
        self._editor.apply_voice_all_requested.connect(self._on_apply_voice_all)
        self._editor.reset_voice_default_requested.connect(self._on_reset_voice_default)
        self._editor.save_voice_preset_requested.connect(self._on_save_voice_preset)
        self._editor.apply_voice_preset_requested.connect(self._on_apply_voice_preset)
        self._editor.delete_voice_preset_requested.connect(self._on_delete_voice_preset)
        self._editor.rvc_enabled_changed.connect(self._on_rvc_enabled_changed)
        self._editor.rvc_model_changed.connect(self._on_rvc_model_changed)
        self._editor.rvc_index_changed.connect(self._on_rvc_index_changed)
        self._editor.rvc_transpose_changed.connect(self._on_rvc_transpose_changed)
        self._editor.rvc_assets_refresh_requested.connect(self._refresh_rvc_assets)
        self._editor.set_voice_presets(self._settings.voice_presets)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._item_list)
        splitter.addWidget(self._editor)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([250, 1030])
        splitter.setChildrenCollapsible(False)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 4)
        layout.addLayout(top_row1)
        layout.addLayout(top_row2)
        layout.addWidget(splitter, 1)
        self.setCentralWidget(central)

        self._edit_dir_label = QLabel()
        self.statusBar().addPermanentWidget(self._edit_dir_label)
        self._update_edit_dir_label()

    def _save_settings(self) -> None:
        try:
            save_settings(self._settings, self._settings_path)
        except (OSError, TypeError, ValueError) as exc:
            self.statusBar().showMessage(f"Không lưu được cài đặt: {exc}", 8000)

    def start_rvc_if_enabled(self) -> None:
        """Được gọi sau khi cửa sổ hiện; khởi động RVC ngoài UI thread."""
        if self._settings.rvc_enabled:
            self._queue_rvc_ensure()

    def _refresh_rvc_assets(self) -> None:
        self._rvc_models = list_models(self._settings.rvc_root)
        self._rvc_indexes = list_indexes(self._settings.rvc_root)
        self._editor.set_rvc_assets(
            self._rvc_models,
            self._rvc_indexes,
            self._settings.rvc_model,
            self._settings.rvc_index,
            self._settings.rvc_transpose,
        )

    def _store_rvc_profile(self, model: str) -> None:
        if not model:
            return
        self._settings.rvc_profiles[model] = {
            "index": self._settings.rvc_index,
            "transpose": self._settings.rvc_transpose,
        }

    def _on_rvc_model_changed(self, model: str) -> None:
        if not model or model == self._settings.rvc_model:
            return
        self._store_rvc_profile(self._settings.rvc_model)
        profile = self._settings.rvc_profiles.get(model, {})
        self._settings.rvc_model = model
        self._settings.rvc_index = str(profile.get("index", ""))
        try:
            self._settings.rvc_transpose = int(profile.get("transpose", 0))
        except (TypeError, ValueError):
            self._settings.rvc_transpose = 0
        self._refresh_rvc_assets()
        self._save_settings()
        if self._settings.rvc_enabled:
            self._schedule_rvc_ensure()

    def _on_rvc_index_changed(self, index_path: str) -> None:
        self._settings.rvc_index = index_path
        self._store_rvc_profile(self._settings.rvc_model)
        self._save_settings()
        if self._settings.rvc_enabled:
            self._schedule_rvc_ensure()

    def _on_rvc_transpose_changed(self, transpose: int) -> None:
        self._settings.rvc_transpose = int(transpose)
        self._store_rvc_profile(self._settings.rvc_model)
        self._save_settings()
        if self._settings.rvc_enabled:
            self._schedule_rvc_ensure()

    def _on_rvc_enabled_changed(self, enabled: bool) -> None:
        self._settings.rvc_enabled = bool(enabled)
        self._save_settings()
        if enabled:
            self._rvc_lifecycle_pending = False
            self._queue_rvc_ensure()
        elif self._busy:
            self._rvc_lifecycle_pending = True
            self.statusBar().showMessage("Sẽ tắt RVC sau khi lượt tạo âm thanh hiện tại kết thúc.")
        else:
            self._queue_rvc_shutdown()

    def _schedule_rvc_ensure(self) -> None:
        if self._busy:
            self._rvc_lifecycle_pending = True
        else:
            self._queue_rvc_ensure()

    def _run_pending_rvc_lifecycle(self) -> None:
        if not self._rvc_lifecycle_pending or self._busy:
            return
        self._rvc_lifecycle_pending = False
        if self._settings.rvc_enabled:
            self._queue_rvc_ensure()
        else:
            self._queue_rvc_shutdown()

    def _queue_rvc_ensure(self) -> None:
        config = config_from_settings(self._settings)

        def task() -> str:
            self._ensure_rvc_file_logging()

            def report_status(message: str) -> None:
                self._rvc_state_changed.emit(self._rvc_manager.state)
                self._rvc_status_changed.emit(message)

            self._rvc_manager.ensure_started(config, status=report_status)
            self._rvc_state_changed.emit(self._rvc_manager.state)
            return self._rvc_manager.state

        self._enqueue_rvc_lifecycle(task)

    def _queue_rvc_shutdown(self) -> None:
        def task() -> str:
            self._rvc_manager.shutdown()
            self._rvc_state_changed.emit(self._rvc_manager.state)
            return self._rvc_manager.state

        self._enqueue_rvc_lifecycle(task)

    def _enqueue_rvc_lifecycle(self, task: Callable[[], Any]) -> None:
        self._rvc_lifecycle_queue.append(task)
        self._start_next_rvc_lifecycle()

    def _start_next_rvc_lifecycle(self) -> None:
        if self._rvc_lifecycle_thread is not None or not self._rvc_lifecycle_queue:
            return
        task = self._rvc_lifecycle_queue.pop(0)
        thread = ThreadsTaskThread(task, self)
        thread.failed.connect(self._on_rvc_lifecycle_failed)
        thread.finished.connect(self._on_rvc_lifecycle_finished)
        self._rvc_lifecycle_thread = thread
        thread.start()

    @Slot(object)
    def _on_rvc_lifecycle_failed(self, exc: object) -> None:
        error = exc if isinstance(exc, Exception) else RuntimeError(str(exc))
        self._rvc_manager.state = "error"
        logger.error(
            "Tác vụ vòng đời RVC thất bại",
            exc_info=(type(error), error, error.__traceback__),
        )
        self._rvc_state_changed.emit("error")
        self._rvc_status_changed.emit(
            f"RVC lỗi. Xem log: {Path(tempfile.gettempdir()) / 'rvc_service.log'}"
        )

    @Slot()
    def _on_rvc_lifecycle_finished(self) -> None:
        self._rvc_lifecycle_thread = None
        self._start_next_rvc_lifecycle()
        if (
            self._rvc_close_requested
            and self._rvc_lifecycle_thread is None
            and not self._rvc_lifecycle_queue
        ):
            self._rvc_close_requested = False
            self._rvc_shutdown_done = True
            self.close()

    @Slot(str)
    def _on_rvc_state_changed(self, state: str) -> None:
        self._editor.set_rvc_state(state)

    @Slot(int, int, str)
    def _on_rvc_progress(self, completed: int, total: int, filename: str) -> None:
        self._audio_progress.setRange(0, max(total, 1))
        self._audio_progress.setValue(completed)
        self._audio_progress.setFormat(f"RVC {completed}/{total} · {filename}")

    def _ensure_rvc_file_logging(self) -> str:
        log_path = Path(tempfile.gettempdir()) / "rvc_service.log"
        if self._rvc_log_handler is None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handler = logging.FileHandler(log_path, encoding="utf-8")
                handler.setLevel(logging.ERROR)
                handler.setFormatter(
                    logging.Formatter("%(asctime)s %(levelname)s %(message)s")
                )
                logger.addHandler(handler)
                self._rvc_log_handler = handler
            except OSError:
                logger.exception("Không mở được file log RVC: %s", log_path)
        return str(log_path)

    def _close_rvc_file_logging(self) -> None:
        handler = self._rvc_log_handler
        if handler is None:
            return
        logger.removeHandler(handler)
        handler.flush()
        handler.close()
        self._rvc_log_handler = None

    @Slot(object)
    def _on_rvc_shutdown_finished(self, _result: object) -> None:
        self._rvc_shutdown_thread = None
        self.close()

    @Slot(object)
    def _on_rvc_shutdown_failed(self, exc: object) -> None:
        logger.error("Lỗi khi dừng RVC lúc thoát: %s", exc)
        self._rvc_shutdown_thread = None
        QMessageBox.warning(
            self,
            "Đóng ứng dụng",
            "Không dừng được RVC tự động. Hãy kiểm tra tiến trình RVC nếu nó do ứng dụng khởi chạy.",
        )
        self.close()

    def _update_edit_dir_label(self) -> None:
        folder = self._settings.last_edit_dir
        self._edit_dir_label.setText(
            f"Thư mục Edit: {folder}" if folder else "Thư mục Edit: (chưa chọn)"
        )

    def _init_story(self) -> None:
        story_ids = self._pm.list_stories()
        if story_ids:
            project = self._pm.load_project(self._latest_story_id(story_ids))
        else:
            project = self._pm.create_story(self._settings.default_voice_config())
            self._pm.save_project(project)
        self._refresh_story_combo(project.story_id)
        self._set_project(project)

    def _latest_story_id(self, story_ids: list[str]) -> str:
        best_id, best_key = story_ids[-1], ""
        for sid in story_ids:
            try:
                candidate = self._pm.load_project(sid)
            except Exception:  # noqa: BLE001
                continue
            key = candidate.updated_at or candidate.created_at or ""
            if key >= best_key:
                best_id, best_key = sid, key
        return best_id

    def _refresh_story_combo(self, select_id: str) -> None:
        self._story_combo.blockSignals(True)
        self._story_combo.clear()
        ids = self._pm.list_stories()
        if select_id not in ids:
            ids.append(select_id)
        for sid in ids:
            self._story_combo.addItem(sid, sid)
        self._story_combo.setCurrentIndex(max(self._story_combo.findData(select_id), 0))
        self._story_combo.blockSignals(False)
        self._restore_story_btn.setEnabled(bool(self._pm.list_trashed_stories()))

    def _set_project(self, project: StoryProject) -> None:
        self._project = project
        self._item_list.set_project(project)
        if project.items:
            self._item_list.select_item(project.items[0].item_id)
        else:
            self._editor.clear()
        self.statusBar().showMessage(f"Đang mở Story: {project.story_id}", 5000)

    def _on_story_activated(self, index: int) -> None:
        if self._busy:
            return
        story_id = self._story_combo.itemData(index)
        if not story_id or (self._project and story_id == self._project.story_id):
            return
        self._editor.release_audio()
        self._save_project()
        try:
            project = self._pm.load_project(story_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Lỗi", f"Không mở được Story:\n{exc}")
            if self._project:
                self._refresh_story_combo(self._project.story_id)
            return
        self._set_project(project)

    def _on_new_story(self) -> None:
        if self._busy:
            return
        self._editor.release_audio()
        self._save_project()
        project = self._pm.create_story(self._settings.default_voice_config())
        self._pm.save_project(project)
        self._refresh_story_combo(project.story_id)
        self._set_project(project)

    def _on_delete_story(self) -> None:
        if self._busy or self._project is None:
            return
        if self._voice_thread is not None and self._voice_thread.isRunning():
            QMessageBox.information(
                self, "Đang tạo âm thanh", "Hãy chờ tạo MP3 xong rồi mới xóa Story."
            )
            return

        story_id = self._project.story_id
        answer = QMessageBox.question(
            self,
            "Xác nhận xóa Story",
            f'Bạn có chắc muốn xóa Story "{story_id}" không?\n\n'
            "Story sẽ được chuyển vào Thùng rác và có thể khôi phục sau.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self._editor.release_audio()
        try:
            self._pm.trash_story(story_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Xóa Story thất bại", f"Không xóa được Story:\n{exc}")
            return

        story_ids = self._pm.list_stories()
        if story_ids:
            project = self._pm.load_project(self._latest_story_id(story_ids))
        else:
            next_id = self._pm.next_story_id()
            if next_id == story_id:
                sequence = int(story_id.removeprefix("story_")) + 1
                next_id = f"story_{sequence:03d}"
                while (self._pm.projects_dir / next_id).exists():
                    sequence += 1
                    next_id = f"story_{sequence:03d}"
            project = self._pm.create_story(
                self._settings.default_voice_config(), story_id=next_id
            )
        self._refresh_story_combo(project.story_id)
        self._set_project(project)
        self.statusBar().showMessage(f"Đã chuyển Story {story_id} vào Thùng rác.", 6000)

    def _on_restore_story(self) -> None:
        entries = self._pm.list_trashed_stories()
        if not entries:
            QMessageBox.information(self, "Thùng rác", "Thùng rác chưa có Story nào.")
            self._restore_story_btn.setEnabled(False)
            return
        labels = [
            f"{story_id}  ·  {trash_key.rsplit('__', 1)[-1]}"
            for story_id, trash_key in entries
        ]
        selected, accepted = QInputDialog.getItem(
            self, "Khôi phục Story", "Chọn Story muốn khôi phục:", labels, 0, False
        )
        if not accepted:
            return
        story_id, trash_key = entries[labels.index(selected)]
        try:
            self._pm.restore_story(trash_key)
            project = self._pm.load_project(story_id)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Khôi phục thất bại", f"Không khôi phục được Story:\n{exc}")
            return
        self._editor.release_audio()
        self._refresh_story_combo(project.story_id)
        self._set_project(project)
        self.statusBar().showMessage(f"Đã khôi phục Story {story_id}.", 6000)

    def _on_item_selected(self, item_id: str) -> None:
        if self._project is None:
            return
        item = self._project.get_item(item_id)
        if item is None:
            return
        self._editor.set_item(self._project.story_id, item)

    def _on_item_changed(self, _item_id: str) -> None:
        self._save_project()

    def _save_project(self) -> None:
        if self._project is None:
            return
        try:
            self._pm.save_project(self._project)
        except (OSError, TypeError, ValueError) as exc:
            self.statusBar().showMessage(f"Không lưu được project: {exc}", 8000)

    def _refresh_project_views(self, project: StoryProject) -> None:
        if self._project is not project:
            return
        self._item_list.set_project(project)
        current = self._editor.current_item_id()
        if current is None or project.get_item(current) is None:
            if project.items:
                self._item_list.select_item(project.items[0].item_id)
        else:
            self._editor.reload()
            self._editor.refresh_media()

    @staticmethod
    def _is_main_post(project: StoryProject, item: ContentItem) -> bool:
        return item.item_id == "post" or (bool(project.items) and item is project.items[0])

    def _set_busy(self, busy: bool, status_text: str = "") -> None:
        self._busy = busy
        for widget in self._lockable:
            widget.setEnabled(not busy)
        if busy:
            self.statusBar().showMessage(status_text or "Đang xử lý...")
        else:
            self.statusBar().clearMessage()

    def _run_task(
        self,
        task: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[Exception], None],
        status_text: str,
    ) -> None:
        if self._busy:
            QMessageBox.information(
                self, "Đang bận", "Một tác vụ Threads khác đang chạy, vui lòng đợi."
            )
            return
        self._set_busy(True, status_text)
        self._on_task_success = on_success
        self._on_task_error = on_error
        thread = ThreadsTaskThread(task, self)
        thread.succeeded.connect(self._task_succeeded)
        thread.failed.connect(self._task_failed)
        self._task_thread = thread
        thread.start()

    def _finish_task(
        self,
    ) -> tuple[Callable[[Any], None] | None, Callable[[Exception], None] | None]:
        on_success, on_error = self._on_task_success, self._on_task_error
        self._on_task_success = None
        self._on_task_error = None
        self._task_thread = None
        self._set_busy(False)
        return on_success, on_error

    @Slot(object)
    def _task_succeeded(self, result: object) -> None:
        on_success, _ = self._finish_task()
        if on_success is not None:
            on_success(result)
        if self._close_when_idle and not self._busy:
            self.close()
            return
        self._run_pending_rvc_lifecycle()

    @Slot(object)
    def _task_failed(self, exc: object) -> None:
        _, on_error = self._finish_task()
        error = exc if isinstance(exc, Exception) else RuntimeError(str(exc))
        if on_error is not None:
            on_error(error)
        if self._close_when_idle and not self._busy:
            self.close()
            return
        self._run_pending_rvc_lifecycle()

    def _report_error(self, title: str, exc: Exception) -> None:
        if isinstance(exc, ThreadsAuthRequiredError):
            QMessageBox.warning(
                self,
                title,
                "Cần đăng nhập Threads (phiên chưa có hoặc đã hết hạn).\n"
                'Hãy bấm "Tài khoản Threads" → "Mở trình duyệt đăng nhập", rồi thử lại.',
            )
        elif isinstance(exc, ThreadsNotFoundError):
            QMessageBox.warning(
                self,
                title,
                "Không tìm thấy bài đăng. Link có thể sai, bài đã bị xóa hoặc không công khai.",
            )
        else:
            QMessageBox.critical(self, title, f"{type(exc).__name__}: {exc}")

    def _on_threads_account(self) -> None:
        if self._busy:
            return
        try:
            has_profile = bool(self._threads.has_saved_profile())
        except Exception:  # noqa: BLE001
            has_profile = False
        dialog = ThreadsAccountDialog(has_profile, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.action == ThreadsAccountDialog.LOGIN:
            self._account_login()
        elif dialog.action == ThreadsAccountDialog.CHECK:
            self._account_check()
        elif dialog.action == ThreadsAccountDialog.LOGOUT:
            self._account_logout()

    def _account_login(self) -> None:
        QMessageBox.information(
            self,
            "Đăng nhập Threads",
            "Một cửa sổ trình duyệt sẽ mở ra.\n\n"
            "Hãy đăng nhập Threads, sau khi đăng nhập xong hãy ĐÓNG cửa sổ trình duyệt "
            "để phiên đăng nhập được lưu lại.",
        )

        def done(result: Any) -> None:
            if result:
                QMessageBox.information(self, "Đăng nhập Threads", "Đã lưu phiên đăng nhập.")
            else:
                QMessageBox.warning(
                    self,
                    "Đăng nhập Threads",
                    "Chưa xác nhận được đăng nhập. Hãy thử lại và chắc chắn đã đăng nhập "
                    "trước khi đóng trình duyệt.",
                )

        self._run_task(
            lambda: self._threads.open_login_browser(),
            done,
            lambda exc: self._report_error("Đăng nhập Threads", exc),
            "Đang mở trình duyệt đăng nhập — đăng nhập xong hãy đóng cửa sổ trình duyệt...",
        )

    def _account_check(self) -> None:
        def done(result: Any) -> None:
            if result:
                QMessageBox.information(self, "Kiểm tra phiên", "Phiên đăng nhập còn hiệu lực.")
            else:
                QMessageBox.warning(
                    self,
                    "Kiểm tra phiên",
                    "Phiên đăng nhập đã hết hạn hoặc chưa đăng nhập. Hãy đăng nhập lại.",
                )

        self._run_task(
            lambda: self._threads.is_logged_in(headless=True),
            done,
            lambda exc: self._report_error("Kiểm tra phiên", exc),
            "Đang kiểm tra phiên đăng nhập Threads...",
        )

    def _account_logout(self) -> None:
        answer = QMessageBox.question(
            self,
            "Đăng xuất",
            "Đăng xuất và xóa phiên đăng nhập Threads đã lưu trên máy này?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._threads.logout()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Đăng xuất", f"Không xóa được phiên:\n{exc}")
            return
        QMessageBox.information(self, "Đăng xuất", "Đã đăng xuất và xóa phiên đăng nhập.")

    def _on_enter_url(self) -> None:
        if self._busy or self._project is None:
            return
        text, ok = QInputDialog.getText(
            self, "Nhập URL", "Dán link bài Threads (dạng .../post/...):"
        )
        if not ok:
            return
        url = normalize_threads_url(text)
        if url is None:
            QMessageBox.warning(
                self,
                "Link không hợp lệ",
                'Link phải thuộc threads.com hoặc threads.net và chứa "/post/".',
            )
            return
        self._start_import(url)

    def _on_discover(self) -> None:
        if self._busy:
            return
        min_likes = int(getattr(self._settings, "min_discovery_likes", 3000))

        def done(result: Any) -> None:
            posts: list[DiscoveredPost] = list(result or [])
            if not posts:
                QMessageBox.information(
                    self,
                    "Khám phá bài đăng",
                    f"Không tìm thấy bài nào trên {min_likes:,} lượt thích trong lần quét này.",
                )
                return
            dialog = DiscoveryDialog(posts, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            chosen = dialog.selected_post()
            if chosen is not None:
                self._start_import(chosen.post_url)

        self._run_task(
            lambda: self._threads.discover_home_posts(min_likes=min_likes),
            done,
            lambda exc: self._report_error("Khám phá bài đăng", exc),
            "Đang khám phá bài đăng trên trang chủ Threads...",
        )

    def _ask_import_mode(self) -> str | None:
        if self._project is None:
            return None
        if not self._project.source_url:
            return "overwrite"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Story đã có nội dung")
        box.setText(
            "Story hiện tại đã có bài Threads.\n\n"
            "Bạn muốn tạo Story mới cho bài này, hay ghi đè vào Story hiện tại "
            "(ảnh và dữ liệu cũ của Story sẽ bị thay thế)?"
        )
        new_btn = box.addButton("Tạo Story mới", QMessageBox.ButtonRole.AcceptRole)
        over_btn = box.addButton("Ghi đè Story hiện tại", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("Hủy", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(new_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is new_btn:
            return "new"
        if clicked is over_btn:
            return "overwrite"
        return None

    def _start_import(self, url: str) -> None:
        if self._busy or self._project is None:
            return
        mode = self._ask_import_mode()
        if mode is None:
            return
        max_len = self._settings.short_comment_max_len
        min_likes = self._settings.short_comment_min_likes
        self._run_task(
            lambda: self._threads.fetch_post_and_comments(
                url, short_max_len=max_len, short_min_likes=min_likes
            ),
            lambda result: self._on_fetch_done(result, url, mode),
            lambda exc: self._report_error("Nhập bài Threads", exc),
            "Đang tải bài đăng và bình luận từ Threads...",
        )

    def _on_fetch_done(self, result: PostFetchResult, url: str, mode: str) -> None:
        candidates = list(result.candidates)
        count = len(candidates)
        if count < WANTED_COMMENTS:
            answer = QMessageBox.question(
                self,
                "Ít bình luận",
                f"Chỉ tìm thấy {count} bình luận phù hợp (ít hơn {WANTED_COMMENTS}). "
                f"Bạn có muốn tiếp tục xử lý với {count} bình luận này "
                "hay hủy để chọn bài khác?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self.statusBar().showMessage("Đã hủy nhập bài.", 5000)
                return
            selected = candidates
        else:
            selected = select_weighted_comments(candidates, WANTED_COMMENTS)

        self._editor.release_audio()
        if mode == "new":
            self._save_project()
            project = self._pm.create_story(self._settings.default_voice_config())
        else:
            project = self._project
            if project is None:
                return
            self._purge_media(project)

        self._fill_project(project, result, selected, url)
        try:
            self._pm.save_project(project)
        except (OSError, TypeError, ValueError) as exc:
            QMessageBox.critical(self, "Lỗi", f"Không lưu được project:\n{exc}")
            return

        if mode == "new":
            self._refresh_story_combo(project.story_id)
            self._set_project(project)
        else:
            self._refresh_project_views(project)
        self._start_capture(project)

    def _purge_media(self, project: StoryProject) -> None:
        self._editor.release_audio()
        for item in project.items:
            for getter in (self._pm.preview_image_path, self._pm.preview_audio_path):
                try:
                    path = Path(getter(project.story_id, item))
                    if path.is_file():
                        path.unlink()
                except OSError:
                    pass

    def _fill_project(
        self, project: StoryProject, result: PostFetchResult, comments: list, url: str
    ) -> None:
        blocks = [result.main_post, *comments]
        project.source_url = result.source_url or url
        used_links = {b.post_url or b.post_link for b in blocks}
        project.comment_pool = [
            CommentCandidate(
                author=c.author,
                post_url=c.post_url or c.post_link,
                likes=c.likes,
                original_text=c.content,
            )
            for c in result.candidates
            if (c.post_url or c.post_link) not in used_links
        ]
        for index, item in enumerate(project.items):
            if index < len(blocks):
                block = blocks[index]
                item.author = block.author
                item.post_url = block.post_url or block.post_link or (
                    project.source_url if index == 0 else ""
                )
                item.likes = block.likes
                item.original_text = block.content
                item.rule_normalized_text = ""
                item.normalized_text = block.content
                item.diff_warnings = []
                item.status = ItemStatus.PROCESSING
                item.error_message = ""
            else:
                item.author = ""
                item.post_url = ""
                item.likes = 0
                item.original_text = ""
                item.rule_normalized_text = ""
                item.normalized_text = ""
                item.diff_warnings = []
                item.status = ItemStatus.PENDING
                item.error_message = ""

    def _start_capture(self, project: StoryProject) -> None:
        targets: list[tuple[str, Path, bool]] = []
        jobs: list[tuple[ContentItem, str, Path]] = []
        for item in project.items:
            if item.status != ItemStatus.PROCESSING:
                continue
            if not item.post_url:
                item.status = ItemStatus.ERROR
                item.error_message = "Không có liên kết bài để chụp ảnh."
                continue
            path = Path(self._pm.preview_image_path(project.story_id, item))
            path.parent.mkdir(parents=True, exist_ok=True)
            targets.append((item.post_url, path, self._is_main_post(project, item)))
            jobs.append((item, item.post_url, path))

        if not targets:
            self._pm.save_project(project)
            self._refresh_project_views(project)
            return

        source_url = project.source_url
        self._run_task(
            lambda: self._threads.capture_screenshots(source_url, targets),
            lambda result: self._on_capture_done(project, jobs, result),
            lambda exc: self._on_capture_failed(project, jobs, exc),
            f"Đang chụp {len(targets)} ảnh từ Threads...",
        )

    def _on_capture_done(
        self,
        project: StoryProject,
        jobs: list[tuple[ContentItem, str, Path]],
        result: Any,
    ) -> None:
        outcome: dict[str, bool] = dict(result or {})
        success = 0
        for item, key, path in jobs:
            ok = bool(outcome[key]) and path.is_file() if key in outcome else path.is_file()
            if ok:
                item.status = ItemStatus.DONE
                item.error_message = ""
                success += 1
            else:
                item.status = ItemStatus.ERROR
                item.error_message = "Không chụp được ảnh bài đăng."
        self._pm.save_project(project)
        self._refresh_project_views(project)
        self.statusBar().showMessage(f"Đã chụp {success}/{len(jobs)} ảnh.", 8000)
        if success < len(jobs):
            QMessageBox.warning(
                self,
                "Chụp ảnh",
                f"Chỉ chụp thành công {success}/{len(jobs)} ảnh.\n"
                'Chọn mục bị lỗi rồi bấm "Chụp lại ảnh này".',
            )

    def _on_capture_failed(
        self,
        project: StoryProject,
        jobs: list[tuple[ContentItem, str, Path]],
        exc: Exception,
    ) -> None:
        for item, _key, _path in jobs:
            item.status = ItemStatus.ERROR
            item.error_message = f"Chụp ảnh thất bại: {exc}"
        self._pm.save_project(project)
        self._refresh_project_views(project)
        self._report_error("Chụp ảnh", exc)

    def _on_retake_image(self, item_id: str) -> None:
        if self._busy:
            QMessageBox.information(
                self, "Đang bận", "Một tác vụ Threads đang chạy, vui lòng đợi."
            )
            return
        project = self._project
        if project is None:
            return
        item = project.get_item(item_id)
        if item is None:
            return
        if not project.source_url:
            QMessageBox.warning(
                self,
                "Chụp lại ảnh",
                'Story này chưa có bài Threads nguồn. Hãy dùng "Nhập URL" hoặc "Khám phá bài đăng" trước.',
            )
            return
        if not item.post_url:
            QMessageBox.warning(
                self,
                "Chụp lại ảnh",
                f'Mục "{item.label}" chưa có liên kết bài để chụp ảnh.',
            )
            return

        path = Path(self._pm.preview_image_path(project.story_id, item))
        path.parent.mkdir(parents=True, exist_ok=True)
        self._capture_single_item(project, item, path, status_prefix="Chụp lại")

    def _capture_single_item(
        self,
        project: StoryProject,
        item: ContentItem,
        path: Path,
        *,
        status_prefix: str,
        extra_note: str = "",
    ) -> None:
        source_url, post_url = project.source_url, item.post_url
        is_main = self._is_main_post(project, item)

        item.status = ItemStatus.PROCESSING
        item.error_message = ""
        self._item_list.set_project(project)

        def done(result: Any) -> None:
            if bool(result) and path.is_file():
                item.status = ItemStatus.DONE
                item.error_message = ""
                if extra_note:
                    self.statusBar().showMessage(extra_note, 8000)
            else:
                item.status = ItemStatus.ERROR
                item.error_message = f"Không {status_prefix.lower()} được ảnh."
                QMessageBox.warning(
                    self, status_prefix, f'Không chụp được ảnh cho "{item.label}".'
                )
            self._pm.save_project(project)
            self._refresh_project_views(project)

        def failed(exc: Exception) -> None:
            item.status = ItemStatus.ERROR
            item.error_message = f"{status_prefix} thất bại: {exc}"
            self._pm.save_project(project)
            self._refresh_project_views(project)
            self._report_error(status_prefix, exc)

        self._run_task(
            lambda: self._threads.retake_screenshot(
                source_url, post_url, path, is_main_post=is_main
            ),
            done,
            failed,
            f'Đang chụp ảnh "{item.label}"...',
        )

    def _on_swap_comment(self, item_id: str) -> None:
        if self._busy:
            QMessageBox.information(
                self, "Đang bận", "Một tác vụ khác đang chạy, vui lòng đợi."
            )
            return
        project = self._project
        if project is None or item_id == "post":
            return
        item = project.get_item(item_id)
        if item is None:
            return
        if not project.source_url:
            QMessageBox.warning(
                self,
                "Chọn bình luận khác",
                'Story này chưa có bài Threads nguồn. Hãy dùng "Nhập URL" hoặc "Khám phá bài đăng" trước.',
            )
            return

        used_urls = {it.post_url for it in project.items if it.post_url}
        available = [c for c in project.comment_pool if c.post_url and c.post_url not in used_urls]
        if available:
            self._apply_swapped_comment(project, item, available)
            return

        answer = QMessageBox.question(
            self,
            "Hết bình luận dự phòng",
            "Danh sách bình luận dự phòng của bài này đã hết (hoặc bài được tạo trước đây).\n"
            "Bạn có muốn tải thêm bình luận từ Threads để tìm bình luận thay thế không?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        source_url = project.source_url
        max_len = self._settings.short_comment_max_len
        min_likes = self._settings.short_comment_min_likes

        def on_refetch_done(result: PostFetchResult) -> None:
            fresh = [
                CommentCandidate(
                    author=c.author,
                    post_url=c.post_url or c.post_link,
                    likes=c.likes,
                    original_text=c.content,
                )
                for c in result.candidates
                if (c.post_url or c.post_link) not in used_urls
            ]
            project.comment_pool = fresh
            if not fresh:
                self._pm.save_project(project)
                QMessageBox.information(
                    self,
                    "Chọn bình luận khác",
                    "Không tìm thấy thêm bình luận phù hợp nào khác trong bài đăng này.",
                )
                return
            self._apply_swapped_comment(project, item, fresh)

        self._run_task(
            lambda: self._threads.fetch_post_and_comments(
                source_url,
                short_max_len=max_len,
                short_min_likes=min_likes,
                scroll_steps=8,
            ),
            on_refetch_done,
            lambda exc: self._report_error("Tải thêm bình luận", exc),
            "Đang tải thêm bình luận từ Threads...",
        )

    def _apply_swapped_comment(
        self, project: StoryProject, item: ContentItem, available: list[CommentCandidate]
    ) -> None:
        weights = [math.pow(max(c.likes, 0) + 1, 0.75) for c in available]
        chosen = random.choices(available, weights=weights, k=1)[0]
        project.comment_pool = [c for c in project.comment_pool if c.post_url != chosen.post_url]

        self._editor.release_audio()
        for getter in (self._pm.preview_image_path, self._pm.preview_audio_path):
            try:
                old_file = Path(getter(project.story_id, item))
                if old_file.is_file():
                    old_file.unlink()
            except OSError:
                pass

        item.author = chosen.author
        item.post_url = chosen.post_url
        item.likes = chosen.likes
        item.original_text = chosen.original_text
        item.rule_normalized_text = ""
        item.normalized_text = chosen.original_text
        item.diff_warnings = []

        path = Path(self._pm.preview_image_path(project.story_id, item))
        path.parent.mkdir(parents=True, exist_ok=True)
        self._pm.save_project(project)
        self._refresh_project_views(project)
        self._capture_single_item(
            project,
            item,
            path,
            status_prefix="Đổi bình luận",
            extra_note=f'Đã đổi "{item.label}" sang bình luận mới (@{chosen.author}). Hãy bấm Chuẩn hóa văn bản nếu cần.',
        )

    def _on_normalize_texts(self) -> None:
        if self._busy:
            QMessageBox.information(
                self, "Đang bận", "Một tác vụ khác đang chạy, vui lòng đợi."
            )
            return
        project = self._project
        if project is None:
            return

        jobs = [
            (it.item_id, it.original_text)
            for it in project.items
            if it.original_text.strip()
        ]
        if not jobs:
            QMessageBox.information(
                self,
                "Chuẩn hóa văn bản",
                "Chưa có văn bản gốc nào để chuẩn hóa. Hãy nhập bài Threads trước.",
            )
            return

        edited = [
            it.label
            for it in project.items
            if it.original_text.strip()
            and it.normalized_text not in ("", it.original_text, it.rule_normalized_text)
        ]
        if edited:
            answer = QMessageBox.question(
                self,
                "Ghi đè bản đã sửa?",
                "Các mục sau có văn bản chuẩn hóa đã được sửa tay:\n"
                + "\n".join(f"  • {name}" for name in edited)
                + "\n\nChuẩn hóa lại sẽ ghi đè các chỉnh sửa này. Tiếp tục?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        snapshot = {it.item_id: it.normalized_text for it in project.items}
        model = getattr(self._settings, "ollama_model", "qwen2.5:7b")
        normalizer = TextNormalizer(
            ollama_url=getattr(self._settings, "ollama_url", "http://localhost:11434"),
            ollama_model=model,
        )

        def task() -> dict[str, NormalizationResult]:
            results: dict[str, NormalizationResult] = {}
            use_ai = True
            for item_id, text in jobs:
                res = normalizer.normalize(text, use_ollama=use_ai)
                if res.ollama_failed:
                    use_ai = False
                results[item_id] = res
            return results

        self._run_task(
            task,
            lambda results: self._on_normalize_done(project, results, snapshot, model),
            lambda exc: self._report_error("Chuẩn hóa văn bản", exc),
            f"Đang chuẩn hóa {len(jobs)} mục văn bản (Ollama: {model})...",
        )

    def _on_normalize_done(
        self,
        project: StoryProject,
        results: dict[str, NormalizationResult],
        snapshot: dict[str, str],
        model: str,
    ) -> None:
        updated = ai_used = blocked = skipped = 0
        for item in project.items:
            res = results.get(item.item_id)
            if res is None:
                continue
            if item.normalized_text != snapshot.get(item.item_id, item.normalized_text):
                skipped += 1
                continue
            item.rule_normalized_text = res.rule_text
            item.normalized_text = res.normalized_text
            item.diff_warnings = list(res.warnings)
            updated += 1
            ai_used += 1 if res.used_ollama else 0
            blocked += 1 if res.warnings else 0

        try:
            self._pm.save_project(project)
        except (OSError, TypeError, ValueError) as exc:
            QMessageBox.critical(self, "Lỗi", f"Không lưu được project:\n{exc}")
            return
        self._refresh_project_views(project)

        down = next((r for r in results.values() if r.ollama_failed), None)
        summary = f"Đã chuẩn hóa {updated} mục (AI: {ai_used}, quy tắc: {updated - ai_used})."
        if skipped:
            summary += f" Bỏ qua {skipped} mục vì bạn vừa sửa tay."
        self.statusBar().showMessage(summary, 10000)

        if down is not None:
            QMessageBox.warning(
                self,
                "Chuẩn hóa văn bản",
                "Ollama chưa bật hoặc không phản hồi, nên toàn bộ đã dùng bản chuẩn hóa theo quy tắc cơ bản "
                "(mở rộng viết tắt, đổi 3.5k / 1.5tr, xóa ký tự cười).\n\n"
                f"Chi tiết: {down.fallback_reason}\n\n"
                f'Hãy bật Ollama và model “{model}”, rồi bấm "Chuẩn hóa văn bản" lại để dùng AI.',
            )
        elif blocked:
            QMessageBox.information(
                self,
                "Chuẩn hóa văn bản",
                f"{blocked} mục có kết quả AI sửa vượt quy tắc nên đã bị chặn và dùng bản quy tắc an toàn.\n"
                "Xem cảnh báo màu cam ở từng mục để biết chi tiết.",
            )

    def _init_voices(self, *, sync_only: bool) -> None:
        if sync_only:
            try:
                voices = self._tts.list_voices()
                self._apply_voice_list(voices)
            except Exception:  # noqa: BLE001
                pass
            return
        if QApplication.platformName() == "offscreen":
            return
        thread = ThreadsTaskThread(lambda: self._tts.list_voices(), self)
        thread.succeeded.connect(self._on_voices_loaded)
        thread.finished.connect(self._clear_voice_thread)
        self._voice_thread = thread
        thread.start()

    @Slot(object)
    def _on_voices_loaded(self, result: object) -> None:
        self._apply_voice_list(list(result or []))

    def _clear_voice_thread(self) -> None:
        self._voice_thread = None

    @Slot(int, int, str)
    def _on_tts_progress(self, completed: int, total: int, filename: str) -> None:
        self._audio_progress.setRange(0, max(total, 1))
        self._audio_progress.setValue(completed)
        self._audio_progress.setFormat(f"{completed}/{total} · {filename}")
        if self._voice_cancel_event is not None and self._voice_cancel_event.is_set():
            self.statusBar().showMessage(
                f"Đang dừng sau file hiện tại: {completed}/{total} · {filename}"
            )
        else:
            self.statusBar().showMessage(f"Đang tạo MP3: {completed}/{total} · {filename}")

    def _cancel_audio_generation(self) -> None:
        if self._voice_cancel_event is None:
            return
        self._voice_cancel_event.set()
        self._cancel_audio_btn.setEnabled(False)
        self._cancel_audio_btn.setText("Đang dừng...")
        self.statusBar().showMessage(
            "Đang dừng các file chưa bắt đầu; file đang tạo sẽ hoàn tất trước khi dừng."
        )

    def _reset_tts_progress(self) -> None:
        self._voice_cancel_event = None
        self._audio_progress.setVisible(False)
        self._cancel_audio_btn.setVisible(False)
        self._cancel_audio_btn.setEnabled(True)
        self._cancel_audio_btn.setText("Hủy tạo MP3")

    def _apply_voice_list(self, voices: list[VoiceInfo]) -> None:
        if voices:
            self._editor.set_available_voices(voices)

    def _on_lead_in_changed(self, enabled: bool) -> None:
        self._settings.prepend_lead_in = bool(enabled)
        self._save_settings()

    def _on_generate_all_audio(self) -> None:
        if self._busy:
            QMessageBox.information(
                self, "Đang bận", "Một tác vụ khác đang chạy, vui lòng đợi."
            )
            return
        project = self._project
        if project is None:
            return
        items = [
            it for it in project.items if (it.normalized_text or it.original_text).strip()
        ]
        if not items:
            QMessageBox.information(
                self,
                "Tạo 6 MP3",
                "Chưa có nội dung văn bản nào để tạo giọng đọc. Hãy nhập bài Threads trước.",
            )
            return
        self._synthesize_items(project, items, single_mode=False)

    def _on_regenerate_audio(self, item_id: str) -> None:
        if self._busy:
            QMessageBox.information(
                self, "Đang bận", "Một tác vụ khác đang chạy, vui lòng đợi."
            )
            return
        project = self._project
        if project is None:
            return
        item = project.get_item(item_id)
        if item is None:
            return
        if not (item.normalized_text or item.original_text).strip():
            QMessageBox.warning(
                self, "Tạo lại âm thanh", f'Mục "{item.label}" chưa có nội dung để đọc.'
            )
            return
        self._synthesize_items(project, [item], single_mode=True)

    def _synthesize_items(
        self, project: StoryProject, items: list[ContentItem], *, single_mode: bool
    ) -> None:
        self._editor.release_audio()
        jobs: list[tuple[ContentItem, str, VoiceConfig, Path]] = []
        for item in items:
            text = (item.normalized_text or item.original_text).strip()
            voice = VoiceConfig(
                voice_name=item.voice.voice_name,
                rate=item.voice.rate,
                pitch=item.voice.pitch,
            )
            out_path = Path(self._pm.preview_audio_path(project.story_id, item))
            jobs.append((item, text, voice, out_path))

        replace_nl = self._settings.replace_newlines_with_period
        prepend = self._settings.prepend_lead_in
        rvc_enabled = self._settings.rvc_enabled
        rvc_config = config_from_settings(self._settings) if rvc_enabled else None

        cancel_event = threading.Event() if len(jobs) > 1 else None
        self._voice_cancel_event = cancel_event
        self._audio_progress.setRange(0, max(len(jobs), 1))
        self._audio_progress.setValue(0)
        self._audio_progress.setFormat(f"0/{len(jobs)} MP3")
        self._audio_progress.setVisible(True)
        self._cancel_audio_btn.setVisible(cancel_event is not None)
        self._cancel_audio_btn.setEnabled(True)

        def task() -> dict[str, Any]:
            errors: dict[str, str] = {}
            errors_lock = threading.Lock()

            def synthesize_one(
                job: tuple[ContentItem, str, VoiceConfig, Path]
            ) -> tuple[str, str | None, bool]:
                item, text, voice, out_path = job
                if cancel_event is not None and cancel_event.is_set():
                    return item.item_id, None, False
                try:
                    kwargs = {
                        "replace_newlines_with_period": replace_nl,
                        "prepend_lead_in": prepend,
                    }
                    if isinstance(self._tts, EdgeTTSEngine) and cancel_event is not None:
                        kwargs["cancel_event"] = cancel_event
                    self._tts.synthesize(text, voice, out_path, **kwargs)
                    return item.item_id, None, True
                except TTSCancelledError:
                    return item.item_id, None, False
                except Exception as exc:  # noqa: BLE001
                    return item.item_id, str(exc), True

            attempted: set[str] = set()
            successfully_created: dict[str, Path] = {}
            completed = 0
            if len(jobs) > 1:
                with ThreadPoolExecutor(max_workers=6) as executor:
                    futures = {
                        executor.submit(synthesize_one, job): job
                        for job in jobs
                    }
                    for future in as_completed(futures):
                        item_id, error, was_attempted = future.result()
                        if not was_attempted:
                            continue
                        attempted.add(item_id)
                        if error is not None:
                            with errors_lock:
                                errors[item_id] = error
                        else:
                            output_path = futures[future][3]
                            if output_path.is_file() and output_path.stat().st_size > 0:
                                successfully_created[item_id] = output_path
                        completed += 1
                        self._tts_progress.emit(
                            completed, len(jobs), futures[future][0].audio_filename
                        )
            else:
                item_id, error, was_attempted = synthesize_one(jobs[0])
                if was_attempted:
                    attempted.add(item_id)
                    if error is not None:
                        errors[item_id] = error
                    else:
                        output_path = jobs[0][3]
                        if output_path.is_file() and output_path.stat().st_size > 0:
                            successfully_created[item_id] = output_path
                    self._tts_progress.emit(1, 1, jobs[0][0].audio_filename)

            if rvc_enabled and rvc_config is not None and successfully_created:
                log_path = self._ensure_rvc_file_logging()

                def report_rvc_status(message: str) -> None:
                    self._rvc_state_changed.emit(self._rvc_manager.state)
                    self._rvc_status_changed.emit(message)

                try:
                    rvc_errors = rvc_process_files(
                        self._rvc_manager,
                        rvc_config,
                        list(successfully_created.values()),
                        cancel_event=cancel_event,
                        status=report_rvc_status,
                        progress=self._rvc_progress.emit,
                    )
                except Exception:
                    logger.exception("Không khởi động được RVC; giữ nguyên MP3 Edge TTS")
                    self._rvc_manager.state = "error"
                    self._rvc_state_changed.emit(self._rvc_manager.state)
                    for item_id in successfully_created:
                        errors[item_id] = (
                            "Lỗi RVC: không khởi động được; MP3 Edge TTS được giữ nguyên. "
                            f"Xem log: {log_path}"
                        )
                else:
                    self._rvc_state_changed.emit(self._rvc_manager.state)
                    item_id_by_path = {
                        str(path): item_id
                        for item_id, path in successfully_created.items()
                    }
                    for path, message in rvc_errors.items():
                        item_id = item_id_by_path.get(path)
                        if item_id is None:
                            continue
                        logger.error("RVC thất bại với %s: %s", path, message)
                        errors[item_id] = (
                            "Lỗi RVC: MP3 Edge TTS được giữ nguyên. "
                            f"Xem log: {log_path}"
                        )
            return {
                "errors": errors,
                "attempted": attempted,
                "cancelled": cancel_event is not None and cancel_event.is_set(),
            }

        def done(result: Any) -> None:
            self._reset_tts_progress()
            result = result or {}
            errors: dict[str, str] = dict(result.get("errors", {}))
            attempted: set[str] = set(result.get("attempted", set()))
            cancelled = bool(result.get("cancelled", False))
            ok_count = 0
            for item, _text, _voice, out_path in jobs:
                if item.item_id not in attempted:
                    continue
                err = errors.get(item.item_id)
                if err is None and out_path.is_file() and out_path.stat().st_size > 0:
                    item.error_message = ""
                    if item.status != ItemStatus.ERROR or self._pm.preview_image_path(
                        project.story_id, item
                    ).is_file():
                        item.status = ItemStatus.DONE
                    ok_count += 1
                else:
                    item.status = ItemStatus.ERROR
                    if err and err.startswith("Lỗi RVC:"):
                        item.error_message = err
                    else:
                        item.error_message = f"Lỗi tạo MP3: {err or 'File âm thanh không tồn tại.'}"
            self._pm.save_project(project)
            self._refresh_project_views(project)
            if single_mode:
                target = jobs[0][0]
                if not errors:
                    self.statusBar().showMessage(
                        f"Đã tạo lại {target.audio_filename}.", 6000
                    )
                else:
                    message = errors[target.item_id]
                    if message.startswith("Lỗi RVC:"):
                        message = (
                            "MP3 Edge TTS đã tạo và được giữ nguyên, nhưng RVC không hoàn tất.\n"
                            + message
                        )
                    QMessageBox.warning(
                        self,
                        "Tạo lại âm thanh",
                        f'Không hoàn tất {target.audio_filename}:\n{message}',
                    )
            else:
                summary = (
                    f"Đã hủy: hoàn tất {ok_count}/{len(jobs)} file MP3."
                    if cancelled
                    else f"Đã tạo {ok_count}/{len(jobs)} file MP3."
                )
                self.statusBar().showMessage(summary, 8000)
                if errors:
                    detail = "\n".join(
                        f"  • {item_id}: {msg}" for item_id, msg in errors.items()
                    )
                    QMessageBox.warning(
                        self,
                        "Tạo 6 MP3",
                        f"Đã tạo {ok_count}/{len(jobs)} file MP3. Các mục bị lỗi:\n{detail}",
                    )

        label = (
            f'Đang tạo lại âm thanh "{jobs[0][0].label}"...'
            if single_mode
            else f"Đang tạo {len(jobs)} file MP3 bằng Edge TTS..."
        )

        def failed(exc: Exception) -> None:
            self._reset_tts_progress()
            self._report_error("Tạo âm thanh TTS", exc)

        self._run_task(
            task,
            done,
            failed,
            label,
        )

    def _on_apply_voice_all(self) -> None:
        if self._project is None:
            return
        source = self._editor.current_voice()
        if source is None:
            return
        for item in self._project.items:
            item.voice = VoiceConfig(
                voice_name=source.voice_name, rate=source.rate, pitch=source.pitch
            )
        self._save_project()
        self.statusBar().showMessage("Đã áp dụng giọng này cho tất cả các mục.", 5000)

    def _on_reset_voice_default(self) -> None:
        if self._project is None:
            return
        item_id = self._editor.current_item_id()
        item = self._project.get_item(item_id) if item_id else None
        if item is None:
            return
        item.voice = self._settings.default_voice_config()
        self._save_project()
        self._editor.reload()
        self.statusBar().showMessage("Đã khôi phục giọng mặc định.", 5000)

    def _on_save_voice_preset(self) -> None:
        voice = self._editor.current_voice()
        if voice is None:
            return
        name, accepted = QInputDialog.getText(self, "Lưu preset giọng", "Tên preset:")
        name = name.strip()
        if not accepted or not name:
            return
        existing_index = next(
            (i for i, preset in enumerate(self._settings.voice_presets)
             if preset.get("name", "").casefold() == name.casefold()),
            None,
        )
        if existing_index is not None:
            answer = QMessageBox.question(
                self,
                "Cập nhật preset?",
                f'Preset "{name}" đã có. Bạn muốn cập nhật bằng cài đặt giọng hiện tại không?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        preset = {
            "name": name,
            "voice_name": voice.voice_name,
            "rate": voice.rate,
            "pitch": voice.pitch,
        }
        if existing_index is None:
            self._settings.voice_presets.append(preset)
        else:
            self._settings.voice_presets[existing_index] = preset
        self._editor.set_voice_presets(self._settings.voice_presets)
        self._save_settings()
        self.statusBar().showMessage(f'Đã lưu preset "{name}".', 5000)

    def _on_apply_voice_preset(self, name: str) -> None:
        preset = next(
            (item for item in self._settings.voice_presets if item.get("name") == name),
            None,
        )
        if preset is None:
            return
        self._editor.apply_voice_config(
            VoiceConfig(
                voice_name=preset["voice_name"],
                rate=preset["rate"],
                pitch=preset["pitch"],
            )
        )
        self.statusBar().showMessage(f'Đã áp dụng preset "{name}".', 5000)

    def _on_delete_voice_preset(self, name: str) -> None:
        answer = QMessageBox.question(
            self,
            "Xóa preset giọng",
            f'Bạn có chắc muốn xóa preset "{name}" không?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._settings.voice_presets = [
            preset for preset in self._settings.voice_presets
            if preset.get("name") != name
        ]
        self._editor.set_voice_presets(self._settings.voice_presets)
        self._save_settings()
        self.statusBar().showMessage(f'Đã xóa preset "{name}".', 5000)

    def _choose_edit_dir(self) -> bool:
        start = self._settings.last_edit_dir or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục Edit", start)
        if not folder:
            return False
        self._settings.last_edit_dir = folder
        self._save_settings()
        self._update_edit_dir_label()
        return True

    def _export_to_edit(self) -> None:
        if self._project is None or self._busy:
            return
        if not self._settings.last_edit_dir and not self._choose_edit_dir():
            return
        target = Path(self._settings.last_edit_dir)

        self._save_project()
        readiness = self._pm.check_export_readiness(self._project, target)
        missing_images = [str(x) for x in readiness.get("missing_images", [])]
        missing_audios = [str(x) for x in readiness.get("missing_audios", [])]

        if missing_images or missing_audios or not readiness.get("ready", True):
            lines = ["Chưa thể xuất vì còn thiếu file:"]
            if missing_images:
                lines.append("\nẢnh PNG:")
                lines.extend(f"  • {name}" for name in missing_images)
            if missing_audios:
                lines.append("\nÂm thanh MP3:")
                lines.extend(f"  • {name}" for name in missing_audios)
            QMessageBox.warning(self, "Thiếu file", "\n".join(lines))
            return

        conflicts = [str(x) for x in readiness.get("existing_conflicts", [])]
        if conflicts:
            shown = "\n".join(f"  • {name}" for name in conflicts[:15])
            more = f"\n  ... và {len(conflicts) - 15} file khác" if len(conflicts) > 15 else ""
            answer = QMessageBox.question(
                self,
                "Ghi đè file?",
                f"Các file sau đã tồn tại trong thư mục Edit:\n{shown}{more}\n\nBạn có muốn ghi đè không?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        self._editor.release_audio()
        try:
            written = self._pm.export_to_edit(self._project, target, overwrite=True)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Xuất thất bại", f"Không xuất được file:\n{exc}")
            return
        destination = readiness.get("target_dir", target)
        QMessageBox.information(
            self, "Hoàn tất", f"Đã xuất {len(written)} file vào:\n{destination}"
        )

    def _coming_soon(self, message: str) -> None:
        QMessageBox.information(self, "Thông báo", message)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._busy:
            self._close_when_idle = True
            self.statusBar().showMessage(
                "Đang chờ tác vụ Threads hoàn tất rồi sẽ tự đóng...", 0
            )
            QMessageBox.information(
                self,
                "Tác vụ đang chạy",
                "Một tác vụ Threads đang chạy nên chưa thể đóng ngay.\n"
                "Ứng dụng sẽ tự đóng khi tác vụ kết thúc "
                "(nếu đang đăng nhập, hãy đóng cửa sổ trình duyệt Threads).",
            )
            event.ignore()
            return
        thread = self._task_thread
        if thread is not None and thread.isRunning():
            thread.wait(5000)
        voice_thread = self._voice_thread
        if voice_thread is not None and voice_thread.isRunning():
            voice_thread.wait(3000)
        if self._rvc_lifecycle_thread is not None or self._rvc_lifecycle_queue:
            self._rvc_close_requested = True
            self._rvc_lifecycle_pending = False
            self._queue_rvc_shutdown()
            event.ignore()
            return
        if self._rvc_shutdown_thread is not None and self._rvc_shutdown_thread.isRunning():
            event.ignore()
            return
        if not self._rvc_shutdown_done:
            self._rvc_shutdown_done = True
            if self._rvc_manager.state == "off":
                self._rvc_manager.shutdown()
            else:
                self.statusBar().showMessage("Đang dừng RVC trước khi đóng ứng dụng...")
                thread = ThreadsTaskThread(self._rvc_manager.shutdown, self)
                thread.succeeded.connect(self._on_rvc_shutdown_finished)
                thread.failed.connect(self._on_rvc_shutdown_failed)
                self._rvc_shutdown_thread = thread
                thread.start()
                event.ignore()
                return
        self._close_rvc_file_logging()
        self._editor.release_audio()
        self._save_project()
        self._save_settings()
        super().closeEvent(event)
