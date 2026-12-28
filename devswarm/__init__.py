"""DevSwarm software engineering workflows."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("devswarm-se")
except PackageNotFoundError:
    __version__ = "unknown"
