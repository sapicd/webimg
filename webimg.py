# -*- coding: utf-8 -*-
"""webimg — grab images from a web page and store them in sapic.

A UI-only hook (``__catalog__`` is empty, so :mod:`sapic.libs.ext` reports
``kind: "ui"``): it never enters the upload or storage path. What it does is
declared in ``hook_manifest`` and driven by the host's declarative renderer:

- one ``upload.after`` slot: a form with a page URL and a "grab" button, plus
  the images this account grabbed in the last half hour;
- one ``fetch`` action (``scope: "user"``): the server fetches the page, parses
  its ``<img>``/``srcset``/``og:image`` candidates, downloads them and stores
  them through the host's own upload service (``create_image``);
- one ``ping`` action (admin): checks whether the server can reach the internet.

Security notes (the reason this file carries its own HTTP client):

- user supplied URLs must be domain names, every hop is resolved once and the
  connection is pinned to the checked addresses, so a DNS rebinding answer
  cannot reach the intranet;
- private/loopback/link-local/reserved targets are refused, redirects are
  followed hop by hop (at most ``MAX_REDIRECTS``), the page is size capped;
- images are downloaded through ``sapic.libs.images.download_image``, which
  repeats the address checks and enforces the site's type/size limits;
- the site's own policy is re-applied (upload switch, suffix/size limits,
  per-account quota, blocked accounts) before anything is written.

Because a hook may run in a worker that has neither Flask's ``request`` nor the
host package on ``sys.path`` at import time, the host API is bound lazily in
:func:`_core` instead of at module import.

:copyright: (c) 2026 by staugur.
:license: Apache 2.0, see LICENSE for more details.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import time
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPSConnection
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

__version__ = "0.1.0"
__author__ = "staugur <me@tcw.im>"
__description__ = "从网页抓取图片并上传到 sapic"
__hookname__ = "网页抓图"
__catalog__ = ""
__state__ = "disabled"
__appversion__ = "2"

logger = logging.getLogger(__name__)

#: 图片标题前缀：插槽靠它找回「本钩子抓的图片」，跨 worker 也不用共享状态。
TITLE_PREFIX = "[webimg] "
#: 页面正文上限：图片只在 HTML 里出现，2MB 足够，再大也只解析前 2MB。
MAX_PAGE_BYTES = 2 * 1024 * 1024
#: 候选上限与解析阶段收集上限（防止畸形/超大页面把内存吃满）。
MAX_CANDIDATES = 200
MAX_PARSE_URLS = MAX_CANDIDATES * 4
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 10
MAX_TIMEOUT = 30
DEFAULT_BUDGET = 40
MAX_BUDGET = 55
DEFAULT_MAX_IMAGES = 5
HARD_MAX_IMAGES = 20
#: 「最近抓取」回显的时间窗与条数。
RECENT_WINDOW = 30 * 60
RECENT_LIMIT = 10

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
_PAGE_ACCEPT = "text/html,application/xhtml+xml,image/*;q=0.8,*/*;q=0.5"
_META_IMAGE_KEYS = {
    "og:image",
    "og:image:url",
    "og:image:secure_url",
    "twitter:image",
    "twitter:image:src",
}
_IMG_DATA_KEYS = (
    "src",
    "data-src",
    "data-original",
    "data-lazy-src",
    "data-actualsrc",
    "data-echo",
)
_BAD_PREFIXES = ("data:", "blob:", "javascript:", "about:", "mailto:", "tel:")
_SRCSET_SPLIT = re.compile(r"\s*,\s*")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

FIELDS = (
    ("max_images", "number", "单次最多上传", "一次抓取最多上传几张，默认 5；站点单次批次限制更小时以站点为准", DEFAULT_MAX_IMAGES),
    ("time_budget", "number", "总耗时上限（秒）", "整个动作的预算，默认 40 秒；超出即停止后续图片，避免拖死 worker", DEFAULT_BUDGET),
    ("timeout", "number", "单次超时（秒）", "抓页面与下载单张图片的超时，默认 10 秒", DEFAULT_TIMEOUT),
    ("user_agent", "input", "请求 User-Agent", "抓页面用的 UA，默认浏览器 UA；被反爬拦截时改成站点放行的值", DEFAULT_USER_AGENT),
)

#: 自带英文词表：sapic 前端按当前语言合并，站点无需预置译文。
TRANSLATIONS = {
    "en": {
        "title": "Web page image grabber (webimg)",
        "description": "Fetch images from a web page and upload them to your album",
        "fields": {
            "max_images": {
                "label": "Max images per run",
                "placeholder": "Default 5; the site batch limit wins when it is smaller",
            },
            "time_budget": {
                "label": "Time budget (seconds)",
                "placeholder": "Default 40s; the run stops when the budget is spent",
            },
            "timeout": {
                "label": "Per-request timeout (seconds)",
                "placeholder": "Page fetch and per-image download timeout; default 10s",
            },
            "user_agent": {
                "label": "Request User-Agent",
                "placeholder": "Browser UA by default; change it when the target blocks this one",
            },
        },
    },
}


def hook_manifest():
    return {
        "title": "网页抓图（webimg）",
        "description": "抓取网页里的图片并上传到你的相册，适合搬运图集与文章配图",
        "translations": TRANSLATIONS,
        "config_schema": [
            {
                "type": kind,
                "key": key,
                "label": label,
                "placeholder": hint,
                "default": default,
                **_number_bounds(key),
            }
            for key, kind, label, hint, default in FIELDS
        ],
        "actions": [
            {
                "name": "fetch",
                "label": "抓取并上传",
                "scope": "user",
                "with_form": True,
            },
            {
                "name": "ping",
                "label": "检查出网",
                "scope": "admin",
                "with_form": True,
            },
        ],
        "slots": [{"name": "upload.after"}],
    }


def _number_bounds(key: str) -> dict:
    if key == "max_images":
        return {"min": 1, "max": HARD_MAX_IMAGES}
    if key == "time_budget":
        return {"min": 5, "max": MAX_BUDGET}
    if key == "timeout":
        return {"min": 3, "max": MAX_TIMEOUT}
    return {}


# -- host binding -------------------------------------------------------
#: 宿主 API 缓存；模块被钩子管理器整包重载时会重新置空，因此不需要失效逻辑。
_CORE = None


def _core():
    """Bind the sapic API this hook uses, once per module instance.

    Imported lazily on purpose: this package is installed into the host
    interpreter, and importing ``sapic`` at module import would turn a plain
    ``pip install`` on a machine without sapic into an error.
    """
    global _CORE
    if _CORE is not None:
        return _CORE

    from sapic.libs.auth import current_user
    from sapic.libs.images import (
        check_upload_limits,
        check_upload_quota,
        create_image,
        download_image,
        fetch_limit_mb,
        fetch_proxy_allowed,
        resolve_expire_seconds,
        uploads_enabled,
    )
    from sapic.libs.settings import get_setting
    from sapic.libs.users import UPLOAD_BLOCKED_STATUSES
    from sapic.models import Image, now
    from sapic.models.image import STATUS_ENABLED

    _CORE = SimpleNamespace(
        now=now,
        current_user=current_user,
        check_upload_limits=check_upload_limits,
        check_upload_quota=check_upload_quota,
        create_image=create_image,
        download_image=download_image,
        fetch_limit_mb=fetch_limit_mb,
        fetch_proxy_allowed=fetch_proxy_allowed,
        resolve_expire_seconds=resolve_expire_seconds,
        uploads_enabled=uploads_enabled,
        get_setting=get_setting,
        UPLOAD_BLOCKED_STATUSES=UPLOAD_BLOCKED_STATUSES,
        Image=Image,
        STATUS_ENABLED=STATUS_ENABLED,
    )
    return _CORE


def _config(context) -> dict:
    data = (context or {}).get("config") or {}
    return dict(data) if isinstance(data, dict) else {}


def _pick(config, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int((config or {}).get(key))
    except (TypeError, ValueError):
        return default
    return min(high, max(low, value))


def _user_agent(config) -> str:
    value = str((config or {}).get("user_agent") or "").strip()
    return value or DEFAULT_USER_AGENT


# -- page fetching ------------------------------------------------------
class _FetchError(Exception):
    """A fetch that must not be retried by another transport."""


class _NoRedirect(HTTPRedirectHandler):
    """Surface 3xx as ``HTTPError`` so every hop goes through the checks."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_private_address(address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    #: ``is_global`` covers ranges the flags below miss (CGNAT 100.64/10 is
    #: where cloud VPCs put internal services), so a fetched page can never
    #: reach a host that is not routable from the public internet.
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    )


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        return False
    return True


def _checked_addresses(hostname: str) -> list[str]:
    """Resolve once and return the addresses the caller must dial.

    Checking the name and letting the transport resolve again would leave a
    time-of-check/time-of-use gap (DNS rebinding), so the addresses returned
    here are pinned into the connection below.
    """
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        raise _FetchError("cannot resolve %s" % hostname) from None

    addresses: list[str] = []
    for info in infos:
        raw = info[4][0]
        if raw not in addresses:
            addresses.append(raw)
    if not addresses:
        raise _FetchError("cannot resolve %s" % hostname)

    for raw in addresses:
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            raise _FetchError("url host is not allowed") from None
        if _is_private_address(address):
            raise _FetchError("url host is not allowed")
    return addresses


def _pinned_dial(addresses: list[str]):
    """``http.client`` connect hook that only dials pre-checked addresses."""

    def dial(pair, timeout=None, source_address=None):
        error: OSError | None = None
        for address in addresses:
            try:
                return socket.create_connection(
                    (address, pair[1]), timeout, source_address
                )
            except OSError as exc:
                error = exc
        raise error or OSError("no address to connect")

    return dial


class _PinnedHTTPConnection(HTTPConnection):
    def __init__(self, host, addresses: list[str], **kwargs):
        super().__init__(host, **kwargs)
        self._create_connection = _pinned_dial(addresses)


class _PinnedHTTPSConnection(HTTPSConnection):
    def __init__(self, host, addresses: list[str], **kwargs):
        super().__init__(host, **kwargs)
        self._create_connection = _pinned_dial(addresses)


class _PinnedHTTPHandler(HTTPHandler):
    def __init__(self, addresses: list[str]):
        super().__init__()
        self._addresses = addresses

    def http_open(self, req):
        return self.do_open(self._connection, req)

    def _connection(self, host, **kwargs):
        return _PinnedHTTPConnection(host, self._addresses, **kwargs)


class _PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, addresses: list[str]):
        super().__init__()
        self._addresses = addresses

    def https_open(self, req):
        return self.do_open(self._connection, req, context=self._context)

    def _connection(self, host, **kwargs):
        return _PinnedHTTPSConnection(host, self._addresses, **kwargs)


def _opener(addresses: list[str]):
    """Opener pinned to ``addresses``; an empty proxy map blocks env proxies.

    ``ProxyHandler({})`` is installed on purpose: a stray ``http_proxy``
    environment variable would otherwise re-resolve the host on the proxy side
    and bypass the address check.
    """
    return build_opener(
        _NoRedirect(),
        ProxyHandler({}),
        _PinnedHTTPHandler(addresses),
        _PinnedHTTPSHandler(addresses),
    )


def _open(url: str, timeout: int, headers: dict, addresses: list[str]):
    """Fetch one hop as ``(status, location, content_type, body)``.

    Kept as the single network entry so tests can stub it, and so every hop
    passes through :func:`_checked_addresses` before it is dialled. A response
    that is already an image is not read here: the upload path downloads it
    again with its own limits, and buffering a page-sized prefix would only
    waste bandwidth.
    """
    request = Request(url, headers=headers)
    try:
        with _opener(addresses).open(request, timeout=timeout) as response:
            content_type = response.headers.get("Content-Type") or ""
            media_type = content_type.split(";")[0].strip().lower()
            body = b"" if media_type.startswith("image/") else response.read(
                MAX_PAGE_BYTES + 1
            )
            return (
                getattr(response, "status", 0) or 200,
                "",
                content_type,
                body,
            )
    except HTTPError as exc:
        location = exc.headers.get("Location") or ""
        code = exc.code
        exc.close()
        return code, location, "", b""
    except (URLError, OSError, ValueError) as exc:
        raise _FetchError("network error: %s" % exc) from exc


def _decode(body: bytes, content_type: str) -> str:
    charset = ""
    match = re.search(r"charset=([\w\-]+)", content_type or "", re.I)
    if match:
        charset = match.group(1)
    if not charset:
        match = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", body[:4096], re.I)
        if match:
            charset = match.group(1).decode("ascii", "ignore")
    for encoding in (charset, "utf-8", "gb18030"):
        if not encoding:
            continue
        try:
            return body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


def _normalize_page_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not _SCHEME_RE.match(url):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return url


def _fetch_document(url: str, timeout: int = DEFAULT_TIMEOUT, user_agent: str = ""):
    """Fetch a page and return ``(final_url, html)``.

    ``html`` is ``None`` when the URL itself answered with an image, which lets
    the caller treat a pasted image link as a single candidate. Redirects are
    followed hop by hop because a user supplied URL is exactly the case where
    ``sapic.libs.images.open_remote`` refuses to follow them.
    """
    headers = {
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Accept": _PAGE_ACCEPT,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    target = url
    for hop in range(MAX_REDIRECTS + 1):
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise _FetchError("only http(s) url is supported")
        if _is_ip_literal(parsed.hostname):
            raise _FetchError("url host must be a domain name")
        addresses = _checked_addresses(parsed.hostname)
        status, location, content_type, body = _open(
            target, timeout, headers, addresses
        )
        if status in (301, 302, 303, 307, 308) and location:
            if hop >= MAX_REDIRECTS:
                raise _FetchError("too many redirects")
            target = urljoin(target, location)
            continue
        if status >= 400:
            raise _FetchError("page returned HTTP %s" % status)

        media_type = (content_type or "").split(";")[0].strip().lower()
        if media_type.startswith("image/"):
            return target, None
        if media_type and not media_type.startswith(
            ("text/html", "application/xhtml", "text/plain")
        ):
            raise _FetchError("unsupported content type: %s" % media_type)
        if len(body) > MAX_PAGE_BYTES:
            body = body[:MAX_PAGE_BYTES]
        return target, _decode(body, content_type)
    raise _FetchError("too many redirects")


# -- candidate extraction ----------------------------------------------
class _ImageCollector(HTMLParser):
    """Collect image URLs from ``<img>``, ``srcset``, ``og:image`` and friends."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []
        self.base = ""

    def handle_starttag(self, tag, attrs):
        data = {name.lower(): (value or "") for name, value in attrs}
        if tag == "base":
            if not self.base and data.get("href"):
                self.base = data["href"].strip()
            return
        if tag == "img":
            for key in _IMG_DATA_KEYS:
                self._add(data.get(key))
            self._add_set(data.get("srcset"))
            self._add_set(data.get("data-srcset"))
            return
        if tag == "source":
            self._add_set(data.get("srcset"))
            self._add(data.get("src"))
            return
        if tag == "meta":
            name = (data.get("property") or data.get("name") or "").strip().lower()
            if name in _META_IMAGE_KEYS:
                self._add(data.get("content"))
            return
        if tag == "link":
            rel = (data.get("rel") or "").strip().lower()
            if "image_src" in rel:
                self._add(data.get("href"))

    def _add(self, value):
        value = (value or "").strip()
        if value and len(self.urls) < MAX_PARSE_URLS:
            self.urls.append(value)

    def _add_set(self, value):
        for part in _SRCSET_SPLIT.split(value or ""):
            self._add(part.strip().split(" ")[0])


def _absolute(url: str, base: str) -> str:
    url = (url or "").strip()
    if not url or url.startswith("#") or url.lower().startswith(_BAD_PREFIXES):
        return ""
    try:
        target = urljoin(base, url)
    except ValueError:
        return ""
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return target.split("#", 1)[0]


def _collect_images(text: str, base_url: str) -> list[str]:
    collector = _ImageCollector()
    try:
        collector.feed(text)
        collector.close()
    except Exception:
        logger.exception("webimg: failed to parse the page")
    base = urljoin(base_url, collector.base) if collector.base else base_url
    found: list[str] = []
    for raw in collector.urls:
        url = _absolute(raw, base)
        if not url or url in found:
            continue
        found.append(url)
        if len(found) >= MAX_CANDIDATES:
            break
    return found


# -- actions ------------------------------------------------------------
def _batch_limit(core, config) -> int:
    """Configured cap, tightened by the site's single-batch limit."""
    limit = _pick(config, "max_images", DEFAULT_MAX_IMAGES, 1, HARD_MAX_IMAGES)
    try:
        batch = int(core.get_setting("upload_count_limit", 0) or 0)
    except (TypeError, ValueError):
        batch = 0
    if batch > 0:
        limit = min(limit, batch)
    return max(1, limit)


def _log_target(url: str) -> str:
    """Host only: signed URLs must not leak into the application log."""
    return urlparse(url).netloc or "unknown"


def action_fetch(values=None, context=None, payload=None, **kwargs):
    """Fetch the page named in ``page_url`` and upload its images."""
    payload = payload if isinstance(payload, dict) else {}
    values = values if isinstance(values, dict) else {}
    page_url = str(values.get("page_url") or payload.get("page_url") or "").strip()
    if not page_url:
        return {"code": 1, "message": "page_url is required"}

    try:
        core = _core()
    except ImportError:
        return {"code": 1, "message": "sapic is not available in this interpreter"}

    user = core.current_user()
    if user is None:
        return {"code": 1, "message": "login required"}
    if getattr(user, "status", "") in core.UPLOAD_BLOCKED_STATUSES:
        return {"code": 1, "message": "account cannot upload"}
    if not core.uploads_enabled():
        return {"code": 1, "message": "upload is disabled"}

    config = _config(context)
    page_url = _normalize_page_url(page_url)
    if not page_url:
        return {"code": 1, "message": "invalid page url"}

    limit = _batch_limit(core, config)
    budget = _pick(config, "time_budget", DEFAULT_BUDGET, 5, MAX_BUDGET)
    timeout = _pick(config, "timeout", DEFAULT_TIMEOUT, 3, MAX_TIMEOUT)

    try:
        final_url, html = _fetch_document(
            page_url, timeout=timeout, user_agent=_user_agent(config)
        )
    except _FetchError as exc:
        return {"code": 1, "message": str(exc)}

    #: 用户直接粘贴图片地址时，_fetch_document 返回 html=None，当作单张候选。
    candidates = [final_url] if html is None else _collect_images(html, final_url)
    if not candidates:
        return {"code": 1, "message": "no images found on the page"}

    allow_proxy = bool(core.fetch_proxy_allowed(user))
    max_bytes = int(core.fetch_limit_mb()) * 1024 * 1024
    expire = core.resolve_expire_seconds(None)
    title = (TITLE_PREFIX + final_url)[:255]
    deadline = time.monotonic() + budget

    uploaded = 0
    failed = 0
    for url in candidates:
        if uploaded >= limit or time.monotonic() >= deadline:
            break
        try:
            stream, filename, mime = core.download_image(
                url, max_bytes, timeout=timeout, allow_proxy=allow_proxy
            )
            core.check_upload_limits(filename, len(stream))
            core.check_upload_quota(user, len(stream))
            core.create_image(
                owner=user,
                filename=filename,
                stream=stream,
                mime=mime,
                title=title,
                expire=expire,
            )
        except Exception as exc:
            #: 单张失败（防盗链、超限、存储异常）只跳过，批次继续。
            failed += 1
            logger.info("webimg: skipped %s (%s)", _log_target(url), exc)
            continue
        uploaded += 1

    if not uploaded:
        return {
            "code": 1,
            "message": "no image could be uploaded",
            "toast": {"level": "error", "text": "抓取失败：%d 张图片都没能上传" % failed},
        }

    skipped = max(0, len(candidates) - uploaded - failed)
    text = "已上传 %d 张" % uploaded
    if failed:
        text += "，%d 张失败" % failed
    if skipped:
        text += "，%d 张未处理（达到上限或超时）" % skipped
    return {
        "code": 0,
        "message": "uploaded %d image(s)" % uploaded,
        "toast": {"level": "success", "text": text},
        "refresh": True,
    }


def action_ping(values=None, context=None, **kwargs):
    """Check that the server can reach the internet (admin only)."""
    config = _config(context)
    try:
        final_url, html = _fetch_document(
            "https://example.com",
            timeout=_pick(config, "timeout", DEFAULT_TIMEOUT, 3, MAX_TIMEOUT),
            user_agent=_user_agent(config),
        )
    except _FetchError as exc:
        return {"code": 1, "message": "outbound fetch failed: %s" % exc}
    kind = "image" if html is None else "%d chars" % len(html)
    return {
        "code": 0,
        "toast": {"level": "success", "text": "出网正常：%s（%s）" % (final_url, kind)},
    }


# -- slot ---------------------------------------------------------------
def _fmt_size(size: int) -> str:
    size = max(0, int(size or 0))
    if size >= 1024 * 1024:
        return "%.1f MB" % (size / (1024 * 1024))
    if size >= 1024:
        return "%d KB" % (size // 1024)
    return "%d B" % size


def _recent_images(core, user):
    """Images this account grabbed through the hook, newest first.

    The prefix in ``title`` is what keeps the lookup stateless: every worker
    sees the same rows, so no per-process cache is needed.
    """
    try:
        image = core.Image
        query = (
            image.select()
            .where(
                (image.owner == user)
                & (image.title.startswith(TITLE_PREFIX))
                & (image.created_at >= core.now() - RECENT_WINDOW)
                & (image.status == core.STATUS_ENABLED)
            )
            .order_by(image.id.desc())
            .limit(RECENT_LIMIT)
        )
        return list(query)
    except Exception:
        logger.exception("webimg: failed to read the recent images")
        return []


def _recent_nodes(rows) -> list[dict]:
    nodes = []
    for row in rows:
        title = str(getattr(row, "title", "") or "")
        page = title[len(TITLE_PREFIX):].strip() if title.startswith(TITLE_PREFIX) else ""
        description = "%s · %s" % (
            _fmt_size(getattr(row, "size", 0)),
            page or "unknown page",
        )
        nodes.append(
            {
                "type": "group",
                "title": str(getattr(row, "filename", "") or getattr(row, "sha", "")),
                "children": [
                    {"type": "text", "text": description, "muted": True},
                    {
                        "type": "link",
                        "text": "打开原图",
                        "href": "/raw/%s" % getattr(row, "sha", ""),
                        "target": "blank",
                    },
                ],
            }
        )
    return nodes


def slot_upload_after(context=None, values=None, **kwargs):
    """Render the grab form on the upload page, for signed-in users only."""
    try:
        core = _core()
    except ImportError:
        return []

    user = core.current_user()
    if user is None:
        return []

    config = _config(context)
    if not core.uploads_enabled():
        return [
            {
                "type": "alert",
                "level": "warn",
                "text": "站点已关闭上传，网页抓图暂不可用",
            }
        ]

    limit = _batch_limit(core, config)
    nodes = [
        {
            "type": "fieldset",
            "legend": "从网页抓图",
            "status": "最多 %d 张" % limit,
            "children": [
                {
                    "type": "input",
                    "key": "page_url",
                    "label": "网页地址",
                    "placeholder": "https://example.com/article",
                    "required": True,
                    "maxlength": 2048,
                },
                {
                    "type": "text",
                    "text": "服务端抓取页面里的图片，上传到你的默认相册；防盗链站点可能抓取失败。",
                    "muted": True,
                },
                {
                    "type": "button",
                    "text": "抓取并上传",
                    "action": "fetch",
                    "with_form": True,
                    "variant": "primary",
                    "icon": "builtin:download",
                },
            ],
        }
    ]

    rows = _recent_images(core, user)
    if rows:
        nodes.append(
            {
                "type": "group",
                "title": "最近抓取（30 分钟内）",
                "children": _recent_nodes(rows),
            }
        )
    return nodes
