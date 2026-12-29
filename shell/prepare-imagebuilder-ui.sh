#!/usr/bin/env bash
# Only official ImageBuilder jobs run this step in their disposable checkout.
# R28S has a separate builder and reads both package lists unchanged.
set -euo pipefail
packages=$1
defaults=$2

case "$LUCI_THEME" in
  'Argon主题') theme=argon ;;  # Already included by the build scripts.
  'Carbon主题')
    theme=carbon
    echo 'CUSTOM_PACKAGES="$CUSTOM_PACKAGES luci-theme-carbon"' >> "$packages"
    ;;
  'Aurora极光主题')
    theme=aurora
    echo 'CUSTOM_PACKAGES="$CUSTOM_PACKAGES luci-theme-aurora luci-app-aurora-config luci-i18n-aurora-config-zh-cn"' >> "$packages"
    ;;
  *) echo "::error::未知 LuCI 主题"; exit 1 ;;
esac

# The fork already enables Run in both lists. Apply the menu choice once.
sed -i -E '/^[[:space:]]*CUSTOM_PACKAGES\+?=/s/[[:space:]]+luci-app-run(["[:space:]])/\1/g' "$packages"
if [[ "$ENABLE_RUNINSTALLER" == true ]]; then
  echo 'CUSTOM_PACKAGES="$CUSTOM_PACKAGES luci-app-run"' >> "$packages"
fi

mkdir -p "$defaults"
cat > "$defaults/99-theme.sh" <<EOF
#!/bin/sh
uci set luci.main.mediaurlbase=/luci-static/$theme
uci commit luci
EOF
