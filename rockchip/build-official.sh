#!/usr/bin/env bash
# 两个 Rockchip 菜单共用官方 ImageBuilder。R28S 使用单独的自建包库。
set -euo pipefail

case "$LUCI_VERSION" in
  24.10.*) config=imm.config;   script=build24.sh; packages=shell/custom-packages.sh ;;
  25.12.*) config=imm25.config; script=build25.sh; packages=shell/apk-custom-packages.sh ;;
  *) echo "::error::不支持的 Rockchip 版本"; exit 1 ;;
esac

mkdir -p custom
printf '%s\n' "$LAN_IP" > custom/custom_router_ip.txt
if [[ "$STORE" == true ]]; then
  echo 'CUSTOM_PACKAGES="$CUSTOM_PACKAGES luci-app-store"' >> "$packages"
fi
if [[ "$INCLUDE_DOCKER" == yes ]]; then
  echo 'CUSTOM_PACKAGES="$CUSTOM_PACKAGES docker"' >> "$packages"
fi

# 关闭 PPPoE 时丢弃输入。开启时仅通过环境传递，避免把账号密码拼入脚本和命令行。
PPPOE_ACCOUNT=''
PPPOE_PASSWORD=''
if [[ "$ENABLE_PPPOE" == yes ]]; then
  PPPOE_ACCOUNT=$(jq -r '.inputs.pppoe_account // ""' "$GITHUB_EVENT_PATH")
  PPPOE_PASSWORD=$(jq -r '.inputs.pppoe_password // ""' "$GITHUB_EVENT_PATH")
  if [[ -z "$PPPOE_ACCOUNT" || -z "$PPPOE_PASSWORD" ]]; then
    echo "::error::启用 PPPoE 时必须提供宽带账号和密码"
    exit 1
  fi
fi
export PPPOE_ACCOUNT PPPOE_PASSWORD
docker run --rm -i --user root \
    -v "$GITHUB_WORKSPACE/bin:/home/build/immortalwrt/bin" \
    -v "$GITHUB_WORKSPACE/files:/home/build/immortalwrt/files" \
    -v "$GITHUB_WORKSPACE/custom:/home/build/immortalwrt/files/etc/config" \
    -v "$GITHUB_WORKSPACE/arch/arch.conf:/home/build/immortalwrt/files/etc/opkg/arch.conf" \
    -v "$GITHUB_WORKSPACE/rockchip/$config:/home/build/immortalwrt/.config" \
    -v "$GITHUB_WORKSPACE/shell:/home/build/immortalwrt/shell" \
    -v "$GITHUB_WORKSPACE/rockchip/$script:/home/build/immortalwrt/build.sh" \
    -e PROFILE -e INCLUDE_DOCKER -e ROOTFS_PARTSIZE \
    -e ENABLE_PPPOE -e PPPOE_ACCOUNT -e PPPOE_PASSWORD \
    "immortalwrt/imagebuilder:rockchip-armv8-openwrt-$LUCI_VERSION" /bin/bash /home/build/immortalwrt/build.sh

cat > router-info.md <<EOF
## 📡 路由器后台信息

- ✳️ **软路由型号** $PROFILE
- 🏠 **后台地址** $LAN_IP
- 👤 **用户名** root
- 🔑 **密码** 无
- **Docker** $INCLUDE_DOCKER
EOF
