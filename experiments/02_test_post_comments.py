"""Thử nghiệm 2 (Giai đoạn 1 - Vòng 3): Đọc chính xác nút Like, lọc bỏ reply và bình luận của chủ tus."""

import json
import math
import random
import re
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = PROJECT_ROOT / "browser_profile"
DEBUG_JSON_PATH = PROJECT_ROOT / "experiments" / "output_02_debug.json"
THREADS_URL = "https://www.threads.com/"


def parse_count(raw_text: str) -> int:
    """Chuyển chuỗi số đếm trên nút (vd '1.5K', '3,2 N', '1.5M', '552', '') thành int."""
    if not raw_text:
        return 0
    cleaned = raw_text.strip().replace("\xa0", " ")
    if not cleaned:
        return 0
    # Đôi khi innerText của nút có nhiều dòng, lấy dòng khớp số đếm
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


def extract_blocks_from_page(page) -> dict:
    """Đọc các khối cột chính, kiểm tra nút Like qua SVG/title/aria-label và cấu trúc thụt lề."""
    js_code = """
    () => {
      const lang = document.documentElement.lang || '';
      const url = window.location.href;
      const pressables = Array.from(document.querySelectorAll('div[data-pressable-container="true"]'));

      const mainBlocks = [];
      for (const el of pressables) {
        const rect = el.getBoundingClientRect();
        if (rect.width < 400) continue;

        const timeEl = el.querySelector('time');
        const postLinks = Array.from(el.querySelectorAll('a[href*="/post/"]'))
          .map(a => a.getAttribute('href') || '')
          .filter(Boolean);
        if (!timeEl || postLinks.length === 0) continue;

        let author = '';
        for (const href of postLinks) {
          const m = href.match(/\\/@([^/]+)\\/post\\//);
          if (m) { author = m[1]; break; }
        }

        // Thu thập tất cả nút có chứa SVG để tìm chính xác nút Like (dù nằm ở aria-label hay <title>)
        const btnInfo = [];
        const buttons = Array.from(el.querySelectorAll('[role="button"], button'));
        for (const btn of buttons) {
          const svg = btn.querySelector('svg');
          if (!svg) continue;
          const svgAria = svg.getAttribute('aria-label') || '';
          const titleEl = svg.querySelector('title');
          const svgTitle = titleEl ? (titleEl.textContent || '') : '';
          const btnAria = btn.getAttribute('aria-label') || '';
          const btnText = (btn.innerText || '').trim();
          const bRect = btn.getBoundingClientRect();
          btnInfo.push({
            btn_aria: btnAria,
            svg_aria: svgAria,
            svg_title: svgTitle,
            text: btnText,
            y: Math.round(bRect.y),
            x: Math.round(bRect.x),
          });
        }

        // Ưu tiên tìm theo từ khóa Like/Unlike/Thích ở aria-label hoặc <title>
        let likeRaw = '';
        let likeSource = '';
        for (const b of btnInfo) {
          const combined = `${b.btn_aria}|${b.svg_aria}|${b.svg_title}`.toLowerCase();
          if (/(^|\\|)(like|unlike|thích|bỏ thích)(\\||$)/.test(combined) ||
              combined.includes('like') || combined.includes('thích')) {
            likeRaw = b.text;
            likeSource = `label:${b.svg_aria || b.svg_title || b.btn_aria}`;
            break;
          }
        }

        // Dự phòng: tìm nhóm nút hành động cùng nằm trên một hàng ngang (cùng tọa độ y gần nhau, có >= 3 nút)
        if (!likeSource && btnInfo.length >= 3) {
          const byRow = {};
          for (const b of btnInfo) {
            const rowKey = Math.round(b.y / 10) * 10;
            byRow[rowKey] = byRow[rowKey] || [];
            byRow[rowKey].push(b);
          }
          // Chọn hàng nút nằm dưới cùng có >= 3 nút (đó là thanh Like - Comment - Repost - Share)
          const rows = Object.values(byRow).filter(r => r.length >= 3);
          if (rows.length > 0) {
            rows.sort((a, b) => b[0].y - a[0].y);
            const actionRow = rows[0].sort((a, b) => a.x - b.x);
            likeRaw = actionRow[0].text;
            likeSource = 'action_row_first';
          }
        }

        const rawLines = (el.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
        const hasVideo = !!el.querySelector('video');

        mainBlocks.push({
          dom_index: mainBlocks.length,
          author,
          post_link: postLinks[0],
          time_text: (timeEl.innerText || '').trim(),
          like_raw: likeRaw,
          like_source: likeSource,
          has_video: hasVideo,
          lines: rawLines,
          buttons_debug: mainBlocks.length < 3 ? btnInfo : [],
          rect: {
            x: Math.round(rect.x),
            y: Math.round(rect.y),
            width: Math.round(rect.width),
            height: Math.round(rect.height),
          },
        });
      }

      return { lang, url, total_main_blocks: mainBlocks.length, blocks: mainBlocks };
    }
    """
    return page.evaluate(js_code)


def clean_content_lines(block: dict) -> str:
    """Lấy nội dung chữ chính của bài/bình luận, loại bỏ metadata phụ."""
    author = block["author"]
    time_text = block["time_text"]
    ignore_exact = {
        author,
        time_text,
        "Translate",
        "Dịch",
        "Follow",
        "Theo dõi",
        "Following",
        "Đang theo dõi",
        "Author",
        "Tác giả",
        "Top",
        "Hàng đầu",
        "View activity",
        "Xem hoạt động",
        "/",
        "·",
    }
    cleaned = []
    for ln in block["lines"]:
        if ln in ignore_exact:
            continue
        if ln.startswith("Reply to "):
            continue
        if re.match(r"^\d+(?:[.,]\d+)?\s*(?:[KkNnMm]|Tr|tr)?$", ln):
            continue
        cleaned.append(ln)
    return "\n".join(cleaned).strip()


def weighted_sample_without_replacement(items: list[dict], k: int) -> list[dict]:
    """Chọn ngẫu nhiên k bình luận, ưu tiên lượt thích cao hơn."""
    pool = list(items)
    chosen = []
    while pool and len(chosen) < k:
        weights = [math.pow(max(item["likes"], 0) + 1, 0.75) for item in pool]
        picked = random.choices(pool, weights=weights, k=1)[0]
        chosen.append(picked)
        pool.remove(picked)
    return chosen


def main() -> None:
    if not PROFILE_DIR.exists():
        print("Chua thay thu muc browser_profile. Hay chay Thu nghiem 1 truoc.")
        return

    post_url = input(
        "\nDan URL bai dang Threads muon kiem tra (hoac nhan Enter de tu mo trang chu): "
    ).strip()
    target_url = post_url if post_url else THREADS_URL

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            color_scheme="light",
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(target_url, wait_until="domcontentloaded", timeout=60000)

        if not post_url:
            input("\nBam vao 1 bai dang tren trinh duyet, cho tai xong roi nhan Enter...")
        else:
            page.wait_for_timeout(3500)

        print("Dang cuon xuong de tai them binh luan...")
        for _ in range(3):
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(1500)

        data = extract_blocks_from_page(page)
        blocks = data["blocks"]

        for b in blocks:
            b["likes"] = parse_count(b["like_raw"])
            b["content"] = clean_content_lines(b)

        DEBUG_JSON_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        print("\n=== KET QUA KIEM TRA LAN 3 ===")
        print(f"URL: {data['url']}")
        print(f"Tong khoi cot chinh: {data['total_main_blocks']}")

        if not blocks:
            print("Khong tim thay khoi bai dang nao.")
            input("\nNhan Enter de dong trinh duyet...")
            context.close()
            return

        main_post = blocks[0]
        main_author = main_post["author"]
        main_x = main_post["rect"]["x"]
        main_w = main_post["rect"]["width"]

        print(
            f"\n[BAI GOC] @{main_author} | likes={main_post['likes']} (raw={main_post['like_raw']!r}, src={main_post['like_source']}) "
            f"| x={main_x}, w={main_w}"
        )
        print(f"  Noi dung: {main_post['content'][:160]!r}")

        top_level_comments = []
        skipped_author = 0
        skipped_nested = 0

        for b in blocks[1:]:
            is_nested = b["rect"]["x"] > main_x + 15 or b["rect"]["width"] < main_w - 15
            if is_nested:
                skipped_nested += 1
                continue
            if b["author"] == main_author:
                skipped_author += 1
                continue
            top_level_comments.append(b)

        print(
            f"\nDa loai bo: {skipped_nested} reply thut le, {skipped_author} binh luan cua chu tus @{main_author}."
        )
        print(f"--- Binh luan hop le cap 1 ({len(top_level_comments)} khoi) ---")
        for c in top_level_comments[:12]:
            snippet = c["content"].replace("\n", " ")[:70]
            print(
                f"  [{c['dom_index']:02d}] @{c['author']} | likes={c['likes']} (raw={c['like_raw']!r}) | {snippet!r}"
            )

        if len(top_level_comments) >= 5:
            picks = weighted_sample_without_replacement(top_level_comments, 5)
            print("\n--- Chon thu 5 binh luan ngau nhien co trong so ---")
            for i, pk in enumerate(picks, 1):
                snippet = pk["content"].replace("\n", " ")[:70]
                print(f"  #{i}: [{pk['dom_index']:02d}] @{pk['author']} | likes={pk['likes']} | {snippet!r}")
        else:
            print(f"\nCanh bao: Chi tim thay {len(top_level_comments)} binh luan hop le (< 5).")

        input("\nNhan Enter de dong trinh duyet...")
        context.close()


if __name__ == "__main__":
    main()
