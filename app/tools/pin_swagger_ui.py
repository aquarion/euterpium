"""Pin the Swagger UI version served at /api/ and record its SRI hashes.

Fetches the per-file hashes that jsDelivr publishes for an exact npm version
and writes them to swagger_ui_assets.json, which rest_api.py reads when it
renders the docs page and the release build bundles with the app.

    python tools/pin_swagger_ui.py            # re-pin the version already recorded
    python tools/pin_swagger_ui.py 5.36.0     # pin a new exact version

Only exact versions are accepted so the served assets cannot drift.
Standard library only.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import urllib.request
from pathlib import Path

ASSETS_PATH = Path(__file__).resolve().parent.parent / "swagger_ui_assets.json"
API_URL = "https://data.jsdelivr.com/v1/package/npm/swagger-ui@{version}/flat"
CDN_BASE = "https://cdn.jsdelivr.net/npm/swagger-ui@{version}/dist/"
# Files the docs page loads, relative to dist/
FILES = ("swagger-ui.css", "swagger-ui-bundle.js")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def build_assets(version: str, listing: dict) -> dict:
    """Turn a jsDelivr /flat listing into the assets record (raises on anything unexpected)."""
    if not _VERSION_RE.match(version):
        raise ValueError(f"version must be exact (e.g. 5.36.0), got {version!r}")
    hashes = {f["name"]: f["hash"] for f in listing.get("files", [])}
    files = {}
    for name in FILES:
        digest = hashes.get(f"/dist/{name}")
        if not digest:
            raise ValueError(f"jsDelivr listing has no hash for dist/{name}")
        if len(base64.b64decode(digest, validate=True)) != 32:
            raise ValueError(f"hash for dist/{name} is not a sha256 digest")
        files[name] = f"sha256-{digest}"
    return {"version": version, "base": CDN_BASE.format(version=version), "files": files}


def fetch_listing(version: str) -> dict:
    with urllib.request.urlopen(API_URL.format(version=version), timeout=30) as resp:  # noqa: S310
        return json.load(resp)


def main(argv: list[str]) -> int:
    try:
        version = (
            argv[1] if len(argv) > 1 else json.loads(ASSETS_PATH.read_text("utf-8"))["version"]
        )
    except (OSError, ValueError, KeyError) as e:
        print(f"No version given and {ASSETS_PATH.name} is unreadable: {e!r}", file=sys.stderr)
        return 1
    try:
        assets = build_assets(version, fetch_listing(version))
        ASSETS_PATH.write_text(json.dumps(assets, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as e:  # network, bad JSON, bad shape
        print(f"Could not pin swagger-ui {version}: {e!r}", file=sys.stderr)
        return 1
    print(f"Pinned swagger-ui {version} -> {ASSETS_PATH.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
