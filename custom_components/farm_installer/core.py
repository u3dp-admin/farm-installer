"""Find, download, check and lay out a Farm release. No Home Assistant imports."""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

import aiohttp

from .layout import LayoutError, clean_staging, install, parse_manifest, stage, staging_root
from .source import GITHUB_API, Release, Source, SourceError, pick_release

MAX_ARCHIVE = 300 * 1024 * 1024


def _ver(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", text)[:3])


async def find(
    session: aiohttp.ClientSession,
    source: str,
    fallback: str,
    key: str,
    channel: str,
    *,
    api_base: str = GITHUB_API,
) -> tuple[Source, Release]:
    """Newest release of the channel from the main address, else the fallback.

    Raises the main address's refusal if the fallback fails too (or is empty).
    """
    addresses = [a for a in (source, fallback) if a and a.strip()]
    first: SourceError | None = None
    for address in addresses:
        try:
            src = Source(session, address, key, api_base=api_base)
            return src, pick_release(await src.releases(), channel)
        except SourceError as err:
            first = first or err
    raise first or SourceError("bad_address", "empty")


async def download_and_install(
    src: Source,
    release: Release,
    config_dir: str,
    ha_version: str | None = None,
) -> dict[str, Any]:
    """Download release.json + archive, check every sha256, swap folders.

    Nothing in custom_components changes unless every check passed.
    """
    loop = asyncio.get_running_loop()
    try:
        manifest = parse_manifest(await src.release_json(release))
        if manifest.version != release.version:
            raise LayoutError("bad_release", f"tag {release.version} != {manifest.version}")
        if ha_version and manifest.min_ha and _ver(ha_version) < _ver(manifest.min_ha):
            raise LayoutError("ha_too_old", manifest.min_ha)
        await loop.run_in_executor(None, clean_staging, config_dir)
        await loop.run_in_executor(None, lambda: os.makedirs(staging_root(config_dir)))
        archive = os.path.join(staging_root(config_dir), "release.zip")
        await src.download(release, manifest.archive, archive, MAX_ARCHIVE)
        staged = await loop.run_in_executor(None, stage, config_dir, archive, manifest)
        backup = await loop.run_in_executor(None, install, config_dir, staged)
    finally:
        await loop.run_in_executor(None, clean_staging, config_dir)
    return {"version": manifest.version, "backup": backup, "from": src.address}


__all__ = ["find", "download_and_install", "SourceError", "LayoutError"]
