#!/usr/bin/env python3
"""Verify the sha256 chain of a (possibly rewritten) metadata tree.

Checks, bottom-up:

    <package>/<version>.json  --sha256-->  <package>/index.json versions[].sha256
    <package>/index.json      --sha256-->  index.json          packages[].sha256

Exit status is non-zero if any hash disagrees or any file is missing /
invalid JSON.  A ``--url-report PATH`` option also lists, per package, which
download hosts remain in the version files (to spot a missed rewrite).

Usage:
    python3 scripts/verify_mirrors.py _site/v1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from typing import List

URL_RE = re.compile(r'https?://[^\s"\\]+')
HOST_RE = re.compile(r'^https?://([^/]+)')


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Verify the metadata sha256 chain.")
    parser.add_argument("root", help="directory holding index.json + package dirs")
    parser.add_argument("--url-report",
                        help="also count download hosts remaining per package")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.root)
    root_index_path = os.path.join(root, "index.json")
    if not os.path.isfile(root_index_path):
        print(f"error: no index.json under {root}", file=sys.stderr)
        return 1

    with open(root_index_path, "rb") as handle:
        root_index = json.loads(handle.read().decode("utf-8"))

    ok = bad = 0
    problems: List[str] = []
    host_counts: dict = {}

    for package in root_index["packages"]:
        uid = package["uid"]
        index_path = os.path.join(root, uid, "index.json")
        if not os.path.isfile(index_path):
            problems.append(f"missing {uid}/index.json")
            bad += 1
            continue
        index_sha = sha256_file(index_path)
        if index_sha != package["sha256"]:
            problems.append(f"{uid}: root index.json sha256 mismatch "
                            f"(index.json has {package['sha256']}, file is {index_sha})")
            bad += 1
        else:
            ok += 1

        with open(index_path, "rb") as handle:
            index = json.loads(handle.read().decode("utf-8"))
        for entry in index["versions"]:
            version_path = os.path.join(root, uid, entry["version"] + ".json")
            if not os.path.isfile(version_path):
                problems.append(f"missing {uid}/{entry['version']}.json")
                bad += 1
                continue
            version_sha = sha256_file(version_path)
            if version_sha != entry["sha256"]:
                problems.append(f"{uid}/{entry['version']}: sha256 mismatch "
                                f"(index has {entry['sha256']}, file is {version_sha})")
                bad += 1
            else:
                ok += 1

        if args.url_report:
            hosts: Counter = Counter()
            for name in os.listdir(os.path.join(root, uid)):
                if name.endswith(".json") and name != "index.json":
                    with open(os.path.join(root, uid, name), "rb") as handle:
                        text = handle.read().decode("utf-8")
                    for url in URL_RE.findall(text):
                        host_match = HOST_RE.match(url)
                        if host_match:
                            hosts[host_match.group(1)] += 1
            host_counts[uid] = dict(hosts.most_common())

    total = ok + bad
    print(f"checked {ok + bad} sha256 links: ok {ok} bad {bad}")
    if problems:
        print("problems:", file=sys.stderr)
        for problem in problems[:50]:
            print("  " + problem, file=sys.stderr)
        if len(problems) > 50:
            print(f"  ... and {len(problems) - 50} more", file=sys.stderr)
        return 1

    if args.url_report:
        print(json.dumps(host_counts, indent=2))
    print("verify: all hashes consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
