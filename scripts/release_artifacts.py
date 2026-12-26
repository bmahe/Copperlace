#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from checksums import sha256


# Match the release workflow's platform matrix and Elixir precompiler targets.
TARGETS = {
    "linux-x86_64": "x86_64-linux-gnu",
    "linux-aarch64": "aarch64-linux-gnu",
    "macos-x86_64": "x86_64-apple-darwin",
    "macos-aarch64": "aarch64-apple-darwin",
    "windows-x86_64": "x86_64-windows-msvc",
}
MANIFEST = "SHA256SUMS"
SHA256 = re.compile(r"[0-9a-f]{64}")
FILENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def python_patterns(version: str) -> list[str]:
    prefix = re.escape(f"copperlace-{version}")
    return [
        prefix + r"-py3-none-manylinux_2_34_x86_64\.whl",
        prefix + r"-py3-none-manylinux_2_34_aarch64\.whl",
        prefix + r"-py3-none-macosx_\d+_\d+_x86_64\.whl",
        prefix + r"-py3-none-macosx_\d+_\d+_arm64\.whl",
        prefix + r"-py3-none-win_amd64\.whl",
        prefix + r"\.tar\.gz",
    ]


def release_patterns(version: str) -> list[str]:
    names = [
        f"copperlace-api-{version}.jar",
        f"copperlace-{version}.tgz",
        f"copperlace-{version}.tar",
    ]
    for target, nif_target in TARGETS.items():
        extension = "zip" if target.startswith("windows") else "tar.gz"
        names.extend([
            f"copperlace-{target}-{version}.jar",
            f"copperlace-{version}-{target}-cli.{extension}",
            f"copperlace-nif-2.17-{nif_target}-{version}.tar.gz",
        ])
    return python_patterns(version) + [re.escape(name) for name in names]


def select_files(names: set[str], patterns: list[str]) -> set[str]:
    selected = set()
    for pattern in patterns:
        matches = {name for name in names if re.fullmatch(pattern, name)}
        if len(matches) != 1:
            raise ValueError(f"expected exactly one file matching {pattern}: {sorted(matches)}")
        selected.update(matches)
    return selected


def validate_inventory(names: set[str], version: str) -> None:
    expected = select_files(names, release_patterns(version))
    if names != expected:
        raise ValueError(f"unexpected release files: {sorted(names - expected)}")


def read_manifest(path: Path, version: str) -> dict[str, str]:
    entries = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        digest, separator, name = line.partition("  ")
        if not separator or not SHA256.fullmatch(digest) or not FILENAME.fullmatch(name):
            raise ValueError(f"invalid checksum entry: {line!r}")
        if name in entries:
            raise ValueError(f"duplicate checksum entry: {name}")
        entries[name] = digest
    validate_inventory(set(entries), version)
    return entries


def missing_files(expected: dict[str, str], actual: dict[str, str]) -> set[str]:
    unexpected = actual.keys() - expected.keys()
    if unexpected:
        raise ValueError(f"unexpected published files: {sorted(unexpected)}")
    for name, digest in actual.items():
        if expected[name] != digest:
            raise ValueError(f"SHA-256 mismatch for {name}: expected {expected[name]}, got {digest}")
    return expected.keys() - actual.keys()


def require_complete(expected: dict[str, str], actual: dict[str, str]) -> None:
    missing = missing_files(expected, actual)
    if missing:
        raise ValueError(f"incomplete release: missing {sorted(missing)}")


def assemble(source: Path, destination: Path, version: str) -> dict[str, str]:
    files = {}
    for group in source.iterdir():
        if not group.is_dir():
            raise ValueError(f"unexpected build artifact group: {group}")
        for path in group.iterdir():
            if not path.is_file() or path.name in files:
                raise ValueError(f"unexpected or duplicate build artifact: {path}")
            files[path.name] = path
    validate_inventory(set(files), version)
    destination.mkdir()
    for path in files.values():
        shutil.copy2(path, destination / path.name)
    entries = {name: sha256(destination / name) for name in sorted(files)}
    (destination / MANIFEST).write_text(
        "".join(f"{digest}  {name}\n" for name, digest in entries.items()), encoding="utf-8"
    )
    return entries


def request_json(
    url: str,
    headers: dict[str, str],
    timeout: float = 15,
    *,
    method: str = "GET",
    body: bytes | BinaryIO | None = None,
) -> Any:
    try:
        with urlopen(Request(url, headers=headers, method=method, data=body), timeout=timeout) as response:
            if response.status == 204:
                return None
            return json.load(response)
    except HTTPError as error:
        error.close()
        raise


@dataclass(frozen=True)
class Asset:
    name: str
    state: str
    digest: str | None
    size: int
    id: int

    def checksum(self) -> str:
        if self.state != "uploaded" or not self.digest or not self.digest.startswith("sha256:"):
            raise ValueError(f"asset has no uploaded SHA-256 digest: {self.name}")
        digest = self.digest.removeprefix("sha256:")
        if not SHA256.fullmatch(digest):
            raise ValueError(f"invalid SHA-256 digest for {self.name}")
        return digest


@dataclass(frozen=True)
class Release:
    id: int
    draft: bool


class GitHub:
    def __init__(self, repo: str, tag: str, token: str):
        self.repo = repo
        self.tag = tag
        self.base = f"https://api.github.com/repos/{repo}/releases"
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Copperlace-release-workflow",
        }

    def pages(self, url: str) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            entries = request_json(f"{url}?per_page=100&page={page}", self.headers)
            yield from entries
            if len(entries) < 100:
                return
            page += 1

    def write_json(self, url: str, method: str, payload: dict[str, Any]) -> Any:
        return request_json(
            url, self.headers | {"Content-Type": "application/json"},
            method=method, body=json.dumps(payload).encode("utf-8"),
        )

    def find_draft(self) -> Release | None:
        # GitHub's REST release listing can omit drafts for workflow tokens.
        # Use the GraphQL release connection, which also exposes the numeric ID.
        owner, name = self.repo.split("/", 1)
        query = """
            query($owner: String!, $name: String!, $cursor: String) {
              repository(owner: $owner, name: $name) {
                releases(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
                  nodes { databaseId tagName isDraft }
                  pageInfo { hasNextPage endCursor }
                }
              }
            }
        """
        cursor = None
        while True:
            data = self.write_json("https://api.github.com/graphql", "POST", {
                "query": query, "variables": {"owner": owner, "name": name, "cursor": cursor}
            })
            if data.get("errors"):
                raise ValueError(f"GitHub GraphQL release lookup failed: {data['errors']}")
            connection = data["data"]["repository"]["releases"]
            for release in connection["nodes"]:
                if release["tagName"] == self.tag:
                    return Release(release["databaseId"], release["isDraft"])
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                return None
            cursor = page["endCursor"]

    def find(self, include_draft: bool = False) -> Release | None:
        try:
            data = request_json(f"{self.base}/tags/{quote(self.tag, safe='')}", self.headers)
            return Release(data["id"], data["draft"])
        except HTTPError as error:
            if error.code != 404:
                raise
        if include_draft:
            return self.find_draft()
        return None

    def assets(self, release: Release) -> dict[str, Asset]:
        assets = {}
        for data in self.pages(f"{self.base}/{release.id}/assets"):
            asset = Asset(data["name"], data["state"], data.get("digest"), data["size"], data["id"])
            if asset.name in assets:
                raise ValueError(f"duplicate GitHub asset: {asset.name}")
            assets[asset.name] = asset
        return assets

    def command(self, *args: str) -> None:
        subprocess.run(["gh", "release", *args, "--repo", self.repo], check=True, stdout=sys.stderr)

    def download(self, directory: Path, names: set[str]) -> None:
        patterns = [argument for name in sorted(names) for argument in ("--pattern", name)]
        self.command("download", self.tag, "--dir", str(directory), *patterns)

    def upload(self, release: Release, paths: list[Path]) -> None:
        for path in paths:
            url = f"https://uploads.github.com/repos/{self.repo}/releases/{release.id}/assets?name={quote(path.name, safe='')}"
            headers = self.headers | {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(path.stat().st_size),
            }
            with path.open("rb") as body:
                request_json(url, headers, timeout=120, method="POST", body=body)

    def verify_tag_exists(self) -> None:
        request_json(
            f"https://api.github.com/repos/{self.repo}/git/ref/tags/{quote(self.tag, safe='')}",
            self.headers,
        )

    def create_draft(self, notes: str) -> Release:
        self.verify_tag_exists()
        data = self.write_json(self.base, "POST", {
            "tag_name": self.tag, "name": self.tag, "body": notes, "draft": True,
        })
        if not data["draft"] or data["tag_name"] != self.tag:
            raise ValueError("GitHub did not create the requested draft release")
        return Release(data["id"], True)

    def publish(self, release: Release) -> Release:
        self.verify_tag_exists()
        data = self.write_json(f"{self.base}/{release.id}", "PATCH", {
            "tag_name": self.tag, "draft": False,
        })
        if data["draft"] or data["tag_name"] != self.tag or data["id"] != release.id:
            raise ValueError("GitHub did not publish the requested release")
        return Release(data["id"], False)

    def delete_empty_asset(self, asset: Asset) -> None:
        if asset.state != "starter" or asset.size != 0:
            raise ValueError(f"refusing to delete non-empty release asset: {asset.name}")
        request_json(f"{self.base}/assets/{asset.id}", self.headers, method="DELETE")


def download_manifest(github: GitHub, assets: dict[str, Asset], directory: Path, version: str) -> dict[str, str]:
    if MANIFEST not in assets:
        raise ValueError("release has no SHA256SUMS")
    github.download(directory, {MANIFEST})
    path = directory / MANIFEST
    if sha256(path) != assets[MANIFEST].checksum():
        raise ValueError("GitHub SHA256SUMS digest mismatch")
    return read_manifest(path, version)


def canonical_manifest(github: GitHub, release: Release, directory: Path, version: str) -> dict[str, str]:
    if release.draft:
        raise ValueError("GitHub release is still a draft")
    assets = github.assets(release)
    entries = download_manifest(github, assets, directory, version)
    require_complete(entries, {name: asset.checksum() for name, asset in assets.items() if name != MANIFEST})
    return entries


def needs_build(github: GitHub, version: str) -> bool:
    release = github.find()
    if release is None or release.draft:
        return True
    with tempfile.TemporaryDirectory() as temp:
        canonical_manifest(github, release, Path(temp), version)
    return False


def publish_release(github: GitHub, source: Path, version: str, notes: str) -> None:
    release = github.find(include_draft=True)
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        if release is not None and not release.draft:
            canonical_manifest(github, release, directory, version)
            return
        staging = directory / "staging"
        entries = assemble(source, staging, version)
        if release is None:
            release = github.create_draft(notes)
        assets = github.assets(release)
        expected = entries | {MANIFEST: sha256(staging / MANIFEST)}
        empty = {
            name for name, asset in assets.items()
            if asset.state == "starter" and asset.size == 0 and name in expected
        }
        uploaded = {name: asset.checksum() for name, asset in assets.items() if name not in empty}
        missing = missing_files(expected, uploaded)
        if MANIFEST in missing and uploaded:
            raise ValueError("draft contains artifacts without the original SHA256SUMS")
        for name in sorted(empty):
            github.delete_empty_asset(assets[name])
        if MANIFEST in missing:
            github.upload(release, [staging / MANIFEST])
            missing.remove(MANIFEST)
        github.upload(release, [staging / name for name in sorted(missing)])
        require_complete(expected, {
            name: asset.checksum() for name, asset in github.assets(release).items()
        })
        published = github.publish(release)
        canonical_manifest(github, published, directory, version)


def python_entries(directory: Path, version: str) -> dict[str, str]:
    entries = read_manifest(directory / MANIFEST, version)
    names = select_files(set(entries), python_patterns(version))
    expected = {name: entries[name] for name in names}
    actual = {path.name: sha256(path) for path in directory.iterdir() if path.name != MANIFEST}
    require_complete(expected, actual)
    return expected


def pypi_files(version: str, timeout: float = 15) -> dict[str, str]:
    url = f"https://pypi.org/pypi/copperlace/{quote(version, safe='')}/json"
    try:
        data = request_json(url, {"User-Agent": "Copperlace-release-workflow"}, timeout)
    except HTTPError as error:
        if error.code == 404:
            return {}
        raise
    files = {}
    for entry in data["urls"]:
        name, digest = entry["filename"], entry["digests"]["sha256"]
        if name in files or not SHA256.fullmatch(digest):
            raise ValueError(f"invalid PyPI file entry: {name}")
        files[name] = digest
    return files


def prepare_pypi(github: GitHub, version: str, originals: Path, pending: Path) -> int:
    release = github.find()
    if release is None:
        raise ValueError("GitHub release could not be found")
    originals.mkdir()
    entries = canonical_manifest(github, release, originals, version)
    github.download(originals, select_files(set(entries), python_patterns(version)))
    expected = python_entries(originals, version)
    missing = missing_files(expected, pypi_files(version))
    pending.mkdir()
    for name in sorted(missing):
        shutil.copy2(originals / name, pending / name)
    return len(missing)


def verify_pypi(originals: Path, version: str, timeout: float = 120) -> None:
    expected = python_entries(originals, version)
    deadline = time.monotonic() + timeout
    while True:
        try:
            request_timeout = max(0.001, min(15, deadline - time.monotonic()))
            missing = missing_files(expected, pypi_files(version, timeout=request_timeout))
            if not missing:
                print("All six PyPI distributions match the GitHub Release.")
                return
            detail = f"missing PyPI distributions: {sorted(missing)}"
        except HTTPError as error:
            if error.code != 429 and not 500 <= error.code < 600:
                raise
            detail = str(error)
        except (URLError, TimeoutError) as error:
            detail = str(error)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"PyPI verification timed out: {detail}")
        print(detail, file=sys.stderr)
        time.sleep(min(10, remaining))


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish and verify immutable Copperlace release artifacts")
    parser.add_argument("--tag", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("needs-build")
    publish = commands.add_parser("publish")
    publish.add_argument("build_artifacts", type=Path)
    prepare = commands.add_parser("prepare-pypi")
    prepare.add_argument("originals", type=Path)
    prepare.add_argument("pending", type=Path)
    verify = commands.add_parser("verify-pypi")
    verify.add_argument("originals", type=Path)
    args = parser.parse_args()
    if not args.tag.startswith("v"):
        parser.error("expected a version tag beginning with v")
    version = args.tag[1:]
    github = GitHub(os.environ["GITHUB_REPOSITORY"], args.tag, os.environ["GH_TOKEN"])
    if args.command == "needs-build":
        print(str(needs_build(github, version)).lower())
    elif args.command == "publish":
        requirement = tomllib.loads(Path("python/pyproject.toml").read_text())["project"]["requires-python"]
        notes = (
            f"Copperlace {args.tag} release artifacts.\n\n"
            f"The Python package requires Python `{requirement}`. "
            "Linux x86-64 and ARM64 wheels require glibc 2.34 or newer."
        )
        publish_release(github, args.build_artifacts, version, notes)
    elif args.command == "prepare-pypi":
        print(prepare_pypi(github, version, args.originals, args.pending))
    elif args.command == "verify-pypi":
        verify_pypi(args.originals, version)
        release = github.find()
        if release is None:
            raise ValueError("GitHub release could not be found")
        with tempfile.TemporaryDirectory() as temp:
            entries = canonical_manifest(github, release, Path(temp), version)
            require_complete(read_manifest(args.originals / MANIFEST, version), entries)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError, KeyError) as error:
        raise SystemExit(str(error)) from error
