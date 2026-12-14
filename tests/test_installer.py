"""Tests of the installer core against a stub GitHub / https folder.

Run: python tests/test_installer.py   (needs only aiohttp; no Home Assistant)
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import traceback
import zipfile

from aiohttp import web
import aiohttp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(ROOT, "custom_components", "farm_installer")

# Load the package without its __init__ (that one imports Home Assistant)
_spec = importlib.machinery.ModuleSpec("fi", None, is_package=True)
_pkg = importlib.util.module_from_spec(_spec)
_pkg.__path__ = [PKG_DIR]
sys.modules["fi"] = _pkg
from fi import core, layout, source  # noqa: E402
from fi.layout import LayoutError  # noqa: E402
from fi.source import SourceError  # noqa: E402

KEY = "github_pat_" + "A1b2C3d4E5" * 8 + "_xyz"  # format only, not a real key
REPO = "u3dp-admin/farm-releases"


# ---------------------------------------------------------------- release
def make_release(version: str, files: dict[str, bytes] | None = None, *, tamper: str | None = None,
                 extra: dict[str, bytes] | None = None, raw_names: list[str] | None = None,
                 inner_patch: dict | None = None):
    """A release in format 1 of the product's tools/build_release.py (paths from custom_components/)."""
    files = files or {
        "farm_u3dp/manifest.json": json.dumps({"domain": "farm_u3dp", "name": "FARM", "version": "1.0.0"}).encode(),
        "farm_u3dp/__init__.py": f"VERSION = '{version}'\n".encode(),
        "farm_u3dp/_bundle/part_a/__init__.py": b"# bundled part\n",
        "farm_u3dp/frontend/card.js": b"export default 1;\n" * 100,
    }
    rel = {
        "format": 1, "product": "farm", "version": version,
        "channel": "early" if "b" in version else "stable", "tag": "v" + version,
        "farm_api": 1, "min_ha": "2026.11.0",
        "files": [{"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for p, b in sorted(files.items())],
    }
    inner = json.dumps({**rel, **(inner_patch or {})}).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p, b in {**files, "farm_u3dp/release.json": inner}.items():
            if p == tamper:
                b = b + b"# injected\n"
            zf.writestr(p, b)
        for p, b in (extra or {}).items():
            zf.writestr(p, b)
        for p in raw_names or []:
            zf.writestr(p, b"x")
    archive = buf.getvalue()
    rel["archive"] = {"name": f"farm-{version}.zip", "size": len(archive), "sha256": hashlib.sha256(archive).hexdigest()}
    return rel, archive


def resign(rel, archive):
    """Make the archive sum match again, so that only the per-file check can catch a change."""
    rel["archive"]["sha256"] = hashlib.sha256(archive).hexdigest()
    return rel, archive


class Stub:
    """GitHub API + signed storage + an https-like folder, with switchable failures."""

    def __init__(self):
        self.releases: list[tuple[str, bool, dict, bytes]] = []
        self.mode = "ok"  # ok | 401 | 403 | 403rate | 404 | 500 | drop | cut
        self.storage_hits = 0
        self.auth_on_storage = False

    def add(self, version, prerelease=False, rel=None, archive=None):
        if rel is None:
            rel, archive = make_release(version)
        self.releases.append((version, prerelease, rel, archive))

    def app(self):
        app = web.Application()
        app.router.add_get("/repos/{o}/{r}/releases", self.list_)
        app.router.add_get("/repos/{o}/{r}/releases/assets/{id}", self.asset)
        app.router.add_get("/storage/{id}", self.storage)
        app.router.add_get("/mirror/releases.json", self.mirror_list)
        app.router.add_get("/mirror/{ver}/{name}", self.mirror_file)
        return app

    async def _fail(self, request):
        if self.mode == "401":
            return web.json_response({"message": "Bad credentials"}, status=401)
        if self.mode == "403":
            return web.json_response({"message": "Resource not accessible"}, status=403,
                                     headers={"X-RateLimit-Remaining": "4999"})
        if self.mode == "403rate":
            return web.json_response({"message": "rate limit"}, status=403,
                                     headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1"})
        if self.mode == "404":
            return web.json_response({"message": "Not Found"}, status=404)
        if self.mode == "500":
            return web.Response(status=502)
        if self.mode == "drop":
            request.transport.close()
            raise ConnectionResetError
        return None

    async def list_(self, request):
        if (r := await self._fail(request)) is not None:
            return r
        if request.headers.get("Authorization") != f"Bearer {KEY}":
            return web.json_response({"message": "Not Found"}, status=404)
        out = []
        for i, (ver, pre, rel, archive) in enumerate(self.releases):
            out.append({
                "tag_name": f"v{ver}", "prerelease": pre, "draft": False,
                "published_at": f"2026-12-{10 + i:02d}T00:00:00Z",
                "assets": [{"name": "release.json", "id": i * 10 + 1},
                           {"name": rel["archive"]["name"], "id": i * 10 + 2}],
            })
        return web.json_response(out[::-1])

    async def asset(self, request):
        if request.headers.get("Authorization") != f"Bearer {KEY}":
            return web.json_response({"message": "Not Found"}, status=404)
        return web.Response(status=302, headers={"Location": f"/storage/{request.match_info['id']}"})

    async def storage(self, request):
        self.storage_hits += 1
        if "Authorization" in request.headers:
            self.auth_on_storage = True
            return web.Response(status=400, text="Only one auth mechanism allowed")
        idx, kind = divmod(int(request.match_info["id"]), 10)
        ver, pre, rel, archive = self.releases[idx]
        if kind == 1:
            return web.json_response(rel)
        if self.mode == "cut":
            resp = web.StreamResponse(headers={"Content-Length": str(len(archive))})
            await resp.prepare(request)
            await resp.write(archive[: len(archive) // 2])
            request.transport.close()
            return resp
        return web.Response(body=archive)

    async def mirror_list(self, request):
        return web.json_response({"releases": [
            {"version": v, "prerelease": p, "release_json": f"{v}/release.json", "archive": f"{v}/{rel['archive']['name']}"}
            for v, p, rel, _ in reversed(self.releases)]})

    async def mirror_file(self, request):
        for v, p, rel, archive in self.releases:
            if v == request.match_info["ver"]:
                return web.json_response(rel) if request.match_info["name"] == "release.json" else web.Response(body=archive)
        return web.Response(status=404)


async def with_stub(fn):
    stub = Stub()
    runner = web.AppRunner(stub.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    api = f"http://127.0.0.1:{port}"
    cfg = tempfile.mkdtemp(prefix="fi-")
    try:
        async with aiohttp.ClientSession() as session:
            await fn(stub, session, api, cfg)
    finally:
        await runner.cleanup()
        shutil.rmtree(cfg, ignore_errors=True)


def tree(path):
    out = {}
    for d, _, fs in os.walk(path):
        for f in fs:
            p = os.path.join(d, f)
            out[os.path.relpath(p, path).replace(os.sep, "/")] = open(p, "rb").read()
    return out


def seed_old(cfg):
    old = os.path.join(cfg, "custom_components", "farm_u3dp")
    os.makedirs(old)
    open(os.path.join(old, "manifest.json"), "wb").write(json.dumps({"domain": "farm_u3dp", "version": "0.9.0"}).encode())
    open(os.path.join(old, "old_only.py"), "wb").write(b"old\n")
    local = os.path.join(cfg, "custom_components", "farm_local")
    os.makedirs(local)
    open(os.path.join(local, "mine.py"), "wb").write(b"theirs\n")
    return tree(os.path.join(cfg, "custom_components"))


async def expect(code, coro):
    try:
        await coro
    except (SourceError, LayoutError) as err:
        assert err.code == code, f"expected {code}, got {err.code} ({err.detail})"
        return err
    raise AssertionError(f"expected {code}, got success")


def no_leftovers(cfg, before):
    assert tree(os.path.join(cfg, "custom_components")) == before, "custom_components changed"
    assert not os.path.exists(os.path.join(cfg, ".farm_installer_tmp")), "staging left behind"
    assert not os.path.exists(os.path.join(cfg, "farm_u3dp_backup")), "backup made for a refused install"


# ---------------------------------------------------------------- tests
async def t_install_and_upgrade(stub, s, api, cfg):
    stub.add("1.0.0")
    before = seed_old(cfg)
    src, rel = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    res = await core.download_and_install(src, rel, cfg, "2026.12.2")
    assert res["version"] == "1.0.0" and res["from"] == REPO
    assert not stub.auth_on_storage and stub.storage_hits == 2, "key must not go to the storage host"
    new = tree(os.path.join(cfg, "custom_components", "farm_u3dp"))
    assert "old_only.py" not in new and "_bundle/part_a/__init__.py" in new
    assert json.loads(new["manifest.json"])["version"] == "1.0.0"
    bk = tree(os.path.join(cfg, "farm_u3dp_backup", "0.9.0", "farm_u3dp"))
    assert bk["old_only.py"] == b"old\n", "backup of the old version"
    assert tree(os.path.join(cfg, "custom_components", "farm_local")) == {"mine.py": b"theirs\n"}
    assert before["farm_local/mine.py"] == b"theirs\n"
    assert not os.path.exists(os.path.join(cfg, ".farm_installer_tmp"))


async def t_first_install(stub, s, api, cfg):
    stub.add("1.0.0")
    src, rel = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    res = await core.download_and_install(src, rel, cfg)
    assert res["backup"] is None
    assert os.path.isfile(os.path.join(cfg, "custom_components", "farm_u3dp", "__init__.py"))


async def t_channels(stub, s, api, cfg):
    stub.add("1.0.0")
    stub.add("1.1.0b1", prerelease=True)
    _, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    assert r.version == "1.0.0"
    _, r = await core.find(s, REPO, "", KEY, "early", api_base=api)
    assert r.version == "1.1.0b1"
    stub.releases = [stub.releases[1]]
    await expect("no_release", core.find(s, REPO, "", KEY, "stable", api_base=api))


async def t_http_refusals(stub, s, api, cfg):
    stub.add("1.0.0")
    for mode, code in (("401", "key_rejected"), ("403", "no_access"), ("403rate", "rate_limit"),
                       ("404", "no_access"), ("500", "no_connection"), ("drop", "no_connection")):
        stub.mode = mode
        await expect(code, core.find(s, REPO, "", KEY, "stable", api_base=api))
    stub.mode = "ok"
    err = await expect("no_access", core.find(s, REPO, "", "", "stable", api_base=api))
    assert "no key" in err.detail
    await expect("key_format", core.find(s, REPO, "", "github_pat_short", "stable", api_base=api))
    await expect("key_format", core.find(s, REPO, "", "пароль", "stable", api_base=api))
    await expect("bad_address", core.find(s, "not a repo!", "", KEY, "stable", api_base=api))
    await expect("bad_address", core.find(s, f"{api}/mirror", "", KEY, "stable", api_base=api))  # http + key
    await expect("no_connection", core.find(s, REPO, "", KEY, "stable", api_base="http://127.0.0.1:9"))
    # a key with spaces / line break from a copy is cleaned
    src, _ = await core.find(s, REPO, "", f" {KEY[:20]}\n{KEY[20:]} ", "stable", api_base=api)
    assert src.key == KEY


async def t_fallback(stub, s, api, cfg):
    stub.add("1.0.0")
    stub.mode = "500"
    src, rel = await core.find(s, REPO, f"{api}/mirror", "", "stable", api_base=api)
    assert src.base and rel.version == "1.0.0"
    res = await core.download_and_install(src, rel, cfg)
    assert res["from"] == f"{api}/mirror"
    # both fail → the main address's refusal is shown
    await expect("no_connection", core.find(s, REPO, "http://127.0.0.1:9/x", "", "stable", api_base=api))
    src = source.Source(s, "https://github.com/u3dp-admin/farm-releases.git", KEY)
    assert src.repo == REPO


async def _refused_install(stub, s, api, cfg, rel, archive, code):
    stub.add(rel["version"], rel=rel, archive=archive)
    before = seed_old(cfg)
    src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    await expect(code, core.download_and_install(src, r, cfg))
    no_leftovers(cfg, before)


async def t_tampered_file(stub, s, api, cfg):
    rel, archive = resign(*make_release("1.0.0", tamper="farm_u3dp/__init__.py"))
    await _refused_install(stub, s, api, cfg, rel, archive, "sha_mismatch")


async def t_tampered_archive(stub, s, api, cfg):
    rel, archive = make_release("1.0.0")
    archive = archive[:-1] + bytes([archive[-1] ^ 1])
    await _refused_install(stub, s, api, cfg, rel, archive, "sha_mismatch")


async def t_extra_file(stub, s, api, cfg):
    rel, archive = resign(*make_release("1.0.0", extra={"farm_u3dp/evil.py": b"x"}))
    await _refused_install(stub, s, api, cfg, rel, archive, "sha_mismatch")


async def t_outside_paths(stub, s, api, cfg):
    for bad in ("farm_local/x.py", "farm_u3dp/../x.py", "custom_components/farm_u3dp/x.py",
                "/etc/passwd", "farm_u3dp\\..\\x.py", "../secrets.yaml", "farm_u3dp/release.json"):
        rel, archive = make_release("1.0.0")
        rel["files"].append({"path": bad, "sha256": "0" * 64})
        before = seed_old(cfg) if not os.path.exists(os.path.join(cfg, "custom_components")) else tree(os.path.join(cfg, "custom_components"))
        stub.releases = []
        stub.add("1.0.0", rel=rel, archive=archive)
        src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
        await expect("bad_release", core.download_and_install(src, r, cfg))
        no_leftovers(cfg, before)
    # a zip entry escaping the folder (not listed) is refused too
    rel, archive = resign(*make_release("1.0.0", raw_names=["farm_u3dp/../../escaped_fi.txt"]))
    stub.releases = []
    await _refused_install_existing(stub, s, api, cfg, rel, archive)


async def _refused_install_existing(stub, s, api, cfg, rel, archive):
    before = tree(os.path.join(cfg, "custom_components"))
    stub.add("1.0.0", rel=rel, archive=archive)
    src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    await expect("sha_mismatch", core.download_and_install(src, r, cfg))
    no_leftovers(cfg, before)
    assert not os.path.exists(os.path.join(cfg, "escaped_fi.txt"))


async def t_inner_release_json(stub, s, api, cfg):
    rel, archive = make_release("1.0.0", inner_patch={"min_ha": "2020.1.0"})
    await _refused_install(stub, s, api, cfg, rel, archive, "sha_mismatch")


async def t_installed_release_json(stub, s, api, cfg):
    stub.add("2026.12.0b1", prerelease=True)
    src, r = await core.find(s, REPO, "", KEY, "early", api_base=api)
    await core.download_and_install(src, r, cfg)
    stub.add("2026.12.0b2", prerelease=True)
    src, r = await core.find(s, REPO, "", KEY, "early", api_base=api)
    assert r.version == "2026.12.0b2"
    await core.download_and_install(src, r, cfg)
    # backup named by the installed release (its manifest.json says 1.0.0)
    assert os.path.isdir(os.path.join(cfg, "farm_u3dp_backup", "2026.12.0b1", "farm_u3dp"))
    assert layout.installed_version(cfg) == "2026.12.0b2"


async def t_cut_download(stub, s, api, cfg):
    stub.add("1.0.0")
    before = seed_old(cfg)
    stub.mode = "ok"
    src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    stub.mode = "cut"
    try:
        await core.download_and_install(src, r, cfg)
    except (SourceError, LayoutError) as err:
        assert err.code in ("no_connection", "sha_mismatch", "bad_release"), err
    else:
        raise AssertionError("cut download installed")
    no_leftovers(cfg, before)


async def t_wrong_tag_and_ha(stub, s, api, cfg):
    rel, archive = make_release("1.0.0")
    stub.add("1.0.1", rel=rel, archive=archive)  # tag says 1.0.1, release.json 1.0.0
    before = seed_old(cfg)
    src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    await expect("bad_release", core.download_and_install(src, r, cfg))
    no_leftovers(cfg, before)
    stub.releases = []
    stub.add("1.0.0")
    src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    await expect("ha_too_old", core.download_and_install(src, r, cfg, "2026.10.3"))
    no_leftovers(cfg, before)


async def t_swap_fails(stub, s, api, cfg):
    stub.add("1.0.0")
    before = seed_old(cfg)
    src, r = await core.find(s, REPO, "", KEY, "stable", api_base=api)
    real = os.replace
    calls = []

    def flaky(a, b):
        calls.append((a, b))
        if len(calls) == 2:  # moving the new folder in
            raise OSError("disk full")
        return real(a, b)

    layout.os.replace = flaky
    try:
        await expect("install_failed", core.download_and_install(src, r, cfg))
    finally:
        layout.os.replace = real
    assert tree(os.path.join(cfg, "custom_components")) == before, "old farm_u3dp restored"
    assert not os.path.exists(os.path.join(cfg, ".farm_installer_tmp"))


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("t_")]


def main():
    logging.getLogger("aiohttp").setLevel(logging.CRITICAL)  # the stub drops connections on purpose
    failed = 0
    for t in TESTS:
        try:
            asyncio.run(with_stub(t))
            print(f"ok   {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(TESTS) - failed}/{len(TESTS)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
