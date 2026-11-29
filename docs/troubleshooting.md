# 排障手册

按症状查表。命令都在目标机执行，`XDG_RUNTIME_DIR=/run/user/$(id -u)` 需要存在（PipeWire 和 systemd 用户服务依赖它）。

## 界面打不开，或者弹出了浏览器

```bash
ls ~/.local/share/applications/ | grep -i atvmic
grep ^Exec ~/.local/share/applications/atvmic-console.desktop
```

`Exec` 必须是 `/usr/local/bin/atvmic-ui`。如果指向 `xdg-open`，说明用的是旧入口；旧入口已被安装脚本删除，若仍存在请手动删掉，然后注销重登一次让 GNOME 刷新缓存。

手动启动（可绕过启动器缓存问题）：

```bash
export XDG_RUNTIME_DIR=/run/user/1000
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
export WAYLAND_DISPLAY=wayland-0 GDK_BACKEND=wayland
unset DISPLAY
/usr/local/bin/atvmic-ui
```

带 `DISPLAY` 会尝试走 X11，在没有 X 授权时报 `Authorization required`。

## 提示没有权限（input / uinput）

```bash
id -nG "$USER" | tr " " "\n" | grep -qx input && echo "已在 input 组" || echo "不在 input 组"
ls -l /dev/uinput
```

不在 `input` 组：

```bash
sudo usermod -aG input "$USER"      # 之后必须重新登录
```

`/dev/uinput` 没有 `input` 组的写权限时，安装脚本会写入 `/etc/udev/rules.d/90-atvmic-uinput.rules`，规则内容：

```
KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
SUBSYSTEM=="input", KERNEL=="event*", GROUP="input", MODE="0660"
```

改完执行 `sudo udevadm control --reload-rules && sudo udevadm trigger`，或重新登录。

## 按语音键没反应

```bash
systemctl --user status atvmic
journalctl --user -u atvmic -n 30 --no-pager
curl -s http://127.0.0.1:8760/api/status | python3 -m json.tool | head -30
```

对照日志：

- 没有 `已订阅`：链路没起来，看 `link.state`；多半是遥控器休眠，按一下遥控器按键唤醒
- 有 `开麦（语音键）` 但立刻 `关麦`：点按模式的回声过滤没生效，检查 `awaiting_start` 逻辑
- 有 `开麦` 但 `0 帧`：音频没进主机，见下一节

## 开麦了但没有音频（0 帧）

先确认是不是带宽问题：

```bash
sudo sh -c 'grep -H "^LE:" /sys/kernel/debug/bluetooth/hci*/features'
```

第二位字节首字节若为 `01`，说明没有 DLE，基本可以判定带宽不够，换 USB 适配器（参见 README）。

若已有 DLE 但仍 0 帧：

```bash
sudo btmon -w /tmp/atvv.btsnoop   # 按一次键后 Ctrl-C
sudo btmon -r /tmp/atvv.btsnoop | grep -A3 "Handle Value Notification" | head -20
```

- 完全没有任何通知：遥控器没推流，检查控制通道是否收到 `04 …`
- 有通知但界面显示 0 帧：守护进程读线程可能已死，重启服务

```bash
systemctl --user restart atvmic
```

## 语音软件收到的是静音

```bash
# 确认虚拟麦克风存在且是默认输入
wpctl status | grep -A3 "Sources:"
wpctl inspect @DEFAULT_AUDIO_SOURCE@ | grep node.name   # 期望 atvmic
```

不在就设默认：

```bash
id=$(wpctl status | grep -oE "[0-9]+\. atvmic" | grep -oE "^[0-9]+")
wpctl set-default "$id"
```

也可以绕过系统默认，直接在语音软件里选 `atvmic`。

## 语音软件把点按当成「长按/帮我说」

语音软件靠修饰键按住时长判断。点按模式下本项目只按下 90 ms，正常会被判为短按。若仍误判：

- 界面上把「点按时长」调小（如 60 ms）
- 或把「语音方式」切成「按住说话」

反之，若点按偶尔不灵，把时长调大到 120–180 ms。

## 遥控器频繁掉线 / 扫描把键鼠挤掉

```bash
journalctl -k -b | grep -c "Opcode 0x200c failed"
busctl get-property org.bluez /org/bluez/hci0 org.bluez.Adapter1 Discovering
```

大量 `0x200c failed`（LE Set Scan Enable 被拒）说明控制器扫描状态机卡住，通常由反复开关扫描触发。处理顺序：

1. 停止一切在扫描的客户端（`bluetoothctl scan off`、第三方面板）
2. 仍不行就重启蓝牙服务：`sudo systemctl restart bluetooth`
3. 再不行冷启动整机

日常不要在这个控制器上做持续扫描，本项目所有代码路径都不调用 StartDiscovery。

## 遥控器休眠后唤不醒

```bash
bluetoothctl info <遥控器 MAC> | grep -E "Connected|ServicesResolved"
```

`Connected: yes` 但 `ServicesResolved: no` 属半连接状态，必须断开重连：

```bash
bluetoothctl disconnect <MAC>; sleep 2; bluetoothctl connect <MAC>
```

守护进程会自动做这一步，若它没做，多半是读线程已死，重启服务即可。

## 键位图上某个键点不了 / 显示未绑定

该键码未知。点中栏对应行的「学习键码」，然后按一下遥控器上那个实体键。语音键例外——它不产生 HID 事件，永远学不到。

## 恢复出厂

界面里的「恢复默认」，或：

```bash
curl -s -X POST -H "Content-Type: application/json" -d '{}' http://127.0.0.1:8760/api/reset
```

配置被改坏也可以直接删掉，下次启动会用默认值重建：

```bash
rm ~/.config/atvmic/config.json && systemctl --user restart atvmic
```

## 卸载

```bash
systemctl --user disable --now atvmic
sudo rm -f /usr/local/bin/atvmicd /usr/local/bin/atvmic-ui
sudo rm -rf /usr/local/lib/atvmic
rm -f ~/.config/systemd/user/atvmic.service ~/.local/share/applications/atvmic-console.desktop
rm -rf ~/.config/atvmic
```

PipeWire 的 `atvmic-sink` 与 `atvmic` 会在下次登录时随模块卸载消失；需要立刻清理可以 `pactl unload-module` 对应的模块号。
