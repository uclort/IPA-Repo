"""Automatic Simplified Chinese translation / conversion for release notes.

- Traditional Chinese -> Simplified Chinese: 100% offline via OpenCC (t2s).
- Foreign languages (English, Japanese, Korean, etc.) -> Simplified Chinese:
  Uses keyless free public translation endpoints (Google Translate web endpoint
  with MyMemory fallback), keeping the original text and appending Simplified
  Chinese underneath.
- Already Simplified Chinese or bilingual (e.g. Chinese + English like
  HentaiPark): detected and skipped without modification.
"""

from __future__ import annotations

import re
from typing import Optional

import requests

try:
    from opencc import OpenCC

    _T2S_CONVERTER = OpenCC("t2s")
except Exception:
    _T2S_CONVERTER = None

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
LATIN_RE = re.compile(r"[A-Za-z]")
URL_RE = re.compile(r"https?://[^\s)>\]]+")
CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")

TRANSLATION_MARKER = "### 更新内容"
WHATS_CHANGED_HEADING_RE = re.compile(
    r"^\s*#{1,4}\s*(?:what'?s\s+changed|changes|changelog|release\s+notes)\b",
    re.IGNORECASE,
)
ZH_SECTION_HEADING_RE = re.compile(
    r"(?m)^\s*#{1,4}\s*(?:.*中文|更新内容|更新日志|更新说明)"
)
REDUNDANT_ZH_HEADING_RE = re.compile(
    r"^\s*#{1,4}\s*(?:更新内容|更新日志|更新说明|变更内容|发生了什么变化|有什么变化|更改内容|简体中文)\s*:?\s*\n+",
    re.IGNORECASE,
)


def _strip_non_prose(text: str) -> str:
    cleaned = CODE_BLOCK_RE.sub(" ", text)
    cleaned = MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = URL_RE.sub(" ", cleaned)
    cleaned = INLINE_CODE_RE.sub(" ", cleaned)
    return cleaned


def classify_text(text: str) -> str:
    """Classify release notes into 'skip', 'traditional', or 'foreign'.

    Returns:
        'skip': already contains Simplified Chinese (including bilingual CN+EN)
                or too short / already translated.
        'traditional': Traditional Chinese, should be converted offline via OpenCC.
        'foreign': predominantly non-Chinese (English, Japanese, Korean, etc.).
    """
    if not text or not text.strip():
        return "skip"
    if re.search(r"(?m)^\s*(?:简体中文：|###\s*更新内容(?:\s*$|[（(]))", text):
        return "skip"

    prose = _strip_non_prose(text)
    cjk_chars = CJK_RE.findall(prose)
    kana_chars = KANA_RE.findall(prose)
    hangul_chars = HANGUL_RE.findall(prose)
    latin_chars = LATIN_RE.findall(prose)

    cjk_count = len(cjk_chars)
    kana_count = len(kana_chars)
    hangul_count = len(hangul_chars)
    latin_count = len(latin_chars)
    total_letters = cjk_count + kana_count + hangul_count + latin_count

    if total_letters < 6:
        return "skip"

    # Explicit bilingual Chinese heading check (e.g. "## 中文", "### 更新内容")
    has_zh_section = bool(ZH_SECTION_HEADING_RE.search(text))

    # Japanese detection: significant kana presence without an explicit Chinese section
    if kana_count >= 5 and not has_zh_section:
        if (kana_count / max(1, cjk_count + kana_count)) >= 0.12:
            return "foreign"

    # Korean detection
    if hangul_count >= 5 and not has_zh_section and cjk_count < 20:
        return "foreign"

    # Substantial Chinese content present (either pure Chinese or bilingual CN+EN)
    has_substantial_cjk = (
        has_zh_section
        or cjk_count >= 40
        or (cjk_count >= 15 and (cjk_count / total_letters) >= 0.12)
    )

    if has_substantial_cjk:
        if _T2S_CONVERTER is not None and cjk_count > 0:
            converted = _T2S_CONVERTER.convert(prose)
            orig_cjk = CJK_RE.findall(prose)
            conv_cjk = CJK_RE.findall(converted)
            if len(orig_cjk) == len(conv_cjk):
                diff = sum(1 for a, b in zip(orig_cjk, conv_cjk) if a != b)
                if diff >= 3 and (diff / len(orig_cjk)) >= 0.05:
                    return "traditional"
        return "skip"

    return "foreign"


def _protect_tokens(text: str) -> tuple[str, dict[str, str]]:
    """Temporarily replace code spans and URLs with placeholders to preserve formatting."""
    placeholders: dict[str, str] = {}
    counter = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal counter
        key = f"__PH{counter}__"
        counter += 1
        placeholders[key] = match.group(0)
        return key

    protected = CODE_BLOCK_RE.sub(repl, text)
    protected = INLINE_CODE_RE.sub(repl, protected)
    protected = URL_RE.sub(repl, protected)
    return protected, placeholders


def _restore_tokens(text: str, placeholders: dict[str, str]) -> str:
    restored = text
    for key, val in placeholders.items():
        # Handle translators occasionally inserting spaces around placeholders
        restored = re.sub(rf"\s*{re.escape(key)}\s*", lambda _m, v=val: f" {v} " if v.startswith("`") else v, restored)
    # Clean up extra spaces before punctuation caused by restoration
    restored = re.sub(r" +([，。、；：！？）》】.,;:!?)])", r"\1", restored)
    restored = re.sub(r"([（《【(]) +", r"\1", restored)
    return restored.strip()


def _split_chunks(text: str, max_chars: int = 1600) -> list[str]:
    """Split text along line boundaries so each chunk stays under max_chars."""
    lines = text.split("\n")
    chunks: list[str] = []
    current: list[str] = []
    cur_len = 0

    for line in lines:
        add_len = len(line) + (1 if current else 0)
        if current and cur_len + add_len > max_chars:
            chunks.append("\n".join(current))
            current = [line]
            cur_len = len(line)
        else:
            current.append(line)
            cur_len += add_len

    if current:
        chunks.append("\n".join(current))
    return chunks


def _translate_google_free(chunk: str, timeout: int = 15) -> Optional[str]:
    """Translate a text chunk to zh-CN via Google Translate's keyless public endpoint."""
    resp = requests.get(
        "https://translate.googleapis.com/translate_a/single",
        params={
            "client": "gtx",
            "sl": "auto",
            "tl": "zh-CN",
            "dt": "t",
            "q": chunk,
        },
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
        return None
    parts = [seg[0] for seg in payload[0] if isinstance(seg, list) and seg and seg[0]]
    result = "".join(parts).strip()
    return result or None


def _translate_mymemory_free(chunk: str, timeout: int = 15) -> Optional[str]:
    """Fallback keyless public endpoint (MyMemory, best for chunks <= 450 chars)."""
    sub_chunks = _split_chunks(chunk, max_chars=420)
    translated_parts: list[str] = []
    for part in sub_chunks:
        if not part.strip():
            translated_parts.append(part)
            continue
        resp = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": part, "langpair": "en|zh-CN"},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = (data.get("responseData") or {}).get("translatedText") or ""
        if not text:
            return None
        translated_parts.append(text.strip())
    return "\n".join(translated_parts).strip() or None


def translate_to_zh_cn(text: str) -> tuple[str, Optional[str], str]:
    """Detect language and return (mode, simplified_chinese_text_or_None, engine_name).

    mode is one of: 'skip', 'traditional', 'foreign', 'failed'.
    engine_name is one of: 'OpenCC', 'Google', 'MyMemory', ''.
    """
    mode = classify_text(text)
    if mode == "skip":
        return "skip", None, ""

    if mode == "traditional":
        if _T2S_CONVERTER is None:
            return "failed", None, ""
        converted = _T2S_CONVERTER.convert(text).strip()
        if not converted or converted == text.strip():
            return "skip", None, ""
        return "traditional", converted, "OpenCC"

    # Foreign language -> Simplified Chinese
    protected, placeholders = _protect_tokens(text)
    chunks = _split_chunks(protected, max_chars=1600)
    translated_chunks: list[str] = []
    engines_used: list[str] = []

    for chunk in chunks:
        if not chunk.strip():
            translated_chunks.append(chunk)
            continue
        translated = None
        engine = ""
        try:
            translated = _translate_google_free(chunk)
            if translated:
                engine = "Google"
        except Exception:
            translated = None
        if translated is None:
            try:
                translated = _translate_mymemory_free(chunk)
                if translated:
                    engine = "MyMemory"
            except Exception:
                translated = None
        if translated is None:
            return "failed", None, ""
        if engine and engine not in engines_used:
            engines_used.append(engine)
        translated_chunks.append(translated)

    merged = "\n".join(translated_chunks)
    restored = _restore_tokens(merged, placeholders)
    if not restored or restored == text.strip():
        return "skip", None, ""
    engine_name = "/".join(engines_used) if engines_used else "Google"
    return "foreign", restored, engine_name


def _is_predominantly_cjk(text: str) -> bool:
    prose = _strip_non_prose(text)
    cjk = len(CJK_RE.findall(prose))
    latin = len(LATIN_RE.findall(prose))
    return cjk > 0 and cjk >= latin


def _format_engine_note(engine: Optional[str], mode: Optional[str] = None) -> str:
    eng = (engine or "").strip()
    if not eng:
        eng = "OpenCC" if mode == "traditional" else ""
    if eng == "OpenCC":
        return "OpenCC 繁转简，仅供参考"
    if eng:
        return f"{eng} 翻译，仅供参考"
    return "机器翻译，仅供参考"


def combine_with_translation(
    original: str,
    translated: Optional[str],
    mode: Optional[str] = None,
    engine: Optional[str] = None,
) -> str:
    """Format bilingual release notes with Simplified Chinese first and symmetric `---` divider.

    Follows Mori's release notes style, adding a concise engine notice when translated:
    - Chinese section: `### 更新内容（Google 翻译，仅供参考）` / `### 更新内容（OpenCC 繁转简，仅供参考）`
    - Symmetric divider: `\\n\\n---\\n\\n`
    - Original section: `### What's Changed` for English/foreign notes (avoiding duplicate
      headings if already present), or `### 原文` for Traditional Chinese notes.
    """
    orig = (original or "").strip()
    trans = (translated or "").strip()
    if not trans or trans == orig:
        return orig
    if ZH_SECTION_HEADING_RE.search(orig):
        return orig

    # Strip redundant leading translated heading if the original began with "What's Changed"
    trans_body = REDUNDANT_ZH_HEADING_RE.sub("", trans).strip()
    note = _format_engine_note(engine, mode=mode)
    zh_section = f"{TRANSLATION_MARKER}（{note}）\n\n{trans_body}"

    is_trad_or_cjk = mode == "traditional" or _is_predominantly_cjk(orig)
    if WHATS_CHANGED_HEADING_RE.match(orig):
        orig_section = orig
    elif is_trad_or_cjk:
        if re.match(r"^\s*#{1,4}\s+", orig):
            orig_section = orig
        else:
            orig_section = f"### 原文\n\n{orig}"
    else:
        orig_section = f"### What's Changed\n\n{orig}"

    return f"{zh_section}\n\n---\n\n{orig_section}"
