"""rvc_client.py - Module nho, doc lap, de app (Python 3.13) goi RVC qua HTTP 127.0.0.1.

Chi dung thu vien chuan. Nhom chuc nang:
  - start(): khoi chay RVC (runtime\\python.exe rieng) neu chua chay, cho san sang, nap model 1 lan.
  - convert(src, out_dir): doi 1 file audio -> WAV, xu ly TUAN TU (co khoa), khong ghi de.
  - unload() / stop(): go model khoi GPU / tat RVC (chi tat tien trinh do module nay tu mo).

Dua tren release 2.3.260718 (Gradio 3.14). Endpoint/tham so da xac minh tren may nguoi dung:
  /run/infer_change_voice, /run/infer_convert, /run/infer_clean.
"""
from __future__ import annotations

import argparse
import atexit
import base64
import datetime as _dt
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

MIME = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac",
        ".m4a": "audio/mp4", ".ogg": "audio/ogg"}


class RvcError(Exception):
    """Loi de hieu, thong bao thang cho nguoi dung."""


def list_models(root: str | os.PathLike) -> list[str]:
    """Ten cac file .pth trong assets\\weights (de do vao o chon model)."""
    d = Path(root) / "assets" / "weights"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.glob("*.pth") if p.is_file())


def list_indexes(root: str | os.PathLike) -> list[str]:
    """Duong dan day du cac file .index tim thay: assets\\weights, indices, logs\\*\\added_*.index."""
    r = Path(root)
    found: list[Path] = []
    for folder in (r / "assets" / "weights", r / "indices"):
        if folder.is_dir():
            found += [p for p in folder.glob("*.index") if p.is_file()]
    logs = r / "logs"
    if logs.is_dir():
        found += [p for p in logs.glob("*/added_*.index") if p.is_file()]
    return sorted({str(p) for p in found})


@dataclass
class RvcConfig:
    root: str                      # thu muc goc RVC ($root)
    model: str                     # ten file .pth trong assets\weights
    index: str = ""                # duong dan .index (rong = khong dung)
    port: int = 7897
    f0_method: str = "rmvpe"       # pm | rmvpe | fcpe
    transpose: int = 0
    index_rate: float = 0.75
    resample_sr: int = 0
    rms_mix_rate: float = 0.25
    protect: float = 0.33
    request_timeout: float = 300.0
    startup_timeout: float = 180.0
    log_path: str = ""             # rong = %TEMP%\rvc_service.log
    warmup: bool = True            # lam nong 1 lan trong start()
    # --noautoopen: da xac minh (webui.py dong 113 + configs\config.py dong 200) -> khong tu mo trinh duyet
    extra_args: list[str] = field(default_factory=lambda: ["--noautoopen"])


class RvcService:
    def __init__(self, cfg: RvcConfig):
        self.cfg = cfg
        self._root = Path(cfg.root).resolve()
        self._proc: subprocess.Popen | None = None
        self._log_fh = None
        self._owned = False
        self._model_loaded = False
        self._lock = threading.RLock()       # chong 2 request cung luc (RLock: use_model goi load_model/warmup)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.log_path = cfg.log_path or str(Path(tempfile.gettempdir()) / "rvc_service.log")

    # ---------- HTTP ----------
    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.cfg.port}{path}"

    def is_ready(self) -> bool:
        try:
            with self._opener.open(self._url("/"), timeout=3) as r:
                return r.status == 200
        except Exception:
            return False

    def _port_busy(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.cfg.port), timeout=1):
                return True
        except OSError:
            return False

    def _post(self, api: str, data: list) -> dict:
        body = json.dumps({"data": data}).encode("utf-8")
        req = urllib.request.Request(self._url(f"/run/{api}"), data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self.cfg.request_timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise RvcError(f"RVC bao loi noi bo o '{api}' (HTTP {e.code}). "
                           f"Xem log RVC: {self.log_path}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout) as e:
            raise RvcError(f"Khong goi duoc RVC ({api}): {e}. RVC co dang chay khong?") from e
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise RvcError(f"Phan hoi RVC khong phai JSON ({api}).") from e
        if "data" not in obj:
            raise RvcError(f"RVC tra ve loi o '{api}': {str(obj)[:200]}. Xem log: {self.log_path}")
        return obj

    # ---------- vong doi ----------
    def start(self) -> None:
        if self.is_ready():
            self._owned = False
        else:
            if self._port_busy():
                raise RvcError(f"Cong {self.cfg.port} dang bi chuong trinh khac chiem "
                               f"(khong phai RVC dang san sang).")
            py = self._root / "runtime" / "python.exe"
            webui = self._root / "webui.py"
            if not py.is_file() or not webui.is_file():
                raise RvcError(f"Khong tim thay runtime\\python.exe hoac webui.py trong {self._root}")
            env = os.environ.copy()
            env["PATH"] = str(self._root / "runtime") + os.pathsep + env.get("PATH", "")
            env["GRADIO_ANALYTICS_ENABLED"] = "False"
            env["NO_PROXY"] = "localhost,127.0.0.1,::1," + env.get("NO_PROXY", "")
            cmd = [str(py), "-X", "utf8", "-I", "webui.py", "--pycmd", str(py),
                   "--port", str(self.cfg.port), *self.cfg.extra_args]
            flags = 0
            if sys.platform == "win32":
                flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            self._log_fh = open(self.log_path, "ab")
            self._proc = subprocess.Popen(cmd, cwd=str(self._root), env=env,
                                          stdin=subprocess.DEVNULL, stdout=self._log_fh,
                                          stderr=subprocess.STDOUT, creationflags=flags)
            self._owned = True
            atexit.register(self.stop)
            deadline = time.monotonic() + self.cfg.startup_timeout
            while True:
                if self._proc.poll() is not None:
                    raise RvcError(f"RVC tu tat khi khoi dong (ma {self._proc.returncode}). "
                                   f"Xem log: {self.log_path}")
                if self.is_ready():
                    break
                if time.monotonic() > deadline:
                    self.stop()
                    raise RvcError(f"RVC khong san sang sau {self.cfg.startup_timeout:.0f}s. "
                                   f"Xem log: {self.log_path}")
                time.sleep(1)
        self.load_model()
        if self.cfg.warmup:
            self.warmup()

    def warmup(self) -> None:
        """Doi thu 1 giay am thanh tong hop de lan doi that dau tien khong bi cham (khoi dong nguoi)."""
        import io
        import math
        import struct
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / 24000)))
                                   for i in range(24000)))
        audio = {"name": "warmup.wav",
                 "data": "data:audio/wav;base64," + base64.b64encode(buf.getvalue()).decode("ascii"),
                 "is_file": False}
        c = self.cfg
        payload = [0, audio, c.transpose, c.f0_method, "", c.index_rate,
                   c.resample_sr, c.rms_mix_rate, c.protect]
        with self._lock:
            obj = self._post("infer_convert", payload)
        res = obj["data"][1] if len(obj["data"]) > 1 else None
        if isinstance(res, dict) and res.get("name"):      # chi xoa file tam cua chinh request lam nong
            try:
                Path(res["name"]).unlink()
            except OSError:
                pass

    def load_model(self) -> None:
        model_file = self._root / "assets" / "weights" / self.cfg.model
        if not model_file.is_file():
            raise RvcError(f"Khong thay model: {model_file}")
        p = self.cfg.protect
        self._post("infer_change_voice", [self.cfg.model, p, p])
        self._model_loaded = True

    def use_model(self, model: str, index: str | None = None, transpose: int | None = None,
                  f0_method: str | None = None) -> None:
        """Doi model/tham so khi RVC DANG CHAY, khong khoi dong lai. Loi -> tra cau hinh cu."""
        mf = self._root / "assets" / "weights" / model
        if not mf.is_file():
            raise RvcError(f"Khong thay model: {mf}")
        c = self.cfg
        with self._lock:                       # doi cho request dang chay xong
            old = (c.model, c.index, c.transpose, c.f0_method)
            c.model = model
            if index is not None:
                c.index = index
            if transpose is not None:
                c.transpose = int(transpose)
            if f0_method is not None:
                c.f0_method = f0_method
            if model != old[0]:
                try:
                    self.load_model()
                    self.warmup()
                except RvcError:
                    c.model, c.index, c.transpose, c.f0_method = old
                    self._model_loaded = False   # lan convert sau se nap lai model cu
                    raise

    def unload(self) -> None:
        self._post("infer_clean", [])
        self._model_loaded = False

    def stop(self) -> None:
        """Chi tat tien trinh RVC do module nay tu mo."""
        if self._proc is not None and self._owned and self._proc.poll() is None:
            try:
                subprocess.run(["taskkill", "/PID", str(self._proc.pid), "/T", "/F"],
                               capture_output=True, timeout=15)
            except Exception:
                self._proc.kill()
            try:
                self._proc.wait(timeout=10)
            except Exception:
                pass
        if self._log_fh:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        self._proc = None
        self._model_loaded = False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    # ---------- chuyen doi ----------
    def convert(self, src: str | os.PathLike, out_dir: str | os.PathLike,
                cleanup_rvc_temp: bool = False) -> Path:
        """Doi 1 file -> WAV (48 kHz mono) trong out_dir. Tuan tu, khong ghi de, khong dung file nguon."""
        src = Path(src)
        out_dir = Path(out_dir)
        if not src.is_file() or src.stat().st_size == 0:
            raise RvcError(f"File nguon khong ton tai hoac rong: {src}")
        index = ""
        if self.cfg.index:
            ip = Path(self.cfg.index.strip().strip('"'))
            if not ip.is_file():
                raise RvcError(f"Khong thay file index: {ip}")
            if "trained" in str(ip):
                raise RvcError("Duong dan index chua chu 'trained'; RVC se tu doi thanh 'added'.")
            index = str(ip)
        audio = {"name": src.name,
                 "data": f"data:{MIME.get(src.suffix.lower(), 'application/octet-stream')};base64,"
                         + base64.b64encode(src.read_bytes()).decode("ascii"),
                 "is_file": False}
        c = self.cfg
        payload = [0, audio, c.transpose, c.f0_method, index, c.index_rate,
                   c.resample_sr, c.rms_mix_rate, c.protect]
        with self._lock:                                   # tuan tu
            if not self._model_loaded:
                self.load_model()
            obj = self._post("infer_convert", payload)
        info = str(obj["data"][0]) if obj["data"] else ""
        res = obj["data"][1] if len(obj["data"]) > 1 else None
        if "Success" not in info or not isinstance(res, dict) or not res.get("name"):
            raise RvcError(f"RVC chuyen doi that bai cho {src.name}: {info[:400]}")
        tmp_wav = Path(res["name"])
        if not tmp_wav.is_file() or tmp_wav.stat().st_size == 0:
            raise RvcError(f"RVC bao thanh cong nhung khong co file ket qua: {tmp_wav}")
        with open(tmp_wav, "rb") as f:
            if f.read(4) != b"RIFF":
                raise RvcError(f"File ket qua khong phai WAV hop le: {tmp_wav}")
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        n = 0
        while True:
            suffix = f"_{n}" if n else ""
            dst = out_dir / f"{src.stem}_rvc_{stamp}{suffix}.wav"
            try:
                with open(dst, "xb") as out, open(tmp_wav, "rb") as inp:
                    shutil.copyfileobj(inp, out)
                break
            except FileExistsError:
                n += 1
        if cleanup_rvc_temp:       # chi xoa dung file tam ma request nay tao ra
            try:
                tmp_wav.unlink()
            except OSError:
                pass
        return dst


def _main() -> int:
    ap = argparse.ArgumentParser(description="Smoke test rvc_client: doi 1 file qua RVC.")
    ap.add_argument("--root", default=r"E:\AAI\RVC20260718Nvidia50x0\RVC20260718Nvidia50x0")
    ap.add_argument("--model", default="Furina_e940_s11280.pth")
    ap.add_argument("--index", default="")
    ap.add_argument("--input", default=r"E:\AAI\test\batch_in\in_vi_2s.mp3")
    ap.add_argument("--output-dir", default=r"E:\AAI\test\client_out")
    ap.add_argument("--port", type=int, default=7897)
    ap.add_argument("--repeat", type=int, default=3, help="So lan doi lien tiep cung 1 file (de do khoi dong nguoi).")
    a = ap.parse_args()
    svc = RvcService(RvcConfig(root=a.root, model=a.model, index=a.index, port=a.port))
    t0 = time.monotonic()
    try:
        svc.start()
        t1 = time.monotonic()
        print(f"RVC san sang sau {t1 - t0:.1f}s (tu mo: {svc._owned}). Log: {svc.log_path}")
        for i in range(1, max(1, a.repeat) + 1):
            t2 = time.monotonic()
            out = svc.convert(a.input, a.output_dir)
            print(f"Lan {i}: OK {time.monotonic() - t2:.2f}s -> {out}")
        return 0
    except RvcError as e:
        print(f"[LOI] {e}")
        return 1
    finally:
        svc.stop()


if __name__ == "__main__":
    sys.exit(_main())
