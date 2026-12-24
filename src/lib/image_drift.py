"""Is each running container still running what its tag names upstream?

`atc acars` feeds this the running containers from every Portainer
environment. For each one it compares the digest the image was pulled at
(RepoDigests) with the digest the registry serves for the same tag today —
one anonymous HEAD per distinct image reference, answers cached for six
hours in <config_dir>/registry_digests.json so a cron'd acars doesn't
spend registry rate limits. Pulls nothing.

Findings are informational: a tag moving upstream is news, not an outage.

  drift        the tag now names a different image in the registry
  stale_local  the container lists only an image ID and its reference
               couldn't be resolved, so it can't be compared

The caller resolves a container that lists an image ID (its tag was moved
or removed on the host) to the reference it was created from. That
container is then compared against the registry like any other: a host
that merely lost its local tag, while the registry tag still names the
running image, is not a finding.
  not_checked  pinned by digest, built locally, or the registry wanted
               credentials / rate limited / didn't answer — with the reason

A cached answer that disagrees with what runs is asked again once before
it's reported, so a stale cache entry can't invent drift.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from lib.registry import RegistryNotChecked, normalize_repo, parse_image_ref

CACHE_TTL_S = 6 * 3600


@dataclass
class RunningImage:
    container: str
    env: str
    image: str               # reference as the container was created with ("nginx:1.27")
    image_id: str            # sha256 of the image it actually runs
    repo_digests: list[str]  # that image's RepoDigests ("nginx@sha256:…")


@dataclass
class ImageFinding:
    kind: str                # "drift" | "stale_local" | "not_checked"
    container: str
    env: str
    image: str
    detail: str


# ── cache ────────────────────────────────────────────────────────────────────

def cache_path(config_path: Path) -> Path:
    return Path(config_path).parent / "registry_digests.json"


def load_cache(path: Path) -> dict:
    """{"version": 1, "entries": {ref: {"digest", "ts"}}}; never raises."""
    try:
        data = json.loads(Path(path).read_text())
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"atc: ignoring unreadable {path}: {e}", file=sys.stderr)
    return {"version": 1, "entries": {}}


def save_cache(path: Path, cache: dict) -> None:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".registry_digests.")
        with os.fdopen(fd, "w") as f:
            json.dump(cache, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except Exception as e:
        print(f"atc: could not write {path}: {e}", file=sys.stderr)


# ── check ────────────────────────────────────────────────────────────────────

def _canonical_ref(image: str) -> str:
    ref = parse_image_ref(image)
    return f"{normalize_repo(image)}:{ref.tag}"


def check(
    running: list[RunningImage],
    cache: dict,
    now: float,
    fetch: Callable[[str], str],
    ttl_s: int = CACHE_TTL_S,
    workers: int = 8,
) -> list[ImageFinding]:
    """Compare every running container against its registry. Mutates `cache`.

    `fetch(image_ref)` returns the registry's current digest for the tag or
    raises (RegistryNotChecked for a usable "no", anything else = network).
    """
    entries: dict = cache.setdefault("entries", {})
    findings: list[ImageFinding] = []
    to_compare: list[tuple[RunningImage, str, set[str]]] = []   # (ri, canonical ref, local digests)

    for ri in running:
        img = ri.image
        if img.startswith("sha256:") or (ri.image_id and img == ri.image_id):
            findings.append(ImageFinding(
                "stale_local", ri.container, ri.env, img,
                "lists only an image ID; the reference it was created from is unknown"))
            continue
        if "@sha256:" in img:
            findings.append(ImageFinding("not_checked", ri.container, ri.env, img, "pinned by digest"))
            continue
        want = normalize_repo(img)
        local = {d.split("@", 1)[1] for d in ri.repo_digests if normalize_repo(d) == want}
        if not local:
            findings.append(ImageFinding(
                "not_checked", ri.container, ri.env, img,
                "built locally (no registry digest)" if not ri.repo_digests else "no digest recorded for this repo"))
            continue
        to_compare.append((ri, _canonical_ref(img), local))

    def fresh(ref: str) -> str | None:
        e = entries.get(ref)
        if isinstance(e, dict) and now - float(e.get("ts", 0)) < ttl_s and e.get("digest"):
            return e["digest"]
        return None

    errors: dict[str, str] = {}

    def ask(refs: set[str]) -> None:
        def one(ref: str):
            try:
                return ref, fetch(ref), None
            except RegistryNotChecked as e:
                return ref, None, e.reason
            except Exception as e:  # network, DNS, TLS
                return ref, None, f"registry unreachable ({type(e).__name__})"
        if not refs:
            return
        with ThreadPoolExecutor(max_workers=min(workers, len(refs))) as pool:
            for ref, digest, err in pool.map(one, sorted(refs)):
                if digest:
                    entries[ref] = {"digest": digest, "ts": now}
                    errors.pop(ref, None)
                else:
                    errors[ref] = err or "no answer"

    ask({ref for _, ref, _ in to_compare if fresh(ref) is None})
    # A cached answer that disagrees is asked again before it's believed.
    recheck = {ref for ri, ref, local in to_compare
               if ref not in errors and fresh(ref) not in local
               and entries.get(ref, {}).get("ts") != now}
    ask(recheck)

    for ri, ref, local in to_compare:
        if ref in errors:
            findings.append(ImageFinding("not_checked", ri.container, ri.env, ri.image, errors[ref]))
            continue
        remote = fresh(ref)
        if remote is None:
            findings.append(ImageFinding("not_checked", ri.container, ri.env, ri.image, "no answer"))
        elif remote not in local:
            running_d = sorted(local)[0]
            findings.append(ImageFinding(
                "drift", ri.container, ri.env, ri.image,
                f"{ri.image} now names a different image in the registry "
                f"(running {running_d[7:19]}, registry {remote[7:19]})"))
    return findings
