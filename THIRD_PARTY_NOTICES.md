# 第三方材料说明

## 遥控器产品图

`atvmic/chromecast-voice-remote.png` 取自 [VincentKingHsu/vRemoter](https://github.com/VincentKingHsu/vRemoter) 仓库的 `Resources/RemoteImages/chromecast-voice-remote.png`。

该仓库以 MIT 许可发布，Copyright (c) 2026 Sima Qingfeng。本项目仅将它作为界面中的设备示意图使用，未作修改。

图片中的 "YouTube"、"NETFLIX" 等标识为其各自权利人的商标，仅用于说明该设备上按键的实际标注。本项目与 Google、YouTube、Netflix 均无关联，也未获得其背书。

## 协议资料与参考实现

ATVV（Google Voice over BLE）的协议理解参考了以下公开资料与开源项目：

- Google Voice over BLE 规范
- [b0o/ATVVoice](https://github.com/b0o/ATVVoice)（MIT）：Linux 侧 ATVV 实现与逆向报告
- [ZXC011/sayall-linux](https://github.com/ZXC011/sayall-linux)（GPL-3.0）：小米遥控器的 Linux 实现，仅作行为对照，未复制代码
- [VincentKingHsu/vRemoter](https://github.com/VincentKingHsu/vRemoter)（MIT）：macOS 实现，HID 与 ATVV 双路处理思路参考
- [hs-ye/chromecast-voice-remote](https://github.com/hs-ye/chromecast-voice-remote)：Chromecast 遥控器在 Linux 上的链路实践

本项目代码为独立实现，未包含上述项目的源代码。

## 界面设计

界面布局与配色参考了 vRemoter 的公开源码（`DebugWindowController.swift` 中的 `ConsoleTheme`），取其配色数值与卡片布局思路，实现为 GTK3 原生控件。
