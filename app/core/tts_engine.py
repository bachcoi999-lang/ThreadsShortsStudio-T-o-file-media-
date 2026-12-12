"""Synchronous TTS interfaces backed by the asynchronous edge-tts package."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import aiohttp
import edge_tts

from app.models import VoiceConfig


@dataclass
class VoiceInfo:
    short_name: str
    gender: str
    locale: str
    friendly_name: str = ""


class TTSError(Exception):
    """Raised when a voice cannot be listed or audio cannot be generated."""


class TTSCancelledError(Exception):
    """Raised when the caller cancels an in-flight speech request."""


def prepare_tts_text(
    text: str,
    *,
    replace_newlines_with_period: bool = True,
    prepend_lead_in: bool = True,
    lead_in: str = "1 2 3.",
) -> str:
    """Prepare text for speech without changing the source project text."""
    if not text.strip():
        return ""

    if replace_newlines_with_period:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            if not line.endswith((".", "!", "?", "…", ":", ";")):
                lines[index] = line + "."
        cleaned = " ".join(lines)
    else:
        cleaned = text.strip()

    if prepend_lead_in and not cleaned.startswith("1 2 3"):
        cleaned = f"{lead_in.strip()} {cleaned}"
    return cleaned


class TTSEngine(ABC):
    """Provider-neutral interface for Edge TTS, RVC, and future engines."""

    @abstractmethod
    def list_voices(self, locale_prefix: str | None = None) -> list[VoiceInfo]:
        """Return available voices, optionally restricted to a locale prefix."""
        raise NotImplementedError

    @abstractmethod
    def synthesize(
        self,
        text: str,
        voice: VoiceConfig,
        output_path: Path,
        *,
        replace_newlines_with_period: bool = True,
        prepend_lead_in: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Render text to an audio file and return its path."""
        raise NotImplementedError


class _EmptyAudioFileError(OSError):
    """Internal retry signal for an absent or empty temporary audio file."""


class EdgeTTSEngine(TTSEngine):
    FALLBACK_VI_VOICES: ClassVar[list[VoiceInfo]] = [
        VoiceInfo("vi-VN-HoaiMyNeural", "Female", "vi-VN", "Hoài My"),
        VoiceInfo("vi-VN-NamMinhNeural", "Male", "vi-VN", "Nam Minh"),
    ]

    def list_voices(
        self,
        locale_prefix: str | None = None,
        fallback_on_error: bool = True,
    ) -> list[VoiceInfo]:
        try:
            raw_voices = asyncio.run(edge_tts.list_voices())
            voices = [
                VoiceInfo(
                    short_name=str(item["ShortName"]),
                    gender=str(item["Gender"]),
                    locale=str(item["Locale"]),
                    friendly_name=str(item.get("FriendlyName", "")),
                )
                for item in raw_voices
            ]
        except Exception as exc:
            if fallback_on_error:
                voices = list(self.FALLBACK_VI_VOICES)
            else:
                raise TTSError(f"Không thể tải danh sách giọng Edge TTS: {exc}") from exc

        if locale_prefix:
            prefix = locale_prefix.casefold()
            voices = [voice for voice in voices if voice.locale.casefold().startswith(prefix)]
        return sorted(
            voices,
            key=lambda voice: (
                not voice.locale.casefold().startswith("vi-"),
                voice.gender.casefold() != "female",
                voice.short_name.casefold(),
            ),
        )

    def synthesize(
        self,
        text: str,
        voice: VoiceConfig,
        output_path: Path,
        *,
        replace_newlines_with_period: bool = True,
        prepend_lead_in: bool = True,
        max_attempts: int = 3,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        prepared_text = prepare_tts_text(
            text,
            replace_newlines_with_period=replace_newlines_with_period,
            prepend_lead_in=prepend_lead_in,
        )
        if not prepared_text:
            raise ValueError("Văn bản đọc TTS đang trống.")
        if max_attempts < 1:
            raise ValueError("max_attempts phải lớn hơn hoặc bằng 1.")

        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = output_path.with_name(
            output_path.stem + ".tmp" + output_path.suffix
        )
        retriable_errors = (
            edge_tts.exceptions.EdgeTTSException,
            OSError,
            TimeoutError,
            aiohttp.ClientError,
        )
        last_error: Exception | None = None

        for attempt in range(max_attempts):
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise TTSCancelledError("Đã hủy tạo âm thanh.")
                temporary_path.unlink(missing_ok=True)
                communicator = edge_tts.Communicate(
                    prepared_text,
                    voice.voice_name,
                    rate=voice.rate,
                    pitch=voice.pitch,
                )

                async def save_audio() -> None:
                    save_task = asyncio.create_task(communicator.save(str(temporary_path)))
                    while not save_task.done():
                        if cancel_event is not None and cancel_event.is_set():
                            save_task.cancel()
                            await asyncio.gather(save_task, return_exceptions=True)
                            raise TTSCancelledError("Đã hủy tạo âm thanh.")
                        await asyncio.sleep(0.05)
                    await save_task

                asyncio.run(save_audio())
                if cancel_event is not None and cancel_event.is_set():
                    raise TTSCancelledError("Đã hủy tạo âm thanh.")
                if not temporary_path.is_file() or temporary_path.stat().st_size <= 0:
                    raise _EmptyAudioFileError("Edge TTS tạo file âm thanh rỗng.")
                os.replace(temporary_path, output_path)
                return output_path
            except TTSCancelledError:
                raise
            except retriable_errors as exc:
                last_error = exc
                if attempt + 1 < max_attempts:
                    time.sleep(0.8 * (attempt + 1))
            except Exception as exc:
                raise TTSError(f"Không thể tạo âm thanh bằng Edge TTS: {exc}") from exc
            finally:
                temporary_path.unlink(missing_ok=True)

        raise TTSError(
            f"Không thể tạo âm thanh sau {max_attempts} lần thử: {last_error}"
        ) from last_error
