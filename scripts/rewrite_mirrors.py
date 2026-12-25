#!/usr/bin/env python3
"""Rewrite metadata download URLs to Chinese-mainland (BMCLAPI) mirrors.

Reads the package directories of this metadata repository and writes a
matching tree into OUTPUT, except that download URLs served by Mojang,
Mojang Libraries, MinecraftForge, NeoForged, FabricMC or QuiltMC are pointed
at BMCLAPI (https://bmclapi2.bangbang93.com) instead.

The sha256 chain is then rebuilt bottom-up, so the generated tree is a valid
metadata repository:

    <package>/<version>.json  (rewritten bytes)
        -> sha256 -> <package>/index.json  versions[].sha256
        -> sha256 -> index.json            packages[].sha256

Packages in UNTOUCHED_PACKAGES (the Java runtimes) are copied byte-for-byte and
keep their original sha256 values, so those downloads stay on their original
GitHub / Azul / Mojang URLs, as requested.

Hosts deliberately left alone, because BMCLAPI does not serve them:

    github.com               LWJGL arm / m1 natives, Java-Objective-C-Bridge
    archive.org              pre-1.5 client jars
    files.prismlauncher.org  Prism's own patched artifacts (ForgeWrapper, ...)

Small immutable Mojang artifacts that BMCLAPI persistently 404s -- the logging
client-*.xml files and a few snapshot asset indexes -- are vendored under
mirror/ (Mojang content-addressed layout: {objects|packages}/{sha1}/{name}),
shipped with the metadata on Codeberg Pages, and rewritten to this fork's own
site.  Adding a file under mirror/ is all that is needed when a future
snapshot hits the same gap.

Usage:
    python3 scripts/rewrite_mirrors.py . _site/v1
    python3 scripts/rewrite_mirrors.py . _site/v1 --dry-run
    python3 scripts/rewrite_mirrors.py . _site/v1 --report report.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from collections import Counter
from typing import Dict, List, Tuple

BMCL = "https://bmclapi2.bangbang93.com"

#: Packages copied verbatim (Java runtime downloads).
UNTOUCHED_PACKAGES = frozenset({
    "com.azul.java",
    "com.ibm.java",
    "net.adoptium.java",
    "net.minecraft.java",
})

#: Upstream JSON style: 4-space indent, no trailing newline, key order kept.
JSON_INDENT = 4

#: Download URLs inside the JSON (terminates on quote / backslash / whitespace).
URL_RE = re.compile(r'https?://[^\s"\\]+')


def host_prefix_map(items: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """(host, new_prefix) pairs -> ordered (old, new) for both schemes."""
    return [(scheme + host, new) for host, new in items for scheme in ("https://", "http://")]


PREFIX_MAPS: Dict[str, List[Tuple[str, str]]] = {
    # Mojang hosts keep their /v1/... layout on BMCLAPI.
    "mojang": host_prefix_map([
        ("piston-meta.mojang.com", BMCL),
        ("piston-data.mojang.com", BMCL),
        ("launcher.mojang.com", BMCL),
        ("launchermeta.mojang.com", BMCL),
        ("libraries.minecraft.net", BMCL + "/maven"),
        ("resources.download.minecraft.net", BMCL + "/assets"),
    ]),
    # Mod loader / toolchain maven repos -> BMCLAPI maven proxy.
    "maven": host_prefix_map([
        ("maven.minecraftforge.net", BMCL + "/maven"),
        ("files.minecraftforge.net/maven", BMCL + "/maven"),
        # the "releases/" segment does not exist on the mirror.
        ("maven.neoforged.net/releases", BMCL + "/maven"),
        ("maven.neoforged.net", BMCL + "/maven"),
        ("maven.fabricmc.net", BMCL + "/maven"),
        ("maven.quiltmc.org/repository/release", BMCL + "/maven"),
        # maven-layout repo root (same rule as the community worker.js).
        ("dl.liteloader.com/versions", BMCL + "/maven"),
        ("maven.modmuss50.me", BMCL + "/maven"),
        ("repo1.maven.org/maven2", BMCL + "/maven"),
        ("repo.maven.apache.org/maven2", BMCL + "/maven"),
    ]),
}

#: Longest first, so files.minecraftforge.net/maven wins over a shorter sibling
#: and maven.neoforged.net/releases over maven.neoforged.net.
ALL_PREFIXES: List[Tuple[str, str]] = sorted(
    (pair for group in PREFIX_MAPS.values() for pair in group),
    key=lambda pair: len(pair[0]),
    reverse=True,
)

#: build.lwjgl.org is not a maven repo path: the version is a path segment and
#: absent from the file name. BMCLAPI serves LWJGL in maven layout under
#: org/lwjgl, where the file name carries the version:
#:   /release/{ver}/bin/{module}/{module}-{classifier}.jar
#:   -> /maven/org/lwjgl/{module}/{ver}/{module}-{ver}-{classifier}.jar
LWJGL_RE = re.compile(
    r"^https?://build\.lwjgl\.org/release/(?P<ver>[^/]+)/bin/(?P<module>[^/]+)/"
    r"(?P=module)-(?P<classifier>[^/]+)\.jar$"
)
LWJGL_TARGET = BMCL + "/maven/org/lwjgl/{module}/{ver}/{module}-{ver}-{classifier}.jar"

#: Never mirrored (BMCLAPI answers 404 for these).
KEEP_PREFIXES = (
    "https://github.com/",
    "http://github.com/",
    "https://archive.org/",
    "http://archive.org/",
    "https://files.prismlauncher.org/",
    "http://files.prismlauncher.org/",
    "https://repo.liteloader.com/",
    "http://repo.liteloader.com/",
    "https://www.minecraftforge.net/",
    "http://www.minecraftforge.net/",
)


#: This fork's Codeberg Pages site (serves _site/ at its root).
FORK_SITE = os.environ.get(
    "MIRROR_FORGEJO_SITE", "https://fts427.codeberg.page/prism-meta-launcher")

#: Mojang base URLs whose /v1/... file paths are content-addressed and can be
#: served from the vendored mirror/ tree instead.
MOJANG_V1_BASES = (
    "https://piston-data.mojang.com/v1/",
    "https://launcher.mojang.com/v1/",
    "https://piston-meta.mojang.com/v1/",
)

#: repo-relative mirror path -> fork-site URL, built from mirror/ at runtime.
VENDOR_MAP: Dict[str, str] = {}


def load_vendor_map(source: str) -> Dict[str, str]:
    """Map every file under <source>/mirror to its fork-site URL."""
    vendor_root = os.path.join(source, "mirror")
    mapping: Dict[str, str] = {}
    if not os.path.isdir(vendor_root):
        return mapping
    for dirpath, _dirnames, filenames in os.walk(vendor_root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, vendor_root).replace(os.sep, "/")
            mapping[rel] = FORK_SITE + "/mirror/" + rel
    return mapping


def rewrite_lwjgl(url: str) -> str | None:
    """Map a build.lwjgl.org file URL onto the maven mirror; None if foreign."""
    match = LWJGL_RE.match(url)
    if match is not None:
        return LWJGL_TARGET.format(**match.groupdict())
    if url.startswith(("https://build.lwjgl.org/", "http://build.lwjgl.org/")):
        raise ValueError(f"unrecognised build.lwjgl.org URL shape: {url}")
    return None


def rewrite_url(url: str) -> str:
    """Return ``url`` pointed at a mainland mirror, or unchanged."""
    lwjgl = rewrite_lwjgl(url)
    if lwjgl is not None:
        return lwjgl

    if url.startswith(KEEP_PREFIXES):
        return url

    # Vendored Mojang artifacts win over the generic BMCLAPI rewrite: these
    # exact content-addressed files are 404 on the mirror, so serve our copy.
    for base in MOJANG_V1_BASES:
        if url.startswith(base):
            rel = url[len(base):]
            if rel in VENDOR_MAP:
                return VENDOR_MAP[rel]
            break

    for old_prefix, new_prefix in ALL_PREFIXES:
        if url.startswith(old_prefix):
            return new_prefix + url[len(old_prefix):]
    return url


def rewrite_text(text: str, counter: Counter) -> str:
    """Rewrite every URL in ``text``; count changes per source host."""
    def _sub(match: re.Match[str]) -> str:
        original = match.group(0)
        updated = rewrite_url(original)
        if updated != original:
            counter["urls_rewritten"] += 1
            if updated.startswith(FORK_SITE):
                counter["urls_vendored"] += 1
            else:
                counter["host:" + original.split("/")[2]] += 1
        return updated

    return URL_RE.sub(_sub, text)


# --------------------------------------------------------------------------- #
# hashing / io
# --------------------------------------------------------------------------- #

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def write_bytes(path: str, data: bytes) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def dump_json(value) -> bytes:
    """Serialise exactly like the upstream generator (4 spaces, no newline)."""
    return json.dumps(value, indent=JSON_INDENT, ensure_ascii=False).encode("utf-8")


# --------------------------------------------------------------------------- #
# main build
# --------------------------------------------------------------------------- #

def build_package(source_dir: str, output_dir: str, dry_run: bool,
                  counter: Counter):
    """Rewrite one package; returns its recomputed index.json sha256."""
    index = json.loads(read_bytes(os.path.join(source_dir, "index.json")).decode("utf-8"))

    for entry in index["versions"]:
        version_file = os.path.join(source_dir, entry["version"] + ".json")
        original = read_bytes(version_file)
        updated = rewrite_text(original.decode("utf-8"), counter).encode("utf-8")
        if entry["sha256"] != sha256_bytes(updated):
            counter["versions_changed"] += 1
        entry["sha256"] = sha256_bytes(updated)
        if not dry_run:
            write_bytes(os.path.join(output_dir, entry["version"] + ".json"), updated)

    index_bytes = dump_json(index)
    if not dry_run:
        write_bytes(os.path.join(output_dir, "index.json"), index_bytes)
        # package.json carries only homepage / metadata info (projectUrl),
        # never download URLs: copy it verbatim.
        shutil.copyfile(os.path.join(source_dir, "package.json"),
                        os.path.join(output_dir, "package.json"))
    return sha256_bytes(index_bytes)


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Rewrite metadata download URLs to BMCLAPI mirrors.")
    parser.add_argument("source", help="directory holding the package folders")
    parser.add_argument("output", help="directory to write the rewritten tree to")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute hashes and report only, write nothing")
    parser.add_argument("--report", help="write a JSON stats report to this path")
    args = parser.parse_args(argv)

    source = os.path.abspath(args.source)
    output = os.path.abspath(args.output)

    root_index_path = os.path.join(source, "index.json")
    if not os.path.isfile(root_index_path):
        print(f"error: no root index.json under {source}", file=sys.stderr)
        return 1

    root_index = json.loads(read_bytes(root_index_path).decode("utf-8"))
    global VENDOR_MAP
    VENDOR_MAP = load_vendor_map(source)
    counter: Counter = Counter()
    packages_report: List[Dict[str, object]] = []

    for package in root_index["packages"]:
        uid = package["uid"]
        package_dir = os.path.join(source, uid)
        if not os.path.isdir(package_dir):
            print(f"error: missing package directory {package_dir}", file=sys.stderr)
            return 1

        if uid in UNTOUCHED_PACKAGES:
            counter["packages_untouched"] += 1
            if not args.dry_run:
                shutil.copytree(package_dir, os.path.join(output, uid),
                                dirs_exist_ok=True)
            packages_report.append(
                {"uid": uid, "sha256": package["sha256"], "untouched": True})
            continue

        counter["packages_rewritten"] += 1
        new_sha = build_package(package_dir, os.path.join(output, uid),
                                args.dry_run, counter)
        packages_report.append({"uid": uid, "sha256": new_sha, "untouched": False})

    for entry, report in zip(root_index["packages"], packages_report):
        assert entry["uid"] == report["uid"], (entry["uid"], report["uid"])
        entry["sha256"] = report["sha256"]
    root_bytes = dump_json(root_index)
    if not args.dry_run:
        write_bytes(os.path.join(output, "index.json"), root_bytes)
        if os.path.isdir(os.path.join(source, "mirror")):
            shutil.copytree(os.path.join(source, "mirror"),
                            os.path.join(output, "mirror"), dirs_exist_ok=True)

    report = {"packages": packages_report, **dict(counter)}
    if args.report:
        write_bytes(args.report,
                    json.dumps(report, indent=2, ensure_ascii=False).encode("utf-8") + b"\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
