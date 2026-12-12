"""Shared data models and serialization contract for Threads Shorts Studio."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class ItemStatus(str, Enum):
    """Trạng thái xử lý của từng nội dung trong câu chuyện."""

    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    ERROR = "error"


STANDARD_ITEM_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("post", "Post", "post.png", "post.mp3"),
    ("comment_01", "Comment 01", "comment_01.png", "comment_01.mp3"),
    ("comment_02", "Comment 02", "comment_02.png", "comment_02.mp3"),
    ("comment_03", "Comment 03", "comment_03.png", "comment_03.mp3"),
    ("comment_04", "Comment 04", "comment_04.png", "comment_04.mp3"),
    ("comment_05", "Comment 05", "comment_05.png", "comment_05.mp3"),
)


@dataclass
class VoiceConfig:
    """Cấu hình giọng đọc TTS cho một nội dung riêng lẻ."""

    voice_name: str = "vi-VN-HoaiMyNeural"
    rate: str = "+0%"
    pitch: str = "+0Hz"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VoiceConfig:
        return cls(
            voice_name=str(data.get("voice_name", "vi-VN-HoaiMyNeural")),
            rate=str(data.get("rate", "+0%")),
            pitch=str(data.get("pitch", "+0Hz")),
        )


@dataclass
class ContentItem:
    """Một mục nội dung (Post hoặc Comment 01..05) trong một câu chuyện."""

    item_id: str
    label: str
    image_filename: str
    audio_filename: str
    author: str = ""
    post_url: str = ""
    likes: int = 0
    original_text: str = ""
    rule_normalized_text: str = ""
    normalized_text: str = ""
    diff_warnings: list[str] = field(default_factory=list)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    status: ItemStatus = ItemStatus.PENDING
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContentItem:
        raw_status = str(data.get("status", ItemStatus.PENDING.value))
        try:
            status = ItemStatus(raw_status)
        except ValueError:
            status = ItemStatus.PENDING

        return cls(
            item_id=str(data.get("item_id", "")),
            label=str(data.get("label", "")),
            image_filename=str(data.get("image_filename", "")),
            audio_filename=str(data.get("audio_filename", "")),
            author=str(data.get("author", "")),
            post_url=str(data.get("post_url", "")),
            likes=int(data.get("likes", 0)),
            original_text=str(data.get("original_text", "")),
            rule_normalized_text=str(data.get("rule_normalized_text", "")),
            normalized_text=str(data.get("normalized_text", "")),
            diff_warnings=[str(w) for w in data.get("diff_warnings", [])],
            voice=VoiceConfig.from_dict(data.get("voice", {})),
            status=status,
            error_message=str(data.get("error_message", "")),
        )


@dataclass
class CommentCandidate:
    """Một bình luận dự phòng được lưu lại để phục vụ nút đổi bình luận khác."""

    author: str
    post_url: str
    likes: int = 0
    original_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommentCandidate:
        return cls(
            author=str(data.get("author", "")),
            post_url=str(data.get("post_url", "")),
            likes=int(data.get("likes", 0)),
            original_text=str(data.get("original_text", "")),
        )


@dataclass
class StoryProject:
    """Toàn bộ dữ liệu của một câu chuyện (6 mục + metadata) lưu trong project.json."""

    story_id: str
    source_url: str = ""
    created_at: str = ""
    updated_at: str = ""
    items: list[ContentItem] = field(default_factory=list)
    comment_pool: list[CommentCandidate] = field(default_factory=list)

    @classmethod
    def create_default(
        cls, story_id: str, default_voice: VoiceConfig | None = None
    ) -> StoryProject:
        now = datetime.now().isoformat(timespec="seconds")
        base_voice = default_voice or VoiceConfig()
        items = [
            ContentItem(
                item_id=item_id,
                label=label,
                image_filename=img_name,
                audio_filename=aud_name,
                voice=VoiceConfig(
                    voice_name=base_voice.voice_name,
                    rate=base_voice.rate,
                    pitch=base_voice.pitch,
                ),
            )
            for item_id, label, img_name, aud_name in STANDARD_ITEM_SPECS
        ]
        return cls(
            story_id=story_id,
            created_at=now,
            updated_at=now,
            items=items,
        )

    def get_item(self, item_id: str) -> ContentItem | None:
        for item in self.items:
            if item.item_id == item_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "source_url": self.source_url,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "items": [item.to_dict() for item in self.items],
            "comment_pool": [c.to_dict() for c in self.comment_pool],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StoryProject:
        return cls(
            story_id=str(data.get("story_id", "story_001")),
            source_url=str(data.get("source_url", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            items=[ContentItem.from_dict(x) for x in data.get("items", [])],
            comment_pool=[
                CommentCandidate.from_dict(x) for x in data.get("comment_pool", [])
            ],
        )


@dataclass
class DiscoveredPost:
    """Thông tin tóm tắt của một bài đăng tìm thấy ở Chế độ B (Khám phá trang chủ)."""

    author: str
    post_url: str
    likes: int
    has_video: bool
    preview_text: str


@dataclass
class AppSettings:
    """Cấu hình toàn cục của ứng dụng lưu tại data/settings.json."""

    last_edit_dir: str = ""
    default_voice_name: str = "vi-VN-HoaiMyNeural"
    default_rate: str = "+0%"
    default_pitch: str = "+0Hz"
    voice_presets: list[dict[str, str]] = field(default_factory=list)
    prepend_lead_in: bool = True
    replace_newlines_with_period: bool = True
    min_discovery_likes: int = 3000
    short_comment_max_len: int = 4
    short_comment_min_likes: int = 100
    ollama_model: str = "qwen2.5:7b"
    ollama_url: str = "http://localhost:11434"
    rvc_enabled: bool = False
    rvc_root: str = r"E:\AAI\RVC20260718Nvidia50x0\RVC20260718Nvidia50x0"
    rvc_model: str = "Furina_e940_s11280.pth"
    rvc_index: str = ""
    rvc_f0_method: str = "rmvpe"
    rvc_transpose: int = 0
    rvc_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)

    def default_voice_config(self) -> VoiceConfig:
        return VoiceConfig(
            voice_name=self.default_voice_name,
            rate=self.default_rate,
            pitch=self.default_pitch,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppSettings:
        raw_profiles = data.get("rvc_profiles", {})
        rvc_profiles: dict[str, dict[str, Any]] = {}
        if isinstance(raw_profiles, dict):
            for model, profile in raw_profiles.items():
                if not isinstance(profile, dict):
                    continue
                try:
                    transpose = int(profile.get("transpose", 0))
                except (TypeError, ValueError):
                    transpose = 0
                rvc_profiles[str(model)] = {
                    "index": str(profile.get("index", "")),
                    "transpose": transpose,
                }
        return cls(
            last_edit_dir=str(data.get("last_edit_dir", "")),
            default_voice_name=str(data.get("default_voice_name", "vi-VN-HoaiMyNeural")),
            default_rate=str(data.get("default_rate", "+0%")),
            default_pitch=str(data.get("default_pitch", "+0Hz")),
            voice_presets=[
                {
                    "name": str(preset.get("name", "")),
                    "voice_name": str(preset.get("voice_name", "vi-VN-HoaiMyNeural")),
                    "rate": str(preset.get("rate", "+0%")),
                    "pitch": str(preset.get("pitch", "+0Hz")),
                }
                for preset in data.get("voice_presets", [])
                if isinstance(preset, dict) and str(preset.get("name", "")).strip()
            ] if isinstance(data.get("voice_presets", []), list) else [],
            prepend_lead_in=bool(data.get("prepend_lead_in", True)),
            replace_newlines_with_period=bool(
                data.get("replace_newlines_with_period", True)
            ),
            min_discovery_likes=int(data.get("min_discovery_likes", 3000)),
            short_comment_max_len=int(data.get("short_comment_max_len", 4)),
            short_comment_min_likes=int(data.get("short_comment_min_likes", 100)),
            ollama_model=str(data.get("ollama_model", "qwen2.5:7b")),
            ollama_url=str(data.get("ollama_url", "http://localhost:11434")),
            rvc_enabled=bool(data.get("rvc_enabled", False)),
            rvc_root=str(
                data.get(
                    "rvc_root",
                    r"E:\AAI\RVC20260718Nvidia50x0\RVC20260718Nvidia50x0",
                )
            ),
            rvc_model=str(data.get("rvc_model", "Furina_e940_s11280.pth")),
            rvc_index=str(data.get("rvc_index", "")),
            rvc_f0_method=str(data.get("rvc_f0_method", "rmvpe")),
            rvc_transpose=int(data.get("rvc_transpose", 0)),
            rvc_profiles=rvc_profiles,
        )
