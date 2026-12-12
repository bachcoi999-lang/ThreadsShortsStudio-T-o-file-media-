"""rvc_postprocess.py - Hau xu ly MP3 Edge TTS bang RVC, doi giong TAI CHO, giu nguyen ten .mp3.

Dat trong app/core/ canh rvc_client.py (khong sua rvc_client.py). Khong phu thuoc Qt.

Luong cho 1 file:  post.mp3 (Edge TTS) -> RVC -> WAV tam -> ffmpeg -> MP3 tam -> os.replace len post.mp3
- MP3 goc chi bi thay SAU KHI ca chuoi thanh cong. Neu loi o bat ky buoc nao, file goc giu nguyen.
- Phan con lai cua app (nghe thu, export, kiem tra file) van thay dung ten .mp3 nhu cu.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

try:  # khi nam trong package app.core
    from .rvc_client import RvcConfig, RvcError, RvcService
except ImportError:  # khi chay roi (thu nghiem)
    from rvc_client import RvcConfig, RvcError, RvcService

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def config_from_settings(s) -> RvcConfig:
    """Tao RvcConfig tu AppSettings (cac khoa rvc_* xem huong dan tich hop)."""
    return RvcConfig(
        root=s.rvc_root,
        model=s.rvc_model,
        index=(s.rvc_index or "").strip(),
        f0_method=s.rvc_f0_method,
        transpose=int(s.rvc_transpose),
    )


def find_ffmpeg(rvc_root: str) -> str:
    local = Path(rvc_root) / "ffmpeg.exe"
    if local.is_file():
        return str(local)
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise RvcError("Khong tim thay ffmpeg.exe (trong thu muc RVC hoac PATH) de ma hoa lai MP3.")


class RvcManager:
    """Giu 1 RvcService dung chung cho ca app. An toan khi goi tu nhieu luong."""

    def __init__(self) -> None:
        self._svc: RvcService | None = None
        self._key: tuple | None = None
        self._lock = threading.Lock()
        self.state = "off"          # off | starting | ready | error
        self.last_error = ""

    @staticmethod
    def _key_of(cfg: RvcConfig) -> tuple:
        # Chi doi thu muc goc/cong moi can khoi dong lai RVC. Doi model/index/cao do thi khong.
        return (cfg.root, cfg.port)

    def ensure_started(self, cfg: RvcConfig,
                       status: Callable[[str], None] | None = None) -> RvcService:
        """Chan toi ~40 giay lan dau (doi model: ~1-2 giay). CHI goi trong luong nen."""
        with self._lock:
            key = self._key_of(cfg)
            if self._svc is not None and self._key == key and self._svc.is_ready():
                c = self._svc.cfg
                if (c.model, c.index, c.transpose, c.f0_method) != \
                        (cfg.model, cfg.index, cfg.transpose, cfg.f0_method):
                    self.state = "starting"
                    if status:
                        status(f"Dang chuyen model RVC: {cfg.model} ...")
                    try:
                        self._svc.use_model(cfg.model, cfg.index, cfg.transpose, cfg.f0_method)
                    except RvcError as e:
                        self.state = "error"
                        self.last_error = str(e)
                        raise
                self.state = "ready"
                return self._svc
            if self._svc is not None:        # doi thu muc/cong hoac RVC da chet -> dung lai tu dau
                self._svc.stop()
                self._svc = None
            self.state = "starting"
            if status:
                status("Dang khoi dong RVC (khoang 40 giay lan dau)...")
            svc = RvcService(cfg)
            try:
                svc.start()
            except RvcError as e:
                self.state = "error"
                self.last_error = str(e)
                svc.stop()
                raise
            self._svc, self._key, self.state, self.last_error = svc, key, "ready", ""
            return svc

    def shutdown(self) -> None:
        """Goi trong closeEvent. Khong treo qua ~3 giay; neu dang khoi dong thi atexit se don."""
        if not self._lock.acquire(timeout=3):
            return
        try:
            if self._svc is not None:
                self._svc.stop()
            self._svc = None
            self.state = "off"
        finally:
            self._lock.release()


def rvc_convert_mp3_in_place(svc: RvcService, mp3_path: str | os.PathLike, rvc_root: str,
                             cancel_event: threading.Event | None = None) -> Path:
    mp3 = Path(mp3_path)
    if cancel_event is not None and cancel_event.is_set():
        raise RvcError("Da huy.")
    if not mp3.is_file() or mp3.stat().st_size == 0:
        raise RvcError(f"File MP3 nguon khong ton tai hoac rong: {mp3}")
    ffmpeg = find_ffmpeg(rvc_root)
    with tempfile.TemporaryDirectory(prefix=".rvc_", dir=str(mp3.parent)) as td:
        wav = svc.convert(mp3, td, cleanup_rvc_temp=True)
        tmp_mp3 = Path(td) / (mp3.stem + ".rvc.mp3")
        try:
            r = subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-i", str(wav), "-vn",
                 "-codec:a", "libmp3lame", "-q:a", "2", str(tmp_mp3)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            raise RvcError(f"Khong chay duoc ffmpeg de ma hoa MP3: {e}") from e
        if r.returncode != 0 or not tmp_mp3.is_file() or tmp_mp3.stat().st_size == 0:
            raise RvcError("ffmpeg ma hoa MP3 that bai: " + (r.stderr or "").strip()[:300])
        for attempt in range(8):             # Windows: file co the dang bi trinh phat giu
            try:
                os.replace(tmp_mp3, mp3)
                break
            except PermissionError:
                if attempt == 7:
                    raise RvcError(f"Khong ghi de duoc {mp3.name} (dang duoc mo/phat?). "
                                   "Hay dung phat am thanh roi thu lai.")
                time.sleep(0.4)
    return mp3


def rvc_process_files(manager: RvcManager, cfg: RvcConfig,
                      mp3_paths: Iterable[str | os.PathLike],
                      *, cancel_event: threading.Event | None = None,
                      status: Callable[[str], None] | None = None,
                      progress: Callable[[int, int, str], None] | None = None) -> dict[str, str]:
    """Doi giong TUAN TU cho danh sach MP3 (tai cho). Tra ve {duong_dan: thong_bao_loi}.

    Neu khong khoi dong duoc RVC, nem RvcError (tat ca MP3 goc van nguyen ven).
    """
    paths = [Path(p) for p in mp3_paths]
    errors: dict[str, str] = {}
    if not paths:
        return errors
    svc = manager.ensure_started(cfg, status)
    for i, p in enumerate(paths, 1):
        if cancel_event is not None and cancel_event.is_set():
            break
        if status:
            status(f"Dang doi giong bang RVC: {p.name} ({i}/{len(paths)})")
        try:
            rvc_convert_mp3_in_place(svc, p, cfg.root, cancel_event)
        except RvcError as e:
            errors[str(p)] = str(e)
        if progress:
            progress(i, len(paths), p.name)
    return errors
