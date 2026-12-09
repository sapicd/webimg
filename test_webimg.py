# -*- coding: utf-8 -*-
"""Tests for the webimg hook: no network, no running sapic instance.

The host API is replaced by :class:`FakeCore` and the single network entry
(``webimg._open``) / the page fetcher (``webimg._fetch_document``) are stubbed,
so these cases cover the parsing, the policy gates and the batch accounting.
"""

from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from urllib.error import URLError

import pytest

import webimg

HTML_PAGE = """<!doctype html>
<html><head>
<meta property="og:image" content="/cover.png">
</head><body>
<img src="a.jpg">
<img src="a.jpg">
<img data-src="https://cdn.example.com/b.webp">
<img src="data:image/gif;base64,AAAA">
<img srcset="c-1x.jpg 1x, c-2x.jpg 2x">
<img src="javascript:void(0)">
</body></html>
"""

_DEFAULT = object()


class FakeCore:
    """Minimal stand-in for ``sapic.libs.images`` et al."""

    UPLOAD_BLOCKED_STATUSES = ("banned",)
    STATUS_ENABLED = "enabled"

    def __init__(self, user=_DEFAULT, upload_enabled=True):
        self.user = None if user is None else (fake_user() if user is _DEFAULT else user)
        self.upload_enabled = upload_enabled
        self.created = []
        self.downloads = []
        self.limits = []
        self.quotas = []
        self.fail_urls = set()
        self.quota_error = False

    # -- host API ------------------------------------------------------
    def now(self):
        return 1700000000

    def current_user(self):
        return self.user

    def uploads_enabled(self):
        return self.upload_enabled

    def get_setting(self, key, default=None):
        return 0 if key == "upload_count_limit" else default

    def fetch_limit_mb(self):
        return 10

    def fetch_proxy_allowed(self, user):
        return False

    def resolve_expire_seconds(self, raw):
        return 0

    def check_upload_limits(self, filename, size):
        self.limits.append((filename, size))

    def check_upload_quota(self, user, size):
        if self.quota_error:
            raise RuntimeError("quota exceeded")
        self.quotas.append((user.id, size))

    def download_image(self, url, max_bytes, timeout=10, allow_proxy=False):
        if url in self.fail_urls:
            raise RuntimeError("http 403")
        self.downloads.append(url)
        return b"payload", "pic.jpg", "image/jpeg"

    def create_image(self, **kwargs):
        self.created.append(kwargs)
        return SimpleNamespace(**kwargs)


def fake_user(**kwargs):
    data = {"id": 1, "username": "alice", "is_admin": False, "status": "enabled"}
    data.update(kwargs)
    return SimpleNamespace(**data)


@pytest.fixture
def core(monkeypatch):
    instance = FakeCore()
    monkeypatch.setattr(webimg, "_CORE", instance)
    monkeypatch.setattr(
        webimg,
        "_fetch_document",
        lambda url, **kwargs: ("https://site.example.com/post", HTML_PAGE),
    )
    monkeypatch.setattr(webimg, "_recent_images", lambda c, u: [])
    return instance


# -- manifest ----------------------------------------------------------
def test_manifest_is_a_pure_ui_hook():
    manifest = webimg.hook_manifest()
    assert webimg.__catalog__ == ""
    assert "catalog" not in manifest
    assert manifest["slots"] == [{"name": "upload.after"}]

    actions = {item["name"]: item for item in manifest["actions"]}
    assert actions["fetch"]["scope"] == "user"
    assert actions["ping"]["scope"] == "admin"

    kinds = {field["type"] for field in manifest["config_schema"]}
    assert kinds <= {"input", "number", "password", "textarea", "switch", "select", "radio"}


def test_manifest_translations_only_known_languages():
    assert set(webimg.TRANSLATIONS) <= {"zh", "en"}


# -- parsing -----------------------------------------------------------
def test_collect_images_resolves_relative_and_dedupes():
    found = webimg._collect_images(HTML_PAGE, "https://site.example.com/post")
    assert found == [
        "https://site.example.com/cover.png",
        "https://site.example.com/a.jpg",
        "https://cdn.example.com/b.webp",
        "https://site.example.com/c-1x.jpg",
        "https://site.example.com/c-2x.jpg",
    ]


def test_collect_images_honours_base_tag():
    page = '<head><base href="https://cdn.example.com/x/"></head><img src="p.jpg">'
    assert webimg._collect_images(page, "https://site.example.com/post") == [
        "https://cdn.example.com/x/p.jpg"
    ]


@pytest.mark.parametrize(
    "url",
    [
        "",
        "#top",
        "data:image/png;base64,AAAA",
        "javascript:void(0)",
        "blob:https://site.example.com/1",
        "mailto:a@example.com",
        "ftp://site.example.com/a.png",
    ],
)
def test_absolute_rejects_unsafe_sources(url):
    assert webimg._absolute(url, "https://site.example.com/") == ""


def test_absolute_strips_fragment():
    assert webimg._absolute("a.png#frag", "https://x.example.com/p") == (
        "https://x.example.com/a.png"
    )


@pytest.mark.parametrize(
    "raw,private",
    [
        ("127.0.0.1", True),
        ("10.1.2.3", True),
        ("192.168.1.1", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),
        ("::1", True),
        ("fe80::1", True),
        ("::ffff:127.0.0.1", True),
        ("8.8.8.8", False),
        ("1.1.1.1", False),
    ],
)
def test_private_address_guard(raw, private):
    assert webimg._is_private_address(ipaddress.ip_address(raw)) is private


def test_normalize_page_url_adds_scheme():
    assert webimg._normalize_page_url("site.example.com/post") == (
        "https://site.example.com/post"
    )
    assert webimg._normalize_page_url("ftp://site.example.com/a") == ""
    assert webimg._normalize_page_url("") == ""


# -- page fetching -----------------------------------------------------
def test_fetch_document_follows_redirect(monkeypatch):
    calls = []

    def fake_open(url, timeout, headers, addresses):
        calls.append(url)
        if len(calls) == 1:
            return 301, "/post", "", b""
        return 200, "", "text/html; charset=utf-8", HTML_PAGE.encode("utf-8")

    monkeypatch.setattr(webimg, "_checked_addresses", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(webimg, "_open", fake_open)

    final, html = webimg._fetch_document("https://site.example.com")
    assert calls == ["https://site.example.com", "https://site.example.com/post"]
    assert final == "https://site.example.com/post"
    assert "<img" in html


def test_fetch_document_rejects_ip_literal(monkeypatch):
    monkeypatch.setattr(webimg, "_open", lambda *a, **k: pytest.fail("must not dial"))
    with pytest.raises(webimg._FetchError):
        webimg._fetch_document("http://127.0.0.1/internal")


def test_checked_addresses_rejects_private_host(monkeypatch):
    monkeypatch.setattr(
        webimg.socket,
        "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 0))],
    )
    with pytest.raises(webimg._FetchError):
        webimg._checked_addresses("intranet.example.com")


def test_checked_addresses_accepts_public_host(monkeypatch):
    monkeypatch.setattr(
        webimg.socket,
        "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    assert webimg._checked_addresses("site.example.com") == ["93.184.216.34"]


def test_fetch_document_returns_none_for_image(monkeypatch):
    monkeypatch.setattr(webimg, "_checked_addresses", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(
        webimg,
        "_open",
        lambda url, timeout, headers, addresses: (200, "", "image/png", b"\x89PNG"),
    )
    final, html = webimg._fetch_document("https://img.example.com/a.png")
    assert html is None
    assert final == "https://img.example.com/a.png"


def test_open_wraps_network_errors(monkeypatch):
    class Boom:
        def open(self, request, timeout=None):
            raise URLError("connection reset")

    monkeypatch.setattr(webimg, "_opener", lambda addresses: Boom())
    with pytest.raises(webimg._FetchError):
        webimg._open("https://site.example.com/", 5, {}, ["93.184.216.34"])


def test_open_does_not_buffer_image_bodies(monkeypatch):
    class FakeResponse:
        status = 200
        headers = {"Content-Type": "image/png"}

        def read(self, size):
            raise AssertionError("an image response must not be buffered here")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeOpener:
        def open(self, request, timeout=None):
            return FakeResponse()

    monkeypatch.setattr(webimg, "_opener", lambda addresses: FakeOpener())
    status, _, content_type, body = webimg._open(
        "https://img.example.com/a.png", 5, {}, ["93.184.216.34"]
    )
    assert status == 200
    assert content_type == "image/png"
    assert body == b""


def test_fetch_document_rejects_binary_content(monkeypatch):
    monkeypatch.setattr(webimg, "_checked_addresses", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(
        webimg,
        "_open",
        lambda url, timeout, headers, addresses: (200, "", "application/zip", b"PK"),
    )
    with pytest.raises(webimg._FetchError):
        webimg._fetch_document("https://site.example.com/archive.zip")


def test_fetch_document_reports_http_error(monkeypatch):
    monkeypatch.setattr(webimg, "_checked_addresses", lambda host: ["93.184.216.34"])
    monkeypatch.setattr(
        webimg,
        "_open",
        lambda url, timeout, headers, addresses: (403, "", "", b""),
    )
    with pytest.raises(webimg._FetchError):
        webimg._fetch_document("https://site.example.com/post")


def test_decode_falls_back_to_gb18030():
    body = "中文页面".encode("gb18030")
    assert webimg._decode(body, "text/html") == "中文页面"


# -- fetch action ------------------------------------------------------
def test_action_fetch_requires_page_url():
    result = webimg.action_fetch(values={})
    assert result["code"] == 1
    assert "page_url" in result["message"]


def test_action_fetch_requires_login(monkeypatch):
    monkeypatch.setattr(webimg, "_CORE", FakeCore(user=None))
    result = webimg.action_fetch(values={"page_url": "https://site.example.com/post"})
    assert result["code"] == 1
    assert result["message"] == "login required"


def test_action_fetch_refuses_blocked_account(monkeypatch):
    monkeypatch.setattr(
        webimg, "_CORE", FakeCore(user=fake_user(status="banned"))
    )
    result = webimg.action_fetch(values={"page_url": "https://site.example.com/post"})
    assert result["code"] == 1
    assert result["message"] == "account cannot upload"


def test_action_fetch_refuses_when_uploads_disabled(monkeypatch):
    monkeypatch.setattr(webimg, "_CORE", FakeCore(upload_enabled=False))
    result = webimg.action_fetch(values={"page_url": "https://site.example.com/post"})
    assert result["code"] == 1
    assert result["message"] == "upload is disabled"


def test_action_fetch_uploads_candidates(core):
    result = webimg.action_fetch(values={"page_url": "site.example.com/post"})
    assert result["code"] == 0
    assert result["refresh"] is True
    assert len(core.created) == 5
    assert core.created[0]["title"].startswith(webimg.TITLE_PREFIX)
    assert core.created[0]["owner"] is core.user
    assert core.created[0]["expire"] == 0
    assert len(core.limits) == 5
    assert len(core.quotas) == 5
    assert "已上传 5 张" in result["toast"]["text"]


def test_action_fetch_respects_batch_limit(core):
    result = webimg.action_fetch(
        values={"page_url": "site.example.com/post"},
        context={"config": {"max_images": 2}},
    )
    assert result["code"] == 0
    assert len(core.created) == 2
    assert "3 张未处理" in result["toast"]["text"]


def test_action_fetch_skips_failed_download(core):
    core.fail_urls.add("https://site.example.com/a.jpg")
    result = webimg.action_fetch(values={"page_url": "site.example.com/post"})
    assert result["code"] == 0
    assert len(core.created) == 4
    assert "1 张失败" in result["toast"]["text"]


def test_action_fetch_fails_when_nothing_uploaded(core):
    core.quota_error = True
    result = webimg.action_fetch(values={"page_url": "site.example.com/post"})
    assert result["code"] == 1
    assert result["toast"]["level"] == "error"


def test_action_fetch_accepts_direct_image_link(core, monkeypatch):
    monkeypatch.setattr(
        webimg,
        "_fetch_document",
        lambda url, **kwargs: ("https://cdn.example.com/a.png", None),
    )
    result = webimg.action_fetch(values={"page_url": "https://cdn.example.com/a.png"})
    assert result["code"] == 0
    assert len(core.created) == 1


def test_action_fetch_reports_page_without_images(core, monkeypatch):
    monkeypatch.setattr(
        webimg,
        "_fetch_document",
        lambda url, **kwargs: ("https://site.example.com/post", "<html></html>"),
    )
    result = webimg.action_fetch(values={"page_url": "site.example.com/post"})
    assert result["code"] == 1
    assert result["message"] == "no images found on the page"


def test_action_fetch_reports_fetch_error(core, monkeypatch):
    def boom(url, **kwargs):
        raise webimg._FetchError("url host is not allowed")

    monkeypatch.setattr(webimg, "_fetch_document", boom)
    result = webimg.action_fetch(values={"page_url": "https://site.example.com/post"})
    assert result["code"] == 1
    assert result["message"] == "url host is not allowed"


def test_action_ping_reports_reachable(core):
    result = webimg.action_ping(values={})
    assert result["code"] == 0
    assert "example.com" in result["toast"]["text"]


# -- slot --------------------------------------------------------------
def test_slot_is_empty_for_anonymous(monkeypatch):
    monkeypatch.setattr(webimg, "_CORE", FakeCore(user=None))
    assert webimg.slot_upload_after(context={}) == []


def test_slot_renders_grab_form(core):
    nodes = webimg.slot_upload_after(context={})
    fieldset = nodes[0]
    assert fieldset["type"] == "fieldset"
    button = fieldset["children"][-1]
    assert button["type"] == "button"
    assert button["action"] == "fetch"
    assert button["with_form"] is True


def test_slot_warns_when_uploads_disabled(monkeypatch):
    monkeypatch.setattr(webimg, "_CORE", FakeCore(upload_enabled=False))
    nodes = webimg.slot_upload_after(context={})
    assert nodes[0]["type"] == "alert"
    assert nodes[0]["level"] == "warn"


def test_slot_lists_recent_images(core, monkeypatch):
    row = SimpleNamespace(
        sha="sha1.1700000000.abcdef",
        filename="a.jpg",
        size=2048,
        title="%shttps://site.example.com/post" % webimg.TITLE_PREFIX,
    )
    monkeypatch.setattr(webimg, "_recent_images", lambda c, u: [row])
    nodes = webimg.slot_upload_after(context={})
    group = nodes[-1]
    assert group["title"].startswith("最近抓取")
    item = group["children"][0]
    assert item["title"] == "a.jpg"
    assert item["children"][1]["href"] == "/raw/sha1.1700000000.abcdef"
    assert item["children"][1]["target"] == "blank"


def test_recent_nodes_handles_missing_title():
    row = SimpleNamespace(sha="sha1.1.x", filename="b.png", size=100, title="")
    nodes = webimg._recent_nodes([row])
    assert "unknown page" in nodes[0]["children"][0]["text"]


# -- host cleaner (needs the sapic source tree on PYTHONPATH) -----------
def test_manifest_and_nodes_pass_host_cleaner(core):
    ui = pytest.importorskip("sapic.libs.ui")
    manifest = webimg.hook_manifest()

    fields = ui.clean_fields(manifest["config_schema"])
    assert len(fields) == len(manifest["config_schema"])

    names = {item["name"] for item in ui.clean_actions(manifest["actions"])}
    assert names == {"fetch", "ping"}

    nodes = ui.clean_tree(
        webimg.slot_upload_after(context={}), actions=names, values=None, context={}
    )
    assert nodes
    assert nodes[0]["type"] == "fieldset"
