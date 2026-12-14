"""The publish scan must catch planted findings. Run: python tests/test_scan.py"""

import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN = os.path.join(HERE, "tools", "scan.py")


def run(root, deny, product):
    env = {**os.environ, "FARM_SCAN_ROOT": root, "FARM_SCAN_DENY": deny, "FARM_PRODUCT": product,
           "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, SCAN, "--history"], env=env, capture_output=True, text=True, encoding="utf-8")
    return r.returncode, r.stdout


def main():
    tmp = tempfile.mkdtemp(prefix="scan-")
    try:
        root, product = os.path.join(tmp, "repo"), os.path.join(tmp, "product")
        os.makedirs(root)
        os.makedirs(os.path.join(product, "cc"))
        deny = os.path.join(tmp, "deny.txt")
        open(deny, "w", encoding="utf-8").write("# comment\nСекретноеслово\n")
        farm_code = "".join(f"    result_{i} = compute_the_queue_rank_for_every_plate(plates, rules, now, {i})\n" for i in range(3))
        open(os.path.join(product, "cc", "queue_rank.py"), "w").write("x = 1\n" + farm_code)
        # a copy of the installer inside Farm does not count against the installer
        open(os.path.join(product, "cc", "upd_copy.py"), "w").write('"""Copy of farm_installer/x.py"""\n' + "".join(
            f"    mine_{i} = the_installer_original_code_line_number_long_enough(i, {i})\n" for i in range(3)))
        subprocess.run(["git", "init", "-q", root], check=True)
        open(os.path.join(root, "ok.py"), "w").write("print('hello')\n" + "".join(
            f"    mine_{i} = the_installer_original_code_line_number_long_enough(i, {i})\n" for i in range(3))
            + "    result_0 = compute_the_queue_rank_for_every_plate(plates, rules, now, 0)\n")
        code, out = run(root, deny, product)
        assert code == 0, out
        planted = {
            "a.txt": "host " + "192." + "168.1.50\n",
            "b.txt": "key " + "github_pat_" + "x" * 60 + "\n",
            "c.txt": "привет секретноеСЛОВО\n",
            "queue_rank.py": "y = 2\n",
            "d.py": farm_code,
            "e.txt": "mail me: " + "someone" + "@" + "example.org\n",
        }
        for name, text in planted.items():
            open(os.path.join(root, name), "w", encoding="utf-8").write(text)
        code, out = run(root, deny, product)
        assert code == 1, out
        for must in ("a.txt:1: частный адрес", "b.txt:1: ключ GitHub", "c.txt:1: запретное слово",
                     "queue_rank.py: имя файла Farm", "d.py:1,2,3: строки из кода Farm (3)", "e.txt:1: e-mail"):
            assert must in out, (must, out)
        # history: a removed file still counts
        for name in planted:
            os.remove(os.path.join(root, name))
        open(os.path.join(root, "a.txt"), "w").write("host " + "192." + "168.1.50\n")
        subprocess.run(["git", "-C", root, "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@users.noreply.github.com",
                        "commit", "-qm", "x"], check=True)
        os.remove(os.path.join(root, "a.txt"))
        code, out = run(root, deny, product)
        assert code == 1 and "a.txt @" in out, out
        # fails closed without the deny list / product folder
        code, out = run(root, os.path.join(tmp, "missing.txt"), os.path.join(tmp, "nope"))
        assert code == 1 and "нет списка" in out and "нет папки продукта" in out, out
        print("ok   scan: 4/4")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
