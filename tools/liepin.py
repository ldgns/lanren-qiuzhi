"""猎聘求职端：搜索、读详情、点「聊一聊」打招呼。

和 BOSS / 智联的差别，先记在这里免得后面踩坑：

* 搜索页是普通 GET，关键词走 ``?key=``；城市要**点筛选条**才会写进 URL
  （变成 ``city=280020&dq=280020`` 这种内部码），没有稳定的城市参数可拼。
* 列表卡片不带 JD，必须逐条打开 ``/job/<id>.shtml`` 才能读到「职位介绍」。
* 详情页的岗位分两种：``马上网申`` 是跳外站投递，只有 ``.apply-box`` 里出现
  ``聊一聊`` 的才能站内打招呼。别人家的「相似职位」卡片也带「聊一聊」，
  必须限定在 ``.apply-box`` 里找，否则会打到隔壁岗位的 HR。
* 点「聊一聊」平台会**直接发一条默认招呼语**（带岗位名），不用我们再输入；
  弹出会话窗口就算发成功了。
"""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any

import job_seeker as seeker

DEFAULT_ENDPOINT = "http://127.0.0.1:9238"
SEARCH_URL = "https://www.liepin.com/zhaopin/"
JOB_URL = "https://www.liepin.com/job/{job_id}.shtml"
MAX_PAGES = 3

CARDS_JS = r"""
(() => {
  const cards = [...document.querySelectorAll('.jobCardPcContainer')];
  const rows = cards.map(c => {
    const a = c.querySelector('a[href*="/job/"]');
    let url = a ? a.href.split('?')[0] : '';
    let id = (url.match(/job\/(\d+)\.shtml/) || [])[1] || '';
    if (!id) {
      const ext = c.getAttribute('data-tlg-ext') || '';
      try { id = JSON.parse(decodeURIComponent(ext)).jobId || ''; } catch (e) {}
    }
    const text = c.innerText.replace(/\r/g, '');
    const titleEl = c.querySelector('.jobTitleBox [title]');
    const cityM = text.match(/【\s*([^】]+?)\s*】/);
    const salM = text.match(/(\d+(?:\.\d+)?\s*-\s*\d+(?:\.\d+)?\s*k(?:\s*·\s*\d+薪)?|\d+(?:\.\d+)?k以上|面议)/i);
    const expM = text.match(/(经验不限|应届|在校|\d+-\d+年|\d+年以内|10年以上)/);
    const degM = text.match(/(中专\/中技|大专|本科|硕士|博士|高中|学历不限)/);
    const comp = c.querySelector('.companyName');
    const hr = c.querySelector('.recruiterName');
    return {
      job_id: String(id || ''),
      job_url: url || (id ? 'https://www.liepin.com/job/' + id + '.shtml' : ''),
      title: titleEl ? titleEl.getAttribute('title') : '',
      city: cityM ? cityM[1] : '',
      salary: salM ? salM[0].replace(/\s/g, '') : '',
      experience: expM ? expM[1] : '',
      education: degM ? degM[1] : '',
      company: comp ? comp.innerText.trim() : '',
      hr_name: hr ? hr.innerText.trim() : '',
    };
  }).filter(row => row.title);
  return JSON.stringify({ok: true, url: location.href, jobs: rows});
})()
"""

DETAIL_JS = r"""
(() => {
  const jd = document.querySelector('.job-intro-container');
  const box = document.querySelector('.apply-box');
  const labels = box ? [...box.querySelectorAll('button, a')]
    .map(b => (b.innerText || '').trim()).filter(t => t && t.length <= 6) : [];
  const title = document.querySelector('.job-title');
  const company = document.querySelector('[class*=company-title], [class*=company-name]');
  return JSON.stringify({
    ok: true,
    url: location.href,
    title: title ? title.innerText.trim() : '',
    company: company ? company.innerText.trim().slice(0, 40) : '',
    can_chat: labels.indexOf('聊一聊') >= 0,
    labels: labels,
    has_jd: !!jd,
    jd_text: jd ? jd.innerText.replace(/^职位介绍\s*/, '').trim() : '',
  });
})()
"""

GREET_JS = r"""
(() => {
  const box = document.querySelector('.apply-box');
  if (!box) return JSON.stringify({ok: false, error: '详情页没有操作区'});
  // 主按钮是 <a class="btn-main"> 不是 <button>，只认 button 会漏掉。
  const btn = [...box.querySelectorAll('button, a, div')]
    .find(b => (b.innerText || '').trim() === '聊一聊');
  if (!btn) return JSON.stringify({ok: false, error: '这个岗位没有「聊一聊」'});
  btn.click();
  return JSON.stringify({ok: true});
})()
"""

CHAT_JS = r"""
(() => {
  const box = document.querySelector('.im-ui-chat-modal-container');
  if (!box) return JSON.stringify({ok: true, open: false, confirmed: false});
  const list = box.querySelector('.im-ui-message-list-wrapper');
  const text = list ? list.innerText : '';
  return JSON.stringify({ok: true, open: true, confirmed: true, text: text.slice(-160)});
})()
"""

CLOSE_CHAT_JS = r"""
(() => {
  const btn = document.querySelector('.ant-im-modal-close, .im-ui-chat-modal-container [class*=close]');
  if (btn) { btn.click(); return 'closed'; }
  return 'none';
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


def build_url(keyword: str, page: int = 1, extra: dict[str, str] | None = None) -> str:
    """搜索页 URL。``extra`` 用来带上城市内部码（city / dq），翻页时不能丢。"""
    params = {"key": keyword or "", "currentPage": str(max(0, page - 1)), "pageSize": "40"}
    if extra:
        params.update({k: v for k, v in extra.items() if v})
    return SEARCH_URL + "?" + urllib.parse.urlencode(params)


def city_params(url: str) -> dict[str, str]:
    """从筛选后的 URL 里取出城市参数，后面翻页要沿用。"""
    query = urllib.parse.parse_qs(urllib.parse.urlparse(str(url or "")).query)
    return {key: (query.get(key) or [""])[0] for key in ("city", "dq") if query.get(key)}


def navigate(ws_url: str, url: str, timeout: float = 15.0) -> dict:
    """跳过去，等到卡片出现。"""
    cdp = seeker._CdpWebSocket(ws_url)  # noqa: SLF001 - 和 job_seeker 共用一层 CDP
    try:
        cdp.call("Page.navigate", {"url": url})
    finally:
        cdp.close()
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = read_cards(ws_url)
        if data.get("ok") and data.get("jobs"):
            return data
        time.sleep(0.5)
    return data or {"ok": False, "jobs": [], "error": "搜索页没加载出岗位"}


def read_cards(ws_url: str) -> dict:
    data = _call(ws_url, CARDS_JS)
    if not data.get("ok"):
        return {"ok": False, "jobs": [], "error": data.get("error") or "读不到岗位列表"}
    return data


def ensure_city(ws_url: str, city: str, timeout: float = 8.0) -> dict:
    """点筛选条上的城市。已经在该城市的搜索页上就不动。

    猎聘没有稳定的城市参数，点一下会把内部码写进 URL（如 ``city=280020``），
    之后翻页沿用这个 URL 就不会丢城市。
    """
    name = str(city or "").strip()
    if not name:
        return {"ok": False, "error": "还没填城市"}
    current = _call(ws_url, "JSON.stringify({url: location.href})").get("url", "")
    if f"city=" in current:
        return {"ok": True, "url": current, "skipped": True}
    clicked = _call(ws_url, """
    (() => {
      const els = [...document.querySelectorAll('a, span, li')]
        .filter(e => (e.innerText || '').trim() === %s);
      const target = els.find(e => e.offsetParent !== null);
      if (!target) return JSON.stringify({ok: false, error: '筛选条里找不到这个城市'});
      target.click();
      return JSON.stringify({ok: true});
    })()
    """ % json.dumps(name, ensure_ascii=False))
    if not clicked.get("ok"):
        return clicked
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.8)
        url = _call(ws_url, "JSON.stringify({url: location.href})").get("url", "")
        if "city=" in url:
            return {"ok": True, "url": url}
    return {"ok": False, "error": "点了城市但 URL 没有变化"}


def open_job(ws_url: str, url: str, timeout: float = 12.0) -> dict:
    """打开岗位详情，等 JD 出来。"""
    cdp = seeker._CdpWebSocket(ws_url)  # noqa: SLF001
    try:
        cdp.call("Page.navigate", {"url": url})
    finally:
        cdp.close()
    deadline = time.time() + timeout
    detail: dict = {}
    while time.time() < deadline:
        time.sleep(0.8)
        detail = _call(ws_url, DETAIL_JS)
        if detail.get("ok") and (detail.get("has_jd") or detail.get("labels")):
            return detail
    if detail.get("url") and "/job/" not in str(detail.get("url")):
        # 有的岗位下线/被回收，猎聘会把人弹回 c.liepin.com 首页，别当成「JD 是空的」。
        return {"ok": False, "url": detail.get("url"), "error": "岗位页被重定向，可能已下线"}
    return detail or {"ok": False, "error": "详情页没打开"}


def greet(ws_url: str, timeout: float = 8.0) -> dict:
    """点「聊一聊」。平台会直接发默认招呼语，弹出会话窗口即视为成功。"""
    clicked = _call(ws_url, GREET_JS)
    if not clicked.get("ok"):
        return {"ok": False, "error": clicked.get("error") or "点不到「聊一聊」"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.6)
        state = _call(ws_url, CHAT_JS)
        if state.get("confirmed"):
            return {"ok": True, "confirmed": True, "text": state.get("text", "")}
    return {"ok": True, "confirmed": False}


def close_chat(ws_url: str) -> None:
    try:
        _call(ws_url, CLOSE_CHAT_JS)
    except Exception:  # noqa: BLE001 - 关不掉不影响下一次
        pass


def salary_matches(text: str, band: tuple[float, float] | None) -> bool:
    """薪资过滤直接复用智联那套解析（两家的写法都覆盖得到）。"""
    import zhaopin

    return zhaopin.salary_matches(text, band)
