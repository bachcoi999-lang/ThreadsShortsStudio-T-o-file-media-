"""Thử nghiệm 1 (Giai đoạn 1): Kiểm chứng mở Threads, đăng nhập và lưu phiên (session)."""

from pathlib import Path
from playwright.sync_api import sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = PROJECT_ROOT / "browser_profile"
THREADS_URL = "https://www.threads.com/"


def main() -> None:
    """Mở Threads với persistent context để người dùng tự đăng nhập và kiểm tra lưu phiên."""
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Thu muc luu phien trinh duyet: {PROFILE_DIR}")
    print("Dang mo trinh duyet Chromium (Light mode)...")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            color_scheme="light",
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=60000)

        print(f"Da mo trang: {page.url}")
        print("\n--- HUONG DAN ---")
        print("1. Neu CHUA dang nhap: hay tu dang nhap Threads tren cua so trinh duyet vua mo.")
        print("2. Neu DA dang nhap (lan chay thu 2): xem trang chu co giu nguyen tai khoan khong.")
        print("3. Xong viec, quay lai cua so PowerShell nay va nhan Enter de dong trinh duyet an toan.")
        input("\nNhan Enter tai day khi ban da kiem tra xong...")

        cookies = context.cookies()
        threads_cookies = [
            c
            for c in cookies
            if "threads" in c.get("domain", "") or "instagram" in c.get("domain", "")
        ]
        has_session_cookie = any(c.get("name") == "sessionid" for c in threads_cookies)

        print(f"URL cuoi cung: {page.url}")
        print(f"So cookie Threads/Instagram da luu: {len(threads_cookies)}")
        print(f"Co cookie phien dang nhap (sessionid): {'CO' if has_session_cookie else 'KHONG'}")

        context.close()
        print("Da dong trinh duyet va luu ho so phien lam viec.")


if __name__ == "__main__":
    main()
