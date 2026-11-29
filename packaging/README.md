# 打包

三个发行包，产物输出到仓库根的 `dist/`（不入 Git，见 `.gitignore`）。

| 发行版 | 包格式 | 构建脚本 | 安装依赖来源 |
|---|---|---|---|
| Ubuntu / Debian | `.deb` | `packaging/deb/build.sh` | apt |
| Arch Linux / Omarchy | `.pkg.tar.zst` | `packaging/arch/build.sh` | pacman |
| Fedora / RHEL / openSUSE | `.rpm` | `packaging/rpm/build.sh` | dnf / zypper |

## Ubuntu

```bash
bash packaging/deb/build.sh 1.0.0
sudo apt install ./dist/atvmic_1.0.0_all.deb
systemctl --user enable --now atvmic
```

依赖：`python3`、`python3-gi`、`python3-gi-cairo`、`python3-cairo`、`python3-evdev`、`pipewire-bin`、`pulseaudio-utils`、`bluez`。

postinst 会重载 udev 规则，并在检测到当前用户不在 `input` 组时给出提示。

## Omarchy / Arch

```bash
bash packaging/arch/build.sh 1.0.0
sudo pacman -U dist/atvmic-1.0.0-1-any.pkg.tar.zst
systemctl --user enable --now atvmic
```

依赖：`python`、`python-gobject`、`python-cairo`、`python-evdev`、`pipewire`、`libpulse`、`bluez`。

构建脚本不依赖 `makepkg`，只要机器上有 `tar` 与 `zstd`，在 Ubuntu 上也能交叉构建出 Arch 包。包内不放 `.MTREE`，pacman 安装不受影响。

## Fedora / RHEL

```bash
bash packaging/rpm/build.sh 1.0.0
sudo dnf install ./dist/atvmic-1.0.0-1.noarch.rpm
systemctl --user enable --now atvmic
```

依赖：`python3`、`python3-gobject`、`python3-cairo`、`python3-evdev`、`pipewire-utils`、`pulseaudio-utils`、`bluez`、`systemd-udev`。

需要 `rpmbuild`（Ubuntu 上 `apt install rpm` 即可，能交叉构建 noarch 包）。spec 里显式定义了 `_userunitdir` 与 `_udevrulesdir`，因为部分发行版的 rpm 宏集不含 systemd 宏。

## 三个包的内容一致

```
/usr/bin/atvmicd                              守护进程
/usr/bin/atvmic-ui                            GTK3 配置界面
/usr/lib/atvmic/chromecast-voice-remote.png   遥控器示意图
/usr/lib/systemd/user/atvmic.service          用户级服务
/usr/lib/udev/rules.d/90-atvmic-uinput.rules  input 组访问 uinput
/usr/share/applications/atvmic-console.desktop 应用入口
/usr/share/doc/atvmic/                        文档与许可
```

## 与 `atvmic/install.sh` 的区别

`install.sh` 面向从源码直接试用：装到 `/usr/local`，写用户自己的 `~/.config/systemd/user`。发行包装到 `/usr`，服务单元由包管理，升级与卸载交给包管理器。

两者不要混用。如果之前用 `install.sh` 装过，先按 `docs/troubleshooting.md` 的卸载一节清理，再装包。

## 已知差异

- 包内的服务单元 `ExecStart=/usr/bin/atvmicd`；源码安装的是 `/usr/local/bin/atvmicd`
- 包不写入用户配置；首次启动时守护进程按内置默认值生成 `~/.config/atvmic/config.json`
- Omarchy 上 GNOME 特有的桌面动作（例如通过 `gdbus` 触发的系统菜单）不可用，按键映射里的「执行命令」可以自己接 `hyprctl`
