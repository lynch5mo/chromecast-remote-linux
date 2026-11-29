# 架构与数据流

## 组件

```
┌─────────────────────────────┐
│ Chromecast Voice Remote     │
│  · HID（方向键、确认、返回…）│
│  · ATVV（控制 + 16k ADPCM） │
└──────────┬──────────────────┘
           │ BLE（需支持 DLE 的控制器）
           ▼
┌─────────────────────────────────────────────┐
│ BlueZ                                        │
│  · HID 由内核 hid-generic 接管 → /dev/input │
│  · ATVV 服务由本守护进程通过 D-Bus 订阅      │
└──────────┬───────────────────┬──────────────┘
           │ evdev             │ GATT AcquireNotify
           ▼                   ▼
┌────────────────────┐  ┌──────────────────────────┐
│ atvmicd（本进程）   │  │ ATVV 音频流               │
│  · 按键动作分发     │  │  · IMA ADPCM 解码 16k     │
│  · 触发键状态机     │◄─┤  · 有界队列 + 独立写线程   │
│  · uinput 注入按键  │  └──────────────────────────┘
└───┬──────────┬─────┘
    │ uinput   │ PCM
    ▼          ▼
┌────────┐  ┌──────────────────┐
│语音软件 │  │ pw-cat           │
│（监听   │  │  → atvmic-sink   │
│ 修饰键） │  │  → atvmic (source)│
└────────┘  └──────────────────┘
```

## 进程与文件

| 路径 | 作用 |
|---|---|
| `/usr/local/bin/atvmicd` | 守护进程（Python，单文件） |
| `/usr/local/bin/atvmic-ui` | GTK3 配置界面 |
| `/usr/local/lib/atvmic/` | 程序与资源：`atvmicd.py`、`chromecast-voice-remote.png` |
| `~/.config/atvmic/config.json` | 用户配置 |
| `~/.config/systemd/user/atvmic.service` | 用户级服务，开机自启 |
| `~/.local/share/applications/atvmic-console.desktop` | 应用入口 |

## 两条触发链路

守护进程同时支持两种开麦方式，互不冲突。

### 1. 遥控器语音键（设备发起）

遥控器按下语音键时，ATVV 控制特征会主动推一条 `AUDIO_START`（`04 <reason> <codec> <stream_id>`）。守护进程收到后：

- 重置 ADPCM 解码器
- 启动 `pw-cat` 播放通道
- 按住（或点按）触发键

模式差异：

| 模式 | 开麦来源 | 触发键动作 |
|---|---|---|
| 点按（默认） | 设备 `AUDIO_START` | 点一下（默认 90 ms），语音软件按「短按」处理 |
| 按住 | 设备 `AUDIO_START` | 持续按住，松手松开 |

点按模式要解决一个时序问题：松手时遥控器会发 `AUDIO_STOP`，若此时补发 `MIC_OPEN` 让流继续，遥控器会再回一条 `AUDIO_START`，容易被误判成「又按了一次」。因此发送 `MIC_OPEN` 后有一个 1.2 秒窗口，窗口内的 `AUDIO_START` 被视为回应而忽略。

### 2. 映射键（主机发起）

把某个遥控器按键映射成「语音触发键」后，守护进程按键按下时自己发 `MIC_OPEN`（`0C 00 01`）开麦，不需要遥控器发起。

## 音频输出

- ADPCM 解码为 16 kHz 单声道 S16LE
- 解码后的 PCM 进入有界队列（64 帧），由独立线程写入 `pw-cat --playback --target atvmic-sink`
- 队列满时丢帧而不是阻塞：早期版本的同步写入会卡住 GATT 读取循环，导致「开麦了但 0 帧」
- `atvmic-sink` 是一个 null sink，通过 `module-remap-source` 暴露成名为 `atvmic` 的 Audio/Source，供任意录音程序选用

## 按键处理

守护进程独占遥控器的 HID 键盘设备（`EVIOCGRAB`），并创建一个 uinput 虚拟键盘做透传：

- 未配置的键原样转发，系统行为不变
- 配置成「禁用」的键被吞掉
- 配置成「发送快捷键」的键，按下时通过 uinput 发出组合键（组合键名在代码里的 `KEY_NAMES` 表中解析）
- 配置成「启动程序」或「执行命令」的键，按下时执行对应动作
- 配置成「语音触发键」的键走上面的主机发起链路

独占的好处是可以真正接管按键；代价是守护进程退出时依赖系统自动释放 grab，不会残留。

## 配置结构

```json
{
  "address": "",                 // 留空自动发现
  "inject_key": 97,              // 97 = KEY_RIGHTCTRL
  "gain_db": 0.0,
  "voice_mode": "toggle",        // toggle | hold
  "tap_ms": 90,
  "max_hold_s": 60,
  "sink": "atvmic-sink",
  "source": "atvmic",
  "http_port": 8760,
  "bind": "127.0.0.1",
  "mappings": { "<evdev code>": {"action": "...", "value": "...", "label": "..."} },
  "hotspots": { "<示意图键位 id>": <evdev code> }
}
```

## 本机 HTTP 接口

界面与守护进程通过 `127.0.0.1:8760` 通信。默认只绑定回环地址，且没有鉴权，因此**不要**改绑到对外地址。

如果 uinput 创建失败，守护进程会放弃独占遥控器键盘设备，退化为只监听，避免方向键、返回键全部失灵。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/status` | 链路、会话、按键、配置快照 |
| GET | `/api/apps` | 已安装桌面应用列表 |
| POST | `/api/config` | 修改触发键、增益、时长、语音方式、点按时长 |
| POST | `/api/mapping` | 设置某个键码的动作与参数 |
| POST | `/api/mapping/delete` | 移除某个键码的映射 |
| POST | `/api/hotspot/clear` | 解除示意图键位与键码的绑定 |
| POST | `/api/learn` | 进入学习模式，可指定目标键位 |
| POST | `/api/reset` | 恢复出厂默认配置 |
| POST | `/api/test` | 开麦 3 秒自检 |

## 链路恢复

- 每 2 秒检查一次 BlueZ 的设备状态（Connected / ServicesResolved）
- 半连接状态（Connected 为真但服务未解析）持续 10 秒以上时，主动断开重连一次，30 秒内最多一次
- 读线程遇到 EOF 或异常时立即释放 fd、松开触发键、回到等待状态
- 关闭 fd 必须按 `fds.keys()` 遍历；早期版本误用 `values()`（字符串），导致清理抛异常、读线程死亡而链路假活
