"""OpticBench: Visual Lab Optical Bench & Automated Simulation Tool."""

import json
from pathlib import Path

try:
    __version__ = json.loads(Path(__file__).with_name("version.json").read_text(encoding="utf-8"))["version"]
    if not isinstance(__version__, str) or not __version__.strip():
        raise ValueError("Invalid version")
    __version__ = __version__.strip()
except (OSError, ValueError, KeyError, TypeError):
    __version__ = "0.6.0"
