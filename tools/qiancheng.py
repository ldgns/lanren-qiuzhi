"""前程无忧求职端：搜索 → 点开详情读 JD → 一键投递。

和前三家的差别，先记下来：

* 详情是**独立页面** ``jobs.51job.com/{城市}-{区}/{jobId}.html``，只能点卡片进去，
  没有猎聘那种右侧面板。
* **「立即投递」是一键生效的**：点下去直接投简历，不弹选简历、不二次确认、不能撤回。
  所以调用方必须先算好档位，绝不能把它当「打招呼」随手点。
* 当前适配器只处理明确的投递/申请按钮，未接入聊天和自定义跟随话术。
  页面出现「立即沟通」等其他动作时，不把它当作正式投递执行。
* 搜索结果不按城市收敛，要把卡片上的 ``jobArea`` 拿来自己过滤。
"""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any

from resume_assistant.deliver_config import monthly_salary_band as salary_band

import job_seeker as seeker

DEFAULT_ENDPOINT = "http://127.0.0.1:9238"
SEARCH_URL = "https://we.51job.com/pc/search"

CARDS_JS = r"""
(() => {
  const items = [...document.querySelectorAll('.joblist-item')];
  const rows = items.map(it => {
    const wrap = it.querySelector('[sensorsdata]');
    let meta = {};
    try { meta = JSON.parse(wrap.getAttribute('sensorsdata') || '{}'); } catch (e) {}
    const nameEl = it.querySelector('.joblist-item-jobname');
    return {
      job_id: String(meta.jobId || ''),
      title: meta.jobTitle || (nameEl ? nameEl.innerText.trim() : ''),
      salary: meta.jobSalary || '',
      area: meta.jobArea || '',
      experience: meta.jobYear || '',
      education: meta.jobDegree || '',
      company_id: String(meta.companyId || ''),
      posted_at: meta.jobTime || '',
      company: (it.innerText.split('\n').map(s => s.trim()).filter(Boolean).reverse()
                .find(s => /公司|集团|科技|有限|工作室|中心/.test(s)) || ''),
    };
  }).filter(row => row.title && row.job_id);
  const current = new URL(location.href);
  const keyword = document.querySelector('#keywordInput');
  const active = document.querySelector('.el-pager > li.number.active');
  const pageNumbers = [...document.querySelectorAll('.el-pager > li.number')]
    .map(node => Number(node.textContent.trim())).filter(Number.isFinite);
  const page = active ? Number(active.textContent.trim()) : Number(current.searchParams.get('pageNum') || 1);
  const total = pageNumbers.length ? Math.max(...pageNumbers) : null;
  const next = document.querySelector('.el-pagination .btn-next');
  const body = document.body ? document.body.innerText || '' : '';
  const loginPage = /(?:^|[/.])(login|signin)(?:[/.]|$)/i.test(current.hostname + current.pathname);
  const blocked = !rows.length && (loginPage || /请先登录|登录后查看|登录后继续|请完成.*验证|安全验证|人机验证|异常访问|访问异常|访问过于频繁/.test(body));
  const empty = !rows.length && /(?:没有找到|未找到|暂无|没有)(?:符合[^\n。]*|相关|搜索结果|可投递)?(?:岗位|职位)|暂无搜索结果/.test(body);
  const loading = !rows.length && !blocked && !empty && /(?:^|\n)\s*Loading(?:\.{3}|…)?\s*(?:\n|$)/i.test(body);
  return JSON.stringify({
    ok: !blocked && (rows.length > 0 || empty), url: location.href, jobs: rows,
    keyword: keyword ? keyword.value.trim() : null, current_page: Number.isInteger(page) && page > 0 ? page : null,
    total_pages: total, has_next: empty ? false : next ? !(next.disabled || next.getAttribute('aria-disabled') === 'true')
      : total !== null ? page < total : null,
    exhausted: empty && !blocked, blocked, loading, ready_state: document.readyState,
    error: blocked ? '前程无忧要求登录或验证，未取得搜索结果' : rows.length || empty ? '' : '搜索结果尚未加载或无法识别'
  });
})()
"""

NEXT_PAGE_JS = r"""
(() => {
  const expectedKeyword = null;
  const expectedPage = null;
  const current = new URL(location.href);
  const keyword = document.querySelector('#keywordInput');
  const active = document.querySelector('.el-pager > li.number.active');
  if (current.hostname !== 'we.51job.com' || current.pathname.replace(/\/$/, '') !== '/pc/search'
      || current.searchParams.get('keyword') !== expectedKeyword || !keyword || keyword.value.trim() !== expectedKeyword
      || !active || Number(active.textContent.trim()) !== expectedPage) {
    return JSON.stringify({ok: false, error: '当前搜索词或页码已变化，未点击下一页'});
  }
  const next = document.querySelector('.el-pagination .btn-next');
  if (!next || next.disabled || next.getAttribute('aria-disabled') === 'true') {
    return JSON.stringify({ok: false, error: '下一页不可用，未继续翻页'});
  }
  next.click();
  return JSON.stringify({ok: true});
})()
"""

DETAIL_JS = r"""
(() => {
  const box = [...document.querySelectorAll('div')]
    .filter(d => d.innerText && d.innerText.trim().startsWith('职位描述'));
  const jd = box.length ? box[box.length - 1] : document.querySelector('.job-detail');
  const title = document.querySelector('.cn h1, .job-title, h1');
  const company = document.querySelector('.cname, .company-name, [class*=companyName]');
  let companyText = company ? company.innerText.trim().slice(0, 40) : '';
  if (!companyText) {
    const current = new URL(location.href);
    const parts = (document.title || '').split('|').map(part => part.trim());
    const titleJob = parts.slice(0, -4).join('|').replace(/\s+/g, '');
    if (/^https?:$/.test(current.protocol) && current.hostname === 'jobs.51job.com'
        && /^\/[^/]+\/\d+\.html$/i.test(current.pathname)
        && parts.length >= 5 && parts[parts.length - 1] === '前程无忧' && parts.slice(-4).every(Boolean)
        && title && title.innerText.trim() && titleJob === (title.innerText.trim() + '招聘').replace(/\s+/g, '')
        && !/(?:职位|岗位)(?:已)?(?:下线|过期|失效|不存在)|招聘已结束/.test(document.title || '')) {
      companyText = parts[parts.length - 2].slice(0, 40);
    }
  }
  const applied = /已投递|已申请/.test(document.body ? document.body.innerText.slice(0, 1200) : '');
  const applyBtn = document.querySelector('.jobapply-wrapper.apply-btn-wrapper');
  return JSON.stringify({
    ok: true,
    url: location.href,
    title: title ? title.innerText.trim() : '',
    company: companyText,
    has_jd: !!jd,
    jd_text: jd ? jd.innerText.replace(/^职位描述\s*/, '').trim() : '',
    applied: applied,
    can_apply: !!applyBtn,
    apply_text: applyBtn ? (applyBtn.innerText || '').trim() : '',
  });
})()
"""

APPLY_JS = r"""
(() => {
  const expectedJobId = null;
  if (expectedJobId !== null) {
    const current = new URL(location.href);
    const match = current.pathname.match(/\/([^/]+)\.html$/i);
    const currentJobId = match ? match[1] : '';
    if (!/^https?:$/.test(current.protocol) || current.hostname !== 'jobs.51job.com'
        || currentJobId !== expectedJobId) {
      return JSON.stringify({ok: false, identity_mismatch: true,
        error: '岗位页面已变化，期望岗位 ' + expectedJobId + '，当前为 '
          + (currentJobId || '非岗位详情页') + '，未点击投递'});
    }
  }
  const btn = document.querySelector('.jobapply-wrapper.apply-btn-wrapper');
  if (!btn) return JSON.stringify({ok: false, error: '这个岗位没有「立即投递」按钮'});
  const label = (btn.innerText || '').trim();
  if (/已投递|已申请/.test(label)) return JSON.stringify({ok: true, already: true});
  const action = label.replace(/\s+/g, '');
  if (!['立即投递', '投递简历', '立即投递简历', '立即申请', '申请职位', '立即申请职位'].includes(action)) {
    return JSON.stringify({ok: false, unsupported_action: true, action_label: label,
      error: '当前按钮为「' + (label || '文字为空') + '」，未执行正式投递'});
  }
  btn.click();
  return JSON.stringify({ok: true, clicked: label});
})()
"""


def _call(ws_url: str, expression: str) -> dict:
    data = seeker.evaluate(ws_url, expression) or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            data = {}
    return data if isinstance(data, dict) else {}


def build_url(keyword: str, page: int = 1) -> str:
    params = {"keyword": keyword or ""}
    if page > 1:
        params["pageNum"] = str(page)
    return SEARCH_URL + "?" + urllib.parse.urlencode(params)


def _navigation_transient(exc: RuntimeError) -> bool:
    message = str(exc).lower()
    return any(part in message for part in (
        "execution context was destroyed", "cannot find context with specified id", "cannot find default execution context",
    ))


def _wait_search_page(ws_url: str, keyword: str, page: int, timeout: float,
                      previous_ids: frozenset[str] | None = None) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    last_error = ""
    retry_search_loading = False
    while time.time() < deadline or retry_search_loading:
        # 重载前再读一次 Loading 页，避免刚恢复的结果被无故重新加载。
        retry_search_loading = False
        try:
            data = read_cards(ws_url)
        except RuntimeError as exc:
            if not _navigation_transient(exc):
                raise
            last_error = str(exc)
            time.sleep(0.3)
            continue
        if data.get("blocked"):
            return data
        current = urllib.parse.urlparse(str(data.get("url") or ""))
        current_query = urllib.parse.parse_qs(current.query)
        correct_search = (current.hostname == "we.51job.com" and current.path.rstrip("/") == "/pc/search"
                          and current_query.get("keyword", [""])[0] == keyword)
        retry_search_loading = bool(correct_search and data.get("keyword") in (None, "", keyword)
                                    and data.get("loading") and not data.get("ok")
                                    and not data.get("jobs") and not data.get("exhausted"))
        ids = frozenset(str(job.get("job_id") or "") for job in (data.get("jobs") or []) if job.get("job_id"))
        if (correct_search and data.get("keyword") == keyword
                and data.get("current_page") == page and data.get("ready_state") == "complete"
                and data.get("ok") and (data.get("jobs") or data.get("exhausted"))
                and (previous_ids is None or data.get("exhausted") or ids != previous_ids)):
            return data
        if time.time() >= deadline:
            break
        time.sleep(0.6)
    return {"ok": False, "jobs": [], "url": data.get("url"),
            "retry_search_loading": retry_search_loading,
            "error": f"未能确认搜索词「{keyword}」第 {page} 页已加载，请检查页面或重试"
                     + (f"（{last_error[:300]}）" if last_error else "")}


def navigate(ws_url: str, url: str, timeout: float = 15.0) -> dict:
    """先恢复搜索首屏，再按实际下一页按钮逐页定位；pageNum 仅作为本地目标页参数。"""
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    keyword = query.get("keyword", [""])[0]
    target_page = max(1, int(query.get("pageNum", ["1"])[0]))
    for attempt in range(2):
        cdp = seeker._CdpWebSocket(ws_url)  # noqa: SLF001
        try:
            cdp.call("Page.navigate", {"url": build_url(keyword)})
        finally:
            cdp.close()
        data = _wait_search_page(ws_url, keyword, 1, timeout)
        for page in range(2, target_page + 1):
            if not data.get("ok"):
                break
            if data.get("has_next") is False or data.get("exhausted"):
                return {"ok": False, "jobs": [], "error": f"搜索结果没有第 {page} 页，当前分页状态已变化"}
            previous_ids = frozenset(str(job.get("job_id") or "") for job in (data.get("jobs") or []) if job.get("job_id"))
            script = NEXT_PAGE_JS.replace("const expectedKeyword = null;", f"const expectedKeyword = {json.dumps(keyword)};", 1)
            script = script.replace("const expectedPage = null;", f"const expectedPage = {page - 1};", 1)
            try:
                clicked = _call(ws_url, script)
            except RuntimeError as exc:
                if not _navigation_transient(exc):
                    raise
                clicked = {"ok": True}  # 点击结果未知时只等目标页，不重复点击。
            if not clicked.get("ok"):
                return {"ok": False, "jobs": [], "error": clicked.get("error") or "不能点击下一页"}
            data = _wait_search_page(ws_url, keyword, page, timeout, previous_ids)
        if attempt or not data.get("retry_search_loading"):
            return data
        # 只对确认的临时 Loading 重载一次，仍从首屏按真实按钮恢复目标页。


def read_cards(ws_url: str) -> dict:
    data = _call(ws_url, CARDS_JS)
    if not data.get("ok"):
        return {**data, "ok": False, "jobs": [], "error": data.get("error") or "读不到岗位列表"}
    return data


def job_url(job_id: str) -> str:
    """详情页有个通用形式：``/all/<jobId>.html``。

    比点卡片可靠——卡片位置会被广告位顶动，鼠标坐标一偏就点空。
    """
    return f"https://jobs.51job.com/all/{str(job_id).strip()}.html"


def open_job(ws_url: str, job_id: str, timeout: float = 14.0) -> dict:
    """直接打开详情页并读 JD。"""
    expected_id = str(job_id).strip()
    cdp = seeker._CdpWebSocket(ws_url)  # noqa: SLF001
    try:
        cdp.call("Page.navigate", {"url": job_url(job_id)})
    finally:
        cdp.close()
    deadline = time.time() + timeout
    detail: dict = {}
    last_error = ""
    while time.time() < deadline:
        time.sleep(0.9)
        try:
            detail = _call(ws_url, DETAIL_JS)
        except RuntimeError as exc:
            if not _navigation_transient(exc):
                raise
            last_error = str(exc)
            continue
        current = urllib.parse.urlparse(str(detail.get("url") or ""))
        leaf = current.path.rsplit("/", 1)[-1]
        correct_job = (current.scheme in {"http", "https"} and current.hostname == "jobs.51job.com"
                       and leaf.lower().endswith(".html") and leaf[:-5] == expected_id)
        if correct_job and detail.get("ok") and (detail.get("has_jd") or detail.get("can_apply")):
            return detail
    return {"ok": False, "url": detail.get("url"), "error": f"未能确认岗位 {expected_id} 的详情已加载"
            + (f"（{last_error[:300]}）" if last_error else "")}


def apply_job(ws_url: str, timeout: float = 15.0, *, expected_job_id: str | None = None) -> dict:
    """点「立即投递」。执行器传平台原始岗位编号，核对当前页后才点击。"""
    script = APPLY_JS
    if expected_job_id is not None:
        expected = str(expected_job_id).strip()
        if not expected:
            return {"ok": False, "identity_mismatch": True, "error": "期望岗位编号为空，未点击投递"}
        script = script.replace("const expectedJobId = null;", f"const expectedJobId = {json.dumps(expected)};", 1)
    clicked = _call(ws_url, script)
    if not clicked.get("ok"):
        return {**clicked, "ok": False, "error": clicked.get("error") or "点不到「立即投递」"}
    if clicked.get("already"):
        return {"ok": True, "already": True}
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1.0)
        url = str(_call(ws_url, "JSON.stringify({url: location.href})").get("url") or "")
        if "applysuccess" in url:
            return {"ok": True, "applied": True, "url": url}
        state = _call(ws_url, DETAIL_JS)
        if state.get("applied"):
            return {"ok": True, "applied": True}
    return {"ok": False, "unverified": True, "error": "点了投递，但没看到成功页，回执待核实"}


def salary_matches(text: str, band: tuple[float, float] | None) -> bool:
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
