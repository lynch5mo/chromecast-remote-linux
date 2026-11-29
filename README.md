# Chromecast 遥控器 → Linux 语音输入

把一只 Chromecast Voice Remote（G9N9N，`18D1:9450`）变成 Ubuntu / GNOME 桌面的语音输入控制器：按下遥控器语音键开始录音，再按一次结束并转写，文字直接进入当前输入框。

整套东西由两部分组成：一个后台守护进程（音频 + 按键），和一个原生 GTK 界面（配置）。

![界面](screenshots/real-session-window.png)

## 它能做什么

- 遥控器语音键：点一下开始录音，再点一下结束转写（也可以切换成按住说话）
- 录音期间自动按住一个可配置的修饰键（默认右 Ctrl），用来触发任意语音输入软件的「按住说话」或「点按说话」热键
- 把遥控器的麦克风接成 PipeWire 虚拟麦克风，任何支持选择输入设备的程序都能用
- 每个按键可以单独映射：保持原样、屏蔽、当语音键、发一个快捷键、执行命令、启动程序
- 提供图形界面：遥控器示意图上点键即可配置，状态、实时电平、帧率一目了然
- 出厂默认配置可一键恢复

## 硬件与系统要求

- **一只支持 ATVV 协议的蓝牙语音遥控器**：本项目在 Google Chromecast Voice Remote（G9N9N）上实测通过
- **一只支持数据长度扩展（DLE）的蓝牙适配器**：这是硬性要求，详见下一节
- Linux + BlueZ + PipeWire（在 Ubuntu 24.04 的 GNOME Wayland 会话上验证）
- Python 3 + `python3-gi`、`python3-gi-cairo`、`python3-cairo`、`python3-evdev`、`pulseaudio-utils`
- 当前用户需要能访问 `/dev/uinput` 与 `/dev/input/*`：通常加入 `input` 组即可

```bash
sudo apt install -y python3-gi python3-gi-cairo python3-cairo python3-evdev pulseaudio-utils
sudo usermod -aG input "$USER"     # 之后需要重新登录
```

按键注入由守护进程自己通过 uinput 完成，不依赖 ydotool。

## 为什么必须用支持 DLE 的适配器

这是本项目最先踩到、也最容易被忽略的坑。

ATVV 的音频是 16 kHz、4 位 IMA ADPCM，需要每秒 8 KB。蓝牙 4.2 以后有个特性叫数据长度扩展（DLE），有了它链路层一个包能装 251 字节；没有它只能装 27 字节。

实测数据（同一只遥控器、同一台机器，只换适配器）：

| 适配器 | LE 特性 | 音帧速率 | 相对实时需求 |
|---|---|---|---|
| Intel `8087:0a2a`（主板自带，BT 4.2） | `01` — 只有加密 | 15–28 帧/秒 | 24%–45% |
| Realtek `0bda:8771`（USB，BT 5.1） | `bd 5f 66` — 含 DLE 与 2M PHY | 52–58 帧/秒（含约 1.7 s 会话间隙） | 83%–93% |

在缺 DLE 的控制器上，一个 128 字节音频帧要被拆成 5 个 27 字节分片，射频时间根本不够，遥控器积压后先停流、再掉线，表现为「说一整句话只识别出前几个字」。这不是软件能补的，换适配器才是正解。

表里的帧率是整段会话的平均值：每次点按会话开头约有 1.7 秒收不到音频，扣掉这段后稳态接近 62.5 帧/秒的实时需求。

判断方法（多适配器时按 `hciN` 分别看，注意 `0`/`1`/`2` 那个是基础特性行，要看 `LE:` 开头的行）：

```bash
# LE 特性里 bit 5（0x20）存在即有 DLE
sudo sh -c 'grep -H "^LE:" /sys/kernel/debug/bluetooth/hci*/features'
# 例：hci1/features:LE: bd 5f 66 00 ...   → bd 含 0x20，有 DLE
```

## 安装

### 发行包（推荐）

```bash
# Ubuntu / Debian
sudo apt install ./atvmic_1.0.0_all.deb

# Arch Linux / Omarchy
sudo pacman -U atvmic-1.0.0-1-any.pkg.tar.zst

# Fedora / RHEL
sudo dnf install ./atvmic-1.0.0-1.noarch.rpm

systemctl --user enable --now atvmic
```

安装包从 [Releases](https://github.com/lynch5mo/chromecast-remote-linux/releases) 下载。也可以自己构建：`packaging/deb/build.sh`、`packaging/arch/build.sh`、`packaging/rpm/build.sh`。

### 从源码

```bash
git clone https://github.com/lynch5mo/chromecast-remote-linux.git
cd chromecast-remote-linux/atvmic
sudo ./install.sh
```

`install.sh` 装到 `/usr/local`，发行包装到 `/usr`。两者不要混用，切换前先按排障手册的卸载一节清理。

安装脚本会做四件事：把程序装到 `/usr/local/{bin,lib}`、写默认配置到 `~/.config/atvmic/config.json`、注册 systemd 用户服务、在应用列表里创建「遥控器语音输入」入口。

前置：遥控器要先用 `bluetoothctl` 配对并信任，且配对发生在**支持 DLE 的那只适配器**上。

```bash
bluetoothctl
> select <适配器 MAC>          # 多适配器时先选中目标控制器
> scan on
# 按住遥控器 主页 + 返回 直到指示灯快闪
> pair <遥控器 MAC>
> trust <遥控器 MAC>
> connect <遥控器 MAC>
```

## 使用

1. 打开应用列表里的「遥控器语音输入」
2. 右栏选「语音方式」：点按开始/再点结束，或按住说话
3. 右栏选「触发键」：要和你的语音输入软件里设置的快捷键一致（默认右 Ctrl）
4. 在系统设置里把默认输入设备设成 `atvmic`，或者在语音软件里直接选它
5. 按遥控器语音键说话

按键映射：点遥控器示意图上的任意一个键，中栏对应行会选中，改「动作」即可。图上没有的键用「学习新按键」添加。

## 按键动作

| 动作 | 效果 |
|---|---|
| 透传 | 保持遥控器原本的行为 |
| 语音触发键 | 按下开始录音 / 再按结束（跟随「语音方式」设置） |
| 发送快捷键 | 发送一个组合键，例如 `ctrl+v`、`Return` |
| 执行命令 | 执行一段 shell 命令 |
| 启动程序 | 从系统已安装程序里选一个启动 |
| 禁用 | 吞掉这个键 |

## 出厂默认

- 语音键：直接说话
- 确认键：发送（回车）
- 方向键、返回、主页、静音、音量、电源：透传
- 语音触发键：右 Ctrl

界面右上角「恢复默认」可以随时回到这套配置，你自己的改动不会被默认值污染。

## 权限与安全

- 守护进程需要读取 `/dev/input/*` 并写入 `/dev/uinput`，对应 `input` 组权限
- 独占遥控器键盘设备时，若 uinput 不可用，会自动降级为「只监听不独占」，避免按键全部失灵
- 本机 HTTP 接口默认绑定 `127.0.0.1:8760`，没有对外暴露，也没有鉴权设计；不要改绑到 `0.0.0.0`，除非你已经做了访问控制

## 已知限制

- 只在一只 G9N9N（固件 modalias `011B`）上实测过。其他 ATVV 遥控器理论兼容，但按键键码、交互模式需要重新标定
- 遥控器空闲会休眠，唤醒需要按一下按键；守护进程会自动重连
- 语音键在本固件下不产生 HID 按键事件，只发 ATVV 控制消息，因此它不能作为「映射键」使用，只能作为语音触发
- 部分按键（YouTube、Netflix、信源）的键码未知，需要在界面上「学习键码」后使用
- 界面依赖 GTK3，没有 GTK4 版本
- 配置接口默认只监听 `127.0.0.1`，仅供本机界面使用；如果需要远程访问，请自行加反向代理与鉴权

## 开发与测试

源码在 `atvmic/`，测试在 `tests/`。测试需要在真实 Linux 环境（BlueZ + PipeWire + GTK3）里跑，macOS 上无法运行：

```bash
ATVMIC_TEST_HOST=user@host bash tests/run_all.sh
```

五组共 104 项：语音键状态机、守护进程映射、链路恢复、界面交互、真实设备端到端。细节见 [tests/README.md](tests/README.md)。

## 相关文档

- [架构与数据流](docs/architecture.md)
- [ATVV 协议实测记录](docs/protocol.md)
- [排障手册](docs/troubleshooting.md)

## 致谢与许可

- 遥控器产品图来自 [VincentKingHsu/vRemoter](https://github.com/VincentKingHsu/vRemoter)（MIT），界面设计语言参考了该项目
- ATVV 协议参考 Google 的 Voice over BLE 规范，以及 [b0o/ATVVoice](https://github.com/b0o/ATVVoice)、[ZXC011/sayall-linux](https://github.com/ZXC011/sayall-linux) 等开源实现的公开资料
- 本项目以 MIT 许可发布，详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
