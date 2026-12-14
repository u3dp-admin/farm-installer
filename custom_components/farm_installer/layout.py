"""Check a downloaded Farm release and lay it out in custom_components.

No Home Assistant imports; blocking file work (run it in an executor).

Order: check release.json → unpack into a staging folder next to /config,
checking every file's sha256 → copy the installed farm_u3dp into
/config/farm_u3dp_backup/<its version>/ → swap folders by rename. Any refusal
before the swap leaves custom_components untouched; a failed swap puts the
old folder back. Only custom_components/farm_u3dp is ever written
(farm_local and everything else stay as they are).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile

from .const import BACKUP_DIR, STAGING_DIR, TARGET

PREFIX = f"{TARGET}/"  # archive paths are relative to /config/custom_components
INNER = PREFIX + "release.json"  # the release description inside the archive
MAX_FILES = 5000
MAX_TOTAL = 400 * 1024 * 1024  # unpacked bytes
_SHA = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")


class LayoutError(Exception):
    """A refusal; code: bad_release | sha_mismatch | install_failed."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class Manifest:
    version: str
    archive: str
    archive_sha256: str
    archive_size: int | None
    files: dict[str, str]  # path -> sha256
    min_ha: str | None
    raw: dict


def _check_path(path: object) -> str:
    if not isinstance(path, str) or not path.startswith(PREFIX) or path == PREFIX:
        raise LayoutError("bad_release", f"path outside {PREFIX}: {path!r}")
    parts = path.split("/")
    if "\\" in path or any(p in ("", ".", "..") for p in parts) or ":" in path:
        raise LayoutError("bad_release", f"unsafe path: {path!r}")
    return path


def parse_manifest(data: dict) -> Manifest:
    """Validate release.json (format 1 of the product's tools/build_release.py).

    {"format": 1, "version", "min_ha", "files": [{"path", "size", "sha256"}],
     "archive": {"name", "size", "sha256"}, ...}; paths like "farm_u3dp/…".
    """
    if data.get("format") != 1:
        raise LayoutError("bad_release", f"format {data.get('format')!r}")
    version = data.get("version")
    archive = data.get("archive")
    files = data.get("files")
    if not isinstance(version, str) or not version.strip():
        raise LayoutError("bad_release", "no version")
    if not isinstance(archive, dict):
        raise LayoutError("bad_release", "no archive")
    name = archive.get("name")
    if not isinstance(name, str) or "/" in name or "\\" in name or not name.endswith(".zip"):
        raise LayoutError("bad_release", "no archive name")
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise LayoutError("bad_release", "no file list")
    out: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict):
            raise LayoutError("bad_release", "bad file entry")
        path = _check_path(item.get("path"))
        sha = str(item.get("sha256") or "").lower()
        if not _SHA.match(sha):
            raise LayoutError("bad_release", f"no sha256: {path}")
        if path in out or path == INNER:
            raise LayoutError("bad_release", f"twice: {path}")
        out[path] = sha
    if PREFIX + "manifest.json" not in out:
        raise LayoutError("bad_release", "no manifest.json of farm_u3dp")
    asha = str(archive.get("sha256") or "").lower()
    if not _SHA.match(asha):
        raise LayoutError("bad_release", "no archive sha256")
    size = archive.get("size")
    min_ha = data.get("min_ha")
    return Manifest(
        version=version.strip(),
        archive=name,
        archive_sha256=asha,
        archive_size=size if isinstance(size, int) else None,
        files=out,
        min_ha=str(min_ha) if min_ha else None,
        raw=data,
    )


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def staging_root(config_dir: str) -> str:
    return os.path.join(config_dir, STAGING_DIR)


def clean_staging(config_dir: str) -> None:
    shutil.rmtree(staging_root(config_dir), ignore_errors=True)


def stage(config_dir: str, archive_path: str, manifest: Manifest) -> str:
    """Unpack the archive into staging, checking each file. Returns the new folder."""
    if file_sha256(archive_path) != manifest.archive_sha256:
        raise LayoutError("sha_mismatch", manifest.archive)
    new_root = os.path.join(staging_root(config_dir), "new")
    shutil.rmtree(new_root, ignore_errors=True)
    os.makedirs(new_root)
    try:
        zf = zipfile.ZipFile(archive_path)
    except (zipfile.BadZipFile, OSError) as err:
        raise LayoutError("bad_release", f"archive: {err}") from err
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        names = [i.filename for i in infos]
        if len(set(names)) != len(names):
            raise LayoutError("bad_release", "duplicate names in archive")
        extra = set(names) - set(manifest.files) - {INNER}
        missing = (set(manifest.files) | {INNER}) - set(names)
        if extra or missing:
            raise LayoutError(
                "sha_mismatch",
                f"not in release.json: {sorted(extra)[:3]}; missing: {sorted(missing)[:3]}",
            )
        total = 0
        for info in infos:
            _check_path(info.filename)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise LayoutError("bad_release", f"link: {info.filename}")
            total += info.file_size
            if total > MAX_TOTAL:
                raise LayoutError("bad_release", "archive too large")
            dest = os.path.join(new_root, *info.filename.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            h = hashlib.sha256()
            size = 0
            with zf.open(info) as src, open(dest, "wb") as out:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > info.file_size:
                        raise LayoutError("bad_release", f"size: {info.filename}")
                    h.update(chunk)
                    out.write(chunk)
            if info.filename == INNER:
                with open(dest, encoding="utf-8") as fh:
                    try:
                        inner = json.load(fh)
                    except ValueError as err:
                        raise LayoutError("bad_release", "inner release.json") from err
                if inner != {k: v for k, v in manifest.raw.items() if k != "archive"}:
                    raise LayoutError("sha_mismatch", INNER)
            elif h.hexdigest() != manifest.files[info.filename]:
                raise LayoutError("sha_mismatch", info.filename)
    staged = os.path.join(new_root, TARGET)
    try:
        with open(os.path.join(staged, "manifest.json"), encoding="utf-8") as fh:
            domain = json.load(fh).get("domain")
    except (OSError, ValueError) as err:
        raise LayoutError("bad_release", f"manifest.json: {err}") from err
    if domain != TARGET:
        raise LayoutError("bad_release", f"manifest.json domain {domain!r}")
    return staged


def installed_version(config_dir: str) -> str | None:
    """Installed release (farm_u3dp/release.json, else manifest.json), None if not installed."""
    folder = os.path.join(config_dir, "custom_components", TARGET)
    try:
        with open(os.path.join(folder, "release.json"), encoding="utf-8") as fh:
            if version := json.load(fh).get("version"):
                return str(version)
    except (OSError, ValueError, AttributeError):
        pass
    path = os.path.join(folder, "manifest.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "unknown")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "unknown"


def install(config_dir: str, staged: str) -> str | None:
    """Back up the installed farm_u3dp and put the staged one in its place.

    Returns the backup folder (None on a first install).
    """
    target = os.path.join(config_dir, "custom_components", TARGET)
    backup = None
    old = installed_version(config_dir)
    if old is not None:
        base = os.path.join(config_dir, BACKUP_DIR, _SAFE_NAME.sub("_", old) or "unknown")
        if os.path.exists(base):
            base += time.strftime("-%Y%m%d-%H%M%S")
        backup = os.path.join(base, TARGET)
        try:
            shutil.copytree(target, backup, ignore=shutil.ignore_patterns("__pycache__"))
        except OSError as err:
            raise LayoutError("install_failed", f"backup: {err}") from err
    os.makedirs(os.path.dirname(target), exist_ok=True)
    parked = os.path.join(staging_root(config_dir), "old")
    shutil.rmtree(parked, ignore_errors=True)
    if os.path.exists(target):
        try:
            os.replace(target, parked)
        except OSError as err:
            raise LayoutError("install_failed", f"move old: {err}") from err
    try:
        os.replace(staged, target)
    except OSError as err:
        if os.path.exists(parked) and not os.path.exists(target):
            os.replace(parked, target)
        raise LayoutError("install_failed", f"move new: {err}") from err
    shutil.rmtree(parked, ignore_errors=True)
    return backup
