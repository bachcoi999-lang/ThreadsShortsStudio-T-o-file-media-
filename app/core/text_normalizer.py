from __future__ import annotations

import difflib
import http.client
import json
import re
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from app.config import DATA_DIR

SLANG_DICT_PATH = DATA_DIR / "slang_dict.json"

FALLBACK_NO_OLLAMA = "Không kết nối được Ollama — đã dùng bản chuẩn hóa quy tắc."
FALLBACK_AI_REJECTED = "AI sửa nội dung vượt quy tắc cho phép — đã dùng bản chuẩn hóa quy tắc."

DEFAULT_SLANG_MAP: dict[str, str] = {
    "ko": "không",
    "k": "không",
    "kh": "không",
    "khum": "không",
    "khôm": "không",
    "hok": "không",
    "đc": "được",
    "dc": "được",
    "mn": "mọi người",
    "mng": "mọi người",
    "lm": "làm",
    "r": "rồi",
    "e": "em",
    "m": "mày",
    "t": "tao",
    "ng": "người",
    "trc": "trước",
    "cx": "cũng",
    "đg": "đang",
    "nhma": "nhưng mà",
    "ntn": "như thế nào",
    "hoi": "thôi",
    "lun": "luôn",
    "oke": "ok",
    "tr": "trời",
    "v": "vậy",
    "z": "vậy",
    "kb": "không biết",
    "bt": "biết",
    "sp": "sản phẩm",
    "ib": "nhắn tin",
    "cmt": "bình luận",
    "rep": "trả lời",
    "ad": "quản trị viên",
}
DEFAULT_PROTECTED_WORDS: list[str] = [
    "tim",
    "game",
    "app",
    "paint",
    "like",
    "share",
    "post",
    "story",
    "ai",
    "ad",
    "file",
    "clip",
    "video",
    "shorts",
    "youtube",
    "threads",
    "steam",
    "nintendo",
]

_LAUGH_RE = re.compile(
    r"(?:[:=;]-?\){2,}|[:=;]-?\({2,}|=+\)+|=+\(+|(?<![\d/])[:=;]-?(?:\)+|\(+|D+|[vV]+|P+|3+)(?!\w))"
)
_EMOJI_RE = re.compile(
    r"[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0E\uFE0F\u200D]+"
)
_K_RE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)k(?!\w)", re.IGNORECASE)
_TR_RE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)tr(?!\w)", re.IGNORECASE)
_VS_RE = re.compile(r"(?<![\w'’])vs\.?(?![\w'’])", re.IGNORECASE)
_PREV_EN_WORD_RE = re.compile(r"(?<![\w'’])([A-Za-z][A-Za-z'’]*)[ \t]*$")
_NEXT_EN_WORD_RE = re.compile(r"[ \t]*([A-Za-z][A-Za-z'’]*)(?!\w)")

_WORD_RE = re.compile(r"\d+(?:[.,]\d+)+|\w+(?:['’]\w+)*")
_ASCII_VOWELS = set("aeiouy")
_VALID_ONSETS = {
    "",
    "b",
    "c",
    "ch",
    "d",
    "g",
    "gh",
    "h",
    "k",
    "kh",
    "l",
    "m",
    "n",
    "ng",
    "ngh",
    "nh",
    "p",
    "ph",
    "q",
    "r",
    "s",
    "t",
    "th",
    "tr",
    "v",
    "x",
}


def _format_number(raw: str) -> str:
    """'3.5' -> '3,5'; '1.500' (dấu chấm ngăn cách hàng nghìn) -> '1500'."""
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
        return raw.replace(".", "")
    return raw.replace(".", ",")


def _fold(word: str) -> str:
    """Bỏ dấu, đ -> d, về chữ thường để phân tích hình dạng từ."""
    decomposed = unicodedata.normalize("NFD", word)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.replace("đ", "d").replace("Đ", "D").lower()


def _at_sentence_start(text: str, pos: int) -> bool:
    before = text[:pos].rstrip(" \t")
    return not before or before[-1] in ".!?…\n"


@dataclass
class NormalizationResult:
    original_text: str
    rule_text: str
    normalized_text: str
    warnings: list[str] = field(default_factory=list)
    used_ollama: bool = False
    fallback_reason: str = ""

    @property
    def ollama_failed(self) -> bool:
        """Ollama không dùng được (khác với trường hợp AI chạy được nhưng bị chặn)."""
        return bool(self.fallback_reason) and not self.warnings


class TextNormalizer:
    """Chuẩn hóa văn bản 3 lớp: Từ điển quy tắc + Ollama + Kiểm tra sai khác."""

    def __init__(
        self,
        slang_dict_path: Path = SLANG_DICT_PATH,
        ollama_url: str = "http://localhost:11434",
        ollama_model: str = "qwen2.5:7b",
    ) -> None:
        self.ollama_url = ollama_url.rstrip("/")
        self.ollama_model = ollama_model
        self.slang_map, self.protected_words = self._load_dictionary(Path(slang_dict_path))
        self._slang_re = self._compile_slang_regex()

    @staticmethod
    def _load_dictionary(path: Path) -> tuple[dict[str, str], set[str]]:
        slang = dict(DEFAULT_SLANG_MAP)
        protected = {w.lower() for w in DEFAULT_PROTECTED_WORDS}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return slang, protected
        if not isinstance(data, dict):
            return slang, protected

        raw_map = data.get("slang_map")
        if isinstance(raw_map, dict):
            loaded = {
                unicodedata.normalize("NFC", str(k)).strip().lower(): unicodedata.normalize(
                    "NFC", str(v)
                ).strip()
                for k, v in raw_map.items()
                if str(k).strip() and str(v).strip()
            }
            if loaded:
                slang = loaded
        raw_protected = data.get("protected_words")
        if isinstance(raw_protected, list):
            loaded_words = {
                unicodedata.normalize("NFC", str(w)).strip().lower()
                for w in raw_protected
                if str(w).strip()
            }
            if loaded_words:
                protected = loaded_words
        return slang, protected

    def _compile_slang_regex(self) -> re.Pattern[str] | None:
        if not self.slang_map:
            return None
        keys = sorted(self.slang_map, key=len, reverse=True)
        alternation = "|".join(re.escape(k) for k in keys)
        return re.compile(
            rf"(?<![\w'’@#/\-])(?<!\w\.)(?:{alternation})(?![\w'’\-@/])(?!\.\w)",
            re.IGNORECASE,
        )

    def apply_rules(self, text: str) -> str:
        """Lớp 1: Mở rộng từ viết tắt rõ nghĩa, hậu tố số k/tr và bỏ ký tự cười."""
        if not text:
            return ""
        text = unicodedata.normalize("NFC", text)

        text, removed_emoji = _EMOJI_RE.subn(" ", text)
        text, removed_laugh = _LAUGH_RE.subn("", text)
        if removed_emoji or removed_laugh:
            text = re.sub(r"[ \t]+([,.;!?])", r"\1", text)

        text = _K_RE.sub(lambda m: f"{_format_number(m.group(1))} nghìn", text)
        text = _TR_RE.sub(lambda m: f"{_format_number(m.group(1))} triệu", text)
        text = self._expand_slang(text)
        text = _VS_RE.sub(self._replace_vs, text)

        text = re.sub(r"[ \t]{2,}", " ", text)
        return "\n".join(line.strip() for line in text.splitlines()).strip()

    def _expand_slang(self, text: str) -> str:
        if self._slang_re is None:
            return text

        def repl(m: re.Match[str]) -> str:
            word = m.group(0)
            replacement = self.slang_map.get(word.lower())
            if replacement is None:
                return word
            if len(word) == 1:
                if re.search(r"\d[ \t]*$", m.string[: m.start()]):
                    return word
                if word.isupper() and not _at_sentence_start(m.string, m.start()):
                    return word
            if word[0].isupper():
                replacement = replacement[0].upper() + replacement[1:]
            return replacement

        return self._slang_re.sub(repl, text)

    @staticmethod
    def _replace_vs(m: re.Match[str]) -> str:
        before = m.string[: m.start()]
        after = m.string[m.end() :]
        prev_word = _PREV_EN_WORD_RE.search(before)
        next_word = _NEXT_EN_WORD_RE.match(after)
        if prev_word and next_word:
            return m.group(0)
        return "Với" if m.group(0)[0].isupper() else "với"

    @staticmethod
    def _tokens(text: str) -> list[str]:
        normalized = unicodedata.normalize("NFC", text or "")
        return [w.replace("’", "'").casefold() for w in _WORD_RE.findall(normalized)]

    @staticmethod
    def _is_vietnamese_word(word: str) -> bool:
        decomposed = unicodedata.normalize("NFD", word)
        if any(unicodedata.combining(c) for c in decomposed):
            return True
        return "đ" in word and any(c in _ASCII_VOWELS for c in _fold(word))

    @staticmethod
    def _is_plain_word(word: str) -> bool:
        if len(word) < 3:
            return False
        folded = _fold(word)
        if not folded.isalpha() or not any(c in _ASCII_VOWELS for c in folded):
            return False
        onset = ""
        for ch in folded:
            if ch in _ASCII_VOWELS:
                break
            onset += ch
        return onset in _VALID_ONSETS

    def validate_ai_output(self, rule_text: str, ai_text: str) -> list[str]:
        """Lớp 3: Phát hiện AI xóa từ, tự thêm từ, hoặc sửa nhầm từ đã đầy đủ nghĩa."""
        old_words = self._tokens(rule_text)
        new_words = self._tokens(ai_text)
        matcher = difflib.SequenceMatcher(None, old_words, new_words, autojunk=False)

        warnings: list[str] = []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            old, new = old_words[i1:i2], new_words[j1:j2]
            if tag == "delete":
                warnings.append(f"AI đã xóa từ: {' '.join(old)}")
            elif tag == "insert":
                warnings.append(f"AI tự thêm từ: {' '.join(new)}")
            else:
                warnings.extend(self._check_replace(old, new))
        return list(dict.fromkeys(warnings))

    def _check_replace(self, old: list[str], new: list[str]) -> list[str]:
        messages: list[str] = []
        shown_new = " ".join(new)

        # Kiểm tra từng cặp 1-1 khi số từ bằng nhau (cho phép sửa lỗi gõ Telex / sai dấu của cùng 1 từ).
        if len(old) == len(new):
            for w_old, w_new in zip(old, new):
                if w_old in self.protected_words:
                    messages.append(f"AI đã sửa từ được bảo vệ “{w_old}” → “{w_new}”")
                    continue
                if self._is_vietnamese_word(w_old):
                    if not self._is_vietnamese_word(w_new):
                        messages.append(f"AI đã làm mất dấu từ tiếng Việt “{w_old}” → “{w_new}”")
                        continue
                    sim = difflib.SequenceMatcher(None, _fold(w_old), _fold(w_new)).ratio()
                    if sim < 0.45:
                        messages.append(f"AI đã sửa từ tiếng Việt có sẵn “{w_old}” → “{w_new}”")
            return messages

        for word in old:
            if word in self.protected_words:
                messages.append(f"AI đã sửa từ được bảo vệ “{word}” → “{shown_new}”")
            elif self._is_vietnamese_word(word):
                messages.append(f"AI đã sửa từ tiếng Việt có sẵn “{word}” → “{shown_new}”")
            elif len(old) == 1 and len(new) >= 2 and self._is_plain_word(word):
                messages.append(f"AI đã đổi từ thường “{word}” thành cụm “{shown_new}”")
        return messages

    def _build_messages(self, rule_text: str) -> list[dict[str, str]]:
        protected = ", ".join(sorted(self.protected_words))
        system = (
            "Bạn là bộ chuẩn hóa chính tả cho văn bản tiếng Việt trước khi đọc bằng giọng TTS.\n"
            "NHIỆM VỤ:\n"
            "- Mở rộng từ viết tắt/teencode còn sót nếu chắc chắn nghĩa.\n"
            "- Sửa các từ bị gõ sai kiểu Telex hoặc sai dấu rõ ràng (vd: nayf -> này, thuạt -> thuật, duocj -> được) để TTS đọc đúng tiếng Việt.\n"
            "QUY TẮC BẮT BUỘC:\n"
            "1. Giữ nguyên cấu trúc câu, đúng thứ tự và đúng ý nghĩa.\n"
            "2. Tuyệt đối KHÔNG tự thêm từ mới, KHÔNG xóa từ, KHÔNG tóm tắt, KHÔNG dịch.\n"
            "3. KHÔNG thay từ tiếng Việt đúng bằng từ đồng nghĩa khác (vd: không đổi 'đẹp' thành 'xinh') và không tự bỏ dấu của từ đã viết đúng (giữ nguyên 'ké', 'nè').\n"
            f"4. Giữ nguyên các từ sau, không tự ý đổi nghĩa: {protected}.\n"
            "5. Giữ nguyên con số, tên riêng, từ tiếng Anh và dấu câu.\n"
            "6. Chỉ trả về đúng văn bản kết quả: không lời dẫn, không dấu ngoặc kép bao quanh."
        )
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": rule_text},
        ]

    def _call_ollama(self, rule_text: str, timeout_sec: int) -> str:
        payload = {
            "model": self.ollama_model,
            "messages": self._build_messages(rule_text),
            "stream": False,
            "options": {"temperature": 0.0, "top_p": 0.9, "num_ctx": 1024},
        }
        request = urllib.request.Request(
            f"{self.ollama_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout_sec) as response:
            body = response.read()
        data = json.loads(body.decode("utf-8"))
        return str(data["message"]["content"])

    @staticmethod
    def _clean_ai_text(content: str, rule_text: str) -> str:
        text = (content or "").strip()
        text = re.sub(r"^```[A-Za-z]*\n?|\n?```$", "", text).strip()
        wrapped = (text[:1], text[-1:]) in {('"', '"'), ("“", "”"), ("'", "'")}
        if len(text) >= 2 and wrapped and (rule_text[:1], rule_text[-1:]) != (text[:1], text[-1:]):
            text = text[1:-1].strip()
        return text

    def normalize(
        self, text: str, use_ollama: bool = True, timeout_sec: int = 90
    ) -> NormalizationResult:
        if not text or not text.strip():
            return NormalizationResult(original_text=text or "", rule_text="", normalized_text="")

        rule_text = self.apply_rules(text)
        if not use_ollama or not rule_text:
            return NormalizationResult(text, rule_text, rule_text, [], False)

        try:
            raw = self._call_ollama(rule_text, timeout_sec)
        except urllib.error.HTTPError as exc:
            reason = (
                f"Ollama trả lỗi HTTP {exc.code} (kiểm tra model “{self.ollama_model}” đã được tải chưa) "
                "— đã dùng bản chuẩn hóa quy tắc."
            )
            return NormalizationResult(text, rule_text, rule_text, [], False, reason)
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
            return NormalizationResult(text, rule_text, rule_text, [], False, FALLBACK_NO_OLLAMA)

        ai_text = self._clean_ai_text(raw, rule_text)
        if not ai_text:
            return NormalizationResult(text, rule_text, rule_text, [], False, FALLBACK_NO_OLLAMA)

        warnings = self.validate_ai_output(rule_text, ai_text)
        if warnings:
            return NormalizationResult(
                text, rule_text, rule_text, warnings, False, FALLBACK_AI_REJECTED
            )
        return NormalizationResult(text, rule_text, ai_text, [], True)
