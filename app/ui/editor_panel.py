from __future__ import annotations

import difflib
import html
import re
from pathlib import Path

from PySide6.QtCore import QLocale, Qt, QUrl, Signal
from PySide6.QtGui import QPixmap, QResizeEvent
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from app.core.project_manager import ProjectManager
from app.core.tts_engine import VoiceInfo
from app.models import ContentItem, VoiceConfig

DEFAULT_VOICES = ["vi-VN-HoaiMyNeural", "vi-VN-NamMinhNeural"]
RATE_MIN, RATE_MAX = -50, 50
PITCH_MIN, PITCH_MAX = -30, 30

_TOKEN_RE = re.compile(r"\s+|\w+|[^\w\s]", re.UNICODE)
_DIFF_BG = "#C8F0D0"


def format_rate(value: int) -> str:
    return f"{value:+d}%"


def format_pitch(value: int) -> str:
    return f"{value:+d}Hz"


def _parse_signed(text: str, suffix: str, low: int, high: int) -> int:
    match = re.fullmatch(rf"\s*([+-]?\d+)\s*{re.escape(suffix)}\s*", text or "", re.IGNORECASE)
    if not match:
        return 0
    return max(low, min(high, int(match.group(1))))


def build_diff_html(original: str, normalized: str) -> str:
    """HTML của văn bản chuẩn hóa, tô nền xanh nhạt các cụm khác so với bản gốc."""
    a = _TOKEN_RE.findall(original or "")
    b = _TOKEN_RE.findall(normalized or "")
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    parts: list[str] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        segment = "".join(b[j1:j2])
        if not segment:
            continue
        escaped = html.escape(segment).replace("\n", "<br>")
        if tag == "equal":
            parts.append(escaped)
        else:
            parts.append(f'<span style="background-color:{_DIFF_BG};">{escaped}</span>')
    body = "".join(parts)
    return f'<div style="font-size:10pt; color:#1F2328;">{body}</div>'


class ScaledImageLabel(QLabel):
    """QLabel hiển thị ảnh, tự co giãn giữ đúng tỷ lệ khi đổi kích thước."""

    def __init__(self, placeholder: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._placeholder = placeholder
        self._source = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.setMinimumSize(200, 150)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("background: #FFFFFF; color: #7A828E;")
        self._refresh()

    def set_image(self, path: Path | None) -> None:
        pixmap = QPixmap()
        if path is not None and Path(path).is_file():
            pixmap = QPixmap(str(path))
        self._source = pixmap
        self._refresh()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        if self._source.isNull():
            self.setText(self._placeholder)
            return
        target = self.contentsRect().size()
        if target.width() < 2 or target.height() < 2:
            return
        scaled = self._source.scaled(
            target,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.setPixmap(scaled)


class EditorPanel(QWidget):
    """Xem ảnh, sửa văn bản chuẩn hóa và cấu hình giọng đọc cho một ContentItem."""

    item_changed = Signal(str)
    retake_image_requested = Signal(str)
    swap_comment_requested = Signal(str)
    apply_voice_all_requested = Signal()
    reset_voice_default_requested = Signal()
    regenerate_audio_requested = Signal(str)
    lead_in_changed = Signal(bool)
    save_voice_preset_requested = Signal()
    apply_voice_preset_requested = Signal(str)
    delete_voice_preset_requested = Signal(str)
    rvc_enabled_changed = Signal(bool)
    rvc_model_changed = Signal(str)
    rvc_index_changed = Signal(str)
    rvc_transpose_changed = Signal(int)
    rvc_assets_refresh_requested = Signal()

    def __init__(self, project_manager: ProjectManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pm = project_manager
        self._story_id: str = ""
        self._item: ContentItem | None = None
        self._loading = False
        self._player: QMediaPlayer | None = None
        self._audio_out: QAudioOutput | None = None

        self._build_ui()
        self.set_available_voices(DEFAULT_VOICES)
        self._update_voice_labels()
        self._set_controls_enabled(False)

    def _build_ui(self) -> None:
        self._title = QLabel("Chưa chọn mục")
        self._title.setStyleSheet("font-weight: 700; font-size: 12pt; color: #1F2328;")

        self._image = ScaledImageLabel("Chưa có ảnh chụp trong Preview")
        self._retake_btn = QPushButton("Chụp lại ảnh này")
        self._retake_btn.clicked.connect(self._on_retake_clicked)
        self._swap_btn = QPushButton("Chọn bình luận khác")
        self._swap_btn.clicked.connect(self._on_swap_clicked)

        img_btn_row = QHBoxLayout()
        img_btn_row.addWidget(self._retake_btn)
        img_btn_row.addWidget(self._swap_btn)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 8, 0)
        left_layout.addWidget(self._image, 1)
        left_layout.addLayout(img_btn_row)

        self._original_edit = QPlainTextEdit()
        self._original_edit.setReadOnly(True)
        self._original_edit.setMinimumHeight(90)
        self._original_edit.setStyleSheet("background: #F3F4F6;")
        self._restore_btn = QPushButton("Khôi phục gốc")
        self._restore_btn.clicked.connect(self._on_restore_original)

        self._normalized_edit = QPlainTextEdit()
        self._normalized_edit.setMinimumHeight(110)
        self._normalized_edit.setPlaceholderText("Văn bản dùng để tạo giọng đọc (TTS)...")
        self._normalized_edit.textChanged.connect(self._on_normalized_changed)

        self._diff_view = QTextBrowser()
        self._diff_view.setMinimumHeight(80)
        self._diff_view.setMaximumHeight(140)

        self._warning_label = QLabel()
        self._warning_label.setWordWrap(True)
        self._warning_label.setStyleSheet("color: #C05A00;")
        self._warning_label.setVisible(False)

        text_box = QGroupBox("Văn bản")
        text_layout = QVBoxLayout(text_box)
        header = QHBoxLayout()
        header.addWidget(QLabel("Văn bản gốc"))
        header.addStretch(1)
        header.addWidget(self._restore_btn)
        text_layout.addLayout(header)
        text_layout.addWidget(self._original_edit)
        text_layout.addWidget(QLabel("Văn bản chuẩn hóa (TTS)"))
        text_layout.addWidget(self._normalized_edit)
        text_layout.addWidget(QLabel("So sánh với bản gốc (nền xanh = phần thay đổi)"))
        text_layout.addWidget(self._diff_view)
        text_layout.addWidget(self._warning_label)

        self._voice_combo = QComboBox()
        self._voice_combo.currentIndexChanged.connect(self._on_voice_changed)
        self._language_combo = QComboBox()
        self._language_combo.currentIndexChanged.connect(self._on_language_changed)
        self._available_voices: list[VoiceInfo] = []
        self._voice_preset_combo = QComboBox()
        self._save_voice_preset_btn = QPushButton("Lưu preset...")
        self._save_voice_preset_btn.clicked.connect(self.save_voice_preset_requested.emit)
        self._apply_voice_preset_btn = QPushButton("Áp dụng")
        self._apply_voice_preset_btn.clicked.connect(self._apply_selected_voice_preset)
        self._delete_voice_preset_btn = QPushButton("Xóa preset")
        self._delete_voice_preset_btn.clicked.connect(self._delete_selected_voice_preset)

        self._rate_slider = QSlider(Qt.Orientation.Horizontal)
        self._rate_slider.setRange(RATE_MIN, RATE_MAX)
        self._rate_slider.valueChanged.connect(self._on_voice_changed)
        self._rate_label = QLabel()
        self._rate_label.setMinimumWidth(60)

        self._pitch_slider = QSlider(Qt.Orientation.Horizontal)
        self._pitch_slider.setRange(PITCH_MIN, PITCH_MAX)
        self._pitch_slider.valueChanged.connect(self._on_voice_changed)
        self._pitch_label = QLabel()
        self._pitch_label.setMinimumWidth(60)

        self._apply_all_btn = QPushButton("Áp dụng giọng này cho tất cả")
        self._apply_all_btn.clicked.connect(self.apply_voice_all_requested.emit)
        self._reset_voice_btn = QPushButton("Khôi phục giọng mặc định")
        self._reset_voice_btn.clicked.connect(self.reset_voice_default_requested.emit)
        self._regen_btn = QPushButton("Tạo lại âm thanh")
        self._regen_btn.clicked.connect(self._on_regenerate_clicked)
        self._listen_btn = QPushButton("Nghe thử")
        self._listen_btn.clicked.connect(self._toggle_playback)
        self._lead_in_check = QCheckBox("Chèn '1 2 3.' đầu đoạn đọc (chống hụt chữ)")
        self._lead_in_check.setChecked(True)
        self._lead_in_check.toggled.connect(self._on_lead_in_toggled)
        self._audio_status_label = QLabel("Âm thanh: Chưa có MP3")
        self._audio_status_label.setStyleSheet("color: #7A828E;")
        self._rvc_check = QCheckBox("Đổi giọng bằng RVC (Furina)")
        self._rvc_check.toggled.connect(self.rvc_enabled_changed.emit)
        self._rvc_model_combo = QComboBox()
        self._rvc_model_combo.currentIndexChanged.connect(self._emit_rvc_model_changed)
        self._rvc_refresh_btn = QPushButton("Làm mới")
        self._rvc_refresh_btn.clicked.connect(self.rvc_assets_refresh_requested.emit)
        self._rvc_index_combo = QComboBox()
        self._rvc_index_combo.currentIndexChanged.connect(self._emit_rvc_index_changed)
        self._rvc_transpose_spin = QSpinBox()
        self._rvc_transpose_spin.setRange(-24, 24)
        self._rvc_transpose_spin.valueChanged.connect(self.rvc_transpose_changed.emit)
        self._rvc_state_label = QLabel("RVC: off")
        self._rvc_state_label.setStyleSheet("color: #7A828E;")

        voice_box = QGroupBox("Giọng đọc")
        grid = QGridLayout(voice_box)
        grid.addWidget(QLabel("Ngôn ngữ"), 0, 0)
        grid.addWidget(self._language_combo, 0, 1, 1, 2)
        grid.addWidget(QLabel("Giọng"), 1, 0)
        grid.addWidget(self._voice_combo, 1, 1, 1, 2)
        grid.addWidget(QLabel("Preset giọng"), 2, 0)
        grid.addWidget(self._voice_preset_combo, 2, 1)
        preset_buttons = QHBoxLayout()
        preset_buttons.addWidget(self._save_voice_preset_btn)
        preset_buttons.addWidget(self._apply_voice_preset_btn)
        preset_buttons.addWidget(self._delete_voice_preset_btn)
        grid.addLayout(preset_buttons, 2, 2)
        grid.addWidget(QLabel("Tốc độ"), 3, 0)
        grid.addWidget(self._rate_slider, 3, 1)
        grid.addWidget(self._rate_label, 3, 2)
        grid.addWidget(QLabel("Cao độ"), 4, 0)
        grid.addWidget(self._pitch_slider, 4, 1)
        grid.addWidget(self._pitch_label, 4, 2)
        grid.setColumnStretch(1, 1)

        row1 = QHBoxLayout()
        row1.addWidget(self._apply_all_btn)
        row1.addWidget(self._reset_voice_btn)
        row2 = QHBoxLayout()
        row2.addWidget(self._regen_btn)
        row2.addWidget(self._listen_btn)
        grid.addWidget(self._lead_in_check, 5, 0, 1, 3)
        grid.addLayout(row1, 6, 0, 1, 3)
        grid.addLayout(row2, 7, 0, 1, 3)
        grid.addWidget(self._audio_status_label, 8, 0, 1, 3)
        grid.addWidget(self._rvc_check, 9, 0, 1, 3)
        grid.addWidget(QLabel("Model RVC"), 10, 0)
        grid.addWidget(self._rvc_model_combo, 10, 1)
        grid.addWidget(self._rvc_refresh_btn, 10, 2)
        grid.addWidget(QLabel("Index"), 11, 0)
        grid.addWidget(self._rvc_index_combo, 11, 1, 1, 2)
        grid.addWidget(QLabel("Cao độ (nửa cung)"), 12, 0)
        grid.addWidget(self._rvc_transpose_spin, 12, 1, 1, 2)
        grid.addWidget(self._rvc_state_label, 13, 0, 1, 3)

        right_inner = QWidget()
        right_layout = QVBoxLayout(right_inner)
        right_layout.setContentsMargins(8, 0, 4, 0)
        right_layout.addWidget(text_box)
        right_layout.addWidget(voice_box)
        right_layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(right_inner)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(scroll)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setChildrenCollapsible(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 8, 8, 8)
        root.addWidget(self._title)
        root.addWidget(splitter, 1)

        self._controls = [
            self._retake_btn,
            self._restore_btn,
            self._normalized_edit,
            self._language_combo,
            self._voice_combo,
            self._voice_preset_combo,
            self._save_voice_preset_btn,
            self._apply_voice_preset_btn,
            self._delete_voice_preset_btn,
            self._rate_slider,
            self._pitch_slider,
            self._apply_all_btn,
            self._reset_voice_btn,
            self._regen_btn,
            self._listen_btn,
            self._rvc_check,
            self._rvc_model_combo,
            self._rvc_refresh_btn,
            self._rvc_index_combo,
            self._rvc_transpose_spin,
        ]

    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in self._controls:
            widget.setEnabled(enabled)
        has_presets = self._voice_preset_combo.count() > 0
        self._apply_voice_preset_btn.setEnabled(enabled and has_presets)
        self._delete_voice_preset_btn.setEnabled(enabled and has_presets)
        can_swap = enabled and self._item is not None and self._item.item_id != "post"
        self._swap_btn.setEnabled(can_swap)

    def set_available_voices(self, voices: list[str] | list[VoiceInfo]) -> None:
        current_name = self._voice_name()
        infos: list[VoiceInfo] = []
        seen: set[str] = set()
        for voice in voices:
            info = voice if isinstance(voice, VoiceInfo) else VoiceInfo(
                short_name=voice,
                gender="",
                locale="-".join(voice.split("-")[:2]) if "-" in voice else "und",
            )
            if info.short_name and info.short_name not in seen:
                infos.append(info)
                seen.add(info.short_name)
        if current_name and current_name not in seen:
            infos.append(VoiceInfo(current_name, "", "-".join(current_name.split("-")[:2])))
        self._available_voices = infos

        locales = sorted({voice.locale for voice in infos}, key=self._language_label)
        selected_locale = next(
            (voice.locale for voice in infos if voice.short_name == current_name),
            locales[0] if locales else "",
        )
        self._language_combo.blockSignals(True)
        self._language_combo.clear()
        for locale in locales:
            self._language_combo.addItem(self._language_label(locale), locale)
        selected_index = self._language_combo.findData(selected_locale)
        self._language_combo.setCurrentIndex(max(selected_index, 0))
        self._language_combo.blockSignals(False)
        self._populate_voice_combo(selected_locale, current_name)

    @staticmethod
    def _language_label(locale: str) -> str:
        parts = locale.replace("_", "-").split("-")
        language_code = parts[0].lower()
        labels = {
            "de": "Tiếng Đức", "en": "Tiếng Anh", "es": "Tiếng Tây Ban Nha",
            "fr": "Tiếng Pháp", "it": "Tiếng Ý", "ja": "Tiếng Nhật",
            "ko": "Tiếng Hàn", "pt": "Tiếng Bồ Đào Nha", "vi": "Tiếng Việt",
            "zh": "Tiếng Trung",
        }
        language_name = labels.get(language_code)
        if not language_name:
            language_name = QLocale(locale.replace("-", "_")).nativeLanguageName() or language_code
        region_code = next((part.upper() for part in parts[1:] if len(part) == 2), "")
        if not region_code:
            return language_name
        regions = {
            "AE": "UAE", "AR": "Argentina", "AT": "Áo", "AU": "Úc",
            "BR": "Brazil", "CA": "Canada", "CH": "Thụy Sĩ", "CN": "Trung Quốc",
            "DE": "Đức", "ES": "Tây Ban Nha", "FR": "Pháp", "GB": "Anh",
            "HK": "Hồng Kông", "IE": "Ireland", "IN": "Ấn Độ", "IT": "Ý",
            "JP": "Nhật Bản", "KR": "Hàn Quốc", "MX": "Mexico", "NL": "Hà Lan",
            "NZ": "New Zealand", "PH": "Philippines", "PT": "Bồ Đào Nha",
            "RU": "Nga", "SA": "Ả Rập Xê Út", "SG": "Singapore", "TW": "Đài Loan",
            "US": "Mỹ", "VN": "Việt Nam",
        }
        region_name = regions.get(region_code)
        if not region_name:
            region_name = QLocale(f"en_{region_code}").nativeCountryName() or region_code
        return f"{language_name} ({region_name})"

    def _populate_voice_combo(self, locale: str, selected_name: str = "") -> None:
        self._voice_combo.blockSignals(True)
        self._voice_combo.clear()
        matching = [voice for voice in self._available_voices if voice.locale == locale]
        matching.sort(key=lambda voice: (voice.friendly_name or voice.short_name).casefold())
        for voice in matching:
            label = voice.friendly_name or voice.short_name
            if voice.gender:
                label = f"{label} ({voice.gender})"
            self._voice_combo.addItem(label, voice.short_name)
        selected_index = self._voice_combo.findData(selected_name)
        self._voice_combo.setCurrentIndex(max(selected_index, 0))
        self._voice_combo.blockSignals(False)
    def set_voice_presets(self, presets: list[dict[str, str]]) -> None:
        current = self._voice_preset_combo.currentText()
        self._voice_preset_combo.blockSignals(True)
        self._voice_preset_combo.clear()
        for preset in presets:
            name = preset.get("name", "").strip()
            if name:
                self._voice_preset_combo.addItem(name, name)
        index = self._voice_preset_combo.findText(current) if current else 0
        self._voice_preset_combo.setCurrentIndex(max(index, 0))
        self._voice_preset_combo.blockSignals(False)
        has_presets = self._voice_preset_combo.count() > 0
        self._apply_voice_preset_btn.setEnabled(has_presets)
        self._delete_voice_preset_btn.setEnabled(has_presets)

    def _apply_selected_voice_preset(self) -> None:
        name = str(self._voice_preset_combo.currentData() or "")
        if name:
            self.apply_voice_preset_requested.emit(name)

    def _delete_selected_voice_preset(self) -> None:
        name = str(self._voice_preset_combo.currentData() or "")
        if name:
            self.delete_voice_preset_requested.emit(name)

    def apply_voice_config(self, voice: VoiceConfig) -> None:
        if self._item is None:
            return
        self._loading = True
        try:
            self._load_voice(voice)
            self._item.voice = VoiceConfig(
                voice_name=voice.voice_name, rate=voice.rate, pitch=voice.pitch
            )
        finally:
            self._loading = False
        self.item_changed.emit(self._item.item_id)

    def _voice_name(self) -> str:
        return str(self._voice_combo.currentData() or self._voice_combo.currentText())

    def _on_language_changed(self, *_args: object) -> None:
        locale = str(self._language_combo.currentData() or "")
        self._populate_voice_combo(locale)
        self._on_voice_changed()

    def set_item(self, story_id: str, item: ContentItem) -> None:
        self.release_audio()
        self._story_id = story_id
        self._item = item
        self._loading = True
        try:
            self._title.setText(item.label)
            self._image.set_image(self._pm.preview_image_path(story_id, item))
            self._original_edit.setPlainText(item.original_text)
            self._normalized_edit.setPlainText(item.normalized_text)
            self._update_diff()
            self._update_warnings()
            self._load_voice(item.voice)
            self._update_audio_status()
        finally:
            self._loading = False
        self._set_controls_enabled(True)

    def clear(self) -> None:
        self.release_audio()
        self._item = None
        self._loading = True
        try:
            self._title.setText("Chưa chọn mục")
            self._image.set_image(None)
            self._original_edit.clear()
            self._normalized_edit.clear()
            self._diff_view.clear()
            self._warning_label.setVisible(False)
            self._audio_status_label.setText("Âm thanh: Chưa có MP3")
            self._audio_status_label.setStyleSheet("color: #7A828E;")
        finally:
            self._loading = False
        self._set_controls_enabled(False)

    def reload(self) -> None:
        """Nạp lại giao diện từ ContentItem hiện tại (sau khi dữ liệu bị đổi từ bên ngoài)."""
        if self._item is not None:
            self.set_item(self._story_id, self._item)

    def refresh_media(self) -> None:
        """Gọi sau khi ảnh/MP3 được tạo lại: nhả file MP3 và nạp lại ảnh."""
        self.release_audio()
        if self._item is not None:
            self._image.set_image(self._pm.preview_image_path(self._story_id, self._item))
            self._update_audio_status()

    def set_lead_in_enabled(self, enabled: bool) -> None:
        self._lead_in_check.blockSignals(True)
        self._lead_in_check.setChecked(bool(enabled))
        self._lead_in_check.blockSignals(False)

    def set_rvc_enabled(self, enabled: bool) -> None:
        self._rvc_check.blockSignals(True)
        self._rvc_check.setChecked(bool(enabled))
        self._rvc_check.blockSignals(False)

    def set_rvc_state(self, state: str) -> None:
        labels = {
            "off": "tắt",
            "starting": "đang khởi động",
            "ready": "sẵn sàng",
            "error": "lỗi",
        }
        self._rvc_state_label.setText(f"RVC: {labels.get(state, state)}")
        color = "#2E9A55" if state == "ready" else "#C05A00" if state == "error" else "#7A828E"
        self._rvc_state_label.setStyleSheet(f"color: {color};")

    def set_rvc_assets(
        self,
        models: list[str],
        indexes: list[str],
        selected_model: str,
        selected_index: str,
        transpose: int,
    ) -> None:
        self._rvc_model_combo.blockSignals(True)
        self._rvc_model_combo.clear()
        for model in models:
            self._rvc_model_combo.addItem(model, model)
        if selected_model and selected_model not in models:
            self._rvc_model_combo.addItem(f"{selected_model} (không tìm thấy)", selected_model)
        model_index = self._rvc_model_combo.findData(selected_model)
        if model_index >= 0:
            self._rvc_model_combo.setCurrentIndex(model_index)
        self._rvc_model_combo.blockSignals(False)

        self._rvc_index_combo.blockSignals(True)
        self._rvc_index_combo.clear()
        self._rvc_index_combo.addItem("(không dùng)", "")
        for index_path in indexes:
            self._rvc_index_combo.addItem(Path(index_path).name, index_path)
        if selected_index and selected_index not in indexes:
            self._rvc_index_combo.addItem(
                f"{Path(selected_index).name} (không tìm thấy)", selected_index
            )
        index_index = self._rvc_index_combo.findData(selected_index)
        self._rvc_index_combo.setCurrentIndex(max(index_index, 0))
        self._rvc_index_combo.blockSignals(False)

        self._rvc_transpose_spin.blockSignals(True)
        self._rvc_transpose_spin.setValue(int(transpose))
        self._rvc_transpose_spin.blockSignals(False)

    def _emit_rvc_model_changed(self, _index: int) -> None:
        self.rvc_model_changed.emit(str(self._rvc_model_combo.currentData() or ""))

    def _emit_rvc_index_changed(self, _index: int) -> None:
        self.rvc_index_changed.emit(str(self._rvc_index_combo.currentData() or ""))

    def _on_lead_in_toggled(self, checked: bool) -> None:
        if not self._loading:
            self.lead_in_changed.emit(bool(checked))

    def _update_audio_status(self) -> None:
        if self._item is None:
            self._audio_status_label.setText("Âm thanh: Chưa có MP3")
            self._audio_status_label.setStyleSheet("color: #7A828E;")
            return
        audio_path = Path(self._pm.preview_audio_path(self._story_id, self._item))
        if audio_path.is_file() and audio_path.stat().st_size > 0:
            size_kb = audio_path.stat().st_size / 1024
            self._audio_status_label.setText(
                f"Âm thanh: Đã có {self._item.audio_filename} ({size_kb:.1f} KB)"
            )
            self._audio_status_label.setStyleSheet("color: #2E9A55;")
        else:
            self._audio_status_label.setText("Âm thanh: Chưa có MP3 trong Preview")
            self._audio_status_label.setStyleSheet("color: #7A828E;")

    def current_item_id(self) -> str | None:
        return self._item.item_id if self._item is not None else None

    def current_voice(self) -> VoiceConfig | None:
        if self._item is None:
            return None
        return self._voice_from_widgets()

    def release_audio(self) -> None:
        """Dừng phát và nhả file MP3 (cần thiết trên Windows trước khi ghi đè file)."""
        if self._player is not None:
            self._player.stop()
            self._player.setSource(QUrl())
        self._listen_btn.setText("Nghe thử")

    def _on_normalized_changed(self) -> None:
        if self._loading or self._item is None:
            return
        self._commit_text()

    def _commit_text(self) -> None:
        if self._item is None:
            return
        self._item.normalized_text = self._normalized_edit.toPlainText()
        self._update_diff()
        self.item_changed.emit(self._item.item_id)

    def _on_restore_original(self) -> None:
        if self._item is None:
            return
        self._normalized_edit.blockSignals(True)
        self._normalized_edit.setPlainText(self._item.original_text)
        self._normalized_edit.blockSignals(False)
        self._commit_text()

    def _update_diff(self) -> None:
        if self._item is None:
            self._diff_view.clear()
            return
        self._diff_view.setHtml(
            build_diff_html(self._item.original_text, self._normalized_edit.toPlainText())
        )

    def _update_warnings(self) -> None:
        warnings = list(self._item.diff_warnings) if self._item is not None else []
        if warnings:
            self._warning_label.setText("\n".join(f"⚠ {w}" for w in warnings))
            self._warning_label.setVisible(True)
        else:
            self._warning_label.clear()
            self._warning_label.setVisible(False)

    def _load_voice(self, voice: VoiceConfig) -> None:
        name = voice.voice_name
        idx = self._voice_combo.findData(name)
        if idx < 0 and name:
            self.set_available_voices([*self._available_voices, VoiceInfo(
                name, "", "-".join(name.split("-")[:2])
            )])
            idx = self._voice_combo.findData(name)
        locale = next((v.locale for v in self._available_voices if v.short_name == name), "")
        language_index = self._language_combo.findData(locale)
        self._language_combo.blockSignals(True)
        self._language_combo.setCurrentIndex(max(language_index, 0))
        self._language_combo.blockSignals(False)
        self._populate_voice_combo(locale, name)

        self._rate_slider.blockSignals(True)
        self._rate_slider.setValue(_parse_signed(voice.rate, "%", RATE_MIN, RATE_MAX))
        self._rate_slider.blockSignals(False)
        self._pitch_slider.blockSignals(True)
        self._pitch_slider.setValue(_parse_signed(voice.pitch, "Hz", PITCH_MIN, PITCH_MAX))
        self._pitch_slider.blockSignals(False)
        self._update_voice_labels()

    def _voice_from_widgets(self) -> VoiceConfig:
        return VoiceConfig(
            voice_name=self._voice_name(),
            rate=format_rate(self._rate_slider.value()),
            pitch=format_pitch(self._pitch_slider.value()),
        )

    def _update_voice_labels(self) -> None:
        self._rate_label.setText(format_rate(self._rate_slider.value()))
        self._pitch_label.setText(format_pitch(self._pitch_slider.value()))

    def _on_voice_changed(self, *_args: object) -> None:
        self._update_voice_labels()
        if self._loading or self._item is None:
            return
        self._item.voice = self._voice_from_widgets()
        self.item_changed.emit(self._item.item_id)

    def _on_retake_clicked(self) -> None:
        if self._item is not None:
            self.retake_image_requested.emit(self._item.item_id)

    def _on_swap_clicked(self) -> None:
        if self._item is not None and self._item.item_id != "post":
            self.swap_comment_requested.emit(self._item.item_id)

    def _on_regenerate_clicked(self) -> None:
        if self._item is None:
            return
        self.release_audio()
        self.regenerate_audio_requested.emit(self._item.item_id)

    def _ensure_player(self) -> QMediaPlayer:
        if self._player is None:
            self._player = QMediaPlayer(self)
            self._audio_out = QAudioOutput(self)
            self._audio_out.setVolume(1.0)
            self._player.setAudioOutput(self._audio_out)
            self._player.playbackStateChanged.connect(self._on_playback_state)
            self._player.errorOccurred.connect(self._on_player_error)
        return self._player

    def _toggle_playback(self) -> None:
        if self._item is None:
            return
        if (
            self._player is not None
            and self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        ):
            self.release_audio()
            return
        path = Path(self._pm.preview_audio_path(self._story_id, self._item))
        if not path.is_file():
            QMessageBox.information(
                self,
                "Nghe thử",
                'Chưa có file MP3 cho mục này.\nHãy bấm "Tạo 6 MP3" hoặc "Tạo lại âm thanh" trước.',
            )
            return
        player = self._ensure_player()
        player.setSource(QUrl.fromLocalFile(str(path)))
        player.play()

    def _on_playback_state(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._listen_btn.setText("Dừng" if playing else "Nghe thử")

    def _on_player_error(self, error: QMediaPlayer.Error, message: str) -> None:
        if error == QMediaPlayer.Error.NoError:
            return
        self.release_audio()
        QMessageBox.warning(self, "Nghe thử", f"Không phát được file MP3.\n{message}")
