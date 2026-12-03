"""Tests for pipeline retry exhaustion behavior."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import types

import pytest

content_utils_stub = types.ModuleType("content_utils")
content_utils_stub.resolve_article_content = lambda *args, **kwargs: ("", "", "", "")
content_utils_stub.text_to_html = lambda text: text
sys.modules.setdefault("content_utils", content_utils_stub)

pipeline = __import__("pipeline")


@pytest.fixture(autouse=True)
def internet_archive_credentials(monkeypatch) -> None:
    monkeypatch.setenv("IA_ACCESS_KEY", "test-access-key")
    monkeypatch.setenv("IA_SECRET_KEY", "test-secret-key")


def test_should_skip_failed_entry_only_when_retry_is_exhausted() -> None:
    """Scheduled runs should only skip entries after retry exhaustion.

    Inputs: entry states for non-exhausted and exhausted failures.
    Outputs: False for active retries and True once retries are exhausted.
    Edge cases: manual retry mode remains covered by the helper itself.
    """

    assert (
        pipeline._should_skip_failed_entry(
            {
                pipeline.FAILED_ENTRY_PUB_UTC_KEY: "2026-04-03T00:00:00+00:00",
                pipeline.FAILED_ENTRY_ATTEMPT_COUNT_KEY: 2,
                pipeline.FAILED_ENTRY_MAX_ATTEMPTS_KEY: 3,
                pipeline.FAILED_ENTRY_RETRY_EXHAUSTED_KEY: False,
            },
            "2026-04-03T00:00:00+00:00",
            False,
        )
        is False
    )
    assert (
        pipeline._should_skip_failed_entry(
            {
                pipeline.FAILED_ENTRY_PUB_UTC_KEY: "2026-04-03T00:00:00+00:00",
                pipeline.FAILED_ENTRY_ATTEMPT_COUNT_KEY: 3,
                pipeline.FAILED_ENTRY_MAX_ATTEMPTS_KEY: 3,
                pipeline.FAILED_ENTRY_RETRY_EXHAUSTED_KEY: True,
            },
            "2026-04-03T00:00:00+00:00",
            False,
        )
        is True
    )


def test_fetch_entries_from_rss_falls_back_to_wordpress_posts_api_when_rss_is_blocked(
    monkeypatch,
) -> None:
    """Blocked RSS fetches should use the configured WordPress API fallback.

    Inputs: Cloudflare-style RSS fetch failure plus a mocked WordPress posts payload.
    Outputs: entries built from the fallback JSON payload.
    Edge cases: preserves article metadata from embedded author and featured media data.
    """

    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setattr(
        pipeline,
        "WORDPRESS_POSTS_API_URL",
        "https://example.com/wp-json/wp/v2/posts",
    )
    monkeypatch.setattr(
        pipeline,
        "_fetch_rss_payload",
        lambda rss_url: (
            None,
            "Failed to fetch source RSS feed 'https://example.com/feed.xml': blocked at Cloudflare (HTTP 403).",
        ),
    )

    wordpress_posts_payload = [
        {
            "title": {"rendered": "Example <em>Title</em>"},
            "content": {"rendered": "<p>Full story body</p>"},
            "excerpt": {"rendered": "<p>Short summary</p>"},
            "link": "https://example.com/articles/example-title",
            "date_gmt": "2026-04-03T05:56:12",
            "_embedded": {
                "author": [{"name": "Example Author"}],
                "wp:featuredmedia": [
                    {"source_url": "https://example.com/images/example.jpg"}
                ],
            },
        }
    ]

    class FakeJSONResponse:
        """Simple ``requests`` response stub for fallback API tests."""

        status_code = 200

        def raise_for_status(self) -> None:
            """Mirror ``requests.Response.raise_for_status`` for a successful response."""

        def json(self) -> object:
            """Return the canned WordPress payload for this test."""

            return wordpress_posts_payload

    def fake_http_get(url: str, headers: dict[str, str], timeout: object) -> object:
        assert "_embed=1" in url
        assert "per_page=20" in url
        assert headers["Accept"].startswith("application/json")
        assert timeout == (
            pipeline.RSS_HTTP_CONNECT_TIMEOUT_S,
            pipeline.RSS_HTTP_READ_TIMEOUT_S,
        )
        return FakeJSONResponse()

    monkeypatch.setattr(pipeline.requests, "get", fake_http_get)

    entries = pipeline.fetch_entries_from_rss()

    assert entries == [
        {
            "article_title": "Example Title",
            "article_summary": "Short summary",
            "article_summary_html": "<p>Full story body</p>",
            "article_subtitle": "",
            "article_link": "https://example.com/articles/example-title",
            "article_author": "Example Author",
            "article_pub_utc": "2026-04-03T05:56:12+00:00",
            "article_image_url": "https://example.com/images/example.jpg",
        }
    ]


def test_fetch_entries_from_rss_uses_wordpress_posts_limit_when_requested(
    monkeypatch,
) -> None:
    """Fallback WordPress requests should honor the caller's entry limit.

    Inputs: explicit fetch limit and a mocked WordPress API URL without query params.
    Outputs: request URL that includes the bounded ``per_page`` value.
    Edge cases: does not depend on feedparser when the RSS fetch already failed.
    """

    requested_urls: list[str] = []

    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setattr(
        pipeline,
        "WORDPRESS_POSTS_API_URL",
        "https://example.com/wp-json/wp/v2/posts",
    )
    monkeypatch.setattr(
        pipeline,
        "_fetch_rss_payload",
        lambda rss_url: (None, "Failed to fetch source RSS feed."),
    )

    class FakeJSONResponse:
        """Minimal JSON response stub for WordPress limit coverage."""

        status_code = 200

        def raise_for_status(self) -> None:
            """Mirror the success path of ``requests``."""

        def json(self) -> object:
            """Return one post so the fallback can complete successfully."""

            return [
                {
                    "title": {"rendered": "Example"},
                    "content": {"rendered": "<p>Body</p>"},
                    "excerpt": {"rendered": "<p>Summary</p>"},
                    "link": "https://example.com/articles/example",
                    "date_gmt": "2026-04-03T05:56:12",
                }
            ]

    def fake_http_get(url: str, headers: dict[str, str], timeout: object) -> object:
        requested_urls.append(url)
        return FakeJSONResponse()

    monkeypatch.setattr(pipeline.requests, "get", fake_http_get)

    entries = pipeline.fetch_entries_from_rss(limit=3)

    assert len(entries) == 1
    assert requested_urls == [
        "https://example.com/wp-json/wp/v2/posts?_embed=1&per_page=3"
    ]


def test_main_fails_when_entry_reaches_retry_limit(
    monkeypatch,
    tmp_path: pathlib.Path,
) -> None:
    """The run that exhausts retries should fail the workflow.

    Inputs: one entry already failed twice with max retries set to three.
    Outputs: SystemExit after the third failed attempt is recorded.
    Edge cases: persists state through mocked KV writes without requiring external services.
    """

    credentials_path = tmp_path / "gcp.json"
    credentials_path.write_text("{}", encoding="utf-8")
    state: dict[str, object] = {
        "items": {
            "tts-default-abc123": {
                pipeline.FAILED_ENTRY_PUB_UTC_KEY: "2026-04-03T10:00:00+00:00",
                pipeline.FAILED_ENTRY_ATTEMPT_COUNT_KEY: 2,
                pipeline.FAILED_ENTRY_MAX_ATTEMPTS_KEY: 3,
                pipeline.FAILED_ENTRY_RETRY_EXHAUSTED_KEY: False,
            }
        },
        "usage": {"cumulative_characters": 0},
        "pending_deploy": False,
    }

    monkeypatch.setenv("RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credentials_path))
    monkeypatch.setenv("PODCAST_MAX_RETRY_ATTEMPTS", "3")
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put", lambda key, data: True)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, data: None)
    monkeypatch.setattr(pipeline, "ia_has_episode_http", lambda identifier: False)
    monkeypatch.setattr(
        pipeline,
        "ia_identifier_for_link",
        lambda link: "tts-default-abc123",
    )
    monkeypatch.setattr(
        pipeline,
        "fetch_entries_from_rss",
        lambda: [
            {
                "article_title": "Example",
                "article_link": "https://example.com/article",
                "article_summary": "Summary",
                "article_summary_html": "<p>Summary</p>",
                "article_subtitle": "",
                "article_pub_utc": "2026-04-03T10:00:00+00:00",
                "article_image_url": "",
            }
        ],
    )
    monkeypatch.setattr(
        pipeline,
        "_validate_google_credentials_access",
        lambda: None,
    )
    monkeypatch.setattr(
        pipeline.shutil,
        "which",
        lambda command_name: f"/usr/bin/{command_name}",
    )

    handed_off_paths: list[pathlib.Path] = []

    def fake_sh(*args: object, env=None, cwd=None) -> str:
        assert args[2] == "--entry-file"
        path = pathlib.Path(str(args[3]))
        handed_off_paths.append(path)
        prepared = json.loads(path.read_text(encoding="utf-8"))
        assert prepared["article_link"] == "https://example.com/article"
        assert prepared["article_summary_html"] == "<p>Summary</p>"
        raise subprocess.CalledProcessError(1, [str(arg) for arg in args], "tts failed")

    monkeypatch.setattr(pipeline, "sh", fake_sh)

    try:
        pipeline.main()
    except SystemExit as exc:
        assert str(exc) == (
            "Retry limit reached for 1 entry; manual retry required for exhausted failures."
        )
    else:
        raise AssertionError("Expected SystemExit when retries are exhausted")
    assert len(handed_off_paths) == 1
    assert not handed_off_paths[0].exists()


def test_main_skips_retry_exhausted_entry_on_scheduled_run(
    monkeypatch,
    tmp_path: pathlib.Path,
) -> None:
    """Scheduled runs should skip exhausted entries and not fail repeatedly.

    Inputs: one entry already marked retry exhausted for the same publication timestamp.
    Outputs: normal return from main without reattempting synthesis.
    Edge cases: confirms exhausted entries are not counted as attempted work.
    """

    credentials_path = tmp_path / "gcp.json"
    credentials_path.write_text("{}", encoding="utf-8")
    state: dict[str, object] = {
        "items": {
            "tts-default-abc123": {
                pipeline.FAILED_ENTRY_PUB_UTC_KEY: "2026-04-03T10:00:00+00:00",
                pipeline.FAILED_ENTRY_ATTEMPT_COUNT_KEY: 3,
                pipeline.FAILED_ENTRY_MAX_ATTEMPTS_KEY: 3,
                pipeline.FAILED_ENTRY_RETRY_EXHAUSTED_KEY: True,
                pipeline.FAILED_ENTRY_AT_UTC_KEY: "2026-04-03T12:00:00+00:00",
                pipeline.FAILED_ENTRY_STEP_KEY: pipeline.FAILURE_STEP_GENERATE_AUDIO,
            }
        },
        "usage": {"cumulative_characters": 0},
        "pending_deploy": False,
    }

    monkeypatch.setenv("RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credentials_path))
    monkeypatch.delenv("PODCAST_RETRY_FAILED", raising=False)
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, data: None)
    monkeypatch.setattr(pipeline, "ia_has_episode_http", lambda identifier: False)
    monkeypatch.setattr(
        pipeline,
        "ia_identifier_for_link",
        lambda link: "tts-default-abc123",
    )
    monkeypatch.setattr(
        pipeline,
        "fetch_entries_from_rss",
        lambda: [
            {
                "article_title": "Example",
                "article_link": "https://example.com/article",
                "article_summary": "Summary",
                "article_summary_html": "<p>Summary</p>",
                "article_subtitle": "",
                "article_pub_utc": "2026-04-03T10:00:00+00:00",
                "article_image_url": "",
            }
        ],
    )

    def fail_if_called(*args: object, env=None, cwd=None) -> str:
        raise AssertionError("Exhausted entry should not be retried on scheduled runs")

    monkeypatch.setattr(pipeline, "sh", fail_if_called)

    pipeline.main()


def test_main_fails_fast_when_ffprobe_is_missing(
    monkeypatch,
    tmp_path: pathlib.Path,
) -> None:
    """Missing local audio tooling should fail the run before entry retries begin.

    Inputs: one pending entry plus a PATH lookup that lacks ffprobe.
    Outputs: SystemExit describing the missing binary.
    Edge cases: leaves retry bookkeeping untouched because the environment is not ready.
    """

    credentials_path = tmp_path / "gcp.json"
    credentials_path.write_text("{}", encoding="utf-8")
    state: dict[str, object] = {
        "items": {},
        "usage": {"cumulative_characters": 0},
        "pending_deploy": False,
    }

    monkeypatch.setenv("RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credentials_path))
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "ia_has_episode_http", lambda identifier: False)
    monkeypatch.setattr(
        pipeline,
        "fetch_entries_from_rss",
        lambda: [
            {
                "article_title": "Example",
                "article_link": "https://example.com/article",
                "article_summary": "Summary",
                "article_summary_html": "<p>Summary</p>",
                "article_subtitle": "",
                "article_pub_utc": "2026-04-03T10:00:00+00:00",
                "article_image_url": "",
            }
        ],
    )
    monkeypatch.setattr(
        pipeline,
        "_validate_google_credentials_access",
        lambda: None,
    )
    monkeypatch.setattr(
        pipeline.shutil,
        "which",
        lambda command_name: (
            f"/usr/bin/{command_name}" if command_name == "ffmpeg" else None
        ),
    )

    with pytest.raises(
        SystemExit,
        match="missing required system binary 'ffprobe' on PATH",
    ):
        pipeline.main()


def test_main_fails_fast_when_google_credentials_are_unusable(
    monkeypatch,
    tmp_path: pathlib.Path,
) -> None:
    """Broken Google auth should fail as a sanity error instead of an entry retry.

    Inputs: one pending entry plus a mocked credential refresh failure.
    Outputs: SystemExit describing the credential sanity failure.
    Edge cases: keeps the test local by mocking the credential refresh helper directly.
    """

    credentials_path = tmp_path / "gcp.json"
    credentials_path.write_text("{}", encoding="utf-8")
    state: dict[str, object] = {
        "items": {},
        "usage": {"cumulative_characters": 0},
        "pending_deploy": False,
    }

    monkeypatch.setenv("RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credentials_path))
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed.xml")
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "ia_has_episode_http", lambda identifier: False)
    monkeypatch.setattr(
        pipeline,
        "fetch_entries_from_rss",
        lambda: [
            {
                "article_title": "Example",
                "article_link": "https://example.com/article",
                "article_summary": "Summary",
                "article_summary_html": "<p>Summary</p>",
                "article_subtitle": "",
                "article_pub_utc": "2026-04-03T10:00:00+00:00",
                "article_image_url": "",
            }
        ],
    )
    monkeypatch.setattr(
        pipeline.shutil,
        "which",
        lambda command_name: f"/usr/bin/{command_name}",
    )

    def fail_google_credentials_refresh() -> None:
        raise RuntimeError("Unable to acquire impersonated credentials")

    monkeypatch.setattr(
        pipeline,
        "_validate_google_credentials_access",
        fail_google_credentials_refresh,
    )

    with pytest.raises(
        SystemExit,
        match="Google credential sanity check failed: Unable to acquire impersonated credentials",
    ):
        pipeline.main()


@pytest.mark.parametrize("pending_deploy", [False, True])
def test_no_new_articles_preserve_pending_deploy_handling(
    pending_deploy: bool, monkeypatch
) -> None:
    date = "2026-11-24T12:00:00+00:00"
    entry = {"article_link": "https://example.com/article", "article_pub_utc": date}
    state = {
        "items": {
            "existing": {
                "rss_added": True,
                "last_pub_utc": date,
                "uploaded_url": "https://archive.org/existing.mp3",
            }
        },
        "pending_deploy": pending_deploy,
    }
    deployments: list[bool] = []
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed")
    monkeypatch.setattr(pipeline, "fetch_entries_from_rss", lambda: [entry])
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, value: None)
    monkeypatch.setattr(pipeline, "ia_identifier_for_link", lambda link: "existing")

    def deploy() -> tuple[bool, bool]:
        deployments.append(True)
        return True, True

    def no_audio_or_upload(*args, **kwargs):
        raise AssertionError("An unchanged feed must not generate or upload audio")

    monkeypatch.setattr(pipeline, "sh", no_audio_or_upload)
    monkeypatch.setattr(pipeline, "deploy_pages", deploy)
    pipeline.main()
    assert len(deployments) == int(pending_deploy)
    assert state["pending_deploy"] is False


def test_existing_audio_repairs_feed_without_synthesis(tmp_path, monkeypatch) -> None:
    date = "2026-11-24T12:00:00+00:00"
    entry = {
        "article_link": "https://example.com/article",
        "article_title": "Existing audio",
        "article_summary": "Body",
        "article_pub_utc": date,
    }
    state = {
        "items": {"existing": {"rss_added": False, "last_pub_utc": date}},
        "pending_deploy": False,
    }
    commands: list[tuple[object, ...]] = []
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed")
    monkeypatch.setattr(pipeline, "OUT", tmp_path)
    monkeypatch.setattr(pipeline, "fetch_entries_from_rss", lambda: [entry])
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, value: None)
    monkeypatch.setattr(pipeline, "ia_identifier_for_link", lambda link: "existing")
    monkeypatch.setattr(pipeline, "ia_has_episode_http", lambda identifier: True)
    monkeypatch.setattr(pipeline, "deploy_pages", lambda: (True, True))

    def run(*args, **kwargs) -> str:
        commands.append(args)
        assert str(args[1]).endswith("write_rss.py")
        return ""

    monkeypatch.setattr(pipeline, "sh", run)
    pipeline.main()
    assert len(commands) == 1
    assert state["items"]["existing"]["rss_added"] is True
    assert state["pending_deploy"] is False


def test_archive_recovery_preserves_published_feed_without_storage_secrets(
    tmp_path, monkeypatch
) -> None:
    date = "2026-11-26"
    publication = f"{date}T12:00:00+00:00"
    entry = {
        "article_link": "https://example.com/article",
        "article_title": "Recovered audio",
        "article_summary": "Body",
        "article_pub_utc": publication,
    }
    state = {"items": {}}
    existing = "https://archive.org/download/existing/episode.mp3"
    original = "https://archive.org/download/recovered/episode.mp3"
    enclosures = {existing}
    writes = []
    monkeypatch.setenv("PODCAST_ARCHIVE_RECOVERY_DATE", date)
    monkeypatch.delenv("IA_ACCESS_KEY")
    monkeypatch.delenv("IA_SECRET_KEY")
    monkeypatch.delenv("CLOUDINARY_URL", raising=False)
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed")
    monkeypatch.setattr(pipeline, "fetch_archive_recovery_entries", lambda _: [entry])
    monkeypatch.setattr(pipeline, "load_current_feed", lambda *_: enclosures)
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, value: None)
    monkeypatch.setattr(pipeline, "ia_identifier_for_link", lambda link: "recovered")
    monkeypatch.setattr(pipeline, "ia_has_episode_http", lambda identifier: True)
    monkeypatch.setattr(pipeline, "deploy_pages", lambda: (True, True))

    def run(*args, **kwargs) -> str:
        assert str(args[1]).endswith("write_rss.py")
        writes.append(args[2])
        return ""

    monkeypatch.setattr(pipeline, "sh", run)
    pipeline.main()
    pipeline.main()
    assert writes == [original]
    assert enclosures == {existing, original}
    assert state["items"]["recovered"]["uploaded_url"] == original


def test_cloudinary_requires_its_own_secret_before_fetch(monkeypatch) -> None:
    monkeypatch.setenv("PODCAST_AUDIO_STORAGE", "cloudinary")
    monkeypatch.delenv("CLOUDINARY_URL", raising=False)
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed")

    def unexpected_fetch() -> None:
        pytest.fail("Source fetch started before storage validation")

    monkeypatch.setattr(pipeline, "fetch_entries_from_rss", unexpected_fetch)
    with pytest.raises(
        SystemExit, match="Missing credentials for cloudinary: CLOUDINARY_URL"
    ):
        pipeline.main()


def test_cloudinary_reuses_uploaded_episode_after_an_interrupted_run(
    monkeypatch,
) -> None:
    link = "https://example.com/article"
    publication = "2026-11-27T12:00:00+00:00"
    entry = {
        "article_link": link,
        "article_title": "Uploaded before RSS update",
        "article_summary": "Body",
        "article_pub_utc": publication,
    }
    state = {"items": {}}
    monkeypatch.setenv("PODCAST_AUDIO_STORAGE", "cloudinary")
    monkeypatch.setenv("CLOUDINARY_URL", "cloudinary://123:example@demo")
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed")
    monkeypatch.setattr(pipeline, "fetch_entries_from_rss", lambda: [entry])
    monkeypatch.setattr(pipeline, "load_current_feed", lambda *_: set())
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, value: None)
    monkeypatch.setattr(pipeline, "public_audio_exists", lambda url: True)
    monkeypatch.setattr(pipeline, "deploy_pages", lambda: (True, True))

    def run(*args, **kwargs) -> str:
        assert str(args[1]).endswith("write_rss.py")
        assert args[2].startswith("https://res.cloudinary.com/demo/video/upload/")
        return ""

    monkeypatch.setattr(pipeline, "sh", run)
    pipeline.main()
    uploaded_url = state["items"][pipeline.ia_identifier_for_link(link)]["uploaded_url"]
    assert uploaded_url.startswith("https://res.cloudinary.com/demo/video/upload/")
    assert state["pending_deploy"] is False


def test_new_cloudinary_episode_uses_the_shared_rss_writer(
    tmp_path, monkeypatch
) -> None:
    link = "https://example.com/new-article"
    publication = "2026-11-27T12:00:00+00:00"
    entry = {
        "article_link": link,
        "article_title": "New episode",
        "article_summary": "Body",
        "article_pub_utc": publication,
    }
    mp3 = tmp_path / "episode.mp3"
    mp3.write_bytes(b"test audio")
    sidecar = tmp_path / "episode.mp3.rssmeta.json"
    sidecar.write_text(
        json.dumps(entry | {"mp3_local_path": str(mp3), "tts_generated": False}),
        encoding="utf-8",
    )
    state = {"items": {}}
    uploads = []
    rss_writes = []
    monkeypatch.setenv("PODCAST_AUDIO_STORAGE", "cloudinary")
    monkeypatch.setenv("CLOUDINARY_URL", "cloudinary://123:example@demo")
    monkeypatch.delenv("IA_ACCESS_KEY")
    monkeypatch.delenv("IA_SECRET_KEY")
    monkeypatch.setattr(pipeline, "RSS_URL", "https://example.com/feed")
    monkeypatch.setattr(pipeline, "fetch_entries_from_rss", lambda: [entry])
    monkeypatch.setattr(pipeline, "load_current_feed", lambda *_: set())
    monkeypatch.setattr(pipeline, "ensure_kv_namespace_id", lambda: None)
    monkeypatch.setattr(pipeline, "kv_get", lambda key: state)
    monkeypatch.setattr(pipeline, "kv_put_or_die", lambda key, value: None)
    monkeypatch.setattr(pipeline, "public_audio_exists", lambda url: False)
    monkeypatch.setattr(
        pipeline, "_ensure_audio_generation_environment_ready", lambda: None
    )
    monkeypatch.setattr(pipeline, "deploy_pages", lambda: (True, True))

    def upload(storage, path, public_id):
        assert path == mp3
        url = storage.delivery_url(public_id)
        uploads.append(url)
        return url

    def run(*args, **kwargs) -> str:
        script = pathlib.Path(args[1]).name
        if script == "one_episode.py":
            return f"Sidecar: {sidecar}"
        assert script == "write_rss.py"
        rss_writes.append(args[2])
        return ""

    monkeypatch.setattr(pipeline.CloudinaryStorage, "upload", upload)
    monkeypatch.setattr(pipeline, "sh", run)
    pipeline.main()
    assert len(uploads) == 1
    assert rss_writes == uploads
    assert (
        state["items"][pipeline.ia_identifier_for_link(link)]["uploaded_url"]
        == uploads[0]
    )
