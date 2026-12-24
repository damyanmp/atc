"""Tests for lib.image_drift (acars' "Images" source) and the registry helpers it uses."""
import httpx
import pytest

from lib import image_drift, registry
from lib.image_drift import RunningImage, check
from lib.registry import RegistryNotChecked, normalize_repo

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64


def _ri(image="nginx:1.27", digests=("nginx@" + OLD,), image_id="sha256:" + "1" * 64, name="web"):
    return RunningImage(name, "env-1", image, image_id, list(digests))


def _fetcher(answers):
    calls = []

    def fetch(ref):
        calls.append(ref)
        a = answers[ref]
        if isinstance(a, Exception):
            raise a
        return a
    return fetch, calls


def test_normalize_repo_matches_hub_spellings():
    assert normalize_repo("nginx:1.27") == normalize_repo("docker.io/library/nginx@" + OLD) == "/library/nginx"
    assert normalize_repo("ghcr.io/org/app:latest") == "ghcr.io/org/app"
    assert normalize_repo("localhost:5000/app:1") == "localhost:5000/app"


def test_current_image_gives_no_finding():
    fetch, calls = _fetcher({"/library/nginx:1.27": OLD})
    assert check([_ri()], {}, 1000.0, fetch) == []
    assert calls == ["/library/nginx:1.27"]


def test_drift_when_registry_digest_differs():
    fetch, _ = _fetcher({"/library/nginx:1.27": NEW})
    [f] = check([_ri()], {}, 1000.0, fetch)
    assert f.kind == "drift"
    assert "now names a different image" in f.detail


def test_host_lost_local_tag_but_registry_still_names_running_image():
    # Container listed by ID on the host, resolved by the caller to the
    # reference it was created from: matches the registry, so no finding.
    fetch, _ = _fetcher({"ghcr.io/o/app:latest": OLD})
    ri = _ri(image="ghcr.io/o/app:latest", digests=("ghcr.io/o/app@" + OLD,))
    assert check([ri], {}, 1000.0, fetch) == []


def test_stale_local_when_container_lists_an_image_id():
    fetch, calls = _fetcher({})
    [f] = check([_ri(image="sha256:" + "1" * 64)], {}, 1000.0, fetch)
    assert f.kind == "stale_local"
    assert calls == []


def test_not_checked_reasons():
    fetch, calls = _fetcher({"/library/redis:7": RegistryNotChecked("private repo or registry wants credentials")})
    out = check([
        _ri(image="nginx@" + OLD),                             # digest-pinned
        _ri(image="mything:dev", digests=()),                  # built locally
        _ri(image="redis:7", digests=("redis@" + OLD,)),       # registry says no
    ], {}, 1000.0, fetch)
    assert [(f.kind, f.detail) for f in out] == [
        ("not_checked", "pinned by digest"),
        ("not_checked", "built locally (no registry digest)"),
        ("not_checked", "private repo or registry wants credentials"),
    ]


def test_network_error_is_not_checked_not_drift():
    fetch, _ = _fetcher({"/library/nginx:1.27": httpx.ConnectError("boom")})
    [f] = check([_ri()], {}, 1000.0, fetch)
    assert f.kind == "not_checked" and "unreachable" in f.detail


def test_one_fetch_per_distinct_ref_and_cache_reuse():
    fetch, calls = _fetcher({"/library/nginx:1.27": OLD})
    cache: dict = {}
    check([_ri(name="a"), _ri(name="b")], cache, 1000.0, fetch)
    assert calls == ["/library/nginx:1.27"]
    check([_ri()], cache, 1000.0 + 3600, fetch)            # within 6h: cached
    assert calls == ["/library/nginx:1.27"]
    check([_ri()], cache, 1000.0 + 7 * 3600, fetch)        # expired: asked again
    assert len(calls) == 2


def test_cached_disagreement_is_reasked_before_reporting():
    cache = {"entries": {"/library/nginx:1.27": {"digest": NEW, "ts": 990.0}}}
    fetch, calls = _fetcher({"/library/nginx:1.27": OLD})   # registry agrees with what runs
    assert check([_ri()], cache, 1000.0, fetch) == []
    assert calls == ["/library/nginx:1.27"]
    assert cache["entries"]["/library/nginx:1.27"]["digest"] == OLD


def test_cache_file_roundtrip_and_corrupt_file(tmp_path):
    p = tmp_path / "registry_digests.json"
    assert image_drift.load_cache(p)["entries"] == {}
    image_drift.save_cache(p, {"version": 1, "entries": {"x": {"digest": OLD, "ts": 1}}})
    assert image_drift.load_cache(p)["entries"]["x"]["digest"] == OLD
    p.write_text("{not json")
    assert image_drift.load_cache(p)["entries"] == {}


def _mock_client(monkeypatch, handler):
    real = httpx.Client

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(registry.httpx, "Client", factory)


def test_fetch_manifest_digest_token_flow(monkeypatch):
    seen = []

    def handler(req):
        seen.append((req.method, str(req.url), req.headers.get("authorization", "")))
        if req.url.path.startswith("/token"):
            return httpx.Response(200, json={"token": "t"})
        if not req.headers.get("authorization"):
            return httpx.Response(401, headers={
                "www-authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:o/a:pull"'})
        return httpx.Response(200, headers={"docker-content-digest": NEW})
    _mock_client(monkeypatch, handler)
    d = registry.fetch_manifest_digest(registry.parse_image_ref("ghcr.io/o/a:latest"))
    assert d == NEW
    assert seen[0][0] == "HEAD" and seen[0][1] == "https://ghcr.io/v2/o/a/manifests/latest"


def test_dockerhub_creds_never_sent_to_other_registries(monkeypatch):
    got = []

    def fake_token(header, client, creds=None):
        got.append(creds)
        return None
    monkeypatch.setattr(registry, "_fetch_registry_token", fake_token)
    _mock_client(monkeypatch, lambda req: httpx.Response(401, headers={"www-authenticate": 'Bearer realm="x"'}))
    creds = registry.DockerHubCreds("u", "k")
    with pytest.raises(RegistryNotChecked, match="credentials"):
        registry.fetch_manifest_digest(registry.parse_image_ref("ghcr.io/o/a:1"), creds=creds)
    with pytest.raises(RegistryNotChecked):
        registry.fetch_manifest_digest(registry.parse_image_ref("nginx:1"), creds=creds)
    assert got == [None, creds]


def test_fetch_manifest_digest_rate_limit(monkeypatch):
    _mock_client(monkeypatch, lambda req: httpx.Response(429))
    with pytest.raises(RegistryNotChecked) as e:
        registry.fetch_manifest_digest(registry.parse_image_ref("nginx:1"))
    assert e.value.reason == "rate limited"
