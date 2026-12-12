from __future__ import annotations

"""Transparent local detail evaluator used by the one-click dry-run.

This is intentionally a conservative fallback. It does not make a final
hiring decision and it does not call an external model. A real AI evaluator
can still use ``build_detail_prompt`` and return the same structured result.
"""

import re

from .detail_screening import CandidateDetail, DetailScreeningConfig, DetailScreeningResult
from .school_match import TIER_LABELS, match_school_tiers, split_gate_words


_MATH_MAJOR_TERMS = (
    "基础数学",
    "计算数学",
    "概率论与数理统计",
    "应用数学",
    "运筹学与控制论",
    "数学与应用数学",
    "信息与计算科学",
    "统计学",
    "应用统计学",
)


def _contains(text: str, term: str) -> bool:
    return term.casefold() in text.casefold()


def _term_hit(term: str, detail: CandidateDetail, context: str) -> bool:
    """Match common profile phrases to the fields that provide their evidence."""

    normalized = term.casefold()
    if "python" in normalized:
        return _contains(context, "python")
    if "数学类" in term or ("数学" in term and "专业" in term):
        major_text = f"{detail.major} {detail.school}"
        return any(_contains(major_text, item) for item in _MATH_MAJOR_TERMS)
    if "可核实" in term and "教育经历" in term:
        return bool(detail.school.strip() and detail.education.strip())
    return _contains(context, term)


def _matching_terms(text: str, terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(term for term in terms if _contains(text, term))


def _salary_range_k(text: str) -> tuple[float, float] | None:
    """Read common monthly salary ranges such as 20-40K or 20K-40K."""

    match = re.search(
        r"(?P<low>\d+(?:\.\d+)?)\s*[万kK]?\s*[-~至到]\s*"
        r"(?P<high>\d+(?:\.\d+)?)\s*[万kK]",
        text,
    )
    if not match:
        return None
    low = float(match.group("low"))
    high = float(match.group("high"))
    if "万" in match.group(0):
        low *= 10
        high *= 10
    return (min(low, high), max(low, high))


_WHITESPACE = re.compile(r"\s+")


def _hits(terms: tuple[str, ...], text: str) -> tuple[str, ...]:
    """关键词命中：两边都去掉空白再比。

    BOSS 有时把英文技能名渲染成断行或分开的 span（``P y t h o n``），原样
    比对会漏掉。单字母词例外——``R`` 去掉空白后会匹配几乎所有文本。
    """
    folded = str(text or "").casefold()
    packed = _WHITESPACE.sub("", folded)
    hits: list[str] = []
    for term in terms:
        needle = str(term or "").casefold()
        packed_needle = _WHITESPACE.sub("", needle)
        if not packed_needle:
            continue
        if len(packed_needle) == 1:
            # 单字母（R、C 这类）必须独立成词：「ResNet」里不算有 R。
            matched = bool(
                re.search(
                    rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", folded
                )
            )
        else:
            matched = packed_needle in packed
        if matched:
            hits.append(term)
    return tuple(hits)


def _school_gate(
    detail: CandidateDetail,
    config: DetailScreeningConfig,
    extra_tiers: set[str] | None = None,
    extra_source: str = "",
) -> tuple[list[str], list[str]]:
    """学校门禁：本科 / 硕士那一段的学校必须命中要求的档位。

    只看教育经历里对应那一条，不在整份简历里搜校名——否则一个本科双非、
    硕士 985 的人会被误判成本科也是 985。

    ``extra_tiers`` 来自自定义筛选项：用户在筛选项里写「985」「211」「qs前200」
    时，那几个词不按字面匹配，而是把对应的档位加进来（相当于打开门禁开关）。
    """
    gate = config.school_gate
    extra = set(extra_tiers or ())
    if not gate.enabled and not extra:
        return [], []

    allowed = set(gate.tiers) | extra
    # 标签按「配置里的顺序 → 筛选项补充的档位」排列，日志读起来稳定。
    ordered = list(gate.tiers) + [
        tier for tier in ("985", "211", "QS100", "QS200")
        if tier in extra and tier not in gate.tiers
    ]
    if "QS200" in allowed:
        # QS 前 200 包含前 100，同时出现时只留范围大的那个，日志别写成两段。
        ordered = [tier for tier in ordered if tier != "QS100"] or ordered
    labels = "/".join(TIER_LABELS.get(tier, tier) for tier in ordered)
    source = f"（来自筛选项：{extra_source}）" if extra_source and extra else ""
    entries = [item for item in detail.education_entries if item.school.strip()]

    def hit_label(tiers: frozenset[str]) -> str:
        for tier in ordered:
            if tier in tiers:
                return TIER_LABELS.get(tier, tier)
        for tier in tiers:
            return TIER_LABELS.get(tier, tier)
        return ""

    if not entries:
        # 拆不出条目（简历结构异常）：退回整段教育文本，只做包含匹配。
        tiers = match_school_tiers(detail.school)
        if tiers & allowed:
            return [
                f"学校命中：{detail.school[:40]}（{hit_label(tiers)}）{source}"
            ], []
        return [], [
            f"学校未识别（读到：{detail.school[:40] or '空'}，要求 {labels}）{source}"
        ]

    gated = [item for item in entries if item.degree in gate.degrees]
    if not gated:
        # 最高学历是博士，或不在这道门的适用范围里，直接放行。
        return [], []

    if gate.mode == "any":
        for item in gated:
            tiers = match_school_tiers(item.school)
            if tiers & allowed:
                return [
                    f"学校命中：{item.school}（{hit_label(tiers)}）{source}"
                ], []
        names = "、".join(item.school for item in gated)
        return [], [f"学校不符（{names}，要求 {labels}）{source}"]

    # 默认：看最高学历那一段。
    target = max(gated, key=lambda item: _RANK.get(item.degree, -1))
    tiers = match_school_tiers(target.school)
    if tiers & allowed:
        return [
            f"学校命中：{target.school}（{target.degree}·{hit_label(tiers)}）{source}"
        ], []
    return [], [
        f"学校不符（{target.degree}：{target.school or '未读到'}，要求 {labels}）{source}"
    ]


_RANK = {"博士": 4, "硕士": 3, "本科": 2, "大专": 1, "专科": 1, "高职": 1, "高中": 0}

#: 学历词本身不是专业名；去掉它们以后还剩字，才算"读到了专业"。
_DEGREE_WORDS = (
    "博士研究生", "硕士研究生", "博士", "硕士", "本科", "大专", "专科", "高职", "中专", "高中",
)


def _major_known(detail: CandidateDetail) -> str:
    """教育经历里到底有没有读到「专业名」。

    教育那段文本是「学校 + 年份 + 专业 + 学历」拼在一起的，所以要把这三样
    都剔掉再看剩下什么：只剩学历或只剩校名，都算「没读到专业」，那时才该
    退回全文；只要读到了专业名，就必须按专业名判。
    """
    text = detail.major or ""
    for word in _DEGREE_WORDS:
        text = text.replace(word, "")
    # 校名不是专业名：「清华大学」「南京信息工程大学滨江学院」整段剔掉。
    text = re.sub(r"[\u4e00-\u9fa5]{2,}(?:大学|学院)", "", text)
    text = re.sub(r"\d{4}\s*[-–—~至]\s*\d{4}|\d{4}", "", text)
    return re.sub(r"[\s·•|,，、/()（）]+", "", text)


#: 英文专业名 → 中文关键词。海外和港校的简历写的是英文，只认中文词会全是误拒。
_MAJOR_EN_ALIASES: tuple[tuple[str, str], ...] = (
    ("applied mathematics", "应用数学"),
    ("applied math", "应用数学"),
    ("mathematics", "数学"),
    ("mathematical", "数学"),
    ("data science", "数据科学"),
    ("statistics", "统计学"),
    ("statistical", "统计"),
    ("biostatistics", "生物统计"),
    ("operations research", "运筹学"),
    ("operational research", "运筹学"),
    ("operation research", "运筹学"),
    ("probability", "概率论"),
    ("actuarial", "精算"),
    ("financial engineering", "金融工程"),
    ("artificial intelligence", "人工智能"),
    ("intelligent science", "智能科学与技术"),
)


def _english_major_hits(majors: tuple[str, ...], text: str) -> tuple[str, ...]:
    folded = str(text or "").casefold()
    if not folded:
        return ()
    hits: list[str] = []
    for english, chinese in _MAJOR_EN_ALIASES:
        if english in folded and chinese in majors and chinese not in hits:
            hits.append(chinese)
    return tuple(hits)


def _has_major(majors: tuple[str, ...], detail: CandidateDetail, context: str) -> tuple[str, ...]:
    """专业命中：只认教育经历那一段，别的字段一律不看。

    以前是「教育经历没命中就退回全文」，结果一个集成电路工程的硕士，只要
    自我介绍里出现「数学」两个字，就会被判成专业符合。现在教育经历里没有
    专业，就按「专业未命中」处理。
    """
    text = detail.major
    hits = _hits(majors, text)
    if hits:
        return hits
    # 中文没命中再看英文写法：「operation research」就是运筹学。
    return _english_major_hits(majors, text)



def evaluate_target_filters(
    detail: CandidateDetail, config: DetailScreeningConfig
) -> DetailScreeningResult | None:
    """技能 / 专业 / 学历三栏硬门禁。

    栏内是「或」，栏与栏之间是「且」：三栏都命中才放行。
    任一栏没命中就直接判定不通过——这正是「只出现两处或一处就不打招呼」。
    某一栏留空表示不限制；三栏都空时返回 None，交回原有判定。
    """

    filters = config.target_filters

    # 自定义筛选项里的「985 / 211 / qs200」不是关键词，而是「把学校门禁打开」。
    # 这几个词按字面匹配几乎必错（简历里不会写 qs 三个字母），语义却是明确的。
    gate_tiers: set[str] = set()
    gate_sources: list[str] = []
    literal_groups: list[tuple[str, tuple[str, ...]]] = []
    for group in filters.extra:
        # 停用的组：关键词留着，但不参与本轮判定。
        if not group.enabled or not group.keywords:
            continue
        label_name = group.name or "自定义项"
        tiers, rest = split_gate_words(group.keywords)
        if tiers:
            gate_tiers |= tiers
            gate_sources.append(label_name)
        if rest:
            literal_groups.append((label_name, tuple(rest)))

    if not filters.active and not config.school_gate.enabled and not gate_tiers:
        return None

    context = detail.context_text()
    evidence: list[str] = []
    missing: list[str] = []

    if filters.skills and filters.skills_enabled:
        hits = _hits(filters.skills, context)
        if hits:
            evidence.append(f"技能命中：{'、'.join(hits)}")
        else:
            missing.append(f"技能未命中（要求：{'、'.join(filters.skills)}）")

    if filters.majors and filters.majors_enabled:
        # 专业只认教育经历那一段；只有整段读不到（只剩学历词）才退回全文。
        hits = _has_major(filters.majors, detail, context)
        if hits:
            evidence.append(f"专业命中：{'、'.join(hits)}")
        else:
            missing.append(f"专业未命中（要求：{'、'.join(filters.majors)}）")

    if filters.educations and filters.educations_enabled:
        education = detail.education.strip()
        hits = tuple(
            term for term in filters.educations if education and term in education
        )
        if hits:
            evidence.append(f"学历命中：{education}")
        else:
            missing.append(
                f"学历不符（要求：{'、'.join(filters.educations)}，读到：{education or '未读到'}）"
            )

    for label, words in literal_groups:
        hits = _hits(words, context)
        if hits:
            evidence.append(f"{label}命中：{'、'.join(hits)}")
        else:
            missing.append(f"{label}未命中（要求：{'、'.join(words)}）")

    school_evidence, school_missing = _school_gate(
        detail, config, gate_tiers, "、".join(gate_sources)
    )
    evidence.extend(school_evidence)
    missing.extend(school_missing)

    if missing:
        return DetailScreeningResult(
            decision="REJECT",
            score=0,
            confidence=85,
            evidence=tuple(evidence),
            missing=tuple(missing),
            reason="筛选条件未全部命中：" + "；".join(missing),
        )

    return DetailScreeningResult(
        decision="PASS",
        score=90,
        confidence=85,
        evidence=tuple(evidence),
        reason="所有筛选项均命中",
    )


def evaluate_detail_locally(
    detail: CandidateDetail,
    config: DetailScreeningConfig,
) -> DetailScreeningResult:
    """Evaluate only explicit configured signals, with a conservative REVIEW fallback."""

    # 先过三栏硬门禁：技能 / 专业 / 学历缺一项就不放行。
    gate = evaluate_target_filters(detail, config)
    if gate is not None:
        return gate

    context = detail.context_text()
    if not context.strip():
        return DetailScreeningResult(
            decision="REVIEW",
            confidence=0,
            missing=("详情页没有读到岗位相关内容",),
            reason="没有足够的详情证据，交给人工复核",
        )

    required_hits = tuple(
        term for term in config.required_signals if _term_hit(term, detail, context)
    )
    missing = tuple(
        term for term in config.required_signals if term not in required_hits
    )
    preferred_hits = tuple(
        term for term in config.preferred_signals if _term_hit(term, detail, context)
    )

    fit_evidence: list[str] = []
    fit_missing: list[str] = []
    checks = config.fit_checks
    position_hits = _matching_terms(context, checks.position_keywords)
    if checks.position_keywords:
        if position_hits:
            fit_evidence.append(f"期望岗位命中：{'、'.join(position_hits)}")
        else:
            fit_missing.append("未确认期望岗位与当前项目匹配")

    engagement_hits = _matching_terms(context, checks.engagement_keywords)
    if checks.engagement_keywords:
        if engagement_hits:
            fit_evidence.append(f"合作方式命中：{'、'.join(engagement_hits)}")
        else:
            fit_missing.append("未确认兼职或项目合作意向")

    availability_hits = _matching_terms(context, checks.availability_keywords)
    if checks.availability_keywords:
        if availability_hits:
            fit_evidence.append(f"到岗信息命中：{'、'.join(availability_hits)}")
        else:
            fit_missing.append("未确认到岗时间或可投入时间")

    location_hits = _matching_terms(context, checks.location_keywords)
    if checks.location_keywords:
        if location_hits:
            fit_evidence.append(f"地点信息命中：{'、'.join(location_hits)}")
        else:
            fit_missing.append("未确认工作地点或远程安排")

    if checks.salary_max_k is not None:
        salary = _salary_range_k(context)
        if salary is None:
            fit_missing.append("未读到可比较的薪资期望")
        elif salary[0] > checks.salary_max_k:
            fit_missing.append(
                f"薪资期望约 {salary[0]:g}-{salary[1]:g}K，可能高于预算 {checks.salary_max_k:g}K"
            )
        else:
            fit_evidence.append(f"薪资期望约 {salary[0]:g}-{salary[1]:g}K")

    evidence = required_hits + preferred_hits + tuple(fit_evidence)
    missing_all = missing + tuple(fit_missing)

    # Explicit negative evidence is still conservative: surface it for review
    # instead of silently rejecting a person.
    negative_terms = tuple(
        term
        for term in ("国企在职", "军工在职", "事业单位在职")
        if _contains(context, term)
    )
    if negative_terms:
        return DetailScreeningResult(
            decision="REVIEW",
            score=0,
            confidence=85,
            evidence=negative_terms,
            reason="详情中出现需要人工确认的在职限制",
        )

    if not config.required_signals:
        return DetailScreeningResult(
            decision="REVIEW",
            confidence=0,
            evidence=evidence,
            missing=("未配置必需岗位信号",) + tuple(fit_missing),
            reason="没有配置可执行的详情硬条件，交给人工复核",
        )

    if missing_all:
        return DetailScreeningResult(
            decision="REVIEW",
            score=min(99, 50 + len(required_hits) * 10 + len(preferred_hits) * 5),
            confidence=60,
            evidence=evidence,
            missing=missing_all,
            reason="部分必需信号未在详情中明确出现，交给人工复核",
        )

    score = min(100, 75 + len(preferred_hits) * 5)
    return DetailScreeningResult(
        decision="PASS",
        score=score,
        confidence=75,
        evidence=evidence,
        reason="已命中全部配置的必需信号，建议进入人工确认",
    )

