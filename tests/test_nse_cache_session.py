"""RED->GREEN unit tests for DiskResponseCache and NseHttpSession."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from catalyst_terminal.nse_client.cache import DiskResponseCache
from catalyst_terminal.nse_client.contracts import (
    MAX_XBRL_BYTES,
    NseFetchError,
    NseValidationError,
)
from catalyst_terminal.nse_client.session import (
    NSE_DEFAULT_WARMUP_URL,
    NseHttpSession,
)


def test_disk_cache_ttl_and_atomic_write(tmp_path: Path) -> None:
    clock = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    cache = DiskResponseCache(root=tmp_path / "cache", now_fn=lambda: clock)

    assert cache.get_text("events:all", ttl_seconds=21600) is None
    cache.put_text("events:all", '[{"symbol":"COFORGE"}]')
    assert cache.get_text("events:all", ttl_seconds=21600) == '[{"symbol":"COFORGE"}]'

    clock = clock + timedelta(hours=5, minutes=59)
    assert cache.get_text("events:all", ttl_seconds=21600) is not None

    clock = clock + timedelta(minutes=2)
    assert cache.get_text("events:all", ttl_seconds=21600) is None


def test_disk_cache_xbrl_immutable_dedup_by_seq_and_url(tmp_path: Path) -> None:
    cache = DiskResponseCache(root=tmp_path / "cache")
    url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_INDAS_1_WEB.xml"
    payload = b"<xbrl>ok</xbrl>"

    assert cache.get_xbrl(seq_id="208716", xbrl_url=url) is None
    saved_path, sha = cache.put_xbrl(seq_id="208716", xbrl_url=url, content=payload)
    assert saved_path.is_file()
    assert len(sha) == 64

    hit = cache.get_xbrl(seq_id="208716", xbrl_url=url)
    assert hit is not None
    assert hit[0] == payload
    assert hit[1] == sha
    assert cache.get_xbrl(seq_id="999999", xbrl_url=url) is None


def test_disk_cache_rejects_corrupt_metadata_and_invalid_roots(tmp_path: Path) -> None:
    file_target = tmp_path / "not_a_dir"
    file_target.write_text("x", encoding="utf-8")
    with pytest.raises(NseValidationError):
        DiskResponseCache(root=file_target)
    with pytest.raises(NseValidationError):
        DiskResponseCache(root="   ")

    cache = DiskResponseCache(root=tmp_path / "cache")
    cache.put_text("k1", "v1")
    meta_files = list((tmp_path / "cache").rglob("*.json"))
    assert meta_files
    meta_files[0].write_text("{corrupt", encoding="utf-8")
    assert cache.get_text("k1", ttl_seconds=3600) is None


def test_disk_cache_symlink_protection_walks_parents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "cache" / "sub"
    root.mkdir(parents=True)
    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self == tmp_path / "cache":
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    with pytest.raises(NseValidationError, match="symlink"):
        DiskResponseCache(root=root)


def test_disk_cache_rejects_real_symlink_if_supported(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    try:
        os.symlink(real_dir, link_dir)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(NseValidationError, match="symlink"):
        DiskResponseCache(root=link_dir / "nested")


def test_session_warms_non_root_and_paces_requests() -> None:
    seen_urls: list[str] = []
    sleeps: list[float] = []
    fake_now = [100.0]

    def clock() -> float:
        return fake_now[0]

    def sleep(secs: float) -> None:
        sleeps.append(secs)
        fake_now[0] += secs

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sess = NseHttpSession(
            http_client=client,
            min_request_interval_seconds=0.35,
            clock_fn=clock,
            sleep_fn=sleep,
        )
        assert sess.get_text("https://www.nseindia.com/api/event-calendar") == '{"ok":true}'
        assert sess.get_text("https://www.nseindia.com/api/event-calendar") == '{"ok":true}'

    assert seen_urls[0] == NSE_DEFAULT_WARMUP_URL
    assert seen_urls[0] != "https://www.nseindia.com/"
    assert seen_urls.count(NSE_DEFAULT_WARMUP_URL) == 1
    assert len(sleeps) >= 2
    assert all(s >= 0.35 - 1e-9 for s in sleeps)


def test_session_rewarms_once_on_403_and_backs_off_on_429_5xx() -> None:
    calls: list[str] = []
    sleeps: list[float] = []
    api_attempts = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        calls.append(url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        api_attempts[0] += 1
        if api_attempts[0] == 1:
            return httpx.Response(403, text="denied")
        if api_attempts[0] == 2:
            return httpx.Response(429, text="slow down")
        if api_attempts[0] == 3:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, text="recovered")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sess = NseHttpSession(
            http_client=client,
            min_request_interval_seconds=0.0,
            max_retries=3,
            sleep_fn=sleeps.append,
        )
        text = sess.get_text("https://www.nseindia.com/api/event-calendar")

    assert text == "recovered"
    assert calls.count(NSE_DEFAULT_WARMUP_URL) == 2
    assert sleeps == [0.5, 1.5]


def test_session_raises_after_retry_exhaustion() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        return httpx.Response(500, text="boom")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sess = NseHttpSession(
            http_client=client,
            min_request_interval_seconds=0.0,
            max_retries=1,
            sleep_fn=lambda _s: None,
        )
        with pytest.raises(NseFetchError, match="500"):
            sess.get_text("https://www.nseindia.com/api/event-calendar")


def test_session_fetch_xbrl_bytes_enforces_allowlist_and_size_cap() -> None:
    big_bytes = b"x" * (MAX_XBRL_BYTES + 1)
    good_bytes = b"<xbrl/>"
    xbrl_url = "https://nsearchives.nseindia.in/corporate/xbrl/test.xml"

    def handler(req: httpx.Request) -> httpx.Response:
        if "big" in str(req.url):
            return httpx.Response(200, content=big_bytes)
        if "redirect" in str(req.url):
            return httpx.Response(302, headers={"Location": "https://evil.example.com/p.xml"})
        return httpx.Response(200, content=good_bytes)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sess = NseHttpSession(
            http_client=client,
            min_request_interval_seconds=0.0,
            warm_cookies=False,
        )
        assert sess.fetch_xbrl_bytes(xbrl_url) == good_bytes
        with pytest.raises(NseValidationError, match=r"allowlist|host"):
            sess.fetch_xbrl_bytes("https://evil.example.com/corporate/xbrl/test.xml")
        with pytest.raises(NseFetchError, match=r"10 MB|exceeds"):
            sess.fetch_xbrl_bytes("https://nsearchives.nseindia.in/corporate/xbrl/big.xml")
        with pytest.raises(NseValidationError):
            sess.fetch_xbrl_bytes("https://nsearchives.nseindia.in/corporate/xbrl/redirect.xml")


def test_session_validates_numeric_config() -> None:
    with pytest.raises(NseValidationError):
        NseHttpSession(timeout_seconds=0.0)
    with pytest.raises(NseValidationError):
        NseHttpSession(min_request_interval_seconds=-0.1)
    with pytest.raises(NseValidationError):
        NseHttpSession(max_retries=-1)
    with pytest.raises(NseValidationError):
        NseHttpSession(max_xbrl_bytes=0)


def test_autouse_socket_blocker_prevents_live_connect() -> None:
    import socket

    sock = socket.socket()
    try:
        with pytest.raises(RuntimeError, match="blocked in offline pytest"):
            sock.connect(("127.0.0.1", 80))
    finally:
        sock.close()


def test_session_owned_client_shares_cookie_jar_and_closes_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[httpx.Client] = []
    closed_flags: list[bool] = []
    seen_cookies: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="ok", headers={"Set-Cookie": "nsit=abc123; Path=/"})
        seen_cookies.append(req.headers.get("cookie"))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def fake_client(**kwargs: object) -> httpx.Client:
        client = real_client(transport=transport)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "Client", fake_client)

    with NseHttpSession(min_request_interval_seconds=0.0) as sess:
        assert sess.get_text("https://www.nseindia.com/api/event-calendar") == '{"ok":true}'
        assert sess.get_text("https://www.nseindia.com/api/event-calendar") == '{"ok":true}'
        closed_flags.append(created[0].is_closed)

    assert len(created) == 1
    assert closed_flags == [False]
    assert created[0].is_closed is True
    assert seen_cookies == ["nsit=abc123", "nsit=abc123"]


def test_session_close_does_not_close_injected_client() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok")

    injected = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with NseHttpSession(
            http_client=injected,
            min_request_interval_seconds=0.0,
            warm_cookies=False,
        ) as sess:
            assert sess.get_text("https://www.nseindia.com/api/event-calendar") == "ok"
        assert injected.is_closed is False
    finally:
        injected.close()


def test_session_warm_origin_wraps_connect_error_as_nse_fetch_error() -> None:
    def failing_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns down", request=req)

    with httpx.Client(transport=httpx.MockTransport(failing_handler)) as http_client:
        sess = NseHttpSession(
            http_client=http_client,
            min_request_interval_seconds=0.0,
            max_retries=0,
            warm_cookies=True,
        )
        with pytest.raises(NseFetchError, match="Warmup request failed"):
            sess.get_text("https://www.nseindia.com/api/corporate-pledgedata")


def test_session_reset_rotates_owned_and_clears_injected_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Owned client gets closed & recreated on reset_session()
    created: list[httpx.Client] = []
    real_client = httpx.Client

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="ok", headers={"Set-Cookie": "nsit=v1; Path=/"})
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)

    def make_client(**_kw: object) -> httpx.Client:
        c = real_client(transport=transport)
        created.append(c)
        return c

    monkeypatch.setattr(httpx, "Client", make_client)

    with NseHttpSession(min_request_interval_seconds=0.0) as sess:
        sess.get_text("https://www.nseindia.com/api/event-calendar")
        sess.reset_session()
        sess.get_text("https://www.nseindia.com/api/event-calendar")
    assert len(created) == 2
    assert created[0].is_closed is True
    assert created[1].is_closed is True

    # Injected client stays OPEN while cookies are cleared
    injected = httpx.Client(transport=transport)
    try:
        sess_inj = NseHttpSession(http_client=injected, min_request_interval_seconds=0.0)
        sess_inj.get_text("https://www.nseindia.com/api/event-calendar")
        assert "nsit" in injected.cookies
        sess_inj.reset_session()
        assert injected.is_closed is False
        assert "nsit" not in injected.cookies
    finally:
        injected.close()


def test_session_streams_gzip_bomb_and_caps_get_text() -> None:
    import gzip

    bomb_bytes = gzip.compress(b"A" * 500_000)
    assert len(bomb_bytes) < 5_000

    def handler(req: httpx.Request) -> httpx.Response:
        if "bomb" in str(req.url):
            return httpx.Response(
                200,
                content=bomb_bytes,
                headers={
                    "Content-Encoding": "gzip",
                    "Content-Length": str(len(bomb_bytes)),
                },
            )
        if "badcl" in str(req.url):
            return httpx.Response(200, content=b"<xbrl/>", headers={"Content-Length": "abc"})
        if "bigtext" in str(req.url):
            return httpx.Response(200, content=b"Z" * 200_000)
        return httpx.Response(200, content=b"<xbrl/>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        sess = NseHttpSession(
            http_client=client,
            min_request_interval_seconds=0.0,
            max_xbrl_bytes=50_000,
            warm_cookies=False,
        )
        with pytest.raises(NseFetchError, match="exceeds"):
            sess.fetch_xbrl_bytes("https://nsearchives.nseindia.in/corporate/xbrl/bomb.xml")
        assert sess.fetch_xbrl_bytes(
            "https://nsearchives.nseindia.in/corporate/xbrl/badcl.xml"
        ) == b"<xbrl/>"
        sess_small_text = NseHttpSession(
            http_client=client,
            min_request_interval_seconds=0.0,
            max_text_bytes=50_000,
            warm_cookies=False,
        )
        with pytest.raises(NseFetchError, match="exceeds"):
            sess_small_text.get_text("https://www.nseindia.com/api/bigtext")


def test_disk_cache_handles_naive_meta_and_invalid_utf8(tmp_path: Path) -> None:
    import hashlib
    import json

    cache = DiskResponseCache(root=tmp_path / "cache")
    cache.put_text("naive_k", "hello")
    meta_files = list((tmp_path / "cache" / "responses").glob("*.meta.json"))
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    meta["cached_at_utc"] = "2026-12-31T10:00:00"
    meta_files[0].write_text(json.dumps(meta), encoding="utf-8")
    assert cache.get_text("naive_k", ttl_seconds=3600) is None

    cache.put_text("bad_utf8", "hello")
    body_path, meta_path = cache._response_paths("bad_utf8")
    raw = b"\xff\xfe"
    body_path.write_bytes(raw)
    meta2 = json.loads(meta_path.read_text(encoding="utf-8"))
    meta2["sha256"] = hashlib.sha256(raw).hexdigest()
    meta_path.write_text(json.dumps(meta2), encoding="utf-8")
    assert cache.get_text("bad_utf8", ttl_seconds=3600) is None
