"""Where Farm releases come from: a GitHub repository or a plain https folder.

No Home Assistant imports: the tests run it against a local stub server.

GitHub: the releases of the repository; a release has two assets,
``release.json`` and the archive it names. ``prerelease`` = channel «ранний».

Https folder (a mirror, e.g. our own server later): ``<address>/releases.json`` =
``{"releases": [{"version": "1.2.0", "prerelease": false,
"release_json": "1.2.0/release.json", "archive": "1.2.0/farm-1.2.0.zip"}]}``,
paths relative to the address. The key, if any, goes as ``Authorization: Bearer``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

GITHUB_API = "https://api.github.com"
USER_AGENT = "farm-installer"
RELEASE_JSON = "release.json"
MAX_RELEASE_JSON = 5 * 1024 * 1024

_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=15, sock_connect=15, sock_read=60)
_GITHUB_REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_GITHUB_URL = re.compile(
    r"^https://github\.com/([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)
# Fine-grained token (github_pat_…) or a classic one (ghp_…)
_KEY = re.compile(r"^(github_pat_[A-Za-z0-9_]{40,}|gh[pousr]_[A-Za-z0-9]{30,})$")


class SourceError(Exception):
    """A refusal with a code the wizard shows in plain words.

    Codes: bad_address, key_format, key_rejected, no_access, rate_limit,
    no_connection, no_release, bad_release.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class Release:
    """One release of a source."""

    version: str
    prerelease: bool
    published: str = ""
    assets: dict[str, Any] = field(default_factory=dict)  # name -> id (GitHub) or url


def clean_key(key: str | None) -> str:
    """Return the key without spaces and line breaks a copy may bring."""
    return re.sub(r"\s+", "", key or "")


def check_key_format(key: str) -> None:
    """Refuse a key that can not be a GitHub token (before any request)."""
    if key and not _KEY.match(key):
        raise SourceError("key_format")


class Source:
    """One release address."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        address: str,
        key: str = "",
        *,
        api_base: str = GITHUB_API,
    ) -> None:
        self.session = session
        self.address = address.strip()
        self.key = clean_key(key)
        self.api_base = api_base.rstrip("/")
        self.repo: str | None = None
        self.base: str | None = None
        if m := _GITHUB_URL.match(self.address):
            self.repo = m.group(1)
        elif self.address.startswith("github:"):
            self.repo = self.address[7:]
        elif "://" not in self.address:
            self.repo = self.address
        if self.repo is not None:
            if not _GITHUB_REPO.match(self.repo):
                raise SourceError("bad_address", self.address)
            check_key_format(self.key)
            return
        url = urlparse(self.address)
        if url.scheme not in ("https", "http") or not url.netloc:
            raise SourceError("bad_address", self.address)
        if url.scheme == "http" and self.key:
            # A key never travels unencrypted
            raise SourceError("bad_address", "http with a key")
        self.base = self.address.rstrip("/") + "/"

    # ---- HTTP -------------------------------------------------------------
    def _headers(self, accept: str) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT, "Accept": accept}
        if self.repo is not None:
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return headers

    @staticmethod
    def _refusal(resp: aiohttp.ClientResponse, has_key: bool) -> SourceError:
        status = resp.status
        if status == 401:
            return SourceError("key_rejected", "401")
        if status in (403, 429):
            if resp.headers.get("X-RateLimit-Remaining") == "0" or status == 429:
                return SourceError("rate_limit", resp.headers.get("X-RateLimit-Reset", ""))
            return SourceError("no_access", str(status))
        if status == 404:
            # GitHub answers «not found» for a private repository without access
            return SourceError("no_access", "404" if has_key else "404 no key")
        return SourceError("no_connection", f"HTTP {status}")

    async def _get(self, url: str, accept: str, limit: int, *, auth: bool = True) -> bytes:
        headers = self._headers(accept)
        if not auth:
            headers.pop("Authorization", None)
        try:
            async with self.session.get(
                url, headers=headers, timeout=_TIMEOUT, allow_redirects=False
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308) and (loc := resp.headers.get("Location")):
                    # GitHub sends assets to a signed storage address: no key there
                    return await self._get(urljoin(url, loc), accept, limit, auth=False)
                if resp.status != 200:
                    raise self._refusal(resp, bool(self.key))
                return await _read_limited(resp, limit)
        except SourceError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise SourceError("no_connection", type(err).__name__) from err

    async def _download(self, url: str, accept: str, path: str, limit: int, *, auth: bool = True) -> None:
        headers = self._headers(accept)
        if not auth:
            headers.pop("Authorization", None)
        try:
            async with self.session.get(
                url, headers=headers, timeout=_TIMEOUT, allow_redirects=False
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308) and (loc := resp.headers.get("Location")):
                    await self._download(urljoin(url, loc), accept, path, limit, auth=False)
                    return
                if resp.status != 200:
                    raise self._refusal(resp, bool(self.key))
                size = 0
                loop = asyncio.get_running_loop()
                fh = await loop.run_in_executor(None, open, path, "wb")
                try:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise SourceError("bad_release", "archive too large")
                        await loop.run_in_executor(None, fh.write, chunk)
                finally:
                    await loop.run_in_executor(None, fh.close)
        except SourceError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise SourceError("no_connection", type(err).__name__) from err

    # ---- releases ---------------------------------------------------------
    async def releases(self) -> list[Release]:
        """Return the releases, newest first (also checks the key and access)."""
        if self.repo is not None:
            raw = await self._get(
                f"{self.api_base}/repos/{self.repo}/releases?per_page=50",
                "application/vnd.github+json",
                MAX_RELEASE_JSON,
            )
            items = _json(raw, "releases")
            if not isinstance(items, list):
                raise SourceError("bad_release", "releases is not a list")
            out = []
            for item in items:
                if not isinstance(item, dict) or item.get("draft"):
                    continue
                assets = {
                    a.get("name"): a.get("id")
                    for a in item.get("assets") or []
                    if isinstance(a, dict) and a.get("name") and a.get("id") is not None
                }
                tag = str(item.get("tag_name") or "")
                out.append(
                    Release(
                        version=tag[1:] if tag[:1] in ("v", "V") else tag,
                        prerelease=bool(item.get("prerelease")),
                        published=str(item.get("published_at") or ""),
                        assets=assets,
                    )
                )
            out.sort(key=lambda r: r.published, reverse=True)
            return out
        raw = await self._get(self.base + "releases.json", "application/json", MAX_RELEASE_JSON)
        data = _json(raw, "releases.json")
        items = data.get("releases") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise SourceError("bad_release", "releases.json without releases")
        out = []
        for item in items:
            if not isinstance(item, dict) or not item.get("version"):
                continue
            rj, ar = item.get("release_json"), item.get("archive")
            if not isinstance(rj, str) or not isinstance(ar, str):
                continue
            out.append(
                Release(
                    version=str(item["version"]),
                    prerelease=bool(item.get("prerelease")),
                    published=str(item.get("published") or ""),
                    assets={RELEASE_JSON: urljoin(self.base, rj), ar.rsplit("/", 1)[-1]: urljoin(self.base, ar)},
                )
            )
        return out  # the file lists newest first

    def _asset_url(self, release: Release, name: str) -> str:
        ref = release.assets.get(name)
        if ref is None:
            raise SourceError("bad_release", f"{release.version}: no {name}")
        if self.repo is not None:
            return f"{self.api_base}/repos/{self.repo}/releases/assets/{ref}"
        return str(ref)

    async def release_json(self, release: Release) -> dict[str, Any]:
        raw = await self._get(
            self._asset_url(release, RELEASE_JSON), "application/octet-stream", MAX_RELEASE_JSON
        )
        data = _json(raw, RELEASE_JSON)
        if not isinstance(data, dict):
            raise SourceError("bad_release", "release.json is not an object")
        return data

    async def download(self, release: Release, name: str, path: str, limit: int) -> None:
        await self._download(self._asset_url(release, name), "application/octet-stream", path, limit)


def pick_release(releases: list[Release], channel: str) -> Release:
    """Newest release of the channel: «стабильный» skips prereleases."""
    for release in releases:
        if channel == "early" or not release.prerelease:
            return release
    raise SourceError("no_release", channel)


async def _read_limited(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        buf += chunk
        if len(buf) > limit:
            raise SourceError("bad_release", "answer too large")
    return bytes(buf)


def _json(raw: bytes, what: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise SourceError("bad_release", f"{what}: not JSON") from err
