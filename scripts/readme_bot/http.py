"""Tiny stdlib-only HTTP helpers with retries."""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

USER_AGENT = "itsyourap-readme-bot"
GITHUB_API = "https://api.github.com"


# Once the first rate limit is hit, the process may keep waiting and retrying for
# this long in total. Keep it well below the job's timeout-minutes.
RATE_LIMIT_BUDGET = 150
_rate_limit_deadline: float | None = None


class TransientError(RuntimeError):
    """The service was unreachable, broken or rate-limiting us, even after retries.

    Nothing is wrong on our side, so optional data can be skipped for this run.
    """


class HTTPError(RuntimeError):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} for {url}: {body[:300]}")
        self.status = status
        self.body = body


class TransientHTTPError(HTTPError, TransientError):
    pass


def warn(message: str) -> None:
    """Show a warning on the Actions run page without failing the step."""
    print(f"::warning::{' '.join(message.split()).replace('%', '%25')}")


def _rate_limit_wait(status: int, headers: Any, body: str, attempt: int) -> float | None:
    """Seconds the server wants us to wait, or None if this isn't a rate limit.

    GitHub reports its secondary (burst) limit as a 403, just like a permission
    error, so the headers and message have to tell the two apart.
    """
    retry_after = headers.get("Retry-After") or ""
    exhausted = headers.get("X-RateLimit-Remaining") == "0"
    if status != 429 and not (status == 403 and (retry_after or exhausted or "rate limit" in body.lower())):
        return None
    if retry_after.isdigit():
        return int(retry_after) + 1
    reset = headers.get("X-RateLimit-Reset") or ""
    if exhausted and reset.isdigit():
        return max(int(reset) - time.time(), 0) + 1
    return 60 * 2**attempt  # GitHub's guidance when it gives no hint: a minute, then longer


def _fits_budget(wait: float) -> bool:
    global _rate_limit_deadline
    if _rate_limit_deadline is None:
        _rate_limit_deadline = time.monotonic() + RATE_LIMIT_BUDGET
    return time.monotonic() + wait <= _rate_limit_deadline


def request_text(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: int = 30,
) -> tuple[int, str]:
    """Perform a request, retrying on rate limits, 5xx and network errors."""
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    short_url = url.split("?")[0]

    for attempt in range(retries):
        last_try = attempt == retries - 1
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            wait = _rate_limit_wait(exc.code, exc.headers, body, attempt)
            if wait is not None:
                if last_try or not _fits_budget(wait):
                    raise TransientHTTPError(exc.code, short_url, body) from None
                print(f"  rate limited by {short_url}; retrying in {wait:.0f}s")
            elif exc.code in (500, 502, 503, 504):
                if last_try:
                    raise TransientHTTPError(exc.code, short_url, body) from None
                wait = 2**attempt
            else:
                raise HTTPError(exc.code, short_url, body) from None
        except (OSError, http.client.HTTPException) as exc:  # DNS, timeouts, resets, truncated bodies
            if last_try:
                raise TransientError(f"Request to {short_url} failed: {exc}") from exc
            wait = 2**attempt
        time.sleep(wait)
    raise AssertionError("unreachable")


def request_json(
    url: str,
    *,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """Like request_text, but sends and decodes JSON."""
    data = json.dumps(payload).encode() if payload is not None else None
    hdrs = {"Accept": "application/json"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    status, raw = request_text(url, method=method, data=data, headers=hdrs)
    return status, (json.loads(raw) if raw else None)


def github_token() -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("GH_TOKEN (or GITHUB_TOKEN) must be set")
    return token


def _gh_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {github_token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def gh_rest(path: str) -> Any:
    _, body = request_json(f"{GITHUB_API}/{path.lstrip('/')}", headers=_gh_headers())
    return body


def gh_graphql(query: str, *, allow_partial: bool = False, **variables: Any) -> dict:
    _, body = request_json(
        f"{GITHUB_API}/graphql",
        method="POST",
        payload={"query": query, "variables": variables},
        headers=_gh_headers(),
    )
    if body.get("errors") and not (allow_partial and body.get("data")):
        raise RuntimeError(f"GraphQL errors: {body['errors']}")
    return body["data"]
