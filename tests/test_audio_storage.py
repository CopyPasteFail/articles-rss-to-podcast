"""Verify requests sent to Cloudinary without production credentials."""

import hashlib

import pytest
import requests

from audio_storage import CloudinaryStorage, parse_audio_storage


def test_explicit_audio_storage_and_legacy_default() -> None:
    assert parse_audio_storage(None) == "internet_archive"
    assert parse_audio_storage("cloudinary") == "cloudinary"
    with pytest.raises(ValueError, match="PODCAST_AUDIO_STORAGE"):
        parse_audio_storage("automatic")


def test_cloudinary_upload_signs_the_folder_and_never_overwrites(tmp_path, monkeypatch):
    path = tmp_path / "test.mp3"
    path.write_bytes(b"synthetic test data")
    storage = CloudinaryStorage("demo", "123", "test-key", "geektime")
    public_id = "geektime/article"
    audio_url = (
        "https://res.cloudinary.com/demo/video/upload/v1712345678/geektime/article.mp3"
    )
    monkeypatch.setattr("audio_storage.time.time", lambda: 1712345678)

    def post(url, *, data, files, timeout, allow_redirects):
        assert url == "https://api.cloudinary.com/v1_1/demo/video/upload"
        assert data == {
            "asset_folder": "geektime",
            "overwrite": "false",
            "public_id": public_id,
            "timestamp": "1712345678",
            "api_key": "123",
            "signature": hashlib.sha256(
                b"asset_folder=geektime&overwrite=false&public_id=geektime/article&timestamp=1712345678test-key"
            ).hexdigest(),
        }
        assert files["file"][1].read() == path.read_bytes()
        assert not allow_redirects
        response = requests.Response()
        response.status_code = 200
        response._content = (
            f'{{"public_id":"{public_id}","secure_url":"{audio_url}"}}'.encode()
        )
        return response

    monkeypatch.setattr("audio_storage.requests.post", post)
    assert storage.upload(path, public_id) == audio_url


def test_malformed_cloudinary_url_does_not_expose_credentials(monkeypatch) -> None:
    monkeypatch.setenv("CLOUDINARY_URL", "cloudinary://123:bogus@[unclosed")
    with pytest.raises(ValueError, match="^Invalid CLOUDINARY_URL$"):
        CloudinaryStorage.from_environment("geektime")
