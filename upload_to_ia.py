"""Upload generated MP3s to Internet Archive and print the public download URL."""

from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
import random
import sys
import time
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from typing import Any, Protocol, cast

import internetarchive
import requests

SLUG = os.getenv("PODCAST_SLUG", "default").strip()
IA_ID_PREFIX = os.getenv("IA_ID_PREFIX", SLUG).strip() or SLUG


class ArchiveUploadRejected(Exception):
    """Internet Archive flagged the upload as spam."""


class UploadResponse(Protocol):
    """Subset of the IA response that matters for our success checks."""

    ok: bool


class ArchiveFile(Protocol):
    """Protocol describing the file objects returned by internetarchive."""

    name: str
    md5: str | None


class ArchiveItem(Protocol):
    """Minimal surface from internetarchive.Item that we actually call."""

    def upload(
        self,
        files: Mapping[str, str],
        *,
        metadata: Mapping[str, Any],
        verbose: bool = False,
        request_kwargs: Mapping[str, Any] | None = None,
    ) -> Sequence[UploadResponse]: ...

    def get_files(self) -> Iterable[ArchiveFile]: ...


class VerifiedUploadResponse:
    """Successful upload confirmed by a matching remote checksum."""

    ok = True


class ArchiveSession(Protocol):
    """internetarchive.get_session interface (real or mocked)."""

    def get_item(
        self,
        identifier: str,
        item_metadata: Mapping[str, Any] | None = None,
        request_kwargs: MutableMapping[str, Any] | None = None,
    ) -> ArchiveItem: ...


def get_session(
    config: Mapping[str, Any] | None = None,
    config_file: str | None = None,
    debug: bool = False,
    http_adapter_kwargs: MutableMapping[str, Any] | None = None,
) -> ArchiveSession:
    """Wrapper around internetarchive.get_session so tests can stub it easily."""
    ia = cast(Any, internetarchive)
    return cast(
        ArchiveSession,
        ia.get_session(
            config=config,
            config_file=config_file,
            debug=debug,
            http_adapter_kwargs=http_adapter_kwargs,
        ),
    )


RETRYABLE_STATUS_CODES: set[int] = {408, 425, 429, 500, 502, 503, 504}


def should_retry(exc: requests.exceptions.RequestException) -> bool:
    """Decide whether the raised request exception is safe to retry."""
    response: requests.Response | None = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(exc, requests.exceptions.HTTPError):
        return status in RETRYABLE_STATUS_CODES
    return isinstance(
        exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
    )


def retry_delay(attempt: int, response: requests.Response | None) -> float:
    """Return the number of seconds to wait before the next retry.

    Starts at ~10s and doubles per attempt (capped at 300s normally), honoring
    Retry-After headers. When IA says "slow down"/"reduce your request rate",
    we start at 5 minutes and double up to ~20 minutes to respect their queue
    limits. Adds a little jitter so concurrent uploads do not retry in lockstep.
    """
    base = min(10 * (2 ** (attempt - 1)), 300)
    body = getattr(response, "text", "") if response is not None else ""
    slow_down = isinstance(body, str) and (
        "slow down" in body.lower() or "reduce your request rate" in body.lower()
    )
    if slow_down:
        # Start at 5 minutes and double, capped at 20 minutes, when IA tells us to back off.
        base = min(max(base, 300 * (2 ** (attempt - 1))), 1200)
    headers: Mapping[str, str] | None = getattr(response, "headers", None)
    retry_after = headers.get("Retry-After") if headers else None
    if retry_after:
        try:
            retry_after = float(retry_after)
            base = max(base, retry_after)
        except (TypeError, ValueError):
            pass
    return base * random.uniform(0.9, 1.1)  # nosec B311


def wait_with_progress(seconds: float) -> None:
    """Sleep while printing occasional countdown updates so long waits are visible."""
    remaining = max(0.0, seconds)
    if remaining <= 0:
        return
    print(f"Waiting {remaining:.1f}s before retry...", flush=True)
    interval = 10.0 if remaining > 30 else 5.0
    while remaining > 0:
        sleep_for = min(interval, remaining)
        time.sleep(sleep_for)
        remaining -= sleep_for
        if remaining > 0:
            print(f"... {int(remaining)}s remaining", flush=True)


def local_file_md5(path: pathlib.Path) -> str:
    """Calculate the checksum without reading the entire MP3 into memory."""
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remote_upload_matches(
    session: ArchiveSession,
    identifier: str,
    remote_name: str,
    local_path: pathlib.Path,
    *,
    request_kwargs: Mapping[str, Any],
) -> bool:
    """Confirm an ambiguous upload by matching fresh IA metadata to local MD5."""
    expected_md5 = local_file_md5(local_path)
    try:
        remote_item = session.get_item(identifier, request_kwargs=dict(request_kwargs))
        return any(
            file.name == remote_name
            and file.md5 is not None
            and file.md5.lower() == expected_md5
            for file in remote_item.get_files()
        )
    except requests.exceptions.RequestException as exc:
        print(f"Could not confirm IA upload after timeout: {exc}", flush=True)
        return False


def ia_upload_request_kwargs() -> dict[str, tuple[float, float]]:
    """Use a 120-second read timeout by default, preserving env overrides."""
    try:
        read_timeout = float(os.getenv("IA_UPLOAD_TIMEOUT", "120"))
        if not math.isfinite(read_timeout):
            raise ValueError("non-finite timeout")
    except ValueError:
        read_timeout = 120.0
    return {"timeout": (15.0, max(30.0, read_timeout))}


def upload_with_retries(
    item: ArchiveItem,
    files: Mapping[str, str],
    *,
    metadata: Mapping[str, Any],
    verbose: bool = False,
    max_attempts: int = 5,
    request_kwargs: Mapping[str, Any] | None = None,
    confirm_upload: Callable[[], bool] | None = None,
) -> Sequence[UploadResponse]:
    """Upload files to IA, retrying transient errors with exponential backoff, delaying between attempts via retry_delay so we slow down when IA asks us to."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    request_kwargs = request_kwargs or {}
    for attempt in range(1, max_attempts + 1):
        try:
            print(
                f"Upload attempt {attempt}/{max_attempts} with timeout "
                f"{request_kwargs.get('timeout', 'default')}...",
                flush=True,
            )
            return item.upload(
                files,
                metadata=metadata,
                verbose=verbose,
                request_kwargs=request_kwargs,
            )
        except requests.exceptions.RequestException as exc:
            response = exc.response
            if isinstance(exc, requests.exceptions.HTTPError):
                response_text = response.text if response is not None else ""
                if "appears to be spam" in f"{exc}\n{response_text}".casefold():
                    raise ArchiveUploadRejected(
                        "Internet Archive rejected the upload as spam. "
                        "Check the configured Internet Archive account and credentials "
                        "before rerunning."
                    ) from None
            if (
                isinstance(exc, requests.exceptions.Timeout)
                and confirm_upload is not None
                and confirm_upload()
            ):
                print("IA upload confirmed by remote MD5 after timeout", flush=True)
                return [VerifiedUploadResponse()]
            if not should_retry(exc) or attempt == max_attempts:
                raise
            status = getattr(response, "status_code", "?")
            wait = retry_delay(attempt, response)
            print(
                f"Upload attempt {attempt} failed with status {status}: {exc}. "
                f"Retrying in {wait:.1f}s...",
                flush=True,
            )
            wait_with_progress(wait)
    # This point should be unreachable, but keep mypy/Pylance happy.
    raise RuntimeError("upload_with_retries exhausted without returning or raising")


def get_item_with_retries(
    session: ArchiveSession,
    identifier: str,
    *,
    max_attempts: int,
    request_kwargs: Mapping[str, Any],
) -> ArchiveItem:
    """Fetch item metadata with retries so occasional IA timeouts don't fail the pipeline."""
    for attempt in range(1, max_attempts + 1):
        try:
            print(
                f"Metadata attempt {attempt}/{max_attempts} with timeout "
                f"{request_kwargs.get('timeout', 'default')}...",
                flush=True,
            )
            return session.get_item(identifier, request_kwargs=dict(request_kwargs))
        except requests.exceptions.RequestException as exc:
            if not should_retry(exc) or attempt == max_attempts:
                raise
            response: requests.Response | None = getattr(exc, "response", None)
            status = getattr(response, "status_code", "?")
            wait = retry_delay(attempt, response)
            print(
                f"Metadata attempt {attempt} failed with status {status}: {exc}. "
                f"Retrying in {wait:.1f}s...",
                flush=True,
            )
            wait_with_progress(wait)
    raise RuntimeError("get_item_with_retries exhausted without returning or raising")


def read_sidecar(mp3_path: pathlib.Path) -> dict[str, Any]:
    """Load the JSON metadata produced alongside the MP3."""
    sidecar = mp3_path.with_suffix(mp3_path.suffix + ".rssmeta.json")
    if not sidecar.exists():
        sys.exit(f"Sidecar not found: {sidecar}")
    with open(sidecar, "r", encoding="utf-8") as f:
        return json.load(f)


def link_id(link: str) -> str:
    """Generate deterministic IA identifiers per-article so reruns overwrite safely."""
    h = hashlib.sha1(link.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    return f"tts-{IA_ID_PREFIX}-{h}"


def get_ia_session() -> ArchiveSession:
    """Build the IA session without logging the concrete credential source.

    Inputs: none. Reads IA_ACCESS_KEY and IA_SECRET_KEY from the environment.
    Outputs: initialized ArchiveSession.
    Edge cases: clears IA_CONFIG_FILE so unrelated local settings do not affect
    uploads, while keeping logs free of credential-source details.
    """

    os.environ.pop("IA_CONFIG_FILE", None)
    ak = os.getenv("IA_ACCESS_KEY")
    sk = os.getenv("IA_SECRET_KEY")
    print("Initializing Internet Archive session", flush=True)
    if ak and sk:
        return get_session(config={"s3": {"access": ak, "secret": sk}}, config_file="")
    return get_session(config_file="")


def main() -> None:
    """CLI entry point invoked by pipeline.py right before RSS regeneration."""
    if len(sys.argv) < 2:
        print("Usage: python upload_to_ia.py path/to/file.mp3")
        sys.exit(2)

    mp3_path = pathlib.Path(sys.argv[1]).resolve()
    if not mp3_path.is_file():
        sys.exit(f"Not found: {mp3_path}")

    meta: dict[str, Any] = read_sidecar(mp3_path)
    identifier = link_id(meta["article_link"])
    remote_name = "episode.mp3"

    max_attempts_env = os.getenv("IA_UPLOAD_RETRIES", "8")
    try:
        max_attempts = int(max_attempts_env)
    except ValueError:
        max_attempts = 5
    max_attempts = max(1, max_attempts)
    request_kwargs = ia_upload_request_kwargs()
    print(
        f"Using IA request timeouts connect={request_kwargs['timeout'][0]}s "
        f"read={request_kwargs['timeout'][1]}s\n",
        flush=True,
    )

    session = get_ia_session()
    item: ArchiveItem = get_item_with_retries(
        session,
        identifier,
        max_attempts=max_attempts,
        request_kwargs=request_kwargs,
    )

    try:
        replacing = any(f.name == remote_name for f in item.get_files())
    except Exception:  # noqa: BLE001
        replacing = False
    print(f"{'Replacing' if replacing else 'Creating'} {remote_name} in {identifier}\n")

    to_upload = {remote_name: str(mp3_path)}
    result: Sequence[UploadResponse] = upload_with_retries(
        item,
        to_upload,
        metadata={
            "title": meta["article_title"],
            "mediatype": "audio",
            "language": "und",
            "creator": "Automated RSS to TTS",
            "description": "Auto-generated TTS episode",
            "subject": "podcast;tts;articles",
            "external-identifier": meta.get("article_link", ""),
        },
        verbose=True,
        max_attempts=max_attempts,
        request_kwargs=request_kwargs,
        confirm_upload=lambda: remote_upload_matches(
            session,
            identifier,
            remote_name,
            mp3_path,
            request_kwargs=request_kwargs,
        ),
    )

    ok = all(getattr(r, "ok", False) for r in result)
    if not ok:
        print("Upload failed:")
        for r in result:
            if not getattr(r, "ok", False):
                print(r)
        sys.exit(1)

    url = f"https://archive.org/download/{identifier}/{remote_name}"
    print("OK:", url)


if __name__ == "__main__":
    try:
        main()
    except ArchiveUploadRejected as exc:
        sys.exit(str(exc))
