from __future__ import annotations

from dataclasses import asdict, dataclass
from html import unescape
import json
from pathlib import Path
import re
from typing import Any


_ALLOWED_ACTIONS = {"OPEN_DETAIL", "SKIP"}
_ALLOWED_POLICIES = {"required", "optional", "ignore"}


def normalize_text(value: Any) -> str:
    """Normalize visible card text for simple, explainable matching."""
    raw = unescape(str(value or ""))
    raw = re.sub(r"<[^>]+>", " ", raw)
    return " ".join(raw.casefold().split())


def _clean_keywords(values: Any) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = re.split(r"[,，、\n]", values)
    if not isinstance(values, (list, tuple)):
        raise ValueError("keywords must be a list or comma-separated string")
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        item = " ".join(str(value).split()).strip()
        key = item.casefold()
        if item and key not in seen:
            cleaned.append(item)
            seen.add(key)
    return tuple(cleaned)


@dataclass(frozen=True)
class CandidateCard:
    """Visible fields from one candidate card before opening the detail view."""

    candidate_id: str = ""
    candidate_name: str = ""
    school: str = ""
    major: str = ""
    other_text: str = ""
    school_complete: bool = True
    major_complete: bool = True
    # BOSS may expose a colleague-contact icon or an equivalent card marker.
    # Keep the raw signal for an auditable skip reason, without storing any
    # message contents.
    colleague_contacted: bool = False
    colleague_contact_signal: str = ""

    @classmethod
    def from_text(cls, text: str) -> "CandidateCard":
        """Compatibility helper for tests and callers with one text blob."""
        return cls(other_text=text)

    def all_text(self) -> str:
        return " ".join(part for part in (self.school, self.major, self.other_text) if part)


@dataclass(frozen=True)
class PrefilterConfig:
    """Rules for the cheap candidate-card prefilter."""

    version: int = 1
    job_name: str = ""
    include_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    major_keywords: tuple[str, ...] = ()
    school_keywords: tuple[str, ...] = ()
    # Each field can be required, optional, or ignored for this job.
    major_policy: str = "optional"
    school_policy: str = "optional"
    # OPEN_DETAIL protects recall when the card is incomplete.
    non_match_action: str = "OPEN_DETAIL"
    min_include_hits: int = 1
    # This is deliberately enabled by default: a visible colleague-contact
    # marker means this candidate belongs to another teammate's workflow.
    skip_colleague_contacted: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PrefilterConfig":
        action = str(raw.get("non_match_action", "OPEN_DETAIL")).upper()
        if action not in _ALLOWED_ACTIONS:
            raise ValueError("non_match_action must be OPEN_DETAIL or SKIP")
        major_policy = str(raw.get("major_policy", "optional")).lower()
        school_policy = str(raw.get("school_policy", "optional")).lower()
        if major_policy not in _ALLOWED_POLICIES:
            raise ValueError("major_policy must be required, optional, or ignore")
        if school_policy not in _ALLOWED_POLICIES:
            raise ValueError("school_policy must be required, optional, or ignore")
        min_hits = int(raw.get("min_include_hits", 1))
        if min_hits < 1:
            raise ValueError("min_include_hits must be at least 1")
        include_keywords = _clean_keywords(raw.get("include_keywords", []))
        major_keywords = _clean_keywords(raw.get("major_keywords", []))
        school_keywords = _clean_keywords(raw.get("school_keywords", []))
        if major_policy == "required" and not major_keywords:
            raise ValueError("required major_policy needs major_keywords")
        if school_policy == "required" and not school_keywords:
            raise ValueError("required school_policy needs school_keywords")
        has_hard_rule = (
            bool(include_keywords)
            or (major_policy == "required" and bool(major_keywords))
            or (school_policy == "required" and bool(school_keywords))
        )
        if action == "SKIP" and not has_hard_rule:
            raise ValueError(
                "SKIP needs include_keywords or a required school/major rule"
            )
        return cls(
            version=int(raw.get("version", 1)),
            job_name=str(raw.get("job_name", "")).strip(),
            include_keywords=include_keywords,
            exclude_keywords=_clean_keywords(raw.get("exclude_keywords", [])),
            major_keywords=major_keywords,
            school_keywords=school_keywords,
            major_policy=major_policy,
            school_policy=school_policy,
            non_match_action=action,
            min_include_hits=min_hits,
            skip_colleague_contacted=bool(raw.get("skip_colleague_contacted", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "include_keywords": list(self.include_keywords),
            "exclude_keywords": list(self.exclude_keywords),
            "major_keywords": list(self.major_keywords),
            "school_keywords": list(self.school_keywords),
        }


@dataclass(frozen=True)
class PrefilterResult:
    decision: str
    matched_keywords: tuple[str, ...] = ()
    excluded_keywords: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "matched_keywords": list(self.matched_keywords),
            "excluded_keywords": list(self.excluded_keywords),
        }


def _field_match(value: str, keywords: tuple[str, ...]) -> tuple[str, ...]:
    normalized = normalize_text(value)
    return tuple(
        keyword for keyword in keywords
        if normalize_text(keyword) and normalize_text(keyword) in normalized
    )


def _check_field(
    label: str,
    value: str,
    keywords: tuple[str, ...],
    policy: str,
    complete: bool,
) -> tuple[str, tuple[str, ...], str]:
    """Return (decision, matches, reason) for one structured card field."""
    if policy == "ignore":
        return "PASS", (), f"{label}字段已忽略"
    matches = _field_match(value, keywords)
    if matches:
        return "PASS", matches, f"命中{label}关键词"
    if policy == "required" and value.strip() and complete:
        return "SKIP", (), f"卡片中的{label}未命中要求"
    if policy == "required" and value.strip() and not complete:
        return "OPEN_DETAIL", (), f"卡片中的{label}可能被截断"
    # A missing field is not evidence of a mismatch. Open the detail page.
    return "OPEN_DETAIL", (), f"卡片未提供足够的{label}信息"


def evaluate_card(card: CandidateCard | str, config: PrefilterConfig) -> PrefilterResult:
    """Evaluate one candidate card without opening the detail dialog.

    The default is recall-first: missing fields lead to OPEN_DETAIL rather than
    a hard rejection, because a card may omit the candidate's major or school.
    """
    snapshot = CandidateCard.from_text(card) if isinstance(card, str) else card
    if config.skip_colleague_contacted and snapshot.colleague_contacted:
        signal = snapshot.colleague_contact_signal or "卡片同事沟通标记"
        return PrefilterResult(
            "SKIP",
            matched_keywords=(f"同事沟通:{signal}",),
            reason="卡片标记已有同事沟通，直接跳过",
        )
    normalized_all = normalize_text(snapshot.all_text())
    excluded = _field_match(normalized_all, config.exclude_keywords)
    if excluded:
        return PrefilterResult("SKIP", excluded_keywords=excluded, reason="命中明确排除条件")

    matched: list[str] = []
    reasons: list[str] = []
    for label, value, keywords, policy, complete in (
        ("专业", snapshot.major, config.major_keywords, config.major_policy, snapshot.major_complete),
        ("学校", snapshot.school, config.school_keywords, config.school_policy, snapshot.school_complete),
    ):
        decision, field_matches, reason = _check_field(label, value, keywords, policy, complete)
        if decision == "SKIP":
            return PrefilterResult("SKIP", reason=reason)
        if field_matches:
            matched.extend(f"{label}:{item}" for item in field_matches)
        reasons.append(reason)

    # Generic card keywords cover every field visible on the card. This lets
    # one gate use a major or school term without duplicating it in two lists.
    generic_matches = _field_match(snapshot.all_text(), config.include_keywords)
    if len(generic_matches) >= config.min_include_hits and generic_matches:
        matched.extend(f"其他:{item}" for item in generic_matches)
        reasons.append("命中卡片通用关键词")
    elif config.include_keywords:
        if config.non_match_action == "SKIP":
            return PrefilterResult("SKIP", reason="未命中卡片通用关键词")
        reasons.append("卡片未命中通用关键词，打开详情确认")

    if not matched and not reasons:
        return PrefilterResult("OPEN_DETAIL", reason="没有配置可执行的预筛条件")
    return PrefilterResult(
        "OPEN_DETAIL",
        matched_keywords=tuple(matched),
        reason="；".join(reasons) or "打开详情继续判断",
    )


def load_config(path: str | Path) -> PrefilterConfig:
    source = Path(path)
    return PrefilterConfig.from_dict(json.loads(source.read_text(encoding="utf-8")))


def save_config(path: str | Path, config: PrefilterConfig) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
