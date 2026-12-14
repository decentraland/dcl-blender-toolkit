#!/usr/bin/env python3
"""
Vendor the Decentraland rule book's limits from decentraland/dcl-one at a pinned commit.

The validators under src/ read every threshold from src/rules/manifest.json, so the Blender
checks and the Builder's checks agree on the numbers. The copy is byte-for-byte the file at
library/wearable-validator/src/manifest/manifest.json in dcl-one; the lock file records the
commit it came from, the manifest's own version and its sha256.

Usage:
    python scripts/sync_rules.py                # vendor the manifest at dcl-one's main
    python scripts/sync_rules.py --ref <sha>    # vendor it at a commit (or tag); the lock records the commit
    python scripts/sync_rules.py --verify       # fetch the manifest at the locked commit; fail unless it matches
    python scripts/sync_rules.py --check        # report whether main's manifest differs from the copy

--check never fails the build: a newer manifest on main is information for whoever works on
the toolkit next, not a broken build. --verify fails closed on any mismatch or fetch error.
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPOSITORY = "decentraland/dcl-one"
MANIFEST_IN_REPO = "library/wearable-validator/src/manifest/manifest.json"
RAW = "https://raw.githubusercontent.com"
API = "https://api.github.com"

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES_DIR = os.path.join(ROOT_DIR, "src", "rules")
MANIFEST_PATH = os.path.join(RULES_DIR, "manifest.json")
LOCK_PATH = os.path.join(RULES_DIR, "manifest.lock")

COMMIT = re.compile(r"[0-9a-f]{40}")

FETCH_ERRORS = (URLError, OSError, http.client.HTTPException, ValueError, KeyError, RuntimeError)


def fetch(url, accept=None):
    request = Request(url, headers={"Accept": accept} if accept else {})
    with urlopen(request, timeout=30) as response:
        return response.read()


def raw_url(commit):
    return f"{RAW}/{REPOSITORY}/{commit}/{MANIFEST_IN_REPO}"


def resolve_commit(ref):
    """A branch or tag moves; the lock must name the commit, so ask GitHub which one the ref points at now."""
    if COMMIT.fullmatch(ref):
        return ref
    commit = fetch(f"{API}/repos/{REPOSITORY}/commits/{ref}", accept="application/vnd.github.sha").decode().strip()
    if not COMMIT.fullmatch(commit):
        raise RuntimeError(f"GitHub did not resolve {ref} to a commit")
    return commit


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_lock(path=LOCK_PATH):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def parse_manifest(manifest_bytes):
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("version"), str):
        raise RuntimeError("the manifest is not an object with a string version")
    return manifest


def write_vendored(manifest_bytes, commit, rules_dir=RULES_DIR):
    manifest = parse_manifest(manifest_bytes)
    os.makedirs(rules_dir, exist_ok=True)
    with open(os.path.join(rules_dir, "manifest.json"), "wb") as f:
        f.write(manifest_bytes)

    lock = {
        "repository": REPOSITORY,
        "path": MANIFEST_IN_REPO,
        "commit": commit,
        "rulesVersion": manifest["version"],
        "sha256": sha256(manifest_bytes),
        "syncedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source": raw_url(commit),
    }
    with open(os.path.join(rules_dir, "manifest.lock"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(lock, f, indent=2)
        f.write("\n")
    return lock


def sync(ref):
    commit = resolve_commit(ref)
    lock = write_vendored(fetch(raw_url(commit)), commit)
    print(f"Vendored {REPOSITORY}@{commit[:12]} (rules {lock['rulesVersion']}) into src/rules/")
    return lock


def verify():
    """Fail closed: the vendored file, the lock and dcl-one at the locked commit must all agree."""
    lock = read_lock()
    if lock is None:
        raise RuntimeError("no src/rules/manifest.lock; run make sync-rules")
    if lock.get("repository") != REPOSITORY or lock.get("path") != MANIFEST_IN_REPO:
        raise RuntimeError(f"the lock does not point at {REPOSITORY}/{MANIFEST_IN_REPO}")
    if not COMMIT.fullmatch(lock.get("commit", "")):
        raise RuntimeError("the lock does not name a full commit")
    with open(MANIFEST_PATH, "rb") as f:
        vendored = f.read()
    if sha256(vendored) != lock["sha256"]:
        raise RuntimeError("src/rules/manifest.json does not match the lock's sha256; it was edited by hand")
    upstream = fetch(raw_url(lock["commit"]))
    if sha256(upstream) != lock["sha256"]:
        raise RuntimeError(f"the manifest at {REPOSITORY}@{lock['commit']} does not match the lock's sha256")
    if parse_manifest(upstream)["version"] != lock["rulesVersion"]:
        raise RuntimeError("the manifest's version does not match the lock's rulesVersion")
    print(f"Rules manifest matches {REPOSITORY}@{lock['commit'][:12]} (rules {lock['rulesVersion']})")


def check():
    """Informational: compare the vendored manifest with dcl-one's main. Nothing here may fail the build."""
    try:
        lock = read_lock()
        if lock is None:
            print("::warning::No src/rules/manifest.lock. Run: make sync-rules")
            return 0
        with open(MANIFEST_PATH, encoding="utf-8") as f:
            vendored = json.load(f)
        published = parse_manifest(fetch(raw_url("main")))
    except HTTPError as error:
        # A 404 or 5xx is not "offline": the file may have moved, so make it visible on the PR.
        print(
            f"::warning::Could not fetch the manifest from {REPOSITORY} main (HTTP {error.code}); the comparison did not run"
        )
        return 0
    except FETCH_ERRORS as error:
        print(f"WARNING: could not compare the rules with {REPOSITORY} ({error}); skipping")
        return 0
    if published == vendored:
        print(
            f"Rules manifest matches {REPOSITORY} main (vendored from {lock['commit'][:12]}, rules {lock['rulesVersion']})"
        )
        return 0
    changed = sorted(key for key in set(published) | set(vendored) if published.get(key) != vendored.get(key))
    print(
        f"::warning::Rules manifest differs from {REPOSITORY} main "
        f"(rules {published.get('version')}; vendored rules {lock['rulesVersion']} from {lock['commit'][:12]}). "
        f"Changed blocks: {', '.join(changed)}. Run: make sync-rules"
    )
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ref", default="main", help="dcl-one commit, tag or branch to vendor (default: main)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="report whether main's manifest differs; never fails")
    mode.add_argument("--verify", action="store_true", help="fail unless the copy matches the locked commit")
    args = parser.parse_args()

    if args.check:
        sys.exit(check())
    try:
        verify() if args.verify else sync(args.ref)
    except HTTPError as error:
        print(f"ERROR: GitHub answered HTTP {error.code} for {error.url}")
        sys.exit(1)
    except FETCH_ERRORS as error:
        print(f"ERROR: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
