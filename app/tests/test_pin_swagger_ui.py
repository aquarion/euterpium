# tests/test_pin_swagger_ui.py — offline tests for the SRI pinning helper

import base64

import pytest

from tools import pin_swagger_ui

_DIGEST = base64.b64encode(bytes(range(32))).decode()


def _listing(**overrides):
    files = {"/dist/swagger-ui.css": _DIGEST, "/dist/swagger-ui-bundle.js": _DIGEST}
    files.update(overrides)
    return {"files": [{"name": n, "hash": h} for n, h in files.items() if h is not None]}


def test_build_assets_formats_sri_and_base():
    assets = pin_swagger_ui.build_assets("5.36.0", _listing())
    assert assets["version"] == "5.36.0"
    assert assets["base"] == "https://cdn.jsdelivr.net/npm/swagger-ui@5.36.0/dist/"
    assert assets["files"] == {
        "swagger-ui.css": f"sha256-{_DIGEST}",
        "swagger-ui-bundle.js": f"sha256-{_DIGEST}",
    }


@pytest.mark.parametrize("version", ["5", "5.36", "^5.36.0", "latest", "5.36.0-beta.1", ""])
def test_build_assets_rejects_non_exact_versions(version):
    with pytest.raises(ValueError):
        pin_swagger_ui.build_assets(version, _listing())


def test_build_assets_rejects_missing_file():
    with pytest.raises(ValueError, match="no hash"):
        pin_swagger_ui.build_assets("5.36.0", _listing(**{"/dist/swagger-ui-bundle.js": None}))


def test_build_assets_rejects_wrong_digest_length():
    short = base64.b64encode(b"short").decode()
    with pytest.raises(ValueError, match="sha256"):
        pin_swagger_ui.build_assets("5.36.0", _listing(**{"/dist/swagger-ui.css": short}))
