#!/bin/bash
# 构建 Arch Linux / Omarchy 的 .pkg.tar.zst。
# 不依赖 makepkg，在任何装有 tar + zstd 的机器上都能构建。
# 用法：packaging/arch/build.sh [版本号]   产物：dist/atvmic-<版本>-1-any.pkg.tar.zst
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PKG="$(cd "$HERE/.." && pwd)"
REPO="$(cd "$PKG/.." && pwd)"
VERSION="${1:-1.0.0}"
OUT="$REPO/dist"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

ROOT="$WORK/root"
mkdir -p "$ROOT"/usr/bin "$ROOT"/usr/lib/atvmic "$ROOT"/usr/lib/systemd/user \
         "$ROOT"/usr/lib/udev/rules.d "$ROOT"/usr/share/applications \
         "$ROOT"/usr/share/licenses/atvmic "$ROOT"/usr/share/doc/atvmic

install -m 755 "$REPO/atvmic/atvmicd.py" "$ROOT/usr/bin/atvmicd"
install -m 755 "$REPO/atvmic/atvmic-ui"  "$ROOT/usr/bin/atvmic-ui"
install -m 644 "$REPO/atvmic/chromecast-voice-remote.png" "$ROOT/usr/lib/atvmic/chromecast-voice-remote.png"
install -m 644 "$PKG/common/atvmic.service"           "$ROOT/usr/lib/systemd/user/atvmic.service"
install -m 644 "$PKG/common/90-atvmic-uinput.rules"   "$ROOT/usr/lib/udev/rules.d/90-atvmic-uinput.rules"
install -m 644 "$PKG/common/atvmic-console.desktop"   "$ROOT/usr/share/applications/atvmic-console.desktop"
install -m 644 "$REPO/LICENSE"                        "$ROOT/usr/share/licenses/atvmic/LICENSE"
install -m 644 "$REPO/README.md"                      "$ROOT/usr/share/doc/atvmic/README.md"
install -m 644 "$REPO/THIRD_PARTY_NOTICES.md"         "$ROOT/usr/share/doc/atvmic/THIRD_PARTY_NOTICES.md"

SIZE="$(du -sb "$ROOT" | cut -f1)"

cat > "$WORK/.PKGINFO" <<PKGINFO
pkgname = atvmic
pkgbase = atvmic
pkgver = ${VERSION}-1
pkgdesc = Chromecast 语音遥控器到 Linux 语音输入（ATVV 转 PipeWire 虚拟麦克风）
url = https://github.com/lynch5mo/chromecast-remote-linux
builddate = $(date +%s)
packager = lynch5mo <149660620+lynch5mo@users.noreply.github.com>
size = ${SIZE}
arch = any
license = MIT
depend = python
depend = python-gobject
depend = python-cairo
depend = python-evdev
depend = pipewire
depend = libpulse
depend = bluez
PKGINFO

cat > "$WORK/.INSTALL" <<'INSTALL'
post_install() {
  udevadm control --reload-rules >/dev/null 2>&1 || true
  udevadm trigger --subsystem-match=misc >/dev/null 2>&1 || true
  echo "安装完成。启用后台服务：systemctl --user enable --now atvmic"
  echo "然后从应用列表打开「遥控器语音输入」。"
}
post_upgrade() { post_install; }
pre_remove() {
  systemctl --user stop atvmic.service >/dev/null 2>&1 || true
}
INSTALL

mkdir -p "$OUT"
PKGFILE="$OUT/atvmic-${VERSION}-1-any.pkg.tar.zst"
( cd "$WORK" && tar --format=pax --owner=0 --group=0 --numeric-owner -cf - .PKGINFO .INSTALL -C "$ROOT" . ) \
  | zstd -q -19 -o "$PKGFILE"
echo "已生成 $PKGFILE"
echo "内容："
tar -tf "$PKGFILE" | head -20
