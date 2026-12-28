"""Compare both archives against tracked package inputs and emit a digest manifest."""

import hashlib
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

from packaging.requirements import Requirement

project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
dist = Path(sys.argv[1])
wheel, = dist.glob("*.whl")
sdist, = dist.glob("*.tar.gz")
tracked = subprocess.check_output(["git", "ls-files", "devswarm"], text=True).splitlines()
sources = {name for name in tracked if name.endswith((".py", ".yaml"))} | {"main.py"}
if {Path(p).name for p in sources if p.endswith(".yaml")} != {p.name for p in Path("config").glob("*.yaml")}:
    raise SystemExit("Packaged defaults differ from config inventory")


def validate(files, metadata):
    message = BytesParser().parsebytes(files[metadata])
    if (message["Name"] != project["name"] or message["Version"] != project["version"]
            or message["Requires-Python"] != project["requires-python"]
            or project["urls"]["Repository"] not in str(message["Project-URL"])
            or set(map(Requirement, message.get_all("Requires-Dist", []))) != set(map(Requirement, project["dependencies"]))):
        raise SystemExit("Distribution metadata mismatch")
    for name in sources:
        if files[name] != Path(name).read_bytes():
            raise SystemExit(f"Unexpected contents of {name}")
    if not any(name.endswith("LICENSE") and data == Path("LICENSE").read_bytes() for name, data in files.items()):
        raise SystemExit("Missing MIT license")
    for name in files:
        if name in sources or name in {"LICENSE", "README.md", "PKG-INFO", "pyproject.toml", "setup.cfg"}:
            continue
        prefix, _, suffix = name.partition("/")
        if (prefix.endswith((".dist-info", ".egg-info")) and suffix in {
            "METADATA", "WHEEL", "licenses/LICENSE", "LICENSE", "RECORD", "entry_points.txt",
            "top_level.txt", "SOURCES.txt", "requires.txt", "dependency_links.txt", "PKG-INFO",
        }):
            continue
        raise SystemExit(f"Unexpected archive member: {name}")
    print(f"{message['Name']} {message['Version']} verified {len(files)} files")


with zipfile.ZipFile(wheel) as archive:
    payload = {name: archive.read(name) for name in archive.namelist()}
    if len(payload) != len(archive.namelist()):
        raise SystemExit("Duplicate wheel entries")
    validate(payload, next(name for name in payload if name.endswith(".dist-info/METADATA")))
with tarfile.open(sdist) as archive:
    payload = {}
    for item in archive:
        if item.isdir():
            continue
        prefix, _, name = item.name.partition("/")
        if not item.isfile() or prefix != sdist.name.removesuffix(".tar.gz") or name in payload:
            raise SystemExit("Unexpected source archive structure")
        payload[name] = archive.extractfile(item).read()
    validate(payload, "PKG-INFO")
manifest = "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in (wheel, sdist))
(dist / "SHA256SUMS").write_text(manifest)
print(manifest)
