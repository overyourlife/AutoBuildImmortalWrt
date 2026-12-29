#!/usr/bin/env python3
"""Match a trusted NanoPi R28S ImageBuilder, select local APKs and verify the built image."""
import gzip
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile

plugins = runpy.run_path(str(Path(__file__).with_name("r28s-plugins.py")))
BOARD = "friendlyarm_nanopi-r28s"
BASE = {"luci-i18n-base-zh-cn", "luci-theme-argon", "luci-app-diskman",
        "luci-app-filemanager", "curl", "openssh-sftp-server", "kmod-r8169"} | plugins["WIFI_PACKAGES"]
WORKFLOWS = {
    ".github/workflows/build-r28s-imagebuilder.yml",
    ".github/workflows/build-rockchip-r28s.yml",
    ".github/workflows/build-rockchip-25.12.x.yml",
    ".github/workflows/build-rockchip-immortalWrt-24.10.x.yml",
}
TARGET = Path("bin/targets/rockchip/armv8")


def validate():
    ip = ipaddress.IPv4Address(os.environ["LAN_IP"])
    nets = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if ip.packed[-1] != 1 or not any(ip in ipaddress.ip_network(net) for net in nets):
        raise ValueError("请输入末段为 1 的私有 IPv4 地址")
    if os.environ["ROOTFS_MIB"] not in {"1024", "2048", "3072", "4096"}:
        raise ValueError("根分区大小无效")
    if os.environ["INCLUDE_DOCKER"] not in {"yes", "no"} or os.environ["ENABLE_STORE"] not in {"yes", "no"}:
        raise ValueError("开关无效")
    plugins["selection"]()


def resolve(catalog):
    """The compiler's .config is an inventory, never the list to install."""
    if catalog.get("format") != 1 or catalog.get("board") != BOARD:
        raise ValueError("ImageBuilder 版本或板型不匹配")
    filename, request, selected, excluded, skipped, needed = plugins["selection"]()
    available = set(catalog["packages"])
    # Do not let an old Run/QuickFile conflict mask a newly enabled QuickFile.
    unknown = {p for p in selected - available
               if p in catalog["skipped"] and "没有这个包名" in catalog["skipped"][p]}
    for p in unknown:
        skipped[p] = catalog["skipped"][p]
    nginx = "luci-app-quickfile" in needed
    base = BASE | {"luci-nginx" if nginx else "luci"}
    if os.environ["INCLUDE_DOCKER"] == "yes":
        base.update({"docker", "dockerd", "luci-app-dockerman"})
    if "luci-app-store" in selected:
        base.update({"luci-app-store", "luci-compat"})
    if "luci-app-quickstart" in needed:
        base.update({"quickstart", "luci-app-quickstart"})
    base.update(plugins["app_packages"](selected - unknown))
    missing = (base | (selected - unknown)) - available
    for name in selected - unknown:
        app = plugins["app_for"](name)
        if app != name and app not in available:
            theme = app.replace("luci-app-", "luci-theme-", 1)
            if theme in available and theme not in excluded:
                needed.add(theme)
    add = base | ((needed & available) - excluded)
    # LuCI selects translations via Kconfig, which is not run during make image.
    translations = {"base", "firewall", "package-manager", "argon-config", "opkg", "cpufreq"}
    translations.update(p.removeprefix("luci-app-") for p in add if p.startswith("luci-app-"))
    add.update(({"luci-i18n-" + p + "-zh-cn" for p in translations} & available) - excluded)
    remove = excluded - base
    if nginx:
        remove.add("luci")
    args = sorted(add) + ["-" + p for p in sorted(remove)]
    if any(not re.fullmatch(r"-?[A-Za-z0-9][A-Za-z0-9_+.-]*", p) for p in args):
        raise ValueError("软件包参数无效")
    state = dict(list=filename, request=request, skipped=skipped, sources=catalog["sources"],
                 builder_run=catalog["run"], packages=args)
    return missing, state


def gh_json(endpoint):
    output = subprocess.check_output(["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + endpoint])
    return json.loads(output)


def candidates():
    # Only the trusted master workflows can supply executable build tools.
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    for page in range(1, 6):
        items = gh_json(f"/actions/artifacts?per_page=100&page={page}")["artifacts"]
        for item in items:
            match = re.fullmatch(r"R28S-Catalog-v1-([0-9]+)", item["name"])
            source = item.get("workflow_run") or {}
            if (not match or item["expired"] or source.get("head_branch") != "master"
                    or source.get("head_repository_id") != repo_id or source.get("repository_id") != repo_id):
                continue
            run_id = str(source["id"])
            run = gh_json("/actions/runs/" + run_id)
            if (run["path"] not in WORKFLOWS or run["event"] not in ("push", "workflow_dispatch", "schedule")
                    or run["head_sha"] != source["head_sha"] or run["head_branch"] != "master"):
                continue
            attempt = match[1]
            builder = "R28S-IB-v1-" + attempt
            artifacts = gh_json("/actions/runs/" + run_id + "/artifacts")["artifacts"]
            if not any(a["name"] == builder and not a["expired"] for a in artifacts):
                continue
            with tempfile.TemporaryDirectory() as folder:
                subprocess.run(["gh", "run", "download", run_id, "--repo", os.environ["GITHUB_REPOSITORY"],
                                "--name", item["name"], "--dir", folder], check=True)
                data = json.loads((Path(folder) / "catalog.json").read_text())
            if data.get("run") == run_id and data.get("attempt") == attempt:
                yield run_id, builder, data
        if len(items) < 100:
            break


def plan():
    validate()
    mode = os.environ["BUILD_MODE"]
    if mode not in ("auto", "fast", "rebuild"):
        raise ValueError("未知构建模式")
    if mode != "rebuild":
        for run, name, catalog in candidates():
            missing, _ = resolve(catalog)
            if not missing:
                print(f"复用 ImageBuilder #{run} ({catalog['revision']})")
                with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                    print(f"run={run}\nbuilder={name}", file=f)
                return
            print(f"#{run} 缺少 {', '.join(sorted(missing))}")
    if mode == "fast":
        raise SystemExit("::error::没有覆盖本次选包的 ImageBuilder。请用 auto 或 rebuild。")
    print("将编译 ImageBuilder 和配套 APK")


def prepare():
    # Run in a fresh, unprivileged directory without GH_TOKEN.
    catalog = json.loads(Path("bundle/catalog.json").read_text())
    validate()
    missing, state = resolve(catalog)
    if missing:
        raise RuntimeError("编译后仍缺少 " + ", ".join(sorted(missing)))
    if (catalog["run"] != os.environ["BUILDER_RUN"] or
            "R28S-IB-v1-" + catalog["attempt"] != os.environ["BUILDER_NAME"]):
        raise RuntimeError("构建编号不匹配")
    archive = Path("bundle/builder.tar.zst")
    with archive.open("rb") as fd:
        if hashlib.file_digest(fd, "sha256").hexdigest() != catalog["sha256"]:
            raise RuntimeError("ImageBuilder 校验失败")
    Path("ib").mkdir()
    subprocess.run(["tar", "--zstd", "-xf", str(archive), "--strip-components=1", "-C", "ib"], check=True)
    os.chdir("ib")
    cfg = set(Path(".config").read_text().splitlines())
    required = {"CONFIG_IB_STANDALONE=y", "CONFIG_USE_APK=y", "CONFIG_TARGET_ROOTFS_SQUASHFS=y",
                "CONFIG_TARGET_rockchip_armv8_DEVICE_" + BOARD + "=y"}
    if not required <= cfg:
        raise RuntimeError("构建器缺少 R28S 离线打包配置")
    Path(".r28s").mkdir()
    plugins["STATE"].write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    print("本次打包", " ".join(state["packages"]), flush=True)
    make = ["make", "-s", "PROFILE=" + BOARD, "PACKAGES=" + " ".join(state["packages"])]
    subprocess.run(make + ["manifest", "STRIP_ABI=1"], check=True, stdout=subprocess.DEVNULL)
    # Use this exact base-files version. Only the default for a fresh LAN changes.
    original, = Path("build_dir").glob("target-*/root-rockchip/bin/config_generate")
    src = original.read_text()
    old = 'lan) ipad=${ipaddr:-"192.168.1.1"}'
    if src.count(old) != 1:
        raise RuntimeError("默认地址逻辑已变化，请检查 config_generate")
    dest = Path("overlay/bin/config_generate")
    dest.parent.mkdir(parents=True)
    dest.write_text(src.replace(old, old.replace("192.168.1.1", os.environ["LAN_IP"])))
    dest.chmod(0o755)
    subprocess.run(make + ["image", "ROOTFS_FILESYSTEM=squashfs", "FILES=" + str(dest.parents[1].resolve()),
                           "ROOTFS_PARTSIZE=" + os.environ["ROOTFS_MIB"]], check=True)


def verify_wifi_files(listing):
    """Check the actual root filesystem, including firmware for the D80 variant."""
    paths = {line.removeprefix("squashfs-root/").lstrip("/") for line in listing.splitlines()}
    for module in ("aic8800_bsp", "aic8800_fdrv"):
        if not any(re.fullmatch(r"lib/modules/.+/" + module + r"\.ko(?:\.(?:xz|gz|zst))?", p)
                   for p in paths):
            raise RuntimeError("镜像缺少无线模块 " + module)
    for path in ("lib/firmware/aic8800/sdio/fmacfw_8800d80_u02.bin", "usr/sbin/wpad"):
        if path not in paths:
            raise RuntimeError("镜像缺少无线文件 " + path)


def verify_disk(image):
    # RK3528 Rockchip images use ptgen with a DOS partition table and two partitions.
    with gzip.open(image, "rb") as f:
        sector = f.read(512)
        start, size = struct.unpack_from("<II", sector, 446 + 16 + 8)
        if sector[510:512] != b"\x55\xaa" or not start or size != int(os.environ["ROOTFS_MIB"]) * 2048:
            raise RuntimeError("根分区大小或分区表异常")
        f.seek(start * 512)
        header = f.read(96)
        used = struct.unpack_from("<Q", header, 40)[0]
        if header[:4] != b"hsqs" or not 96 < used <= size * 512:
            raise RuntimeError("固件不是有效的 SquashFS 分区")
        with tempfile.TemporaryDirectory() as tmp:
            fs = Path(tmp) / "root.squashfs"
            fs.write_bytes(header + f.read(used - len(header)))
            actual = subprocess.check_output(["unsquashfs", "-cat", fs, "bin/config_generate"])
            if actual != Path("overlay/bin/config_generate").read_bytes():
                raise RuntimeError("镜像内的管理地址与请求不一致")
            verify_wifi_files(subprocess.check_output(["unsquashfs", "-ls", fs], text=True))


def verify():
    os.chdir("ib")
    out = Path("output")
    out.mkdir()
    image, = TARGET.glob("*-friendlyarm_nanopi-r28s-squashfs-sysupgrade.img.gz")
    subprocess.run(["staging_dir/host/bin/fwtool", "-i", out / "metadata.json", image], check=True)
    meta = json.loads((out / "metadata.json").read_text())
    if (meta["version"]["target"] != "rockchip/armv8" or
            "friendlyarm,nanopi-r28s" not in (meta.get("new_supported_devices") or meta["supported_devices"])):
        raise RuntimeError("固件型号校验失败")
    verify_disk(image)
    plugins["report"](final=True)
    installed = {l.split()[0] for l in (out / "firmware.manifest").read_text().splitlines() if l.strip()}
    state = json.loads(plugins["STATE"].read_text())
    required = {"kmod-r8169", "luci-i18n-base-zh-cn", "luci-base", "kernel"}
    required |= {p for p in state["packages"] if p.startswith(("luci-app-", "luci-i18n-"))}
    if os.environ["INCLUDE_DOCKER"] == "yes":
        required.update({"docker", "dockerd", "luci-app-dockerman"})
    if not required <= installed:
        raise RuntimeError("镜像缺包 " + ", ".join(sorted(required - installed)))
    for name in ("config.seed", "feeds.buildinfo", "catalog.json"):
        shutil.copyfile(Path("../bundle") / name, out / name)
    catalog = json.loads((out / "catalog.json").read_text())
    info = (f"NanoPi R28S · ImmortalWrt master · {catalog['revision']}\n"
            f"ImageBuilder #{catalog['run']} · {os.environ['BUILD_KIND']}\n"
            f"LAN {os.environ['LAN_IP']} · RootFS {os.environ['ROOTFS_MIB']} MiB\n"
            "Wi-Fi 6 · AIC8800D80 SDIO · 已核验驱动和芯片固件，请在 LuCI 中配置无线网络\n"
            f"Docker {'yes' if 'dockerd' in installed else 'no'} · "
            f"iStore {'yes' if 'luci-app-store' in installed else 'no'}\n")
    (out / "build.txt").write_text(info)
    shutil.copyfile(image, out / image.name)
    with image.open("rb") as f:
        (out / "SHA256SUMS").write_text(hashlib.file_digest(f, "sha256").hexdigest() + "  " + image.name + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        print("\n" + info.replace("\n", "  \n"), file=f)
    print(info)


if __name__ == "__main__":
    {"plan": plan, "prepare": prepare, "verify": verify}[sys.argv[1]]()
