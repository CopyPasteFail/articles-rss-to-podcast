"""End-to-end pipeline that turns an RSS feed into fully hosted podcast episodes."""

from __future__ import annotations

import datetime
import hashlib
import html
import importlib
import io
import json
import os
import pathlib
import random
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from functools import partial
from typing import Any, Protocol, TypedDict, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from defusedxml import ElementTree

from audio_storage import (
    AUDIO_STORAGE_ENV,
    CLOUDINARY,
    CloudinaryStorage,
    parse_audio_storage,
    require_upload_credentials,
)

try:
    stdout = sys.stdout
    if isinstance(stdout, io.TextIOWrapper):
        stdout.reconfigure(line_buffering=True)
except Exception:  # noqa: BLE001
    stdout = sys.stdout

from content_utils import resolve_article_content, text_to_html

StrPath = str | os.PathLike[str]
JSONDict = dict[str, Any]
EntryDict = dict[str, Any]
StateItems = dict[str, JSONDict]


class FeedParserDict(dict[str, Any]):
    """Narrow type so the pipeline knows feedparser returns an object with entries."""

    entries: list[Any]


class BillingGroup(TypedDict):
    """Minimal billing snapshot for a specific Google TTS price tier."""

    characters: int
    free_tier_remaining: int


class BillingUsage(TypedDict, total=False):
    """Structured response used when printing TTS billing info at the end."""

    summary: JSONDict
    by_group: list[JSONDict]


def _ensure_json_dict(value: object) -> JSONDict:
    """Keep the persisted pipeline state predictable by forcing dict-like data."""
    if isinstance(value, dict):
        return cast(JSONDict, value)
    return {}


def _empty_billing_group() -> BillingGroup:
    """Return a zeroed-out billing group so we can safely access fields later."""
    return BillingGroup(characters=0, free_tier_remaining=0)


class FeedparserModule(Protocol):
    def parse(
        self,
        url_file_stream_or_string: str,
        etag: Any | None = ...,
        modified: Any | None = ...,
        agent: Any | None = ...,
        referrer: Any | None = ...,
        handlers: Any | None = ...,
        request_headers: Any | None = ...,
        response_headers: Any | None = ...,
        resolve_relative_uris: bool | None = ...,
        sanitize_html: bool | None = ...,
    ) -> FeedParserDict: ...


_feedparser_module: FeedparserModule | None = None


def _source_retry_delay(retry_after: str | None) -> float | None:
    """Honor short Retry-After values; leave long waits for the next scheduled run."""
    if not retry_after:
        return 1.0
    try:
        delay = float(int(retry_after))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(retry_after)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=datetime.UTC)
            delay = retry_at.timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 1.0
    return max(0.0, delay) if delay <= RSS_HTTP_MAX_RETRY_DELAY_S else None


def _get_source_response(
    url: str, *, headers: dict[str, str], http_get: Any | None = None
) -> Any:
    """Retry a transient source failure once, with bounded network and wait time."""
    request_get = http_get or requests.get
    for attempt in range(2):
        try:
            response = request_get(
                url,
                headers=headers,
                timeout=(RSS_HTTP_CONNECT_TIMEOUT_S, RSS_HTTP_READ_TIMEOUT_S),
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt or isinstance(exc, requests.exceptions.SSLError):
                raise
            delay = 1.0
        else:
            if attempt or response.status_code not in RSS_HTTP_RETRY_STATUS_CODES:
                return response
            delay = _source_retry_delay(response.headers.get("Retry-After"))
            if delay is None:
                return response
            response.close()
        print(f"[source] Transient failure for {url}; retrying once in {delay:.1f}s")
        time.sleep(delay)
    raise AssertionError("Source retry loop did not return or raise")


def _get_feedparser() -> FeedparserModule:
    """Lazy-load feedparser so short-lived CLI invocations stay snappy."""
    global _feedparser_module
    if _feedparser_module is None:
        module = importlib.import_module("feedparser")
        _feedparser_module = cast(FeedparserModule, module)
    return _feedparser_module


def _fetch_rss_payload(
    rss_url: str,
    *,
    http_get: Any | None = None,
) -> tuple[bytes | None, str | None]:
    """Fetch RSS payload over HTTP(S) and classify common CDN/origin failures.

    Inputs: rss_url from RSS_URL and an injectable http_get for testing.
    Outputs: (payload bytes, error message) where payload is None on failure.
    Edge cases: non-HTTP URLs, timeouts, Cloudflare status codes, or unknown 4xx/5xx.
    """
    if not rss_url.startswith(("http://", "https://")):
        return None, None
    headers = {
        "User-Agent": RSS_HTTP_USER_AGENT,
        "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
    }
    source_feed_context = f"source RSS feed '{rss_url}'"
    try:
        response = _get_source_response(
            rss_url,
            headers=headers,
            http_get=http_get,
        )
    except requests.Timeout:
        return (
            None,
            f"Failed to fetch {source_feed_context}: request timed out while waiting for the origin server response.",
        )
    except requests.RequestException as exc:
        return None, f"Failed to fetch {source_feed_context} before parsing: {exc}"

    status_code = response.status_code
    server_header = (response.headers.get("server") or "").lower()
    is_cloudflare = "cloudflare" in server_header

    if status_code in RSS_HTTP_CLOUDFLARE_STATUS_CODES and is_cloudflare:
        return (
            None,
            f"Failed to fetch {source_feed_context}: Cloudflare {status_code} (origin error).",
        )
    if status_code in RSS_HTTP_BLOCK_STATUS_CODES and is_cloudflare:
        return (
            None,
            f"Failed to fetch {source_feed_context}: blocked at Cloudflare (HTTP {status_code}).",
        )
    if status_code >= 400:
        return None, f"Failed to fetch {source_feed_context}: HTTP {status_code}."
    return response.content, None


def _payload_looks_like_html(payload: bytes) -> bool:
    """Return True when the RSS payload appears to be HTML instead of XML."""
    try:
        text = payload.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return False
    snippet = text.lstrip()[:200].lower()
    return snippet.startswith(("<!doctype html", "<html"))


def _build_wordpress_posts_api_url(
    wordpress_posts_api_url: str,
    *,
    limit: int | None,
) -> str:
    """Add stable query params to the WordPress posts API URL.

    Inputs: base posts API URL and optional entry limit requested by the caller.
    Outputs: full URL with ``_embed=1`` and a bounded ``per_page`` parameter.
    Edge cases: existing query params are preserved, and smaller caller limits win.
    """

    parsed_url = urlsplit(wordpress_posts_api_url)
    query_pairs = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
    query_pairs["_embed"] = "1"

    existing_per_page_raw = query_pairs.get("per_page", "").strip()
    per_page = DEFAULT_WORDPRESS_POSTS_PER_PAGE
    if existing_per_page_raw:
        try:
            parsed_per_page = int(existing_per_page_raw)
        except ValueError:
            parsed_per_page = DEFAULT_WORDPRESS_POSTS_PER_PAGE
        if parsed_per_page > 0:
            per_page = parsed_per_page

    if limit is not None and limit > 0:
        per_page = min(per_page, limit)

    query_pairs["per_page"] = str(per_page)
    return urlunsplit(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            urlencode(query_pairs),
            parsed_url.fragment,
        )
    )


def _strip_html_tags(html_value: str) -> str:
    """Collapse a small HTML fragment into readable plain text.

    Inputs: HTML string from WordPress title or excerpt fields.
    Outputs: decoded text with tags removed and surrounding whitespace trimmed.
    Edge cases: empty strings, entities, or fragments that already contain plain text.
    """

    if not html_value:
        return ""
    text_without_tags = re.sub(r"<[^>]+>", " ", html_value)
    return re.sub(r"\s+", " ", html.unescape(text_without_tags)).strip()


def _to_mapping(value: object) -> Mapping[str, Any]:
    """Return ``value`` as a mapping when possible so nested JSON access stays explicit.

    Inputs: arbitrary object loaded from a JSON response.
    Outputs: mapping view when ``value`` is a dict-like object, otherwise an empty mapping.
    Edge cases: nested arrays or scalars safely return an empty mapping.
    """

    if isinstance(value, Mapping):
        return value
    return {}


def _first_mapping_item(value: object) -> Mapping[str, Any]:
    """Return the first mapping item from a list-like JSON field.

    Inputs: JSON value that may contain a list of dicts.
    Outputs: first mapping item or an empty mapping when unavailable.
    Edge cases: empty lists, scalar values, or non-dict list items.
    """

    if not isinstance(value, list) or not value:
        return {}
    return _to_mapping(value[0])


def _parse_wordpress_post_pub_utc(post: Mapping[str, Any]) -> str:
    """Extract a stable UTC publication timestamp from a WordPress post payload.

    Inputs: WordPress post mapping that may include ``date_gmt`` or ``date``.
    Outputs: ISO-8601 UTC timestamp string.
    Edge cases: malformed or missing dates fall back to the current UTC timestamp.
    """

    for field_name in ("date_gmt", "modified_gmt", "date", "modified"):
        raw_value = str(post.get(field_name, "")).strip()
        if not raw_value:
            continue
        try:
            parsed_datetime = datetime.datetime.fromisoformat(raw_value)
        except ValueError:
            continue
        if parsed_datetime.tzinfo is None:
            if field_name.endswith("_gmt"):
                parsed_datetime = parsed_datetime.replace(tzinfo=datetime.UTC)
            else:
                parsed_datetime = parsed_datetime.astimezone().astimezone(datetime.UTC)
        else:
            parsed_datetime = parsed_datetime.astimezone(datetime.UTC)
        return parsed_datetime.isoformat()
    return datetime.datetime.now(datetime.UTC).isoformat()


def _entry_from_wordpress_post(post: Mapping[str, Any]) -> EntryDict:
    """Convert a WordPress REST API post payload into the pipeline entry schema.

    Inputs: one post object from ``/wp-json/wp/v2/posts`` with optional ``_embed`` data.
    Outputs: entry dict compatible with the rest of the pipeline.
    Edge cases: missing author/media embeds, HTML titles, or empty excerpts.
    """

    title_html = str(_to_mapping(post.get("title")).get("rendered", "")).strip()
    content_html = str(_to_mapping(post.get("content")).get("rendered", "")).strip()
    excerpt_html = str(_to_mapping(post.get("excerpt")).get("rendered", "")).strip()
    article_link = str(post.get("link", "")).strip()

    embedded = _to_mapping(post.get("_embedded"))
    featured_media = _first_mapping_item(embedded.get("wp:featuredmedia"))
    author_data = _first_mapping_item(embedded.get("author"))

    article_title = _strip_html_tags(title_html)
    article_summary = _strip_html_tags(excerpt_html)
    if not article_summary and content_html:
        article_summary = _strip_html_tags(content_html)

    article_image_url = str(featured_media.get("source_url", "")).strip()
    article_author = str(author_data.get("name", "")).strip()

    return {
        "article_title": article_title or article_link,
        "article_summary": article_summary,
        "article_summary_html": content_html or text_to_html(article_summary),
        "article_subtitle": "",
        "article_link": article_link,
        "article_author": article_author,
        "article_pub_utc": _parse_wordpress_post_pub_utc(post),
        "article_image_url": article_image_url,
    }


def _fetch_entries_from_wordpress_posts_api(
    wordpress_posts_api_url: str,
    *,
    limit: int | None,
    http_get: Any | None = None,
) -> list[EntryDict]:
    """Fetch recent entries from a WordPress REST posts endpoint.

    Inputs: posts API URL, optional limit, and injectable HTTP client for tests.
    Outputs: list of pipeline entries sorted by publication time.
    Edge cases: empty API responses, invalid JSON, or non-list payloads raise SystemExit.
    """

    request_url = _build_wordpress_posts_api_url(
        wordpress_posts_api_url,
        limit=limit,
    )
    source_feed_context = f"WordPress posts API '{request_url}'"
    headers = {
        "User-Agent": RSS_HTTP_USER_AGENT,
        "Accept": "application/json, */*;q=0.8",
    }

    try:
        response = _get_source_response(
            request_url,
            headers=headers,
            http_get=http_get,
        )
        response.raise_for_status()
    except requests.Timeout:
        raise SystemExit(
            f"Failed to fetch fallback {source_feed_context}: request timed out."
        )
    except requests.RequestException as exc:
        raise SystemExit(
            f"Failed to fetch fallback {source_feed_context}: {exc}"
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise SystemExit(
            f"Failed to parse fallback {source_feed_context}: invalid JSON."
        ) from exc

    if not isinstance(payload, list):
        raise SystemExit(
            f"Failed to parse fallback {source_feed_context}: expected a JSON array."
        )
    if not payload:
        raise SystemExit(f"Fallback {source_feed_context} returned no posts.")

    entries = [_entry_from_wordpress_post(_to_mapping(post)) for post in payload]
    entries.sort(key=lambda entry: entry["article_pub_utc"])
    if limit is not None:
        entries = entries[-limit:]
    return entries


# Root folders used throughout the flow (generation -> upload -> deploy).
ROOT = pathlib.Path(__file__).resolve().parent
OUT = pathlib.Path(os.getenv("OUT_DIR", "./out")).resolve()
PUBLIC = (ROOT / "public").resolve()

WRANGLER_BINARY_NAME = "wrangler"
LOCAL_WRANGLER_PATH = (ROOT / "node_modules" / ".bin" / WRANGLER_BINARY_NAME).resolve()
_has_warned_about_global_wrangler_fallback = False

PY = sys.executable

# Cloudflare vars
CF_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
CF_PAGES_PROJECT = os.getenv("CF_PAGES_PROJECT", "tts-podcast-feeds").strip()
CF_KV_NAMESPACE_NAME = os.getenv("CF_KV_NAMESPACE_NAME", "tts-podcast-state").strip()
_cf_kv_namespace_id = os.getenv("CF_KV_NAMESPACE_ID", "").strip()

SLUG = os.getenv("PODCAST_SLUG", "default").strip()
IA_ID_PREFIX = os.getenv("IA_ID_PREFIX", SLUG).strip() or SLUG
RSS_URL = os.getenv("RSS_URL", "").strip()
WORDPRESS_POSTS_API_URL = os.getenv("WORDPRESS_POSTS_API_URL", "").strip()
RSS_HTTP_USER_AGENT = "tts-podcast-rss-fetcher/1.0"
RSS_HTTP_CONNECT_TIMEOUT_S = 5.0
RSS_HTTP_READ_TIMEOUT_S = 15.0
RSS_HTTP_MAX_RETRY_DELAY_S = 5.0
RSS_HTTP_RETRY_STATUS_CODES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
RSS_HTTP_CLOUDFLARE_STATUS_CODES = {520, 521, 522, 523, 524, 525, 526}
RSS_HTTP_BLOCK_STATUS_CODES = {403, 429, 503}
DEFAULT_WORDPRESS_POSTS_PER_PAGE = 20
FAILURE_MESSAGE_MAX_CHARS = 500
FAILURE_TRUNCATION_SUFFIX = "...[truncated]"
FAILED_ENTRY_AT_UTC_KEY = "last_failure_at_utc"
FAILED_ENTRY_PUB_UTC_KEY = "last_failure_pub_utc"
FAILED_ENTRY_STEP_KEY = "last_failure_step"
FAILED_ENTRY_MESSAGE_KEY = "last_failure_message"
FAILED_ENTRY_IDENTIFIER_KEY = "last_failure_identifier"
FAILED_ENTRY_LINK_KEY = "last_failure_link"
FAILED_ENTRY_ATTEMPT_COUNT_KEY = "failure_attempt_count"
FAILED_ENTRY_MAX_ATTEMPTS_KEY = "max_retry_attempts"
FAILED_ENTRY_RETRY_EXHAUSTED_KEY = "retry_exhausted"
FAILED_ENTRY_KEYS = (
    FAILED_ENTRY_AT_UTC_KEY,
    FAILED_ENTRY_PUB_UTC_KEY,
    FAILED_ENTRY_STEP_KEY,
    FAILED_ENTRY_MESSAGE_KEY,
    FAILED_ENTRY_IDENTIFIER_KEY,
    FAILED_ENTRY_LINK_KEY,
    FAILED_ENTRY_ATTEMPT_COUNT_KEY,
    FAILED_ENTRY_MAX_ATTEMPTS_KEY,
    FAILED_ENTRY_RETRY_EXHAUSTED_KEY,
)
FAILURE_STEP_GENERATE_AUDIO = "one_episode"
RETRY_FAILED_ENV_NAME = "PODCAST_RETRY_FAILED"
RETRY_FAILED_LIMIT_ENV_NAME = "PODCAST_RETRY_FAILED_LIMIT"
RETRY_FAILED_VALUES = {"1", "true", "yes", "y"}
MAX_RETRY_ATTEMPTS_ENV_NAME = "PODCAST_MAX_RETRY_ATTEMPTS"
DEFAULT_MAX_RETRY_ATTEMPTS = 3
GOOGLE_AUTH_SCOPE_CLOUD_PLATFORM = "https://www.googleapis.com/auth/cloud-platform"
GOOGLE_CREDENTIAL_SANITY_ERROR_PREFIX = "Google credential sanity check failed"
REQUIRED_AUDIO_BINARY_NAMES = ("ffmpeg", "ffprobe")


def _prepare_subprocess_command(args: tuple[object, ...]) -> list[str]:
    """Validate and normalize subprocess arguments before execution.

    Inputs: arbitrary command arguments from internal trusted call sites.
    Outputs: a command list with a resolved executable in position zero.
    Edge cases: rejects empty commands and executables missing from PATH.
    """
    command = [str(arg) for arg in args]
    if not command:
        raise ValueError("Subprocess command must contain at least one argument.")

    executable = command[0]
    if os.path.isabs(executable):
        if not os.path.exists(executable):
            raise FileNotFoundError(f"Command executable does not exist: {executable}")
        if not os.access(executable, os.X_OK):
            raise PermissionError(f"Command executable is not executable: {executable}")
        return command

    resolved_executable = shutil.which(executable)
    if resolved_executable is None:
        raise FileNotFoundError(f"Command executable not found on PATH: {executable}")
    command[0] = resolved_executable
    return command


def sh(
    *args: object, env: Mapping[str, str] | None = None, cwd: StrPath | None = None
) -> str:
    """Run a subprocess, streaming output live while still capturing it for parsing."""
    print("→", " ".join(map(str, args)))
    env_map = os.environ.copy()
    if env:
        env_map.update(env)
    env_map.setdefault("PYTHONUNBUFFERED", "1")
    cmd = _prepare_subprocess_command(args)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env_map,
        cwd=cwd,
        bufsize=1,
    )  # nosec B603
    if proc.stdout is None:
        raise RuntimeError(f"Command produced no stdout pipe: {' '.join(cmd)}")
    out_lines: list[str] = []
    try:
        for line in proc.stdout:
            print(line.rstrip())
            out_lines.append(line)
    finally:
        proc.stdout.close()
    proc.wait()
    out = "".join(out_lines)
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out)
    return out


def _truncate_text(value: str, limit: int) -> str:
    """Clamp long strings so persisted error messages stay readable and bounded.

    Inputs: value string and max length limit.
    Outputs: original string or truncated string with a suffix.
    Edge cases: empty strings, non-positive limits, already-short values.
    """
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    suffix = FAILURE_TRUNCATION_SUFFIX
    if limit <= len(suffix):
        return suffix[:limit]
    max_prefix_len = limit - len(suffix)
    trimmed = value[:max_prefix_len].rstrip()
    return f"{trimmed}{suffix}"


def _is_retry_failed_enabled() -> bool:
    """Check whether the caller wants to retry entries marked as failed.

    Inputs: none (reads RETRY_FAILED_ENV_NAME from the environment).
    Outputs: True when retries are enabled, otherwise False.
    Edge cases: unset or blank env var, mixed-case truthy values.
    """
    raw_value = os.getenv(RETRY_FAILED_ENV_NAME, "").strip().lower()
    return raw_value in RETRY_FAILED_VALUES


def _get_max_retry_attempts() -> int:
    """Return the configured automatic retry limit for failed entries.

    Inputs: none (reads MAX_RETRY_ATTEMPTS_ENV_NAME from the environment).
    Outputs: positive integer max-attempt count.
    Edge cases: blank, invalid, or non-positive values fall back to the default.
    """

    raw_value = os.getenv(MAX_RETRY_ATTEMPTS_ENV_NAME, "").strip()
    if not raw_value:
        return DEFAULT_MAX_RETRY_ATTEMPTS
    try:
        parsed_value = int(raw_value)
    except ValueError:
        print(
            f"[warn] Invalid {MAX_RETRY_ATTEMPTS_ENV_NAME}={raw_value!r}; "
            f"using default {DEFAULT_MAX_RETRY_ATTEMPTS}"
        )
        return DEFAULT_MAX_RETRY_ATTEMPTS
    if parsed_value <= 0:
        print(
            f"[warn] Non-positive {MAX_RETRY_ATTEMPTS_ENV_NAME}={parsed_value}; "
            f"using default {DEFAULT_MAX_RETRY_ATTEMPTS}"
        )
        return DEFAULT_MAX_RETRY_ATTEMPTS
    return parsed_value


def _get_retry_failed_limit() -> int | None:
    """Return the max retry-exhausted entries to retry during this run.

    Inputs: none (reads RETRY_FAILED_LIMIT_ENV_NAME from the environment).
    Outputs: positive integer cap, zero, or None for unlimited retry mode.
    Edge cases: invalid or blank values fall back to unlimited retry mode.
    """

    raw_value = os.getenv(RETRY_FAILED_LIMIT_ENV_NAME, "").strip()
    if not raw_value:
        return None
    try:
        parsed_value = int(raw_value)
    except ValueError:
        print(
            f"[warn] Invalid {RETRY_FAILED_LIMIT_ENV_NAME}={raw_value!r}; "
            "retrying all failed entries"
        )
        return None
    if parsed_value < 0:
        print(
            f"[warn] Negative {RETRY_FAILED_LIMIT_ENV_NAME}={parsed_value}; "
            "retrying all failed entries"
        )
        return None
    return parsed_value


def _require_command_on_path(command_name: str) -> None:
    """Fail fast when a required local executable is unavailable on PATH.

    Inputs: command_name for a required system binary.
    Outputs: None. Raises SystemExit when the binary cannot be resolved.
    Edge cases: accepts absolute executable paths returned by PATH lookup.
    """

    resolved_command_path = shutil.which(command_name)
    if resolved_command_path:
        return
    raise SystemExit(
        "Audio generation sanity check failed: missing required system binary "
        f"'{command_name}' on PATH."
    )


def _validate_google_credentials_access() -> None:
    """Refresh Google credentials once so auth/setup issues fail before item retries.

    Inputs: none. Reads GOOGLE_APPLICATION_CREDENTIALS from the current environment.
    Outputs: None. Raises RuntimeError when the credentials cannot be refreshed.
    Edge cases: keeps the import local so non-TTS commands stay lightweight.
    """

    try:
        import google.auth
        from google.auth.transport.requests import Request
    except (
        Exception
    ) as exc:  # pragma: no cover - import failure is exercised via runtime
        raise RuntimeError(f"Google auth libraries are unavailable: {exc}") from exc

    try:
        credentials, _ = google.auth.default(scopes=[GOOGLE_AUTH_SCOPE_CLOUD_PLATFORM])
        credentials.refresh(Request())
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc


def _ensure_audio_generation_environment_ready() -> None:
    """Verify auth and local tooling once before any entry-level audio generation starts.

    Inputs: none. Reads GOOGLE_APPLICATION_CREDENTIALS and PATH from the environment.
    Outputs: None. Raises SystemExit for non-retryable readiness failures.
    Edge cases: clears IA_CONFIG_FILE because the upload step should not leak into TTS auth.
    """

    google_credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if not google_credentials_path:
        raise SystemExit(
            "Audio generation sanity check failed: GOOGLE_APPLICATION_CREDENTIALS is not set."
        )

    resolved_credentials_path = pathlib.Path(google_credentials_path)
    if not resolved_credentials_path.exists():
        raise SystemExit(
            "Audio generation sanity check failed: missing Google credentials file "
            f"{resolved_credentials_path}."
        )

    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(resolved_credentials_path)
    os.environ.pop("IA_CONFIG_FILE", None)

    for command_name in REQUIRED_AUDIO_BINARY_NAMES:
        _require_command_on_path(command_name)

    try:
        _validate_google_credentials_access()
    except RuntimeError as exc:
        raise SystemExit(f"{GOOGLE_CREDENTIAL_SANITY_ERROR_PREFIX}: {exc}") from exc


def _should_skip_failed_entry(
    entry_state: JSONDict,
    entry_pub_utc: str,
    retry_failed_entries: bool,
) -> bool:
    """Determine whether to skip a previously failed exhausted entry.

    Inputs: entry_state dict, entry_pub_utc string, and retry flag.
    Outputs: True when the entry should be skipped, False otherwise.
    Edge cases: non-exhausted failed entries are retried automatically on later runs.
    """
    if retry_failed_entries:
        return False
    last_failed_pub = str(entry_state.get(FAILED_ENTRY_PUB_UTC_KEY, ""))
    retry_exhausted = bool(entry_state.get(FAILED_ENTRY_RETRY_EXHAUSTED_KEY, False))
    return bool(
        retry_exhausted
        and last_failed_pub
        and entry_pub_utc
        and last_failed_pub == entry_pub_utc
    )


def _record_entry_failure(
    entry_state: JSONDict,
    *,
    identifier: str,
    link: str,
    entry_pub_utc: str,
    step: str,
    message: str,
    max_retry_attempts: int,
) -> None:
    """Annotate entry_state with failure metadata for later diagnostics and retries.

    Inputs: entry_state dict (mutated), identifier, link, entry_pub_utc, step name,
    message, and configured max retry attempts.
    Outputs: None (mutates entry_state in place).
    Edge cases: empty message or timestamps; caller is responsible for persistence.
    Atomicity: not thread-safe; caller must persist in KV after mutation.
    """
    failure_timestamp = datetime.datetime.now(datetime.UTC).isoformat()
    previous_attempt_count = int(
        entry_state.get(FAILED_ENTRY_ATTEMPT_COUNT_KEY, 0) or 0
    )
    failure_attempt_count = previous_attempt_count + 1
    retry_exhausted = failure_attempt_count >= max_retry_attempts
    entry_state[FAILED_ENTRY_AT_UTC_KEY] = failure_timestamp
    entry_state[FAILED_ENTRY_PUB_UTC_KEY] = entry_pub_utc
    entry_state[FAILED_ENTRY_STEP_KEY] = step
    entry_state[FAILED_ENTRY_MESSAGE_KEY] = message
    entry_state[FAILED_ENTRY_IDENTIFIER_KEY] = identifier
    entry_state[FAILED_ENTRY_LINK_KEY] = link
    entry_state[FAILED_ENTRY_ATTEMPT_COUNT_KEY] = failure_attempt_count
    entry_state[FAILED_ENTRY_MAX_ATTEMPTS_KEY] = max_retry_attempts
    entry_state[FAILED_ENTRY_RETRY_EXHAUSTED_KEY] = retry_exhausted


def _clear_entry_failure(entry_state: JSONDict) -> None:
    """Remove any stored failure metadata after a successful processing run.

    Inputs: entry_state dict (mutated).
    Outputs: None (removes keys when present).
    Edge cases: keys already absent; no error raised.
    Atomicity: not thread-safe; caller must persist in KV after mutation.
    """
    for key in FAILED_ENTRY_KEYS:
        entry_state.pop(key, None)


def _get_failure_attempt_summary(entry_state: JSONDict) -> tuple[int, int, bool]:
    """Return normalized retry-attempt state for one entry.

    Inputs: entry_state dict.
    Outputs: (attempt_count, max_attempts, retry_exhausted).
    Edge cases: legacy entries without retry metadata fall back to configured defaults.
    """

    attempt_count = int(entry_state.get(FAILED_ENTRY_ATTEMPT_COUNT_KEY, 0) or 0)
    max_attempts = int(
        entry_state.get(FAILED_ENTRY_MAX_ATTEMPTS_KEY, _get_max_retry_attempts()) or 0
    )
    if max_attempts <= 0:
        max_attempts = _get_max_retry_attempts()
    retry_exhausted = bool(entry_state.get(FAILED_ENTRY_RETRY_EXHAUSTED_KEY, False))
    if attempt_count >= max_attempts:
        retry_exhausted = True
    return attempt_count, max_attempts, retry_exhausted


def git_info() -> tuple[str | None, str | None]:
    """Return branch + commit so deploys can label the Cloudflare Pages run."""
    try:
        branch = sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=str(ROOT)).strip()
        commit = sh("git", "rev-parse", "HEAD", cwd=str(ROOT)).strip()
        return branch, commit
    except Exception:  # noqa: BLE001
        return None, None


def resolve_wrangler_path() -> str | None:
    """Resolve the Wrangler CLI path used by deploy/KV fallback commands.

    Inputs: none (reads repository layout and PATH).
    Outputs: absolute path to Wrangler, or None when unavailable.
    Edge cases: if local repo dependencies are missing, fall back to global PATH and emit
    a warning so operators know a non-pinned version may be used.
    """
    if LOCAL_WRANGLER_PATH.exists():
        return str(LOCAL_WRANGLER_PATH)
    system_path = shutil.which(WRANGLER_BINARY_NAME)
    if system_path:
        global _has_warned_about_global_wrangler_fallback
        if not _has_warned_about_global_wrangler_fallback:
            print(
                "[warn] Local Wrangler not found at "
                f"{LOCAL_WRANGLER_PATH}; falling back to global PATH binary: {system_path}"
            )
            _has_warned_about_global_wrangler_fallback = True
        return system_path
    return None


# ---------- Cloudflare KV helpers ----------
def _kv_base() -> str:
    """Base Cloudflare KV URL used by the state helpers below."""
    if not (CF_ACCOUNT_ID and CF_API_TOKEN):
        raise SystemExit("Missing CLOUDFLARE_API_TOKEN or CF_ACCOUNT_ID")
    return f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/storage/kv/namespaces"


def ensure_kv_namespace_id() -> str:
    """Ensure we know the KV namespace id so we can store per-feed progress."""
    global _cf_kv_namespace_id
    if _cf_kv_namespace_id:
        return _cf_kv_namespace_id
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}"}
    # list
    r = requests.get(_kv_base(), headers=headers, timeout=15)
    if r.ok:
        for ns in r.json().get("result", []):
            if ns.get("title") == CF_KV_NAMESPACE_NAME:
                _cf_kv_namespace_id = ns["id"]
                print(
                    f"[cf] Using existing KV '{CF_KV_NAMESPACE_NAME}' id={_cf_kv_namespace_id}"
                )
                return _cf_kv_namespace_id
    # create
    r = requests.post(
        _kv_base(), headers=headers, json={"title": CF_KV_NAMESPACE_NAME}, timeout=15
    )
    if not r.ok:
        raise SystemExit(
            f"Failed to create KV namespace: {r.status_code} {r.text[:200]}"
        )
    _cf_kv_namespace_id = r.json()["result"]["id"]
    print(f"[cf] Created KV '{CF_KV_NAMESPACE_NAME}' id={_cf_kv_namespace_id}")
    return _cf_kv_namespace_id


def kv_url(key: str) -> str:
    """Build the REST endpoint for a specific KV key."""
    return f"{_kv_base()}/{ensure_kv_namespace_id()}/values/{key}"


def kv_get(key: str) -> JSONDict | None:
    """Read JSON pipeline state for the feed from Cloudflare KV."""
    try:
        r = requests.get(
            kv_url(key), headers={"Authorization": f"Bearer {CF_API_TOKEN}"}, timeout=15
        )
        if r.status_code == 200:
            return json.loads(r.text) if r.text else {}
        if r.status_code == 404:
            return None
        print(f"[kv] GET {key} -> {r.status_code}")
        return None
    except Exception as e:  # noqa: BLE001
        print(f"[kv] GET error: {e}")
        return None


def kv_put_via_wrangler(key: str, data: JSONDict) -> bool:
    """Fallback KV writer using wrangler CLI when direct API calls keep timing out."""
    wrangler_path = resolve_wrangler_path()
    if not wrangler_path:
        return False

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", delete=False, suffix=".json", encoding="utf-8"
        ) as tmp:
            json.dump(data, tmp, ensure_ascii=False)
            tmp_path = tmp.name

        ns_id = ensure_kv_namespace_id()
        cmd = [
            wrangler_path,
            "kv",
            "key",
            "put",
            "--remote",
            "--namespace-id",
            ns_id,
            key,
            "--path",
            tmp_path,
        ]
        print(f"[kv] Falling back to wrangler for {key} (namespace {ns_id})")
        resolved_cmd = _prepare_subprocess_command(tuple(cmd))
        proc = subprocess.run(resolved_cmd, capture_output=True, text=True, check=False)  # nosec B603
        if proc.returncode == 0:
            print(f"[kv] Wrangler PUT {key} ok")
            return True
        err_out = proc.stderr.strip() or proc.stdout.strip()
        print(f"[kv] Wrangler put failed ({proc.returncode}): {err_out}")
    except Exception as e:  # noqa: BLE001
        print(f"[kv] Wrangler put error: {e}")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:  # noqa: BLE001
                tmp_path = ""
    return False


def kv_put(key: str, data: JSONDict) -> bool:
    """Store mutable pipeline state back into Cloudflare KV with simple retries/backoff, then wrangler fallback."""
    attempts = 4
    backoff_s = 2.0
    base_timeout = 15.0
    for attempt in range(1, attempts + 1):
        try:
            timeout = base_timeout * (2 ** (attempt - 1))
            r = requests.put(
                kv_url(key),
                headers={
                    "Authorization": f"Bearer {CF_API_TOKEN}",
                    "Content-Type": "application/json",
                },
                data=json.dumps(data, ensure_ascii=False),
                timeout=timeout,
            )
            if r.status_code in (200, 204):
                print(f"[kv] PUT {key} ok (attempt {attempt}, timeout={timeout}s)")
                return True
            print(f"[kv] PUT {key} -> {r.status_code} {r.text[:200]}")
        except Exception as e:  # noqa: BLE001
            print(f"[kv] PUT error attempt {attempt}/{attempts}: {e}")

        if attempt < attempts:
            delay = max(0.5, backoff_s * (2 ** (attempt - 1)))
            jitter = delay * 0.25
            delay += random.uniform(-jitter, jitter)  # nosec B311
            print(f"[kv] Retry {attempt + 1}/{attempts} in {delay:.1f}s...")
            time.sleep(delay)

    # Last-resort fallback via wrangler CLI (uses local auth config / env)
    return kv_put_via_wrangler(key, data)


def kv_put_or_die(key: str, data: JSONDict) -> None:
    """Fail fast if we cannot persist state to KV, to avoid duplicate processing."""
    if kv_put(key, data):
        return
    raise SystemExit("KV update failed; aborting to avoid duplicates")


# ---------- IA helpers ----------
def link_hash(link: str) -> str:
    """Return a stable short hash used anywhere we need deterministic filenames."""
    return hashlib.sha1(link.encode("utf-8"), usedforsecurity=False).hexdigest()


def ia_identifier_for_link(link: str) -> str:
    """Namespace the link hash so uploads land under unique IA identifiers."""
    return f"tts-{IA_ID_PREFIX}-{link_hash(link)[:16]}"


def ia_episode_url(identifier: str) -> str:
    return f"https://archive.org/download/{identifier}/episode.mp3"


def public_audio_exists(url: str) -> bool:
    """Confirm a public MP3 is accessible without storage credentials."""
    try:
        with _get_source_response(
            url, headers={}, http_get=partial(requests.head, allow_redirects=True)
        ) as response:
            return response.status_code == 200 and response.headers.get(
                "Content-Type", ""
            ).lower().startswith("audio/")
    except requests.RequestException:
        return False


def ia_has_episode_http(identifier: str) -> bool:
    return public_audio_exists(ia_episode_url(identifier))


# ---------- RSS fetch helpers ----------
def _entry_from_feed(e: Any) -> EntryDict:
    """Map feedparser entries to the schema expected by the rest of the pipeline."""
    link = getattr(e, "link", None) or getattr(e, "id", None)
    title = getattr(e, "title", link)
    plain_text, html_content, subtitle, lead_image = resolve_article_content(
        e, link, allow_fetch=False, article_title=title
    )
    summary = (
        plain_text or getattr(e, "summary", "") or getattr(e, "description", "") or ""
    )
    if not html_content and summary:
        html_content = text_to_html(summary)
    tstruct = getattr(e, "published_parsed", None) or getattr(e, "updated_parsed", None)
    if tstruct:
        pub_utc = datetime.datetime(*tstruct[:6], tzinfo=datetime.UTC).isoformat()
    else:
        pub_utc = datetime.datetime.now(datetime.UTC).isoformat()
    author = getattr(e, "author", "") or getattr(e, "creator", "") or ""
    return {
        "article_title": title,
        "article_summary": summary,
        "article_summary_html": html_content,
        "article_subtitle": subtitle,
        "article_link": link,
        "article_author": author,
        "article_pub_utc": pub_utc,
        "article_image_url": lead_image,
    }


def fetch_entries_from_rss(limit: int | None = None) -> list[EntryDict]:
    """Pull entries from the configured RSS feed so we know what to process."""
    feedparser = _get_feedparser()
    payload, rss_error = _fetch_rss_payload(RSS_URL)
    if rss_error:
        print(f"[source] {rss_error}")
        if WORDPRESS_POSTS_API_URL:
            print(
                "[warn] RSS fetch failed; falling back to WordPress posts API "
                f"{WORDPRESS_POSTS_API_URL}"
            )
            return _fetch_entries_from_wordpress_posts_api(
                WORDPRESS_POSTS_API_URL,
                limit=limit,
            )
        raise SystemExit(rss_error)
    if payload is not None:
        if _payload_looks_like_html(payload):
            if WORDPRESS_POSTS_API_URL:
                print(
                    "[warn] RSS fetch returned HTML; falling back to WordPress posts API "
                    f"{WORDPRESS_POSTS_API_URL}"
                )
                return _fetch_entries_from_wordpress_posts_api(
                    WORDPRESS_POSTS_API_URL,
                    limit=limit,
                )
            raise SystemExit(
                "RSS fetch returned HTML instead of XML (possible CDN block or origin error)."
            )
        p = feedparser.parse(payload)
    else:
        p = feedparser.parse(RSS_URL)
    if not p.entries:
        message = f"Source RSS feed '{RSS_URL}' returned no entries or invalid XML."
        print(f"[source] {message}")
        if WORDPRESS_POSTS_API_URL:
            print("[source] Trying the WordPress posts API fallback")
            return _fetch_entries_from_wordpress_posts_api(
                WORDPRESS_POSTS_API_URL, limit=limit
            )
        raise SystemExit(message)
    entries = [_entry_from_feed(e) for e in p.entries]
    entries.sort(key=lambda ent: ent["article_pub_utc"])
    if limit is not None:
        entries = entries[-limit:]
    return entries


def fetch_archive_recovery_entries(value: str) -> list[EntryDict]:
    """Fetch one WordPress publication date without using the current RSS window."""
    if not WORDPRESS_POSTS_API_URL:
        raise SystemExit("Archive recovery requires WORDPRESS_POSTS_API_URL")
    try:
        publication_date = datetime.date.fromisoformat(value)
    except ValueError:
        raise SystemExit("Archive recovery date must be YYYY-MM-DD") from None
    if value != publication_date.isoformat():
        raise SystemExit("Archive recovery date must be YYYY-MM-DD")

    url = urlsplit(WORDPRESS_POSTS_API_URL)
    query = dict(parse_qsl(url.query, keep_blank_values=True))
    query.update(
        after=f"{publication_date}T00:00:00",
        before=f"{publication_date}T23:59:59",
        per_page="100",
    )
    return _fetch_entries_from_wordpress_posts_api(
        urlunsplit(url._replace(query=urlencode(query))),
        limit=None,
    )


def load_current_feed(path: pathlib.Path, feed_url: str) -> set[str] | None:
    """Seed a clean runner with the published RSS before modifying or redeploying it."""
    if path.is_file() and path.stat().st_size:
        root = ElementTree.parse(path).getroot()
        published_xml = None
    elif feed_url:
        # A run can follow another deployment before the CDN's cache expires.
        publication = urlsplit(feed_url)
        query = parse_qsl(publication.query, keep_blank_values=True)
        query.append(("_podcast_refresh", str(time.time_ns())))
        try:
            response = _get_source_response(
                urlunsplit(publication._replace(query=urlencode(query))),
                headers={
                    "Accept": "application/rss+xml, application/xml",
                    "Cache-Control": "no-cache",
                },
            )
            if response.status_code == 404:
                return set()
            response.raise_for_status()
        except requests.RequestException:
            raise SystemExit(
                "Could not load the published podcast feed safely"
            ) from None
        published_xml = response.content
        root = ElementTree.fromstring(published_xml)
    else:
        return None

    if root.tag != "rss" or root.find("channel") is None:
        raise SystemExit("The current podcast feed did not contain RSS XML")
    if published_xml is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(published_xml)
    return {
        url
        for enclosure in root.findall("./channel/item/enclosure")
        if (url := enclosure.get("url"))
    }


def write_episode_from_existing_audio(entry: EntryDict, audio_url: str) -> None:
    """Use the same RSS writer for hosted audio even when there is no local MP3."""
    with tempfile.TemporaryDirectory(prefix="podcast-restore-") as directory:
        sidecar_path = pathlib.Path(directory) / "entry.json"
        sidecar_path.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        sh(PY, str(ROOT / "write_rss.py"), audio_url, str(sidecar_path))


def update_latest_state_snapshot(state: JSONDict) -> None:
    """Maintain legacy top-level keys for backward compatibility."""
    raw_items = state.get("items")
    if not isinstance(raw_items, dict):
        return
    items = cast(StateItems, raw_items)
    latest: JSONDict | None = None
    for data in items.values():
        pub = data.get("last_pub_utc")
        if not isinstance(pub, str) or not pub:
            continue
        if latest is None:
            latest = data
            continue
        latest_pub = str(latest.get("last_pub_utc") or "")
        if pub > latest_pub:
            latest = data
    if latest:
        state["last_pub_utc"] = latest.get("last_pub_utc")
        state["rss_added"] = latest.get("rss_added")
        state["uploaded_url"] = latest.get("uploaded_url")


def newest_sidecar() -> str | None:
    """Return the latest sidecar on disk as a fallback when parsing TTS output."""
    sc = sorted(OUT.glob("*.mp3.rssmeta.json"), key=os.path.getmtime, reverse=True)
    return str(sc[0]) if sc else None


def main() -> None:
    """Coordinate fetching entries, synthesizing audio, uploading, and feed updates."""
    if not RSS_URL:
        raise SystemExit("Missing RSS_URL")

    archive_recovery_date = os.getenv("PODCAST_ARCHIVE_RECOVERY_DATE", "").strip()
    cloudinary = None
    if not archive_recovery_date:
        try:
            backend = parse_audio_storage(os.getenv(AUDIO_STORAGE_ENV))
            require_upload_credentials(backend)
            if backend == CLOUDINARY:
                cloudinary = CloudinaryStorage.from_environment(SLUG)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        print(f"[storage] New uploads use {backend}")

    print("[source] Fetching and validating the source before accessing pipeline state")
    entries = (
        fetch_archive_recovery_entries(archive_recovery_date)
        if archive_recovery_date
        else fetch_entries_from_rss()
    )
    if not entries:
        raise SystemExit("RSS has no entries")

    feed_xml = os.getenv("FEED_PATH", "").strip() or str(
        PUBLIC / (os.getenv("PODCAST_FILE") or f"{SLUG}.xml")
    )
    current_enclosures = load_current_feed(
        pathlib.Path(feed_xml), os.getenv("FEED_URL", "")
    )

    ensure_kv_namespace_id()
    state_key = f"feed:{SLUG}"
    state = _ensure_json_dict(kv_get(state_key) or {})

    raw_items_obj: object = state.setdefault("items", {})
    if not isinstance(raw_items_obj, dict):
        raw_items_obj = {}
        state["items"] = raw_items_obj
    items = cast(StateItems, raw_items_obj)

    raw_usage_obj: object = state.setdefault("usage", {"cumulative_characters": 0})
    if not isinstance(raw_usage_obj, dict):
        raw_usage_obj = {"cumulative_characters": 0}
        state["usage"] = raw_usage_obj
    usage = cast(JSONDict, raw_usage_obj)

    state.setdefault("pending_deploy", False)
    raw_pending_ids = state.get("pending_episode_ids")
    pending_ids = (
        [identifier for identifier in raw_pending_ids if isinstance(identifier, str)]
        if isinstance(raw_pending_ids, list)
        else []
    )
    feed_updated = False
    if pending_ids:
        if current_enclosures is None:
            current_enclosures = set()
        for identifier in pending_ids:
            saved_entry = items.get(identifier, {})
            audio_url = saved_entry.get("uploaded_url")
            if not audio_url or audio_url in current_enclosures:
                continue
            write_episode_from_existing_audio(saved_entry, audio_url)
            current_enclosures.add(audio_url)
            feed_updated = True

    def persist_feed_update(identifier: str, audio_url: str) -> None:
        if current_enclosures is not None:
            current_enclosures.add(audio_url)
        state["pending_deploy"] = True
        if identifier not in pending_ids:
            pending_ids.append(identifier)
        state["pending_episode_ids"] = pending_ids
        update_latest_state_snapshot(state)
        kv_put_or_die(state_key, state)

    total_entries = len(entries)
    force_full_rescan = os.getenv("PODCAST_FULL_RESCAN", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "y",
    }
    last_processed_pub = state.get("last_pub_utc") or ""

    if archive_recovery_date:
        print(f"[storage] Restoring Internet Archive audio for {archive_recovery_date}")
    elif force_full_rescan:
        print("[info] PODCAST_FULL_RESCAN set; scanning entire feed")
    else:
        candidates: list[EntryDict] = []
        for entry in entries:
            link = entry.get("article_link")
            entry_pub = entry.get("article_pub_utc", "")
            if not link:
                candidates.append(entry)
                continue

            identifier = ia_identifier_for_link(link)
            entry_state = items.get(identifier)
            already_recorded = (
                entry_state
                and entry_state.get("rss_added")
                and entry_state.get("last_pub_utc") == entry_pub
                and entry_state.get("uploaded_url")
            )
            if already_recorded and (
                current_enclosures is None
                or entry_state["uploaded_url"] in current_enclosures
            ):
                continue

            if (
                already_recorded
                or not entry_state
                or not entry_state.get("rss_added")
                or (last_processed_pub and entry_pub and entry_pub > last_processed_pub)
            ):
                candidates.append(entry)

        if candidates:
            entries = candidates
            print(
                f"[info] Processing {len(entries)} new/changed RSS entries (out of {total_entries})"
            )
        else:
            entries = cast(list[EntryDict], [])
            print("[info] No new RSS entries detected; skipping re-scan")

    generation_environment_ready = False
    processed = False
    run_characters = 0
    retry_failed_entries = _is_retry_failed_enabled()
    retry_failed_limit = _get_retry_failed_limit()
    retried_exhausted_entries = 0
    max_retry_attempts = _get_max_retry_attempts()
    attempted_entries = 0
    exhausted_entries = 0
    missing_archive_audio = 0

    def estimate_characters(meta_like: Mapping[str, Any]) -> int:
        """Approximate characters for billing before we run expensive TTS work."""
        summary = str(meta_like.get("article_summary") or "")
        summary_clean = re.sub("<.*?>", "", summary)
        subtitle = str(meta_like.get("article_subtitle") or "")
        title = str(meta_like.get("article_title", ""))
        parts: list[str] = [title, subtitle, summary_clean]
        plain = "\n".join([p for p in parts if p]).strip()
        return len(plain)

    for entry in entries:
        link = entry.get("article_link")
        if not link:
            print(f"[skip] Entry missing link: {entry['article_title']}")
            continue

        identifier = ia_identifier_for_link(link)
        entry_state_obj = items.get(identifier)
        if isinstance(entry_state_obj, dict):
            entry_state = entry_state_obj
        else:
            entry_state = {}

        if not entry_state:
            legacy_pub = state.get("last_pub_utc")
            if legacy_pub and legacy_pub == entry["article_pub_utc"]:
                entry_state.update(
                    {
                        "last_pub_utc": legacy_pub,
                        "rss_added": state.get("rss_added", False),
                        "uploaded_url": state.get("uploaded_url"),
                    }
                )
        items[identifier] = entry_state

        entry_state.setdefault("article_title", entry["article_title"])
        entry_state.setdefault("article_link", link)
        entry_state.setdefault("article_pub_utc", entry["article_pub_utc"])
        entry_state.setdefault("tts_characters", estimate_characters(entry))
        entry_state["article_summary"] = entry["article_summary"]
        entry_state["article_summary_html"] = entry.get("article_summary_html", "")
        entry_state["article_subtitle"] = entry.get("article_subtitle", "")
        entry_state["article_image_url"] = entry.get("article_image_url", "")

        archive_url = ia_episode_url(identifier)
        last_pub = entry_state.get("last_pub_utc")
        same_publication = last_pub == entry["article_pub_utc"]
        saved_url = entry_state.get("uploaded_url") if same_publication else None
        already_in_feed = entry_state.get("rss_added") and (
            current_enclosures is None or saved_url in current_enclosures
        )

        print("\n[entry]")
        print(f"  title: {entry['article_title']}")
        print(f"  link:  {link}")
        print(f"  id:    {identifier}")
        print(f"  pub:   {entry['article_pub_utc']}")
        print(f"  feed already updated: {bool(already_in_feed)}")

        if (
            current_enclosures is not None
            and archive_url in current_enclosures
            and (archive_recovery_date or not last_pub or same_publication)
        ):
            print("  → Skipping (Internet Archive audio already in the feed)")
            continue

        failure_attempt_count, stored_max_attempts, retry_exhausted = (
            _get_failure_attempt_summary(entry_state)
        )
        if failure_attempt_count:
            print(
                "  previous failed attempts: "
                f"{failure_attempt_count}/{stored_max_attempts}"
            )

        if not archive_recovery_date and _should_skip_failed_entry(
            entry_state, entry["article_pub_utc"], retry_failed_entries
        ):
            last_failed_at = entry_state.get(FAILED_ENTRY_AT_UTC_KEY, "")
            last_failed_step = entry_state.get(FAILED_ENTRY_STEP_KEY, "")
            print(
                "  → Skipping retry-exhausted entry "
                f"(last_failure_at={last_failed_at}, step={last_failed_step}, "
                f"attempts={failure_attempt_count}/{stored_max_attempts})"
            )
            print(f"  → Set {RETRY_FAILED_ENV_NAME}=1 to retry this entry")
            continue
        if not archive_recovery_date and retry_failed_entries and retry_exhausted:
            if (
                retry_failed_limit is not None
                and retried_exhausted_entries >= retry_failed_limit
            ):
                print(
                    "  → Skipping retry-exhausted entry because "
                    f"{RETRY_FAILED_LIMIT_ENV_NAME}={retry_failed_limit} was reached"
                )
                continue
            retried_exhausted_entries += 1

        public_id = (
            cloudinary.public_id(link, entry["article_pub_utc"]) if cloudinary else ""
        )
        existing_audio_url = None
        if archive_recovery_date:
            if same_publication and already_in_feed:
                continue
            if not ia_has_episode_http(identifier):
                print("  → Internet Archive audio is unavailable")
                missing_archive_audio += 1
                continue
            existing_audio_url = archive_url
        elif same_publication:
            if not saved_url or saved_url == archive_url:
                if ia_has_episode_http(identifier):
                    existing_audio_url = archive_url
            elif public_audio_exists(saved_url):
                existing_audio_url = saved_url

        if not existing_audio_url and cloudinary:
            candidate_url = cloudinary.delivery_url(public_id)
            if public_audio_exists(candidate_url):
                existing_audio_url = candidate_url

        if existing_audio_url and same_publication and already_in_feed:
            print("  → Skipping (already processed)")
            continue

        if existing_audio_url:
            print("  → Restoring feed entry from existing audio")
            write_episode_from_existing_audio(entry, existing_audio_url)

            entry_state.update(
                {
                    "uploaded_url": existing_audio_url,
                    "rss_added": True,
                    "last_pub_utc": entry["article_pub_utc"],
                    "article_pub_utc": entry["article_pub_utc"],
                    "article_subtitle": entry.get("article_subtitle", ""),
                    "article_summary": entry.get("article_summary", ""),
                    "article_summary_html": entry.get("article_summary_html", ""),
                    "article_image_url": entry.get("article_image_url", ""),
                }
            )
            _clear_entry_failure(entry_state)
            persist_feed_update(identifier, existing_audio_url)

            feed_updated = True
            processed = True
            print(f"  Feed updated -> {pathlib.Path(feed_xml).resolve()}")
            print(f"  Audio: {existing_audio_url}")
            continue

        # Otherwise we need to synthesize + upload
        attempted_entries += 1
        if not generation_environment_ready:
            _ensure_audio_generation_environment_ready()
            generation_environment_ready = True

        print("  → Generating audio")
        env = os.environ.copy()
        env["TARGET_ENTRY_LINK"] = link or ""
        try:
            with tempfile.TemporaryDirectory(prefix="podcast-entry-") as entry_dir:
                entry_path = pathlib.Path(entry_dir) / "entry.json"
                entry_path.write_text(
                    json.dumps(entry, ensure_ascii=False), encoding="utf-8"
                )
                out1 = sh(
                    PY,
                    str(ROOT / "one_episode.py"),
                    "--entry-file",
                    str(entry_path),
                    env=env,
                )
        except subprocess.CalledProcessError as exc:
            output_text = getattr(exc, "output", "") or ""
            if not isinstance(output_text, str):
                output_text = str(output_text)
            failure_message = output_text.strip() or str(exc)
            failure_message = _truncate_text(failure_message, FAILURE_MESSAGE_MAX_CHARS)
            if (
                "No such file or directory: 'ffprobe'" in failure_message
                or "No such file or directory: 'ffmpeg'" in failure_message
                or "Unable to acquire impersonated credentials" in failure_message
                or "DefaultCredentialsError" in failure_message
                or "GOOGLE_APPLICATION_CREDENTIALS" in failure_message
                or "IAM Service Account Credentials API" in failure_message
            ):
                raise SystemExit(
                    "Audio generation sanity check failed while running one_episode.py: "
                    f"{failure_message}"
                ) from exc
            _record_entry_failure(
                entry_state,
                identifier=identifier,
                link=link,
                entry_pub_utc=entry["article_pub_utc"],
                step=FAILURE_STEP_GENERATE_AUDIO,
                message=failure_message,
                max_retry_attempts=max_retry_attempts,
            )
            items[identifier] = entry_state
            print("  → ERROR: one_episode.py failed; continuing to next entry")
            print(f"  → Failure stored for id={identifier} link={link}")
            failure_attempt_count, stored_max_attempts, retry_exhausted = (
                _get_failure_attempt_summary(entry_state)
            )
            print(f"  → Retry attempts: {failure_attempt_count}/{stored_max_attempts}")
            if retry_exhausted:
                exhausted_entries += 1
                print(
                    "  → Retry limit reached; future scheduled runs will skip this entry"
                )
            if failure_message:
                print(f"  → Failure summary: {failure_message}")
            if not kv_put(state_key, state):
                print("[kv] Warning: failed to persist failure state to KV")
            continue

        sidecar_path = None
        for line in out1.splitlines()[::-1]:
            if line.startswith("Sidecar: "):
                sidecar_path = line.split("Sidecar: ", 1)[1].strip()
                break
        if not sidecar_path:
            sidecar_path = newest_sidecar()
            if not sidecar_path:
                raise SystemExit("No sidecar found after generation")

        with open(sidecar_path, "r", encoding="utf-8") as f:
            meta = cast(JSONDict, json.load(f))

        generated_this_run = meta.get("tts_generated", True)
        char_count = meta.get("tts_characters")
        if char_count is None:
            char_count = estimate_characters(entry)
        entry_state["tts_characters"] = char_count
        entry_state["article_subtitle"] = meta.get(
            "article_subtitle", entry.get("article_subtitle", "")
        )
        entry_state["article_summary"] = meta.get(
            "article_summary", entry.get("article_summary", "")
        )
        entry_state["article_summary_html"] = meta.get(
            "article_summary_html", entry.get("article_summary_html", "")
        )
        entry_state["article_image_url"] = meta.get(
            "article_image_url", entry.get("article_image_url", "")
        )

        mp3_path = pathlib.Path(meta["mp3_local_path"])
        if cloudinary:
            print("  → Uploading to Cloudinary")
            audio_url = cloudinary.upload(mp3_path, public_id)
        else:
            print("  → Uploading to Internet Archive")
            output = sh(PY, str(ROOT / "upload_to_ia.py"), mp3_path)
            audio_url = next(
                (
                    line.removeprefix("OK: ").strip()
                    for line in reversed(output.splitlines())
                    if line.startswith("OK: ")
                ),
                "",
            )
            if not audio_url:
                raise SystemExit("Upload failed or no Internet Archive URL captured")

        if mp3_path.exists():
            try:
                mp3_path.unlink()
                print(f"  → Deleted local MP3: {mp3_path}")
            except Exception as e:  # noqa: BLE001
                print(f"  → Warning: could not delete MP3: {e}")

        print("  → Updating RSS feed")
        sh(PY, str(ROOT / "write_rss.py"), audio_url, sidecar_path)

        entry_state.update(
            {
                "uploaded_url": audio_url,
                "rss_added": True,
                "last_pub_utc": entry["article_pub_utc"],
                "article_pub_utc": entry["article_pub_utc"],
                "article_subtitle": meta.get(
                    "article_subtitle", entry.get("article_subtitle", "")
                ),
                "article_summary": meta.get(
                    "article_summary", entry.get("article_summary", "")
                ),
                "article_summary_html": meta.get(
                    "article_summary_html", entry.get("article_summary_html", "")
                ),
                "article_image_url": meta.get(
                    "article_image_url", entry.get("article_image_url", "")
                ),
            }
        )
        _clear_entry_failure(entry_state)
        if generated_this_run:
            usage["cumulative_characters"] = (
                usage.get("cumulative_characters", 0) + char_count
            )
            run_characters += char_count
        persist_feed_update(identifier, audio_url)

        feed_updated = True
        processed = True
        print(f"  Feed updated -> {pathlib.Path(feed_xml).resolve()}")
        print(f"  Audio: {audio_url}")

    if attempted_entries == 0 and not processed:
        print("No pending entries - everything up to date")

    cumulative = usage.get("cumulative_characters", 0)

    print("\n[TTS usage]")
    if run_characters:
        print(f"  This run: {run_characters:,} characters")
    else:
        print("  This run: 0 characters (no new synthesis)")

    print(f"  Recorded total: {cumulative:,} characters")

    if run_characters:
        try:
            from tts_usage import fetch_tts_usage

            billing_usage = cast(BillingUsage, fetch_tts_usage())
            summary = _ensure_json_dict(billing_usage.get("summary"))
            billing_used = int(summary.get("characters", 0) or 0)
            print(f"  Billing cycle: {billing_used:,} characters used")

            groups_data_input: object = billing_usage.get("by_group", [])
            if isinstance(groups_data_input, list):
                raw_groups: list[object] = cast(list[object], groups_data_input)
            else:
                raw_groups = []
            groups: dict[str, BillingGroup] = {}
            for raw_row in raw_groups:
                row = _ensure_json_dict(raw_row)
                label = str(row.get("label") or "")
                groups[label] = BillingGroup(
                    characters=int(row.get("characters", 0) or 0),
                    free_tier_remaining=int(row.get("free_tier_remaining", 0) or 0),
                )

            standard = groups.get("standard") or _empty_billing_group()
            premium = groups.get("wavenet_or_neural2") or _empty_billing_group()

            print(
                "    Standard voices: used {:,} characters, {:,} free-tier remaining".format(
                    standard["characters"],
                    standard["free_tier_remaining"],
                )
            )
            print(
                "    WaveNet/Neural2 voices: used {:,} characters, {:,} free-tier remaining".format(
                    premium["characters"],
                    premium["free_tier_remaining"],
                )
            )
        except Exception as e:  # noqa: BLE001
            print(f"  Billing query failed: {e}")

    pending_deploy = state.get("pending_deploy", False)
    deploy_needed = feed_updated or pending_deploy

    if deploy_needed:
        if not feed_updated and pending_deploy:
            print("Feed unchanged but pending deploy exists; retrying deploy")
        ran, success = deploy_pages()
        if ran and success:
            state["pending_deploy"] = False
            state.pop("pending_episode_ids", None)
            kv_put_or_die(state_key, state)
        else:
            state["pending_deploy"] = True
            kv_put_or_die(state_key, state)
            if ran:
                print("Deploy failed; will retry on next run")
            else:
                print("Deploy skipped (missing configuration); will retry when ready")
    else:
        print("Feed unchanged; skipping deploy")

    if archive_recovery_date and state["pending_deploy"]:
        raise SystemExit("Archive recovery feed deployment is still pending")
    if missing_archive_audio:
        raise SystemExit(
            f"Could not recover Internet Archive audio for {missing_archive_audio} posts"
        )
    if exhausted_entries > 0:
        raise SystemExit(
            "Retry limit reached for "
            f"{exhausted_entries} entr{'y' if exhausted_entries == 1 else 'ies'}; "
            "manual retry required for exhausted failures."
        )


def deploy_pages() -> tuple[bool, bool]:
    """Kick Cloudflare Pages so listeners can see RSS/website updates right away."""
    # Optional automatic deploy to Cloudflare Pages with Wrangler
    if CF_API_TOKEN and CF_PAGES_PROJECT:
        wrangler_path = resolve_wrangler_path()
        if wrangler_path:
            try:
                deploy_args = [
                    wrangler_path,
                    "pages",
                    "deploy",
                    "public",
                    "--project-name",
                    CF_PAGES_PROJECT,
                    "--commit-dirty=true",
                ]
                env_branch = os.getenv("CF_PAGES_BRANCH") or os.getenv(
                    "CF_PAGES_PROD_BRANCH"
                )
                env_commit = os.getenv("CF_PAGES_COMMIT")
                git_branch, git_commit = git_info()
                branch = env_branch or git_branch
                commit = env_commit or git_commit
                if branch:
                    deploy_args.extend(["--branch", branch])
                if commit:
                    deploy_args.extend(["--commit-hash", commit])
                sh(*deploy_args)
                print("Cloudflare Pages deploy OK")
                return True, True
            except Exception as e:  # noqa: BLE001
                print(f"Wrangler deploy failed: {e}")
                return True, False
        else:
            print("Wrangler not in PATH, skipping deploy")
            return False, False
    else:
        print("CF Pages env not set, skipping deploy")
        return False, False


if __name__ == "__main__":
    main()
