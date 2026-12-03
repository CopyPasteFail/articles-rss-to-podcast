"""Select episode storage and upload MP3s to Cloudinary."""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests

AUDIO_STORAGE_ENV = "PODCAST_AUDIO_STORAGE"
INTERNET_ARCHIVE = "internet_archive"
CLOUDINARY = "cloudinary"
UPLOAD_SECRET_NAMES = {
    INTERNET_ARCHIVE: ("IA_ACCESS_KEY", "IA_SECRET_KEY"),
    CLOUDINARY: ("CLOUDINARY_URL",),
}


def parse_audio_storage(value: str | None) -> str:
    """Keep Internet Archive as the default for feeds without a selector."""
    backend = INTERNET_ARCHIVE if value is None else value.strip()
    if backend not in UPLOAD_SECRET_NAMES:
        raise ValueError(f"{AUDIO_STORAGE_ENV} must be internet_archive or cloudinary")
    return backend


def require_upload_credentials(backend: str) -> None:
    """Validate the selected provider without reading the other one's secrets."""
    missing = [
        name for name in UPLOAD_SECRET_NAMES[backend] if not os.getenv(name, "").strip()
    ]
    if missing:
        raise ValueError(f"Missing credentials for {backend}: {', '.join(missing)}")


@dataclass(frozen=True)
class CloudinaryStorage:
    cloud_name: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    asset_folder: str

    @classmethod
    def from_environment(cls, default_folder: str) -> CloudinaryStorage:
        """Parse the credential URL without including its contents in errors."""
        try:
            url = urlsplit(os.getenv("CLOUDINARY_URL", "").strip())
            port = url.port
        except ValueError:
            raise ValueError("Invalid CLOUDINARY_URL") from None
        cloud_name = url.hostname or ""
        key = unquote(url.username or "")
        secret = unquote(url.password or "")
        if (
            url.scheme != "cloudinary"
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", cloud_name)
            or not re.fullmatch(r"[0-9]+", key)
            or not secret
            or port is not None
            or url.path
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "CLOUDINARY_URL must contain the Cloudinary key, secret, and cloud name"
            )

        folder = os.getenv("CLOUDINARY_ASSET_FOLDER", default_folder).strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", folder):
            raise ValueError("CLOUDINARY_ASSET_FOLDER must be a Cloudinary folder path")
        return cls(cloud_name, key, secret, folder)

    def public_id(self, link: str, publication: str) -> str:
        """Give each article version an ID that can be reused after a failed run."""
        digest = hashlib.sha256(f"{link}\n{publication}".encode()).hexdigest()[:32]
        return f"{self.asset_folder}/{digest}"

    def delivery_url(self, public_id: str) -> str:
        return f"https://res.cloudinary.com/{self.cloud_name}/video/upload/v1/{public_id}.mp3"

    def upload(self, path: Path, public_id: str) -> str:
        """Make a signed Upload API request confined to the configured asset folder."""
        params = {
            "asset_folder": self.asset_folder,
            "overwrite": "false",
            "public_id": public_id,
            "timestamp": str(int(time.time())),
        }
        # Cloudinary signs the sorted upload parameters followed by the API secret.
        to_sign = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
        signature = hashlib.sha256((to_sign + self.api_secret).encode()).hexdigest()
        endpoint = f"https://api.cloudinary.com/v1_1/{self.cloud_name}/video/upload"

        with path.open("rb") as audio:
            try:
                response = requests.post(
                    endpoint,
                    data=params | {"api_key": self.api_key, "signature": signature},
                    files={"file": (path.name, audio, "audio/mpeg")},
                    timeout=(15, 120),
                    allow_redirects=False,
                )
            except requests.RequestException:
                raise RuntimeError("Cloudinary upload request failed") from None
        if not 200 <= response.status_code < 300:
            raise RuntimeError(
                f"Cloudinary upload failed (HTTP {response.status_code})"
            )
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError(
                "Cloudinary returned an invalid upload response"
            ) from None

        if not isinstance(payload, dict) or payload.get("public_id") != public_id:
            raise RuntimeError("Cloudinary did not confirm the requested audio asset")
        if payload.get("existing") is True and not payload.get("secure_url"):
            return self.delivery_url(public_id)
        url = payload.get("secure_url")
        prefix = f"https://res.cloudinary.com/{self.cloud_name}/video/upload/"
        if not isinstance(url, str) or not re.fullmatch(
            rf"{re.escape(prefix)}(?:v[0-9]+/)?{re.escape(public_id)}\.mp3", url
        ):
            raise RuntimeError("Cloudinary did not return a public MP3 URL")
        return url
