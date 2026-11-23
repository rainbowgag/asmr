"""Title normalisation, validation, de-duplication and template fallback."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

HARD_LIMIT = 100          # YouTube title limit (characters); re-checked at deploy time
FORBIDDEN_CHARS = set("<>")

# Always rejected: medical / therapeutic claims.
MEDICAL_TERMS = [
    "治療", "治る", "治す", "医療", "不眠症", "うつ", "鬱", "症状", "効果保証", "診断",
    "治疗", "治愈", "疗效", "失眠症", "抑郁", "医疗",
    "cure", "cures", "therapy", "therapeutic", "treatment", "insomnia cure", "heal",
]
# Allowed only when the matching tag/flag is present.
CONDITIONAL_CLAIMS: dict[str, list[str]] = {
    "ear_cleaning": ["耳かき", "耳掃除", "採耳", "采耳", "ear cleaning", "earcleaning", "ear pick"],
    "no_talking": ["囁きなし", "ささやきなし", "無言", "ノートーキング", "no talking", "notalking", "声なし"],
    "audio_quality": ["高音質", "ハイレゾ", "バイノーラル", "binaural", "3dio", "hi-res", "hires"],
}
# Which content tags unlock which conditional claim.
CLAIM_TAG_HINTS: dict[str, list[str]] = {
    "ear_cleaning": ["耳かき", "耳掃除", "採耳", "采耳", "ear cleaning", "earcleaning"],
    "audio_quality": ["バイノーラル", "binaural", "3dio", "高音質", "ハイレゾ"],
}

_WS = re.compile(r"\s+")
_DIGITS = re.compile(r"[0-9０-９]+")
_PUNCT = re.compile(r"[\s\-_|｜/／・。、,.!！?？:：;；~〜\[\]【】()（）「」『』#＃]+")


def normalize(title: str) -> str:
    t = unicodedata.normalize("NFKC", title).casefold()
    return _WS.sub(" ", t).strip()


def skeleton(title: str) -> str:
    """Normalised title with digits/punctuation removed (for near-dup check)."""
    t = normalize(title)
    t = _DIGITS.sub("#", t)
    return _PUNCT.sub("", t)


def ngrams(s: str, n: int = 3) -> set[str]:
    if len(s) < n:
        return {s} if s else set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def similarity(a: str, b: str, n: int = 3) -> float:
    ga, gb = ngrams(skeleton(a), n), ngrams(skeleton(b), n)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _is_kana(ch: str) -> bool:
    o = ord(ch)
    return (0x3040 <= o <= 0x30FF and ch not in "・ー") or (0xFF66 <= o <= 0xFF9D)


def _is_han(ch: str) -> bool:
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF) or (0x3400 <= o <= 0x4DBF)


def detect_language(text: str) -> str | None:
    """The language a title is written in: any kana -> "ja", Chinese characters only -> "zh",
    Latin letters only -> "en", nothing to go by -> None.  The title language itself is
    decided by the title prompt."""
    t = unicodedata.normalize("NFKC", text or "")
    if any(_is_kana(c) for c in t):
        return "ja"
    if any(_is_han(c) for c in t):
        return "zh"
    if sum(c.isascii() and c.isalpha() for c in t) >= 3:
        return "en"
    return None


# "标题为英文" / "英文为主" / "titles in English" ... -> the language the prompt asks for
_LANG_WORDS = {"en": r"(?:英文|英语|English|english)", "ja": r"(?:日文|日语|日本語|Japanese|japanese)",
               "zh": r"(?:简体中文|中文|汉语|Chinese|chinese)"}


def prompt_language(prompt: str) -> str | None:
    """The title language a prompt asks for, or None when it does not say.  Only explicit
    instructions count ("标题为英文", "英文为主", "in English"), not words mentioned in passing
    such as the "short_cover_text_ja" field; when several match, the first one wins."""
    best: tuple[int, str] | None = None
    for lang, w in _LANG_WORDS.items():
        for pat in (rf"标题[^。；;\n]{{0,8}}?(?:为|用|是|使用|写成|采用)\s*{w}", rf"{w}(?:标题|为主)",
                    rf"(?:用|使用|采用){w}(?:写|撰写|生成|创作)", rf"(?:titles?|written)\s+in\s+{w}"):
            m = re.search(pat, prompt or "")
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), lang)
    return best[1] if best else None


@dataclass
class TitlePolicy:
    min_len: int = 40
    target_min: int = 70
    target_max: int = 95
    hard_limit: int = HARD_LIMIT
    similarity_threshold: float = 0.85
    no_talking_verified: bool = False
    content_tags: list[str] = field(default_factory=list)


@dataclass
class TitleCheck:
    ok: bool
    reasons: list[str]
    normalized: str


def _has(term_list: list[str], text: str) -> bool:
    return any(normalize(t) in text for t in term_list)


def check_title(title: str, history: list[str], policy: TitlePolicy) -> TitleCheck:
    reasons: list[str] = []
    norm = normalize(title)
    stripped = title.strip()
    if stripped != title or "\n" in title or "\r" in title:
        reasons.append("whitespace_or_newline")
    if any(c in FORBIDDEN_CHARS for c in title):
        reasons.append("forbidden_char")
    if any(unicodedata.category(c) == "Cc" for c in title):
        reasons.append("control_char")
    n = len(stripped)
    if n > policy.hard_limit:
        reasons.append(f"too_long:{n}")
    if n < policy.min_len:
        reasons.append(f"too_short:{n}")
    if _has(MEDICAL_TERMS, norm):
        reasons.append("medical_claim")
    tags_norm = " ".join(normalize(t) for t in policy.content_tags)
    for claim, terms in CONDITIONAL_CLAIMS.items():
        if not _has(terms, norm):
            continue
        if claim == "no_talking":
            if not policy.no_talking_verified:
                reasons.append("unverified_claim:no_talking")
        elif not any(normalize(h) in tags_norm for h in CLAIM_TAG_HINTS.get(claim, [])):
            reasons.append(f"unverified_claim:{claim}")
    hist_norm = {normalize(h) for h in history}
    if norm in hist_norm:
        reasons.append("duplicate")
    else:
        for h in history:
            if similarity(title, h) >= policy.similarity_threshold:
                reasons.append("too_similar")
                break
    return TitleCheck(ok=not reasons, reasons=reasons, normalized=norm)


def score(title: str, policy: TitlePolicy) -> float:
    """Prefer titles inside the target length band."""
    n = len(title)
    if policy.target_min <= n <= policy.target_max:
        return 1.0
    if n < policy.target_min:
        return n / policy.target_min
    return max(0.0, 1 - (n - policy.target_max) / 20)


def pick_title(candidates: list[str], history: list[str], policy: TitlePolicy) -> tuple[str | None, list[dict]]:
    report = []
    best, best_score = None, -1.0
    for c in candidates:
        if not isinstance(c, str):
            continue
        chk = check_title(c, history, policy)
        report.append({"title": c, "ok": chk.ok, "reasons": chk.reasons})
        if chk.ok:
            s = score(c, policy)
            if s > best_score:
                best, best_score = c, s
    return best, report


DEFAULT_FALLBACK_TEMPLATES = [
    "【ASMR】{tags_ja}でゆったり{minutes}分｜作業用・睡眠用BGMにどうぞ No.{n} {tags_en} ASMR",
    "{tags_ja}の音に包まれる{minutes}分間｜リラックスタイムのお供に【ASMR】#{n} {tags_en}",
    "【{minutes}分】{tags_ja}の心地よい音をじっくり｜おやすみ前のひとときに #{n}｜{tags_en} ASMR",
    "静かな夜に聴きたい{tags_ja}の音 {minutes}分【ASMR】Vol.{n}｜{tags_en} sounds",
]


# used when the channel's recent titles are Chinese (the prompt asks for Chinese titles)
DEFAULT_FALLBACK_TEMPLATES_ZH = [
    "【ASMR】{tags_ja}陪你放松{minutes}分钟｜睡前助眠·学习工作背景音 No.{n} {tags_en} ASMR",
    "沉浸在{tags_ja}的声音里{minutes}分钟｜安静放松的睡前时光【ASMR】#{n} {tags_en}",
    "【{minutes}分钟】{tags_ja}的舒服声音慢慢听｜晚安前的放松时刻 #{n}｜{tags_en} ASMR",
    "安静夜晚想听的{tags_ja}声音 {minutes}分钟【ASMR】Vol.{n}｜{tags_en} sounds",
]


# used when the prompt asks for English titles (or the channel's recent titles are English)
DEFAULT_FALLBACK_TEMPLATES_EN = [
    "{minutes} Minutes of {tags_en} ASMR for Deep Relaxation and Sleep | No.{n}",
    "Relaxing {tags_en} Sounds to Unwind Before Bed | {minutes} Min ASMR #{n}",
    "[{minutes} Min] Gentle {tags_en} ASMR for Study, Work and Sleep | Vol.{n}",
    "Quiet Night {tags_en} ASMR | {minutes} Minutes of Calm Sounds #{n}",
]


def fallback_title(templates: list[str], tags_ja: list[str], tags_en: list[str], minutes: int,
                   number: int, history: list[str], policy: TitlePolicy, language: str = "ja") -> str:
    """Approved template + real tags + unique number.  Always returns something valid-length."""
    zh = language == "zh"
    tj = ("·" if zh else "・").join(tags_ja[:3]) or ("放松" if zh else "癒し")
    te = " ".join(tags_en[:3]) or "relaxing"
    if language == "en":
        te = " ".join(t.strip() for t in tags_en[:2] if t.strip()) or "Relaxing"
        tpls = templates or DEFAULT_FALLBACK_TEMPLATES_EN
    else:
        tpls = templates or (DEFAULT_FALLBACK_TEMPLATES_ZH if zh else DEFAULT_FALLBACK_TEMPLATES)
    last = ""
    for k in range(len(tpls) * 3):
        tpl = tpls[(number + k) % len(tpls)]
        t = tpl.format(tags_ja=tj, tags_en=te, minutes=minutes, n=number + k // len(tpls))
        t = t[:policy.hard_limit].rstrip()
        last = t
        relaxed = TitlePolicy(**{**policy.__dict__, "similarity_threshold": 1.01, "min_len": 1})
        if check_title(t, history, relaxed).ok:
            return t
    return last
