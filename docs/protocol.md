# ATVV 协议实测记录

本文是该项目的实测笔记，不是规范翻译。目标是留下「在这只遥控器、这个固件上，实际发生了什么」。

被测设备：Chromecast Voice Remote（G9N9N），USB 侧 modalias `usb:v18D1p9450d011B`，固件 `011B`。

## 服务与特征

```
ab5e0001-5a21-4f05-bc7d-af01f617b664   主服务
  ab5e0002  TX       write-without-response / write    主机→遥控器
  ab5e0003  AUDIO    read + notify                    遥控器→主机（音频）
  ab5e0004  CONTROL  read + notify                    遥控器→主机（事件）
```

BlueZ 的 `Handle` 属性返回的是特征声明句柄，实际值句柄为 +1。实测 air log 里的通知落在 `0x54`（音频）与 `0x57`（控制）上，而 D-Bus 报的是 `0x53` / `0x56`。

## 能力协商

主机写 `0A 01 00 00 03 03`（GET_CAPS），遥控器在控制特征回 `0B 01 00 02 03 00 F7 01 00`：

- 版本 1.0
- 编码位图 `0x02`：只有 ADPCM 16 kHz，没有 8 kHz 可退
- 交互模式 `0x03`
- 帧长字段 `247`，等于当时的 ATT MTU

注意：`247` 是 MTU 上限而不是真实帧长。真实音频帧固定 128 字节。有开源实现按该字段做严格相等校验，结果把每一帧都丢掉、输出底噪。

## 音频帧

- 无头 IMA/DVI ADPCM，高半字节在前
- 16 kHz 单声道，128 字节 → 256 个采样
- 解码器状态跨帧保持，不应逐帧重置
- 音频会话开始时前若干帧为全零，属正常

## 控制事件

| 载荷 | 含义 |
|---|---|
| `04 <reason> <codec> <stream_id>` | AUDIO_START |
| `00 <reason>` | AUDIO_STOP，`reason=0x02` 为松键 |

实测的关键点：**按下语音键时遥控器会自己发 AUDIO_START**，不需要主机先请求。但主机也可以主动写 `0C 00 01`（MIC_OPEN）来开麦，此时遥控器同样会回一条 AUDIO_START。

这两个来源必须区分，否则点按模式会出现「一按就开、立刻又关」。实现上用「刚发过 MIC_OPEN 的 1.2 秒窗口」过滤自己引起的回应。

## 语音键不产生 HID 事件

用 evdev 监听遥控器的键盘节点，按下语音键时没有任何事件；`hidraw` 里也看不到对应上报。HID 描述符里虽然有消费类集合（report 2），但语音键并不走它。

结论：语音键只能通过 ATVV 控制通道识别，不能当作普通映射键。

## 带宽与 DLE

这是最容易踩的坑，数据见下表（同一只遥控器、同一台主机）。

| 适配器 | HCI 版本 | LE 特性 | 实测帧率 | 占实时需求 |
|---|---|---|---|---|
| Intel `8087:0a2a` | 4.2（v8） | `01 …`（仅加密） | 15–28 fps | 24%–45% |
| Realtek `0bda:8771` | 5.1（HCI 10） | `bd 5f 66 …`（含 DLE、2M PHY） | 52–58 fps（会话均值） | 83%–93% |

实时需求是 62.5 帧/秒（16 kHz × 4 bit ÷ 8 ÷ 128 字节）。

上表是整段会话的平均值。实测每次点按会话开头约有 1.7 秒收不到音频，扣掉这段后稳态接近 62.5 帧/秒。

缺少 DLE 时每个 128 字节帧要拆成 5 个 27 字节链路层分片，而连接间隔 12.5 ms、每事件通常只传 1 个分片，容量约每秒 80 个分片，只有需求的四分之一。遥控器积压到极限后会停流，甚至以 `0x3d`（MIC Failure）断开。

抓包中还能观察到：连接间隔 12.5 ms、latency 100、监督超时 6 s，这些参数由遥控器提出，与带宽问题无关。

## 复现抓包

```bash
# 抓 HCI
sudo btmon -w /tmp/atvv.btsnoop
# 转文本后统计每个 ATT 句柄的通知条数与长度
sudo btmon -r /tmp/atvv.btsnoop -t > /tmp/atvv.txt
```

判读要点：

- 音频是否连续：看音频句柄上 128 字节通知的密度
- 控制事件顺序：`04 …` 出现在按下、`00 02` 出现在松手
- 控制器能力：`LE REMOTE FEATURES` 行会列出遥控器支持的特性（这只遥控器支持 DLE 与 2M PHY，缺的是主机侧）

## 参考

- Google Voice over BLE 规范（ATVV）
- [b0o/ATVVoice](https://github.com/b0o/ATVVoice) — Linux 侧 ATVV 实现与逆向报告
- [ZXC011/sayall-linux](https://github.com/ZXC011/sayall-linux) — 小米遥控器的 Linux 实现
- [VincentKingHsu/vRemoter](https://github.com/VincentKingHsu/vRemoter) — macOS 实现，含 HID 与 ATVV 双路处理
