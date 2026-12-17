"""What the unit tests share: the program's modules on the import path, and a config of local chains. No test reads a
real chain.

    uv run python -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for folder in (ROOT, ROOT / "scripts" / "lib", ROOT / "services"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

HAVE_DEPS, NEEDS_DEPS = True, ""  # uv sync installs them
TMP = Path(tempfile.mkdtemp(prefix="kokoah-swap-miner-tests-"))
if "common" not in sys.modules and not os.environ.get("KOKOAH_SWAP_CONFIG"):
    cfg = json.loads((ROOT / "tests" / "local.json").read_text())
    cfg["identity"] = {**cfg.get("identity", {}), "netuid": 1}
    (TMP / "config.json").write_text(json.dumps(cfg))
    os.environ["KOKOAH_SWAP_CONFIG"] = str(TMP / "config.json")
    os.environ["KOKOAH_SWAP_UNIT_STATE"] = str(TMP / "state")
