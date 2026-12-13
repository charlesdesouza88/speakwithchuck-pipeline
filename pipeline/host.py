"""Public MP4 hosting module (S3 / Cloudflare R2, Cloudinary, or dry-run).

Uploads the `_cover.mp4` file and verifies the returned public GET URL responds with 200.
All external calls are guarded by `retry_twice`.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

import boto3
import requests

from .config import BUFFER_ORG_ID, retry_twice

logger = logging.getLogger(__name__)

BUFFER_UPLOADS_URL = os.environ.get("BUFFER_UPLOADS_URL", "https://uploads.buffer.com/uploads")


@dataclass(frozen=True)
class HostUploadResult:
    backend: str
    local_path: str
    public_url: str
    size_bytes: int
    verified: bool


def _verify_public_url(url: str, timeout: int = 20) -> bool:
    def _head() -> bool:
        resp = requests.head(url, allow_redirects=True, timeout=timeout)
        if resp.status_code == 405:
            resp = requests.get(url, stream=True, timeout=timeout)
            resp.close()
        if resp.status_code >= 400:
            raise RuntimeError(f"Public URL check failed with HTTP {resp.status_code}: {url}")
        return True

    return retry_twice(_head, label=f"host.verify_url")


def _upload_s3_or_r2(local_path: Path, remote_key: str) -> HostUploadResult:
    bucket = os.environ.get("S3_BUCKET", "").strip()
    if not bucket:
        raise RuntimeError("S3_BUCKET is required for S3/R2 hosting.")
    endpoint_url = os.environ.get("S3_ENDPOINT_URL", "").strip() or None
    region = os.environ.get("S3_REGION", "auto" if endpoint_url else "us-east-1").strip()
    access_key = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY")
    public_base = os.environ.get("S3_PUBLIC_BASE_URL", "").strip().rstrip("/")
    acl = os.environ.get("S3_OBJECT_ACL", "").strip()  # e.g., "public-read" for S3; empty for R2

    client = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
    )

    extra_args: dict[str, str] = {"ContentType": "video/mp4"}
    if acl:
        extra_args["ACL"] = acl

    def _put() -> None:
        client.upload_file(str(local_path), bucket, remote_key, ExtraArgs=extra_args)

    retry_twice(_put, label=f"host.s3.upload.{local_path.name}")

    if public_base:
        public_url = f"{public_base}/{remote_key.lstrip('/')}"
    elif endpoint_url:
        raise RuntimeError(
            "S3_PUBLIC_BASE_URL is required when using a custom S3_ENDPOINT_URL (e.g. Cloudflare R2)."
        )
    else:
        public_url = f"https://{bucket}.s3.{region}.amazonaws.com/{remote_key.lstrip('/')}"

    verified = _verify_public_url(public_url)
    return HostUploadResult(
        backend="s3",
        local_path=str(local_path),
        public_url=public_url,
        size_bytes=local_path.stat().st_size,
        verified=verified,
    )


def _upload_cloudinary(local_path: Path, remote_key: str) -> HostUploadResult:
    cloud_name = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
    api_key = os.environ.get("CLOUDINARY_API_KEY", "").strip()
    api_secret = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
    if not (cloud_name and api_key and api_secret):
        raise RuntimeError(
            "CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET are required."
        )

    public_id = remote_key.rsplit(".", 1)[0].lstrip("/")
    url = f"https://api.cloudinary.com/v1_1/{cloud_name}/video/upload"

    def _post() -> str:
        ts = str(int(time.time()))
        to_sign = f"overwrite=true&public_id={public_id}&timestamp={ts}{api_secret}"
        signature = hashlib.sha1(to_sign.encode("utf-8")).hexdigest()
        with local_path.open("rb") as fh:
            resp = requests.post(
                url,
                data={
                    "api_key": api_key,
                    "timestamp": ts,
                    "public_id": public_id,
                    "overwrite": "true",
                    "signature": signature,
                },
                files={"file": (local_path.name, fh, "video/mp4")},
                timeout=120,
            )
        resp.raise_for_status()
        data = resp.json()
        secure_url = data.get("secure_url")
        if not secure_url:
            raise RuntimeError(f"Cloudinary upload returned no secure_url: {data}")
        return str(secure_url)

    public_url = retry_twice(_post, label=f"host.cloudinary.upload.{local_path.name}")
    verified = _verify_public_url(public_url)
    return HostUploadResult(
        backend="cloudinary",
        local_path=str(local_path),
        public_url=public_url,
        size_bytes=local_path.stat().st_size,
        verified=verified,
    )


def _upload_buffer_tus(local_path: Path) -> HostUploadResult:
    """Upload MP4 directly to Buffer's TUS upload service (https://uploads.buffer.com/uploads).

    Returns a `buffer-asset://<asset_id>` URI consumed by GraphQLBufferBackend.create_draft.
    Requires BUFFER_API_KEY with `assets:write` scope (no separate S3/R2/Cloudinary needed).
    """
    api_key = os.environ.get("BUFFER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("BUFFER_API_KEY is required for Buffer TUS upload.")
    org_id = os.environ.get("BUFFER_ORG_ID", BUFFER_ORG_ID).strip()
    size = local_path.stat().st_size

    fname_b64 = base64.b64encode(local_path.name.encode("utf-8")).decode("ascii")
    org_b64 = base64.b64encode(org_id.encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Tus-Resumable": "1.0.0",
        "Content-Type": "application/offset+octet-stream",
        "Upload-Length": str(size),
        "Upload-Metadata": f"filename {fname_b64},organizationId {org_b64}",
    }

    def _post() -> str:
        with local_path.open("rb") as fh:
            resp = requests.post(
                BUFFER_UPLOADS_URL,
                headers=headers,
                data=fh,
                timeout=180,
            )
        resp.raise_for_status()
        data = resp.json()
        asset_id = data.get("id")
        if not asset_id:
            raise RuntimeError(f"Buffer TUS upload returned no asset id: {data}")
        return str(asset_id)

    asset_id = retry_twice(_post, label=f"host.buffer_tus.upload.{local_path.name}")
    return HostUploadResult(
        backend="buffer_tus",
        local_path=str(local_path),
        public_url=f"buffer-asset://{asset_id}",
        size_bytes=size,
        verified=True,
    )


def upload_video(
    local_path: Path | str,
    *,
    remote_prefix: str = "reels",
    dry_run: bool = False,
) -> HostUploadResult:
    """Upload a rendered `_cover.mp4` to public storage (S3/R2, Cloudinary, or Buffer TUS)."""
    path = Path(local_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found for upload: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"Refusing to upload empty file: {path}")

    remote_key = f"{remote_prefix.strip('/')}/{path.name}"

    if dry_run:
        base = os.environ.get(
            "S3_PUBLIC_BASE_URL", "https://media.speakwithchuck.example"
        ).rstrip("/")
        return HostUploadResult(
            backend="dry_run",
            local_path=str(path),
            public_url=f"{base}/{remote_key}",
            size_bytes=size,
            verified=False,
        )

    backend = os.environ.get("HOST_BACKEND", "").strip().lower()
    if backend == "s3" or (not backend and os.environ.get("S3_BUCKET")):
        return _upload_s3_or_r2(path, remote_key)
    if backend == "cloudinary" or (not backend and os.environ.get("CLOUDINARY_CLOUD_NAME")):
        return _upload_cloudinary(path, remote_key)
    if backend == "buffer_tus" or (not backend and os.environ.get("BUFFER_API_KEY")):
        return _upload_buffer_tus(path)

    raise RuntimeError(
        "No video host configured. Set S3_BUCKET (+ S3_PUBLIC_BASE_URL for R2), "
        "CLOUDINARY_*, or BUFFER_API_KEY (direct Buffer TUS upload), or run with --dry-run."
    )
