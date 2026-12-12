"""Thử nghiệm 5 (Chẩn đoán lỗi Edge TTS): Kiểm tra nguyên nhân gốc gây lỗi close code 1006."""

import asyncio
import os
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import aiohttp
import edge_tts

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = PROJECT_ROOT / "experiments" / "output_05_tts"


async def check_clock_and_proxy() -> None:
    """Kiểm tra xem máy tính có dùng proxy hoặc bị lệch giờ so với máy chủ Microsoft không."""
    proxy_vars = {
        k: os.environ.get(k)
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
        if os.environ.get(k)
    }
    print(f"Bien moi truong Proxy: {proxy_vars if proxy_vars else 'Khong co'}")

    url = "https://speech.platform.bing.com/consumer/speech/synthesize/readaloud/voices/list?trustedclienttoken=6A5AA1D4EAFF4E9FB37E23D68491D6F4"
    try:
        async with aiohttp.ClientSession(trust_env=True) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                server_date = resp.headers.get("Date")
                print(f"HTTP status list_voices: {resp.status} | Server Date: {server_date}")
                if server_date:
                    srv_dt = parsedate_to_datetime(server_date)
                    local_dt = datetime.now(timezone.utc)
                    diff_sec = (local_dt - srv_dt).total_seconds()
                    print(f"Gio UTC may ban: {local_dt.isoformat()}")
                    print(f"Do lech dong ho may tinh vs Microsoft: {diff_sec:+.1f} giay")
    except Exception as exc:
        print(f"Loi khi kiem tra server Microsoft: {type(exc).__name__}: {exc}")


async def try_voice(voice_name: str, text: str, out_file: Path) -> None:
    """Thử tạo 1 file MP3 với giọng chỉ định và in chi tiết nếu lỗi."""
    print(f"\nThu giong {voice_name} voi cau {text!r}...")
    try:
        comm = edge_tts.Communicate(text, voice_name, max_retries=1)
        await comm.save(str(out_file))
        print(f"  [OK] Thanh cong -> {out_file.name} ({out_file.stat().st_size} bytes)")
    except Exception as exc:
        print(f"  [LOI] {type(exc).__name__}: {exc}")


async def run_diagnostic() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("=== CHAN DOAN EDGE TTS ===")
    await check_clock_and_proxy()

    await try_voice("vi-VN-HoaiMyNeural", "Xin chào, đây là thử nghiệm.", OUT_DIR / "diag_hoaimy.mp3")
    await try_voice("vi-VN-NamMinhNeural", "Xin chào, đây là thử nghiệm.", OUT_DIR / "diag_namminh.mp3")
    await try_voice("en-US-EmmaMultilingualNeural", "Hello, this is a test.", OUT_DIR / "diag_emma.mp3")


def main() -> None:
    asyncio.run(run_diagnostic())


if __name__ == "__main__":
    main()
