"""Thử nghiệm 4 (Giai đoạn 1): Kiểm chứng Chế độ B — Khám phá trang chủ Threads (lọc > 3.000 like, bỏ video)."""

import re
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = PROJECT_ROOT / "browser_profile"
THREADS_URL = "https://www.threads.com/"
MIN_LIKES = 3000
SCROLL_STEPS = 8


def parse_count(raw_text: str) -> int:
    """Chuyển chuỗi số đếm trên nút (vd '3.2K', '3,2 N', '1.5M', '552', '') thành int."""
    if not raw_text:
        return 0
    cleaned = raw_text.strip().replace("\xa0", " ")
    for part in cleaned.splitlines():
        part = part.strip()
        match = re.match(r"^(\d+(?:[.,]\d+)?)\s*([KkNnMm]|Tr|tr)?$", part)
        if not match:
            continue
        num_str, suffix = match.groups()
        if suffix and suffix.lower() in ("k", "n"):
            return int(round(float(num_str.replace(",", ".")) * 1_000))
        if suffix and suffix in ("M", "Tr", "tr"):
            return int(round(float(num_str.replace(",", ".")) * 1_000_000))
        if suffix == "m":
            return 0
        digits_only = re.sub(r"[.,]", "", num_str)
        return int(digits_only)
    return 0


def extract_feed_posts(page) -> list[dict]:
    """Đọc các bài đăng đang hiển thị trên trang chủ Threads."""
    js_code = """
    () => {
      const pressables = Array.from(document.querySelectorAll('div[data-pressable-container="true"]'));
      const posts = [];

      for (const el of pressables) {
        // Bỏ qua khối lồng bên trong bài khác (ví dụ bài quote)
        if (el.parentElement && el.parentElement.closest('div[data-pressable-container="true"]')) {
          continue;
        }
        const rect = el.getBoundingClientRect();
        if (rect.width < 360) continue;

        const timeEl = el.querySelector('time');
        const postLinks = Array.from(el.querySelectorAll('a[href*="/post/"]'))
          .map(a => a.getAttribute('href') || '')
          .filter(Boolean);
        if (!timeEl || postLinks.length === 0) continue;

        const primaryLink = postLinks[0];
        let author = '';
        const m = primaryLink.match(/\\/@([^/]+)\\/post\\//);
        if (m) author = m[1];

        let likeRaw = '';
        const buttons = Array.from(el.querySelectorAll('[role="button"], button'));
        for (const btn of buttons) {
          const svg = btn.querySelector('svg');
          if (!svg) continue;
          const svgAria = svg.getAttribute('aria-label') || '';
          const titleEl = svg.querySelector('title');
          const svgTitle = titleEl ? (titleEl.textContent || '') : '';
          const btnAria = btn.getAttribute('aria-label') || '';
          const combined = `${btnAria}|${svgAria}|${svgTitle}`.toLowerCase();
          if (combined.includes('like') || combined.includes('thích')) {
            likeRaw = (btn.innerText || '').trim();
            break;
          }
        }

        // Kiểm tra bài có video hay không (thẻ <video> hoặc nút phát video)
        const hasVideoTag = !!el.querySelector('video');
        const hasPlayLabel = Array.from(el.querySelectorAll('[aria-label], svg title')).some(node => {
          const txt = (node.getAttribute?.('aria-label') || node.textContent || '').toLowerCase();
          return txt.includes('play video') || txt.includes('video player') || txt.includes('phát video');
        });

        const rawLines = (el.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
        posts.push({
          author,
          post_link: primaryLink,
          time_text: (timeEl.innerText || '').trim(),
          like_raw: likeRaw,
          has_video: hasVideoTag || hasPlayLabel,
          lines: rawLines,
        });
      }
      return posts;
    }
    """
    return page.evaluate(js_code)


def clean_content_lines(post: dict) -> str:
    """Lấy phần nội dung chữ xem trước của bài đăng."""
    ignore_exact = {
        post["author"],
        post["time_text"],
        "Translate",
        "Dịch",
        "Follow",
        "Theo dõi",
        "Following",
        "Đang theo dõi",
        "/",
        "·",
    }
    cleaned = []
    for ln in post["lines"]:
        if ln in ignore_exact or ln.endswith(" reposted") or ln.endswith(" đã đăng lại"):
            continue
        if re.match(r"^\d+(?:[.,]\d+)?\s*(?:[KkNnMm]|Tr|tr)?$", ln):
            continue
        cleaned.append(ln)
    return " ".join(cleaned).strip()


def main() -> None:
    if not PROFILE_DIR.exists():
        print("Chua thay thu muc browser_profile. Hay chay Thu nghiem 1 truoc.")
        return

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            color_scheme="light",
            viewport={"width": 900, "height": 950},
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)

        print(f"Dang luot trang chu Threads ({SCROLL_STEPS} luot cuon)...")
        collected: dict[str, dict] = {}
        order: list[str] = []

        for step in range(SCROLL_STEPS):
            batch = extract_feed_posts(page)
            for item in batch:
                link = item["post_link"]
                likes = parse_count(item["like_raw"])
                item["likes"] = likes
                item["preview"] = clean_content_lines(item)
                if link not in collected:
                    order.append(link)
                # Giữ bản có thông tin likes tốt nhất nếu cùng 1 bài xuất hiện lại
                if link not in collected or likes >= collected[link]["likes"]:
                    collected[link] = item

            print(f"  Luot {step + 1}/{SCROLL_STEPS}: da thu thap tong {len(collected)} bai...")
            page.mouse.wheel(0, 1400)
            page.wait_for_timeout(1600)

        all_posts = [collected[lnk] for lnk in order]
        video_posts = [x for x in all_posts if x["has_video"]]
        non_video_posts = [x for x in all_posts if not x["has_video"]]
        qualified = [x for x in non_video_posts if x["likes"] > MIN_LIKES]

        print("\n=== KET QUA KHAM PHA TRANG CHU (CHE DO B) ===")
        print(f"Tong so bai quet duoc: {len(all_posts)}")
        print(f"Bi loai vi co video: {len(video_posts)}")
        print(f"Bi loai vi <= {MIN_LIKES} likes: {len(non_video_posts) - len(qualified)}")
        print(f"Dat chuan (> {MIN_LIKES} likes, khong video): {len(qualified)}")

        if qualified:
            print(f"\n--- Danh sach bai dat chuan ({len(qualified)} bai) ---")
            for idx, post in enumerate(qualified, 1):
                url = f"https://www.threads.com{post['post_link']}"
                print(f"[{idx}] @{post['author']} | likes={post['likes']} (raw={post['like_raw']!r})")
                print(f"    {post['preview'][:110]!r}")
                print(f"    URL: {url}")
        else:
            print(f"\nChua co bai nao > {MIN_LIKES} likes trong {SCROLL_STEPS} luot cuon nay.")

        # In thêm top 5 bài không video có lượt thích cao nhất để đối chiếu thực tế
        top_preview = sorted(non_video_posts, key=lambda x: x["likes"], reverse=True)[:5]
        if top_preview:
            print("\n--- Top 5 bai khong video nhieu like nhat vua quet (de doi chieu) ---")
            for idx, post in enumerate(top_preview, 1):
                print(
                    f"  #{idx}: @{post['author']} | likes={post['likes']} (raw={post['like_raw']!r}) "
                    f"| {post['preview'][:65]!r}"
                )

        input("\nNhan Enter de dong trinh duyet...")
        context.close()


if __name__ == "__main__":
    main()
