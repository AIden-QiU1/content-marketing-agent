"""导出 OpenAPI：python -m brandvault_api.export_openapi docs/openapi.json"""

from __future__ import annotations

import json
import sys
import tempfile

from .app import create_app
from .service import BrandvaultService, Settings


def build_spec() -> dict:
    with tempfile.TemporaryDirectory() as d:
        svc = BrandvaultService(Settings(db_path=f"{d}/x.db", object_root=d, auth_disabled=True), recover=False)
        try:
            return create_app(svc).openapi()
        finally:
            svc.shutdown()


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "docs/openapi.json"
    spec = build_spec()
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(spec, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    print(f"wrote {out}: {len(spec['paths'])} paths")


if __name__ == "__main__":
    main()
