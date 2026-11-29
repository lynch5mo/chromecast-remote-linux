# 测试

这套测试是开发过程中用来固定行为、防止回归的，全部在真实 Linux 环境（BlueZ + PipeWire + GTK3）里跑。macOS 上跑不了，因为缺 PyGObject 与 evdev。

## 一键复跑

在已装好依赖的目标机上准备一个免密 ssh 账号，然后：

```bash
ATVMIC_TEST_HOST=user@host bash tests/run_all.sh
# 需要指定私钥时：
ATVMIC_TEST_HOST=user@host ATVMIC_TEST_SSH_KEY=~/.ssh/id_ed25519 bash tests/run_all.sh
```

脚本会把当前源码与测试推到目标机的 `/tmp/keymap-fix`，依次跑五组，任一组失败退出码非 0。它不会改动部署文件，也不会改真实配置（每组测试各用临时 HOME）。

## 五组测试

| 文件 | 内容 | 数量 |
|---|---|---|
| `test_toggle_asserts.py` | 语音键点按状态机：按下开麦、松手补开麦、忽略自己引发的回应、再按结束 | 9 |
| `test_daemon_keymap.py` | 守护进程的按键映射、空参数校验、注入序列 | 27 |
| `test_link.py` | 双适配器选择、订阅退避与上限、半订阅 fd 泄漏 | 11 |
| `keymap_ui_test.py` | 界面交互（假后端，复用真实校验逻辑） | 46 |
| `e2e_devices.py` | 真实设备级端到端，全程不让按键落到桌面 | 11 |

## 两个 `_head` 文件

`atvmicd_head.py` 与 `atvmic-ui_head` 是某次改动前的代码快照，用于「改动前后行为是否等价」的对照断言。它们不参与产品运行，只被测试当作基线载入。

## 设备级测试的前提

- 目标机上是 GNOME Wayland 会话，且 `XDG_RUNTIME_DIR`、`DBUS_SESSION_BUS_ADDRESS`、`WAYLAND_DISPLAY`、`GDK_BACKEND=wayland` 可用，并 `unset DISPLAY`
- 当前用户在 `input` 组，可以访问 `/dev/uinput` 与 `/dev/input/*`
- 遥控器已配对（设备级测试会临时接管按键设备，结束后释放）

设备级测试会短暂独占遥控器的键盘设备，所以运行期间不要同时做别的手动测试。
