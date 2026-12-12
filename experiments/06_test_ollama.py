"""Thử nghiệm 6 (Giai đoạn 1 - Vòng 2): Kết hợp từ điển viết tắt + Ollama + kiểm tra sai khác chặt chẽ."""

import difflib
import json
import re
import sys
import urllib.error
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

OLLAMA_API_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen2.5:7b"

# Từ điển mở rộng các từ viết tắt tiếng Việt phổ biến, rõ nghĩa
VI_SLANG_MAP = {
    "ko": "không",
    "k": "không",
    "khum": "không",
    "khôm": "không",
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
    "hok": "không",
    "lun": "luôn",
    "oke": "ok",
    "tr": "trời",
}

SYSTEM_PROMPT = """Bạn là bộ chuẩn hóa văn bản tiếng Việt cho TTS.
Đoạn văn đã được thay sẵn một số từ viết tắt cơ bản. Nhiệm vụ của bạn:
- Chỉ sửa nốt những từ viết tắt rõ ràng còn sót hoặc số/ký hiệu khó đọc (vd: 'vs' trong câu tiếng Việt -> 'với', 'bt' -> 'bình thường'/'biết' nếu rõ nghĩa).
- TUYỆT ĐỐI KHÔNG xóa từ, KHÔNG thêm từ mới (như tự thêm 'bạn', 'ơi', 'nhé'), KHÔNG đổi từ tiếng Việt đã đầy đủ nghĩa sang từ khác (vd giữ nguyên 'tim', không đổi thành 'lượt thích'; giữ nguyên 'hã'/'hả').
- Giữ nguyên từ tiếng Anh (vd: can, can't, paint, AI).
- Chỉ trả về DUY NHẤT câu kết quả, không giải thích.

Ví dụ 1:
Input: tôi làm cái tay với con chuột nhà tôi rồi áp lực quá
Output: tôi làm cái tay với con chuột nhà tôi rồi áp lực quá

Ví dụ 2:
Input: Bài này đạt 3,5 nghìn tim và 120 bình luận rồi, đọc được đó mọi người
Output: Bài này đạt 3,5 nghìn tim và 120 bình luận rồi, đọc được đó mọi người"""


def rule_based_pre_normalize(text: str) -> str:
    """Lớp 1: Mở rộng trước các từ viết tắt rõ nghĩa, số lượng k/K và bỏ mặt cười chữ."""
    # Bỏ các ký tự cười kiểu =))), :))), :)))), :v ở cuối/giữa câu
    cleaned = re.sub(r"(?<!\w)[:=][)D(P]+|(?<!\w)=+\)+", " ", text)

    # Chuyển số có hậu tố k/K (vd 3.5k -> 3,5 nghìn; 1k -> 1 nghìn)
    def repl_k(match: re.Match) -> str:
        num = match.group(1).replace(".", ",")
        return f"{num} nghìn"

    cleaned = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*[kK]\b", repl_k, cleaned)

    # Thay các từ viết tắt rõ nghĩa theo ranh giới từ (giữ ngữ cảnh tiếng Anh cho 'vs')
    tokens = re.split(r"(\s+)", cleaned)
    out_tokens: list[str] = []
    for i, tok in enumerate(tokens):
        if not tok or tok.isspace():
            out_tokens.append(tok)
            continue

        m = re.match(r"^([^\w]*?)([\w]+)([^\w]*)$", tok, flags=re.UNICODE)
        if not m:
            out_tokens.append(tok)
            continue

        prefix, core, suffix = m.groups()
        low = core.lower()
        if low in VI_SLANG_MAP:
            replacement = VI_SLANG_MAP[low]
            # Giữ viết hoa chữ cái đầu nếu từ gốc ở đầu câu/viết hoa
            if core[0].isupper() and len(core) == 1:
                replacement = replacement.capitalize()
            elif core[0].isupper():
                replacement = replacement[0].upper() + replacement[1:]
            out_tokens.append(f"{prefix}{replacement}{suffix}")
        elif low == "vs":
            # Chỉ đổi 'vs' -> 'với' nếu xung quanh không phải toàn từ tiếng Anh
            prev_word = tokens[i - 2].lower() if i >= 2 else ""
            next_word = tokens[i + 2].lower() if i + 2 < len(tokens) else ""
            is_english_pair = bool(
                re.match(r"^[a-z']+$", prev_word) and re.match(r"^[a-z']+$", next_word)
            )
            out_tokens.append(tok if is_english_pair else f"{prefix}với{suffix}")
        else:
            out_tokens.append(tok)

    return re.sub(r"\s{2,}", " ", "".join(out_tokens)).strip()


def get_installed_models() -> list[str]:
    """Lấy danh sách model đang có trong Ollama cục bộ."""
    req = urllib.request.Request(f"{OLLAMA_API_URL}/api/tags", method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [m.get("name", "") for m in data.get("models", [])]


def normalize_with_ollama(text: str, model: str) -> tuple[str, dict]:
    """Gọi Ollama cục bộ để tinh chỉnh câu đã qua Lớp 1."""
    payload = {
        "model": model,
        "stream": False,
        "options": {
            "temperature": 0.0,
            "top_p": 0.9,
            "num_ctx": 1024,
        },
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Input: {text}\nOutput:"},
        ],
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{OLLAMA_API_URL}/api/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    stats = {
        "load_s": round(data.get("load_duration", 0) / 1e9, 2),
        "eval_s": round(data.get("eval_duration", 0) / 1e9, 2),
        "total_s": round(data.get("total_duration", 0) / 1e9, 2),
    }
    return data.get("message", {}).get("content", "").strip(), stats


def tokenize_words(text: str) -> list[str]:
    """Tách từ giữ chữ và số để kiểm tra sai khác."""
    return re.findall(r"\w+(?:['’]\w+)?", text.lower(), flags=re.UNICODE)


def has_vietnamese_diacritic(word: str) -> bool:
    """Kiểm tra từ có dấu tiếng Việt (thường là từ đầy đủ, không nên bị đổi sang từ khác)."""
    return bool(re.search(r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", word))


def validate_diff(pre_text: str, final_text: str) -> dict:
    """Kiểm tra xem bước AI có tự ý xóa từ, thêm từ lạ, hay sửa nhầm từ tiếng Việt đầy đủ không."""
    pre_words = tokenize_words(pre_text)
    fin_words = tokenize_words(final_text)

    matcher = difflib.SequenceMatcher(None, pre_words, fin_words)
    changes = []
    warnings = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_seg = " ".join(pre_words[i1:i2])
        new_seg = " ".join(fin_words[j1:j2])
        changes.append(f"[{tag}] '{old_seg}' -> '{new_seg}'")

        if tag == "delete":
            warnings.append(f"AI da xoa tu: '{old_seg}'")
        elif tag == "insert":
            warnings.append(f"AI tu chen them tu: '{new_seg}'")
        elif tag == "replace":
            # Cảnh báo nếu AI sửa một từ tiếng Việt có dấu (đã đầy đủ)
            if any(has_vietnamese_diacritic(w) and len(w) >= 2 for w in pre_words[i1:i2]):
                warnings.append(f"AI sua tu co dau co san: '{old_seg}' -> '{new_seg}'")

    return {
        "changes": changes,
        "warnings": warnings,
    }


def main() -> None:
    print("=== KIEM CHUNG CHUAN HOA 2 LOP (TU DIEN + OLLAMA + KIEM TRA CODE) ===")
    try:
        models = get_installed_models()
    except urllib.error.URLError as exc:
        print(f"[LOI] Khong ket noi duoc Ollama: {exc}")
        return

    chosen_model = DEFAULT_MODEL if DEFAULT_MODEL in models else (models[0] if models else "")
    if not chosen_model:
        print("Chua co model trong Ollama.")
        return

    samples = [
        "mn ơi cho e hỏi lm sao phân biệt khi nghe can vs can't ạ, e nghe ko đc rõ lắm :)))",
        "m ơi m lm t phải coi lại cái tay vs cái con chuột máy tính nhà t r áp lực quá",
        "Bài này đạt 3.5k tim và 120 bình luận r, đọc đc đó mn",
        "K phải paint chỉ vẽ được căn nhà hoi hã",
    ]

    for idx, orig in enumerate(samples, 1):
        pre = rule_based_pre_normalize(orig)
        ai_out, stats = normalize_with_ollama(pre, chosen_model)
        report = validate_diff(pre, ai_out)

        # Nếu lớp kiểm tra phát hiện AI tự ý sửa/xóa/thêm sai, tự động rơi về bản Lớp 1 an toàn
        final_safe = pre if report["warnings"] else ai_out

        print(f"--- Mau {idx} ---")
        print(f"GOC        : {orig}")
        print(f"LOP 1 (QD) : {pre}")
        print(f"OLLAMA     : {ai_out} ({stats['total_s']}s)")
        if report["warnings"]:
            print(f"[CHAN AI]  : {report['warnings']} -> Giu ban an toan!")
        print(f"KET QUA    : {final_safe}\n")


if __name__ == "__main__":
    main()
