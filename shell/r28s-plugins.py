#!/usr/bin/env python3
"""Read the existing package lists as data and select source packages for NanoPi R28S."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


LISTS = ("apk-custom-packages.sh", "custom-packages.sh")
APP_CORES = {"luci-app-" + name: name for name in ("adguardhome", "dufs", "easytier", "vlmcsd")}
HERE = Path(__file__).resolve().parent
STATE = Path(".r28s/packages.json")
EXTRA = Path("package/r28s")

# The R28S has an AIC8800D80 on SDIO. Its stock Rockchip device profile
# enables the SDIO bus but only selects the wired Ethernet driver.
WIFI_PACKAGES = frozenset({
    "kmod-aic8800-sdio", "aic8800-sdio-firmware", "kmod-cfg80211",
    "wireless-regdb", "wifi-scripts", "wpad-openssl", "iw", "iwinfo",
})

# Only copy the relevant package directories from pinned upstream projects.
# Never execute the package list, a .run installer or a prebuilt kernel module.
SOURCES = {
    "luci-app-run": ("wukongdaily/luci-app-run", "a114f683c19bcac4b8c378048e94408bed183b2f",
                     ["luci-app-run"]),
    "luci-app-partexp": ("sirpdboy/luci-app-partexp", "ef79d6b8c7f1e4d476be55dabb4c34d5b7f334c5",
                         ["luci-app-partexp"]),
    "luci-app-taskplan": ("sirpdboy/luci-app-taskplan", "babd67a496a592ad9bd625fbc08db804cff45ab9",
                          ["luci-app-taskplan"]),
    "luci-app-mosdns": ("sbwml/luci-app-mosdns", "a8a6caffe04167dbb17407a63463eb4ce7243873",
                        ["mosdns", "geo2txt", "luci-app-mosdns"]),
    "quickfile": ("sbwml/luci-app-quickfile", "9c73aa6898dcab9a2b0ec30dc889ef0bf785f017",
                  ["quickfile", "luci-app-quickfile"]),
    "easytier": ("EasyTier/luci-app-easytier", "309d79da3c7672ee7ad68e91def2393e0f19cc28",
                 ["easytier", "luci-app-easytier"]),
    "luci-app-store": ("istoreos/istore", "326d21c5a9246f7828db4314349fb2483faf10b0",
                       ["luci/taskd", "luci/luci-lib-xterm", "luci/luci-lib-taskd", "luci/luci-app-store"]),
    "quickstart": ("linkease/nas-packages", "90c875303d878e02f656a42db137b086434faeed",
                   ["network/services/quickstart"]),
    "luci-app-quickstart": ("linkease/nas-packages-luci", "4435afbf8aa87812d2383bc10893645fab87e242",
                           ["luci/luci-app-quickstart"]),
}


def read_list(text):
    """Support CUSTOM_PACKAGES="$CUSTOM_PACKAGES pkg ..." and +=, without eval."""
    wanted = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = shlex.split(line, comments=True)
        match = re.fullmatch(r"CUSTOM_PACKAGES(\+?=)(.*)", parts[0]) if len(parts) == 1 else None
        if not match:
            raise ValueError(f"第 {number} 行不符合 CUSTOM_PACKAGES 清单格式")
        op, value = match.groups()
        value, appended = re.subn(r"^\s*\$(?:CUSTOM_PACKAGES\b|\{CUSTOM_PACKAGES\})", "", value)
        if op == "=" and not appended:
            wanted.clear()
        for token in value.split():
            if not re.fullmatch(r"-?[A-Za-z0-9][A-Za-z0-9_+.-]*", token):
                raise ValueError(f"第 {number} 行包名无效，仅允许静态包名")
            wanted[token.removeprefix("-")] = not token.startswith("-")
    return wanted


def merged_request(entry):
    """Both Rockchip menus build the same R28S target with the same APK sources."""
    if entry == "none":
        return entry, {}
    if entry not in LISTS:
        raise ValueError("未知插件清单")
    # Each script can initialise its own CUSTOM_PACKAGES. Never let that
    # assignment clear packages from the other script. A minus wins across lists.
    request = {}
    for name in LISTS:
        try:
            items = read_list((HERE / name).read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise ValueError(f"{name} 第三方插件清单错误，{exc}") from exc
        for package, enabled in items.items():
            request[package] = enabled and request.get(package, True)
    return " + ".join(LISTS), request


def pin_easytier(recipe):
    # The upstream recipe uses wget at build time. Let ImmortalWrt verify
    # and cache the official AArch64 release during make download instead.
    text = recipe.read_text()
    include = "include $(INCLUDE_DIR)/package.mk"
    if text.count(include) != 1 or "$(or $(EASYTIER_VERSION),2.7.0)" not in text:
        raise RuntimeError("请核对 EasyTier 版本和下载校验值")
    text = text.replace(include, """PKG_SOURCE:=easytier-linux-aarch64-v2.7.0.zip
PKG_SOURCE_URL:=https://github.com/EasyTier/EasyTier/releases/download/v2.7.0
PKG_HASH:=8abc5d850ad140cd071475a2dd2b4b135f7e0e8b7271897f01fc08a5c0a9c1b0

""" + include)
    text, count = re.subn(r"^define Build/Prepare\n.*?^endef$", """define Build/Prepare
\tmkdir -p $(PKG_BUILD_DIR)
\tunzip -o -j $(DL_DIR)/$(PKG_SOURCE) -d $(PKG_BUILD_DIR)
endef""", text, flags=re.M | re.S)
    if count != 1 or "wget " in text:
        raise RuntimeError("EasyTier 的下载逻辑发生变化")
    recipe.write_text(text)


def fetch_source(repo, revision, folders):
    with tempfile.TemporaryDirectory() as temp:
        def git(*args):
            subprocess.run(["git", "-C", temp, *args], check=True, timeout=180)

        git("init", "-q")
        git("fetch", "-q", "--depth=1", "https://github.com/" + repo + ".git", revision)
        git("checkout", "-q", "--detach", revision)
        for folder in folders:
            if not (Path(temp) / folder / "Makefile").is_file():
                raise RuntimeError(f"{repo} 缺少 {folder}/Makefile")
        for folder in folders:
            shutil.copytree(Path(temp) / folder, EXTRA / Path(folder).name, symlinks=True)
        if "easytier" in folders:
            pin_easytier(EXTRA / "easytier" / "Makefile")
            # Make the service executable in the APK itself. The upstream
            # postinst restores a live router's backup and must not run on CI.
            app = EXTRA / "luci-app-easytier"
            (app / "root/etc/init.d/easytier").chmod(0o755)
            recipe = app / "Makefile"
            hook = "define Package/$(PKG_NAME)/postinst\n#!/bin/sh\n"
            text = recipe.read_text()
            if text.count(hook) != 1:
                raise RuntimeError("EasyTier 安装脚本已更改，请核对")
            recipe.write_text(text.replace(hook, hook + '[ -n "$${IPKG_INSTROOT}" ] && exit 0\n'))


def app_for(name):
    match = re.fullmatch(r"luci-i18n-(.+)-zh-cn", name)
    return "luci-app-" + match[1] if match else name


def app_packages(selected):
    """Require both LuCI and the daemon, including when selected via a translation."""
    apps = {app_for(pkg) for pkg in selected} & APP_CORES.keys()
    return apps | {APP_CORES[app] for app in apps}


def selection():
    """Resolve the same package names for the compiler and ImageBuilder."""
    filename, request = merged_request(os.environ["PLUGIN_LIST"])
    if os.environ.get("ENABLE_STORE") == "yes":
        request["luci-app-store"] = True

    selected = {name for name, enable in request.items() if enable}
    excluded = set(request) - selected
    skipped = {}

    def skip(names, reason):
        for name in selected.intersection(names):
            skipped[name] = reason
            selected.remove(name)

    if "luci-app-run" in selected:
        skip({"quickfile", "luci-app-quickfile", "luci-i18n-quickfile-zh-cn"},
             "与 Run 的 Web 服务冲突，保留 Run。如需 QuickFile，请在两份清单中注释 luci-app-run")
    if "luci-app-store" not in selected:
        skip({"luci-app-quickstart", "luci-i18n-quickstart-zh-cn"}, "QuickStart 依赖未启用的 iStore")
    for name in sorted(selected):
        if app_for(name) in excluded:
            skip({name}, "清单已排除对应应用")
        elif APP_CORES.get(app_for(name)) in excluded:
            skip({name}, "清单已排除对应核心")

    needed = selected | {app_for(p) for p in selected} | app_packages(selected)
    # iStore selects GNU tar with XZ support. xz depends on the xz-utils
    # menu without selecting it, so defconfig otherwise drops both apps.
    if needed & {"luci-app-store", "tar", "xz"}:
        needed.add("xz-utils")
    if "luci-app-store" in needed:
        needed.add("luci-compat")
    for name in ("quickstart", "quickfile"):
        if "luci-app-" + name in needed and name not in excluded:
            needed.add(name)
    return filename, request, selected, excluded, skipped, needed


def prepare_sdio_driver(kernel=Path("package/kernel")):
    # The cfg80211 API change is a mac80211 backport, independent of uname -r.
    cip = kernel / "mac80211/patches/subsys/606-wifi-cfg80211-add-Control-Integrity-Protocol-CIP-API.patch"
    driver = kernel / "aic8800"
    if not cip.is_file():
        return
    revision = "89f865b80f5f2ba6c0711c560e1d0191e87a1bf0"
    if f"PKG_SOURCE_VERSION:={revision}" not in (driver / "Makefile").read_text().splitlines():
        return
    patches = driver / "patches"
    source = "src/SDIO/driver_fw/driver/aic8800/aic8800_fdrv/rwnx_main.c"
    for patch in patches.glob("*.patch"):
        # Let an upstream SDIO fix take precedence over this compatibility patch.
        section = patch.read_text(errors="replace").partition("+++ b/" + source + "\n")[2]
        if "enum nl80211_key_type" in section.partition("\n--- a/")[0]:
            return
    name = "090-r28s-aic8800-sdio-cfg80211.patch"
    shutil.copyfile(HERE / name, patches / name)
    print("R28S: AIC8800 SDIO 适配 cfg80211 key_type 回移补丁", flush=True)


def configure():
    filename, request, selected, excluded, skipped, needed = selection()
    prepare_sdio_driver()
    pins = {}
    for trigger, (repo, revision, folders) in SOURCES.items():
        if trigger not in needed:
            continue
        print(f"R28S: {repo}@{revision}", flush=True)
        fetch_source(repo, revision, folders)
        pins[repo] = revision
        if trigger == "luci-app-mosdns":
            # The LuCI package installs its own init script. Use its matching
            # core recipe, not two packages owning /etc/init.d/mosdns.
            link = Path("package/feeds/packages/mosdns")
            if link.is_symlink():
                link.unlink()

    subprocess.run(["make", "prepare-tmpinfo"], check=True)
    symbols = Path("tmp/.config-package.in").read_text()
    available = set(re.findall(r"^\s*(?:menu)?config\s+PACKAGE_(\S+)", symbols, re.M))
    if "luci" not in available:
        raise RuntimeError("未能读取 LuCI 软件包索引")
    # Translation packages are hidden symbols. Enable the associated app too.
    for name in selected:
        if name.startswith("luci-i18n-") and app_for(name) not in available:
            theme = app_for(name).replace("luci-app-", "luci-theme-", 1)
            if theme in available and theme not in excluded:
                needed.add(theme)
    for name in selected - available:
        skipped[name] = "当前源码和已接入的第三方源中没有这个包名"

    seed = Path(".config").read_text().splitlines()
    protected = {"luci", "luci-i18n-base-zh-cn", "kmod-r8169", "luci-app-dockerman"}
    disable = (excluded & available) - protected - WIFI_PACKAGES
    enable = ((needed & available) - excluded) | WIFI_PACKAGES
    # The board routes Bluetooth over UART, not over the Wi-Fi SDIO link.
    seed.append("# CONFIG_AIC8800_SDIO_BT_SUPPORT is not set")
    if "luci-app-quickfile" in enable:
        # QuickFile needs Nginx instead of the normal uHTTPd collection.
        disable.add("luci")
        enable.add("luci-nginx")
    if enable & {"dae", "daed", "luci-app-dae", "luci-app-daed"}:
        seed += ["CONFIG_KERNEL_DEBUG_INFO=y", "# CONFIG_KERNEL_DEBUG_INFO_REDUCED is not set",
                 "CONFIG_KERNEL_DEBUG_INFO_BTF=y", "CONFIG_KERNEL_BPF_EVENTS=y",
                 "CONFIG_BPF_TOOLCHAIN_HOST=y", 'CONFIG_BPF_TOOLCHAIN_HOST_PATH="/usr"']
    config = [line for line in seed if line.partition("=")[0] not in
              {"CONFIG_PACKAGE_" + p for p in enable | disable}]
    config.extend("CONFIG_PACKAGE_" + p + "=y" for p in sorted(enable - disable))
    config.extend("# CONFIG_PACKAGE_" + p + " is not set" for p in sorted(disable))
    Path(".config").write_text("\n".join(config) + "\n")
    STATE.write_text(json.dumps(dict(list=filename, request=request, skipped=skipped, sources=pins),
                                ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def report(final=False):
    data = json.loads(STATE.read_text())
    if final:
        manifests = list(Path("bin/targets/rockchip/armv8").glob("*.manifest"))
        if len(manifests) != 1:
            raise RuntimeError("未找到唯一的 R28S 固件 manifest")
        installed = {line.split()[0] for line in manifests[0].read_text().splitlines() if line.strip()}
        shutil.copyfile(manifests[0], "output/firmware.manifest")
        shutil.copyfile(STATE, "output/plugin-request.json")
    else:
        installed = set(re.findall(r"^CONFIG_PACKAGE_(\S+)=y$", Path(".config").read_text(), re.M))
    if not installed:
        raise RuntimeError("软件包清单为空，无法核验")
    if not WIFI_PACKAGES <= installed:
        raise RuntimeError("R28S 板载 Wi-Fi 缺包 " + ", ".join(sorted(WIFI_PACKAGES - installed)))
    print("R28S Wi-Fi · AIC8800D80 SDIO ·", " ".join(sorted(WIFI_PACKAGES)))

    requested = {pkg for pkg, on in data["request"].items() if on} - set(data["skipped"])
    missing = app_packages(requested) - installed
    if missing:
        raise RuntimeError("R28S 插件缺少应用或核心 " + ", ".join(sorted(missing)))

    if not final and data["request"].get("luci-app-store"):
        chain = ["xz-utils", "xz", "tar", "luci-compat", "luci-app-store", "quickstart", "luci-app-quickstart"]
        print("iStore 配置:", " ".join(f"{p}={'y' if p in installed else 'n'}" for p in chain))
        missing = {"luci-app-store", "luci-app-quickstart"} - installed
        if missing:
            current = ""
            for line in Path("tmp/.config-package.in").read_text().splitlines():
                match = re.match(r"\s*(?:menu)?config\s+(\S+)", line)
                if match:
                    current = match[1].removeprefix("PACKAGE_")
                if current in missing and line.strip().startswith("depends on"):
                    print(current, line.strip())

    ok, issues = [], []
    for name, expected in data["request"].items():
        if (name in installed) == expected:
            if expected:
                ok.append(name)
            continue
        reason = data["skipped"].get(name, "未写入镜像" if final else "依赖或目标平台限制")
        if not expected:
            reason = "仍被系统或其他软件包依赖"
        issues.append(f"- {name} — {reason}")
        if not final or name not in data["skipped"]:
            print(f"::warning title=R28S 插件::{name} — {reason}")
    title = "实际装入固件" if final else "配置已选中（待编译）"
    summary = [f"### R28S 插件 · {data['list']}", "", f"{title} {len(ok)} 个包名", "",
               ", ".join(ok) or "无额外软件包", ""]
    if issues:
        summary += ["**跳过或与清单不一致**", "", *issues, ""]
    content = "\n".join(summary) + "\n"
    print(content)
    if final:
        Path("output/plugins.md").write_text(content)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary_file:
            summary_file.write(content)


if __name__ == "__main__":
    if sys.argv[1:] == ["configure"]:
        configure()
    elif sys.argv[1:] == ["check"]:
        report()
    elif sys.argv[1:] == ["report"]:
        report(final=True)
    else:
        raise SystemExit("Usage: r28s-plugins.py configure|check|report")
