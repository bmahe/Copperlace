from __future__ import annotations

import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

from setuptools import Distribution


SETUP = Path(__file__).resolve().parents[2] / "python" / "setup.py"


class WheelTagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch("setuptools.setup"):
            cls.setup = runpy.run_path(str(SETUP))

    def get_tag(self, original_tag: str, architectures: str):
        command_type = self.setup["bdist_wheel_platform"]
        command = command_type(Distribution())
        command.bdist_dir = "wheel"
        with (
            patch.object(self.setup["bdist_wheel"], "get_tag", return_value=("cp312", "cp312", original_tag)),
            patch("subprocess.check_output", return_value=architectures) as lipo,
        ):
            tag = command.get_tag()
        return tag, lipo

    def test_intel_universal_interpreter_bundles_thin_intel_library(self):
        tag, lipo = self.get_tag("macosx_10_13_universal2", "x86_64\n")
        self.assertEqual(tag, ("py3", "none", "macosx_10_13_x86_64"))
        lipo.assert_called_once_with(["lipo", "-archs", "wheel/copperlace/native/libcopperlace.dylib"], text=True)

    def test_arm_universal_interpreter_bundles_thin_arm_library(self):
        tag, _ = self.get_tag("macosx_11_0_universal2", "arm64\n")
        self.assertEqual(tag, ("py3", "none", "macosx_11_0_arm64"))

    def test_arm_tag_requires_macos_11_or_newer(self):
        tag, _ = self.get_tag("macosx_10_13_universal2", "arm64\n")
        self.assertEqual(tag, ("py3", "none", "macosx_11_0_arm64"))
        tag, _ = self.get_tag("macosx_13_0_universal2", "arm64\n")
        self.assertEqual(tag, ("py3", "none", "macosx_13_0_arm64"))

    def test_truly_universal_library_retains_universal_tag(self):
        tag, _ = self.get_tag("macosx_10_13_universal2", "x86_64 arm64\n")
        self.assertEqual(tag, ("py3", "none", "macosx_10_13_universal2"))

    def test_linux_and_windows_tags_are_unchanged(self):
        for platform_tag in ("linux_x86_64", "win_amd64"):
            tag, lipo = self.get_tag(platform_tag, "")
            self.assertEqual(tag, ("py3", "none", platform_tag))
            lipo.assert_not_called()

    def test_unsupported_library_architecture_fails(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported macOS native library"):
            self.get_tag("macosx_10_13_universal2", "i386\n")


if __name__ == "__main__":
    unittest.main()
