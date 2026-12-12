"""Restore a shop database file from seed.json. Used as api-shadow's --reset-cmd.

    python examples/reset_db.py examples/data/v1.json
"""

import shutil
import sys
from pathlib import Path

target = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent / "data" / "v1.json")
target.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(Path(__file__).with_name("seed.json"), target)
