"""Run polybit from a checkout with a throwaway local database in ./.devdb.

    python scripts/dev_run.py            # run the bot
    python scripts/dev_run.py audit      # any other polybit command
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from polybit.__main__ import main

if __name__ == "__main__":
    os.environ["PB_DATABASE_URL"] = "local"
    os.environ["PB_DATA_DIR"] = str(Path(__file__).resolve().parent.parent / ".devdb" / "local")
    sys.exit(main())
