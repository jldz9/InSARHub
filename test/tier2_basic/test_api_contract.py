"""Tier 2 -- the GUI's HTTP surface does what it promises.

The React frontend has no tests of its own, so this file is the only thing
standing between an endpoint rename and a silently broken panel. It checks the
contract from both sides:

  * the routes the backend serves
  * the routes `frontend/src/*.ts(x)` actually calls

A path in one and not the other is a bug in whichever moved last.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from insarhub.app.api import app

FRONTEND = Path(__file__).resolve().parents[2] / "src" / "insarhub" / "app" / "frontend" / "src"


# ── Route inventory ──────────────────────────────────────────────────────────

def _served_routes() -> set[str]:
    out = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        if path and path.startswith("/api/"):
            out.add(path)
    for router in (
        "auth", "settings", "search", "folders",
        "processor", "analyzer", "render", "quality",
    ):
        module = __import__(f"insarhub.app.routes.{router}", fromlist=["router"])
        for route in module.router.routes:
            path = getattr(route, "path", None)
            if path and path.startswith("/api/"):
                out.add(path)
    return out


SERVED = _served_routes()

# Endpoints the GUI depends on. Pinned so a rename is a failure, not a 404 the
# user discovers by clicking.
CORE_ENDPOINTS = {
    "/api/health", "/api/workdir", "/api/settings", "/api/workflows",
    "/api/auth-status", "/api/job-folders", "/api/folder-config",
    "/api/search", "/api/processor-steps", "/api/analyzer-steps",
    "/api/folder-details", "/api/folder-pairs",
}


def test_route_inventory_is_not_empty():
    assert len(SERVED) > 40, f"only found {len(SERVED)} /api routes"


@pytest.mark.parametrize("path", sorted(CORE_ENDPOINTS))
def test_core_endpoint_is_served(path):
    assert path in SERVED, f"{path} is no longer served -- the GUI calls it"


def test_no_duplicate_route_paths():
    """Two handlers on one path: the second silently wins."""
    seen, dupes = set(), []
    for router in (
        "auth", "settings", "search", "folders",
        "processor", "analyzer", "render", "quality",
    ):
        module = __import__(f"insarhub.app.routes.{router}", fromlist=["router"])
        for route in module.router.routes:
            path = getattr(route, "path", None)
            methods = getattr(route, "methods", set()) or set()
            for method in methods:
                key = (method, path)
                if key in seen:
                    dupes.append(key)
                seen.add(key)
    assert not dupes, f"duplicate route definitions: {dupes}"


# ── Frontend/backend agreement ───────────────────────────────────────────────

def _frontend_api_paths() -> set[str]:
    """Every /api/... literal the frontend sources reference."""
    if not FRONTEND.is_dir():
        pytest.skip("frontend sources not present")
    found = set()
    pattern = re.compile(r"[\"'`](/api/[A-Za-z0-9_\-/]+)")
    for path in list(FRONTEND.rglob("*.ts")) + list(FRONTEND.rglob("*.tsx")):
        for match in pattern.findall(path.read_text(encoding="utf-8")):
            found.add(match.rstrip("/"))
    return found


def test_every_endpoint_the_frontend_calls_exists():
    """The check that actually catches GUI breakage.

    Template segments (/api/jobs/{job_id}) are compared by prefix, since the
    frontend interpolates the id.
    """
    called = _frontend_api_paths()
    assert called, "found no /api/ references in the frontend sources"

    templated = {p.split("{")[0].rstrip("/") for p in SERVED}
    missing = sorted(
        path for path in called
        if path not in SERVED and path.rsplit("/", 1)[0] not in templated and path not in templated
    )
    assert not missing, (
        f"the frontend calls endpoints the backend does not serve: {missing}"
    )


# ── Live behaviour ───────────────────────────────────────────────────────────

def test_health(api_client):
    response = api_client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.parametrize(
    "path", ["/api/health", "/api/workdir", "/api/settings", "/api/workflows"]
)
def test_read_only_endpoints_respond(api_client, path):
    """GETs that the GUI issues on load must not 500 on a bare install."""
    response = api_client.get(path)
    assert response.status_code < 500, f"{path} -> {response.status_code}"


def test_openapi_schema_builds(api_client):
    """A malformed response model breaks /docs and every generated client."""
    response = api_client.get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["paths"]


def test_unknown_api_path_is_404(api_client):
    assert api_client.get("/api/definitely-not-a-route").status_code == 404


# ── Security contract ────────────────────────────────────────────────────────
#
# The API is unauthenticated -- reaching the port is the authorization -- so it
# must never be readable cross-origin. The full regression suite for the 0.4.0
# wildcard-CORS bug lives in tier4_regression/test_bug_0400_cors_wildcard.py;
# this is the one-line standing check that belongs with the rest of the GUI
# contract.

def test_no_cors_headers_by_default(api_client):
    response = api_client.get(
        "/api/health", headers={"Origin": "https://evil.example.com"}
    )
    assert "access-control-allow-origin" not in {k.lower() for k in response.headers}


# ── Pair-DB lookup must survive a large pair list ────────────────────────────

def test_pair_db_lookup_accepts_a_large_pair_list_over_post(api_client, tmp_path):
    """A huge pair list must travel in the body, not the URL.

    The network editor looks up every edge lacking a verdict — for a large
    stack that is thousands of ~100-character scene names. In a query string
    that exceeds the HTTP parser's ~64 KiB request line and comes back as
    HTTP 400 before the handler runs; the POST body has no such limit.
    """
    import json

    from insarhub.utils.pair_quality._db import _SCHEMA_VERSION

    base = "S1A_IW_SLC__1SDV_20200102T133453_20200102T133520_030622_038236_0000"
    pairs = [f"{base}{i}:{base}{i + 10000}" for i in range(4000)]
    status = {k: ("concern" if i % 3 == 0 else "healthy") for i, k in enumerate(pairs)}
    (tmp_path / ".insarhub_pair_quality_db.json").write_text(json.dumps({
        "_schema_version": _SCHEMA_VERSION,
        "status":  status,
        "factors": {k: {"status": v} for k, v in status.items()},
    }))

    response = api_client.post(
        "/api/pair-quality-db/lookup",
        json={"path": str(tmp_path), "pairs": pairs},
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["status"]) == len(pairs)
    # The equivalent GET URL would not fit the request line, which is why the
    # POST form exists.
    assert len(",".join(pairs)) > 64 * 1024


def test_workflows_serves_each_downloaders_own_granule_example(api_client):
    """Every downloader entry in /api/workflows carries ``granule_example`` (the
    GUI's granule paste-box placeholder), equal to that downloader class's own
    attribute: a string, or None when it declares none. Processor and analyzer
    entries do not carry the key. If this fails, the GUI shows a missing,
    stale or hardcoded example for some downloader, or the key leaked onto
    workflows that have no granule search."""
    from insarhub import Downloader

    workflows = api_client.get("/api/workflows").json()
    downloaders = workflows["downloaders"]
    assert downloaders, "sanity: /api/workflows lists no downloaders"

    for name, meta in downloaders.items():
        assert "granule_example" in meta, f"{name} entry has no granule_example"
        served = meta["granule_example"]
        assert served is None or isinstance(served, str), (name, served)
        assert served == Downloader._registry[name].granule_example, (name, served)
    assert any(isinstance(m["granule_example"], str) for m in downloaders.values()), (
        "sanity: no downloader serves an example at all")

    for kind in ("processors", "analyzers"):
        leaked = sorted(n for n, m in workflows[kind].items() if "granule_example" in m)
        assert not leaked, f"{kind} carrying granule_example: {leaked}"


# ── Credentials panel: /api/auth-status shape ────────────────────────────────
#
# The panel switches on these values. Their classification logic is covered in
# test_auth_status.py; this pins the wire shape the frontend reads.

# Captured at import, before the api_client fixture replaces it.
from insarhub.app.routes.auth import _build_auth_status as _REAL_BUILD_AUTH_STATUS  # noqa: E402

_EARTHDATA_STATUSES = {"ok", "invalid_credentials", "service_unavailable", "no_credentials", "unknown"}
_ACCOUNT_KINDS = {None, "invalid_credentials", "service_unavailable", "no_credentials", "unknown"}


def _real_auth_status(api_client, monkeypatch, tmp_path):
    """GET /api/auth-status?refresh=true with the real builder over a fake
    network: a ~/.netrc account that works, one pool account that works, one
    Earthdata rejects and one with no password."""
    import _auth_fakes as fk
    import insarhub.app.routes.auth as auth_routes

    # Undo api_client's static answer for this one call, but stay offline.
    monkeypatch.setattr(auth_routes, "_build_auth_status", _REAL_BUILD_AUTH_STATUS)
    net = fk.install_fake_auth_net(monkeypatch, tmp_path)
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    (good, _), (bad, _) = fk.POOL_USERS[:2]
    net.write_pool(f"{good}:{fk.POOL_USERS[0][1]}", f"{bad}:wrong-password", "nopass:")
    response = api_client.get("/api/auth-status", params={"refresh": True})
    assert response.status_code == 200, response.text
    assert not net.unexpected
    return response.json()


def test_auth_status_carries_earthdata_status_and_per_account_error_kind(api_client, monkeypatch, tmp_path):
    """/api/auth-status has earthdata_status/earthdata_detail, and every
    account (main and pool) has error_kind/error_detail inside the allowed
    sets. If this fails, the panel cannot tell an outage from a wrong
    password, or switches on a value it does not know."""
    status = _real_auth_status(api_client, monkeypatch, tmp_path)

    assert status["earthdata_status"] in _EARTHDATA_STATUSES
    assert isinstance(status["earthdata_detail"], str) and status["earthdata_detail"]
    assert status["earthdata_connected"] is (status["earthdata_status"] == "ok")

    accounts = [status["hyp3"], *status["credit_pool"]]
    assert len(accounts) == 4
    for account in accounts:
        assert "error_kind" in account and "error_detail" in account, account
        assert account["error_kind"] in _ACCOUNT_KINDS, account
        if account["error_kind"] is None:
            assert account["error_detail"] is None and "error" not in account, account
        else:
            assert account["error_detail"] and account["error"], account
    assert [a["error_kind"] for a in accounts] == [None, None, "invalid_credentials", "no_credentials"]


def test_api_client_offline_status_has_the_real_shape(api_client, monkeypatch, tmp_path):
    """The api_client fixture's static answer has exactly the keys of the real
    one. If this fails, tier-2 GUI tests run against a status shape the real
    server no longer sends."""
    offline = api_client.get("/api/auth-status").json()
    assert offline["earthdata_status"] in _EARTHDATA_STATUSES
    real = _real_auth_status(api_client, monkeypatch, tmp_path)
    assert set(offline) == set(real)
