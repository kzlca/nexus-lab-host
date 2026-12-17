from __future__ import annotations

import sys
from pathlib import Path

# PyInstaller names the entry module after this file. Keep its basename
# different from scripts/nexus_host_app.py, which is imported below.
# In a frozen build, the application module is already bundled; only source
# execution needs the repository's scripts directory on sys.path.
if not getattr(sys, "frozen", False):
    ROOT = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(ROOT / "scripts"))

from nexus_host_app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
