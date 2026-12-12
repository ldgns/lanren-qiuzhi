"""智联招聘的页面层：拼搜索链接、读列表、点开岗位、投递。

和 BOSS 最大的区别：智联把**完整 JD** 放在页面初始数据里
（``window.__INITIAL_STATE__.positionList[i].jobDetailData.position.desc.description``），
所以前 20 条不用逐个点开就能判；点卡片只是为了让右侧面板显示出来，
真正投递时才需要。

投递是「立即投递 → 选简历弹窗 → 投递简历」三步，没有 BOSS 那种
「立即沟通」的招呼语，点了就是直接交简历，不可撤回。
"""

from __future__ import annotations

import re
import time
import urllib.parse
from typing import Any

import job_seeker as seeker

SEARCH_URL = "https://www.zhaopin.com/jobs/"

#: 城市 -> 智联的 jl 码。已逐个打开验证过页面城市名。
#: 表里没有的城市不猜，直接报错让人补——搜错城市比搜不到更糟。
CITY_CODES = {
    "全国": "0",
    "北京": "530",
    "上海": "538",
    "广州": "763",
    "深圳": "765",
    "成都": "801",
    "杭州": "653",
    "重庆": "551",
    "武汉": "736",
    "西安": "854",
}

#: 配置里的学历码（BOSS 口径）-> 智联 el 码。
#: 智联的码不是顺序的：博士 1、硕士 3、本科 4、大专 5、高中 7、
#: 初中及以下 9、MBA 10、中专 12。
DEGREE_CODES = {
    "202": "5",   # 大专
    "203": "4",   # 本科
    "204": "3",   # 硕士
    "205": "1",   # 博士
}

#: 搜索页最多翻几页。智联的深页不稳定（第 4、5 页会退回第 1 页的内容），
#: 翻太多既没用又像机器，先按 5 页封顶。
MAX_PAGES = 5

#: 读列表：一次性把 20 条连同完整 JD 取回来。
LIST_JS = r"""
(() => {
  const s = window.__INITIAL_STATE__;
  if (!s || !Array.isArray(s.positionList)) {
    return {ok: false, error: "页面没有岗位数据，可能还没加载完"};
  }
  const text = (v) => (typeof v === "string" ? v : "");
  const jobs = s.positionList.map((j, i) => {
    const detail = j.jobDetailData || {};
    const position = detail.position || {};
    const desc = position.desc || {};
    const staff = j.staffCard || {};
    return {
      index: i,
      job_id: text(j.number) || String(j.jobId || ""),
      title: text(j.name),
      company: text(j.companyName),
      salary: text(j.salary60),
      city: text(j.workCity),
      district: text(j.cityDistrict),
      education: text(j.education),
      experience: text(j.workingExp),
      work_type: text(j.workType),
      industry: text(j.industryName),
      company_size: text(j.companySize),
      publish_time: text(j.publishTime) || text(j.firstPublishTime),
      applied: j.hasAppliedPosition === true || j.hasAppliedPosition === "true",
      jd_text: text(desc.description),
      job_url: text(j.positionURL) || text(j.positionUrl),
      hr_name: text(staff.name)
    };
  });
  return {
    ok: true,
    jobs,
    selected: text(s.selectedJobId),
    page: Number(s.pageIndex) || 1,
    has_more: !!s.hasMore
  };
})()
"""

#: 点第 index 张卡，让右侧面板换成它。
OPEN_JS = r"""
(() => {
  const cards = document.querySelectorAll('.job-card');
  const card = cards[%d];
  if (!card) return {ok: false, error: "没有第 %d 张岗位卡"};
  card.scrollIntoView({block: "center"});
  card.click();
  return {ok: true};
})()
"""

#: 右侧面板当前显示的是哪一条、能不能投。
DETAIL_JS = r"""
(() => {
  const title = (document.querySelector('.job-detail-summary__title-text') || {}).innerText || '';
  const salary = (document.querySelector('.job-detail-summary__salary') || {}).innerText || '';
  const btn = document.querySelector('.job-detail-summary__apply');
  const panel = document.querySelector('.job-detail-panel');
  return {
    title: title.trim(),
    salary: salary.trim(),
    apply_text: btn ? btn.innerText.trim() : '',
    has_panel: !!panel,
    has_jd: !!panel && /职位描述/.test(panel.innerText || '')
  };
})()
"""

#: 点「立即投递」。已经投过（按钮变成「继续沟通」）就别再点一次。
APPLY_JS = r"""
(() => {
  const btn = document.querySelector('.job-detail-summary__apply');
  if (!btn) return {ok: false, error: "没有投递按钮"};
  const label = (btn.innerText || '').trim();
  if (/继续沟通|已投递|已申请/.test(label)) return {ok: false, already: true, text: label};
  btn.click();
  return {ok: true, text: label};
})()
"""

#: 选简历弹窗里的「投递简历」。默认选中的是「在线简历」，直接确认。
CONFIRM_JS = r"""
(() => {
  const btn = document.querySelector('.a-attachment-select__action-btn__delivery');
  if (!btn) return {ok: false, error: "没有投递确认按钮"};
  btn.click();
  return {ok: true};
})()
"""

#: 投完之后会弹「已向对方发送简历和打招呼语」。不关掉它会挡住后续岗位的点击，
#: 所以点「留在此页」——点「继续沟通」会跳到聊天页，列表就没了。
SUCCESS_JS = r"""
(() => {
  const dialog = [...document.querySelectorAll('.a-modal, .a-dialog')]
    .find(n => n.getBoundingClientRect().width > 0 &&
               /已向对方发送简历|投递成功|已投递/.test(n.innerText || ''));
  if (!dialog) return {showing: false};
  return {showing: true, text: (dialog.innerText || '').replace(/\s+/g, ' ').slice(0, 80)};
})()
"""

DISMISS_SUCCESS_JS = r"""
(() => {
  const dialog = [...document.querySelectorAll('.a-modal, .a-dialog')]
    .find(n => n.getBoundingClientRect().width > 0 &&
               /已向对方发送简历|投递成功|已投递/.test(n.innerText || ''));
  if (!dialog) return {ok: false, error: "没有成功弹窗"};
  const stay = [...dialog.querySelectorAll('button, a, div, span')]
    .find(n => n.children.length === 0 && (n.innerText || '').trim() === '留在此页');
  if (stay) { stay.click(); return {ok: true, action: "留在此页"}; }
  const close = dialog.querySelector('[class*=close]');
  if (close) { close.click(); return {ok: true, action: "关闭"}; }
  return {ok: false, error: "找不到关闭按钮"};
})()
"""

_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~—]\s*(\d+(?:\.\d+)?)\s*(万|千|元)?")
_SINGLE = re.compile(r"(\d+(?:\.\d+)?)\s*(万|千|元)\s*(?:以上|起|\+|$)")

#: 按小时/天结算的岗位和月薪不是一个量纲，不参与区间过滤。
_HOURLY = re.compile(r"/\s*(时|天|小时|日)|每\s*(小时|天)")


def _unit_scale(unit: str, value: float) -> float:
    """把「万/千/元」换算成 K。没写单位时按数值猜：过千当元，否则当 K。"""
    if unit == "万":
        return value * 10.0
    if unit == "千":
        return value
    if unit == "元":
        return value / 1000.0
    return value / 1000.0 if value >= 1000 else value


def salary_band(text: str) -> tuple[float, float] | None:
    """把智联的薪资写法解析成 K 区间。

    ``6000-12000元`` → (6, 12)；``1.2-2.4万`` → (12, 24)；
    ``1-2万·13薪`` → (10, 20)；``面议`` / ``60-120元/时`` → None（不参与过滤）。
    """
    raw = str(text or "").strip()
    if not raw or "面议" in raw or _HOURLY.search(raw):
        return None
    matched = _RANGE.search(raw)
    if matched:
        low = _unit_scale(matched.group(3) or "", float(matched.group(1)))
        high = _unit_scale(matched.group(3) or "", float(matched.group(2)))
        return (low, high) if low <= high else (high, low)
    single = _SINGLE.search(raw)
    if single:
        value = _unit_scale(single.group(2), float(single.group(1)))
        return (value, value * 2)
    return None


def salary_matches(text: str, band: tuple[float, float] | None) -> bool:
    """岗位薪资和可接受区间有没有交集。解析不出来的放行，交给 AI 判。"""
    if band is None:
        return True
    parsed = salary_band(text)
    if parsed is None:
        return True
    job_low, job_high = parsed
    low, high = band
    if high is not None and job_low >= high:
        return False
    if job_high <= low:
        return False
    return True


def city_code(config: dict[str, Any]) -> str:
    city = str(config.get("city") or "").strip()
    code = CITY_CODES.get(city)
    if not code:
        raise RuntimeError(
            f"智联还没有「{city or '空'}」的城市码，先在 tools/zhaopin.py 的 CITY_CODES 里补一个"
        )
    return code


def build_url(config: dict[str, Any], keyword: str, page: int = 1) -> str:
    """拼搜索页链接。学历能翻成智联的参数就带上，翻不了就只按关键词搜。"""
    params = {
        "pageMode": "search",
        "jl": city_code(config),
        "kw": keyword or "",
    }
    # 不在平台端截断高薪岗位，本地按可接受下限过滤。
    degree = str(config.get("degree") or "")
    if degree in DEGREE_CODES:
        params["el"] = DEGREE_CODES[degree]
    if page > 1:
        params["page"] = str(page)
    return SEARCH_URL + "?" + urllib.parse.urlencode(params)


def navigate(ws_url: str, url: str, timeout: float = 15.0) -> dict:
    """跳过去并等到岗位数据就绪。"""
    cdp = seeker._CdpWebSocket(ws_url)  # noqa: SLF001 - 和 job_seeker 共用一层 CDP
    try:
        cdp.call("Page.navigate", {"url": url})
    finally:
        cdp.close()
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = seeker.evaluate(ws_url, LIST_JS) or {}
        if data.get("ok") and data.get("jobs"):
            return data
        time.sleep(0.5)
    return data or {"ok": False, "error": "搜索页没加载出岗位"}


def read_list(ws_url: str) -> dict:
    data = seeker.evaluate(ws_url, LIST_JS) or {}
    return data if data.get("ok") else {"ok": False, "jobs": [], "error": data.get("error") or "读不到岗位列表"}


def open_card(ws_url: str, index: int) -> dict:
    opened = seeker.evaluate(ws_url, OPEN_JS % (index, index)) or {}
    return opened if isinstance(opened, dict) else {"ok": False, "error": "点击没有返回"}


def read_detail(ws_url: str) -> dict:
    detail = seeker.evaluate(ws_url, DETAIL_JS) or {}
    return detail if isinstance(detail, dict) else {}


def wait_detail(ws_url: str, expect_title: str, timeout: float = 10.0) -> dict:
    """等右侧面板换成目标岗位。标题对不上就不动——宁可报错也不投错人。"""
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        detail = read_detail(ws_url)
        if detail.get("title") == expect_title and (detail.get("has_jd") or detail.get("apply_text")):
            return {**detail, "ready": True}
        time.sleep(0.4)
    return {**detail, "ready": False}


def click_apply(ws_url: str) -> dict:
    result = seeker.evaluate(ws_url, APPLY_JS) or {}
    if isinstance(result, dict) and "ok" in result:
        return result
    return {"ok": False, "unverified": True, "error": "投递点击没有返回，结果待核实"}


def wait_modal(ws_url: str, timeout: float = 6.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if seeker.evaluate(ws_url, "!!document.querySelector('.a-attachment-select__action-btn__delivery')"):
            return True
        time.sleep(0.3)
    return False


def confirm_apply(ws_url: str) -> dict:
    result = seeker.evaluate(ws_url, CONFIRM_JS) or {}
    if isinstance(result, dict) and "ok" in result:
        return result
    return {"ok": False, "unverified": True, "error": "投递确认没有返回，结果待核实"}


def wait_applied(ws_url: str, timeout: float = 12.0) -> dict:
    """等按钮变成「继续沟通」、面板出现已投递字样，或弹出成功提示。"""
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        detail = read_detail(ws_url)
        label = detail.get("apply_text") or ""
        if re.search(r"继续沟通|已投递|已申请", label):
            return {**detail, "applied": True}
        success = seeker.evaluate(ws_url, SUCCESS_JS) or {}
        if isinstance(success, dict) and success.get("showing"):
            return {**detail, "applied": True, "dialog": True}
        time.sleep(0.5)
    return {**detail, "applied": False}


def dismiss_success(ws_url: str) -> dict:
    """关掉投递成功弹窗，点「留在此页」而不是「继续沟通」。"""
    result = seeker.evaluate(ws_url, DISMISS_SUCCESS_JS) or {}
    if not isinstance(result, dict):
        return {"ok": False, "error": "关闭弹窗没有返回"}
    if result.get("ok"):
        time.sleep(0.6)
    return result


def apply_job(ws_url: str, index: int, expect_title: str) -> dict:
    """从列表第 index 张卡一路投到成功。

    返回 ``{ok, applied, state}``，``already`` 表示这岗位之前投过。
    可能已经提交但没有可靠回执时返回 ``unverified=True``，调用方保留占位并停止本轮。
    已知未提交的失败才可记为 pending。
    """
    opened = open_card(ws_url, index)
    if not opened.get("ok"):
        return {"ok": False, "state": "打不开岗位卡", "error": opened.get("error")}
    detail = wait_detail(ws_url, expect_title)
    if not detail.get("ready"):
        return {"ok": False, "state": "详情没切换过来", "error": f"标题是 {detail.get('title')!r}"}

    try:
        clicked = click_apply(ws_url)
        if clicked.get("already"):
            return {"ok": True, "already": True, "state": "平台显示已投递过"}
        if not clicked.get("ok"):
            state = "投递点击结果待核实" if clicked.get("unverified") else "点不到立即投递"
            return {**clicked, "state": state}

        has_modal = wait_modal(ws_url)
        if has_modal:
            confirmed = confirm_apply(ws_url)
            if not confirmed.get("ok"):
                state = "投递确认结果待核实" if confirmed.get("unverified") else "确认投递失败"
                return {**confirmed, "state": state}
        # 有些岗位点击立即投递就直接提交，未出现选简历弹窗也要核对回执。
        done = wait_applied(ws_url, timeout=12.0 if has_modal else 4.0)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "unverified": True, "state": "投递操作后连接或回执异常", "error": str(exc)}

    if done.get("applied"):
        # 「已向对方发送简历」的弹窗不关会挡住下一张卡的点击。
        try:
            dismiss_success(ws_url)
        except (OSError, RuntimeError, ValueError):
            return {"ok": True, "applied": True, "state": "已投递，成功提示未关闭"}
        return {"ok": True, "applied": True, "state": "已投递"}
    return {"ok": False, "unverified": True, "state": "点了投递但没看到回执"}
