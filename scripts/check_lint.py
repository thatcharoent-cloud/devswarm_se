"""Fail on new Ruff diagnostics while preserving the pre-existing debt inventory."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "ruff-baseline.txt"


def diagnostics():
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--output-format=json",
         "devswarm", "main.py", "tests", "scripts"],
        capture_output=True, text=True, cwd=ROOT, check=False,
    )
    if result.returncode not in (0, 1):
        raise SystemExit(result.stderr)
    for item in json.loads(result.stdout):
        path = Path(item["filename"]).relative_to(ROOT)
        yield f"{path} {item['code']} {item['message']}"


if __name__ == "__main__":
    current = Counter(diagnostics())
    if sys.argv[1:] == ["--print"]:
        print(*sorted(current.elements()), sep="\n")
    else:
        new = current - Counter(BASELINE.read_text().splitlines())
        print(f"Ruff: {current.total()} findings, {new.total()} new")
        if new:
            print(*new.elements(), sep="\n")
            sys.exit(1)
