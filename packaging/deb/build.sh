#!/bin/bash
# 构建 Ubuntu/Debian 的 .deb 安装包。
# 用法：packaging/deb/build.sh [版本号]   产物：dist/atvmic_<版本>_all.deb
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PKG="$(cd "$HERE/.." && pwd)"          # packaging/
REPO="$(cd "$PKG/.." && pwd)"          # 仓库根
VERSION="${1:-1.0.0}"
OUT="$REPO/dist"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

STAGE="$WORK/atvmic"
mkdir -p "$STAGE"/{DEBIAN,usr/bin,usr/lib/atvmic,usr/lib/systemd/user,usr/lib/udev/rules.d,usr/share/applications,usr/share/doc/atvmic}

install -m 755 "$REPO/atvmic/atvmicd.py" "$STAGE/usr/bin/atvmicd"
install -m 755 "$REPO/atvmic/atvmic-ui"  "$STAGE/usr/bin/atvmic-ui"
install -m 644 "$REPO/atvmic/chromecast-voice-remote.png" "$STAGE/usr/lib/atvmic/chromecast-voice-remote.png"
install -m 644 "$PKG/common/atvmic.service"              "$STAGE/usr/lib/systemd/user/atvmic.service"
install -m 644 "$PKG/common/90-atvmic-uinput.rules"      "$STAGE/usr/lib/udev/rules.d/90-atvmic-uinput.rules"
install -m 644 "$PKG/common/atvmic-console.desktop"      "$STAGE/usr/share/applications/atvmic-console.desktop"
install -m 644 "$REPO/LICENSE"                           "$STAGE/usr/share/doc/atvmic/copyright"
install -m 644 "$REPO/README.md"                         "$STAGE/usr/share/doc/atvmic/README.md"
install -m 644 "$REPO/THIRD_PARTY_NOTICES.md"            "$STAGE/usr/share/doc/atvmic/THIRD_PARTY_NOTICES.md"

cat > "$STAGE/DEBIAN/control" <<CONTROL
Package: atvmic
Version: $VERSION
Section: sound
Priority: optional
Architecture: all
Depends: python3 (>= 3.10), python3-gi, python3-gi-cairo, python3-cairo, python3-evdev, pipewire-bin, pulseaudio-utils, bluez
Maintainer: lynch5mo <149660620+lynch5mo@users.noreply.github.com>
Homepage: https://github.com/lynch5mo/chromecast-remote-linux
Description: Chromecast 语音遥控器到 Linux 语音输入
 把 Chromecast Voice Remote（G9N9N）接成 Linux 桌面的语音输入控制器。
 守护进程把 ATVV 音频解码为 PipeWire 虚拟麦克风，并可把遥控器上的
 任意按键映射为语音触发、快捷键、命令或启动程序；附带 GTK3 配置界面。
 .
 需要一只支持数据长度扩展（DLE）的蓝牙适配器，否则带宽不足。
CONTROL

cat > "$STAGE/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
udevadm control --reload-rules >/dev/null 2>&1 || true
udevadm trigger --subsystem-match=misc >/dev/null 2>&1 || true
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
  TARGET="$SUDO_USER"
else
  TARGET=""
fi
if [ -n "$TARGET" ] && id -nG "$TARGET" | tr ' ' '\n' | grep -qx input; then :; else
  echo "提示：当前用户不在 input 组，注入按键与独占遥控器会失败。"
  echo "      sudo usermod -aG input $TARGET   （之后重新登录）"
fi
echo
echo "安装完成。启用后台服务："
echo "  systemctl --user enable --now atvmic"
echo "然后从应用列表打开「遥控器语音输入」。"
POSTINST
chmod 755 "$STAGE/DEBIAN/postinst"

cat > "$STAGE/DEBIAN/prerm" <<'PRERM'
#!/bin/sh
set -e
if command -v systemctl >/dev/null 2>&1; then
  systemctl --user stop atvmic.service >/dev/null 2>&1 || true
fi
PRERM
chmod 755 "$STAGE/DEBIAN/prerm"

mkdir -p "$OUT"
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$OUT/atvmic_${VERSION}_all.deb" >/dev/null
echo "已生成 $OUT/atvmic_${VERSION}_all.deb"
dpkg-deb -I "$OUT/atvmic_${VERSION}_all.deb" | sed -n '1,12p'
