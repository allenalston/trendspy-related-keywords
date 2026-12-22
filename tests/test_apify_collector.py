"""Tests for the Apify provider: one run per group of keywords, mapping of rows, failures."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from trends_monitor.collector import ApifyCollector, build_collector
from trends_monitor.config import AppConfig, KeywordSpec, load_config
from trends_monitor.models import ErrorType, KeywordStatus, KeywordTarget
from trends_monitor.runner import TrendsMonitorRunner
from trends_monitor.storage import SQLiteStore


def _config() -> AppConfig:
    cfg = AppConfig()
    cfg.trends.provider = "apify"
    cfg.trends.apify_token = "test_token\n"  # the line break a YAML block leaves at the end
    return cfg


def _row(keyword: str, ranking: str, query: str, value: int, is_breakout: bool = False) -> dict[str, Any]:
    return {
        "type": "related_queries",
        "keyword": keyword,
        "ranking": ranking,
        "query": query,
        "value": value,
        "is_breakout": is_breakout,
    }


class FakeApify:
    """Answers the calls a run needs: start, wait, dataset items, run summary."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        summary: dict[str, Any] | None = None,
        status: str = "SUCCEEDED",
        status_message: str = "",
        start_code: int = 201,
        polls: int = 0,
        read_errors: int = 0,
        offline: int = 0,
        proxy_pages: int = 0,
    ) -> None:
        self.rows = rows
        self.summary = summary
        self.status = status
        self.status_message = status_message
        self.start_code = start_code
        self.polls = polls
        self.read_errors = read_errors
        self.offline = offline
        self.proxy_pages = proxy_pages
        self.inputs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []

    def _run(self, status: str) -> dict[str, Any]:
        return {
            "data": {
                "id": "run1",
                "status": status,
                "statusMessage": self.status_message,
                "defaultDatasetId": "ds1",
                "defaultKeyValueStoreId": "kv1",
            }
        }

    def __call__(self, method: str, url: str, **kwargs: Any) -> MagicMock:
        assert kwargs["headers"] == {"Authorization": "Bearer test_token"}
        assert "test_token" not in url
        self.calls.append((method, url))
        code, body = 200, None
        if method == "POST":
            self.inputs.append(kwargs["json"])
            code = self.start_code
            body = self._run("READY")
        elif self.offline:
            self.offline -= 1
            raise requests.ConnectionError("no network")
        elif self.proxy_pages:
            self.proxy_pages -= 1
            page = MagicMock(status_code=200)
            page.json.side_effect = requests.exceptions.JSONDecodeError("not JSON", "<html>", 0)
            return page
        elif "/actor-runs/" in url:
            body = self._run("RUNNING" if self.polls > 0 else self.status)
            self.polls -= 1
        elif "/datasets/" in url:
            if self.read_errors:
                self.read_errors -= 1
                code = 503
            body = self.rows
        elif self.summary is None:
            code = 404
        else:
            body = self.summary
        resp = MagicMock()
        resp.status_code = code
        resp.text = "error"
        resp.json.return_value = body
        return resp


COMPLETE = {"complete": True, "notDelivered": []}


def test_one_run_takes_all_keywords_of_a_group_when_the_first_is_asked_for() -> None:
    targets = [
        KeywordTarget("generator"),
        KeywordTarget("Python", geo="US", cat=31),
        KeywordTarget("converter"),
        KeywordTarget("generator"),
        KeywordTarget("maker", timeframe="last-3-d", resolved_timeframe="2026-12-19 2026-12-22"),
    ]
    api = FakeApify([_row("generator", "rising", "ai generator", 900)], summary=COMPLETE)
    collector = ApifyCollector(_config(), sleep_fn=lambda _: None)
    with patch("requests.request", side_effect=api):
        collector.prepare(targets)
        started = [len(api.inputs)]
        results = []
        for t in targets:
            results.append(collector.fetch_keyword(t.keyword, geo=t.geo, timeframe=t.resolved_timeframe, cat=t.cat))
            started.append(len(api.inputs))

    assert started == [0, 1, 2, 2, 2, 3]
    first, python, custom = api.inputs
    assert first["keywords"] == ["generator", "converter"]
    assert first["geo"] == "worldwide"
    assert first["timeframe"] == "now 7-d"
    assert "categoryId" not in first
    assert python["geo"] == "US"
    assert python["categoryId"] == 31
    assert custom["customTimeRange"] == "2026-12-19 2026-12-22"
    assert "timeframe" not in custom
    assert [r.status for r in results] == [KeywordStatus.SUCCESS] * 5
    assert results[0].rising[0].query == results[3].rising[0].query == "ai generator"
    assert results[2].rising == []


def test_rows_become_records() -> None:
    rows = [
        _row("AI", "rising", "ai agent", 1200),
        _row("AI", "rising", "nano banana", 48500, True),
        _row("AI", "top", "ai chat", 100),
        _row("AI", "top", "", 90),
        _row("ai", "top", "another keyword", 100),
        {"type": "interest_over_time", "keyword": "AI", "value": 50},
    ]
    with patch("requests.request", side_effect=FakeApify(rows, summary=COMPLETE, polls=3)):
        res = ApifyCollector(_config(), sleep_fn=lambda _: None).fetch_keyword("AI", geo="US", timeframe="now 7-d")
    assert res.status == KeywordStatus.SUCCESS
    assert [(r.query, r.value, r.is_breakout) for r in res.rising] == [
        ("ai agent", 1200, False),
        ("nano banana", 48500, True),
    ]
    assert [(r.query, r.value, r.is_breakout) for r in res.top] == [("ai chat", 100, False)]


def test_keyword_left_out_by_the_run_is_failed_and_can_be_resumed() -> None:
    summary = {"notDelivered": [{"keyword": "converter", "geo": "worldwide", "reason": "refused"}]}
    api = FakeApify([_row("generator", "top", "ai generator", 100)], summary=summary)
    collector = ApifyCollector(_config(), sleep_fn=lambda _: None)
    with patch("requests.request", side_effect=api):
        collector.prepare([KeywordTarget("generator"), KeywordTarget("converter")])
        ok = collector.fetch_keyword("generator", geo="", timeframe="now 7-d")
        lost = collector.fetch_keyword("converter", geo="", timeframe="now 7-d")
        collector.prepare([KeywordTarget("converter")])
        collector.fetch_keyword("converter", geo="", timeframe="now 7-d")
    assert ok.status == KeywordStatus.SUCCESS
    assert lost.status == KeywordStatus.FAILED
    assert lost.error_type == ErrorType.QUOTA_EXCEEDED
    assert "run1" in (lost.error_message or "") and "refused" in (lost.error_message or "")
    assert [i["keywords"] for i in api.inputs] == [["generator", "converter"], ["converter"]]


def test_keyword_delivered_in_part_is_failed() -> None:
    # The Actor delivers top queries first, so a keyword cut by the spending limit has none of its rising ones
    summary = {"notDelivered": [{"keyword": "b", "geo": "US", "reason": "chargeLimitPartial"}]}
    api = FakeApify([_row("a", "rising", "a b", 100), _row("b", "top", "b c", 100)], summary=summary)
    collector = ApifyCollector(_config(), sleep_fn=lambda _: None)
    with patch("requests.request", side_effect=api):
        collector.prepare([KeywordTarget("a"), KeywordTarget("b")])
        results = [collector.fetch_keyword(k, geo="", timeframe="now 7-d") for k in ("a", "b")]
    assert [r.status for r in results] == [KeywordStatus.SUCCESS, KeywordStatus.FAILED]


def test_without_a_run_summary_only_keywords_with_rows_succeed() -> None:
    api = FakeApify([_row("a", "top", "a b", 100)], summary=None)
    collector = ApifyCollector(_config(), sleep_fn=lambda _: None)
    with patch("requests.request", side_effect=api):
        collector.prepare([KeywordTarget("a"), KeywordTarget("b")])
        results = [collector.fetch_keyword(k, geo="", timeframe="now 7-d") for k in ("a", "b")]
    assert [r.status for r in results] == [KeywordStatus.SUCCESS, KeywordStatus.FAILED]
    assert "run1" in (results[1].error_message or "")


def test_failures_reach_every_keyword_once() -> None:
    cases: list[tuple[FakeApify, ErrorType, str]] = [
        (FakeApify([], start_code=401), ErrorType.AUTH_ERROR, "401"),
        (FakeApify([], start_code=402), ErrorType.QUOTA_EXCEEDED, "402"),
        (FakeApify([], start_code=500), ErrorType.UNKNOWN_ERROR, "500"),
        (FakeApify([], status="FAILED", status_message="No data"), ErrorType.UNKNOWN_ERROR, "No data"),
        (FakeApify([], status_message="Bad geo"), ErrorType.UNKNOWN_ERROR, "Bad geo"),
    ]
    for api, error_type, text in cases:
        collector = ApifyCollector(_config(), sleep_fn=lambda _: None)
        with patch("requests.request", side_effect=api):
            collector.prepare([KeywordTarget("a"), KeywordTarget("b")])
            results = [collector.fetch_keyword(k, geo="", timeframe="now 7-d") for k in ("a", "b")]
        assert len(api.inputs) == 1
        for res in results:
            assert res.status == KeywordStatus.FAILED
            assert res.error_type == error_type
            assert text in (res.error_message or "")


def test_run_cut_short_keeps_the_rows_it_delivered() -> None:
    api = FakeApify([_row("a", "top", "a b", 100)], status="TIMED-OUT", status_message="Timed out")
    collector = ApifyCollector(_config(), sleep_fn=lambda _: None)
    with patch("requests.request", side_effect=api):
        collector.prepare([KeywordTarget("a"), KeywordTarget("b")])
        done = collector.fetch_keyword("a", geo="", timeframe="now 7-d")
        lost = collector.fetch_keyword("b", geo="", timeframe="now 7-d")
    assert done.status == KeywordStatus.SUCCESS
    assert lost.status == KeywordStatus.FAILED


def test_reads_are_repeated_and_the_run_is_started_once() -> None:
    for trouble in ({"read_errors": 2}, {"offline": 2}, {"proxy_pages": 2}):
        sleeps: list[float] = []
        api = FakeApify([_row("a", "top", "a b", 100)], summary=COMPLETE, **trouble)
        with patch("requests.request", side_effect=api):
            res = ApifyCollector(_config(), sleep_fn=sleeps.append).fetch_keyword("a", geo="", timeframe="now 7-d")
        assert res.status == KeywordStatus.SUCCESS
        assert len(api.inputs) == 1
        assert sleeps == [3.0, 6.0]


def test_long_outage_fails_with_the_run_id() -> None:
    sleeps: list[float] = []
    api = FakeApify([], offline=99)
    with patch("requests.request", side_effect=api):
        res = ApifyCollector(_config(), sleep_fn=sleeps.append).fetch_keyword("a", geo="", timeframe="now 7-d")
    assert res.error_type == ErrorType.NETWORK_ERROR
    assert "run1" in (res.error_message or "")
    assert len(api.inputs) == 1
    assert 240 <= sum(sleeps) <= 360


def test_run_that_never_ends_stops_the_wait() -> None:
    api = FakeApify([], polls=99)
    collector = ApifyCollector(_config(), sleep_fn=lambda _: None, max_wait_seconds=300)
    with patch("requests.request", side_effect=api):
        res = collector.fetch_keyword("a", geo="", timeframe="now 7-d")
    assert res.status == KeywordStatus.FAILED
    assert "300s" in (res.error_message or "")
    assert len(api.calls) == 6


def test_missing_token_makes_no_request() -> None:
    cfg = _config()
    cfg.trends.apify_token = ""
    with patch("requests.request") as request:
        collector = ApifyCollector(cfg)
        res = collector.fetch_keyword("a", geo="", timeframe="now 7-d")
    request.assert_not_called()
    assert collector.check()[0] is False
    assert res.error_type == ErrorType.AUTH_ERROR


def test_provider_and_token_come_from_config_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("trends:\n  provider: apify\n", encoding="utf-8")
    monkeypatch.setenv("TRENDS_APIFY_TOKEN", "test_token")
    collector = build_collector(load_config(cfg_file, env_file=None))
    assert isinstance(collector, ApifyCollector)
    assert collector.check()[0] is True


def test_monitor_run_starts_one_run_and_resume_asks_only_for_what_is_missing(tmp_path: Path) -> None:
    cfg = _config()
    cfg.keywords = ["generator", "converter", "maker"]
    cfg.storage.data_dir = str(tmp_path / "data")
    cfg.storage.db_path = str(tmp_path / "data" / "history.sqlite3")
    sleeps: list[float] = []
    now = datetime(2026, 12, 22, 10, 0, 0)

    first = FakeApify(
        [_row("generator", "rising", "ai generator", 900), _row("maker", "rising", "logo maker ai", 650)],
        summary={"notDelivered": [{"keyword": "converter", "geo": "worldwide", "reason": "timeout"}]},
    )
    with patch("requests.request", side_effect=first):
        done = TrendsMonitorRunner(cfg, sleep_fn=sleeps.append, now_fn=lambda: now).run(no_notify=True)
    assert [i["keywords"] for i in first.inputs] == [["generator", "converter", "maker"]]
    assert done.status == "partial"
    assert done.report.succeeded_keywords == 2
    assert len(done.report.new_rising) == 2
    assert sleeps == []

    second = FakeApify([_row("converter", "rising", "heic converter", 700)], summary=COMPLETE)
    with patch("requests.request", side_effect=second):
        resumed = TrendsMonitorRunner(cfg, sleep_fn=sleeps.append, now_fn=lambda: now).run(resume=True, no_notify=True)
    assert [i["keywords"] for i in second.inputs] == [["converter"]]
    assert resumed.status == "completed"
    assert len(resumed.report.new_rising) == 3


def test_keywords_of_a_finished_run_are_saved_before_the_next_run_starts(tmp_path: Path) -> None:
    cfg = _config()
    cfg.keywords = ["generator", KeywordSpec(keyword="Python", cat=31)]
    cfg.storage.data_dir = str(tmp_path / "data")
    cfg.storage.db_path = str(tmp_path / "data" / "history.sqlite3")
    api = FakeApify([_row("generator", "rising", "ai generator", 900)], summary=COMPLETE)

    def interrupted(method: str, url: str, **kwargs: Any) -> MagicMock:
        if method == "POST" and api.inputs:
            raise KeyboardInterrupt
        return api(method, url, **kwargs)

    with patch("requests.request", side_effect=interrupted), pytest.raises(KeyboardInterrupt):
        TrendsMonitorRunner(cfg, sleep_fn=lambda _: None).run(no_notify=True)
    store = SQLiteStore(cfg.storage.db_path)
    run = store.find_latest_incomplete_run()
    assert run is not None
    assert [t.keyword for t in store.get_pending_targets(run["run_id"])] == ["Python"]
