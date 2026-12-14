"""Scan before publishing the installer: no Farm code, no farm data, no secrets.

    python tools/scan.py            files to be published (tracked + new)
    python tools/scan.py --history  also every file version in the git history

Exit 1 on any finding (the pre-push hook refuses the push). Fails closed: a
missing deny list or product folder is a finding too.

- private addresses (192.168.*, 10.*, 172.16–31.*), tokens and keys, e-mails
  (except GitHub noreply);
- words of the private deny list (people, nomenclature, farm names) — the list
  lives OUTSIDE this repository: $FARM_SCAN_DENY or
  C:/AI_PROJECT/Home Assistant/docs/farm-installer-scan-deny.txt;
- Farm files: same content as a file of the product repository, a Farm file
  name (except generic Home Assistant names), or 3+ long lines copied from it
  ($FARM_PRODUCT or C:/AI_PROJECT/Farm-product). Product files that start with
  "Copy of farm_installer/" are copies OF the installer (the updater reuses its
  code) and are not counted;
- files over 200 KB, JavaScript, archives.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys

ROOT = os.environ.get("FARM_SCAN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DENY = os.environ.get("FARM_SCAN_DENY", "C:/AI_PROJECT/Home Assistant/docs/farm-installer-scan-deny.txt")
PRODUCT = os.environ.get("FARM_PRODUCT", "C:/AI_PROJECT/Farm-product")
MAX_SIZE = 200 * 1024
GENERIC = {
    "__init__.py", "manifest.json", "config_flow.py", "const.py", "strings.json", "en.json", "ru.json",
    "repairs.py", "README.md", ".gitignore", ".gitattributes", "hacs.json", "services.yaml",
    "diagnostics.py", "update.py", "LICENSE",
}
PATTERNS = [
    ("частный адрес", re.compile(r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("ключ GitHub", re.compile(r"\b(?:github_pat_[A-Za-z0-9_]{30,}|gh[pousr]_[A-Za-z0-9]{30,})")),
    ("токен JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}")),
    ("закрытый ключ", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("ключ AWS", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("e-mail", re.compile(r"[A-Za-z0-9._%+-]+@(?!users\.noreply\.github\.com)[A-Za-z0-9-]+\.[A-Za-z0-9.-]+")),
    ("токен HA", re.compile(r"\.ha-token|long_lived_access_token", re.I)),
]


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", ROOT, *args], check=True, capture_output=True).stdout


def published_files() -> dict[str, bytes]:
    names = git("ls-files", "-z").split(b"\0") + git("ls-files", "-z", "-o", "--exclude-standard").split(b"\0")
    out = {}
    for n in filter(None, names):
        path = n.decode()
        full = os.path.join(ROOT, path)
        if os.path.isfile(full):
            out[path] = open(full, "rb").read()
    return out


def history_files() -> dict[str, bytes]:
    out = {}
    for line in git("rev-list", "--objects", "--all").decode().splitlines():
        sha, _, path = line.partition(" ")
        if not path:
            continue
        if git("cat-file", "-t", sha).strip() != b"blob":
            continue
        out[f"{path} @{sha[:8]}"] = git("cat-file", "blob", sha)
    return out


def product_index() -> tuple[set[str], set[str], set[str]]:
    hashes, names, lines = set(), set(), set()
    for d, dirs, files in os.walk(PRODUCT):
        dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", "node_modules")]
        for f in files:
            p = os.path.join(d, f)
            try:
                data = open(p, "rb").read()
            except OSError:
                continue
            text = data.decode("utf-8", "replace")
            if text.lstrip('"\' \n').startswith("Copy of farm_installer/"):
                continue  # a copy of the installer's own code inside Farm
            hashes.add(hashlib.sha256(data).hexdigest())
            names.add(f)
            if f.endswith((".py", ".js", ".mjs")):
                for line in data.decode("utf-8", "replace").splitlines():
                    s = line.strip()
                    if len(s) >= 60 and not s.startswith(("import ", "from ", "#", "//", "def ", "async def ")):
                        lines.add(s)
    return hashes, names, lines


def main() -> int:
    findings: list[str] = []
    if not os.path.isfile(DENY):
        findings.append(f"нет списка запретных слов: {DENY}")
        deny = []
    else:
        deny = [w.strip() for w in open(DENY, encoding="utf-8").read().splitlines()
                if w.strip() and not w.lstrip().startswith("#")]
    if not os.path.isdir(PRODUCT):
        findings.append(f"нет папки продукта для сверки: {PRODUCT}")
        hashes, names, lines = set(), set(), set()
    else:
        hashes, names, lines = product_index()

    files = published_files()
    if "--history" in sys.argv:
        files.update(history_files())
    for path, data in sorted(files.items()):
        base = path.split(" @")[0].rsplit("/", 1)[-1]
        if path.startswith("tools/scan.py"):
            checks_text = False  # its own patterns are written escaped; deny list is external
        else:
            checks_text = True
        if len(data) > MAX_SIZE:
            findings.append(f"{path}: больше {MAX_SIZE // 1024} КБ")
        if base.endswith((".js", ".mjs", ".zip", ".tar", ".gz", ".7z")):
            findings.append(f"{path}: файл такого типа не публикуется")
        if hashlib.sha256(data).hexdigest() in hashes:
            findings.append(f"{path}: совпадает с файлом Farm")
        if base in names and base not in GENERIC:
            findings.append(f"{path}: имя файла Farm")
        text = data.decode("utf-8", "replace")
        copied = [i for i, line in enumerate(text.splitlines(), 1) if line.strip() in lines]
        if len(copied) >= 3:  # one generic line may coincide
            findings.append(f"{path}:{','.join(map(str, copied[:10]))}: строки из кода Farm ({len(copied)})")
        for i, line in enumerate(text.splitlines(), 1):
            for what, rx in PATTERNS:
                if checks_text and rx.search(line):
                    findings.append(f"{path}:{i}: {what}")
            low = line.casefold()
            for w in deny:
                if w.casefold() in low:
                    findings.append(f"{path}:{i}: запретное слово из списка (№{deny.index(w) + 1})")
    print(f"Проверено файлов: {len(files)}")
    if findings:
        print("НАХОДКИ — публикация запрещена:")
        for f in findings:
            print("  " + f)
        return 1
    print("Находок нет.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
