#!/bin/bash
# 一键复跑：把 atvmic 当前源码与测试推到目标机 /tmp/keymap-fix，跑全部离线与设备级回归。
# 用法：ATVMIC_TEST_HOST=lynch5mo@192.168.10.237 bash tests/run_all.sh
# 不改部署文件、不改真实配置（测试各自用临时 HOME）；设备级测试不让任何按键落到桌面。
# 用法：tests/run_all.sh        退出码：任一组失败即非 0
set -uo pipefail
T="$(cd "$(dirname "$0")" && pwd)"
SRC="$T/../atvmic"
: "${ATVMIC_TEST_HOST:?请先设置 ATVMIC_TEST_HOST=user@host（需要免密 ssh 与免密 sudo，且目标机已装好 atvmic 的运行依赖）}"
H="$ATVMIC_TEST_HOST"
SSH=(ssh -o ConnectTimeout=8 ${ATVMIC_TEST_SSH_KEY:+-i "$ATVMIC_TEST_SSH_KEY"} "$H")
"${SSH[@]}" 'mkdir -p /tmp/keymap-fix'
scp -q ${ATVMIC_TEST_SSH_KEY:+-i "$ATVMIC_TEST_SSH_KEY"} "$SRC/atvmicd.py" "$SRC/atvmic-ui" "$SRC/chromecast-voice-remote.png" \
  "$T/atvmicd_head.py" "$T/test_daemon_keymap.py" "$T/test_toggle_asserts.py" "$T/keymap_ui_test.py" \
  "$T/e2e_devices.py" "$T/test_link.py" "$H:/tmp/keymap-fix/" || exit 2
"${SSH[@]}" 'export XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus WAYLAND_DISPLAY=wayland-0 GDK_BACKEND=wayland; unset DISPLAY
cd /tmp/keymap-fix; rc=0
for t in "test_toggle_asserts.py atvmicd.py atvmicd_head.py" "test_daemon_keymap.py atvmicd.py atvmicd_head.py" \
         "test_link.py atvmicd.py atvmicd_head.py" \
         "keymap_ui_test.py atvmic-ui atvmicd.py" "e2e_devices.py atvmicd.py atvmicd_head.py"; do
  log=$(mktemp); timeout 120 python3 $t > "$log" 2>&1; ec=$?
  echo "== $t -> exit $ec"; grep -E "^(FAIL|ERROR)|项失败|全部通过|^Ran |^OK|^FAILED" "$log"
  [ $ec -ne 0 ] && { rc=1; tail -c 3000 "$log"; }
done
rm -rf /tmp/atvmic-test-home-* /tmp/atvmic-toggle-* /tmp/atvmic-ui-test-* /tmp/atvmic-e2e-* /tmp/atvmic-link-*
exit $rc'
