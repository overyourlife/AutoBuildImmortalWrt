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

WIFI_FILES = [
    "squashfs-root/lib/modules/6.18.68/aic8800_bsp.ko",
    "squashfs-root/lib/modules/6.18.68/aic8800_fdrv.ko.zst",
    "squashfs-root/lib/firmware/aic8800/sdio/fmacfw_8800d80_u02.bin",
    "squashfs-root/usr/sbin/wpad",
]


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

    def test_both_menus_merge_independent_lists_and_deduplicate(self):
        helper = ib.plugins["selection"].__globals__
        apk, other = ib.plugins["LISTS"]
        with tempfile.TemporaryDirectory() as folder, patch.dict(helper, HERE=Path(folder)):
            (Path(folder) / apk).write_text(
                'CUSTOM_PACKAGES="$CUSTOM_PACKAGES bash luci-app-run luci-app-run -foo"\n'
                '#CUSTOM_PACKAGES="$CUSTOM_PACKAGES luci-app-ttyd"\n')
            (Path(folder) / other).write_text(
                'CUSTOM_PACKAGES="luci-app-run luci-app-ttyd -bash foo"\n'
                '#CUSTOM_PACKAGES="$CUSTOM_PACKAGES quickfile"\n')
            results = []
            for menu in (apk, other):
                os.environ["PLUGIN_LIST"] = menu
                missing, state = ib.resolve(self.catalog)
                self.assertFalse(missing)
                self.assertEqual(state["request"], {"bash": False, "foo": False,
                                                   "luci-app-run": True, "luci-app-ttyd": True})
                self.assertIn(apk, state["list"])
                self.assertIn(other, state["list"])
                self.assertEqual(state["packages"].count("luci-app-run"), 1)
                self.assertIn("luci-app-ttyd", state["packages"])
                self.assertIn("-bash", state["packages"])
                self.assertIn("-foo", state["packages"])
                results.append(state)
            self.assertEqual(*results)
            (Path(folder) / apk).write_text('# commented out\n')
            (Path(folder) / other).write_text('# commented out\n')
            self.assertNotIn("luci-app-run", ib.resolve(self.catalog)[1]["packages"])
            (Path(folder) / other).write_text('CUSTOM_PACKAGES="$(touch file)"\n')
            with self.assertRaisesRegex(ValueError, "custom-packages.sh"):
                ib.validate()
            os.environ["PLUGIN_LIST"] = "none"
            self.assertEqual(ib.resolve(self.catalog)[1]["request"], {})

    def test_app_and_core_required_for_both_menus(self):
        for name in ("adguardhome", "dufs", "easytier", "vlmcsd"):
            app, lang = "luci-app-" + name, "luci-i18n-" + name + "-zh-cn"
            self.catalog["packages"].append(lang)
            missing, _ = self.request(**{lang: True})
            self.assertEqual(missing, {app, name})
            self.catalog["packages"].extend([app, name])
            missing, state = self.request(**{lang: True, app: True})
            self.assertFalse(missing)
            for pkg in (lang, app, name):
                self.assertEqual(state["packages"].count(pkg), 1)
            missing, state = self.request(**{lang: True, app: True, name: False})
            self.assertFalse(missing)
            self.assertIn(app, state["skipped"])
            self.assertNotIn(lang, state["packages"])

    def test_wifi_required_even_without_custom_packages(self):
        wifi = {"kmod-aic8800-sdio", "aic8800-sdio-firmware", "kmod-cfg80211",
                "wifi-scripts", "wireless-regdb", "wpad-openssl", "iw", "iwinfo"}
        missing, state = ib.resolve(self.catalog)
        self.assertFalse(missing)
        self.assertTrue(wifi <= set(state["packages"]))
        for pkg in wifi:
            old = dict(self.catalog, packages=set(self.catalog["packages"]) - {pkg})
            self.assertEqual({pkg}, ib.resolve(old)[0])
        old = dict(self.catalog, packages=set(self.catalog["packages"]) - wifi)
        with patch.object(ib, "candidates", return_value=[("17", "R28S-IB-v1-1", old)]), \
             tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "outputs"
            os.environ["GITHUB_OUTPUT"] = str(dest)
            ib.plan()
            self.assertFalse(dest.exists())
            os.environ["BUILD_MODE"] = "fast"
            with self.assertRaises(SystemExit):
                ib.plan()

    def test_sdio_backport_only_for_affected_driver(self):
        with tempfile.TemporaryDirectory() as folder:
            kernel = Path(folder)
            prepare = ib.plugins["prepare_sdio_driver"]
            driver = kernel / "aic8800"
            patches = driver / "patches"
            patches.mkdir(parents=True)
            local = patches / "090-r28s-aic8800-sdio-cfg80211.patch"
            recipe = driver / "Makefile"
            recipe.write_text("PKG_SOURCE_VERSION:=89f865b80f5f2ba6c0711c560e1d0191e87a1bf0\n")
            prepare(kernel)
            self.assertFalse(local.exists())
            subsys = kernel / "mac80211/patches/subsys"
            subsys.mkdir(parents=True)
            (subsys / "606-wifi-cfg80211-add-Control-Integrity-Protocol-CIP-API.patch").touch()
            prepare(kernel)
            change = local.read_text()
            self.assertEqual(change.count("enum nl80211_key_type type"), 3)
            self.assertIn("type == NL80211_KEYTYPE_PAIRWISE", change)
            self.assertIn("sme->key_idx, NL80211_KEYTYPE_GROUP", change)
            local.rename(patches / "085-upstream.patch")
            prepare(kernel)
            self.assertFalse(local.exists())
            recipe.write_text("PKG_SOURCE_VERSION:=newer\n")
            (patches / "085-upstream.patch").unlink()
            prepare(kernel)
            self.assertFalse(local.exists())

    def test_wifi_source_config_and_manifest(self):
        wifi = ib.plugins["WIFI_PACKAGES"]
        cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as folder:
            try:
                os.chdir(folder)
                Path("tmp").mkdir()
                Path(".r28s").mkdir()
                Path(".config").write_text("CONFIG_PACKAGE_luci=y\n")
                Path("tmp/.config-package.in").write_text(
                    "".join(f"config PACKAGE_{p}\n" for p in sorted(wifi | {"luci"})))
                with patch.object(ib.subprocess, "run"):
                    ib.plugins["configure"]()
                cfg = Path(".config").read_text()
                for pkg in wifi:
                    self.assertIn(f"CONFIG_PACKAGE_{pkg}=y", cfg.splitlines())
                self.assertIn("# CONFIG_AIC8800_SDIO_BT_SUPPORT is not set", cfg)
                ib.TARGET.mkdir(parents=True)
                Path("output").mkdir()
                (ib.TARGET / "test.manifest").write_text("kmod-r8169 - 1\n")
                with self.assertRaisesRegex(RuntimeError, "kmod-aic8800-sdio"):
                    ib.plugins["report"](final=True)
            finally:
                os.chdir(cwd)

    def test_wifi_files(self):
        ib.verify_wifi_files("\n".join(WIFI_FILES))
        for path in WIFI_FILES:
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                ib.verify_wifi_files("\n".join(f for f in WIFI_FILES if f != path))
        with self.assertRaises(RuntimeError):
            ib.verify_wifi_files("\n".join(WIFI_FILES).replace("/sdio/", "/usb/"))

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
            with patch.object(ib.subprocess, "check_output", side_effect=[b"LAN", "\n".join(WIFI_FILES)]), \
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
