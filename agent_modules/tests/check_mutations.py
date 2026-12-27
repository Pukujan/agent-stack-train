"""Run the ordinary regression suite against deliberately broken temporary copies."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
MUTATIONS = [
    (
        "onboarding.py",
        "acceptance == fingerprint,",
        "True,",
        "Reuse project approval elsewhere",
    ),
    (
        "onboarding.py",
        "target.is_file()\n            and pinned.is_file()\n            and read(target) == raw\n            and read(pinned) == frozen,",
        "True,",
        "Treat a conflicting setup as installed",
    ),
    (
        "modules.py",
        'and not meta.get("archived")',
        "and True",
        "Allow retired repositories",
    ),
    (
        "modules.py",
        'and lock["manifest"] == digest(encoded(project))',
        "and True",
        "Ignore a changed manifest",
    ),
    (
        "modules.py",
        'require(digest(data) == item["sha256"],',
        "require(True,",
        "Trust a corrupt cache",
    ),
    (
        "automation.py",
        "trusted == digest(encoded(lock)),",
        "True,",
        "Skip approval in app hooks",
    ),
    (
        "__main__.py",
        "require(a.accept == fingerprint,",
        "require(True,",
        "Accept an outdated update",
    ),
    (
        "evidence.py",
        "require(pair[0] != pair[1],",
        "require(True,",
        "Allow identical evidence",
    ),
]


def main():
    failures = []
    for filename, old, new, title in MUTATIONS:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            for folder in ["app", "tests", "example"]:
                shutil.copytree(
                    BASE / folder,
                    work / folder,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            for name in ("sources.json", "catalog.json"):
                shutil.copyfile(BASE / name, work / name)
            source = work / "app" / filename
            original = source.read_text()
            if original.count(old) != 1:
                raise RuntimeError("Mutation target has changed: " + title)
            changed = original.replace(old, new)
            compile(changed, str(source), "exec")
            source.write_text(changed)
            result = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                capture_output=True,
                check=False,
                text=True,
                cwd=work,
                timeout=60,
            )
            caught = (
                result.returncode == 1
                and "FAIL:" in result.stderr
                and "ERROR:" not in result.stderr
            )
            print("Caught" if caught else "CHECK", title)
            if not caught:
                failures.append(title)
                print(result.stderr[-550:])
    if failures:
        raise SystemExit("Unverified mutations: " + ", ".join(failures))


if __name__ == "__main__":
    main()
