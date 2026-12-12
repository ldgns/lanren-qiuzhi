#!/usr/bin/env python
"""应聘端（求职者）页面读取：把 BOSS 上看到的岗位和 JD 抽成 ai_screening_v3 的输入。

只读为主：不点「立即沟通」、不发消息、不改筛选条件。
唯一的写操作是 `open N`——点第 N 张卡片让右侧显示它的 JD，等同于人手点一下。

页面实测结构（2026-11-04，/web/geek/jobs）：
    岗位卡      li.job-card-box
    标题        a.job-name          （href=/job_detail/xxx.html）
    薪资        span.job-salary     （自定义字体反爬，需解码，见 decode_salary）
    经验/学历   ul.tag-list li
    公司        span.boss-name
    地点        span.company-location
    公司链接    a.boss-info
    详情面板    .job-detail-box
    JD 正文     .job-detail-body .desc
    HR 信息     .job-detail-body .job-boss-info
    地址        .job-detail-body .job-address

命令：
    python tools/job_seeker.py tabs     --endpoint http://127.0.0.1:9238
    python tools/job_seeker.py config                                   # 控制台保存的投递配置
    python tools/job_seeker.py filters                                  # 页面上当前生效的筛选条件
    python tools/job_seeker.py search --from-config --pages 2 --out jobs.json
    python tools/job_seeker.py list     --out jobs.json     # 当前页全部岗位
    python tools/job_seeker.py detail   --out jd.json       # 当前右侧打开的 JD
    python tools/job_seeker.py open 3   --out jd.json       # 点第 3 张卡再看 JD
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from resume_assistant import deliver_config  # noqa: E402
from resume_assistant.live_boss import _CdpWebSocket  # noqa: E402

DEFAULT_ENDPOINT = "http://127.0.0.1:9238"
GEEK_URL_MARK = "/web/geek/"

#: 访问本机端口必须绕开系统代理，否则会拿到 502。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

#: BOSS 用自定义字体（kanzhun-mix）把数字换成私有区码位：
#: U+E031..U+E03A 依次对应 0..9，其余字符（- K · 薪）照原样。
_PUA_BASE = 0xE031
_PUA_TOP = 0xE03A
_SALARY_OK = re.compile(r"^\d+(?:\.\d+)?-\d+(?:\.\d+)?K")

#: 搜索页的 URL 参数（2026-11-04 实测）。用 URL 构造比点下拉稳：
#: 下拉是多选累积的，点两次「1年以内」和「1-3年」会变成 103,104。
CITY_CODES = {"成都": "101270100"}
SALARY_CODES = {
    "不限": "401",
    "3K以下": "402",
    "3-5K": "403",
    "5-10K": "404",
    "10-20K": "405",
    "20-50K": "406",
    "50K以上": "407",
}
EXPERIENCE_CODES = {
    "1年以内": "103",
    "1-3年": "104",
    "3-5年": "105",
    "5-10年": "106",
}
#: 学历参数（degree）。2026-11-04 实测：学历下拉每个 li 带
#: ka="sel-job-rec-degree-203"，而薪资的 ka 尾号正好等于 URL 里的值
#: （sel-job-rec-salary-406 → salary=406），据此推出下面这组码，202 起对应大专。
DEGREE_CODES = {
    "不限": "0",
    "大专": "202",
    "本科": "203",
    "硕士": "204",
    "博士": "205",
}

SEARCH_URL = "https://www.zhipin.com/web/geek/jobs"


def decode_salary(raw: str) -> tuple[str, bool]:
    """把私有区码位还原成可读薪资。返回 (文本, 是否可信)。

    码位映射是按当前字体推出来的；万一 BOSS 换了字体顺序，
    解出来会不像薪资，这里用格式校验兜住，标记为不可信。
    """
    if not raw:
        return "", False
    text = "".join(
        str(ord(ch) - _PUA_BASE) if _PUA_BASE <= ord(ch) <= _PUA_TOP else ch for ch in raw
    ).strip()
    return text, bool(_SALARY_OK.match(text))


_LIST_JS = r"""
(() => {
  const txt = (el) => (el && el.textContent ? el.textContent.trim() : "");
  const abs = (href) => { try { return new URL(href, location.origin).href; } catch (e) { return null; } };
  const cards = [...document.querySelectorAll('.job-card-box')];
  const jobs = cards.map((card, i) => {
    const a = card.querySelector('a.job-name');
    const tags = [...card.querySelectorAll('.tag-list li')].map((n) => n.textContent.trim()).filter(Boolean);
    const link = card.querySelector('a.boss-info');
    return {
      index: i,
      job_title: txt(a),
      job_url: a ? abs(a.getAttribute('href')) : null,
      salary_raw: txt(card.querySelector('.job-salary')),
      experience: tags[0] || '',
      degree: tags[1] || '',
      tags: tags,
      company: txt(card.querySelector('.boss-name')),
      company_url: link ? abs(link.getAttribute('href')) : null,
      location: txt(card.querySelector('.company-location')),
    };
  });
  const input = document.querySelector('input[placeholder*="搜索"]');
  return {
    url: location.href,
    search_keyword: input ? input.value : '',
    city: txt(document.querySelector('.city-label, .current-city')),
    count: jobs.length,
    jobs: jobs,
  };
})()
"""

_DETAIL_JS = r"""
(() => {
  const txt = (s) => { const el = document.querySelector(s); return el ? el.textContent.trim() : ""; };
  const box = document.querySelector('.job-detail-box');
  const desc = document.querySelector('.job-detail-body .desc');
  return {
    job_title: txt('.job-detail-box .job-name'),
    salary_raw: txt('.job-detail-box .job-salary'),
    city: txt('.job-detail-box .job-detail-header .tag-list li'),
    jd_text: desc ? desc.innerText.trim() : "",
    boss_info: txt('.job-detail-body .job-boss-info'),
    address: txt('.job-detail-body .job-address'),
    has_chat_button: !!document.querySelector('.job-detail-op .op-btn-chat'),
    ready: !!box && !!desc,
  };
})()
"""

_OPEN_JS = r"""
(() => {
  const cards = [...document.querySelectorAll('.job-card-box')];
  const i = %d;
  if (!cards[i]) return {ok: false, error: '没有第 ' + i + ' 张卡片'};
  const a = cards[i].querySelector('a.job-name');
  if (!a) return {ok: false, error: '卡片里没有标题链接'};
  a.click();
  return {ok: true, title: a.textContent.trim()};
})()
"""


def build_url(
    city: str = "",
    query: str = "",
    salary: str = "",
    experience: str = "",
    degree: str = "",
) -> str:
    """把中文筛选条件翻译成搜索页的 URL 参数（也可以直接传参数码）。"""
    params: dict[str, str] = {}
    if city:
        params["city"] = CITY_CODES.get(city, city)
    if query:
        params["query"] = query
    if salary:
        params["salary"] = SALARY_CODES.get(salary, salary)
    if experience:
        params["experience"] = EXPERIENCE_CODES.get(experience, experience)
    # "0" 是「不限」，带上它反而会多一个空条件，直接不加。
    if degree and degree != "0":
        params["degree"] = DEGREE_CODES.get(degree, degree)
    return SEARCH_URL + ("?" + urlencode(params) if params else "")


def navigate(ws_url: str, url: str, timeout: float = 12.0) -> int:
    """跳转到搜索页，等到列表出现。返回卡片数。"""
    cdp = _CdpWebSocket(ws_url)
    try:
        cdp.call("Page.navigate", {"url": url})
    finally:
        cdp.close()
    deadline = time.time() + timeout
    count = 0
    while time.time() < deadline:
        value = evaluate(ws_url, "document.querySelectorAll('.job-card-box').length")
        if isinstance(value, int):
            count = value
            if count > 0:
                return count
        time.sleep(0.4)
    return count


def scroll_more(ws_url: str, timeout: float = 6.0) -> int:
    """滚到底触发加载更多。返回滚动后的卡片数（没变说明到底了）。"""
    before = evaluate(ws_url, "document.querySelectorAll('.job-card-box').length") or 0
    evaluate(
        ws_url,
        "(() => { const c = document.scrollingElement; c.scrollTop = c.scrollHeight; return 1; })()",
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        now = evaluate(ws_url, "document.querySelectorAll('.job-card-box').length") or 0
        if now > before:
            return now
        time.sleep(0.4)
    return before


def read_filters(ws_url: str) -> dict:
    """读当前生效的筛选条件：URL 给码，DOM 给标签。

    筛选栏每一项都是 <li ka="sel-job-rec-<组>-<码>">文字</li>，
    所以扫一遍 li 就能建出「码 → 人话」的对照表，不用手工维护码表。
    """
    raw = evaluate(ws_url, """
    (() => {
      const groups = [...document.querySelectorAll('.condition-filter-select')].map(box => {
        const title = (box.querySelector('.current-select') || {}).innerText || '';
        const items = [...box.querySelectorAll('li')].map(li => ({
          ka: li.getAttribute('ka') || '',
          text: (li.textContent || '').replace(/\\s+/g, ' ').trim()
        })).filter(x => x.ka && x.text);
        return {group: title.replace(/\\(\\d+\\)/g, '').trim(), items};
      });
      return {url: location.href,
              city: (document.querySelector('.city-label') || {}).innerText.trim(),
              groups: groups};
    })()
    """) or {}

    query = parse_qs(urlparse(raw.get("url", "")).query)

    # 建「组 → {码: 文字}」对照表，再按 URL 里的码翻译。
    table: dict[str, dict[str, str]] = {}
    for g in raw.get("groups", []):
        for item in g.get("items", []):
            code = item["ka"].rsplit("-", 1)[-1]
            table.setdefault(code, {})[g["group"]] = item["text"]

    def label(code: str, group_hint: str) -> str:
        return table.get(code, {}).get(group_hint, "")

    chosen = {}
    for key, group_hint in (("salary", "薪资待遇"), ("experience", "工作经验"), ("degree", "学历要求")):
        codes = [c for c in (query.get(key, [""])[0]).split(",") if c]
        if codes:
            chosen[group_hint] = [label(c, group_hint) or c for c in codes]

    return {
        "url": raw.get("url", ""),
        "city": raw.get("city", ""),
        "query": query.get("query", [""])[0],
        "codes": {k: query[k][0] for k in ("city", "query", "salary", "experience", "degree") if k in query},
        "labels": chosen,
    }


def list_pages(endpoint: str) -> list[dict]:
    with _OPENER.open(f"{endpoint}/json/list", timeout=5) as resp:
        return json.load(resp)


def pick_geek_page(pages: list[dict]) -> dict | None:
    for item in pages:
        if item.get("type") == "page" and GEEK_URL_MARK in item.get("url", ""):
            return item
    return None


def evaluate(ws_url: str, expression: str):
    cdp = _CdpWebSocket(ws_url)
    try:
        result = cdp.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
    finally:
        cdp.close()
    if "exceptionDetails" in result:
        raise RuntimeError(f"页面脚本报错：{result['exceptionDetails']}")
    return result.get("result", {}).get("value")


def with_salary(payload: dict) -> dict:
    raw = payload.pop("salary_raw", "")
    text, ok = decode_salary(raw)
    payload["salary"] = text
    if not ok:
        payload["salary_unverified"] = True
    return payload


def wait_detail(ws_url: str, expect_title: str, timeout: float = 8.0) -> dict:
    """等右侧详情渲染成「刚点的那个岗位」。

    只判「有 desc」不够：切换岗位时上一份 JD 还在，会读到别人的正文。
    必须标题对得上才算读到。
    """
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        last = evaluate(ws_url, _DETAIL_JS) or {}
        if last.get("ready") and last.get("job_title") == expect_title:
            return last
        time.sleep(0.25)
    if last:
        last["title_mismatch"] = True
    return last


def dump(data: dict, out: str, note: str) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if out:
        Path(out).write_text(text + "\n", encoding="utf-8")
        print(f"已写入 {out}：{note}")
    else:
        print(text)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=["tabs", "config", "filters", "list", "detail", "open", "search"])
    ap.add_argument("index", nargs="?", type=int, help="open 时的卡片序号，从 0 开始")
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    ap.add_argument("--out", default="", help="结果写到文件")
    ap.add_argument("--city", default="", help="城市名称")
    ap.add_argument("--query", default="", help="搜索词，如 大模型")
    ap.add_argument("--salary", default="", help="薪资档位或区间")
    ap.add_argument("--experience", default="", help="经验，如 3-5年")
    ap.add_argument("--degree", default="", help="学历，如 本科")
    ap.add_argument("--combined", action="store_true",
                    help="先用「综合搜索」词搜一轮（config 里的 combined_query），留空则用第一个方向")
    ap.add_argument("--from-config", action="store_true",
                    help="城市/方向/薪资/学历从 config/job_seeker.json 取（控制台保存的那份）")
    ap.add_argument("--pages", type=int, default=1, help="滚动加载到第几屏（每屏 15 条）")
    args = ap.parse_args()

    # 配置类命令不碰浏览器：服务没开、应聘浏览器没启动时也要能查。
    if args.command == "config":
        config = deliver_config.load(ROOT)
        band = deliver_config.salary_range(config)
        label = deliver_config.salary_label(config)
        dump(
            config,
            args.out,
            f"配置：{config['city']} · 薪资 {label} · 学历 {config['degree']}"
            f" · {len(config['keywords'])} 个关键词",
        )
        platforms = deliver_config.platform_list(config)
        names = "、".join(deliver_config.PLATFORM_LABELS.get(key, key) for key in platforms)
        print(f"平台：{names}")
        picked = deliver_config.run_platform(config)
        if picked:
            print(f"投递跑：{deliver_config.PLATFORM_LABELS.get(picked, picked)}（其余平台只开页面）")
        else:
            print("投递跑：无（选中的平台都还没接入自动投递）")
        print(f"文件：{deliver_config.config_path(ROOT)}")
        if band is None:
            print("薪资区间：不限（交给模型按简历里的期望判断）")
        else:
            low, high = band
            span = f"{low}-{high}K" if high is not None else f"{low}K 以上"
            codes = deliver_config.salary_codes(config)
            searched = f"BOSS 档位 {'、'.join(codes)}" if codes else "不加薪资筛选"
            print(f"薪资区间：{span}（{searched}；仅跳过明确低于薪资底线的岗位）")
        combined = config["combined_query"]
        print(f"综合搜索：{combined or '（空，先用第一个方向）'}")
        print(f"方向：{'、'.join(config['directions']) or '（空）'}")
        print(f"关键词：{'、'.join(config['keywords']) or '（空）'}")
        return 0

    # 这个命令只拼 BOSS 的搜索页；智联的链接由投递流程自己生成，别拿 BOSS 的参数去搜。
    if args.command == "search" and args.from_config:
        _cfg = deliver_config.load(ROOT)
        if "boss" not in deliver_config.platform_list(_cfg):
            print("这个命令只拼 BOSS 的搜索页；现在没选 BOSS，搜索由投递流程按平台生成。")
            return 1

    try:
        pages = list_pages(args.endpoint)
    except OSError as exc:
        print(f"连不上调试端口 {args.endpoint}：{exc}")
        return 1

    if args.command == "tabs":
        for p in pages:
            if p.get("type") == "page":
                mark = " <= 求职端" if GEEK_URL_MARK in p.get("url", "") else ""
                print(f"{p.get('title', '')[:34]:<34} {p.get('url', '')[:70]}{mark}")
        if not any(GEEK_URL_MARK in p.get("url", "") for p in pages if p.get("type") == "page"):
            print("\n没有找到求职端页面（URL 需含 /web/geek/）。")
        return 0

    page = pick_geek_page(pages)
    if page is None:
        print("没有找到求职端页面（URL 含 /web/geek/）。先跑 tabs 看看。")
        return 1
    ws_url = page.get("webSocketDebuggerUrl")
    if not ws_url:
        print("该页面没有调试地址，可能不是真正的 page target。")
        return 1

    if args.command == "filters":
        dump(read_filters(ws_url), args.out, "当前筛选条件")
        return 0

    if args.command == "search":
        config = deliver_config.load(ROOT)
        if args.from_config:
            # 控制台保存的那份就是脚本的默认值：城市用码，搜索词优先取 search_terms，
            # 旧配置再回退到第一个方向。
            city = args.city or config["city_code"] or config["city"]
            search_terms = config.get("search_terms") or config["directions"]
            first = search_terms[0] if search_terms else ""
            if args.combined:
                # 先宽后窄：综合词优先，没填就退回第一个方向。
                query = args.query or config["combined_query"] or first
            else:
                query = args.query or first
            salary = args.salary or ",".join(deliver_config.salary_codes(config))
            degree = args.degree or config["degree"]
        else:
            city, query = args.city, args.query
            salary, degree = args.salary, args.degree
        url = build_url(city, query, salary, args.experience, degree)
        if args.from_config:
            print(f"关键词（供 AI 判断）：{'、'.join(config['keywords']) or '（空）'}")
        count = navigate(ws_url, url)
        print(f"已跳转：{url}")
        print(f"首屏 {count} 条")
        for page in range(2, max(2, args.pages + 1)):
            now = scroll_more(ws_url)
            if now == count:
                print(f"第 {page} 屏：没有更多了，停在第 {count} 条")
                break
            print(f"第 {page} 屏：{now} 条")
            count = now
        data = evaluate(ws_url, _LIST_JS)
        for job in data.get("jobs", []):
            with_salary(job)
        dump(data, args.out, f"{data.get('count', 0)} 个岗位")
        return 0

    if args.command == "list":
        data = evaluate(ws_url, _LIST_JS)
        for job in data.get("jobs", []):
            with_salary(job)
        dump(data, args.out, f"{data.get('count', 0)} 个岗位")
        return 0

    if args.command == "open":
        if args.index is None:
            print("open 需要一个序号，例如 open 3")
            return 2
        opened = evaluate(ws_url, _OPEN_JS % args.index)
        if not opened.get("ok"):
            print(f"打开失败：{opened.get('error')}")
            return 1
        print(f"已点开：{opened.get('title')}")
        data = wait_detail(ws_url, opened.get("title") or "")
        with_salary(data)
        if data.get("title_mismatch"):
            print(f"警告：右侧标题没对上（读到的可能是上一份 JD）")
        dump(data, args.out, f"{data.get('job_title', '')} / JD {len(data.get('jd_text') or '')} 字")
        return 0

    data = evaluate(ws_url, _DETAIL_JS)
    with_salary(data)
    dump(data, args.out, f"{data.get('job_title', '')} / JD {len(data.get('jd_text') or '')} 字")
    return 0


if __name__ == "__main__":
    sys.exit(main())
