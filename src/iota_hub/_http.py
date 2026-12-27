"""The HTTP layer: one retrying request method, and the S3 upload.

Everything above this module works in models; everything below is ``httpx``.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from pathlib import Path
from time import sleep as _default_sleep
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._version import __version__
from .errors import IotaHubError, TransportError, parse_retry_after
from .models import PublicUploadTarget

#: The production API base. The client appends :data:`API_PREFIX` (design D16).
DEFAULT_BASE_URL = "https://api.iota-hub.com"

#: The versioned public surface, appended to whatever base URL is configured.
API_PREFIX = "/public/v1"

#: Backoff is ``BACKOFF_BASE * 2 ** attempt`` seconds, capped.
BACKOFF_BASE = 0.5
BACKOFF_CAP = 20.0

_CHUNK = 1024 * 1024

#: Hosts a key may be sent to over plain ``http``: the local machine only.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class Transport:
    """Sends requests to one IOTA Hub deployment with one API key.

    ``base_url`` is the **API base**, not the versioned surface: the transport
    appends ``/public/v1`` itself, so ``http://localhost:8000`` and
    ``https://x.execute-api.us-west-2.amazonaws.com/dev/api`` both work.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 30.0,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
        user_agent: str | None = None,
        sleep: Callable[[float], None] = _default_sleep,
    ) -> None:
        self.api_key = clean_api_key(api_key)
        self.base_url = normalize_base_url(base_url)
        check_base_url(self.base_url)
        self.api_root = f"{self.base_url}{API_PREFIX}"
        self.max_retries = max_retries
        self.user_agent = user_agent or f"iota-hub-python/{__version__}"
        #: Injectable so tests never wait (conventions § 6).
        self.sleep = sleep
        #: The shared httpx client. It carries **no** API key of its own:
        #: :meth:`request` adds the header per call, so a presigned S3 URL
        #: (upload or download) can use this same client safely.
        self.client = httpx.Client(timeout=timeout, transport=transport)

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Transport:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- API requests ------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        headers: dict[str, str] | None = None,
        authenticate: bool = True,
    ) -> httpx.Response:
        """Call the API and return the response, or raise an :class:`IotaHubError`.

        ``authenticate=False`` leaves out ``X-API-Key``, for the key-exchange
        calls that run before there is a Hub key. ``headers`` are added as given.

        Retries ``429``, ``5xx`` and transport failures with exponential backoff,
        honouring ``Retry-After`` when the response carries one. So is ``409
        concurrent_operation`` on a retry with an ``idempotency_key``: the
        attempt whose answer was lost is still running, and the same key reads
        its result once it is done. Any other ``4xx`` is raised immediately —
        retrying a rejected request only wastes the caller's rate-limit budget.
        """
        url = f"{self.api_root}{path}"
        sent = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if authenticate:
            sent["X-API-Key"] = self.api_key
        if idempotency_key:
            sent["Idempotency-Key"] = idempotency_key
        sent.update(headers or {})
        query = _clean_params(params)

        attempt = 0
        while True:
            try:
                response = self.client.request(
                    method, url, json=json, params=query, headers=sent
                )
            except httpx.HTTPError as exc:
                if attempt >= self.max_retries:
                    raise TransportError(
                        f"{method} {url} failed: {exc}",
                        hint="Check the connection and the base URL, then try again.",
                        cause=exc,
                    ) from exc
                self.sleep(_backoff(attempt))
                attempt += 1
                continue

            if response.status_code < 400:
                return response
            error = IotaHubError.from_response(response)
            still_running = (
                error.code == "concurrent_operation"
                and idempotency_key is not None
                and attempt > 0
            )
            retryable = _retryable(response.status_code) or still_running
            if not retryable or attempt >= self.max_retries:
                raise error

            retry_after = parse_retry_after(response.headers.get("Retry-After"))
            self.sleep(retry_after if retry_after is not None else _backoff(attempt))
            attempt += 1

    # -- S3 uploads --------------------------------------------------------

    def upload_to_s3(
        self, target: PublicUploadTarget, path_or_bytes: str | Path | bytes
    ) -> None:
        """POST one file to its presigned target.

        The API key is deliberately **not** sent: the presigned form is the
        credential, and S3 has no business seeing the key. Every entry of
        ``fields`` goes into the form exactly as returned, in order, and the
        file part comes last.

        A path is streamed from a handle opened for this call alone, so an
        aperture record is never held in memory whole and a second call (the
        workflow's retry) sends the whole file again. A file that cannot be
        opened or read is ``missing_files``, naming the slot and filename.
        """
        if isinstance(path_or_bytes, bytes):
            self._post_to_s3(target, path_or_bytes)
            return
        path = Path(path_or_bytes)
        try:
            with open(path, "rb") as handle:
                self._post_to_s3(target, handle)
        except OSError as exc:
            # httpx reports network failures as its own errors, which
            # _post_to_s3 has already turned into TransportError: an OSError
            # here comes from opening or reading the file.
            raise IotaHubError(
                "missing_files",
                f"Cannot read the {target.slot} file {path}: {exc.strerror or exc}.",
                hint=(
                    "The file was moved, deleted or became unreadable during the "
                    "upload. Restore it and upload it again."
                ),
                details={
                    "missing": [target.slot],
                    "slot": target.slot,
                    "filename": target.filename,
                    "path": str(path),
                },
            ) from exc

    def _post_to_s3(self, target: PublicUploadTarget, content: Any) -> None:
        try:
            response = self.client.post(
                target.upload_url,
                data=dict(target.fields),
                files={"file": (target.filename, content)},
                headers={"User-Agent": self.user_agent},
            )
        except httpx.HTTPError as exc:
            raise TransportError(
                f"upload of {target.filename} to S3 failed: {exc}",
                hint="Check the connection, then upload the file again.",
                details={"slot": target.slot, "filename": target.filename},
                cause=exc,
            ) from exc

        if response.is_success:
            return
        raise IotaHubError(
            "upload_failed",
            f"S3 rejected the upload of {target.filename} "
            f"with HTTP {response.status_code}",
            hint="Re-initialize the upload and post the returned fields unchanged.",
            details={"slot": target.slot, "filename": target.filename},
            status=response.status_code,
        )


def normalize_base_url(base_url: str) -> str:
    """The API base as the client uses and stores it (conventions § 4).

    Trailing slashes go, and so does one trailing ``/public/v1``: the Hub's
    developer page shows the versioned address, and a pasted copy of it would
    otherwise be requested as ``/public/v1/public/v1/...``.
    """
    url = base_url.rstrip("/")
    if url.endswith(API_PREFIX):
        url = url[: -len(API_PREFIX)].rstrip("/")
    return url


def clean_api_key(
    api_key: str,
    *,
    field: str = "api_key",
    hint: str = "Copy the key again from the API keys page, as one line.",
) -> str:
    """The key without surrounding whitespace, refused if it cannot be a header.

    A key read from a file or a CI secret often ends in a newline. Sent as it
    is, the HTTP layer rejects the header and names the whole value in its
    error, so the key is checked here and never quoted.
    """
    key = api_key.strip()
    if all("!" <= character <= "~" for character in key):
        return key
    raise IotaHubError(
        "invalid_config",
        "The API key contains a space, a control character or a non-ASCII "
        "character, so it cannot be sent.",
        hint=hint,
        details={"field": field},
    )


def check_base_url(base_url: str) -> None:
    """Refuse a base URL the key would travel to in cleartext.

    The key is a header on every API call, so anything but ``https`` would
    hand it to the network. Plain ``http`` is allowed only for the local
    machine, where a development server runs (conventions § 4).
    """
    parts = urlsplit(base_url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return
    raise IotaHubError(
        "invalid_config",
        f"Refusing to send the API key to {base_url!r}: the base URL must be "
        "https (plain http is allowed only for localhost).",
        hint="Use the https:// address of the API.",
        details={"field": "base_url", "base_url": base_url},
    )


def sha256_base64(path: str | Path) -> str:
    """The file's SHA-256 as base64, which is what the API's ``sha256`` wants.

    The same value as ``openssl dgst -binary -sha256 <file> | base64``.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")


def _backoff(attempt: int) -> float:
    return min(BACKOFF_BASE * 2**attempt, BACKOFF_CAP)


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


def _clean_params(params: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop ``None`` values and empty lists; httpx encodes the rest."""
    if not params:
        return None
    cleaned = {
        key: value for key, value in params.items() if value is not None and value != []
    }
    return cleaned or None
