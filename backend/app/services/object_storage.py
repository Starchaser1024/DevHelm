from __future__ import annotations

import hashlib
import hmac
import os
import re
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

from app.core.config import settings

_ERROR_LINE_RE = re.compile(
    r"(?:error|failed|failure|exception|traceback|assertionerror|fatal|panic)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StoredObjectRef:
    key: str
    sha256: str
    size_bytes: int
    backend: str
    deduplicated: bool


@dataclass(frozen=True)
class ColdHotLogResult:
    object_key: str | None
    sha256: str | None
    size_bytes: int
    summary: str
    inline_text: str | None
    backend: str
    deduplicated: bool


def content_addressed_log_key(content: bytes, prefix: str = "ci-logs") -> tuple[str, str]:
    digest = hashlib.sha256(content).hexdigest()
    return f"{prefix}/{digest[:2]}/{digest}.log", digest


def _sigv4_headers(
    *,
    method: str,
    url: str,
    access_key: str,
    secret_key: str,
    region: str,
    payload: bytes,
    content_type: str | None = None,
) -> dict[str, str]:
    parsed = urlparse(url)
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    canonical_uri = quote(parsed.path or "/", safe="/-_.~")
    host = parsed.netloc
    signed_headers_map = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        signed_headers_map["content-type"] = content_type

    sorted_keys = sorted(signed_headers_map)
    canonical_headers = "".join(f"{k}:{signed_headers_map[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join(
        [method.upper(), canonical_uri, "", canonical_headers, signed_headers, payload_hash]
    )

    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    signing_key = _sign(
        _sign(_sign(_sign(f"AWS4{secret_key}".encode("utf-8"), date_stamp), region), "s3"),
        "aws4_request",
    )
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


class LogObjectStore:
    """Content-addressed SHA-256 log store supporting MinIO S3 with local directory fallback."""

    def __init__(
        self,
        *,
        backend: str | None = None,
        local_dir: str | Path | None = None,
        minio_endpoint: str | None = None,
        minio_access_key: str | None = None,
        minio_secret_key: str | None = None,
        minio_bucket: str | None = None,
        minio_region: str | None = None,
        timeout_seconds: float = 2.0,
    ) -> None:
        self.backend = (backend or settings.object_storage_backend or "local").strip().lower()
        self.local_dir = Path(local_dir or settings.object_storage_dir)
        self.minio_endpoint = (minio_endpoint or settings.minio_endpoint).rstrip("/")
        self.minio_access_key = minio_access_key or settings.minio_access_key
        self.minio_secret_key = minio_secret_key or settings.minio_secret_key
        self.minio_bucket = minio_bucket or settings.minio_bucket
        self.minio_region = minio_region or settings.minio_region
        self.timeout_seconds = timeout_seconds
        self._bucket_ensured = False
        self._lock = threading.Lock()
        self._known_keys: OrderedDict[str, str] = OrderedDict()
        self._max_known_keys = 4096
        self._http_client: httpx.Client | None = None

    def _get_http_client(self) -> httpx.Client:
        with self._lock:
            if self._http_client is None or self._http_client.is_closed:
                limits = httpx.Limits(max_connections=64, max_keepalive_connections=32)
                self._http_client = httpx.Client(timeout=self.timeout_seconds, limits=limits)
            return self._http_client

    def _remember_key(self, key: str, backend_name: str) -> None:
        with self._lock:
            self._known_keys[key] = backend_name
            self._known_keys.move_to_end(key)
            while len(self._known_keys) > self._max_known_keys:
                self._known_keys.popitem(last=False)

    def _known_backend(self, key: str) -> str | None:
        with self._lock:
            return self._known_keys.get(key)

    def _local_path(self, key: str) -> Path:
        safe_parts = [part for part in key.replace("\\", "/").split("/") if part and part not in {".", ".."}]
        return self.local_dir.joinpath(*safe_parts)

    def _put_local(self, key: str, content: bytes, digest: str) -> StoredObjectRef:
        target = self._local_path(key)
        if target.exists():
            self._remember_key(key, "local")
            return StoredObjectRef(
                key=key,
                sha256=digest,
                size_bytes=len(content),
                backend="local",
                deduplicated=True,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        # Atomic rename prevents concurrent readers/writers from observing partial logs.
        fd, tmp_name = tempfile.mkstemp(prefix=".log-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        self._remember_key(key, "local")
        return StoredObjectRef(
            key=key,
            sha256=digest,
            size_bytes=len(content),
            backend="local",
            deduplicated=False,
        )

    def _get_local(self, key: str) -> bytes | None:
        target = self._local_path(key)
        if not target.is_file():
            return None
        return target.read_bytes()

    def _minio_url(self, key: str | None = None) -> str:
        if key:
            return f"{self.minio_endpoint}/{self.minio_bucket}/{key.lstrip('/')}"
        return f"{self.minio_endpoint}/{self.minio_bucket}"

    def _ensure_minio_bucket(self, client: httpx.Client) -> None:
        if self._bucket_ensured:
            return
        with self._lock:
            if self._bucket_ensured:
                return
            bucket_url = self._minio_url()
            headers = _sigv4_headers(
                method="PUT",
                url=bucket_url,
                access_key=self.minio_access_key,
                secret_key=self.minio_secret_key,
                region=self.minio_region,
                payload=b"",
            )
            resp = client.put(bucket_url, headers=headers)
            if resp.status_code not in {200, 204, 409}:
                resp.raise_for_status()
            self._bucket_ensured = True

    def _put_minio(self, key: str, content: bytes, digest: str) -> StoredObjectRef:
        if self._known_backend(key) == "minio":
            return StoredObjectRef(
                key=key,
                sha256=digest,
                size_bytes=len(content),
                backend="minio",
                deduplicated=True,
            )
        object_url = self._minio_url(key)
        client = self._get_http_client()
        self._ensure_minio_bucket(client)
        head_headers = _sigv4_headers(
            method="HEAD",
            url=object_url,
            access_key=self.minio_access_key,
            secret_key=self.minio_secret_key,
            region=self.minio_region,
            payload=b"",
        )
        head_resp = client.head(object_url, headers=head_headers)
        if head_resp.status_code == 200:
            self._remember_key(key, "minio")
            return StoredObjectRef(
                key=key,
                sha256=digest,
                size_bytes=len(content),
                backend="minio",
                deduplicated=True,
            )
        put_headers = _sigv4_headers(
            method="PUT",
            url=object_url,
            access_key=self.minio_access_key,
            secret_key=self.minio_secret_key,
            region=self.minio_region,
            payload=content,
            content_type="text/plain; charset=utf-8",
        )
        put_resp = client.put(object_url, headers=put_headers, content=content)
        put_resp.raise_for_status()
        self._remember_key(key, "minio")
        return StoredObjectRef(
            key=key,
            sha256=digest,
            size_bytes=len(content),
            backend="minio",
            deduplicated=False,
        )

    def _get_minio(self, key: str) -> bytes | None:
        object_url = self._minio_url(key)
        client = self._get_http_client()
        headers = _sigv4_headers(
            method="GET",
            url=object_url,
            access_key=self.minio_access_key,
            secret_key=self.minio_secret_key,
            region=self.minio_region,
            payload=b"",
        )
        resp = client.get(object_url, headers=headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content

    def put_text(self, text: str, *, prefix: str = "ci-logs") -> StoredObjectRef:
        content = text.encode("utf-8")
        key, digest = content_addressed_log_key(content, prefix=prefix)
        if self.backend in {"minio", "auto"}:
            try:
                return self._put_minio(key, content, digest)
            except httpx.HTTPError:
                return self._put_local(key, content, digest)
        return self._put_local(key, content, digest)

    def get_text(self, key: str) -> str | None:
        if self.backend in {"minio", "auto"}:
            try:
                raw = self._get_minio(key)
                if raw is not None:
                    return raw.decode("utf-8", errors="replace")
            except httpx.HTTPError:
                pass
        raw_local = self._get_local(key)
        if raw_local is None:
            return None
        return raw_local.decode("utf-8", errors="replace")


def summarize_log_excerpt(raw_log: str, max_chars: int | None = None) -> str:
    limit = max_chars or settings.ci_log_summary_max_chars
    cleaned = raw_log.strip()
    if len(cleaned) <= limit:
        return cleaned
    match = _ERROR_LINE_RE.search(cleaned)
    if match is not None:
        start = cleaned.rfind("\n", 0, max(0, match.start() - 160))
        excerpt_start = 0 if start < 0 else start + 1
        return cleaned[excerpt_start : excerpt_start + limit].strip()
    return cleaned[:limit]


_DEFAULT_STORE_LOCK = threading.Lock()
_DEFAULT_STORE_CACHE: tuple[tuple[str, str, str, str], LogObjectStore] | None = None


def get_default_object_store() -> LogObjectStore:
    global _DEFAULT_STORE_CACHE
    sig = (
        (settings.object_storage_backend or "local").strip().lower(),
        str(settings.object_storage_dir),
        settings.minio_endpoint.rstrip("/"),
        settings.minio_bucket,
    )
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE_CACHE is not None and _DEFAULT_STORE_CACHE[0] == sig:
            return _DEFAULT_STORE_CACHE[1]
        store = LogObjectStore()
        _DEFAULT_STORE_CACHE = (sig, store)
        return store


def store_ci_log_cold_hot(
    raw_log: str | None,
    *,
    store: LogObjectStore | None = None,
    cold_threshold_bytes: int | None = None,
    force_offload: bool = False,
) -> ColdHotLogResult:
    if not raw_log:
        return ColdHotLogResult(
            object_key=None,
            sha256=None,
            size_bytes=0,
            summary="",
            inline_text=None,
            backend="none",
            deduplicated=False,
        )

    encoded = raw_log.encode("utf-8")
    size_bytes = len(encoded)
    threshold = settings.ci_log_cold_threshold_bytes if cold_threshold_bytes is None else cold_threshold_bytes
    summary = summarize_log_excerpt(raw_log)

    if force_offload or size_bytes >= threshold:
        target_store = store or get_default_object_store()
        ref = target_store.put_text(raw_log)
        return ColdHotLogResult(
            object_key=ref.key,
            sha256=ref.sha256,
            size_bytes=ref.size_bytes,
            summary=summary,
            inline_text=None,
            backend=ref.backend,
            deduplicated=ref.deduplicated,
        )

    digest = hashlib.sha256(encoded).hexdigest()
    return ColdHotLogResult(
        object_key=None,
        sha256=digest,
        size_bytes=size_bytes,
        summary=summary,
        inline_text=raw_log,
        backend="inline",
        deduplicated=False,
    )
