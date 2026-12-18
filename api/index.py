"""Vercel entrypoint: the FastAPI app from ``job_radar.web``.

The package uses a ``src/`` layout. Vercel installs only the dependencies from
``requirements.txt``, so ``src`` is put on ``sys.path`` here; when the package is
installed (pip install -e .) the import works either way.
"""

import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "src"
if SOURCE.is_dir() and str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))

from job_radar.web import create_app  # noqa: E402

app = create_app()
