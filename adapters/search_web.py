#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
联网搜索模块 —— 给本地模型提供实时信息能力

搜索引擎优先级：Bing（结构最稳）→ 360 搜索 → 百度
全部走 HTML 抓取，不需要 API Key。
"""

import re
import html
import json
import time
import urllib.parse

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

TIMEOUT = 12


# ==================== 工具函数 ====================

def _strip_tags(s):
    """去掉 HTML 标签，还原实体，压缩空白"""
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _clean_url(u):
    """Bing 的跳转链接还原成真实地址"""
    if not u:
        return ""
    u = html.unescape(u)
    m = re.search(r"[?&]u=a1([^&]+)", u)
    if m:
        try:
            import base64
            raw = m.group(1)
            raw += "=" * (-len(raw) % 4)
            decoded = base64.urlsafe_b64decode(raw).decode("utf-8", "ignore")
            if decoded.startswith("http"):
                return decoded
        except Exception:
            pass
    if u.startswith("//"):
        u = "https:" + u
    return u


# ==================== Bing ====================

def _search_bing(query, n=6):
    url = ("https://www.bing.com/search?q=" + urllib.parse.quote(query)
           + "&setlang=zh-CN&cc=CN&count=20")
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    if r.status_code != 200:
        return []

    page = r.text
    results = []

    # Bing 结果块：<li class="b_algo"> ... </li>
    blocks = re.findall(r'<li class="b_algo".*?</li>', page, re.S)
    for blk in blocks:
        title_m = re.search(r"<h2[^>]*>\s*<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
                            blk, re.S)
        if not title_m:
            continue
        link = _clean_url(title_m.group(1))
        title = _strip_tags(title_m.group(2))

        # 摘要优先取 <p>，其次取整个块的文字
        snip_m = re.search(r"<p[^>]*>(.*?)</p>", blk, re.S)
        snippet = _strip_tags(snip_m.group(1)) if snip_m else _strip_tags(blk)

        if title and len(title) > 3:
            results.append({
                "title": title[:120],
                "snippet": snippet[:400],
                "url": link,
            })
        if len(results) >= n:
            break

    return results


# ==================== 360 搜索 ====================

def _search_so360(query, n=6):
    url = "https://www.so.com/s?q=" + urllib.parse.quote(query)
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    if r.status_code != 200:
        return []

    page = r.text
    results = []

    blocks = re.findall(r'<li class="res-list".*?</li>', page, re.S)
    for blk in blocks:
        title_m = re.search(r"<h3[^>]*>.*?<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
                            blk, re.S)
        if not title_m:
            continue
        link = html.unescape(title_m.group(1))
        title = _strip_tags(title_m.group(2))

        snip_m = re.search(r'<p class="res-desc"[^>]*>(.*?)</p>', blk, re.S) \
            or re.search(r"<p[^>]*>(.*?)</p>", blk, re.S)
        snippet = _strip_tags(snip_m.group(1)) if snip_m else ""
        if not snippet:                      # 360 有些块没有 <p>，退回整块文字
            snippet = _strip_tags(blk)

        if title and len(title) > 3:
            results.append({
                "title": title[:120],
                "snippet": snippet[:400],
                "url": link,
            })
        if len(results) >= n:
            break

    return results


# ==================== 百度（兜底，仅标题） ====================

def _search_baidu(query, n=6):
    url = "https://www.baidu.com/s?wd=" + urllib.parse.quote(query)
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    if r.status_code != 200 or len(r.text) < 5000:
        return []

    results = []
    for t in re.findall(r'<h3[^>]*class="[^"]*t[^"]*"[^>]*>(.*?)</h3>', r.text, re.S):
        title = _strip_tags(t)
        if title and len(title) > 4:
            results.append({"title": title[:120], "snippet": "", "url": ""})
        if len(results) >= n:
            break
    return results


# ==================== 对外接口 ====================

ENGINES = [
    # 顺序不是随便排的：必应对无 cookie 的抓取请求会直接回一堆和查询无关的
    # 量产页面（实测问"人工智能最新进展"回的是 NBA 官网），所以放后面，
    # 并用 _relevant() 把关，确保不会被它的垃圾顶掉 360 的真结果。
    ("so360", _search_so360),
    ("bing", _search_bing),
    ("baidu", _search_baidu),
]

_TOKEN = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z]{2,}")


def _relevant(query: str, item: dict) -> bool:
    """粗粒度相关性：查询词至少命中一个才算这条结果没跑题。"""
    terms = _TOKEN.findall(query or "")
    if not terms:
        return True
    blob = (str(item.get("title") or "") + " " + str(item.get("snippet") or "")).lower()
    return any(t.lower() in blob for t in terms)


def search(query, n=6, verbose=False):
    """搜索，按引擎顺序试；有 ≥2 条相关结果就返回，否则记住最好的一批兜底。"""
    query = (query or "").strip()
    if not query:
        return []

    fallback: list[dict] = []
    for name, fn in ENGINES:
        t0 = time.time()
        try:
            res = fn(query, n)
            if not res:
                if verbose:
                    print(f"   · {name} 无结果（{time.time() - t0:.1f}s）")
                continue
            good = [r for r in res if _relevant(query, r)]
            if verbose:
                print(f"   🔍 {name} 命中 {len(res)} 条，相关 {len(good)} 条"
                      f"（{time.time() - t0:.1f}s）")
            if len(good) >= 2:
                return good[:n]
            if good and not fallback:
                fallback = good[:n]
            elif not fallback:
                fallback = res[:n]
        except Exception as e:
            if verbose:
                print(f"   · {name} 失败：{str(e)[:60]}")
            continue
    return fallback


def format_for_model(query, results):
    """把搜索结果整理成喂给模型的文本"""
    if not results:
        return f"搜索「{query}」没有找到任何结果。"

    lines = [f"以下是「{query}」的联网搜索结果（实时数据，请以此为准）：", ""]
    for i, r in enumerate(results, 1):
        lines.append(f"[{i}] {r['title']}")
        if r.get("snippet"):
            lines.append(f"    {r['snippet']}")
        if r.get("url"):
            lines.append(f"    来源：{r['url']}")
        lines.append("")
    lines.append("请基于以上搜索结果回答用户的问题。如果结果里有具体数字、日期、名称，直接引用。")
    return "\n".join(lines)


def fetch_page(url, max_chars=3000):
    """抓取网页正文（给模型做深度阅读用）"""
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        if r.status_code != 200:
            return f"抓取失败：HTTP {r.status_code}"
        r.encoding = r.apparent_encoding or r.encoding
        text = _strip_tags(r.text)
        return text[:max_chars]
    except Exception as e:
        return f"抓取失败：{e}"


# ==================== 股票行情（东方财富） ====================

EM_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://quote.eastmoney.com/",
}


def _resolve_stock(name):
    """按名称或代码查股票，返回 (secid, 名称, 市场)"""
    url = ("https://searchapi.eastmoney.com/api/suggest/get?input="
           + urllib.parse.quote(name) + "&type=14&count=8")
    r = requests.get(url, headers=EM_HEADERS, timeout=TIMEOUT)
    items = (r.json().get("QuotationCodeTable") or {}).get("Data") or []
    # 只保留 A股/港股/美股主力市场，跳过衍生品和重复挂牌
    for it in items:
        mkt = str(it.get("MktNum") or "")
        code = str(it.get("Code") or "")
        if mkt in ("1", "0", "116", "106") and code and not code.startswith("8"):
            return f"{mkt}.{code}", it.get("Name"), it.get("SecurityTypeName")
    return None, None, None


def stock_quote(name):
    """查股票实时行情，返回文本描述；失败返回 None"""
    try:
        secid, real_name, mkt = _resolve_stock(name)
        if not secid:
            return None

        # f59 = 该标的的小数位数（A 股 2 位、港股 3 位）。价格类字段必须按它缩放，
        # 写死 /100 会让港股价格放大 10 倍（腾讯 347.20 会变成 3472.0）。
        url = ("https://push2.eastmoney.com/api/qt/stock/get?secid=" + secid
               + "&fields=f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f116,f168,f169,f170")
        d = requests.get(url, headers=EM_HEADERS, timeout=TIMEOUT).json().get("data")
        if not d or d.get("f43") in (None, "-"):
            return None

        scale = 10 ** int(d.get("f59") or 2)
        price = d["f43"] / scale
        # 涨跌幅固定 2 位小数、涨跌额按标的小数位
        chg_pct = (d.get("f170") or 0) / 100
        chg_amt = (d.get("f169") or 0) / scale
        amount = (d.get("f48") or 0) / 1e8   # 成交额（亿）

        arrow = "▲" if chg_pct > 0 else ("▼" if chg_pct < 0 else "—")
        lines = [
            f"{real_name}（{d.get('f57')}，{mkt}）实时行情：",
            f"  现价 {price}  {arrow} {chg_amt:+.2f}（{chg_pct:+.2f}%）",
            f"  今开 {(d.get('f46') or 0)/scale}  最高 {(d.get('f44') or 0)/scale}"
            f"  最低 {(d.get('f45') or 0)/scale}  昨收 {(d.get('f60') or 0)/scale}",
        ]
        if amount:
            lines.append(f"  成交额 {amount:.2f} 亿")
        cap = (d.get("f116") or 0) / 1e8
        if cap:
            lines.append(f"  总市值 {cap:,.0f} 亿")
        turnover = (d.get("f168") or 0) / 100
        if turnover:
            lines.append(f"  换手率 {turnover:.2f}%")
        return "\n".join(lines)
    except Exception:
        return None


# ==================== 天气（wttr.in） ====================

_WEATHER_DESC = {
    "Sunny": "晴", "Clear": "晴", "Partly cloudy": "多云", "Cloudy": "阴",
    "Overcast": "阴", "Mist": "雾", "Fog": "雾", "Haze": "霾",
    "Smoke": "烟霾", "Light rain": "小雨", "Moderate rain": "中雨",
    "Heavy rain": "大雨", "Light rain shower": "阵雨", "Patchy rain nearby": "周边有零星降雨",
    "Thundery outbreaks in nearby": "附近有雷暴", "Light snow": "小雪",
    "Moderate snow": "中雪", "Heavy snow": "大雪", "Light drizzle": "毛毛雨",
    "Smoky haze": "烟霾", "Freezing drizzle": "冻毛毛雨",
}


def weather(city, day=0):
    """
    查城市天气。day=0 今天，1 明天，2 后天。
    用 wttr.in，支持中文城市名。返回文本描述；失败返回 None。
    """
    city = (city or "").strip()
    if not city:
        return None

    try:
        r = requests.get(
            f"https://wttr.in/{urllib.parse.quote(city)}?format=j1&lang=zh",
            headers={"User-Agent": "curl/8.0"},
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            return None
        d = r.json()

        cur = d["current_condition"][0]
        area = d["nearest_area"][0]["areaName"][0]["value"]
        days = d.get("weather") or []
        if not days:
            return None
        target = days[min(day, len(days) - 1)]

        desc_en = cur["weatherDesc"][0]["value"]
        desc = _WEATHER_DESC.get(desc_en, desc_en)

        label = ["今天", "明天", "后天"][min(day, 2)]
        lines = [f"{city}（{area}）{label}天气："]

        if day == 0:
            lines.append(f"  实时：{cur['temp_C']}°C，{desc}，湿度 {cur['humidity']}%，"
                         f"风速 {cur['windspeedKmph']}km/h，体感 {cur['FeelsLikeC']}°C")

        lines.append(f"  {label}温度：{target['mintempC']}°C ~ {target['maxtempC']}°C")

        # 降水概率：取当天各时段最大值
        hourly = target.get("hourly") or []
        if hourly:
            rain = max(int(h.get("chanceofrain", 0)) for h in hourly)
            lines.append(f"  降水概率：{rain}%")

        # 白天天气描述
        if hourly:
            noon = hourly[min(4, len(hourly) - 1)]
            d_en = noon["weatherDesc"][0]["value"]
            lines.append(f"  白天：{_WEATHER_DESC.get(d_en, d_en)}")

        return "\n".join(lines)
    except Exception:
        return None


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "今天北京天气"
    quote = stock_quote(q)
    if quote:
        print(quote)
        print()
    res = search(q, verbose=True)
    print(f"\n共 {len(res)} 条\n")
    print(format_for_model(q, res))
