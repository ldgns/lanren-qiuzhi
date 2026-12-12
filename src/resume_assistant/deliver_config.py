"""求职端投递配置：控制台与抓取脚本共用同一份文件。

以前控制台上有些输入框只活在前端，脚本读不到，填了等于没填。
这份配置落在 ``config/job_seeker.json``：页面保存、脚本读取，两边看的是同一个文件，
不存在「界面上改了、跑起来还是老参数」这种情况。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

CONFIG_NAME = "job_seeker.json"

#: 新安装没有用户画像；方向和技能只能来自本人的分析或确认输入。
DEFAULT_KEYWORDS: list[str] = []
#: 方向概括求职主线，供用户确认；实际检索优先使用独立的 search_terms。
DEFAULT_DIRECTIONS: list[str] = []
#: 当前简历对应的岗位搜索词，AI 生成、用户确认，执行端按顺序使用。
#: 兼容旧版配置和单次搜索命令；网页找岗轮次优先用已确认 search_terms。
DEFAULT_COMBINED_QUERY = ""

# 和 BOSS 页面 URL 上的参数码一致，改前端下拉时要同步这里。
#: 平台的标识。四家都已接入求职端投递链路。
#: 脚本遇到未接入的平台会直接停下，不会拿 BOSS 的流程去跑别的站。
#: 「打开应聘页」是按这里的标识跳站的，所以四个入口都登记上。
VALID_PLATFORMS = {"boss", "zhilian", "liepin", "qiancheng"}
PLATFORM_LABELS = {
    "boss": "BOSS直聘",
    "zhilian": "智联招聘",
    "liepin": "猎聘",
    "qiancheng": "前程无忧",
}
#: 已经有实现、脚本能真跑的平台。
IMPLEMENTED_PLATFORMS = {"boss", "zhilian", "liepin", "qiancheng"}
AUTO_SEND_LEVELS = ("PERFECT", "COMPREHENSIVE")

VALID_SALARY = {"401", "402", "403", "404", "405", "406", "407"}
VALID_DEGREE = {"0", "202", "203", "204", "205"}

#: BOSS 搜索页的薪资档位只有这几档，不能传任意区间。
#: 区间用半开 [下限, 上限)：20-50K 覆盖 20（含）到 50（不含）。
#: 上限为 None 表示「以上」，没有天花板。
SALARY_BANDS: dict[str, tuple[int, int | None]] = {
    "402": (0, 3),
    "403": (3, 5),
    "404": (5, 10),
    "405": (10, 20),
    "406": (20, 50),
    "407": (50, None),
}

MAX_KEYWORDS = 30
MAX_DIRECTIONS = 5
MAX_SEARCH_TERMS = 5
#: 经历与技能关键词用于对照 JD，保持简短便于编辑和展示。
MAX_KEYWORD_LEN = 20
MAX_WORK_SCHEDULE_PREFERENCE_LEN = 120
#: 方向是给人看的名字，常写成「AI应用（AI产品运营/智能客服）」这种带解释的形式，
#: 20 字会把括号切一半。放宽到 40，仍然限量但不至于伤到正常写法。
MAX_DIRECTION_LEN = 40
MAX_SEARCH_TERM_LEN = 30

DEFAULTS: dict[str, Any] = {
    #: 招聘平台，可多选。顺序有意义：第一个是「投递平台」，其余只用来开页面。
    #: 老配置只有 platform 一个字符串，normalize 会补成 [platform]。
    "platforms": ["boss"],
    #: 兼容字段：永远等于 platforms[0]。投递脚本读 platforms，不再读它。
    "platform": "boss",
    #: 城市**不预设**。空着就是不猜：前端和 /api/deliver/start 都会拦着提示先填。
    "city": "",
    "city_code": "",
    #: 「不限」。默认**不预设薪资**——配置一丢（换电脑、首次启动、文件写坏），
    #: 页面上就会凭空冒出一个不是你填的数字，
    #: 还容易被当成「自己又变回去了」。空着就是真的不限。
    "salary": "401",
    #: 期望薪资区间，单位 K，手动填。为空表示不限。
    #: 搜索时按它挑 BOSS 的档位（可以有交集就都选），抓到岗位后再按它精筛。
    "salary_min_k": None,
    "salary_max_k": None,
    #: 浮动：期望区间上下各放宽多少 K。0 就是不放宽。
    "salary_tolerance": 0,
    "degree": "203",
    #: 唯一的每次目标：按所选档位累计，所有搜索方向共用。
    "batch_limit": 5,
    #: None 仅用于识别尚未迁移的旧配置；[] 明确表示暂不自动发送。
    #: 新前端保存所选档位，旧前端仍由启动请求的 send 开关决定。
    "auto_send_levels": None,
    "combined_query": DEFAULT_COMBINED_QUERY,
    "directions": list(DEFAULT_DIRECTIONS),
    "search_terms": [],
    "keywords": list(DEFAULT_KEYWORDS),
    #: 其余求职要求。沿用旧键，已保存的作息偏好会在新字段中显示。
    "work_schedule_preference": "",
}


def config_path(root: Path) -> Path:
    return root / "config" / CONFIG_NAME


def normalize_auto_send_levels(value: Any) -> list[str] | None:
    """发送档位只允许完美符合和综合符合；空列表绝不回退成默认发送。"""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("发送类型必须是档位数组，暂不自动发送请传空数组。")
    if any(not isinstance(item, str) or item not in AUTO_SEND_LEVELS for item in value):
        raise ValueError("发送类型只支持完美符合和综合符合，暂不自动发送请传空数组。")
    return [level for level in AUTO_SEND_LEVELS if level in value]


def send_levels_for_run(
    config: dict[str, Any], send: bool = False, *, selected: list[str] | None = None,
) -> list[str]:
    """显式新选项优先；旧开关关闭仍关闭，未迁移的旧开启请求只发完美档。"""
    if selected is not None:
        return normalize_auto_send_levels(selected)
    if not send:
        return []
    saved = normalize_auto_send_levels(config.get("auto_send_levels"))
    return ["PERFECT"] if saved is None else saved


#: 与 BOSS 搜索页的 salary 参数一一对应，用来把码翻译回人能读的档位。
SALARY_LABELS = {
    "401": "不限",
    "402": "3K以下",
    "403": "3-5K",
    "404": "5-10K",
    "405": "10-20K",
    "406": "20-50K",
    "407": "50K以上",
}


def salary_range(config: dict[str, Any]) -> tuple[int, int | None] | None:
    """期望薪资区间 ``(下限, 上限)``，单位 K；不限时返回 None。

    优先用手填的 ``salary_min_k`` / ``salary_max_k``；老配置没有这两个字段时，
    退回档位 + 浮动那套算法。上限为 None 表示「X K 以上」。
    """
    low = config.get("salary_min_k")
    high = config.get("salary_max_k")
    if low is not None or high is not None:
        return (
            max(0, int(low)) if low is not None else 0,
            int(high) if high is not None else None,
        )

    label = SALARY_LABELS.get(str(config.get("salary") or ""), "")
    if not label or label == "不限":
        return None

    try:
        tolerance = int(config.get("salary_tolerance") or 0)
    except (TypeError, ValueError):
        tolerance = 0

    matched = re.match(r"(\d+)-(\d+)K", label)
    if matched:
        low = int(matched.group(1))
        high = int(matched.group(2))
        return max(0, low - tolerance), high + tolerance

    open_ended = re.match(r"(\d+)K以上", label)
    if open_ended:
        return max(0, int(open_ended.group(1)) - tolerance), None

    return None


def band_label(band: tuple[int, int | None] | None) -> str:
    """把区间写成人话，日志和页面都用这一份。"""
    if band is None:
        return "不限"
    low, high = band
    return f"{low}K 以上" if high is None else f"{low}-{high}K"


def salary_label(config: dict[str, Any]) -> str:
    """期望区间的人话版本。"""
    return band_label(salary_range(config))


def acceptable_range(config: dict[str, Any]) -> tuple[int, int | None] | None:
    """随判岗任务保留含浮动的区间；搜索只用其中的下限。不限时返回 None。"""
    band = salary_range(config)
    if band is None:
        return None

    try:
        tolerance = int(config.get("salary_tolerance") or 0)
    except (TypeError, ValueError):
        tolerance = 0
    tolerance = max(0, min(tolerance, 50))
    if tolerance == 0:
        return band

    low, high = band
    return max(0, low - tolerance), (high + tolerance if high is not None else None)


def salary_codes(config: dict[str, Any]) -> list[str]:
    """取所有可能达到本轮底线的 BOSS 档位，包括与底线相接的档位。"""
    band = acceptable_range(config)
    if band is None or band[0] == 0:
        return []
    return [code for code, (_, high) in SALARY_BANDS.items() if high is None or high >= band[0]]


def platform_list(config: dict[str, Any]) -> list[str]:
    """读取当前单选平台；兼容旧版 platforms 数组并保持用户保存的顺序。"""
    items = config.get("platforms")
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, (list, tuple)) or not items:
        items = [config.get("platform")]
    picked: list[str] = []
    for item in items:
        key = str(item or "").strip().lower()
        if key in VALID_PLATFORMS and key not in picked:
            picked.append(key)
    return picked or [DEFAULTS["platform"]]


def run_platform(config: dict[str, Any]) -> str | None:
    """返回本轮选中的已接入平台；旧版多选配置按保存顺序兼容。"""
    for key in platform_list(config):
        if key in IMPLEMENTED_PLATFORMS:
            return key
    return None


def monthly_salary_band(text: str) -> tuple[float, float] | None:
    """支持平台上的区间和年薪写法：``8-9千`` / ``5千-1万`` / ``8-12万/年``。

    统一折成月薪 K；``/年`` 的先折算成年薪再除以 12。区间两端允许各自带单位。
    """
    raw = str(text or "").strip()
    if not raw or re.search(r"面议|时薪|日薪|/\s*(?:小时|时|天|日)|每\s*(?:小时|天|日)", raw):
        return None

    raw = re.sub(r"(?<=\d)[,，](?=\d{3}(?:\D|$))", "", raw)
    annual = bool(re.search(r"/\s*年|年薪|每年", raw))
    raw = re.sub(r"·\s*\d+薪", "", raw).strip()
    unit_pattern = r"万(?:元)?|千(?:元)?|元|[kK]"
    ranged = re.search(
        rf"(?P<low>\d+(?:\.\d+)?)\s*(?P<low_unit>{unit_pattern})?\s*[-~—–至]\s*"
        rf"(?P<high>\d+(?:\.\d+)?)\s*(?P<high_unit>{unit_pattern})?",
        raw,
    )

    def to_monthly_k(value: str, unit: str) -> float:
        amount = float(value)
        if unit in {"万", "万元"}:
            amount *= 10
        elif unit == "元":
            amount /= 1000
        elif unit in {"千", "千元", "k", "K"}:
            pass
        elif amount >= 1000:
            amount /= 1000
        return amount / 12 if annual else amount

    if ranged:
        low_value = ranged.group("low")
        high_value = ranged.group("high")
        low_unit = ranged.group("low_unit") or ""
        high_unit = ranged.group("high_unit") or ""
        # 像「8-12万」的两端共用单位；「5000-1万」中 5000 通常是元，不能继承「万」。
        if not low_unit and float(low_value) < 1000:
            low_unit = high_unit
        if not high_unit and float(high_value) < 1000:
            high_unit = low_unit
        low = to_monthly_k(low_value, low_unit)
        high = to_monthly_k(high_value, high_unit)
        return (low, high) if low <= high else (high, low)

    single = re.search(rf"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{unit_pattern})\s*(?P<bound>以上|起|\+|以下|以内|(?=/月|/年)|$)", raw)
    if single:
        # 上限、下限以及底薪和提成混写不能被当成确定月薪。
        if len(re.findall(rf"\d+(?:\.\d+)?\s*(?:{unit_pattern})", raw)) > 1:
            return None
        prefix = raw[:single.start()].rstrip()
        low = to_monthly_k(single.group("value"), single.group("unit"))
        bound = single.group("bound")
        if bound in ("以上", "起", "+") or re.search(r"(?:最低|至少|不低于)\s*$", prefix):
            return low, float("inf")
        if bound in ("以下", "以内") or re.search(r"(?:最高(?:可达)?|至多|上限|不超过|可达)\s*$", prefix):
            return 0, low
        return low, low
    return None


def below_salary_floor(text: str, acceptable: tuple[int, int | None] | None) -> bool:
    """只有岗位明示的最高月薪仍低于用户底线时才跳过。"""
    if not acceptable:
        return False
    if re.search(r"(?:底薪|基本工资).*?(?:提成|佣金|绩效)|(?:[+＋]|另加)\s*(?:绩效|提成|佣金|奖金)|上不封顶", str(text or "")):
        return False  # 只知道收入的一部分，留给 JD 核实。
    band = monthly_salary_band(text)
    return band is not None and band[1] < acceptable[0]


_JOB_SALARY = re.compile(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*K")


def salary_matches(text: str, band: tuple[int, int | None] | None) -> bool:
    """岗位写出的薪资和这个区间有没有交集。

    传进来的应当是 ``acceptable_range``（含浮动）：浮动就是把这类岗位放进来看看。
    解析不出来的（面议、薪资反爬没解出来）一律放行——宁可交给 AI 判断，
    也不要因为读不到数字就把岗位丢掉。
    """
    if band is None:
        return True
    matched = _JOB_SALARY.search(str(text or ""))
    if not matched:
        return True
    low, high = band
    job_low = float(matched.group(1))
    job_high = float(matched.group(2))
    if high is not None and job_low >= high:
        return False
    if job_high <= low:
        return False
    return True


#: 成对出现的括号。截断时如果只剩左半边，就把整段括号丢掉。
_BRACKETS = (("（", "）"), ("(", ")"), ("【", "】"), ("《", "》"), ("[", "]"))


def _clip(text: str, limit: int) -> str:
    """按字数截断，但不会留下半个括号。

    方向名常见写法是「AI应用（AI产品运营/智能客服）」，从中间切开会变成
    「AI应用（AI产品运营/智能客」——括号没闭合，看着像乱码。这里宁可把
    括号那一段整体丢掉，也不留残句。
    """
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for opener, closer in _BRACKETS:
        if cut.count(opener) > cut.count(closer):
            head = cut[: cut.rfind(opener)]
            if head.strip():
                cut = head
    return cut.rstrip(" ·-/、，,;；:：")


def _to_int(value: Any, ceiling: int = 999) -> int | None:
    """把页面传来的数字收敛成整数；空值和垃圾值都当成「没填」。"""
    if value is None or value == "":
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return max(0, min(number, ceiling))


def _clean_keywords(value: Any, max_len: int = MAX_KEYWORD_LEN) -> list[str]:
    """去空白、去重（大小写不敏感）、限长限量。

    ``max_len`` 分开传：经历技能关键词 20 字，岗位搜索方向 40 字。
    """
    out: list[str] = []
    seen: set[str] = set()
    for item in value or []:
        if not isinstance(item, str):
            continue
        word = _clip(item.strip(), max_len)
        if not word:
            continue
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(word)
        if len(out) >= MAX_KEYWORDS:
            break
    return out


def normalize(raw: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """把任意输入收敛成合法配置；没收到的字段沿用 base。"""
    seed = base if base is not None else DEFAULTS
    merged: dict[str, Any] = dict(seed)
    if isinstance(raw, dict):
        for key in DEFAULTS:
            if key in raw:
                merged[key] = raw[key]
        # 旧界面拆成两个输入时，磁盘上的“每次上限”才是用户要合并的目标。
        # 新界面只提交 batch_limit；后续显式修改不能被旧值再次覆盖。
        legacy = raw.get("per_run_send_limit")
        if legacy is None and "batch_limit" not in raw:
            legacy = raw.get("daily_apply_limit")
        if legacy is not None and (base is None or "batch_limit" not in raw):
            try:
                legacy_target = int(legacy)
            except (TypeError, ValueError):
                legacy_target = 0
            if legacy_target > 0:
                merged["batch_limit"] = legacy_target

    # 老调用方只传 platform 时以它为准，否则 base 里的 platforms 会把它压掉。
    if isinstance(raw, dict) and "platforms" not in raw and "platform" in raw:
        merged["platforms"] = [raw["platform"]]

    #: 多选。老配置只有 platform，用 [platform] 补；列表里认不出的值直接丢掉。
    raw_platforms = merged.get("platforms")
    if isinstance(raw_platforms, str):
        raw_platforms = [raw_platforms]
    if not isinstance(raw_platforms, (list, tuple)):
        raw_platforms = [merged.get("platform")]
    platforms: list[str] = []
    for item in raw_platforms:
        key = str(item or "").strip().lower()
        if key in VALID_PLATFORMS and key not in platforms:
            platforms.append(key)
    if not platforms:
        platforms = [DEFAULTS["platform"]]
    #: platform 是给老代码/老配置看的兼容字段，永远等于第一个。
    platform = platforms[0]

    city = str(merged.get("city") or "").strip()[:20]
    city_code = str(merged.get("city_code") or "").strip()[:20]
    city_changed = isinstance(raw, dict) and "city" in raw and city != str(seed.get("city") or "")
    supplied_code = isinstance(raw, dict) and "city_code" in raw
    if not city or (city_changed and not supplied_code):
        # 没填城市、或换了城市却没给新码：旧码必须丢掉，
        # 否则脚本会拿着上一个城市的码去搜新城市。
        city_code = ""

    salary = str(merged.get("salary") or "").strip()
    if salary not in VALID_SALARY:
        salary = DEFAULTS["salary"]

    # 旧字段：只对档位生效的上下浮动。手填区间优先，这里保留是为了兼容老配置。
    try:
        tolerance = int(merged.get("salary_tolerance") or 0)
    except (TypeError, ValueError):
        tolerance = 0
    tolerance = max(0, min(tolerance, 50))

    # 手填的薪资区间。老配置里只有档位码，从「档位 + 浮动」推一个出来，页面才显示得出数字；
    # 用户主动清空两个输入（raw 里带了这两个键但值为空）就是「不限」，不往回推。
    supplied_range = isinstance(raw, dict) and (
        "salary_min_k" in raw or "salary_max_k" in raw
    )
    # 这次没传区间，但已保存的配置里本来就有：说明用户用的是区间模式，沿用。
    # 不这么判的话，只改浮动的那次保存会被当成老配置，把浮动并进区间又清零。
    inherited_range = (
        not supplied_range
        and base is not None
        and (base.get("salary_min_k") is not None or base.get("salary_max_k") is not None)
    )
    min_k = _to_int(merged.get("salary_min_k"))
    max_k = _to_int(merged.get("salary_max_k"))
    if min_k is not None and max_k is not None and min_k > max_k:
        min_k, max_k = max_k, min_k
    if not supplied_range and not inherited_range:
        band = SALARY_BANDS.get(salary)
        if band:
            band_low, band_high = band
            min_k = max(0, band_low - tolerance)
            max_k = band_high + tolerance if band_high is not None else None
            # 浮动已经并进区间了，再把 tolerance 留着会被 acceptable_range
            # 二次放宽（等于浮动翻倍）。老配置只在这里迁移一次，之后就带 min/max。
            tolerance = 0
        else:
            # 401「不限」没有对应档位；没有手填范围时保持薪资为空。
            min_k = None
            max_k = None
    elif supplied_range and min_k is None and max_k is None:
        # 两个框都清空 = 不限。档位码也归到「不限」，否则 salary_range 会
        # 退回旧档位，把「不限」又变成某个具体区间。
        salary = "401"

    degree = str(merged.get("degree") or "").strip()
    if degree not in VALID_DEGREE:
        degree = DEFAULTS["degree"]

    try:
        limit = int(merged.get("batch_limit") or DEFAULTS["batch_limit"])
    except (TypeError, ValueError):
        limit = int(DEFAULTS["batch_limit"])
    limit = max(1, min(limit, 50))

    combined_query = str(merged.get("combined_query") or "").strip()[:40]

    work_schedule_preference = merged.get("work_schedule_preference")
    if isinstance(work_schedule_preference, str):
        work_schedule_preference = work_schedule_preference.strip()[:MAX_WORK_SCHEDULE_PREFERENCE_LEN]
    else:
        work_schedule_preference = ""

    return {
        "platform": platform,
        "platforms": platforms,
        "city": city,
        "city_code": city_code,
        "salary": salary,
        "salary_min_k": min_k,
        "salary_max_k": max_k,
        "salary_tolerance": tolerance,
        "degree": degree,
        "batch_limit": limit,
        "auto_send_levels": normalize_auto_send_levels(merged.get("auto_send_levels")),
        # 兼容读取旧词表；新保存与执行由 validate_search_scope 校验 5 项上限。
        "combined_query": combined_query,
        "directions": _clean_keywords(merged.get("directions"), MAX_DIRECTION_LEN)[:6],
        "search_terms": _clean_keywords(merged.get("search_terms"), MAX_SEARCH_TERM_LEN),
        "keywords": _clean_keywords(merged.get("keywords")),
        "work_schedule_preference": work_schedule_preference,
    }


def load(root: Path) -> dict[str, Any]:
    """读配置；文件缺失或写坏了都退回默认值，不让页面因此打不开。"""
    path = config_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return normalize({})
    if isinstance(raw, dict):
        try:
            normalize_auto_send_levels(raw.get("auto_send_levels"))
        except ValueError:
            # 旧文件若被手改成非法发送档位，保留其他配置并关闭自动发送，
            # 不能回退到 None 后被旧 send=true 意外解释为完美档开启。
            raw = {**raw, "auto_send_levels": []}
    return normalize(raw)


def validate_search_scope(config: dict[str, Any]) -> None:
    """新保存及执行时检查数量；读旧配置时保留原词表，避免静默截断续搜范围。"""
    directions = _clean_keywords(config.get("directions"), MAX_DIRECTION_LEN)
    terms = _clean_keywords(config.get("search_terms") or directions, MAX_SEARCH_TERM_LEN)
    if len(directions) > MAX_DIRECTIONS or len(terms) > MAX_SEARCH_TERMS:
        raise ValueError(f"最多保留 {MAX_DIRECTIONS} 个方向和 {MAX_SEARCH_TERMS} 个搜索词，"
                         "请合并同义词或删去已有词后保存。")


def save(root: Path, patch: dict[str, Any]) -> dict[str, Any]:
    """合并保存并返回最终配置。只传部分字段时，其余沿用已存的值。"""
    current = load(root)
    config = normalize(patch, base=current)
    validate_search_scope(config)
    path = config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再替换：中途断电不会留下半截 JSON。
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return config
