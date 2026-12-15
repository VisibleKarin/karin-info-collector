"""手动扫描、审核、归档公示。扫描不下载附件；忽略状态只由显式操作恢复。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.message import Message
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urldefrag, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

HOME = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "依赖"))
_cache_root = None
_selected_site_ids = None
from bs4 import BeautifulSoup

ZONE = timezone(timedelta(hours=8))
FILE_EXT = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|zip|rar|7z|csv|txt|wps)(?:$|[?#])", re.I)
CLOUD = re.compile(r"(?:bhpan\.buaa\.edu\.cn|pan\.baidu\.com|yun\.baidu\.com|pan\.quark\.cn|aliyundrive\.com|alipan\.com|lanzou[a-z]*\.com|123pan\.com|123865\.com|pan\.xunlei\.com|cloud\.189\.cn|drive\.google\.com|1drv\.ms|sharepoint\.com|onedrive\.live\.com|weiyun\.com)", re.I)
URL_TEXT = re.compile(r"https?://[^\s<>\"'，。；、()（）【】\[\]]+", re.I)
# 页面上的下载量、点击量等计数：不参与内容指纹，避免自己下载一次就让公告被误判为“已更新”。
COUNTER_PATTERN = re.compile(r"(?:已下载|下载次数[:：]?|点击次数[:：]?|点击量[:：]?|浏览次数[:：]?|访问量[:：]?|浏览[:：]?)\s*[:：]?\s*\d+\s*次?")
_network_lock = threading.Lock()
_next_request = 0.0
# 404/410 连续达到这个轮数就判定为“已失效”：不再逐轮重试，避免整轮永远显示未完成。
# 恢复入口：流程.py restore <台账编号>（也兼容 12 位公告 ID；会把计数清零重新检查）。
DEAD_AFTER_ROUNDS = 3


def now():
    return datetime.now(ZONE).isoformat(timespec="seconds")


def digest(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(6):
        try:
            temp.replace(path)
            return
        except PermissionError:
            # Sync clients can temporarily deny replacement while allowing normal writes.
            if attempt < 5:
                time.sleep(0.25 * (attempt + 1))
    path.write_text(temp.read_text(encoding="utf-8"), encoding="utf-8")
    try:
        temp.unlink()
    except PermissionError:
        pass


def canonical(url):
    p = urlsplit(urldefrag(url)[0])
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, p.query, ""))


def config_path(name):
    return HOME / "配置" / name


DEFAULT_OPTIONS = {"reappear_copy": True, "attachment_signature": True, "lock_sheet": True}


def options():
    """采集选项：缺文件或不合法时按默认值，避免旧配置把新功能锁死。"""
    path = config_path("采集选项.json")
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError):
            data = {}
    return {**DEFAULT_OPTIONS, **{k: bool(v) for k, v in data.items() if k in DEFAULT_OPTIONS}}


def data_path(*parts):
    path = HOME / "数据"
    path.mkdir(parents=True, exist_ok=True)
    return path.joinpath(*parts)


def cache_path(name):
    path = _cache_root if _cache_root is not None else data_path("临时文件")
    path.mkdir(parents=True, exist_ok=True)
    return path / name


def save_state(conn, key, value):
    conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT OR REPLACE INTO app_state VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))
    conn.commit()


def load_state(conn, key, default=None):
    conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = conn.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def config():
    return json.loads(config_path("网站配置.json").read_text(encoding="utf-8-sig"))


def active_sites():
    return [site for site in config()['sites'] if site.get('enabled', True)
            and (_selected_site_ids is None or site['id'] in _selected_site_ids)]


@contextmanager
def site_scope(site_ids):
    """本次选择只留在内存中，结束或失败后恢复，不改写网站配置。"""
    global _selected_site_ids
    previous = _selected_site_ids
    _selected_site_ids = None if site_ids is None else set(site_ids)
    try:
        yield
    finally:
        _selected_site_ids = previous


def notice_in_scope(conn, notice_id):
    ids = enabled_ids()
    return any(row[0] in ids for row in conn.execute('SELECT site_id FROM locations WHERE notice_id=?', (notice_id,)))


def connect(path=None):
    """打开状态数据库；同步盘或杀毒软件短暂占用文件时自动重试，而不是直接失败。"""
    target = str(path or data_path("状态.sqlite3"))
    for attempt in range(6):
        try:
            return _connect_database(target)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if 'readonly' not in message and 'locked' not in message:
                raise
            if attempt == 5:
                raise RuntimeError('状态数据库被同步盘或杀毒软件短暂占用，等待约30秒仍未恢复；请稍后再运行。') from exc
            time.sleep(2 + 2 * attempt)


def _connect_database(target):
    conn = sqlite3.connect(target, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS notices(
        id TEXT PRIMARY KEY, url TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
        published TEXT, status TEXT NOT NULL DEFAULT 'pending',
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
        details_json TEXT, fingerprint TEXT, archived_fingerprint TEXT,
        approved_fingerprint TEXT, approval_at TEXT, archive_dir TEXT,
        detail_error TEXT, decision_note TEXT);
      CREATE TABLE IF NOT EXISTS locations(
        notice_id TEXT NOT NULL, site_id TEXT NOT NULL, page_url TEXT NOT NULL,
        position INTEGER NOT NULL, list_title TEXT, list_date TEXT,
        PRIMARY KEY(notice_id,site_id,page_url));
      CREATE TABLE IF NOT EXISTS decisions(
        id INTEGER PRIMARY KEY, notice_id TEXT NOT NULL, action TEXT NOT NULL,
        at TEXT NOT NULL, note TEXT);
      CREATE TABLE IF NOT EXISTS runs(
        id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
        summary_json TEXT);
      CREATE TABLE IF NOT EXISTS notice_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, notice_id TEXT NOT NULL,
        site_id TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT NOT NULL,
        at TEXT NOT NULL, detail TEXT);
      CREATE INDEX IF NOT EXISTS idx_events_notice ON notice_events(notice_id, at);
    """)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(locations)")}
    if "last_seen_run" not in columns:
        conn.execute("ALTER TABLE locations ADD COLUMN last_seen_run TEXT")
    if "active" not in columns:
        conn.execute("ALTER TABLE locations ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    notice_columns = {r[1] for r in conn.execute("PRAGMA table_info(notices)")}
    # 下线后又上线：不新建 notice（身份仍是 URL），但标记一次“重新上线”，
    # 让程序另存一份副本，并把这件事写进事件表以便回溯。
    if "reappear_pending" not in notice_columns:
        conn.execute("ALTER TABLE notices ADD COLUMN reappear_pending INTEGER NOT NULL DEFAULT 0")
    if "reappear_count" not in notice_columns:
        conn.execute("ALTER TABLE notices ADD COLUMN reappear_count INTEGER NOT NULL DEFAULT 0")
    # 附件基线单独存：正文指纹保持原口径，历史档案不会被误判成“内容更新”。
    if "archived_attachment_fingerprint" not in notice_columns:
        conn.execute("ALTER TABLE notices ADD COLUMN archived_attachment_fingerprint TEXT")
    # 连续 404/410 的轮数；达到阈值后把公告标成 dead，不再每轮重试。
    if "error_count" not in notice_columns:
        conn.execute("ALTER TABLE notices ADD COLUMN error_count INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    return conn


class ArchiveRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if CLOUD.search(newurl):
            raise ValueError("重定向目标为云盘，未进入：" + newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get(url, *, referer=None, retries=2, method="GET"):
    global _next_request
    cfg = config()
    if CLOUD.search(url):
        raise ValueError("云盘仅记录，不自动访问：" + url)
    for attempt in range(retries + 1):
        with _network_lock:
            delay = max(0, _next_request - time.monotonic())
            if delay:
                time.sleep(delay)
            _next_request = time.monotonic() + cfg["request_interval_seconds"]
        headers = {"User-Agent": "Mozilla/5.0 (compatible; LocalNoticeArchive/1.0)", "Cache-Control": "no-cache"}
        if referer:
            headers["Referer"] = referer
        try:
            with build_opener(ArchiveRedirectHandler()).open(Request(url, headers=headers, method=method), timeout=cfg["request_timeout_seconds"]) as r:
                return r.read(), dict(r.headers), r.url
        except Exception:
            if attempt == retries:
                raise
            print(f"这次访问没有成功，正在重试（{attempt+1}/{retries}）：{urlsplit(url).netloc}", flush=True)
            time.sleep(0.5 * (attempt + 1))


_signature_cache = {}


def explain_error(exc):
    """把网络异常翻成一句中文，并附上可执行的排查方向。解析类错误原样返回。"""
    if isinstance(exc, HTTPError):
        code = exc.code
        hint = {400: '请求被拒绝', 401: '需要登录', 403: '可能被拦截或需要登录，先用浏览器打开确认',
                404: '页面已删除或网址变了', 429: '访问太频繁被限流，稍后再试',
                500: '服务器内部错误，稍后重试', 502: '网关错误，稍后重试', 503: '服务暂不可用，稍后重试'}.get(code, '服务器返回异常')
        host = urlsplit(exc.url).netloc if getattr(exc, 'url', None) else ''
        return f'HTTP {code}（{hint}）{"：" + host if host else ""}'
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return 'HTTPS 证书校验失败（不要关闭证书检查；先看系统时间、代理或校园网是否劫持）'
        if isinstance(reason, socket.timeout) or 'timed out' in str(reason):
            return '连接超时（检查网络、代理设置，或网站是否限流）'
        if isinstance(reason, socket.gaierror):
            return '域名解析失败（DNS 或网络不可用）'
        if 'Connection refused' in str(reason):
            return '连接被拒绝（网站维护或网络策略拦截）'
        return f'网络错误：{reason}'
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return '连接超时（检查网络或代理）'
    if isinstance(exc, ssl.SSLError):
        return 'HTTPS 证书校验失败（不要关闭证书检查）'
    if isinstance(exc, ConnectionError):
        return '连接被重置（网络不稳定，稍后重试）'
    return str(exc)


def reachable(sites=None, timeout=None):
    """只取每个网站列表首页的一小段，快速判断网络和站点是否可达。

    全都不通时调用方可以跳过逐页重试，直接给出“网络不可用”的失败报告；
    只要有一个通，就按正常流程走（个别站点失败会在报告里单独列出）。
    """
    cfg = config()
    limit = timeout or min(float(cfg.get('request_timeout_seconds') or 10), 8.0)
    results = []
    for site in sites or active_sites():
        url = site['list_urls'][0]
        try:
            request = Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; LocalNoticeArchive/1.0)',
                                            'Range': 'bytes=0-2048'})
            with build_opener(ArchiveRedirectHandler()).open(request, timeout=limit) as response:
                response.read(2048)
                status = getattr(response, 'status', None) or response.getcode()
            results.append({'id': site['id'], 'name': site['name'], 'url': url, 'ok': True, 'status': status})
        except Exception as exc:
            results.append({'id': site['id'], 'name': site['name'], 'url': url, 'ok': False, 'error': explain_error(exc)})
    return results


def _guess_selector(node):
    name = node.name
    if node.get('id'):
        return f'{name}#{node["id"]}'
    classes = [c for c in (node.get('class') or []) if re.fullmatch(r'[A-Za-z0-9_-]+', c)]
    if classes:
        return f'{name}.' + '.'.join(classes)
    return name


def probe_page(url, timeout=None):
    """抓一个栏目页，猜出可用的 list_selector 和分页入口，供 AI 或人写站点配置。

    只读取、不写入任何状态；返回结构稳定的 JSON，字段见 公告采集/AI使用说明.md。
    """
    raw, headers, final_url = get(url, retries=0)
    soup = soup_of(raw)
    article = re.compile(r'/info/\d+/\d+\.html?$')
    samples, all_links, article_total = [], 0, 0
    for anchor in soup.find_all('a', href=True):
        all_links += 1
        link = canonical(urljoin(final_url, anchor['href']))
        if article.search(link):
            article_total += 1
            title = (anchor.get('title') or anchor.get_text(' ', strip=True))[:90]
            if len(samples) < 10:
                samples.append({'title': title, 'url': link})
    containers = []
    for node in soup.find_all(['ul', 'div', 'table', 'tbody']):
        count = sum(1 for anchor in node.find_all('a', href=True) if article.search(canonical(urljoin(final_url, anchor['href']))))
        if count >= 3:
            selector = _guess_selector(node)
            try:
                matches = len(soup.select(selector))
            except Exception:
                matches = 0
            total = len(node.find_all('a', href=True))
            containers.append({'selector': selector, 'article_links': count, 'total_links': total,
                               'focus': round(count / max(total, 1), 2), 'selectable': matches > 0,
                               'ambiguous': matches > 1})
    containers.sort(key=lambda item: (-item['article_links'], -item['focus']))
    pagination = []
    for anchor in soup.find_all('a', href=True):
        link = canonical(urljoin(final_url, anchor['href']))
        text = anchor.get_text(' ', strip=True)
        if re.search(r'(page|/)\d+\.htm', link) and ('页' in text or 'next' in link.lower() or '/1.htm' in link or '/2.htm' in link):
            if link not in pagination:
                pagination.append(link)
    dates = []
    for match in re.finditer(r'20\d{2}[年./-]\s*\d{1,2}[月./-]\s*\d{1,2}', soup.get_text(' ', strip=True)):
        text = match.group(0)
        if text not in dates:
            dates.append(text)
        if len(dates) >= 5:
            break
    charset = 'utf-8'
    match = re.search(br'charset\s*=\s*["\']?([a-zA-Z0-9_-]+)', raw[:4096], re.I)
    if match:
        charset = match.group(1).decode('ascii', 'ignore')
    return {'url': url, 'final_url': final_url, 'bytes': len(raw), 'charset': charset,
            'title': (soup.title.get_text(strip=True) if soup.title else '')[:120],
            'anchors': all_links, 'article_links': article_total, 'containers': containers[:5],
            'samples': samples, 'pagination': pagination[:8], 'dates': dates,
            'pagination_note': '只列出页面里直接出现的分页链接；若栏目按 /2.htm 这类编号翻页但没有可识别的链接，需要配置 pagination_selector 或 pagination_url_pattern',
            'cloud_links': sum(1 for anchor in soup.find_all('a', href=True) if CLOUD.search(str(anchor.get('href'))))}


def attachment_signature(url, referer=None):
    """用 HEAD 取附件的大小、修改时间和 ETag，用来发现“链接没变、文件被换掉”。

    只发 HEAD，不下载正文；服务器不给任何可用头时返回 None，该附件就不参与指纹。
    失败结果也缓存，避免同一轮对同一附件反复重试拖慢扫描。
    """
    if url in _signature_cache:
        return _signature_cache[url]
    signature = None
    try:
        _, headers, _ = get(url, referer=referer, retries=0, method="HEAD")
        picked = {k.lower(): v for k, v in headers.items()}
        values = {"length": picked.get("content-length"), "last_modified": picked.get("last-modified"), "etag": picked.get("etag")}
        if any(values.values()):
            signature = {"url": url, **values}
    except Exception:
        signature = None
    _signature_cache[url] = signature
    return signature


def soup_of(raw):
    # VSB sites declare UTF-8; detect a declared legacy encoding if a future site needs it.
    match = re.search(br'charset\s*=\s*["\']?([a-zA-Z0-9_-]+)', raw[:4096], re.I)
    encoding = match.group(1).decode("ascii") if match else "utf-8"
    return BeautifulSoup(raw.decode(encoding, errors="replace"), "html.parser")


def parse_date(text):
    match = re.search(r"(?<!\d)(20\d{2})[年./-]\s*(\d{1,2})[月./-]\s*(\d{1,2})", text)
    if not match:
        return None
    try:
        return datetime(*(int(s) for s in match.groups())).date().isoformat()
    except ValueError:
        return None


def parse_listing(raw, page_url, site):
    soup = soup_of(raw)
    container = soup.select_one(site["list_selector"])
    if not container:
        raise ValueError("栏目结构不匹配，缺少 " + site["list_selector"])
    items = []
    for row in container.select(site.get("row_selector", "li")):
        anchor = row.select_one(site.get("link_selector", "a[href]"))
        if not anchor:
            continue
        url = canonical(urljoin(page_url, anchor["href"]))
        if not re.match(r"https?://", url) or not re.search(site.get("article_url_pattern", r"/info/\d+/\d+\.html?$"), url):
            continue
        title_node = row.select_one(site.get("title_selector")) if site.get("title_selector") else anchor
        title = anchor.get("title") or (title_node or anchor).get_text(" ", strip=True)
        date_node = row.select_one(".time")
        if date_node and date_node.find("h6") and date_node.find("h3"):
            published = parse_date(date_node.find("h6").get_text(strip=True) + "-" + date_node.find("h3").get_text(strip=True))
        else:
            date_node = row.select_one(site["date_selector"]) if site.get("date_selector") else row
            published = parse_date(date_node.get_text(" ", strip=True)) if date_node else None
        items.append({"url": url, "title": title, "published": published, "position": len(items) + 1})
    if not items:
        # An unexpected empty listing must never be reported as 'no new notices'.
        raise ValueError("未识别到任何公告，需人工检查栏目")
    stems = [(urlsplit(u).netloc, urlsplit(u).path.rsplit(".", 1)[0]) for u in site["list_urls"]]
    pages = set()
    for a in soup.select(site.get("pagination_selector", ".p_pages a[href], .pagebar a[href]")):
        link = canonical(urljoin(page_url, a["href"]))
        p = urlsplit(link)
        custom_pattern = site.get("pagination_url_pattern")
        if (custom_pattern and re.search(custom_pattern, link)) or (not custom_pattern and any(p.netloc == host and (p.path == stem + ".htm" or re.fullmatch(re.escape(stem) + r"/\d+\.htm", p.path)) for host, stem in stems)):
            pages.add(link)
    return items, sorted(pages)


def classify_link(url, text=""):
    if CLOUD.search(url):
        return "cloud"
    if "download.jsp" in url.lower() or FILE_EXT.search(url) or FILE_EXT.search(text):
        return "attachment"
    return "link"


def parse_detail(raw, url, site, previous_signatures=None):
    soup = soup_of(raw)
    meta = soup.find("meta", attrs={"name": re.compile(r"^ArticleTitle$", re.I)})
    title = meta.get("content", "") if meta else (soup.title.get_text(strip=True) if soup.title else "")
    for suffix in site.get("title_suffixes", []):
        title = title.removesuffix(suffix)
    body = next((soup.select_one(s) for s in site["content_selectors"] if soup.select_one(s)), None)
    if not body:
        raise ValueError("未识别正文；可能是页面改版、登录页或访问异常")
    # VSB embeds whole PDF notices via this known viewer initializer. Parse its
    # literal arguments as data; never execute page JavaScript to discover files.
    embedded_files, embedded_images = [], []
    for script in body.select('script'):
        source = script.string or script.get_text()
        for match in re.finditer(r'''showVsbpdfIframe\(\s*(["'])(.*?)\1''', source, re.S):
            link = canonical(urljoin(url, match.group(2)))
            if classify_link(link) == 'attachment': embedded_files.append(link)
        match = re.search(r'vsb_pdf_image_data\s*=\s*(\[[^\]]*\])', source, re.S)
        if match:
            try: image_paths = json.loads(match.group(1))
            except (ValueError, TypeError): image_paths = []
            embedded_images.extend(urljoin(url, p) for p in image_paths if isinstance(p, str))
    for element in body.select('iframe[src],embed[src],object[data]'):
        link = canonical(urljoin(url, element.get('src') or element.get('data')))
        if classify_link(link) == 'attachment': embedded_files.append(link)
    for node in body.select("script, style"):
        node.decompose()
    text = body.get_text("\n", strip=True)
    text_is_placeholder = not bool(text)
    # VSB attachment lists often sit outside .v_news_content, inside its form.
    form = body.find_parent("form")
    scope = form or body.parent
    links = {}
    for a in scope.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        link = canonical(urljoin(url, href))
        if not link.startswith(("http://", "https://")):
            continue
        label = a.get_text(" ", strip=True) or a.get("title", "") or unquote(urlsplit(link).path.rsplit("/", 1)[-1])
        kind = classify_link(link, label)
        # Preserve body hyperlinks; outside body only include file/cloud links.
        if a not in body.descendants and kind == "link":
            continue
        links[link] = {"url": link, "text": label, "kind": kind}
    for match in URL_TEXT.finditer(text):
        link = canonical(match.group(0).rstrip(").,;:"))
        if link not in links:
            links[link] = {"url": link, "text": "正文中的网址", "kind": classify_link(link)}
    for link in embedded_files:
        links.setdefault(link, {'url':link, 'text':'正文嵌入文档_' + unquote(urlsplit(link).path.rsplit('/', 1)[-1]), 'kind':'attachment'})
    assets = []
    for img in body.find_all("img", src=True):
        image_url = urljoin(url, img["src"])
        if image_url.startswith(("http://", "https://")):
            assets.append({"url": image_url, "alt": img.get("alt", "")})
    for image_url in embedded_images:
        if image_url.startswith(('http://', 'https://')) and not any(a['url'] == image_url for a in assets):
            assets.append({'url':image_url, 'alt':'正文嵌入PDF的预览页'})
    attachments = [v for v in links.values() if v["kind"] == "attachment"]
    other_links = [v for v in links.values() if v["kind"] != "attachment"]
    # 附件的 URL 没变但服务器换了文件，只看链接是发现不了的；补一层 HEAD 探测。
    # 拿不到可用头时沿用上一轮记录，避免“有时成功有时失败”把指纹搅乱。
    signatures = []
    if options()["attachment_signature"]:
        previous = {s.get("url"): s for s in (previous_signatures or []) if isinstance(s, dict) and s.get("url")}
        for item in attachments:
            signature = attachment_signature(item["url"], referer=url) or previous.get(item["url"]) or {"url": item["url"], "unknown": True}
            signatures.append(signature)
    if not text:
        if not attachments and not assets: raise ValueError('正文为空且未发现附件或正文图片')
        text = '【归档说明】原网页正文无可提取文字，内容以正文图片或嵌入文档展示，请查看全页截图及直接附件。'
    # 指纹只反映正文、附件和链接本身：下载次数、点击量这类计数每跑一次就会变，必须剔除，否则每次都被误判成“内容更新”。
    stable_text = re.sub(r"\s+", " ", COUNTER_PATTERN.sub("", text))
    # 正文指纹保持原有口径不变：老档案存的就是这个值，改口径会把全部历史公告误判成“内容更新”。
    fingerprint = digest(json.dumps({"text": stable_text, "links": sorted(links), "images": assets}, ensure_ascii=False, sort_keys=True))
    # 附件单独一份基线：只用来发现“链接没变、文件被换”，与正文指纹分开比较。
    attachment_fingerprint = digest(json.dumps(signatures, ensure_ascii=False, sort_keys=True)) if signatures else None
    return {"title": title, "body_text": text, "attachments": attachments, "links": other_links,
            "images": assets, "attachment_signatures": signatures, "attachment_fingerprint": attachment_fingerprint,
            "body_dates": sorted(set(re.findall(r"20\d{2}年\d{1,2}月\d{1,2}日", re.sub(r"\s+", "", text)))),
            "body_text_is_placeholder": text_is_placeholder, "fingerprint": fingerprint, "inspected_at": now()}


def site_for_notice(conn, notice_id):
    ids = {r[0] for r in conn.execute("SELECT site_id FROM locations WHERE notice_id=?", (notice_id,))}
    return next(s for s in [*active_sites(), *config()['sites']] if s['id'] in ids)


def inspect_one(row, site):
    raw, headers, final_url = get(row["url"])
    previous = None
    try:
        previous = (json.loads(row["details_json"]) or {}).get("attachment_signatures")
    except (KeyError, TypeError, ValueError):
        previous = None
    detail = parse_detail(raw, final_url, site, previous_signatures=previous)
    detail["source_url"] = row["url"]
    detail["final_url"] = final_url
    cache_path(row["id"] + ".html").write_bytes(raw)
    return detail


def update_detail(conn, row, detail):
    status = row["status"]
    try:
        baseline = row["archived_attachment_fingerprint"]
    except (IndexError, KeyError):
        baseline = None
    body_changed = bool(row["archived_fingerprint"]) and row["archived_fingerprint"] != detail["fingerprint"]
    attachment_changed = bool(baseline) and baseline != detail.get("attachment_fingerprint")
    if status == "archived" and (body_changed or attachment_changed):
        status = "pending_update"
    if status == "selected" and row["approved_fingerprint"] != detail["fingerprint"]:
        status = "pending_update" if row["archive_dir"] else "pending"
    # 老档案没有附件基线时先回填，避免把“基线为空”当成一次变化。
    if status == "archived" and not baseline and detail.get("attachment_fingerprint"):
        conn.execute("UPDATE notices SET archived_attachment_fingerprint=? WHERE id=?", (detail["attachment_fingerprint"], row["id"]))
    # Ignored items remain ignored even if content later changes.
    conn.execute("UPDATE notices SET title=?,details_json=?,fingerprint=?,detail_error=NULL,error_count=0,status=? WHERE id=?",
                 (detail["title"] or row["title"], json.dumps(detail, ensure_ascii=False), detail["fingerprint"], status, row["id"]))
    conn.commit()


def retry_state(exc, previous_count):
    """只有 404/410 才算永久失效：返回（连续失败轮数，是否达到失效阈值）。"""
    if isinstance(exc, HTTPError) and exc.code in (404, 410):
        count = (previous_count or 0) + 1
        return count, count >= DEAD_AFTER_ROUNDS
    return 0, False


def record_detail_error(conn, row, exc):
    """记录单篇正文的访问失败；404/410 连续达到阈值后标成 dead，不再自动重试。"""
    message = explain_error(exc)
    try:
        previous = row["error_count"] or 0
    except (KeyError, IndexError):
        previous = 0
    count, dead = retry_state(exc, previous)
    if dead:
        message += f"（连续{count}轮访问不到，已标记失效，不再自动重试；恢复用 restore 台账编号，或公告 ID {row['id']}）"
        conn.execute("UPDATE notices SET detail_error=?,error_count=?,status='dead' WHERE id=?", (message, count, row["id"]))
    else:
        conn.execute("UPDATE notices SET detail_error=?,error_count=? WHERE id=?", (message, count, row["id"]))
    conn.commit()
    return {"id": row["id"], "url": row["url"], "error": message, "dead": dead, "count": count}


def inspect_rows(conn, rows):
    errors = []
    if rows:
        print(f"接下来逐篇检查{len(rows)}篇正文，看看内容有没有变化，以及有哪些附件和链接。", flush=True)
    else:
        print('这些网站目前没有需要检查的正文。', flush=True)
    with ThreadPoolExecutor(max_workers=config()["detail_workers"]) as pool:
        futures = {pool.submit(inspect_one, dict(row), site_for_notice(conn, row["id"])): dict(row) for row in rows}
        for n, future in enumerate(as_completed(futures), 1):
            row = futures[future]
            try:
                update_detail(conn, row, future.result())
            except Exception as exc:
                error = record_detail_error(conn, row, exc)
                if error["dead"]:
                    print(f"有一篇正文连续{error['count']}轮打不开（{error['error']}）：{row['title']}。已标记失效，后续不再自动重试。", flush=True)
                else:
                    errors.append(error)
                    print(f"有一篇正文暂时打不开：{row['title']}。已记下原因，其他公告继续检查。", flush=True)
            if n % 25 == 0 or n == len(futures):
                print(f"正文已看完{n}/{len(futures)}篇；" + (f"其中{len(errors)}篇访问未完成，会在报告里说明。" if errors else '目前都能正常读取。'), flush=True)
    return errors


def enabled_ids():
    return [s['id'] for s in active_sites()]


def visible_rows(conn, statuses=("pending", "pending_update", "selected")):
    active = enabled_ids()
    if not active:
        return []
    return conn.execute("SELECT DISTINCT n.* FROM notices n JOIN locations l ON n.id=l.notice_id WHERE l.active=1 AND n.status IN (" + ",".join("?" * len(statuses)) + ") AND l.site_id IN (" + ",".join("?" * len(active)) + ") ORDER BY COALESCE(n.published,'') DESC,n.title", (*statuses, *active)).fetchall()


def public_item(row, conn):
    detail = json.loads(row["details_json"]) if row["details_json"] else {}
    sites = sorted({r[0] for r in conn.execute("SELECT site_id FROM locations WHERE notice_id=?", (row["id"],))})
    return {"id": row["id"], "title": row["title"], "date": row["published"], "url": row["url"],
            "status": row["status"], "sites": sites, "attachments": detail.get("attachments"),
            "links": detail.get("links"), "body_image_count": len(detail.get("images", [])),
            "detail_error": row["detail_error"], "archive_dir": row["archive_dir"]}


def latest_items(conn, include_ignored=False):
    result = []
    for site in active_sites():
        ignored_clause = "" if include_ignored else " AND n.status!='ignored'"
        rows = conn.execute("SELECT DISTINCT n.* FROM notices n JOIN locations l ON n.id=l.notice_id WHERE l.active=1 AND l.site_id=? AND n.published IS NOT NULL" + ignored_clause + " ORDER BY n.published DESC", (site["id"],)).fetchall()
        newest = rows[0]["published"] if rows else None
        result.append({"site": site["id"], "name": site["name"], "date": newest,
                       "items": [public_item(r, conn) for r in rows if r["published"] == newest]})
    return result


def export_report(conn, run_id, scan_summary=None):
    from 流程 import report
    return report(conn, run_id, scan_summary)


def record_active_changes(conn, site, run_id, before_active, summary):
    """对比本轮前后的在线状态，写下线/上线事件。

    重新上线不改变公告身份（仍是同一个网址、同一条 notice），但会：
    1. 在 notice_events 里留一条 online 记录，报告里能看到；
    2. 如果它此前已归档，标记 reappear_pending，让采集流程另存一份副本；
    3. 如果它此前被忽略，只记录、不自动恢复——是否重新采集仍由用户决定。
    """
    after_active = {}
    for record in conn.execute("SELECT notice_id, active FROM locations WHERE site_id=?", (site["id"],)):
        after_active[record["notice_id"]] = max(after_active.get(record["notice_id"], 0), record["active"] or 0)
    events = {"online": [], "offline": []}
    copy_wanted = options()["reappear_copy"]
    for notice_id, previous in before_active.items():
        current = after_active.get(notice_id, previous)
        if previous == current:
            continue
        event = "online" if current else "offline"
        row = conn.execute("SELECT title, status, archive_dir FROM notices WHERE id=?", (notice_id,)).fetchone()
        title = row["title"] if row else notice_id
        conn.execute("INSERT INTO notice_events(notice_id,site_id,event,run_id,at,detail) VALUES(?,?,?,?,?,?)",
                     (notice_id, site["id"], event, run_id, now(), json.dumps({"title": title, "status": row["status"] if row else None}, ensure_ascii=False)))
        entry = {"id": notice_id, "site": site["name"], "site_id": site["id"], "title": title, "status": row["status"] if row else None, "copy": False}
        if event == "online" and row and row["status"] == "archived" and row["archive_dir"] and copy_wanted:
            conn.execute("UPDATE notices SET reappear_pending=1, reappear_count=reappear_count+1 WHERE id=?", (notice_id,))
            entry["copy"] = True
        events[event].append(entry)
    conn.commit()
    summary.setdefault("reactivated", []).extend(events["online"])
    summary.setdefault("deactivated", []).extend(events["offline"])
    return events


def scan(conn, index_only=False):
    run_id = datetime.now(ZONE).strftime("%Y%m%d_%H%M%S_%f")
    conn.execute("INSERT INTO runs(id,started_at) VALUES(?,?)", (run_id, now()))
    conn.commit()
    summary = {"sites": [], "detail_errors": [], "complete": True, "new_notice_ids": []}
    sites = active_sites()
    for site_number, site in enumerate(sites, 1):
        print(f"\n开始看{site['name']}（第{site_number}/{len(sites)}个网站）。我会把它的栏目和分页都翻一遍。", flush=True)
        queue = list(site["list_urls"])
        visited, seen = set(), set()
        stats = {"id": site["id"], "name": site["name"], "pages": 0, "notices": 0, "new": 0, "complete": True, "errors": [], "page_urls":[]}
        # 必须在开始翻页前取快照：翻页时 locations 会被改写，事后再查就分不出“原来在线”。
        before_active = {}
        for record in conn.execute("SELECT notice_id, active FROM locations WHERE site_id=?", (site["id"],)):
            before_active[record["notice_id"]] = max(before_active.get(record["notice_id"], 0), record["active"] or 0)
        while queue:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            if len(visited) > config()["max_pages_per_site"]:
                stats["errors"].append({"url": url, "error": "达到分页保护上限，扫描不完整；请调整配置"})
                stats["complete"] = False
                break
            try:
                raw, headers, final_url = get(url)
                entries, pages = parse_listing(raw, final_url, site)
                cache_name = digest(url)[:20] + ".html"
                cache_path(cache_name).write_bytes(raw)
                queue.extend(p for p in pages if p not in visited and p not in queue)
                stats["pages"] += 1
                stats['page_urls'].append(url)
                if stats['pages'] == 1 or stats['pages'] % 5 == 0:
                    print(f"  已打开第{stats['pages']}页，正在查找公告和后面的分页……", flush=True)
                for entry in entries:
                    notice_id = digest(entry["url"])[:12]
                    existing = conn.execute("SELECT id FROM notices WHERE url=?", (entry["url"],)).fetchone()
                    if not existing:
                        conn.execute("INSERT INTO notices(id,url,title,published,first_seen,last_seen) VALUES(?,?,?,?,?,?)", (notice_id, entry["url"], entry["title"], entry["published"], now(), now()))
                        stats["new"] += 1
                        summary["new_notice_ids"].append(notice_id)
                    else:
                        conn.execute("UPDATE notices SET last_seen=?,published=COALESCE(?,published) WHERE id=?", (now(), entry["published"], notice_id))
                    conn.execute("INSERT OR REPLACE INTO locations(notice_id,site_id,page_url,position,list_title,list_date,last_seen_run,active) VALUES(?,?,?,?,?,?,?,1)", (notice_id, site["id"], url, entry["position"], entry["title"], entry["published"], run_id))
                    seen.add(notice_id)
                conn.commit()
            except Exception as exc:
                stats["complete"] = False
                stats["errors"].append({"url": url, "error": explain_error(exc)})
                print('  这一页暂时没能读到，已记下原因，继续检查其他页面。', flush=True)
        stats["notices"] = len(seen)
        stats['columns'] = []
        for root_url in site['list_urls']:
            root = urlsplit(root_url); stem = root.path.rsplit('.',1)[0]
            column_pages = [u for u in stats['page_urls'] if urlsplit(u).netloc == root.netloc and (urlsplit(u).path == root.path or re.fullmatch(re.escape(stem)+r'/\d+\.htm',urlsplit(u).path))]
            column_ids = {r[0] for r in conn.execute('SELECT notice_id,page_url FROM locations WHERE site_id=? AND last_seen_run=?',(site['id'],run_id)) if r[1] in column_pages}
            stats['columns'].append({'url':root_url,'label':site.get('column_labels',{}).get(root_url,root_url),'pages':len(column_pages),'notices':len(column_ids)})
        if stats["complete"]:
            conn.execute("UPDATE locations SET active=CASE WHEN last_seen_run=? THEN 1 ELSE 0 END WHERE site_id=?", (run_id, site["id"]))
            conn.commit()
            record_active_changes(conn, site, run_id, before_active, summary)
        summary["sites"].append(stats)
        summary["complete"] = summary["complete"] and stats["complete"]
        print(f"{site['name']}的列表检查结束：读到{stats['pages']}页、{stats['notices']}个公告网址，其中{stats['new']}个网址是首次发现。" + ('' if stats['complete'] else '有页面访问失败，这个网站尚未查全。'), flush=True)
    if not index_only:
        rows = visible_rows(conn, ("pending", "pending_update", "selected", "archived"))
        summary["detail_errors"] = inspect_rows(conn, rows)
        summary['complete'] = summary['complete'] and not summary['detail_errors']
    report = export_report(conn, run_id, summary)
    conn.execute("UPDATE runs SET finished_at=?,summary_json=? WHERE id=?", (now(), json.dumps(summary, ensure_ascii=False), run_id))
    conn.commit()
    print('列表和正文检查告一段落，接下来合并重复公告，再按分类规则决定哪些需要保存。', flush=True)
    return report


def resolve(conn, tokens):
    result = []
    for token in tokens:
        token = str(token).strip()
        if not token:
            continue
        # 台账编号是日常使用的短编号；一组公告可能对应多条 notices，整组返回。
        if token.isdigit():
            try:
                record = conn.execute("SELECT key FROM ledger WHERE no=?", (int(token),)).fetchone()
            except sqlite3.OperationalError:
                record = None
            if record:
                if record["key"].startswith("g:"):
                    rows = conn.execute("SELECT * FROM notices WHERE group_id=?", (record["key"][2:],)).fetchall()
                    if rows:
                        result.extend(rows)
                        continue
                raise ValueError(f"台账编号 {token} 是手工目录或没有对应公告；请使用公告的台账编号或 12 位公告 ID")
        rows = conn.execute("SELECT * FROM notices WHERE id=? OR url=? OR title=?", (token, token, token)).fetchall()
        if len(rows) != 1:
            raise ValueError(f"项目不唯一或不存在：{token}；请使用台账编号或清单中的 12 位公告 ID")
        result.append(rows[0])
    return result


def decide(conn, action, rows, note="用户选择"):
    # Validate the entire selection before writing any decision.
    for row in rows:
        if action == "select" and (not row["details_json"] or row["detail_error"]):
            raise ValueError("选择采集前需先确认附件和链接：" + row["id"])
        if action == "select" and row["status"] == "ignored":
            raise ValueError("忽略项必须显式恢复后才能重新选择：" + row["id"])
    for row in rows:
        status = {"select": "selected", "ignore": "ignored", "restore": "pending"}[action]
        conn.execute("UPDATE notices SET status=?,decision_note=?,approval_at=?,approved_fingerprint=? WHERE id=?", (status, note, now() if action == "select" else None, row["fingerprint"] if action == "select" else None, row["id"]))
        if action == "restore":
            # 恢复同时清掉死链计数，让下一篇正文重新检查；仍打不开会重新累计。
            conn.execute("UPDATE notices SET detail_error=NULL,error_count=0 WHERE id=?", (row["id"],))
        conn.execute("INSERT INTO decisions(notice_id,action,at,note) VALUES(?,?,?,?)", (row["id"], action, now(), note))
    conn.commit()


def safe_name(text, max_length=95):
    """清理非法字符并按长度截断；截断时保留扩展名，避免文件打不开。"""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(text or "")).rstrip(" .")
    if not text:
        return "未命名"
    stem, dot, suffix = text.rpartition(".")
    if dot and 0 < len(suffix) <= 8 and stem:
        return stem[:max(max_length - len(suffix) - 1, 20)].rstrip(" .") + "." + suffix
    return text[:max_length].rstrip(" .") or "未命名"


def import_existing(conn):
    """Import only archives with exact URLs and matching recorded file hashes."""
    imported, errors = [], []
    for directory in HOME.parent.iterdir():
        if not directory.is_dir() or directory == HOME:
            continue
        for record_path in directory.rglob("采集记录.json"):
            try:
                record = json.loads(record_path.read_text(encoding="utf-8-sig"))
                url = record.get("source_url")
                row = conn.execute("SELECT * FROM notices WHERE url=?", (url,)).fetchone()
                if not row or row["status"] not in ("pending", "pending_update"):
                    continue
                folder = record_path.parent
                if record.get("complete") is False:
                    continue
                if not record.get("files") or not (folder / "网页原始源码.html").is_file():
                    continue
                for item in record["files"]:
                    file = (folder / item["filename"]).resolve()
                    if folder.resolve() not in file.parents or not file.is_file() or digest(file.read_bytes()) != item["sha256"]:
                        raise ValueError("已有档案校验失败：" + item["filename"])
                if not any(f.name.startswith("网页全页截图.") for f in folder.iterdir()):
                    continue
                detail = parse_detail((folder / "网页原始源码.html").read_bytes(), url, site_for_notice(conn, row["id"]))
                status = "archived" if row["fingerprint"] == detail["fingerprint"] else "pending_update"
                conn.execute("UPDATE notices SET status=?,archived_fingerprint=?,archive_dir=? WHERE id=?", (status, detail["fingerprint"], str(folder), row["id"]))
                conn.execute("INSERT INTO decisions(notice_id,action,at,note) VALUES(?,?,?,?)", (row["id"], "import_existing", now(), "按来源网址及文件校验值识别已有采集档案"))
                conn.commit()
                imported.append({"id": row["id"], "status": status, "directory": str(folder)})
            except Exception as exc:
                errors.append({"record": str(record_path), "error": str(exc)})
    print(json.dumps({"imported": imported, "errors": errors}, ensure_ascii=False, indent=2))
    return imported


def attachment_filename(link, headers):
    disposition = headers.get("Content-Disposition", headers.get("content-disposition", ""))
    msg = Message()
    msg["Content-Disposition"] = disposition
    filename = msg.get_filename()
    if not filename:
        filename = link["text"] if FILE_EXT.search(link["text"]) else unquote(urlsplit(link["url"]).path.rsplit("/", 1)[-1])
    # 有的站点把中文附件名按 URL 编码原样写进 Content-Disposition；不还原就会被当成超长英文名截断，扩展名也一起丢掉。
    if re.search(r"%[0-9A-Fa-f]{2}", filename):
        filename = unquote(filename, errors="replace") or filename
    if not FILE_EXT.search(filename):
        # 文件名本身丢了扩展名时，从链接文字、链接地址或返回类型里补回来，保证能直接双击打开。
        for source in (link.get("text") or "", urlsplit(link["url"]).path):
            match = FILE_EXT.search(source)
            if match:
                filename += "." + match.group(1).lower()
                break
        else:
            guessed = {"application/pdf":"pdf", "application/msword":"doc", "application/vnd.ms-excel":"xls",
                       "application/zip":"zip"}.get(headers.get("Content-Type", "").split(";")[0].strip().lower())
            if guessed:
                filename += "." + guessed
    return safe_name(filename, 115)


def download_attachment(link, referer, directory):
    if link["kind"] != "attachment" or CLOUD.search(link["url"]):
        raise ValueError("拒绝把云盘或普通正文链接作为附件下载")
    raw, headers, final_url = get(link["url"], referer=referer)
    if CLOUD.search(final_url):
        raise ValueError("附件被重定向到云盘，已停止")
    filename = attachment_filename(link, headers)
    content_type = headers.get("Content-Type", headers.get("content-type", "")).lower()
    if not raw or "text/html" in content_type or raw.lstrip()[:40].lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("下载结果为空或为网页，可能需要登录/人工处理")
    if filename.lower().endswith(".pdf") and not raw.startswith(b"%PDF-"):
        raise ValueError("PDF文件头校验失败")
    path = directory / filename
    if path.exists() and digest(path.read_bytes()) != digest(raw) and not same_office_content(path.read_bytes(), raw):
        path = path.with_name(path.stem + "_" + digest(link["url"])[:8] + path.suffix)
    path.write_bytes(raw)
    return {"filename": path.name, "source_url": link["url"], "final_url": final_url, "bytes": len(raw), "sha256": digest(raw)}


def same_office_content(left, right):
    """Office 文件每次由服务器生成时压缩时间和部分元数据会变，实质内容相同就不算新版本。"""
    if not (left.startswith(b"PK") and right.startswith(b"PK")):
        return False
    def members(raw):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            return sorted((i.filename, i.CRC, i.file_size) for i in archive.infolist() if not i.is_dir())
    try:
        return members(left) == members(right)
    except Exception:
        return False


def screenshot(jobs):
    from 运行支持 import discover_runtime
    runtime = discover_runtime(HOME)
    node = runtime['node']
    manifest = cache_path("截图任务.json")
    write_json(manifest, {"runtime": runtime, "jobs": jobs})
    result = subprocess.run([node, str(Path(__file__).resolve().parent / "截图.cjs"), str(manifest)], capture_output=True, text=True, encoding="utf-8", timeout=180 * max(len(jobs), 1))
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    return json.loads(result.stdout)


def collect(conn, rows):
    jobs, pending = [], []
    for row in rows:
        if row["status"] != "selected":
            raise ValueError("仅能采集已明确选择的项目：" + row["id"])
    for row in rows:
        detail = inspect_one(dict(row), site_for_notice(conn, row["id"]))
        if detail["fingerprint"] != row["approved_fingerprint"]:
            update_detail(conn, row, detail)
            print("内容已变化，需要重新选择：" + row["id"], flush=True)
            continue
        site = site_for_notice(conn, row["id"])
        prefix = row["published"][2:].replace("-", "") if row["published"] else "日期待核"
        base = HOME.parent / safe_name(prefix + " " + site["name"].split("（")[0] + " " + row["title"], 115)
        # Every attempt gets its own directory: failures cannot silently overwrite earlier evidence.
        folder = base / (datetime.now(ZONE).strftime("采集_%Y%m%d_%H%M%S") + "_" + row["id"][:6])
        folder.mkdir(parents=True, exist_ok=False)
        shutil.copyfile(HOME / "缓存" / (row["id"] + ".html"), folder / "网页原始源码.html")
        (folder / "正文.txt").write_text(detail["body_text"], encoding="utf-8-sig")
        (folder / "来源网页.url").write_text("[InternetShortcut]\nURL=" + row["url"] + "\n", encoding="utf-8")
        write_json(folder / "附件与链接.json", {"attachments": detail["attachments"], "links": detail["links"], "images": detail["images"], "cloud_policy": "仅记录，不进入云盘，不自动下载正文链接"})
        downloads, errors = [], []
        for link in detail["attachments"]:
            try:
                downloads.append(download_attachment(link, row["url"], folder))
            except Exception as exc:
                errors.append({"url": link["url"], "error": explain_error(exc)})
        jobs.append({"id": row["id"], "url": row["url"], "path": str(folder / "网页全页截图.png"), "expectedTitle": detail["title"]})
        pending.append((row, detail, folder, downloads, errors))
    try:
        screenshot_results = screenshot(jobs) if jobs else []
    except Exception as exc:
        screenshot_results = [{"id": job["id"], "error": str(exc)} for job in jobs]
    result_map = {r["id"]: r for r in screenshot_results}
    results = []
    for row, detail, folder, downloads, errors in pending:
        shot = result_map.get(row["id"], {"error": "截图工具未返回结果"})
        if shot.get("error"):
            errors.append({"step": "screenshot", "error": shot["error"]})
        files = [{"filename": f.name, "bytes": f.stat().st_size, "sha256": digest(f.read_bytes())} for f in sorted(folder.iterdir()) if f.is_file()]
        record = {"schema_version": 1, "notice_id": row["id"], "title": row["title"], "source_url": row["url"], "published_on_list": row["published"], "body_dates": detail["body_dates"], "collected_at": now(), "fingerprint": detail["fingerprint"], "complete": not errors, "downloads": downloads, "screenshot": shot, "errors": errors, "files": files, "notes": ["原始HTML仍包含在线资源引用；离线查看使用全页截图。", "云盘和正文链接只记录，不自动进入或递归采集。"]}
        write_json(folder / "采集记录.json", record)
        if not errors:
            conn.execute("UPDATE notices SET status='archived',archived_fingerprint=?,archive_dir=? WHERE id=?", (detail["fingerprint"], str(folder), row["id"]))
        else:
            # Keep it selected for a retry; never hide a partial archive as complete.
            conn.execute("UPDATE notices SET archive_dir=? WHERE id=?", (str(folder), row["id"]))
        conn.commit()
        results.append({"id": row["id"], "title": row["title"], "complete": not errors, "attachments": len(downloads), "links_recorded": len(detail["links"]), "directory": str(folder), "errors": errors})
    print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scan_p = sub.add_parser("scan", help="遍历所有分页并生成附件/链接待选清单；不下载附件")
    scan_p.add_argument("--index-only", action="store_true", help="仅索引，用于诊断；附件状态保留为未确认")
    list_p = sub.add_parser("list", help="查看待选项目")
    list_p.add_argument("--ignored", action="store_true", help="仅在用户主动要求时查看忽略项")
    list_p.add_argument("--since", help="仅过滤显示，不更改历史项目状态")
    inspect_p = sub.add_parser("inspect", help="检查指定公告或全部待选公告的附件和链接")
    inspect_p.add_argument("ids", nargs="*")
    latest_p = sub.add_parser("latest", help="按日期查找各站最新公告，并保留并列项；默认隐藏忽略项")
    latest_p.add_argument("--include-ignored", action="store_true", help="仅在用户主动要求时包含忽略项")
    for action in ("select", "ignore", "restore", "collect"):
        action_p = sub.add_parser(action)
        action_p.add_argument("ids", nargs="+")
    sub.add_parser("sites", help="查看可扩展的网站配置")
    sub.add_parser("import-existing", help="按来源网址和校验值登记已保存的档案")
    sub.add_parser("report", help="刷新最新待选清单")
    args = parser.parse_args(argv)
    for directory in ("缓存", "运行记录"):
        (HOME / directory).mkdir(exist_ok=True)
    conn = connect()
    try:
        if args.command == "scan":
            scan(conn, args.index_only)
        elif args.command == "sites":
            print(json.dumps(config(), ensure_ascii=False, indent=2))
        elif args.command == "import-existing":
            import_existing(conn)
            export_report(conn, "导入_" + datetime.now(ZONE).strftime("%Y%m%d_%H%M%S"))
        elif args.command == "latest":
            print(json.dumps(latest_items(conn, args.include_ignored), ensure_ascii=False, indent=2))
        elif args.command == "list":
            rows = visible_rows(conn, ("ignored",)) if args.ignored else visible_rows(conn)
            items = [public_item(r, conn) for r in rows if not args.since or (r["published"] or "") >= args.since]
            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif args.command == "inspect":
            rows = resolve(conn, args.ids) if args.ids else visible_rows(conn)
            inspect_rows(conn, rows)
            export_report(conn, "预览_" + datetime.now(ZONE).strftime("%Y%m%d_%H%M%S"))
        elif args.command in ("select", "ignore", "restore"):
            decide(conn, args.command, resolve(conn, args.ids))
            export_report(conn, "选择_" + datetime.now(ZONE).strftime("%Y%m%d_%H%M%S"))
            print("已记录选择", flush=True)
        elif args.command == "collect":
            results = collect(conn, resolve(conn, args.ids))
            export_report(conn, "归档_" + datetime.now(ZONE).strftime("%Y%m%d_%H%M%S"))
            if any(not r["complete"] for r in results):
                return 2
        elif args.command == "report":
            export_report(conn, "清单_" + datetime.now(ZONE).strftime("%Y%m%d_%H%M%S"))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    import runpy
    sys.argv = [str(Path(__file__).with_name('流程.py')), *(sys.argv[1:] or ['run'])]
    runpy.run_path(sys.argv[0], run_name='__main__')
