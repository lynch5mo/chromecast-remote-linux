#!/bin/bash
# atvmic 安装脚本：把守护进程装到 /usr/local/lib/atvmic，注册 systemd 用户服务与桌面入口。
# 用法：sudo ./install.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/usr/local/lib/atvmic
USER_NAME="${SUDO_USER:-$USER}"
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 sudo 运行：sudo $0" >&2
  exit 1
fi

echo "== 前置检查"
missing=""
for mod in gi cairo evdev; do
  su - "$USER_NAME" -c "python3 -c 'import $mod'" >/dev/null 2>&1 || missing="$missing python3-$mod"
done
if [ -n "$missing" ]; then
  echo "   缺少 Python 依赖:$missing"
  echo "   Ubuntu/Debian 请先执行："
  echo "     sudo apt install -y python3-gi python3-gi-cairo python3-evdev python3-cairo pulseaudio-utils"
  exit 1
fi
command -v pw-cat >/dev/null || { echo "   缺少 pw-cat（PipeWire 工具），请安装 pipewire-bin"; exit 1; }
command -v pactl  >/dev/null || { echo "   缺少 pactl，请安装 pulseaudio-utils"; exit 1; }
if ! id -nG "$USER_NAME" | tr " " "\n" | grep -qx input; then
  echo "   注意：用户 $USER_NAME 不在 input 组，注入按键和独占遥控器会失败"
  echo "         修复：sudo usermod -aG input $USER_NAME 然后重新登录"
fi
echo "   依赖检查完成"

echo "== 安装到 $DEST"
install -d -m 755 "$DEST"
install -m 644 "$SRC/atvmicd.py" "$DEST/atvmicd.py"
install -m 644 "$SRC/chromecast-voice-remote.png" "$DEST/chromecast-voice-remote.png"
install -m 755 "$SRC/atvmicd.py" /usr/local/bin/atvmicd
install -m 755 "$SRC/atvmic-ui" /usr/local/bin/atvmic-ui

echo "== 配置目录"
install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$USER_HOME/.config/atvmic"
if [ ! -f "$USER_HOME/.config/atvmic/config.json" ]; then
  install -m 644 -o "$USER_NAME" -g "$USER_NAME" "$SRC/config.example.json" \
    "$USER_HOME/.config/atvmic/config.json"
  echo "   已写入默认配置"
else
  echo "   已有配置，保留不动"
fi

echo "== systemd 用户服务"
su - "$USER_NAME" -c 'mkdir -p "$HOME/.config/systemd/user" "$HOME/.local/share/applications"' >/dev/null
cat > "$USER_HOME/.config/systemd/user/atvmic.service" <<UNIT
[Unit]
Description=atvmic - Chromecast 遥控器语音输入桥
After=pipewire.service bluetooth.service
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/local/bin/atvmicd
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT
chown "$USER_NAME:$USER_NAME" "$USER_HOME/.config/systemd/user/atvmic.service"

echo "== udev 规则（uinput 与 input 设备对 input 组可读写）"
cat > /etc/udev/rules.d/90-atvmic-uinput.rules <<'RULE'
KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
SUBSYSTEM=="input", KERNEL=="event*", GROUP="input", MODE="0660"
RULE
udevadm control --reload-rules >/dev/null 2>&1 || true
udevadm trigger --subsystem-match=misc >/dev/null 2>&1 || true

echo "== 桌面入口"
install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$USER_HOME/.local/share/applications"
rm -f "$USER_HOME/.local/share/applications/atvmic.desktop"
cat > "$USER_HOME/.local/share/applications/atvmic-console.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=遥控器语音输入
Comment=配置 Chromecast 遥控器到虚拟麦克风的桥接
Exec=/usr/local/bin/atvmic-ui
Icon=audio-input-microphone
Terminal=false
Categories=AudioVideo;
StartupWMClass=atvmic-ui

DESK
chown "$USER_NAME:$USER_NAME" "$USER_HOME/.local/share/applications/atvmic-console.desktop"

echo "== 启动服务"
su - "$USER_NAME" -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user daemon-reload && XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user enable --now atvmic.service'

echo
echo "完成。从应用列表打开「遥控器语音输入」，或运行 atvmic-ui"
echo "查看日志：journalctl --user -u atvmic -f"
