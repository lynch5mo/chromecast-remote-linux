#!/bin/bash
# 构建 RPM（Fedora / RHEL / openSUSE 系）。
# 用法：packaging/rpm/build.sh [版本号]   产物：dist/atvmic-<版本>-1.noarch.rpm
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PKG="$(cd "$HERE/.." && pwd)"
REPO="$(cd "$PKG/.." && pwd)"
VERSION="${1:-1.0.0}"
OUT="$REPO/dist"
TOPDIR="$(mktemp -d)"
trap 'rm -rf "$TOPDIR"' EXIT

mkdir -p "$TOPDIR"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}

SRC="$TOPDIR/SOURCES/atvmic-$VERSION"
mkdir -p "$SRC"
cp -a "$REPO/atvmic" "$SRC/atvmic"
cp -a "$PKG/common" "$SRC/common"
cp "$REPO/LICENSE" "$REPO/README.md" "$REPO/THIRD_PARTY_NOTICES.md" "$SRC/"

tar -C "$TOPDIR/SOURCES" -czf "$TOPDIR/SOURCES/atvmic-$VERSION.tar.gz" "atvmic-$VERSION"

cat > "$TOPDIR/SPECS/atvmic.spec" <<'SPEC'
%global _userunitdir %{_prefix}/lib/systemd/user
%global _udevrulesdir /usr/lib/udev/rules.d

Name:           atvmic
Version:        __VERSION__
Release:        1%{?dist}
Summary:        Chromecast 语音遥控器到 Linux 语音输入
License:        MIT
URL:            https://github.com/lynch5mo/chromecast-remote-linux
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch
Requires:       python3
Requires:       python3-gobject
Requires:       python3-cairo
Requires:       python3-evdev
Requires:       pipewire-utils
Requires:       pulseaudio-utils
Requires:       bluez
Requires:       systemd-udev

%description
把 Chromecast Voice Remote（G9N9N）接成 Linux 桌面的语音输入控制器。
守护进程把 ATVV 音频解码为 PipeWire 虚拟麦克风，并可把遥控器上的任意按键
映射为语音触发、快捷键、命令或启动程序；附带 GTK3 配置界面。

需要一只支持数据长度扩展（DLE）的蓝牙适配器，否则带宽不足。

%prep
%setup -q

%install
install -d %{buildroot}%{_bindir}
install -d %{buildroot}%{_prefix}/lib/atvmic
install -d %{buildroot}%{_userunitdir}
install -d %{buildroot}%{_udevrulesdir}
install -d %{buildroot}%{_datadir}/applications
install -d %{buildroot}%{_datadir}/doc/atvmic

install -m 755 atvmic/atvmicd.py %{buildroot}%{_bindir}/atvmicd
install -m 755 atvmic/atvmic-ui  %{buildroot}%{_bindir}/atvmic-ui
install -m 644 atvmic/chromecast-voice-remote.png %{buildroot}%{_prefix}/lib/atvmic/chromecast-voice-remote.png
install -m 644 common/atvmic.service            %{buildroot}%{_userunitdir}/atvmic.service
install -m 644 common/90-atvmic-uinput.rules    %{buildroot}%{_udevrulesdir}/90-atvmic-uinput.rules
install -m 644 common/atvmic-console.desktop    %{buildroot}%{_datadir}/applications/atvmic-console.desktop
install -m 644 LICENSE                          %{buildroot}%{_datadir}/doc/atvmic/LICENSE
install -m 644 README.md                        %{buildroot}%{_datadir}/doc/atvmic/README.md
install -m 644 THIRD_PARTY_NOTICES.md           %{buildroot}%{_datadir}/doc/atvmic/THIRD_PARTY_NOTICES.md

%post
udevadm control --reload-rules >/dev/null 2>&1 || true
udevadm trigger --subsystem-match=misc >/dev/null 2>&1 || true
echo "安装完成。启用后台服务：systemctl --user enable --now atvmic"
echo "然后从应用列表打开「遥控器语音输入」。"

%preun
systemctl --user stop atvmic.service >/dev/null 2>&1 || true

%files
%{_bindir}/atvmicd
%{_bindir}/atvmic-ui
%{_prefix}/lib/atvmic/chromecast-voice-remote.png
%{_userunitdir}/atvmic.service
%{_udevrulesdir}/90-atvmic-uinput.rules
%{_datadir}/applications/atvmic-console.desktop
%{_datadir}/doc/atvmic/LICENSE
%{_datadir}/doc/atvmic/README.md
%{_datadir}/doc/atvmic/THIRD_PARTY_NOTICES.md

%changelog
* Sun Nov 29 2026 lynch5mo <149660620+lynch5mo@users.noreply.github.com> - __VERSION__-1
- 首个版本
SPEC

sed -i "s/__VERSION__/$VERSION/g" "$TOPDIR/SPECS/atvmic.spec"

rpmbuild --define "_topdir $TOPDIR" --define "_binary_payload w2.xzdio" \
         -bb "$TOPDIR/SPECS/atvmic.spec" >/dev/null

mkdir -p "$OUT"
RPM_PATH="$(find "$TOPDIR/RPMS" -name 'atvmic-*.rpm' | head -1)"
cp "$RPM_PATH" "$OUT/"
echo "已生成 $OUT/$(basename "$RPM_PATH")"
echo "=== 包信息 ==="
rpm -qip "$OUT/$(basename "$RPM_PATH")" 2>/dev/null | head -12 || true
echo "=== 包内文件 ==="
rpm2cpio "$OUT/$(basename "$RPM_PATH")" | cpio -t 2>/dev/null | head -15
