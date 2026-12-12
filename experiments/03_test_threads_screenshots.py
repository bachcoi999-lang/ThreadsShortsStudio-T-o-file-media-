"""Thử nghiệm 3 (Giai đoạn 1 - Cập nhật): Chụp đủ 6 ảnh PNG thật, sửa lỗi cuộn mất bình luận và cắt gọn viền."""

import math
import random
import re
import struct
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = PROJECT_ROOT / "browser_profile"
OUT_DIR = PROJECT_ROOT / "experiments" / "output_03_screenshots"
THREADS_URL = "https://www.threads.com/"


def get_png_size(path: Path) -> tuple[int, int]:
    """Đọc kích thước (width, height) từ header file PNG."""
    with path.open("rb") as f:
        header = f.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    w, h = struct.unpack(">II", header[16:24])
    return (w, h)


def parse_count(raw_text: str) -> int:
    """Chuyển chuỗi số đếm trên nút (vd '1.5K', '3,2 N', '552', '') thành int."""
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


def extract_blocks_from_page(page) -> list[dict]:
    """Đọc các khối cột chính và lấy link định danh duy nhất (/post/...) của từng khối."""
    js_code = """
    () => {
      const pressables = Array.from(document.querySelectorAll('div[data-pressable-container="true"]'));
      const mainBlocks = [];
      const seenLinks = new Set();

      for (const el of pressables) {
        const rect = el.getBoundingClientRect();
        if (rect.width < 360) continue;

        const timeEl = el.querySelector('time');
        const postLinks = Array.from(el.querySelectorAll('a[href*="/post/"]'))
          .map(a => a.getAttribute('href') || '')
          .filter(Boolean);
        if (!timeEl || postLinks.length === 0) continue;

        const primaryLink = postLinks[0];
        if (seenLinks.has(primaryLink)) continue;
        seenLinks.add(primaryLink);

        let author = '';
        for (const href of postLinks) {
          const m = href.match(/\\/@([^/]+)\\/post\\//);
          if (m) { author = m[1]; break; }
        }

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

        const rawLines = (el.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
        mainBlocks.push({
          dom_index: mainBlocks.length,
          author,
          post_link: primaryLink,
          time_text: (timeEl.innerText || '').trim(),
          like_raw: likeRaw,
          lines: rawLines,
          rect: {
            x: Math.round(rect.x),
            y: Math.round(rect.y),
            width: Math.round(rect.width),
            height: Math.round(rect.height),
          },
        });
      }
      return mainBlocks;
    }
    """
    return page.evaluate(js_code)


def clean_content_lines(block: dict) -> str:
    """Lấy nội dung chữ chính của bài/bình luận."""
    ignore_exact = {
        block["author"],
        block["time_text"],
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
        if ln in ignore_exact or ln.startswith("Reply to "):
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


def find_and_prepare_element(page, post_link: str, is_main_post: bool) -> dict:
    """Tìm phần tử theo post_link; nếu bị ẩn do cuộn thì cuộn tìm lại trong DOM."""
    js_find = """
    ({ postLink, isMainPost }) => {
      const pressables = Array.from(document.querySelectorAll('div[data-pressable-container="true"]'));
      const el = pressables.find(c => {
        if (c.getBoundingClientRect().width < 360) return false;
        return Array.from(c.querySelectorAll('a[href*="/post/"]'))
          .some(a => (a.getAttribute('href') || '') === postLink);
      });
      if (!el) return { ok: false, reason: 'not_in_dom' };

      const btns = Array.from(el.querySelectorAll('[role="button"], button, span'));
      for (const b of btns) {
        const txt = (b.innerText || '').trim().toLowerCase();
        if (txt === 'see more' || txt === 'xem thêm') {
          b.click();
        }
      }

      el.scrollIntoView({ block: 'center', behavior: 'instant' });

      let headerBottom = 0;
      const headers = Array.from(document.querySelectorAll('header, nav'));
      for (const h of headers) {
        const st = window.getComputedStyle(h);
        const hr = h.getBoundingClientRect();
        if ((st.position === 'fixed' || st.position === 'sticky') && hr.top <= 5 && hr.height < 140) {
          headerBottom = Math.max(headerBottom, hr.bottom);
        }
      }

      let r = el.getBoundingClientRect();
      if (r.top < headerBottom + 12) {
        window.scrollBy(0, r.top - (headerBottom + 16));
        r = el.getBoundingClientRect();
      }

      // Neo cạnh trên theo avatar (chừa khoảng trắng 10px phía trên avatar cho cả bài gốc lẫn bình luận)
      const avatarImg = el.querySelector('img');
      let topY = r.top - (isMainPost ? 8 : 0);
      if (avatarImg) {
        const avRect = avatarImg.getBoundingClientRect();
        if (avRect.width >= 24 && avRect.width <= 60 && avRect.top - r.top < 40) {
          topY = avRect.top - 10;
        }
      }

      // Đảm bảo cạnh trên không bị header che (tính lại tọa độ thật sau khi cuộn)
      if (topY < headerBottom + 10) {
        const beforeTop = r.top;
        window.scrollBy(0, topY - (headerBottom + 12));
        r = el.getBoundingClientRect();
        const actualShift = r.top - beforeTop;
        topY += actualShift;
      }

      // Cắt gọn ngay dưới hàng nút Like/Comment/Repost/Share để cân đối và không lộ avatar reply phía dưới
      let bottomY = isMainPost ? r.bottom - 2 : r.bottom;
      const svgs = Array.from(el.querySelectorAll('svg'));
      for (const svg of svgs) {
        const aria = (svg.getAttribute('aria-label') || '').toLowerCase();
        const title = (svg.querySelector('title')?.textContent || '').toLowerCase();
        if (aria.includes('like') || title.includes('like') || aria.includes('thích') || title.includes('thích')) {
          const actionBtn = svg.closest('[role="button"], button');
          if (actionBtn) {
            const abRect = actionBtn.getBoundingClientRect();
            bottomY = abRect.bottom + 8;
            break;
          }
        }
      }

      return {
        ok: true,
        x: r.left,
        y: topY,
        width: r.width,
        height: Math.max(40, bottomY - topY),
        headerBottom,
      };
    }
    """
    if is_main_post:
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(400)

    res = page.evaluate(js_find, {"postLink": post_link, "isMainPost": is_main_post})
    if res.get("ok"):
        return res

    # Nếu React tạm ẩn khỏi DOM do đang ở vị trí cuộn khác, cuộn từ đầu trang xuống để tìm lại
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(400)
    for _ in range(14):
        res = page.evaluate(js_find, {"postLink": post_link, "isMainPost": is_main_post})
        if res.get("ok"):
            return res
        page.mouse.wheel(0, 700)
        page.wait_for_timeout(400)
    return res


def capture_block_screenshot(
    page, post_link: str, output_path: Path, is_main_post: bool, allow_resize: bool = True
) -> bool:
    """Chụp ảnh một khối Threads theo post_link với viền gọn cân đối cả 4 cạnh."""
    prep = find_and_prepare_element(page, post_link, is_main_post)
    if not prep.get("ok"):
        print(f"  [LOI] Khong tim thay trong DOM: {post_link} ({prep.get('reason')})")
        return False

    page.wait_for_timeout(300)

    vp = page.viewport_size
    needed_h = int(prep["height"] + prep["headerBottom"] + 60)
    if allow_resize and vp and needed_h > vp["height"] and needed_h <= 2400:
        page.set_viewport_size({"width": vp["width"], "height": needed_h})
        page.wait_for_timeout(200)
        return capture_block_screenshot(page, post_link, output_path, is_main_post, allow_resize=False)

    vp_w = vp["width"] if vp else 780
    vp_h = vp["height"] if vp else 1000

    # Thụt 2px hai bên để bỏ viền xám, giữ nguyên topY đã neo theo avatar
    inset_x = 2.0
    clip_x = max(0.0, prep["x"] + inset_x)
    clip_y = max(0.0, prep["y"])
    clip_w = min(vp_w - clip_x, prep["width"] - inset_x * 2)
    clip_h = min(vp_h - clip_y, prep["height"])

    page.screenshot(
        path=str(output_path),
        clip={"x": clip_x, "y": clip_y, "width": clip_w, "height": clip_h},
    )
    return True


def main() -> None:
    if not PROFILE_DIR.exists():
        print("Chua thay thu muc browser_profile. Hay chay Thu nghiem 1 truoc.")
        return

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Xóa ảnh cũ trong thư mục test để tránh nhầm lẫn
    for old_png in OUT_DIR.glob("*.png"):
        old_png.unlink()

    post_url = input(
        "\nDan URL bai dang Threads muon chup anh thu (hoac nhan Enter de tu mo trang chu): "
    ).strip()
    target_url = post_url if post_url else THREADS_URL

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            color_scheme="light",
            viewport={"width": 780, "height": 1000},
            device_scale_factor=2,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(target_url, wait_until="domcontentloaded", timeout=60000)

        if not post_url:
            input("\nBam vao 1 bai dang tren trinh duyet, cho tai xong roi nhan Enter...")
        else:
            page.wait_for_timeout(3500)

        # Chụp bài gốc NGAY lúc đang ở đầu trang trước khi cuộn xuống lấy bình luận
        initial_blocks = extract_blocks_from_page(page)
        if not initial_blocks:
            print("Khong tim thay bai dang nao.")
            context.close()
            return

        main_post = initial_blocks[0]
        main_post["likes"] = parse_count(main_post["like_raw"])
        main_post["content"] = clean_content_lines(main_post)

        print("\nDang chup anh bai goc...")
        post_path = OUT_DIR / "post.png"
        if capture_block_screenshot(page, main_post["post_link"], post_path, is_main_post=True):
            w, h = get_png_size(post_path)
            print(f"  [OK] post.png ({w}x{h} px) - @{main_post['author']} | likes={main_post['likes']}")

        print("\nDang cuon tai binh luan...")
        all_blocks_map: dict[str, dict] = {}
        ordered_links: list[str] = []

        # Thu thập cả trước và trong khi cuộn để không bị sót bình luận nếu Threads ẩn bớt khi cuộn
        for step in range(4):
            current_blocks = extract_blocks_from_page(page)
            for b in current_blocks:
                link = b["post_link"]
                if link not in all_blocks_map:
                    ordered_links.append(link)
                all_blocks_map[link] = b
            if step < 3:
                page.mouse.wheel(0, 1000)
                page.wait_for_timeout(1200)

        blocks = [all_blocks_map[lnk] for lnk in ordered_links]
        for b in blocks:
            b["likes"] = parse_count(b["like_raw"])
            b["content"] = clean_content_lines(b)

        main_author = main_post["author"]
        main_x = main_post["rect"]["x"]
        main_w = main_post["rect"]["width"]

        candidates = []
        for b in blocks:
            if b["post_link"] == main_post["post_link"]:
                continue
            is_nested = b["rect"]["x"] > main_x + 15 or b["rect"]["width"] < main_w - 15
            if is_nested or b["author"] == main_author:
                continue
            candidates.append(b)

        preferred = [c for c in candidates if len(c["content"]) >= 12 or c["likes"] >= 10]
        pool = preferred if len(preferred) >= 5 else candidates

        if len(pool) < 5:
            print(f"Chi tim thay {len(pool)} binh luan hop le (< 5). Van chup so luong hien co.")
            picks = pool
        else:
            picks = weighted_sample_without_replacement(pool, 5)

        print("\nDang chup anh 5 binh luan tu giao dien Threads...")
        for idx, c in enumerate(picks, 1):
            c_path = OUT_DIR / f"comment_{idx:02d}.png"
            if capture_block_screenshot(page, c["post_link"], c_path, is_main_post=False):
                w, h = get_png_size(c_path)
                snippet = c["content"].replace("\n", " ")[:45]
                print(
                    f"  [OK] comment_{idx:02d}.png ({w}x{h} px) - @{c['author']} | likes={c['likes']} | {snippet!r}"
                )

        print(f"\nDa luu anh vao thu muc: {OUT_DIR}")
        input("Nhan Enter de dong trinh duyet...")
        context.close()


if __name__ == "__main__":
    main()
