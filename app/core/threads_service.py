"""Threads session, discovery, scraping, and screenshot service."""

from __future__ import annotations

import math
import random
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright

from app.config import BROWSER_PROFILE_DIR
from app.models import DiscoveredPost


THREADS_URL = "https://www.threads.com/"


class ThreadsAuthRequiredError(Exception):
    """Raised when Threads needs a login or additional account verification."""


class ThreadsNotFoundError(Exception):
    """Raised when the requested post is unavailable or has no readable content."""


@dataclass
class ScrapedBlock:
    author: str
    post_link: str
    post_url: str
    content: str
    likes: int
    has_video: bool
    rect_x: int
    rect_width: int


@dataclass
class PostFetchResult:
    source_url: str
    main_post: ScrapedBlock
    candidates: list[ScrapedBlock]
    total_raw_comments: int


def parse_count(raw_text: str) -> int:
    """Parse compact Threads engagement counts, including localized suffixes."""
    if not raw_text:
        return 0
    cleaned = raw_text.strip().replace("\xa0", " ")
    for part in cleaned.splitlines():
        match = re.match(r"^(\d+(?:[.,]\d+)?)\s*([KkNnMm]|Tr|tr)?$", part.strip())
        if not match:
            continue
        number_text, suffix = match.groups()
        if suffix and suffix.lower() in ("k", "n"):
            return int(round(float(number_text.replace(",", ".")) * 1_000))
        if suffix in ("M", "Tr", "tr"):
            return int(round(float(number_text.replace(",", ".")) * 1_000_000))
        # Lowercase "m" is often a time unit (minutes), not million.
        if suffix == "m":
            return 0
        return int(re.sub(r"[.,]", "", number_text))
    return 0


_AD_LINK_RE = re.compile(
    r"(?:https?://|www\.|(?:s\.)?shopee\.|shp\.ee|lazada\.|tiki\.vn|bit\.ly|zalo\.me|t\.me/)",
    re.IGNORECASE,
)


def is_ad_spam_comment(text: str) -> bool:
    """Nhận diện bình luận chứa link quảng cáo / tiếp thị liên kết."""
    return bool(_AD_LINK_RE.search(text or ""))


def filter_comment_candidates(
    main_post: ScrapedBlock,
    blocks: list[ScrapedBlock],
    short_max_len: int = 4,
    short_min_likes: int = 100,
    exclude_ads: bool = True,
) -> list[ScrapedBlock]:
    """Keep non-nested replies by other authors, filtering low-like short text and ad links."""
    result: list[ScrapedBlock] = []
    for block in blocks:
        if block.post_link == main_post.post_link:
            continue
        if block.rect_x > main_post.rect_x + 15 or block.rect_width < main_post.rect_width - 15:
            continue
        if block.author == main_post.author:
            continue
        if exclude_ads and is_ad_spam_comment(block.content):
            continue
        if len(block.content.strip()) < short_max_len and block.likes <= short_min_likes:
            continue
        result.append(block)
    return result


def select_weighted_comments(candidates: list[ScrapedBlock], k: int = 5) -> list[ScrapedBlock]:
    """Select up to k distinct comments, weighted toward higher like counts."""
    pool = list(candidates)
    selected: list[ScrapedBlock] = []
    while pool and len(selected) < max(0, k):
        weights = [math.pow(max(block.likes, 0) + 1, 0.75) for block in pool]
        chosen = random.choices(pool, weights=weights, k=1)[0]
        selected.append(chosen)
        pool.remove(chosen)
    return selected


def _is_login_or_verification_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return any(
        part in path
        for part in ("/login", "/challenge", "/checkpoint", "/verify", "/accounts/login")
    )


def _has_session_cookie(context) -> bool:
    return any(
        cookie.get("name") == "sessionid"
        and any(domain in cookie.get("domain", "").lower() for domain in ("threads", "instagram"))
        for cookie in context.cookies()
    )


def _extract_blocks(page, *, min_width: int = 360, top_level_only: bool = False) -> list[dict]:
    """Read visible post containers, keeping DOM extraction in one testable boundary."""
    return page.evaluate(
        """({minWidth, topLevelOnly}) => {
          const pressables = Array.from(document.querySelectorAll('div[data-pressable-container="true"]'));
          const blocks = [];
          const seen = new Set();
          for (const el of pressables) {
            if (topLevelOnly && el.parentElement?.closest('div[data-pressable-container="true"]')) continue;
            const rect = el.getBoundingClientRect();
            if (rect.width < minWidth) continue;
            const timeEl = el.querySelector('time');
            const links = Array.from(el.querySelectorAll('a[href*="/post/"]'))
              .map(a => a.getAttribute('href') || '').filter(Boolean);
            if (!timeEl || !links.length || seen.has(links[0])) continue;
            seen.add(links[0]);
            let author = '';
            for (const href of links) {
              const match = href.match(/\\/@([^/]+)\\/post\\//);
              if (match) { author = match[1]; break; }
            }
            let likeRaw = '';
            const buttons = Array.from(el.querySelectorAll('[role="button"], button'));
            const buttonData = buttons.map(button => {
              const svg = button.querySelector('svg');
              const label = [button.getAttribute('aria-label') || '',
                svg?.getAttribute('aria-label') || '', svg?.querySelector('title')?.textContent || ''].join('|');
              const r = button.getBoundingClientRect();
              return {label, text: (button.innerText || '').trim(), x: r.x, y: r.y};
            });
            const likeButton = buttonData.find(b => /like|thích/i.test(b.label));
            if (likeButton) likeRaw = likeButton.text;
            else {
              const rows = new Map();
              for (const b of buttonData) {
                const row = Math.round(b.y / 10) * 10;
                if (!rows.has(row)) rows.set(row, []);
                rows.get(row).push(b);
              }
              const actionRows = [...rows.values()].filter(row => row.length >= 3).sort((a, b) => b[0].y - a[0].y);
              if (actionRows.length) likeRaw = actionRows[0].sort((a, b) => a.x - b.x)[0].text;
            }
            const hasPlayLabel = Array.from(el.querySelectorAll('[aria-label], svg title')).some(node => {
              const text = (node.getAttribute?.('aria-label') || node.textContent || '').toLowerCase();
              return text.includes('play video') || text.includes('video player') || text.includes('phát video');
            });
            blocks.push({
              author, post_link: links[0], time_text: (timeEl.innerText || '').trim(), like_raw: likeRaw,
              has_video: !!el.querySelector('video') || hasPlayLabel,
              lines: (el.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean),
              rect_x: Math.round(rect.x), rect_width: Math.round(rect.width)
            });
          }
          return blocks;
        }""",
        {"minWidth": min_width, "topLevelOnly": top_level_only},
    )


def _clean_content(block: dict, *, feed: bool = False) -> str:
    ignored = {
        block.get("author", ""), block.get("time_text", ""), "Translate", "Dịch", "Follow",
        "Theo dõi", "Following", "Đang theo dõi", "Author", "Tác giả", "Top", "Hàng đầu",
        "View activity", "Xem hoạt động", "/", "·",
    }
    lines: list[str] = []
    for line in block.get("lines", []):
        if line in ignored or line.startswith("Reply to ") or line.startswith("Trả lời "):
            continue
        if re.match(r"^\d+(?:[.,]\d+)?\s*(?:[KkNnMm]|Tr|tr)?$", line):
            continue
        if feed and (line.endswith(" reposted") or line.endswith(" đã đăng lại")):
            continue
        lines.append(line)
    return (" ".join(lines) if feed else "\n".join(lines)).strip()


def _to_scraped(block: dict, base_url: str) -> ScrapedBlock:
    link = block["post_link"]
    return ScrapedBlock(
        author=str(block.get("author", "")),
        post_link=link,
        post_url=urljoin(base_url, link),
        content=_clean_content(block),
        likes=parse_count(str(block.get("like_raw", ""))),
        has_video=bool(block.get("has_video", False)),
        rect_x=int(block.get("rect_x", 0)),
        rect_width=int(block.get("rect_width", 0)),
    )


class ThreadsService:
    def __init__(self, profile_dir: Path = BROWSER_PROFILE_DIR):
        self.profile_dir = Path(profile_dir)

    def has_saved_profile(self) -> bool:
        return self.profile_dir.is_dir() and any(self.profile_dir.iterdir())

    def _launch_context(self, playwright, *, headless: bool, viewport: dict, device_scale_factor: int = 1):
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=headless,
            color_scheme="light",
            viewport=viewport,
            device_scale_factor=device_scale_factor,
        )

    @staticmethod
    def _page(context):
        return context.pages[0] if context.pages else context.new_page()

    def _run_with_playwright(self, fn: Callable[[Any], Any], retries: int = 3) -> Any:
        """Khởi chạy sync_playwright an toàn trên Windows, tự thử lại nếu gặp WinError 10013."""
        last_error: PermissionError | None = None
        for attempt in range(retries):
            try:
                with sync_playwright() as playwright:
                    return fn(playwright)
            except PermissionError as exc:
                last_error = exc
                if attempt + 1 < retries:
                    time.sleep(0.8 * (attempt + 1))
        assert last_error is not None
        raise last_error

    def is_logged_in(self, headless: bool = True) -> bool:
        def task(playwright):
            context = self._launch_context(playwright, headless=headless, viewport={"width": 900, "height": 950})
            try:
                page = self._page(context)
                page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=60000)
                return _has_session_cookie(context) and not _is_login_or_verification_url(page.url)
            finally:
                context.close()

        return self._run_with_playwright(task)

    def open_login_browser(self, wait_callback: Callable[[], bool] | None = None) -> bool:
        """Open a visible login window and wait for confirmation or a valid session."""
        def task(playwright):
            context = self._launch_context(playwright, headless=False, viewport={"width": 1280, "height": 900})
            try:
                page = self._page(context)
                page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=60000)
                while not page.is_closed():
                    if any(word in urlparse(page.url).path.lower() for word in ("/challenge", "/checkpoint", "/verify")):
                        raise ThreadsAuthRequiredError("Threads requires account verification before continuing.")
                    confirmed = wait_callback() if wait_callback is not None else False
                    if confirmed:
                        return _has_session_cookie(context) and not _is_login_or_verification_url(page.url)
                    page.wait_for_timeout(250)
                return _has_session_cookie(context) and not _is_login_or_verification_url(page.url)
            finally:
                context.close()

        return self._run_with_playwright(task)

    def logout(self) -> None:
        shutil.rmtree(self.profile_dir, ignore_errors=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)

    def discover_home_posts(self, min_likes: int = 3000, scroll_steps: int = 8) -> list[DiscoveredPost]:
        if scroll_steps < 0:
            raise ValueError("scroll_steps must be non-negative")

        def task(playwright):
            context = self._launch_context(
                playwright, headless=False, viewport={"width": 900, "height": 950}
            )
            try:
                page = self._page(context)
                page.goto(THREADS_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(4000)
                self._require_authenticated(context, page)
                collected: dict[str, dict] = {}
                order: list[str] = []
                for _ in range(scroll_steps):
                    for block in _extract_blocks(page, min_width=360, top_level_only=True):
                        link = block["post_link"]
                        block["likes"] = parse_count(block.get("like_raw", ""))
                        block["preview"] = _clean_content(block, feed=True)
                        if link not in collected:
                            order.append(link)
                        if link not in collected or block["likes"] >= collected[link]["likes"]:
                            collected[link] = block
                    page.mouse.wheel(0, 1400)
                    page.wait_for_timeout(1600)
                qualified = [
                    block for link in order
                    if (block := collected[link])
                    and not block.get("has_video")
                    and block["likes"] > min_likes
                ]
                qualified.sort(key=lambda block: block["likes"], reverse=True)
                return [
                    DiscoveredPost(
                        author=block["author"],
                        post_url=urljoin(THREADS_URL, block["post_link"]),
                        likes=block["likes"],
                        has_video=False,
                        preview_text=block["preview"],
                    )
                    for block in qualified
                ]
            finally:
                context.close()

        return self._run_with_playwright(task)

    def fetch_post_and_comments(
        self,
        post_url: str,
        short_max_len: int = 4,
        short_min_likes: int = 100,
        scroll_steps: int = 6,
    ) -> PostFetchResult:
        if scroll_steps < 0:
            raise ValueError("scroll_steps must be non-negative")

        def task(playwright):
            context = self._launch_context(
                playwright, headless=False,
                viewport={"width": 780, "height": 1000}, device_scale_factor=2,
            )
            try:
                page = self._page(context)
                page.goto(post_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3500)
                self._require_authenticated(context, page)
                initial = _extract_blocks(page, min_width=360)
                if not initial:
                    raise ThreadsNotFoundError(f"Post not found or unavailable: {post_url}")
                requested_path = urlparse(post_url).path.rstrip("/")
                main_data = next(
                    (block for block in initial if urlparse(urljoin(page.url, block["post_link"])).path.rstrip("/") == requested_path),
                    initial[0],
                )
                main_post = _to_scraped(main_data, page.url)

                all_blocks: dict[str, dict] = {}
                ordered_links: list[str] = []

                def collect_visible_blocks() -> None:
                    for block in _extract_blocks(page, min_width=360):
                        link = block["post_link"]
                        if link not in all_blocks:
                            ordered_links.append(link)
                        all_blocks[link] = block

                collect_visible_blocks()
                for scroll_count in range(scroll_steps):
                    page.mouse.wheel(0, 1200)
                    page.wait_for_timeout(1500)
                    collect_visible_blocks()
                    snapshots = [_to_scraped(all_blocks[link], page.url) for link in ordered_links]
                    valid = filter_comment_candidates(
                        main_post, snapshots, short_max_len=short_max_len,
                        short_min_likes=short_min_likes,
                    )
                    if scroll_count + 1 >= 4 and len(valid) >= 15:
                        break
                blocks = [_to_scraped(all_blocks[link], page.url) for link in ordered_links]
                candidates = filter_comment_candidates(
                    main_post, blocks, short_max_len=short_max_len,
                    short_min_likes=short_min_likes,
                )
                return PostFetchResult(
                    source_url=post_url,
                    main_post=main_post,
                    candidates=candidates,
                    total_raw_comments=max(0, len(blocks) - (1 if main_post.post_link in all_blocks else 0)),
                )
            finally:
                context.close()

        return self._run_with_playwright(task)

    def capture_screenshots(
        self, post_url: str, targets: list[tuple[str, Path, bool]]
    ) -> dict[str, bool]:
        results = {link: False for link, _path, _is_main in targets}

        def task(playwright):
            context = self._launch_context(
                playwright, headless=False,
                viewport={"width": 780, "height": 1000}, device_scale_factor=2,
            )
            try:
                page = self._page(context)
                page.goto(post_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3500)
                self._require_authenticated(context, page)
                ordered_targets = sorted(targets, key=lambda target: not target[2])
                for link, output_path, is_main in ordered_targets:
                    results[link] = self._capture_one(page, link, Path(output_path), is_main)
                return results
            finally:
                context.close()

        return self._run_with_playwright(task)

    def _capture_one(self, page, post_link: str, output_path: Path, is_main_post: bool) -> bool:
        target_path = urlparse(post_link).path.rstrip("/") or post_link
        prep_js = """({postLink, isMainPost}) => {
          const norm = (href) => {
            try { return new URL(href, window.location.origin).pathname.replace(/\\/+$/, ''); }
            catch { return (href || '').replace(/\\/+$/, ''); }
          };
          const pressables = Array.from(document.querySelectorAll('div[data-pressable-container="true"]'));
          const el = pressables.find(item => item.getBoundingClientRect().width >= 360 &&
            Array.from(item.querySelectorAll('a[href*="/post/"]')).some(a => norm(a.getAttribute('href') || '') === postLink));
          if (!el) return {ok:false};
          for (const button of Array.from(el.querySelectorAll('[role="button"], button, span'))) {
            const text = (button.innerText || '').trim().toLowerCase();
            if (text === 'see more' || text === 'xem thêm') button.click();
          }
          el.scrollIntoView({block:'center', behavior:'instant'});
          let headerBottom = 0;
          for (const header of Array.from(document.querySelectorAll('header, nav'))) {
            const style = getComputedStyle(header), rect = header.getBoundingClientRect();
            if ((style.position === 'fixed' || style.position === 'sticky') && rect.top <= 5 && rect.height < 140)
              headerBottom = Math.max(headerBottom, rect.bottom);
          }
          let rect = el.getBoundingClientRect();
          if (rect.top < headerBottom + 12) { window.scrollBy(0, rect.top - (headerBottom + 16)); rect = el.getBoundingClientRect(); }
          const avatar = el.querySelector('img');
          let topY = rect.top - (isMainPost ? 8 : 0);
          if (avatar) { const ar = avatar.getBoundingClientRect();
            if (ar.width >= 24 && ar.width <= 60 && ar.top - rect.top < 40) topY = ar.top - 10; }
          if (topY < headerBottom + 10) {
            const beforeTop = rect.top; window.scrollBy(0, topY - (headerBottom + 12));
            rect = el.getBoundingClientRect(); topY += rect.top - beforeTop;
          }
          let bottomY = isMainPost ? rect.bottom - 2 : rect.bottom;
          for (const svg of Array.from(el.querySelectorAll('svg'))) {
            const label = ((svg.getAttribute('aria-label') || '') + ' ' + (svg.querySelector('title')?.textContent || '')).toLowerCase();
            if (label.includes('like') || label.includes('thích')) {
              const button = svg.closest('[role="button"], button');
              if (button) { bottomY = button.getBoundingClientRect().bottom + 8; break; }
            }
          }
          return {ok:true, x:rect.left, y:topY, width:rect.width,
            height:Math.max(40, bottomY-topY), headerBottom};
        }"""
        if is_main_post:
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(400)
        prep = page.evaluate(prep_js, {"postLink": target_path, "isMainPost": is_main_post})
        if not prep.get("ok"):
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(400)
            for _ in range(14):
                page.mouse.wheel(0, 700)
                page.wait_for_timeout(400)
                prep = page.evaluate(prep_js, {"postLink": target_path, "isMainPost": is_main_post})
                if prep.get("ok"):
                    break
        if not prep.get("ok"):
            return False
        page.wait_for_timeout(300)
        viewport = page.viewport_size or {"width": 780, "height": 1000}
        required_height = int(prep["height"] + prep["headerBottom"] + 60)
        if required_height > viewport["height"] and required_height <= 2400:
            page.set_viewport_size({"width": viewport["width"], "height": required_height})
            page.wait_for_timeout(200)
            prep = page.evaluate(prep_js, {"postLink": target_path, "isMainPost": is_main_post})
            if not prep.get("ok"):
                return False
            viewport = page.viewport_size or viewport
        inset_x = 2.0
        clip_x = max(0.0, prep["x"] + inset_x)
        clip_y = max(0.0, prep["y"])
        clip_width = min(viewport["width"] - clip_x, prep["width"] - inset_x * 2)
        clip_height = min(viewport["height"] - clip_y, prep["height"])
        if clip_width <= 0 or clip_height <= 0:
            return False
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            page.screenshot(
                path=str(output_path),
                clip={"x": clip_x, "y": clip_y, "width": clip_width, "height": clip_height},
            )
            return True
        except Exception:
            return False

    def retake_screenshot(
        self, story_url: str, target_post_link: str, output_png_path: Path, is_main_post: bool
    ) -> bool:
        result = self.capture_screenshots(
            story_url, [(target_post_link, output_png_path, is_main_post)]
        )
        return result.get(target_post_link, False)

    @staticmethod
    def _require_authenticated(context, page) -> None:
        if _is_login_or_verification_url(page.url) or not _has_session_cookie(context):
            raise ThreadsAuthRequiredError(
                "Threads login is missing or the account needs verification."
            )
