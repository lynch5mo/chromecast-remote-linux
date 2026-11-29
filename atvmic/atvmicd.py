#!/usr/bin/env python3
"""atvmic —— Chromecast Voice Remote (ATVV) 到 PipeWire 虚拟麦克风，带按键映射。

链路：BlueZ GATT（ATVV）收音频 → IMA ADPCM 解码 → PipeWire 虚拟麦克风；
同时独占遥控器的 HID 键盘设备，按映射决定每个按键的动作，其余透传给系统。
"""
from __future__ import annotations

import json
import os
import select
import struct
import subprocess
import sys
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import evdev
from gi.repository import Gio, GLib

HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(HOME, ".config", "atvmic")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


def _build_key_names():
    """从 evdev 反查按键名 → 键码，避免手写表出现错位。"""
    names = {}
    k_max = int(getattr(evdev.ecodes, "KEY_MAX", 767))
    for code, aliases in evdev.ecodes.KEY.items():
        if not isinstance(code, int) or not (0 < code < k_max):
            continue
        items = aliases if isinstance(aliases, (list, tuple)) else [aliases]
        for alias in items:
            if not isinstance(alias, str):
                continue
            short = alias.replace("KEY_", "").lower()
            if short:
                names.setdefault(short, code)
    extra = {
        "ctrl": names.get("leftctrl"), "control": names.get("leftctrl"),
        "lctrl": names.get("leftctrl"), "rctrl": names.get("rightctrl"),
        "alt": names.get("leftalt"), "lalt": names.get("leftalt"),
        "ralt": names.get("rightalt"), "option": names.get("leftalt"),
        "shift": names.get("leftshift"), "lshift": names.get("leftshift"),
        "rshift": names.get("rightshift"),
        "super": names.get("leftmeta"), "meta": names.get("leftmeta"),
        "win": names.get("leftmeta"), "cmd": names.get("leftmeta"),
        "return": names.get("enter"), "enter": names.get("enter"),
        "esc": names.get("escape"), "escape": names.get("escape"),
        "delete": names.get("delete"), "backspace": names.get("backspace"),
        "pageup": names.get("pageup"), "pagedown": names.get("pagedown"),
        "space": names.get("space"), "tab": names.get("tab"),
        "minus": names.get("minus"), "equal": names.get("equal"),
        "comma": names.get("comma"), "period": names.get("dot"),
        "slash": names.get("slash"), "semicolon": names.get("semicolon"),
        "apostrophe": names.get("apostrophe"), "grave": names.get("grave"),
        "backslash": names.get("backslash"),
    }
    return {k: v for k, v in {**names, **extra}.items() if v is not None}


KEY_NAMES = _build_key_names()


def parse_combo(expr):
    """把 "ctrl+shift+t" 这类写法解析成 evdev 键码列表。"""
    codes = []
    for token in str(expr or "").replace(" ", "").split("+"):
        if not token:
            continue
        code = KEY_NAMES.get(token.lower())
        if code is None and token.isdigit():
            code = int(token)
        if code is not None:
            codes.append(code)
    return codes

DEFAULTS = {
    "address": "",              # 留空表示自动发现第一台 ATVV 遥控器
    "inject_key": 97,            # 语音触发时按住的修饰键：97 = 右 Ctrl
    "gain_db": 0.0,
    "sink": "atvmic-sink",
    "source": "atvmic",
    "http_port": 8760,
    "bind": "127.0.0.1",       # 只监听本机，界面与守护进程同机通信
    "max_hold_s": 60,
    "voice_mode": "toggle",      # toggle=点按开始/再点结束；hold=按住说话
    "tap_ms": 90,                # 点按模式下触发键按住的毫秒数
    "mic_open": [12, 0, 1],
    "mic_close": [13, 0, 1],
    "mappings": {},              # "<evdev code>": {"action": "...", "value": "..."}
    "hotspots": {},              # "<hotspot id>": <evdev code>，示意图键位与键码的绑定
}

# 出厂默认：语音键直接触发语音输入（走 ATVV 控制通道，无需映射）；
# 方向键、返回、主页、音量、电源透传；中间确认键发送回车（相当于发送）
DEFAULT_MAPPINGS = {
    "103": {"action": "passthrough", "label": "方向上"},
    "108": {"action": "passthrough", "label": "方向下"},
    "105": {"action": "passthrough", "label": "方向左"},
    "106": {"action": "passthrough", "label": "方向右"},
    "353": {"action": "key", "value": "Return", "label": "确认"},
    "158": {"action": "passthrough", "label": "返回"},
    "172": {"action": "passthrough", "label": "主页"},
    "113": {"action": "passthrough", "label": "静音"},
    "115": {"action": "passthrough", "label": "音量+"},
    "114": {"action": "passthrough", "label": "音量-"},
    "116": {"action": "passthrough", "label": "电源"},
}

# 出厂默认：示意图键位与键码的绑定（语音键在这个固件上不产生事件，故不绑定）
DEFAULT_HOTSPOTS = {
    "up": 103, "down": 108, "left": 105, "right": 106, "ok": 353,
    "back": 158, "home": 172, "mute": 113,
    "volup": 115, "voldown": 114, "power": 116,
}


def default_config():
    cfg = dict(DEFAULTS)
    cfg["mappings"] = json.loads(json.dumps(DEFAULT_MAPPINGS))
    cfg["hotspots"] = dict(DEFAULT_HOTSPOTS)
    return cfg


UUID_TX = "ab5e0002"
UUID_AUDIO = "ab5e0003"
UUID_CTL = "ab5e0004"

STEP = [7,8,9,10,11,12,13,14,16,17,19,21,23,25,28,31,34,37,41,45,50,55,60,66,
        73,80,88,97,107,118,130,143,157,173,190,209,230,253,279,307,337,371,
        408,449,494,544,598,658,724,796,876,963,1060,1166,1282,1411,1552,1707,
        1878,2066,2272,2499,2749,3024,3327,3660,4026,4428,4871,5358,5894,6484,
        7132,7845,8630,9493,10442,11487,12635,13899,15289,16818,18500,20350,
        22385,24623,27086,29794,32767]
IDX = [-1,-1,-1,-1,2,4,6,8,-1,-1,-1,-1,2,4,6,8]

# 已知遥控器按键的中文名（evdev code → 标签）
KEY_LABELS = {
    103: "方向上", 108: "方向下", 105: "方向左", 106: "方向右",
    352: "确认", 353: "确认", 28: "确认",
    158: "返回", 172: "主页", 139: "菜单",
    113: "静音", 114: "音量-", 115: "音量+",
    116: "电源", 102: "电源",
    164: "播放/暂停", 165: "上一曲", 163: "下一曲", 128: "停止",
    183: "YouTube", 184: "Netflix", 587: "?",
    582: "语音键",
}


def list_apps():
    """枚举已安装的桌面应用：名称 -> 启动命令。"""
    import glob
    import re
    found = {}
    for base in ("/usr/share/applications", "/var/lib/flatpak/exports/share/applications",
                 os.path.join(HOME, ".local/share/applications")):
        for path in glob.glob(os.path.join(base, "*.desktop")):
            name = exec_line = None
            hidden = False
            try:
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    in_entry = False
                    for line in fh:
                        line = line.strip()
                        if line.startswith("["):
                            in_entry = line == "[Desktop Entry]"
                            continue
                        if not in_entry:
                            continue
                        if line.startswith("Name=") and name is None:
                            name = line[5:].strip()
                        elif line.startswith("Exec=") and exec_line is None:
                            exec_line = line[5:].strip()
                        elif line.lower().startswith("nodisplay=true"):
                            hidden = True
            except Exception:
                continue
            if not name or not exec_line or hidden:
                continue
            cmd = re.sub(r"%[fFuUdDnNickvm]", "", exec_line).strip()
            found.setdefault(name, cmd)
    return [{"name": k, "exec": v} for k, v in sorted(found.items())]


def label_for(code):
    if code in KEY_LABELS:
        return KEY_LABELS[code]
    try:
        names = evdev.ecodes.KEY.get(code)
        if isinstance(names, list) and names:
            return names[0].replace("KEY_", "")
        if isinstance(names, str):
            return names.replace("KEY_", "")
    except Exception:
        pass
    return "键 %d" % code


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def load_config():
    cfg = dict(DEFAULTS)
    raw = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
            cfg.update(raw)
    except Exception:
        pass
    if "mappings" not in raw:
        cfg["mappings"] = json.loads(json.dumps(DEFAULT_MAPPINGS))
    if "hotspots" not in raw:
        cfg["hotspots"] = dict(DEFAULT_HOTSPOTS)
    # 兼容旧配置：trigger_keys 迁移成 mappings
    old = cfg.pop("trigger_keys", None)
    if old:
        maps = dict(cfg.get("mappings") or {})
        for code in old:
            entry = dict(maps.get(str(code)) or {})
            entry["action"] = "trigger"
            maps[str(code)] = entry
        cfg["mappings"] = maps
        try:
            save_config(cfg)
        except Exception:
            pass
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)


class Decoder:
    def __init__(self):
        self.pred = 0
        self.idx = 0

    def reset(self):
        self.pred = 0
        self.idx = 0

    def decode(self, data):
        pred, idx = self.pred, self.idx
        out, append = [], None
        append = out.append
        for b in data:
            for nib in ((b >> 4) & 0x0F, b & 0x0F):
                step = STEP[idx]
                d = step >> 3
                if nib & 1: d += step >> 2
                if nib & 2: d += step >> 1
                if nib & 4: d += step
                if nib & 8: pred -= d
                else: pred += d
                if pred > 32767: pred = 32767
                elif pred < -32768: pred = -32768
                idx += IDX[nib]
                if idx < 0: idx = 0
                elif idx > 88: idx = 88
                append(pred)
        self.pred, self.idx = pred, idx
        return out


class Daemon:
    def __init__(self):
        self.cfg = load_config()
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.env = dict(os.environ)
        self.env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())


        self.lock = threading.Lock()
        self.link = {"state": "init", "adapter": "", "subscribed": False,
                     "connected": False, "resolved": False, "peer": "", "since": time.time()}
        self.session = {"active": False, "frames": 0, "peak": 0, "fps": 0.0,
                        "started": 0.0, "last": None}
        self.learn = {"on": False, "until": 0.0, "result": None, "hotspot": None}
        self.hid = {"device": "", "grabbed": False, "last_key": None}

        self.chars = {}
        self.fds = {}
        self.tx = None
        self.decoder = Decoder()
        self.player = None
        self.active = False
        self.hold_start = 0.0
        self.gain = 10 ** (float(self.cfg["gain_db"]) / 20.0)
        self.ui = None          # 透传用的 uinput
        self.injector = None
        self.half_open_since = time.time()
        self.key_learn = {"on": False, "until": 0.0, "result": None}
        self.last_recover = 0.0
        self.awaiting_start = 0.0   # 刚发过 MIC_OPEN，接下来的 AUDIO_START 是回应而不是新按键
        self.pcm_q = queue.Queue(maxsize=64)
        self.dropped = 0

    # ---------------- 配置 ----------------
    def mapping(self, code):
        return (self.cfg.get("mappings") or {}).get(str(code)) or {"action": "passthrough"}

    def is_trigger(self, code):
        return self.mapping(code).get("action") == "trigger"

    # ---------------- BlueZ ----------------
    def find_dev_path(self):
        """按配置的地址找设备；地址留空时自动发现第一台暴露 ATVV 服务的遥控器。"""
        want = str(self.cfg.get("address") or "").upper()
        try:
            om = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                        "org.bluez", "/", "org.freedesktop.DBus.ObjectManager", None)
            objects = om.call_sync("GetManagedObjects", None, Gio.DBusCallFlags.NONE,
                                   4000, None).unpack()[0]
            fallback = None
            for path, ifs in objects.items():
                dev = ifs.get("org.bluez.Device1")
                if not dev:
                    continue
                addr = str(dev.get("Address", "")).upper()
                if want and addr == want:
                    self.link["adapter"] = path.split("/dev_")[0]
                    return path
                if not want and fallback is None:
                    uuids = [str(u).lower() for u in (dev.get("UUIDs") or [])]
                    if any(u.startswith("ab5e0001") for u in uuids):
                        fallback = path
            if fallback:
                self.cfg["address"] = fallback.rsplit("dev_", 1)[-1].replace("_", ":")
                self.link["adapter"] = fallback.split("/dev_")[0]
                log("自动发现遥控器 %s" % self.cfg["address"])
                return fallback
        except Exception:
            pass
        return None

    def collect_chars(self, dev_path):
        chars = {}
        try:
            om = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                        "org.bluez", "/", "org.freedesktop.DBus.ObjectManager", None)
            for path, ifs in om.call_sync("GetManagedObjects", None, Gio.DBusCallFlags.NONE, 4000, None).unpack()[0].items():
                if not path.startswith(dev_path + "/service"):
                    continue
                ch = ifs.get("org.bluez.GattCharacteristic1")
                if not ch:
                    continue
                u = str(ch.get("UUID", "")).lower()
                for tag, want in (("tx", UUID_TX), ("audio", UUID_AUDIO), ("ctl", UUID_CTL)):
                    if u.startswith(want):
                        chars[tag] = path
        except Exception:
            return {}
        return chars

    def acquire(self, path):
        px = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                    "org.bluez", path, "org.bluez.GattCharacteristic1", None)
        _, lst = px.call_with_unix_fd_list_sync(
            "AcquireNotify", GLib.Variant("(a{sv})", ({},)),
            Gio.DBusCallFlags.NONE, 5000, Gio.UnixFDList(), None)
        return lst.get(0)

    def send_mic_open(self):
        """发开麦命令，并标记接下来 1.2 秒内的 AUDIO_START 属于回应。"""
        self.awaiting_start = time.time()
        return self.write_tx(self.cfg["mic_open"])

    def write_tx(self, packet, kind="command"):
        if self.tx is None:
            return False
        try:
            self.tx.call_sync("WriteValue",
                GLib.Variant("(aya{sv})", (bytes(packet), {"type": GLib.Variant("s", kind)})),
                Gio.DBusCallFlags.NONE, 3000, None)
            return True
        except Exception as exc:
            log("写入失败: %s" % str(exc)[:70])
            return False

    def drop_link(self, why):
        with self.lock:
            for fd in list(self.fds.keys()):
                try:
                    os.close(fd)
                except Exception:
                    pass
            self.fds = {}
            self.chars = {}
            self.tx = None
            self.link["subscribed"] = False
            self.link["state"] = why
        self.stop_session("link-down")

    def maintain_link(self):
        dev_path = self.find_dev_path()
        if not dev_path:
            with self.lock:
                self.link.update(state="absent", connected=False, resolved=False)
            return
        try:
            dev = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                         "org.bluez", dev_path, "org.bluez.Device1", None)
            c = dev.get_cached_property("Connected")
            r = dev.get_cached_property("ServicesResolved")
            connected = bool(c and c.get_boolean())
            resolved = bool(r and r.get_boolean())
        except Exception:
            connected = resolved = False
        with self.lock:
            self.link.update(connected=connected, resolved=resolved, peer=dev_path)
        if not (connected and resolved):
            if self.fds:
                self.drop_link("not-ready")
            self.link["state"] = "waiting"
            # 半连接（Connected 真、服务未解析）超过 10 秒就主动断开重连一次
            now = time.time()
            if connected and not resolved:
                if now - self.half_open_since > 10 and now - self.last_recover > 30:
                    self.last_recover = now
                    self.half_open_since = now
                    log("服务未解析超过 10 秒，尝试断开重连")
                    try:
                        dev.call_sync("Disconnect", None, Gio.DBusCallFlags.NONE, 5000, None)
                    except Exception:
                        pass
                    time.sleep(1.0)
                    try:
                        dev.call_sync("Connect", None, Gio.DBusCallFlags.NONE, 8000, None)
                    except Exception as exc:
                        log("重连失败: %s" % str(exc)[:70])
                elif now - self.half_open_since > 10:
                    pass
            else:
                self.half_open_since = now
            return
        if self.fds:
            self.link["state"] = "ready"
            return
        chars = self.collect_chars(dev_path)
        if not all(k in chars for k in ("tx", "audio", "ctl")):
            self.link["state"] = "no-atvv"
            return
        try:
            self.tx = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                             "org.bluez", chars["tx"], "org.bluez.GattCharacteristic1", None)
            cfd = self.acquire(chars["ctl"])
            afd = self.acquire(chars["audio"])
        except Exception as exc:
            log("订阅失败: %s" % str(exc)[:80])
            self.link["state"] = "subscribe-failed"
            return
        with self.lock:
            self.chars = chars
            self.fds = {cfd: "ctl", afd: "audio"}
            self.link["subscribed"] = True
            self.link["state"] = "ready"
        threading.Thread(target=self.read_loop, args=(dict(self.fds),), daemon=True).start()
        self.write_tx(bytes([0x0A, 0x01, 0x00, 0x00, 0x03, 0x03]), "request")
        log("已订阅 %s" % self.cfg["address"])

    def handle_ctl(self, data):
        """处理 ATVV 控制消息。独立成方法，便于离线回归测试。"""
        if not data:
            return
        toggle = self.cfg.get("voice_mode", "toggle") == "toggle"
        if data[0] == 0x04:
            if time.time() - self.awaiting_start < 1.2:
                # 这是我们自己发 MIC_OPEN 引起的回应，不是用户又按了一次
                return
            if self.active:
                if toggle:
                    self.stop_session("toggle")
            else:
                # 遥控器自己发起时也补一条 MIC_OPEN，保证推流不中断
                self.start_session(source="语音键")
        elif data[0] == 0x00 and self.active:
            if toggle:
                # 点按模式下，松手不代表结束：补发一次开麦让遥控器继续推流
                self.send_mic_open()
            else:
                self.stop_session("device-stop")

    def read_loop(self, fds):
        while True:
            try:
                r, _, x = select.select(list(fds), [], list(fds), 0.5)
            except Exception:
                return
            if x:
                return
            for fd in r:
                if fd not in fds:
                    continue
                try:
                    data = os.read(fd, 1024)
                except OSError:
                    return
                if not data:
                    self.drop_link("eof")
                    return
                if fds[fd] == "ctl":
                    self.handle_ctl(data)
                elif self.active:
                    self.on_audio(data)

    # ---------------- 音频会话 ----------------
    def start_session(self, source="映射键"):
        if self.active:
            return
        if not self.link.get("subscribed"):
            log("链路未就绪，忽略按键")
            return
        self.decoder.reset()
        self.active = True
        self.hold_start = time.time()
        with self.lock:
            self.session.update(active=True, frames=0, peak=0, fps=0.0, started=self.hold_start)
        self.start_player()
        self.send_mic_open()
        if self.cfg.get("voice_mode", "toggle") == "toggle":
            self.inject_tap()
        else:
            self.inject(True)
        log("开麦（%s）" % source)

    def stop_session(self, why):
        if not self.active:
            return
        self.active = False
        if why != "device-stop":
            self.write_tx(self.cfg["mic_close"])
        if self.cfg.get("voice_mode", "toggle") == "toggle":
            self.inject_tap()
        else:
            self.inject(False)
        dur = time.time() - self.hold_start
        with self.lock:
            self.session["active"] = False
            self.session["last"] = {"duration": round(dur, 2), "frames": self.session["frames"],
                                    "fps": round(self.session["fps"], 1), "reason": why,
                                    "at": time.strftime("%H:%M:%S")}
        log("关麦（%s，%.1fs，%d 帧）" % (why, dur, self.session["frames"]))

    def writer_loop(self):
        """独立的播放线程：读取队列写入 pw-cat，队列满时丢帧而不阻塞读取。"""
        while True:
            try:
                payload = self.pcm_q.get(timeout=1.0)
            except queue.Empty:
                continue
            if payload is None:
                return
            if self.player is None or self.player.poll() is not None:
                self.start_player()
            try:
                self.player.stdin.write(payload)
                self.player.stdin.flush()
            except Exception:
                self.player = None

    def on_audio(self, data):
        samples = self.decoder.decode(data)
        if not samples:
            return
        if self.gain != 1.0:
            samples = [int(s * self.gain) for s in samples]
        payload = struct.pack("<%dh" % len(samples), *samples)
        try:
            self.pcm_q.put_nowait(payload)
        except queue.Full:
            with self.lock:
                self.dropped += 1
        with self.lock:
            self.session["frames"] += 1
            peak = max(abs(s) for s in samples)
            if peak > self.session["peak"]:
                self.session["peak"] = peak
            dur = time.time() - self.hold_start
            if dur > 0:
                self.session["fps"] = self.session["frames"] / dur
        if time.time() - self.hold_start > float(self.cfg["max_hold_s"]):
            self.stop_session("max-hold")

    def start_player(self):
        if self.player is not None and self.player.poll() is None:
            return
        try:
            self.player = subprocess.Popen(
                ["pw-cat", "--playback", "--target", self.cfg["sink"], "--rate", "16000",
                 "--channels", "1", "--format", "s16", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=self.env)
        except Exception as exc:
            log("pw-cat 启动失败: %s" % exc)
            self.player = None

    def capture_loop(self):
        """学习要发送的按键：读取所有键盘设备，捕获下一个组合键。"""
        MODS = {29, 97, 42, 54, 56, 100, 125, 126}
        while True:
            time.sleep(0.3)
            if not self.key_learn.get("on"):
                continue
            if time.time() > self.key_learn.get("until", 0):
                with self.lock:
                    self.key_learn.update(on=False, result=None)
                continue
            devices = []
            for path in evdev.list_devices():
                try:
                    dev = evdev.InputDevice(path)
                except Exception:
                    continue
                name = (dev.name or "").lower()
                caps_map = dev.capabilities()
                caps = caps_map.get(evdev.ecodes.EV_KEY, [])
                # 排除鼠标、触摸板、手柄等指针设备，只要键盘
                is_pointer = bool(caps_map.get(evdev.ecodes.EV_REL) or caps_map.get(evdev.ecodes.EV_ABS))
                if (not caps or is_pointer or "atvmic" in name or "chromecast" in name
                        or "mouse" in name):
                    dev.close()
                    continue
                devices.append(dev)
            if not devices:
                time.sleep(0.5)
                continue
            held = set()
            finished = False
            try:
                while not finished and self.key_learn.get("on"):
                    r, _, _ = select.select(devices, [], [], 0.5)
                    for dev in r:
                        try:
                            for ev in dev.read():
                                if ev.type != evdev.ecodes.EV_KEY:
                                    continue
                                if ev.value == 1:
                                    if ev.code >= 0x100:
                                        # BTN_* 系列（鼠标键、手柄键）不是键盘按键
                                        continue
                                    if ev.code in MODS:
                                        held.add(ev.code)
                                        continue
                                    names = [self.name_of(c) for c in sorted(held)]
                                    names.append(self.name_of(ev.code))
                                    combo = "+".join(names)
                                    with self.lock:
                                        self.key_learn.update(on=False, result=combo)
                                    log("学习到要发送的按键: %s" % combo)
                                    finished = True
                                    break
                                elif ev.value == 0:
                                    held.discard(ev.code)
                        except Exception:
                            continue
                        if finished:
                            break
            finally:
                for dev in devices:
                    try:
                        dev.close()
                    except Exception:
                        pass

    def name_of(self, code):
        for name, value in KEY_NAMES.items():
            if value == code and "+" not in name:
                return name
        return "key%d" % code

    def ensure_injector(self):
        """建立用于注入按键的 uinput 设备（不依赖 ydotool）。"""
        if self.injector is not None:
            return self.injector
        try:
            codes = sorted(set(KEY_NAMES.values()) | {int(self.cfg.get("inject_key", 97))})
            self.injector = evdev.UInput({evdev.ecodes.EV_KEY: codes},
                                         name="atvmic Inject",
                                         vendor=0x18D1, product=0x9450, version=1)
            log("注入设备已就绪（uinput，无需 ydotool）")
        except Exception as exc:
            self.injector = None
            log("注入设备创建失败（请确认当前用户在 input 组且 /dev/uinput 可写）: %s" % str(exc)[:100])
        return self.injector

    def emit(self, codes, down):
        ui = self.ensure_injector()
        if ui is None:
            return
        try:
            for code in codes:
                ui.write(evdev.ecodes.EV_KEY, int(code), 1 if down else 0)
            ui.syn()
        except Exception as exc:
            log("注入失败: %s" % str(exc)[:80])
            self.injector = None

    def inject_tap(self):
        """短促点一下触发键，让语音软件按「短按」语义处理。"""
        code = int(self.cfg.get("inject_key", 97))
        self.emit([code], True)
        time.sleep(max(0.02, float(self.cfg.get("tap_ms", 90)) / 1000.0))
        self.emit([code], False)

    def inject(self, down):
        self.emit([int(self.cfg.get("inject_key", 97))], down)

    def send_combo(self, expr):
        """发送组合键，例如 ctrl+v、Return。"""
        codes = parse_combo(expr)
        if not codes:
            log("组合键无法解析: %r" % expr)
            return
        self.emit(codes, True)
        time.sleep(0.02)
        self.emit(list(reversed(codes)), False)

    # ---------------- 按键 ----------------
    def find_hid(self):
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
            except Exception:
                continue
            name = (dev.name or "").lower()
            if "chromecast" in name and "keyboard" in name:
                return dev
            dev.close()
        return None

    def make_passthrough(self, dev):
        try:
            keys = list(dev.capabilities().get(evdev.ecodes.EV_KEY, []))
            ui = evdev.UInput({evdev.ecodes.EV_KEY: keys},
                              name="atvmic Virtual Remote",
                              vendor=dev.info.vendor, product=dev.info.product,
                              version=dev.info.version)
            return ui
        except Exception as exc:
            log("创建透传虚拟键盘失败: %s" % str(exc)[:80])
            return None

    def hid_loop(self):
        dev = None
        while True:
            if dev is None:
                dev = self.find_hid()
                if dev is None:
                    time.sleep(2)
                    continue
                self.ui = self.make_passthrough(dev)
                grabbed = False
                if self.ui is None:
                    log("透传虚拟键盘不可用，改为只监听、不独占（遥控器按键仍由系统处理）")
                else:
                    try:
                        dev.grab()
                        grabbed = True
                    except Exception as exc:
                        log("独占按键失败（将只监听不拦截）: %s" % str(exc)[:60])
                with self.lock:
                    self.hid.update(device=dev.path, grabbed=grabbed)
                log("按键设备 %s（%s）" % (dev.path, dev.name))
            try:
                for event in dev.read_loop():
                    if event.type != evdev.ecodes.EV_KEY:
                        if self.ui:
                            try:
                                self.ui.write(event.type, event.code, event.value)
                                self.ui.syn()
                            except Exception:
                                pass
                        continue
                    self.on_key(event.code, event.value)
            except Exception:
                try: dev.ungrab()
                except Exception: pass
                try: dev.close()
                except Exception: pass
                if self.ui:
                    try: self.ui.close()
                    except Exception: pass
                    self.ui = None
                dev = None
                with self.lock:
                    self.hid.update(device="", grabbed=False)
                time.sleep(1)

    def on_key(self, code, value):
        name = label_for(code)
        with self.lock:
            self.hid["last_key"] = {"code": code, "name": name, "at": time.strftime("%H:%M:%S")}
            if self.learn["on"]:
                self.learn["on"] = False
                spot = self.learn.get("hotspot")
                if spot:
                    spots = dict(self.cfg.get("hotspots") or {})
                    spots[str(spot)] = code
                    self.cfg["hotspots"] = spots
                maps = dict(self.cfg.get("mappings") or {})
                entry = dict(maps.get(str(code)) or {"action": "passthrough"})
                entry["label"] = name
                maps[str(code)] = entry
                self.cfg["mappings"] = maps
                save_config(self.cfg)
                self.learn["result"] = {"code": code, "name": name, "hotspot": spot}
                log("学习到按键 %s(%d)" % (name, code))
                if self.ui:
                    try:
                        self.ui.write(evdev.ecodes.EV_KEY, code, value); self.ui.syn()
                    except Exception: pass
                return
        m = self.mapping(code)
        action = m.get("action", "passthrough")
        # 参数为空的「快捷键/命令/启动程序」没有可执行内容，退回透传，避免把键吞掉
        if action in ("key", "command", "app") and not str(m.get("value") or "").strip():
            action = "passthrough"
        toggle = self.cfg.get("voice_mode", "toggle") == "toggle"

        if action == "trigger":
            if toggle:
                if value == 1:
                    if self.active:
                        self.stop_session("toggle")
                    else:
                        self.start_session()
            else:
                if value == 1: self.start_session()
                elif value == 0: self.stop_session("button-release")
            return
        if action == "disabled":
            return
        if action == "key":
            if value == 1:
                self.send_combo(str(m.get("value") or ""))
            return
        if action in ("command", "app"):
            if value == 1 and m.get("value"):
                subprocess.Popen(str(m["value"]), shell=True, env=self.env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            return
        # passthrough
        if self.ui:
            try:
                self.ui.write(evdev.ecodes.EV_KEY, code, value)
                self.ui.syn()
            except Exception:
                pass

    # ---------------- 主循环 ----------------
    def ensure_pipewire(self):
        def names(kind):
            try:
                out = subprocess.run(["pactl", "list", "short", kind], capture_output=True,
                                     text=True, env=self.env, timeout=5).stdout
                return [l.split("\t")[1] for l in out.splitlines() if "\t" in l]
            except Exception:
                return []
        sink = self.cfg["sink"]; src = self.cfg.get("source", "atvmic")
        if sink not in names("sinks"):
            subprocess.run(["pactl", "load-module", "module-null-sink", "sink_name=" + sink,
                            "sink_properties=device.description=ATVmicSink"],
                           env=self.env, capture_output=True, timeout=8)
            log("已创建虚拟 sink %s" % sink)
        if src not in names("sources"):
            subprocess.run(["pactl", "load-module", "module-remap-source",
                            "master=%s.monitor" % sink, "source_name=" + src,
                            "source_properties=device.description=ChromecastRemote"],
                           env=self.env, capture_output=True, timeout=8)
            log("已创建虚拟麦克风 %s" % src)

    def maintenance(self):
        try:
            self.maintain_link()
        except Exception as exc:
            log("维护链路出错: %s" % str(exc)[:90])
        return True

    def run(self):
        self.ensure_pipewire()
        threading.Thread(target=self.writer_loop, daemon=True).start()
        threading.Thread(target=self.capture_loop, daemon=True).start()
        threading.Thread(target=self.hid_loop, daemon=True).start()
        threading.Thread(target=self.http_loop, daemon=True).start()
        GLib.timeout_add(2000, self.maintenance)
        log("atvmic 启动")
        GLib.MainLoop().run()

    # ---------------- HTTP ----------------
    def status(self):
        with self.lock:
            return {
                "link": dict(self.link),
                "session": dict(self.session, dropped=self.dropped),
                "hid": dict(self.hid),
                "learn": dict(self.learn),
                "key_learn": dict(self.key_learn),
                "config": self.cfg,
                "labels": {str(k): v for k, v in KEY_LABELS.items()},
            }

    def http_loop(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/status":
                    self._send(200, daemon.status())
                elif self.path == "/api/apps":
                    self._send(200, {"apps": list_apps()})
                elif self.path == "/api/keys":
                    self._send(200, {"labels": KEY_LABELS})
                else:
                    self._send(404, {"error": "not found"})

            def _origin_ok(self):
                origin = self.headers.get("Origin")
                if not origin:
                    return True                     # 本机命令行工具不带 Origin
                return origin.rstrip("/") in (
                    "http://127.0.0.1:%d" % self.server.server_address[1],
                    "http://localhost:%d" % self.server.server_address[1],
                )

            def do_POST(self):
                if not self._origin_ok():
                    self._send(403, {"error": "cross-origin request rejected"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except Exception:
                    body = {}
                if self.path == "/api/config":
                    for key in ("inject_key", "gain_db", "address", "max_hold_s",
                                "mic_open", "mic_close", "voice_mode", "tap_ms"):
                        if key in body:
                            daemon.cfg[key] = body[key]
                    daemon.gain = 10 ** (float(daemon.cfg["gain_db"]) / 20.0)
                    save_config(daemon.cfg)
                    self._send(200, {"ok": True, "config": daemon.cfg})
                elif self.path == "/api/mapping":
                    code = str(body.get("code", "")).strip()
                    action = body.get("action", "passthrough")
                    value = body.get("value", "")
                    maps = dict(daemon.cfg.get("mappings") or {})
                    if not code:
                        self._send(400, {"error": "missing code"}); return
                    if action == "passthrough":
                        maps[code] = {"action": "passthrough"}
                    else:
                        maps[code] = {"action": action, "value": value}
                    daemon.cfg["mappings"] = maps
                    save_config(daemon.cfg)
                    self._send(200, {"ok": True})
                elif self.path == "/api/reset":
                    fresh = default_config()
                    fresh["address"] = daemon.cfg.get("address", fresh["address"])
                    fresh["http_port"] = daemon.cfg.get("http_port", fresh["http_port"])
                    daemon.cfg = fresh
                    daemon.gain = 10 ** (float(daemon.cfg["gain_db"]) / 20.0)
                    save_config(daemon.cfg)
                    log("已恢复出厂默认配置")
                    self._send(200, {"ok": True, "config": daemon.cfg})
                elif self.path == "/api/hotspot/clear":
                    spot = str(body.get("hotspot", ""))
                    spots = dict(daemon.cfg.get("hotspots") or {})
                    spots.pop(spot, None)
                    daemon.cfg["hotspots"] = spots
                    save_config(daemon.cfg)
                    self._send(200, {"ok": True})
                elif self.path == "/api/mapping/delete":
                    code = str(body.get("code", ""))
                    maps = dict(daemon.cfg.get("mappings") or {})
                    maps.pop(code, None)
                    daemon.cfg["mappings"] = maps
                    save_config(daemon.cfg)
                    self._send(200, {"ok": True})
                elif self.path == "/api/learn_key":
                    with daemon.lock:
                        daemon.key_learn.update(on=True, result=None, until=time.time() + 20)
                    self._send(200, {"ok": True})
                elif self.path == "/api/learn":
                    with daemon.lock:
                        daemon.learn.update(on=True, result=None, until=time.time() + 25,
                                            hotspot=body.get("hotspot"))
                    self._send(200, {"ok": True})
                elif self.path == "/api/test":
                    threading.Thread(target=lambda: (daemon.start_session(), time.sleep(3),
                                                     daemon.stop_session("test")), daemon=True).start()
                    self._send(200, {"ok": True})
                else:
                    self._send(404, {"error": "not found"})

        port = int(self.cfg.get("http_port", 8760))
        bind = str(self.cfg.get("bind", "127.0.0.1"))
        if bind not in ("127.0.0.1", "localhost", "::1"):
            log("警告：配置接口绑定在 %s，局域网内可访问且没有鉴权，请在 config.json 改回 127.0.0.1" % bind)
        srv = ThreadingHTTPServer((bind, port), Handler)
        log("配置界面 http://%s:%d" % (bind, port))
        srv.serve_forever()


if __name__ == "__main__":
    try:
        Daemon().run()
    except KeyboardInterrupt:
        sys.exit(0)
