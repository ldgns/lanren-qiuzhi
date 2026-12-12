"""校名匹配：把简历里的学校名对到 985 / 211 / QS 前 100 / QS 前 200。

简历里的学校名写法很杂（全称、简称、带校区、带学院），所以匹配分三步：

1. 归一化：去空白、全角转半角；
2. 先认 985/211 全称，再认简称，最后认 QS 名单（中文名 + 英文名）；
3. 认出母体校名后，看剩下的字：

   - 剩下「城市学院」「锦江学院」这种 → 独立学院，不算 985/211；
   - 剩下「医学院」「管理学院」这种 → 是本校的院系，照算。

第 3 步是为了同时避免两种错：把「浙江大学城市学院」当成浙大，以及把
「北京大学光华管理学院」当成非北大。

判定返回的是**档位集合**而不是单个标签：清华既是 985 也是 QS 前 100，
只要求「QS 前 200」时不该因为「它先被认成 985」而被拒。
"""

from __future__ import annotations

import re

from .school_data import (
    CSC_211,
    CSC_985,
    ELITE_ALIASES,
    QS_TOP100_CN,
    QS_TOP100_EN,
    QS_TOP200_CN,
    QS_TOP200_EN,
)

#: 这些词出现在剩余部分里，说明是本校的院系，不是独立学院。
_FACULTY_HINTS = (
    "医",
    "法",
    "商",
    "管理",
    "软件",
    "信息",
    "工程",
    "理学",
    "人文",
    "外语",
    "经济",
    "金融",
    "药",
    "口腔",
    "公共",
    "新闻",
    "计算机",
    "数学",
    "物理",
    "化学",
    "生命",
    "教育",
    "马克思",
    "研究生",
)

_FULLWIDTH = str.maketrans("（）【】　", "()[] ")


def normalize(text: str) -> str:
    """去掉空白、统一括号，便于子串匹配。"""
    value = str(text or "").translate(_FULLWIDTH)
    value = re.sub(r"\s+", "", value)
    return value


#: 常见简称 → 985。简称和全称在字面上对不上（「浙大」vs「浙江大学」），
#: 只能显式列出来，否则 985 会被按 211 记录，只选 985 的规则就会漏判。
ALIAS_985 = {
    "清华": "清华大学",
    "浙大": "浙江大学",
    "复旦": "复旦大学",
    "南开": "南开大学",
    "同济": "同济大学",
    "上交": "上海交通大学",
    "上海交大": "上海交通大学",
    "西交": "西安交通大学",
    "哈工大": "哈尔滨工业大学",
    "中科大": "中国科学技术大学",
    "中国科大": "中国科学技术大学",
    "北航": "北京航空航天大学",
    "北理工": "北京理工大学",
    "北师大": "北京师范大学",
    "人大": "中国人民大学",
    "大工": "大连理工大学",
    "华科": "华中科技大学",
    "华中大": "华中科技大学",
    "西工大": "西北工业大学",
    "川大": "四川大学",
    "武大": "武汉大学",
    "厦大": "厦门大学",
    "吉大": "吉林大学",
    "兰大": "兰州大学",
    "电子科大": "电子科技大学",
    "成电": "电子科技大学",
    "国防科大": "国防科学技术大学",
}


def _alias_tier(alias: str) -> str:
    """简称按显式表判 985；表里没有的按 211 算（985 本身就是 211）。"""
    if alias in ALIAS_985:
        return "985"
    return "985" if any(alias in name for name in CSC_985) else "211"


_ELITE_TABLE: list[tuple[str, str]] = sorted(
    [(normalize(name), "985") for name in CSC_985]
    + [(normalize(name), "211") for name in CSC_211]
    + [(normalize(name), _alias_tier(name)) for name in ELITE_ALIASES],
    key=lambda item: len(item[0]),
    reverse=True,
)

_QS100_TABLE = sorted(
    ((normalize(name), name) for name in QS_TOP100_CN),
    key=lambda item: len(item[0]),
    reverse=True,
)
_QS100_EN = tuple(name.casefold() for name in QS_TOP100_EN)
_QS200_TABLE = sorted(
    ((normalize(name), name) for name in QS_TOP200_CN),
    key=lambda item: len(item[0]),
    reverse=True,
)
_QS200_EN = tuple(name.casefold() for name in QS_TOP200_EN)


def _is_independent(remaining: str) -> bool:
    """母体校名之外还剩「XX学院」且没有院系特征词 → 独立学院。"""
    if "分校" in remaining:
        return True
    if not remaining.endswith("学院"):
        return False
    if len(remaining) > 8:
        return False
    return not any(hint in remaining for hint in _FACULTY_HINTS)


def _match_elite(clean: str) -> str | None:
    for candidate, tier in _ELITE_TABLE:
        if candidate and candidate in clean:
            if _is_independent(clean.replace(candidate, "")):
                return None
            return tier
    return None


def _match_qs(clean: str, raw: str) -> str | None:
    """返回 ``"QS100"`` / ``"QS200"``；QS 前 200 的名单包含前 100。"""
    for candidate, _origin in _QS100_TABLE:
        if candidate and candidate in clean:
            if _is_independent(clean.replace(candidate, "")):
                return None
            return "QS100"

    folded = " ".join(raw.casefold().split())
    for english in _QS100_EN:
        if english and english in folded:
            return "QS100"

    for candidate, _origin in _QS200_TABLE:
        if candidate and candidate in clean:
            if _is_independent(clean.replace(candidate, "")):
                return None
            return "QS200"

    for english in _QS200_EN:
        if english and english in folded:
            return "QS200"

    return None


def match_school_tiers(name: str) -> frozenset[str]:
    """这所学校满足的所有档位，例如清华 → ``{"985", "211", "QS100", "QS200"}``。

    认不出（或判定为独立学院）时返回空集合。
    """
    raw = str(name or "")
    clean = normalize(raw)
    if not clean:
        return frozenset()

    tiers: set[str] = set()
    elite = _match_elite(clean)
    if elite == "985":
        # 985 一定是 211，两档都给，别让「只要 211」的规则漏掉 985。
        tiers.update({"985", "211"})
    elif elite == "211":
        tiers.add("211")

    qs = _match_qs(clean, raw)
    if qs == "QS100":
        tiers.update({"QS100", "QS200"})
    elif qs == "QS200":
        tiers.add("QS200")

    return frozenset(tiers)


def match_school(name: str) -> str | None:
    """返回最高档位标签 ``985`` / ``211`` / ``QS100`` / ``QS200``，认不出返回 ``None``。

    只用于展示与旧逻辑；判定请用 :func:`match_school_tiers`。
    """
    tiers = match_school_tiers(name)
    for tier in ("985", "211", "QS100", "QS200"):
        if tier in tiers:
            return tier
    return None


#: 给界面/日志用的中文名。
TIER_LABELS = {
    "985": "985",
    "211": "211",
    "QS100": "QS前100",
    "QS200": "QS前200",
}

#: 配置里允许写的别名，统一成内部键。
TIER_ALIASES = {
    "985": "985",
    "211": "211",
    "qs": "QS200",
    "qs100": "QS100",
    "qs前100": "QS100",
    "qs top100": "QS100",
    "qs_top100": "QS100",
    "qs200": "QS200",
    "qs前200": "QS200",
    "qs top200": "QS200",
    "qs_top200": "QS200",
}

#: 自定义筛选项里写这些词，等于「把学校门禁打开」，不按字面匹配。
#: 值是它打开的档位；``None`` 表示用 :data:`DEFAULT_QS_TIER`。
GATE_WORDS: dict[str, tuple[str, ...] | None] = {
    "985": ("985",),
    "985院校": ("985",),
    "985高校": ("985",),
    "211": ("211",),
    "211院校": ("211",),
    "211高校": ("211",),
    "qs": None,
    "qs前100": ("QS100",),
    "qs100": ("QS100",),
    "qstop100": ("QS100",),
    "qs前200": ("QS200",),
    "qs200": ("QS200",),
    "qstop200": ("QS200",),
}

#: 只写「qs」时用哪一档（和配置里的默认口径保持一致）。
DEFAULT_QS_TIER = "QS200"


def split_gate_words(keywords: tuple[str, ...] | list[str]) -> tuple[set[str], list[str]]:
    """把自定义筛选项拆成「学校门槛词」和「普通关键词」。

    返回 ``(档位集合, 剩下的关键词)``。例如 ``["985", "北京"]`` →
    ``({"985"}, ["北京"])``，也就是「学校是 985」且「简历里有北京」。
    """
    tiers: set[str] = set()
    rest: list[str] = []
    for word in keywords:
        key = normalize(str(word)).casefold()
        if key in GATE_WORDS:
            opened = GATE_WORDS[key]
            tiers.update(opened or (DEFAULT_QS_TIER,))
        else:
            rest.append(str(word))
    return tiers, rest


def normalize_tier(value: str) -> str:
    key = str(value or "").strip()
    return TIER_ALIASES.get(key.lower(), TIER_ALIASES.get(key, ""))
