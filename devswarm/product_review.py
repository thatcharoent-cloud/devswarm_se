"""Loopback Python product review in disposable, network-isolated Chromium."""

import base64
import json
import re
import struct
import subprocess
from pathlib import Path

from devswarm.platform.sandbox import DockerSandbox

WIDTHS = (390, 1440)
PNG = b"\x89PNG\r\n\x1a\n"

# Passed on stdin to an isolated Python interpreter. Candidate code runs only
# inside the container. No browser credentials, remote URLs or host browser.
PROBE = r"""
import base64,json,subprocess,sys
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
opts = webdriver.ChromeOptions()
opts.binary_location = "/usr/bin/chromium"
for flag in ("--headless", "--disable-dev-shm-usage", "--no-sandbox"):
    opts.add_argument(flag)
server = subprocess.Popen([sys.executable, "app.py"], cwd="/tmp/board",
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    with webdriver.Chrome(service=Service("/usr/bin/chromedriver"), options=opts) as d:
        results = []
        for width in (390, 1440):
            d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                {"width":width, "height":900, "deviceScaleFactor":1, "mobile":False})
            d.get("http://127.0.0.1:8080/")
            WebDriverWait(d, 5).until(lambda b: b.find_elements("css selector","button, a, input"))
            stats = d.execute_script('''
                const controls = [...document.querySelectorAll("input,select,button,textarea,a[href]")]
                    .filter(e => e.getClientRects().length && !e.disabled);
                return {width:innerWidth, overflow:document.documentElement.scrollWidth > innerWidth,
                    controls:controls.length, small:controls.filter(e=>e.offsetWidth<24||e.offsetHeight<24).length,
                    text:document.body.innerText.trim().length};
            ''')
            stats["unlabelled"] = sum(not e.accessible_name.strip() for e in
                d.find_elements("css selector","input,select,button,textarea,a[href]")
                if e.is_displayed() and e.is_enabled())
            stats["errors"] = sum(e["level"]=="SEVERE" and "favicon.ico" not in e["message"]
                                  for e in d.get_log("browser"))
            stats["image"] = d.get_screenshot_as_base64()
            results.append(stats)
        print(json.dumps(results))
finally:
    server.terminate()
    server.wait(timeout=4)
"""


def validate_views(rows: list[dict]) -> list[bytes]:
    images = []
    for width, row in zip(WIDTHS, rows, strict=True):
        if (type(row) is not dict or row.get("width") != width or row.get("overflow") is not False
                or any(type(row.get(k)) is not int or row[k] != 0 for k in ("small", "unlabelled", "errors"))
                or any(type(row.get(k)) is not int or row[k] <= 0 for k in ("text", "controls"))):
            raise ValueError(f"Rendered UI failed at {width}px. Check layout, targets, labels and console.")
        image = base64.b64decode(row["image"], validate=True)
        if (not image.startswith(PNG) or image[12:16] != b"IHDR"
                or image[16:24] != struct.pack(">II", width, 900) or b"IEND" not in image[-12:]):
            raise ValueError("Missing or invalid screenshot")
        images.append(image)
    return images


def evaluate_product(repo: Path, sandbox: DockerSandbox, artifacts: Path, sha: str) -> str:
    if (not isinstance(sandbox, DockerSandbox) or not sandbox.docker_available
            or sandbox.unsafe_local_exec or not re.fullmatch(r"[0-9a-f]{40,64}", sha)):
        raise ValueError("Live product checks require a pinned revision and Docker")
    command = [
        "docker", "run", "--rm", "-i", "--network", "none", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--user", "1000:1000", "--memory", "1g",
        "--pids-limit", "160", "--cpus", "2",
        "-w", "/tmp", sandbox.image, "sh", "-ec",
        'mkdir /tmp/board && cd /tmp/board && tar -xf - && python -I -c "$1"', "probe", PROBE,
    ]
    archive = subprocess.check_output(["git", "archive", sha], cwd=repo, timeout=20)
    result = subprocess.run(command, input=archive,
                            capture_output=True, check=True, timeout=60)
    rows = json.loads(result.stdout)
    images = validate_views(rows)
    for width, row, image in zip(WIDTHS, rows, images, strict=True):
        row.pop("image")
        (artifacts / f"viewport-{width}.png").write_bytes(image)
    report = json.dumps({"candidate": sha, "views": rows}, indent=2)
    (artifacts / "product-review.json").write_text(report, encoding="utf-8")
    return report
