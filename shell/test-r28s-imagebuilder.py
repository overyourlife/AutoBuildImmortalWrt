"""Offline R28S planner tests. Run with python3 shell/test-r28s-imagebuilder.py."""
import gzip
import importlib.util
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("ib", Path(__file__).with_name("r28s-imagebuilder.py"))
ib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ib)


class TestImageBuilder(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, PLUGIN_LIST="none", ENABLE_STORE="no", INCLUDE_DOCKER="no",
                         ROOTFS_MIB="1024", LAN_IP="192.168.100.1", BUILD_MODE="auto")
        env.start()
        self.addCleanup(env.stop)
        self.catalog = dict(format=1, board=ib.BOARD, request={}, skipped={}, sources={},
                            run="17", revision="test", attempt="1", packages=sorted(ib.BASE | {
                                "luci", "luci-app-dockerman", "docker", "dockerd", "luci-app-store",
                                "quickstart", "luci-app-quickstart", "luci-i18n-quickstart-zh-cn",
                                "luci-compat", "xz-utils", "bash", "luci-app-run", "luci-app-ttyd",
                                "luci-i18n-ttyd-zh-cn", "luci-i18n-dockerman-zh-cn"}))

    def request(self, **packages):
        os.environ["PLUGIN_LIST"] = "apk-custom-packages.sh"
        helper = ib.plugins["selection"].__globals__
        with patch.dict(helper, read_list=lambda _: packages.copy()):
            return ib.resolve(self.catalog)

    def test_select_subset(self):
        missing, state = self.request(**{"luci-i18n-ttyd-zh-cn": True, "bash": False})
        self.assertFalse(missing)
        self.assertIn("-bash", state["packages"])
        self.assertIn("luci-app-ttyd", state["packages"])
        self.assertFalse({"docker", "dockerd", "luci-app-store", "luci-i18n-dockerman-zh-cn"} & set(state["packages"]))

    def test_options(self):
        os.environ.update(INCLUDE_DOCKER="yes", ENABLE_STORE="yes")
        missing, state = self.request(**{"luci-i18n-quickstart-zh-cn": True})
        self.assertFalse(missing)
        self.assertTrue({"luci-app-store", "luci-app-quickstart", "luci-compat",
                         "dockerd", "luci-i18n-dockerman-zh-cn"} <= set(state["packages"]))

    def test_conflict_and_new_package(self):
        missing, state = self.request(**{"luci-app-run": True, "luci-app-quickfile": True})
        self.assertFalse(missing)
        self.assertIn("luci-app-quickfile", state["skipped"])
        self.catalog["skipped"] = state["skipped"]
        self.assertIn("luci-app-quickfile", self.request(**{"luci-app-quickfile": True})[0])
        self.assertIn("new-app", self.request(**{"new-app": True})[0])

    def test_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "out"
            os.environ["GITHUB_OUTPUT"] = str(dest)
            with patch.object(ib, "candidates", return_value=[]):
                ib.plan()
                self.assertFalse(dest.exists())
                os.environ["BUILD_MODE"] = "fast"
                with self.assertRaises(SystemExit):
                    ib.plan()
            with patch.object(ib, "candidates", return_value=[("17", "R28S-IB-v1-1", self.catalog)]) as fetch:
                ib.plan()
                self.assertIn("run=17", dest.read_text())
                os.environ["BUILD_MODE"] = "rebuild"
                ib.plan()
                fetch.assert_called_once()

    def test_invalid_inputs(self):
        ib.validate()
        for key, invalid in [("LAN_IP", "8.8.8.1"), ("LAN_IP", "10.1.1.2"),
                             ("ROOTFS_MIB", "0"), ("PLUGIN_LIST", "../other")]:
            with patch.dict(os.environ, {key: invalid}), self.assertRaises(ValueError):
                ib.validate()
        with self.assertRaises(ValueError):
            ib.resolve(dict(self.catalog, board="friendlyarm_nanopi-r2s"))

    def test_reject_foreign_artifacts(self):
        src = dict(head_branch="master", id=17, repository_id=10, head_repository_id=11)
        item = dict(name="R28S-Catalog-v1-1", expired=False, workflow_run=src)
        with patch.dict(os.environ, GITHUB_REPOSITORY_ID="10"), \
             patch.object(ib, "gh_json", return_value={"artifacts": [item]}) as api:
            self.assertEqual(list(ib.candidates()), [])
            api.assert_called_once()

    def test_disk_checks(self):
        mbr = bytearray(512)
        mbr[-2:] = b"\x55\xaa"
        struct.pack_into("<II", mbr, 470, 1, 1024 * 2048)
        header = bytearray(96)
        header[:4] = b"hsqs"
        struct.pack_into("<Q", header, 40, 100)
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / "fixture.img.gz"
            image.write_bytes(gzip.compress(mbr + header + b"data"))
            with patch.object(ib.subprocess, "check_output", return_value=b"LAN"), \
                 patch.object(Path, "read_bytes", return_value=b"LAN"):
                ib.verify_disk(image)
            with patch.object(ib.subprocess, "check_output", return_value=b"wrong"), \
                 patch.object(Path, "read_bytes", return_value=b"LAN"), self.assertRaises(RuntimeError):
                ib.verify_disk(image)
            os.environ["ROOTFS_MIB"] = "2048"
            with self.assertRaises(RuntimeError):
                ib.verify_disk(image)


if __name__ == "__main__":
    unittest.main()
