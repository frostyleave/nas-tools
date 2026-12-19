import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urljoin, urlsplit

from lxml import etree
from lxml import html as lhtml

from app.utils.time_utils import TimeUtils

# 站点公告保留天数
SITE_NOTICE_DAYS = 30

_FULL_DATE_RE = re.compile(
    r'(\d{4})\s*[.\-/年]\s*(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?'
    r'(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?'
)
_SHORT_DATE_RE = re.compile(
    r'(?<!\d)(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?'
    r'(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?'
)
_TITLE_DATE_PREFIX_RE = re.compile(
    r'^(?:\d{4}\s*[.\-/年]\s*\d{1,2}\s*[.\-/月]\s*\d{1,2}\s*日?'
    r'|\d{1,2}\s*[.\-/月]\s*\d{1,2}\s*日?)\s*[-–—:：|]?\s*'
)
_UBB_TAG_RE = re.compile(
    r'\[(?:/)?(?:b|i|u|s|size|url|color|quote|img)(?:=[^\]]*)?\]', re.IGNORECASE
)

_DROP_TAGS = {
    "script", "style", "iframe", "object", "embed", "form", "input", "button",
    "select", "textarea", "link", "meta", "base", "title", "svg", "canvas",
    "video", "audio", "source", "noscript", "template"
}
_VOID_TAGS = {"br", "hr", "img"}
_ALLOWED_TAGS = {
    "p", "br", "hr", "div", "span", "center", "font", "b", "strong", "i", "em",
    "u", "s", "strike", "del", "ins", "sub", "sup", "small", "big", "a", "img",
    "ul", "ol", "li", "blockquote", "pre", "code", "h1", "h2", "h3", "h4", "h5",
    "h6", "table", "thead", "tbody", "tfoot", "tr", "td", "th"
}
_SAFE_COLOR_RE = re.compile(
    r'^(?:#[0-9a-fA-F]{3,8}'
    r'|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)'
    r'|[a-zA-Z]{3,20})$'
)
_ALIGN_VALUES = {"left", "center", "right", "justify"}


@dataclass
class SiteNoticeItem:
    """
    站点公告条目
    """
    notice_id: str
    title: str
    content: str
    pub_date: datetime
    link: str


def _fingerprint(*parts) -> str:
    text = "|".join(str(part or "") for part in parts)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _clean_title(text) -> str:
    text = " ".join(str(text or "").split())
    text = _TITLE_DATE_PREFIX_RE.sub("", text, count=1).strip()
    return text[:300]


def _element_text(nodes) -> str:
    if not nodes:
        return ""
    return " ".join(nodes[0].text_content().split())


def _make_datetime(year, month, day, hour=None, minute=None, second=None):
    try:
        return datetime(
            int(year), int(month), int(day),
            int(hour or 0), int(minute or 0), int(second or 0)
        )
    except (TypeError, ValueError):
        return None


def _parse_datetime(text, now: datetime, year=None):
    """
    解析公告日期，支持 YYYY.MM.DD / YYYY-MM-DD / YYYY年MM月DD日 / MM-DD
    """
    if not text:
        return None
    text = str(text)
    if year is not None:
        match = re.search(
            r'(\d{1,2})\s*[.\-/月]\s*(\d{1,2})\s*日?'
            r'(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?', text
        )
        if match:
            return _make_datetime(year, *match.groups())

    match = _FULL_DATE_RE.search(text)
    if match:
        return _make_datetime(*match.groups())

    match = _SHORT_DATE_RE.search(text)
    if match:
        month, day, hour, minute, second = match.groups()
        dt = _make_datetime(now.year, month, day, hour, minute, second)
        # 只有月日时按当前年份推断，出现晚于当前的日期视为去年
        if dt and dt > now + timedelta(days=1):
            dt = _make_datetime(now.year - 1, month, day, hour, minute, second)
        return dt
    return None


def _safe_color(value) -> str:
    value = str(value or "").strip()
    if value.lower().startswith("rgb"):
        value = re.sub(r'\s+', "", value)
    return value if _SAFE_COLOR_RE.match(value) else ""


def _sanitize_style(style) -> str:
    if not style:
        return ""
    kept = []
    for decl in str(style).split(";"):
        if ":" not in decl:
            continue
        prop, value = decl.split(":", 1)
        prop = prop.strip().lower()
        value = value.strip()
        if prop == "color":
            color = _safe_color(value)
            if color:
                kept.append(f"color: {color}")
        elif prop == "text-align":
            value = value.lower()
            if value in _ALIGN_VALUES:
                kept.append(f"text-align: {value}")
    return "; ".join(kept)


def _safe_url(value, base_url) -> str:
    value = str(value or "").strip()
    if not value or value.startswith("#"):
        return ""
    if value.lower().startswith(("javascript:", "data:", "vbscript:")):
        return ""
    try:
        url = urljoin(base_url or "", value)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return ""
        return url
    except Exception:
        return ""


def _sanitize_attrs(tag, node, base_url) -> dict:
    attrs = {}
    if tag == "a":
        href = _safe_url(node.get("href"), base_url)
        if href:
            attrs["href"] = href
            attrs["target"] = "_blank"
            attrs["rel"] = "noopener noreferrer"
        title = node.get("title")
        if title:
            attrs["title"] = title.strip()[:200]
    elif tag == "img":
        src = _safe_url(node.get("src"), base_url)
        if src:
            attrs["src"] = src
        alt = node.get("alt")
        if alt:
            attrs["alt"] = alt.strip()[:200]
        for dim in ("width", "height"):
            value = str(node.get(dim) or "").strip()
            if value.isdigit() and 0 < int(value) <= 5000:
                attrs[dim] = value
        attrs["loading"] = "lazy"
        attrs["referrerpolicy"] = "no-referrer"
    else:
        if tag == "font":
            color = _safe_color(node.get("color"))
            if color:
                attrs["color"] = color
        if tag in ("p", "div", "td", "th", "tr", "table", "center"):
            align = str(node.get("align") or "").strip().lower()
            if align in _ALIGN_VALUES:
                attrs["align"] = align
        if tag in ("td", "th"):
            for span_attr in ("colspan", "rowspan"):
                value = str(node.get(span_attr) or "").strip()
                if value.isdigit() and 0 < int(value) <= 100:
                    attrs[span_attr] = value
    style = _sanitize_style(node.get("style"))
    if style:
        attrs["style"] = style
    return attrs


def _render_children(node, base_url) -> str:
    parts = []
    if node.text:
        parts.append(escape(node.text, quote=False))
    for child in node:
        parts.append(_render_node(child, base_url))
        if child.tail:
            parts.append(escape(child.tail, quote=False))
    return "".join(parts)


def _render_node(node, base_url) -> str:
    tag = node.tag
    if not isinstance(tag, str):
        return ""
    tag = tag.lower()
    if tag in _DROP_TAGS:
        return ""
    children = _render_children(node, base_url)
    if tag not in _ALLOWED_TAGS:
        return children
    attrs = _sanitize_attrs(tag, node, base_url)
    if tag == "a" and "href" not in attrs:
        return children
    if tag == "img" and "src" not in attrs:
        return ""
    attr_text = "".join(f' {key}="{escape(value, quote=True)}"' for key, value in attrs.items())
    if tag in _VOID_TAGS:
        return f"<{tag}{attr_text}>"
    return f"<{tag}{attr_text}>{children}</{tag}>"


def _convert_ubb(text) -> str:
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    text = escape(text, quote=False)
    text = re.sub(r'\[br\]', '\n', text, flags=re.IGNORECASE)
    for tag in ("b", "i", "u", "s"):
        text = re.sub(rf'\[{tag}\]', f'<{tag}>', text, flags=re.IGNORECASE)
        text = re.sub(rf'\[/{tag}\]', f'</{tag}>', text, flags=re.IGNORECASE)
    text = re.sub(r'\[size=[^\]]*\]', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\[/size\]', '', text, flags=re.IGNORECASE)
    text = re.sub(
        r'\[color=([^\]]+)\]',
        lambda m: f'<font color="{m.group(1)}">' if _safe_color(m.group(1)) else '',
        text, flags=re.IGNORECASE
    )
    text = re.sub(r'\[/color\]', '</font>', text, flags=re.IGNORECASE)
    text = re.sub(r'\[url=([^\]]+)\](.*?)\[/url\]', r'<a href="\1">\2</a>',
                  text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'\[url\](.*?)\[/url\]', r'<a href="\1">\1</a>',
                  text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'\[img\](.*?)\[/img\]', r'<img src="\1">',
                  text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'\[quote\]', '<blockquote>', text, flags=re.IGNORECASE)
    text = re.sub(r'\[/quote\]', '</blockquote>', text, flags=re.IGNORECASE)
    return text.replace("\n", "<br>")


def sanitize_html_fragment(html_text, base_url="") -> str:
    """
    清洗站点公告内容：保留基础排版标签与链接，移除脚本、事件属性等不安全内容
    """
    if not html_text:
        return ""
    text = str(html_text)
    if "<" not in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if _UBB_TAG_RE.search(text):
            text = _convert_ubb(text)
        elif "\n" in text:
            text = escape(text, quote=False).replace("\n", "<br>")
    try:
        root = lhtml.fragment_fromstring(text, create_parent="div")
    except Exception:
        return escape(text, quote=False)
    return _render_children(root, base_url).strip()


def _inner_html(el) -> str:
    parts = []
    if el.text:
        parts.append(escape(el.text, quote=False))
    for child in el:
        parts.append(etree.tostring(child, encoding="unicode", method="html"))
    return "".join(parts)


def _make_notice(notice_id, title, content_el, pub_date, site_url, link=None):
    title = _clean_title(title)
    if not title or not pub_date:
        return None
    content = ""
    if content_el is not None:
        ubb_nodes = []
        if "ubbcode" in str(content_el.get("class") or ""):
            ubb_nodes = [content_el]
        else:
            ubb_nodes = content_el.xpath('.//*[contains(@class,"ubbcode")]')
        if ubb_nodes:
            content = ubb_nodes[0].text_content()
        else:
            content = _inner_html(content_el)
    return SiteNoticeItem(
        notice_id=notice_id,
        title=title,
        content=sanitize_html_fragment(content, site_url),
        pub_date=pub_date,
        link=link or site_url
    )


def _find_nearby_date(anchor, content_el, now):
    scope = anchor
    for _ in range(4):
        parent = scope.getparent()
        if parent is None:
            break
        scope = parent
        for xpath in (
            './/*[contains(@class,"__date")]',
            './/*[contains(@class,"__meta")]',
            './/time',
        ):
            for node in scope.xpath(xpath)[:3]:
                dt = _parse_datetime(node.get("datetime") or "", now) \
                    or _parse_datetime(node.text_content(), now)
                if dt:
                    return dt

    if content_el is not None:
        for sibling in content_el.xpath('./following-sibling::*')[:3]:
            if sibling.xpath(
                './/*[contains(@href,"klappe_news(") or contains(@onclick,"klappe_news(")]'
            ):
                break
            date_nodes = sibling.xpath(
                './/*[contains(@class,"sp-time") or contains(@class,"time")] | .//time'
            )
            texts = [node.get("datetime") or node.text_content() for node in date_nodes]
            texts.append(sibling.text_content())
            for text in texts:
                dt = _parse_datetime(text, now)
                if dt:
                    return dt
    return None


def _parse_klappe_news(doc, site_url, now):
    """
    NexusPHP 通用公告（klappe_news）：覆盖标准模板及财神、Audiences、Depth Studio 等变体
    """
    items = []
    anchors = doc.xpath(
        '//*[contains(@href,"klappe_news(") or contains(@onclick,"klappe_news(")]'
    )
    for anchor in anchors:
        raw_attr = f"{anchor.get('href') or ''} {anchor.get('onclick') or ''}"
        match = re.search(r"klappe_news\(\s*['\"]([^'\"]+)['\"]", raw_attr)
        if not match:
            continue
        notice_id = match.group(1).strip()
        if not notice_id:
            continue

        content_el = None
        candidate_ids = []
        if notice_id.startswith("a"):
            candidate_ids.append("ka" + notice_id[1:])
        candidate_ids.extend(["ka" + notice_id, notice_id])
        for cid in candidate_ids:
            found = doc.xpath('//*[@id=$cid]', cid=cid)
            if found:
                content_el = found[0]
                break
        if content_el is None:
            next_nodes = anchor.xpath('./following-sibling::*[1]')
            if next_nodes and not next_nodes[0].xpath(
                './/*[contains(@href,"klappe_news(") or contains(@onclick,"klappe_news(")]'
            ):
                content_el = next_nodes[0]

        anchor_text = " ".join(anchor.text_content().split())
        title = ""
        for xpath in (
            './/*[contains(@class,"item-title")]',
            './/*[contains(@class,"title") and not(contains(@class,"title-icon"))]',
            './/b',
            './/strong',
        ):
            for node in anchor.xpath(xpath):
                text = " ".join(node.text_content().split())
                if text:
                    title = _clean_title(text)
                    break
            if title:
                break
        if not title:
            title = _clean_title(anchor_text)

        pub_date = None
        if _FULL_DATE_RE.search(anchor_text) or _SHORT_DATE_RE.match(anchor_text.strip()):
            pub_date = _parse_datetime(anchor_text, now)
        if not pub_date:
            pub_date = _find_nearby_date(anchor, content_el, now)
        if not pub_date:
            pub_date = _parse_datetime(anchor_text, now)
        if not pub_date and content_el is not None:
            pub_date = _parse_datetime(content_el.text_content()[:80], now)
        if not pub_date:
            continue

        if not title and content_el is not None:
            title = _clean_title(content_el.text_content()[:120])
        notice = _make_notice(f"klappe:{notice_id}", title, content_el, pub_date, site_url)
        if notice:
            items.append(notice)
    return items


def _parse_hm_news(doc, site_url, now):
    """
    RailgunPT 首页最近消息
    """
    items = []
    for node in doc.xpath('//*[contains(@class,"hm-news-item")]'):
        title = _element_text(node.xpath('.//*[contains(@class,"hm-news-item__title")]'))
        date_text = _element_text(node.xpath('.//*[contains(@class,"hm-news-item__date")]'))
        bodies = node.xpath('.//*[contains(@class,"hm-news-item__body")]')
        pub_date = _parse_datetime(date_text, now)
        if not title or not pub_date:
            continue
        notice = _make_notice(
            "hm:" + _fingerprint(title, date_text),
            title, bodies[0] if bodies else None, pub_date, site_url
        )
        if notice:
            items.append(notice)
    return items


def _parse_n8_news(doc, site_url, now):
    """
    自由农场（n8 主题）首页最近消息
    """
    items = []
    for li in doc.xpath('//*[contains(@class,"n8-news")]//li'):
        links = li.xpath('.//a[@data-n8-news]')
        if not links:
            continue
        link = links[0]
        notice_id = str(link.get("data-n8-news") or "").strip()
        title = _element_text([link])
        if not title:
            continue
        month_day = _element_text(li.xpath('.//*[contains(@class,"n8-nd")]/b'))
        year = _element_text(li.xpath('.//*[contains(@class,"n8-nd")]/i'))
        date_text = f"{year}.{month_day}" if year and month_day else month_day
        source = doc.xpath('//*[@data-n8-news-src=$nid]', nid=notice_id) if notice_id else []
        meta = _element_text(source[0].xpath('.//*[contains(@class,"n8-nw-meta")]')) if source else ""
        bodies = source[0].xpath('.//*[contains(@class,"n8-nw-body")]') if source else []
        pub_date = _parse_datetime(meta, now) or _parse_datetime(date_text, now)
        if not pub_date:
            continue
        key = f"n8:{notice_id}" if notice_id else "n8:" + _fingerprint(title, date_text)
        notice = _make_notice(key, title, bodies[0] if bodies else None, pub_date, site_url)
        if notice:
            items.append(notice)
    return items


def _parse_baozi_news(doc, site_url, now):
    """
    包子PT 首页社区公告（弹窗内容）
    """
    items = []
    modals = doc.xpath(
        '//*[contains(concat(" ", normalize-space(@class), " "), " home-news-modal ")]'
    )
    for modal in modals:
        modal_id = str(modal.get("id") or "").strip()
        title = _element_text(modal.xpath('.//h2'))
        bodies = modal.xpath('.//*[contains(@class,"home-news-modal__body")]')
        time_nodes = modal.xpath('.//time')
        pub_date = None
        if time_nodes:
            pub_date = _parse_datetime(time_nodes[0].get("datetime") or "", now) \
                or _parse_datetime(time_nodes[0].text_content(), now)
        if not title or not pub_date:
            continue
        key = f"baozi:{modal_id}" if modal_id else "baozi:" + _fingerprint(title, pub_date)
        notice = _make_notice(key, title, bodies[0] if bodies else None, pub_date, site_url)
        if notice:
            items.append(notice)
    return items


def _parse_nova_news(doc, site_url, now):
    """
    NovaHD 首页社区新鲜事
    """
    items = []
    rows = doc.xpath('//*[contains(@class,"nova-home-news-row")]')
    bodies = doc.xpath(
        '//*[contains(@class,"nova-home-news-details")]/*[contains(@class,"nova-home-news-body")]'
    )
    for index, row in enumerate(rows):
        title = _element_text(row.xpath('./strong'))
        date_text = _element_text(row.xpath('./time'))
        pub_date = _parse_datetime(date_text, now)
        if not title or not pub_date:
            continue
        content_el = None
        row_index = str(row.get("data-news-index") or "").strip()
        if row_index.isdigit() and int(row_index) < len(bodies):
            content_el = bodies[int(row_index)]
        elif index < len(bodies):
            content_el = bodies[index]
        if content_el is None and row_index.isdigit():
            features = doc.xpath(
                '//*[contains(@class,"nova-home-feature") and @data-news-index=$idx]//p',
                idx=row_index
            )
            if features:
                content_el = features[0]
        notice = _make_notice(
            "nova:" + _fingerprint(title, date_text),
            title, content_el, pub_date, site_url
        )
        if notice:
            items.append(notice)
    return items


def _parse_hhan_news(doc, site_url, now):
    """
    憨憨首页重要公告
    """
    items = []
    containers = doc.xpath('//*[@id="news-content"]')
    scopes = containers if containers else doc.xpath('//*[contains(@class,"newsPart")]')
    for scope in scopes:
        for item in scope.xpath(
            './/*[contains(concat(" ", normalize-space(@class), " "), " flex-row ")]'
        ):
            title_nodes = item.xpath('.//p[contains(@class,"truncate")]')
            if not title_nodes:
                continue
            title_text = " ".join(title_nodes[0].text_content().split())
            match = re.match(
                r'^(\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2})\s*[-–—:：]?\s*(.+)$', title_text
            )
            if not match:
                continue
            date_text, title = match.group(1), match.group(2)
            pub_date = _parse_datetime(date_text, now)
            if not pub_date:
                continue
            content_nodes = title_nodes[0].xpath(
                './ancestor::div[contains(@class,"overflow-hidden")][1]/following-sibling::div[1]'
            )
            if not content_nodes:
                content_nodes = title_nodes[0].xpath(
                    './ancestor::div[1]/following-sibling::div[1]'
                )
            notice = _make_notice(
                "hhan:" + _fingerprint(title, date_text),
                title, content_nodes[0] if content_nodes else None, pub_date, site_url
            )
            if notice:
                items.append(notice)
    return items


_PARSERS = (
    _parse_klappe_news,
    _parse_hm_news,
    _parse_n8_news,
    _parse_baozi_news,
    _parse_nova_news,
    _parse_hhan_news,
)


def parse_site_notices(html_text, site_url, days=SITE_NOTICE_DAYS, now=None) -> list[SiteNoticeItem]:
    """
    解析站点首页的最近消息/公告，返回最近 days 天内的条目（按发布时间倒序）
    """
    if not html_text:
        return []
    try:
        doc = lhtml.document_fromstring(html_text)
    except Exception:
        return []
    now = now or TimeUtils.now()
    cutoff = now - timedelta(days=days)
    merged = {}
    for parser in _PARSERS:
        try:
            items = parser(doc, site_url, now)
        except Exception:
            continue
        for item in items:
            if not item.title or not item.pub_date or item.pub_date < cutoff:
                continue
            existing = merged.get(item.notice_id)
            if existing is None or len(item.content) > len(existing.content):
                merged[item.notice_id] = item
    return sorted(merged.values(), key=lambda item: (item.pub_date, item.notice_id), reverse=True)
