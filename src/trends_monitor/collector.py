"""Google Trends collectors (trendspy with proxy pool + optional SerpApi and Apify providers)."""

from __future__ import annotations

import logging
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
import requests
from trendspy import Trends

from trends_monitor.config import AppConfig
from trends_monitor.models import (
    ErrorType,
    KeywordCollectionResult,
    KeywordStatus,
    KeywordTarget,
    QueryRecord,
    QueryType,
)

logger = logging.getLogger(__name__)

DEFAULT_REFERERS = [
    "https://www.google.com/",
    "https://trends.google.com/trends/explore",
]

SERPAPI_ENDPOINT = "https://serpapi.com/search.json"

APIFY_API = "https://api.apify.com/v2"
APIFY_ACTOR = "orbots~google-trends-scraper"
# The Actor's name for the past 30 days
APIFY_TIMEFRAMES = {"now 30-d": "today 1-m"}
APIFY_RUNNING = {"READY", "RUNNING", "TIMING-OUT", "ABORTING"}
# Seconds between the tries of a read, about 5 minutes in all: the run is paid for and goes on without us
APIFY_READ_DELAYS = (3.0, 6.0, 12.0, 24.0, 48.0, 60.0, 60.0, 60.0)


def resolve_timeframe(timeframe: str, now: datetime | None = None) -> str:
    """Resolve dynamic timeframe shortcuts such as `last-3-d` into Google Trends date ranges."""
    cleaned = timeframe.strip()
    match = re.fullmatch(r"last-(\d+)-d", cleaned, flags=re.IGNORECASE)
    if not match:
        return cleaned

    days = int(match.group(1))
    if days <= 0:
        logger.warning("Invalid timeframe %r (days must be > 0); falling back to 'now 7-d'", timeframe)
        return "now 7-d"

    ref = now or datetime.now()
    start = ref - timedelta(days=days)
    return f"{start.strftime('%Y-%m-%d')} {ref.strftime('%Y-%m-%d')}"


def classify_error(exc: Exception) -> ErrorType:
    """Classify collector exceptions into actionable error categories."""
    exc_name = type(exc).__name__.lower()
    msg = str(exc).lower()

    if any(token in msg for token in ("401", "403", "invalid api key", "unauthorized")):
        return ErrorType.AUTH_ERROR

    if "quota" in exc_name or "quota exceeded" in msg or "429" in msg or "too many requests" in msg:
        return ErrorType.QUOTA_EXCEEDED

    if (
        "nonetype" in msg
        and ("raise_for_status" in msg or "subscriptable" in msg or "attribute" in msg)
    ) or "empty response" in msg:
        return ErrorType.EMPTY_RESPONSE

    if isinstance(exc, requests.RequestException) or any(
        token in msg for token in ("connection", "timeout", "proxy", "ssl", "max retries exceeded")
    ):
        return ErrorType.NETWORK_ERROR

    return ErrorType.UNKNOWN_ERROR


def parse_trend_value(raw_value: Any, breakout_threshold: int = 5000) -> tuple[int, bool]:
    """Parse a Google Trends query value (int, numeric string, '+500%', or 'Breakout')."""
    if isinstance(raw_value, bool):
        return int(raw_value), False

    if isinstance(raw_value, (int, float)):
        val = int(round(raw_value))
        return val, val >= breakout_threshold

    text = str(raw_value).strip()
    if text.lower() == "breakout":
        return breakout_threshold, True

    digits = re.sub(r"[^\d\-]", "", text)
    if digits and digits != "-":
        val = int(digits)
        return val, val >= breakout_threshold

    return 0, False


def parse_related_dataframe(
    df: Any,
    query_type: QueryType,
    breakout_threshold: int = 5000,
) -> list[QueryRecord]:
    """Safely convert a trendspy DataFrame (which may be None or empty with no columns) into records."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []

    if "query" not in df.columns or "value" not in df.columns:
        logger.debug("DataFrame for %s missing expected columns: %s", query_type.value, list(df.columns))
        return []

    records: list[QueryRecord] = []
    for _, row in df.iterrows():
        query_text = str(row["query"]).strip()
        if not query_text:
            continue
        value, is_breakout = parse_trend_value(row["value"], breakout_threshold=breakout_threshold)
        records.append(
            QueryRecord(
                query=query_text,
                value=value,
                query_type=query_type,
                is_breakout=is_breakout if query_type == QueryType.RISING else False,
            )
        )
    return records


class TrendsCollector(ABC):
    """Abstract interface for fetching related queries."""

    provider_name: str = "base"
    # False for providers that do their own pacing: the runner then does not sleep between keywords
    needs_pacing: bool = True

    def prepare(self, targets: list[KeywordTarget]) -> None:  # noqa: B027
        """Hook called once before the keyword loop, for providers that take a whole list in one call."""

    @abstractmethod
    def fetch_keyword(
        self,
        keyword: str,
        *,
        geo: str,
        timeframe: str,
        cat: int = 0,
    ) -> KeywordCollectionResult:
        """Fetch top and rising related queries for a single keyword."""

    def check(self) -> tuple[bool, str]:
        """Validate provider configuration without spending quota."""
        return True, f"Provider `{self.provider_name}` ready"


class TrendspyCollector(TrendsCollector):
    """Free collector backed by `trendspy` with bounded retries and proxy-pool rotation."""

    provider_name = "trendspy"

    def __init__(
        self,
        config: AppConfig,
        *,
        client_factory: Callable[[str | None], Any] | Callable[[], Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._proxies = config.trends.resolved_proxies
        self._proxy_index = 0
        self._client_factory = client_factory
        self._client = self._instantiate_client(self._current_proxy())

    def _current_proxy(self) -> str | None:
        if not self._proxies:
            return None
        return self._proxies[self._proxy_index % len(self._proxies)]

    def _rotate_proxy(self) -> str | None:
        if len(self._proxies) > 1:
            self._proxy_index = (self._proxy_index + 1) % len(self._proxies)
            logger.info(
                "Rotated to proxy #%d/%d",
                self._proxy_index + 1,
                len(self._proxies),
            )
        return self._current_proxy()

    def _instantiate_client(self, proxy: str | None) -> Any:
        if self._client_factory is not None:
            try:
                return self._client_factory(proxy)  # type: ignore[call-arg]
            except TypeError:
                return self._client_factory()  # type: ignore[call-arg]
        return Trends(
            language=self.config.trends.language,
            # Keep a polite delay between trendspy's internal token + widget sub-requests
            request_delay=2.0,
            max_retries=1,
            proxy=proxy,
        )

    def _build_headers(self) -> dict[str, str]:
        return {
            "referer": random.choice(DEFAULT_REFERERS),
        }

    def check(self) -> tuple[bool, str]:
        proxy_info = (
            f"{len(self._proxies)} proxy endpoint(s) configured"
            if self._proxies
            else "direct connection (no proxy)"
        )
        return True, f"Provider `trendspy` ready ({proxy_info})"

    def fetch_keyword(
        self,
        keyword: str,
        *,
        geo: str,
        timeframe: str,
        cat: int = 0,
    ) -> KeywordCollectionResult:
        max_retries = self.config.rate_limit.max_retries
        breakout_threshold = self.config.monitor.breakout_threshold
        last_error_type = ErrorType.UNKNOWN_ERROR
        last_error_msg = ""

        for attempt in range(1, max_retries + 1):
            try:
                raw = self._client.related_queries(
                    keyword,
                    timeframe=timeframe,
                    geo=geo,
                    cat=cat,
                    headers=self._build_headers(),
                )
                if raw is None or not isinstance(raw, dict):
                    raise ValueError("Empty response returned by trendspy")

                rising = parse_related_dataframe(
                    raw.get("rising"),
                    QueryType.RISING,
                    breakout_threshold=breakout_threshold,
                )
                top = parse_related_dataframe(
                    raw.get("top"),
                    QueryType.TOP,
                    breakout_threshold=breakout_threshold,
                )
                return KeywordCollectionResult(
                    keyword=keyword,
                    status=KeywordStatus.SUCCESS,
                    rising=rising,
                    top=top,
                    attempts=attempt,
                )

            except Exception as exc:
                last_error_type = classify_error(exc)
                last_error_msg = str(exc) or type(exc).__name__
                logger.warning(
                    "Keyword %r failed on attempt %d/%d [%s]: %s",
                    keyword,
                    attempt,
                    max_retries,
                    last_error_type.value,
                    last_error_msg,
                )

                if attempt < max_retries:
                    rotated_proxy = self._rotate_proxy()
                    backoff = self._compute_backoff(
                        last_error_type,
                        attempt,
                        has_proxy_pool=len(self._proxies) > 1,
                    )
                    logger.info("Backing off %.1fs before retrying %r", backoff, keyword)
                    self._sleep(backoff)
                    self._client = self._instantiate_client(rotated_proxy)

        return KeywordCollectionResult(
            keyword=keyword,
            status=KeywordStatus.FAILED,
            error_type=last_error_type,
            error_message=last_error_msg,
            attempts=max_retries,
        )

    def _compute_backoff(
        self,
        error_type: ErrorType,
        attempt: int,
        *,
        has_proxy_pool: bool = False,
    ) -> float:
        base = self.config.rate_limit.quota_backoff_seconds
        jitter = random.uniform(0.0, 5.0)
        if error_type == ErrorType.QUOTA_EXCEEDED:
            if has_proxy_pool:
                # Shorter backoff when rotating to a fresh proxy IP
                return min(base, 10.0) + jitter
            return base * (2 ** (attempt - 1)) + jitter
        if error_type == ErrorType.EMPTY_RESPONSE:
            return min(base, 15.0) * attempt + jitter
        return 5.0 * (2 ** (attempt - 1)) + jitter


class SerpApiCollector(TrendsCollector):
    """Commercial-grade Google Trends collector via SerpApi (zero Google 429 headaches)."""

    provider_name = "serpapi"

    def __init__(
        self,
        config: AppConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout: int = 30,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self.timeout = timeout

    def check(self) -> tuple[bool, str]:
        if not self.config.trends.serpapi_api_key:
            return False, "Missing SerpApi key (set trends.serpapi_api_key or TRENDS_SERPAPI_KEY)"
        return True, "Provider `serpapi` API key configured"

    def _parse_serpapi_items(
        self,
        items: Any,
        query_type: QueryType,
        breakout_threshold: int,
    ) -> list[QueryRecord]:
        if not isinstance(items, list):
            return []
        records: list[QueryRecord] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            query_text = str(entry.get("query", "")).strip()
            if not query_text:
                continue
            raw_val = entry.get("value")
            if raw_val is None or str(raw_val).strip() == "":
                raw_val = entry.get("extracted_value", 0)
            # SerpApi reports "Breakout" in `value` and may set `extracted_value: 5000`
            value, is_breakout = parse_trend_value(raw_val, breakout_threshold=breakout_threshold)
            extracted = entry.get("extracted_value")
            if isinstance(extracted, (int, float)) and extracted > value:
                value = int(round(extracted))
                if value >= breakout_threshold:
                    is_breakout = True
            records.append(
                QueryRecord(
                    query=query_text,
                    value=value,
                    query_type=query_type,
                    is_breakout=is_breakout if query_type == QueryType.RISING else False,
                )
            )
        return records

    def fetch_keyword(
        self,
        keyword: str,
        *,
        geo: str,
        timeframe: str,
        cat: int = 0,
    ) -> KeywordCollectionResult:
        api_key = self.config.trends.serpapi_api_key
        if not api_key:
            return KeywordCollectionResult(
                keyword=keyword,
                status=KeywordStatus.FAILED,
                error_type=ErrorType.AUTH_ERROR,
                error_message="Missing SerpApi key (set TRENDS_SERPAPI_KEY)",
                attempts=1,
            )

        max_retries = self.config.rate_limit.max_retries
        breakout_threshold = self.config.monitor.breakout_threshold
        params: dict[str, Any] = {
            "engine": "google_trends",
            "q": keyword,
            "data_type": "RELATED_QUERIES",
            "date": timeframe,
            "hl": self.config.trends.language,
            "api_key": api_key,
        }
        if geo:
            params["geo"] = geo
        if cat:
            params["cat"] = str(cat)

        last_error_type = ErrorType.UNKNOWN_ERROR
        last_error_msg = ""

        for attempt in range(1, max_retries + 1):
            try:
                resp = requests.get(SERPAPI_ENDPOINT, params=params, timeout=self.timeout)
                if resp.status_code in (401, 403):
                    return KeywordCollectionResult(
                        keyword=keyword,
                        status=KeywordStatus.FAILED,
                        error_type=ErrorType.AUTH_ERROR,
                        error_message=f"SerpApi authentication failed (HTTP {resp.status_code})",
                        attempts=attempt,
                    )
                resp.raise_for_status()
                payload = resp.json()
                if "error" in payload:
                    err_text = str(payload["error"])
                    err_type = classify_error(RuntimeError(err_text))
                    if err_type == ErrorType.AUTH_ERROR:
                        return KeywordCollectionResult(
                            keyword=keyword,
                            status=KeywordStatus.FAILED,
                            error_type=ErrorType.AUTH_ERROR,
                            error_message=err_text,
                            attempts=attempt,
                        )
                    raise RuntimeError(err_text)

                related = payload.get("related_queries", {}) or {}
                rising = self._parse_serpapi_items(
                    related.get("rising"),
                    QueryType.RISING,
                    breakout_threshold,
                )
                top = self._parse_serpapi_items(
                    related.get("top"),
                    QueryType.TOP,
                    breakout_threshold,
                )
                return KeywordCollectionResult(
                    keyword=keyword,
                    status=KeywordStatus.SUCCESS,
                    rising=rising,
                    top=top,
                    attempts=attempt,
                )

            except Exception as exc:
                last_error_type = classify_error(exc)
                last_error_msg = str(exc) or type(exc).__name__
                logger.warning(
                    "SerpApi keyword %r failed on attempt %d/%d [%s]: %s",
                    keyword,
                    attempt,
                    max_retries,
                    last_error_type.value,
                    last_error_msg,
                )
                if attempt < max_retries:
                    self._sleep(3.0 * attempt)

        return KeywordCollectionResult(
            keyword=keyword,
            status=KeywordStatus.FAILED,
            error_type=last_error_type,
            error_message=last_error_msg,
            attempts=max_retries,
        )


class ApifyCollector(TrendsCollector):
    """Google Trends via an Apify Actor: one run for all keywords with the same geo, timeframe and category."""

    provider_name = "apify"
    needs_pacing = False

    def __init__(
        self,
        config: AppConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout: int = 90,
        max_wait_seconds: int = 3900,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self.timeout = timeout
        self.max_wait_seconds = max_wait_seconds
        self._groups: dict[tuple[str, str, int], list[str]] = {}
        self._ready: dict[tuple[str, str, str, int], KeywordCollectionResult] = {}

    def check(self) -> tuple[bool, str]:
        if not self.config.trends.apify_token:
            return False, "Missing Apify token (set trends.apify_token or TRENDS_APIFY_TOKEN)"
        return True, "Provider `apify` token configured"

    def prepare(self, targets: list[KeywordTarget]) -> None:
        """Note which keywords go together. The run of a group starts when its first keyword is asked for."""
        self._groups, self._ready = {}, {}
        for target in targets:
            group = self._groups.setdefault((target.geo, target.resolved_timeframe, target.cat), [])
            if target.keyword not in group:
                group.append(target.keyword)

    def fetch_keyword(
        self,
        keyword: str,
        *,
        geo: str,
        timeframe: str,
        cat: int = 0,
    ) -> KeywordCollectionResult:
        key = (keyword, geo, timeframe, cat)
        if key not in self._ready:
            group = self._groups.get((geo, timeframe, cat), [])
            keywords = group if keyword in group else [keyword]
            self._ready.update(self._collect(keywords, geo, timeframe, cat))
        return self._ready[key]

    def _collect(
        self,
        keywords: list[str],
        geo: str,
        timeframe: str,
        cat: int,
    ) -> dict[tuple[str, str, str, int], KeywordCollectionResult]:
        rows: list[dict[str, Any]] = []
        missing: dict[str, str] = {}
        error: tuple[ErrorType, str] | None = None
        run_id = ""
        ok, message = self.check()
        if not ok:
            error = (ErrorType.AUTH_ERROR, message)
        else:
            try:
                run_id = self._start_run(keywords, geo, timeframe, cat)
                rows, missing, message = self._read_run(run_id)
                if message:
                    error = (ErrorType.UNKNOWN_ERROR, f"Apify run {run_id}: {message}")
            except Exception as exc:
                text = str(exc) or type(exc).__name__
                error = (classify_error(exc), f"Apify run {run_id}: {text}" if run_id else text)
            if error:
                logger.warning("Apify provider [%s]: %s", error[0].value, error[1])

        rows_by_keyword: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if row.get("type") == "related_queries":
                rows_by_keyword.setdefault(str(row.get("keyword")), []).append(row)

        results: dict[tuple[str, str, str, int], KeywordCollectionResult] = {}
        for keyword in keywords:
            own_rows = rows_by_keyword.get(keyword, [])
            reason = missing.get(keyword)
            if reason is None and (own_rows or error is None):
                result = KeywordCollectionResult(
                    keyword=keyword,
                    status=KeywordStatus.SUCCESS,
                    rising=self._records(own_rows, QueryType.RISING),
                    top=self._records(own_rows, QueryType.TOP),
                )
            else:
                error_type, text = error or (
                    ErrorType.QUOTA_EXCEEDED,
                    f"Apify run {run_id}: not collected in full ({reason})",
                )
                result = KeywordCollectionResult(
                    keyword=keyword,
                    status=KeywordStatus.FAILED,
                    error_type=error_type,
                    error_message=text,
                )
            results[(keyword, geo, timeframe, cat)] = result
        return results

    def _records(self, rows: list[dict[str, Any]], query_type: QueryType) -> list[QueryRecord]:
        threshold = self.config.monitor.breakout_threshold
        records: list[QueryRecord] = []
        for row in rows:
            query_text = str(row.get("query") or "").strip()
            if row.get("ranking") != query_type.value or not query_text:
                continue
            value, over_threshold = parse_trend_value(row.get("value", 0), breakout_threshold=threshold)
            is_breakout = query_type == QueryType.RISING and (bool(row.get("is_breakout")) or over_threshold)
            records.append(
                QueryRecord(
                    query=query_text,
                    value=max(value, threshold) if is_breakout else value,
                    query_type=query_type,
                    is_breakout=is_breakout,
                )
            )
        return records

    def _start_run(self, keywords: list[str], geo: str, timeframe: str, cat: int) -> str:
        run_input: dict[str, Any] = {
            "mode": "keywords",
            "keywords": keywords,
            "geo": geo or "worldwide",
            "dataTypes": ["related_queries"],
            "language": self.config.trends.language,
        }
        if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{4}-\d{2}-\d{2}", timeframe):
            run_input["customTimeRange"] = timeframe
        else:
            run_input["timeframe"] = APIFY_TIMEFRAMES.get(timeframe, timeframe)
        if cat:
            run_input["categoryId"] = cat
        run_id = str(self._api("POST", f"/acts/{APIFY_ACTOR}/runs", json=run_input)["data"]["id"])
        logger.info("Apify run %s started with %d keywords", run_id, len(keywords))
        return run_id

    def _read_run(self, run_id: str) -> tuple[list[dict[str, Any]], dict[str, str], str]:
        """Wait for the run. Return its rows, the keywords left out with the reason, and what went wrong ("" if nothing)."""
        waited = 0
        run = self._api("GET", f"/actor-runs/{run_id}", params={"waitForFinish": 60})["data"]
        while run["status"] in APIFY_RUNNING:
            waited += 60
            if waited >= self.max_wait_seconds:
                raise TimeoutError(f"timeout, still {run['status']} after {waited}s")
            run = self._api("GET", f"/actor-runs/{run_id}", params={"waitForFinish": 60})["data"]

        rows = self._api("GET", f"/datasets/{run['defaultDatasetId']}/items", params={"format": "json", "clean": 1})
        summary = None
        try:
            summary = self._api(
                "GET", f"/key-value-stores/{run['defaultKeyValueStoreId']}/records/RUN_SUMMARY", missing_ok=True
            )
        except Exception as exc:
            logger.warning("Could not read the summary of Apify run %s: %s", run_id, exc)
        missing = {str(item["keyword"]): str(item["reason"]) for item in (summary or {}).get("notDelivered", [])}
        if run["status"] != "SUCCEEDED":
            return rows, missing, f"{run['status']}: {run.get('statusMessage') or 'no message'}"
        if summary is None:
            # Without rows, the Actor refused the input and says why in the status message; nothing was charged
            return rows, missing, "no run summary" if rows else str(run.get("statusMessage") or "no rows")
        return rows, missing, ""

    def _api(self, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any) -> Any:
        """One call to the Apify API. Reads go on through a short outage; a run is started once, never repeated."""
        headers = {"Authorization": f"Bearer {self.config.trends.apify_token.strip()}"}
        delays = list(APIFY_READ_DELAYS) if method == "GET" else []
        while True:
            try:
                resp = requests.request(method, f"{APIFY_API}{path}", headers=headers, timeout=self.timeout, **kwargs)
                if resp.status_code < 400:
                    return resp.json()
            except requests.RequestException:
                # No answer, or one that is not JSON (the page of a proxy, for example)
                if not delays:
                    raise
            else:
                if missing_ok and resp.status_code == 404:
                    return None
                if resp.status_code == 402:
                    raise RuntimeError(f"Apify quota exceeded (HTTP 402): {resp.text[:200]}")
                if not delays or (resp.status_code != 429 and resp.status_code < 500):
                    raise RuntimeError(f"Apify returned HTTP {resp.status_code}: {resp.text[:200]}")
            self._sleep(delays.pop(0))


def build_collector(
    config: AppConfig,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> TrendsCollector:
    """Instantiate the configured TrendsCollector provider."""
    if config.trends.provider == "serpapi":
        return SerpApiCollector(config, sleep_fn=sleep_fn)
    if config.trends.provider == "apify":
        return ApifyCollector(config, sleep_fn=sleep_fn)
    return TrendspyCollector(config, sleep_fn=sleep_fn)
