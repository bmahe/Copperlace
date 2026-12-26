from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import release_artifacts as releases


VERSION = "1.2.3"


def payloads() -> dict[str, bytes]:
    names = [
        f"copperlace-{VERSION}.tar.gz",
        f"copperlace-{VERSION}.tgz",
        f"copperlace-{VERSION}.tar",
        f"copperlace-api-{VERSION}.jar",
    ]
    for tag in (
        "manylinux_2_34_x86_64", "manylinux_2_34_aarch64",
        "macosx_10_13_x86_64", "macosx_11_0_arm64", "win_amd64",
    ):
        names.append(f"copperlace-{VERSION}-py3-none-{tag}.whl")
    for target, nif_target in {
        "linux-x86_64": "x86_64-linux-gnu",
        "linux-aarch64": "aarch64-linux-gnu",
        "macos-x86_64": "x86_64-apple-darwin",
        "macos-aarch64": "aarch64-apple-darwin",
        "windows-x86_64": "x86_64-windows-msvc",
    }.items():
        extension = "zip" if target.startswith("windows") else "tar.gz"
        names.extend([
            f"copperlace-{target}-{VERSION}.jar",
            f"copperlace-{VERSION}-{target}-cli.{extension}",
            f"copperlace-nif-2.17-{nif_target}-{VERSION}.tar.gz",
        ])
    return {name: name.encode() for name in names}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeGitHub:
    def __init__(self):
        self.release = None
        self.files = {}
        self.uploaded = []
        self.empty = set()
        self.fail_upload = False

    def find(self, include_draft=False):
        return self.release

    def assets(self, release):
        return {
            name: releases.Asset(
                name, "starter" if name in self.empty else "uploaded",
                None if name in self.empty else f"sha256:{digest(data)}", len(data), asset_id
            )
            for asset_id, (name, data) in enumerate(self.files.items(), start=1)
        }

    def download(self, directory, names):
        for name in names:
            (directory / name).write_bytes(self.files[name])

    def upload(self, release, paths):
        assert release == self.release and release.draft
        for path in paths:
            if path.name in self.files:
                raise AssertionError(f"attempt to overwrite {path.name}")
            self.files[path.name] = path.read_bytes()
            self.uploaded.append(path.name)
            if self.fail_upload and path.name != releases.MANIFEST:
                raise OSError("interrupted upload")

    def create_draft(self, notes):
        self.release = releases.Release(1, True)
        return self.release

    def publish(self, release):
        assert release == self.release and release.draft
        self.release = releases.Release(1, False)
        return self.release

    def delete_empty_asset(self, asset):
        assert self.release.draft and asset.name in self.empty
        self.empty.remove(asset.name)
        del self.files[asset.name]


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.builds = self.root / "builds"
        group = self.builds / "group"
        group.mkdir(parents=True)
        for name, data in payloads().items():
            (group / name).write_bytes(data)
        self.github = FakeGitHub()

    def publish(self):
        releases.publish_release(self.github, self.builds, VERSION, "release notes")

    def prepare(self, remote):
        originals = self.root / "originals"
        pending = self.root / "pending"
        with patch.object(releases, "pypi_files", return_value=remote):
            count = releases.prepare_pypi(self.github, VERSION, originals, pending)
        return count, originals, pending

    def test_new_release_and_canonical_reuse(self):
        self.assertTrue(releases.needs_build(self.github, VERSION))
        self.publish()
        self.assertFalse(self.github.release.draft)
        self.assertEqual(self.github.uploaded[0], releases.MANIFEST)
        self.assertEqual(set(self.github.files), set(payloads()) | {releases.MANIFEST})
        original_files = self.github.files.copy()
        self.assertFalse(releases.needs_build(self.github, VERSION))
        shutil.rmtree(self.builds)
        self.publish()
        self.assertEqual(self.github.files, original_files)
        self.assertEqual(len(self.github.uploaded), len(original_files))

    def test_partial_draft_resumes_and_replaces_only_empty_starter(self):
        self.github.fail_upload = True
        with self.assertRaisesRegex(OSError, "interrupted"):
            self.publish()
        self.assertTrue(self.github.release.draft)
        starter = next(name for name in payloads() if name not in self.github.files)
        self.github.files[starter] = b""
        self.github.empty.add(starter)
        manifest = self.github.files[releases.MANIFEST]
        self.github.fail_upload = False
        self.publish()
        self.assertFalse(self.github.release.draft)
        self.assertEqual(self.github.files[releases.MANIFEST], manifest)
        self.assertEqual(len(self.github.uploaded), len(self.github.files))

    def test_draft_rejects_rebuilt_artifacts(self):
        self.github.fail_upload = True
        with self.assertRaises(OSError):
            self.publish()
        path = next((self.builds / "group").iterdir())
        path.write_bytes(b"different build")
        original_files = self.github.files.copy()
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            self.publish()
        self.assertEqual(self.github.files, original_files)

    def test_missing_or_duplicate_build_fails_before_creating_release(self):
        path = next((self.builds / "group").iterdir())
        other = self.builds / "other"
        other.mkdir()
        shutil.copy2(path, other / path.name)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.publish()
        shutil.rmtree(other)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "expected exactly one"):
            self.publish()
        self.assertIsNone(self.github.release)

    def test_corrupt_or_incomplete_published_release_rejected(self):
        self.publish()
        original_manifest = self.github.files[releases.MANIFEST]
        self.github.files[releases.MANIFEST] = b"bad manifest"
        with self.assertRaisesRegex(ValueError, "invalid checksum entry"):
            releases.needs_build(self.github, VERSION)
        self.github.files[releases.MANIFEST] = original_manifest
        del self.github.files[next(iter(payloads()))]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            releases.needs_build(self.github, VERSION)

    def test_new_pypi_publication_stages_six_distributions(self):
        self.publish()
        count, originals, pending = self.prepare({})
        self.assertEqual(count, 6)
        expected = releases.python_entries(originals, VERSION)
        self.assertEqual(set(expected), {path.name for path in pending.iterdir()})

    def test_partial_pypi_publication_stages_only_missing(self):
        self.publish()
        names = releases.select_files(set(payloads()), releases.python_patterns(VERSION))
        remote = {name: digest(self.github.files[name]) for name in sorted(names)[:3]}
        count, originals, pending = self.prepare(remote)
        self.assertEqual(count, 3)
        self.assertEqual(set(names) - remote.keys(), {path.name for path in pending.iterdir()})
        self.assertEqual(len(releases.python_entries(originals, VERSION)), 6)

    def test_complete_pypi_publication_skips_upload(self):
        self.publish()
        names = releases.select_files(set(payloads()), releases.python_patterns(VERSION))
        remote = {name: digest(self.github.files[name]) for name in names}
        count, originals, pending = self.prepare(remote)
        self.assertEqual(count, 0)
        self.assertEqual(list(pending.iterdir()), [])
        with patch.object(releases, "pypi_files", return_value=remote):
            releases.verify_pypi(originals, VERSION)

    def test_pypi_hash_mismatch_and_unexpected_file_fail(self):
        self.publish()
        name = f"copperlace-{VERSION}.tar.gz"
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            self.prepare({name: "0" * 64})
        shutil.rmtree(self.root / "originals")
        with self.assertRaisesRegex(ValueError, "unexpected published files"):
            self.prepare({"unexpected.whl": "0" * 64})
        self.assertFalse((self.root / "pending").exists())

    def test_downloaded_distribution_must_match_manifest(self):
        self.publish()
        download = self.github.download

        def corrupt_download(directory, names):
            download(directory, names)
            name = f"copperlace-{VERSION}.tar.gz"
            if name in names:
                (directory / name).write_bytes(b"corrupt download")

        with patch.object(self.github, "download", side_effect=corrupt_download):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                self.prepare({})
        self.assertFalse((self.root / "pending").exists())

    def test_unexpected_release_asset_fails_canonical_validation(self):
        self.publish()
        self.github.files["unexpected.whl"] = b"extra"
        with self.assertRaisesRegex(ValueError, "unexpected published files"):
            releases.needs_build(self.github, VERSION)

    def test_verification_retries_missing_files_and_temporary_api_errors(self):
        self.publish()
        _, originals, _ = self.prepare({})
        expected = releases.python_entries(originals, VERSION)
        error = HTTPError("https://pypi.org", 503, "unavailable", None, None)
        self.addCleanup(error.close)
        with (
            patch.object(releases, "pypi_files", side_effect=[error, {}, expected]) as fetch,
            patch.object(releases.time, "sleep"),
        ):
            releases.verify_pypi(originals, VERSION)
        self.assertEqual(fetch.call_count, 3)

    def test_verification_timeout_and_mismatch(self):
        self.publish()
        _, originals, _ = self.prepare({})
        with patch.object(releases, "pypi_files", return_value={}):
            with self.assertRaisesRegex(ValueError, "timed out"):
                releases.verify_pypi(originals, VERSION, timeout=0)
        with patch.object(releases, "pypi_files", return_value={f"copperlace-{VERSION}.tar.gz": "0" * 64}):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                releases.verify_pypi(originals, VERSION)

    def test_pypi_lookup_only_treats_404_as_new(self):
        for code in (404, 403, 503):
            error = HTTPError("https://pypi.org", code, "error", None, None)
            self.addCleanup(error.close)
            with patch.object(releases, "request_json", side_effect=error):
                if code == 404:
                    self.assertEqual(releases.pypi_files(VERSION), {})
                else:
                    with self.assertRaises(HTTPError):
                        releases.pypi_files(VERSION)

    def test_github_lookup_distinguishes_missing_draft_and_api_failure(self):
        github = releases.GitHub("owner/repo", f"v{VERSION}", "token")
        missing = HTTPError("https://api.github.com", 404, "missing", None, None)
        unavailable = HTTPError("https://api.github.com", 503, "unavailable", None, None)
        self.addCleanup(missing.close)
        self.addCleanup(unavailable.close)
        with patch.object(releases, "request_json", side_effect=missing):
            self.assertIsNone(github.find())
        with patch.object(
            releases, "request_json",
            side_effect=[missing, {
                "data": {"repository": {"releases": {
                    "nodes": [{"databaseId": 7, "tagName": f"v{VERSION}", "isDraft": True}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}},
            }],
        ):
            self.assertEqual(github.find(include_draft=True), releases.Release(7, True))
        with patch.object(releases, "request_json", side_effect=unavailable):
            with self.assertRaises(HTTPError):
                github.find(include_draft=True)

    def test_create_draft_uses_id_in_creation_response(self):
        github = releases.GitHub("owner/repo", f"v{VERSION}", "token")
        with patch.object(releases, "request_json", side_effect=[
            {"ref": f"refs/tags/v{VERSION}"},
            {"id": 42, "draft": True, "tag_name": f"v{VERSION}"},
        ]) as request:
            self.assertEqual(github.create_draft("notes"), releases.Release(42, True))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.kwargs["method"], "POST")
        self.assertIn(b'"draft": true', request.call_args.kwargs["body"])

    def test_draft_lookup_paginates_and_does_not_use_rest_listing(self):
        github = releases.GitHub("owner/repo", f"v{VERSION}", "token")
        pages = [
            {"data": {"repository": {"releases": {
                "nodes": [{"databaseId": 6, "tagName": "v1.2.2", "isDraft": False}],
                "pageInfo": {"hasNextPage": True, "endCursor": "next"},
            }}}},
            {"data": {"repository": {"releases": {
                "nodes": [{"databaseId": 7, "tagName": f"v{VERSION}", "isDraft": True}],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }}}},
        ]
        with patch.object(github, "write_json", side_effect=pages) as request:
            self.assertEqual(github.find_draft(), releases.Release(7, True))
        self.assertEqual(request.call_args_list[1].args[2]["variables"]["cursor"], "next")

    def test_upload_and_publish_use_draft_numeric_id(self):
        github = releases.GitHub("owner/repo", f"v{VERSION}", "token")
        draft = releases.Release(42, True)
        path = self.root / "sample.zip"
        path.write_bytes(b"sample")
        def upload(url, headers, **kwargs):
            self.assertEqual(url, "https://uploads.github.com/repos/owner/repo/releases/42/assets?name=sample.zip")
            self.assertEqual(headers["Content-Type"], "application/octet-stream")
            self.assertEqual(headers["Content-Length"], "6")
            self.assertEqual(kwargs["method"], "POST")
            self.assertEqual(kwargs["body"].read(), b"sample")
            return {}
        with patch.object(releases, "request_json", side_effect=upload):
            github.upload(draft, [path])
        with patch.object(releases, "request_json", side_effect=[
            {"ref": f"refs/tags/v{VERSION}"},
            {"id": 42, "draft": False, "tag_name": f"v{VERSION}"},
        ]) as request:
            self.assertEqual(github.publish(draft), releases.Release(42, False))
        self.assertEqual(request.call_args.args[0], "https://api.github.com/repos/owner/repo/releases/42")
        self.assertEqual(request.call_args.kwargs["method"], "PATCH")

    def test_delete_empty_asset_uses_asset_id_and_refuses_uploaded_assets(self):
        github = releases.GitHub("owner/repo", f"v{VERSION}", "token")
        with patch.object(releases, "request_json") as request:
            github.delete_empty_asset(releases.Asset("sample.zip", "starter", None, 0, 81))
            request.assert_called_once_with(
                "https://api.github.com/repos/owner/repo/releases/assets/81",
                github.headers, method="DELETE",
            )
            with self.assertRaisesRegex(ValueError, "refusing to delete"):
                github.delete_empty_asset(releases.Asset("sample.zip", "uploaded", "sha256:" + "a" * 64, 1, 81))
            self.assertEqual(request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
