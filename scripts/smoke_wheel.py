"""Install one wheel and exercise the installed CLI away from the source tree."""

import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

wheel = Path(sys.argv[1]).resolve(strict=True)
env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}}
env.update(PYTHON_DOTENV_DISABLED="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    venv.create(root / "venv", with_pip=True)
    binaries = root / "venv" / ("Scripts" if os.name == "nt" else "bin")
    python = binaries / "python"
    cli = binaries / "devswarm"
    for cmd in [
        [python, "-m", "pip", "install", wheel],
        [python, "-m", "pip", "check"],
        [cli, "--help"],
        [cli, "config", "validate"],
        [cli, "providers", "doctor", "--mock"],
        [python, "-m", "devswarm.demo"],
    ]:
        subprocess.run(cmd, env=env, cwd=root, check=True, timeout=180)
