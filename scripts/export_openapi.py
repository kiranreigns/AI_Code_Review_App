"""Write the API's OpenAPI schema to web/openapi.json, which the dashboard's types are generated from.

    uv run python scripts/export_openapi.py          # rewrite the file
    uv run python scripts/export_openapi.py --check  # exit 1 if the file is out of date

After a change to the API, run the first, then `npm run gen:api` in web/.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so `api` imports when this file is run as a script

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from api.main import create_app  # noqa: E402

TARGET = ROOT / "web" / "openapi.json"


def current_schema_text() -> str:
    app = create_app(sessionmaker(bind=create_engine("sqlite://")), embedded_worker=False)
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    text = current_schema_text()
    if "--check" in sys.argv:
        if not TARGET.exists() or TARGET.read_text() != text:
            sys.exit("web/openapi.json is out of date. Run: uv run python scripts/export_openapi.py && (cd web && npm run gen:api)")
    else:
        TARGET.write_text(text)
        print(f"wrote {TARGET}")
