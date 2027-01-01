"""The dashboard's TypeScript types come from web/openapi.json. It must match the API."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from export_openapi import TARGET, current_schema_text  # noqa: E402


def test_the_committed_openapi_schema_matches_the_api():
    assert TARGET.read_text() == current_schema_text(), (
        "The API changed. Run: uv run python scripts/export_openapi.py && (cd web && npm run gen:api)"
    )
