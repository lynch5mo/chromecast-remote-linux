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


# ---------------------------------------------------------------- 按键模型
# 一个按键名对应一个 evdev 键码。可发送的键 = 可录制的键 = KEY_NAMES 里的键码，
# 三处共用同一张表，保证「录到的一定能发出去、写进配置的一定能解析」。

# 常用写法 → evdev 短名。只做补充，不覆盖 evdev 自带的名字。
KEY_ALIASES = {
    "ctrl": "leftctrl", "control": "leftctrl", "lctrl": "leftctrl", "rctrl": "rightctrl",
    "alt": "leftalt", "lalt": "leftalt", "ralt": "rightalt", "altgr": "rightalt",
    "shift": "leftshift", "lshift": "leftshift", "rshift": "rightshift",
    "super": "leftmeta", "meta": "leftmeta", "win": "leftmeta", "cmd": "leftmeta",
    "rsuper": "rightmeta",
    "return": "enter", "escape": "esc", "period": "dot", "del": "delete", "ins": "insert",
    "pgup": "pageup", "pgdn": "pagedown", "caps": "capslock",
}
# 沿用旧版的写法：option 指 Alt（会盖掉 evdev 自带的 KEY_OPTION，旧配置里的 option 含义不变）
KEY_ALIAS_OVERRIDES = {"option": "leftalt"}

# 修饰键：录制结果里的写法与先后顺序
MODIFIER_CANON = [
    (29, "ctrl"), (97, "rightctrl"), (42, "shift"), (54, "rightshift"),
    (56, "alt"), (100, "rightalt"), (125, "super"), (126, "rightmeta"),
]
MODIFIER_CODES = {code for code, _ in MODIFIER_CANON}

# 一个键码有多个 evdev 名时，显示用哪一个
PRIMARY_OVERRIDE = {113: "mute"}


def _build_key_names():
    """从 evdev 反查按键名 → 键码，避免手写表出现错位。"""
    names = {}
    k_max = int(getattr(evdev.ecodes, "KEY_MAX", 767))
    for code, aliases in evdev.ecodes.KEY.items():
        # 排除 KEY_RESERVED(0)、KEY_MAX、KEY_CNT：它们不是真实按键，放进 uinput 会报 EINVAL
        if not isinstance(code, int) or not (0 < code < k_max):
            continue
        items = aliases if isinstance(aliases, (list, tuple)) else [aliases]
        for alias in items:
            if isinstance(alias, str) and alias.startswith("KEY_") and len(alias) > 4:
                names.setdefault(alias[4:].lower(), code)
    for alias, target in KEY_ALIASES.items():
        if target in names:
            names.setdefault(alias, names[target])
    for alias, target in KEY_ALIAS_OVERRIDES.items():
        if target in names:
            names[alias] = names[target]
    return names


KEY_NAMES = _build_key_names()
INJECTABLE = frozenset(KEY_NAMES.values())


def _build_primary_names():
    prim = {}
    for name, code in KEY_NAMES.items():        # 插入顺序：evdev 原名在前，别名在后
        prim.setdefault(code, name)
    for code, name in MODIFIER_CANON:
        prim[code] = name
    prim.update({c: n for c, n in PRIMARY_OVERRIDE.items() if c in prim})
    return prim


PRIMARY_NAME = _build_primary_names()


def parse_combo_checked(expr):
    """解析 "ctrl+shift+t" 这类写法。返回 (键码列表, 无法识别的片段列表)，大小写与空格不敏感。"""
    codes, bad = [], []
    for token in str(expr or "").replace(" ", "").split("+"):
        if not token:
            continue
        code = KEY_NAMES.get(token.lower())
        if code is None and token.isdigit() and int(token) in INJECTABLE:
            code = int(token)
        if code is None:
            bad.append(token)
        elif code not in codes:
            codes.append(code)
    return codes, bad


def parse_combo(expr):
    """严格解析：任何一段无法识别就整体作废，避免只发出半个组合键。"""
    codes, bad = parse_combo_checked(expr)
    return [] if bad else codes


def format_combo(codes):
    """把键码列表写成规范的组合键文本：修饰键在前（固定顺序），其余按原顺序。"""
    order = [c for c, _ in MODIFIER_CANON]
    mods = sorted({c for c in codes if c in MODIFIER_CODES}, key=order.index)
    rest = []
    for c in codes:
        if c not in MODIFIER_CODES and c not in rest:
            rest.append(c)
    return "+".join(PRIMARY_NAME.get(c, str(c)) for c in mods + rest)


ACTION_IDS = ("passthrough", "trigger", "key", "command", "app", "disabled")
VALUE_ACTIONS = ("key", "command", "app")
EMPTY_VALUE_ERROR = {
    "key": "请填写要发送的按键，例如 BackSpace、ctrl+v，或点「录制」",
    "command": "请填写要执行的命令",
    "app": "请选择要启动的程序",
}


def check_mapping(action, value=None):
    """校验一条映射。返回 (可保存的条目, 错误说明)；错误说明为 None 表示可用。

    需要参数的动作（发送按键 / 执行命令 / 启动程序）参数为空或无法解析时一律拒绝，
    这样配置里不会出现「选了动作却什么也不做」的条目。
    """
    if action not in ACTION_IDS:
        return None, "未知动作：%s" % action
    if action not in VALUE_ACTIONS:
        return {"action": action}, None
    text = str(value or "").strip()
    if not text:
        return None, EMPTY_VALUE_ERROR[action]
    if action == "key":
        codes, bad = parse_combo_checked(text)
        if bad:
            return None, "无法识别的按键：%s" % "、".join(bad)
        if not codes:
            return None, EMPTY_VALUE_ERROR["key"]
    return {"action": action, "value": text}, None


class ComboTracker:
    """录制组合键的纯逻辑：逐个喂入按键事件，所有键松开时给出组合键文本。

    - 只认可发送的键码（INJECTABLE），鼠标键、手柄键等 BTN_* 一律忽略；
    - 第一个非修饰键决定组合键，此时按着的修饰键是它的修饰；
    - 只按了修饰键就松开，结果就是这些修饰键本身（例如单独的 super）；
    - 录制开始前已经按着的键，松开时不计入。
    """

    def __init__(self):
        self.down = []
        self.mods = []
        self.main = None
        self.mods_at_main = []

    def feed(self, code, value):
        if code not in INJECTABLE or value not in (0, 1):
            return None
        if value == 1:
            if code in self.down:
                return None
            self.down.append(code)
            if code in MODIFIER_CODES:
                if self.main is None and code not in self.mods:
                    self.mods.append(code)
            elif self.main is None:
                self.main = code
                self.mods_at_main = [c for c in self.down if c in MODIFIER_CODES]
            return None
        if code not in self.down:
            return None
        self.down.remove(code)
        if self.down:
            return None
        if self.main is not None:
            return format_combo(self.mods_at_main + [self.main])
        if self.mods:
            return format_combo(self.mods)
        return None


BUS_VIRTUAL = 0x06
POINTER_AXES = {
    "rel": {evdev.ecodes.REL_X, evdev.ecodes.REL_Y},
    "abs": {evdev.ecodes.ABS_X, evdev.ecodes.ABS_Y},
}


def keyboard_devices():
    """录制用的键盘设备：有完整字母区的设备，排除本程序和遥控器自己的设备、纯软件注入设备。

    不按「有没有 REL/ABS」排除：不少键盘（例如带旋钮的 Lucky65）同时声明了滚轮或音量轴。
    返回 [(InputDevice, 能否独占)]；带指针 X/Y 轴的设备只读不独占，免得录制时鼠标失灵。
    """
    need = {evdev.ecodes.KEY_A, evdev.ecodes.KEY_Z, evdev.ecodes.KEY_SPACE, evdev.ecodes.KEY_ENTER}
    found = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except Exception:
            continue
        try:
            name = (dev.name or "").lower()
            caps = dev.capabilities()
            keys = set(caps.get(evdev.ecodes.EV_KEY, []))
            rel = set(caps.get(evdev.ecodes.EV_REL, []))
            abs_ = {a[0] if isinstance(a, tuple) else a for a in caps.get(evdev.ecodes.EV_ABS, [])}
            skip = (dev.info.bustype == BUS_VIRTUAL or name.startswith("atvmic")
                    or "chromecast" in name or not need <= keys)
        except Exception:
            skip = True
        if skip:
            dev.close()
            continue
        pointer = bool(rel & POINTER_AXES["rel"] or abs_ & POINTER_AXES["abs"])
        found.append((dev, not pointer))
    return found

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
# 走 ATVV 语音通道的键位：没有键盘事件，不能也不需要绑定键码
CHANNEL_HOTSPOTS = ("voice",)

# ---------------------------------------------------------------- 链路维护策略
# 本服务从不主动断开或连接蓝牙设备。遥控器休眠断开是正常现象，按任意键它会经 BlueZ 的
# 自动回连回来。服务只处理一种不一致：BlueZ 显示「已连接且服务已解析」，本服务却没有可用的
# 订阅。此时重新订阅，第 n 次之后至少等 SUBSCRIBE_BACKOFF[n-1] 秒，最多 SUBSCRIBE_MAX_ATTEMPTS
# 次；用完就停，等遥控器下一次重新连接（新的连接周期）再从头计数。
SUBSCRIBE_BACKOFF = (2, 4, 8, 16, 32)
SUBSCRIBE_MAX_ATTEMPTS = len(SUBSCRIBE_BACKOFF) + 1
SUBSCRIBE_HEALTHY_S = 30        # 订阅稳定这么久，才把尝试计数清零
HALF_OPEN_NOTE_S = 15           # 「已连接但服务未解析」持续这么久，记一条说明（不做任何操作）


def pick_device(cands, current=None):
    """同一台遥控器可能在多个适配器上都有配对记录，挑要跟随的那个设备对象。

    服务已解析 > 已连接 > 当前正在跟随的 > 路径顺序。只读判断，不改变任何蓝牙状态。
    """
    if not cands:
        return None

    def rank(c):
        level = 0 if (c["connected"] and c["resolved"]) else (1 if c["connected"] else 2)
        return (level, 0 if c["path"] == current else 1, c["path"])
    return sorted(cands, key=rank)[0]


def sanitize_config(cfg):
    """修正配置里不可执行的条目，返回修正说明列表（空列表表示无改动）。

    - 参数为空或无法解析的「发送按键 / 执行命令 / 启动程序」改为透传，保留标签；
    - 语音键位上的键码绑定移除（语音键不产生键盘事件，绑上的一定是别的键）。
    """
    notes = []
    maps = dict(cfg.get("mappings") or {})
    for code, entry in list(maps.items()):
        entry = entry if isinstance(entry, dict) else {}
        _fixed, err = check_mapping(entry.get("action", "passthrough"), entry.get("value"))
        if err:
            new = {"action": "passthrough"}
            if entry.get("label"):
                new["label"] = entry["label"]
            maps[code] = new
            notes.append("按键 %s 的映射不可执行（%s），已改为透传" % (code, err))
    spots = dict(cfg.get("hotspots") or {})
    for spot in CHANNEL_HOTSPOTS:
        if spot in spots:
            notes.append("语音键走语音通道，移除了误绑到它上面的键码 %s" % spots.pop(spot))
    if notes:
        cfg["mappings"] = maps
        cfg["hotspots"] = spots
    return notes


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
    notes = sanitize_config(cfg)
    if notes:
        for note in notes:
            log(note)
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
        self.injector_lock = threading.Lock()
        # 链路维护状态（见 maintain_link）
        self.sub_path = None            # 当前订阅所属的设备对象
        self.sub_attempts = 0
        self.sub_next_try = 0.0
        self.sub_since = 0.0
        self.sub_gave_up = False
        self.sub_last_err = None
        self.epoch_key = None           # 当前「已连接且已解析」的设备对象；变化即新的连接周期
        self.half_open = None           # (设备对象, 开始时间, 是否已记录)
        self.bluez_seen = {}
        self.noted = set()
        self.kick_pending = False
        # 录制「要发送的按键」：code 是要写入的遥控器键码，result 是录到的组合键文本
        self.key_learn = {"on": False, "until": 0.0, "result": None, "error": None, "code": None}
        self.key_learn_evt = threading.Event()
        self.warned = set()
        self.awaiting_start = 0.0   # 刚发过 MIC_OPEN，接下来的 AUDIO_START 是回应而不是新按键
        self.pcm_q = queue.Queue(maxsize=64)
        self.dropped = 0

    # ---------------- 配置 ----------------
    def mapping(self, code):
        return (self.cfg.get("mappings") or {}).get(str(code)) or {"action": "passthrough"}

    def is_trigger(self, code):
        return self.mapping(code).get("action") == "trigger"

    def effective(self, code):
        """按键实际执行的动作。配置里不可执行的条目按透传处理（正常情况下加载和保存时已经拦下）。"""
        m = self.mapping(code)
        fixed, err = check_mapping(m.get("action", "passthrough"), m.get("value"))
        if err:
            if code not in self.warned:
                self.warned.add(code)
                log("按键 %s 的映射不可执行（%s），按透传处理" % (code, err))
            return {"action": "passthrough"}
        return fixed

    # ---------------- BlueZ ----------------
    def bluez_devices(self):
        """BlueZ 里这台遥控器的全部设备对象（每个适配器各一个），附带连接与服务解析状态。"""
        om = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                    "org.bluez", "/", "org.freedesktop.DBus.ObjectManager", None)
        objects = om.call_sync("GetManagedObjects", None, Gio.DBusCallFlags.NONE,
                               4000, None).unpack()[0]
        want = str(self.cfg.get("address") or "").upper()
        cands = []
        for path, ifs in objects.items():
            dev = ifs.get("org.bluez.Device1")
            if not dev:
                continue
            addr = str(dev.get("Address", "")).upper()
            if want:
                if addr != want:
                    continue
            elif not any(str(u).lower().startswith("ab5e0001") for u in (dev.get("UUIDs") or [])):
                continue
            cands.append({"path": path, "adapter": path.split("/dev_")[0], "address": addr,
                          "connected": bool(dev.get("Connected")),
                          "resolved": bool(dev.get("ServicesResolved"))})
        if not want and cands:
            # 地址留空：自动发现第一台暴露 ATVV 服务的遥控器，之后只跟这个地址
            first = sorted(cands, key=lambda c: c["path"])[0]["address"]
            self.cfg["address"] = first
            log("自动发现遥控器 %s" % first)
            cands = [c for c in cands if c["address"] == first]
        return cands, objects

    def collect_chars(self, dev_path, objects=None):
        chars = {}
        try:
            if objects is None:
                om = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                            "org.bluez", "/", "org.freedesktop.DBus.ObjectManager", None)
                objects = om.call_sync("GetManagedObjects", None, Gio.DBusCallFlags.NONE, 4000, None).unpack()[0]
            for path, ifs in objects.items():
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
            self.sub_path = None
            self.link["subscribed"] = False
            self.link["state"] = why
        self.stop_session("link-down")

    def note_once(self, key, msg):
        if key not in self.noted:
            self.noted.add(key)
            log(msg)

    def note_bluez(self, cands):
        """BlueZ 侧状态一变就记一行，便于事后对照（只读）。"""
        seen = {c["path"]: (c["connected"], c["resolved"]) for c in cands}
        for path, st in sorted(seen.items()):
            if self.bluez_seen.get(path) != st:
                text = "已连接，服务已解析" if st == (True, True) else ("已连接，服务未解析" if st[0] else "未连接")
                log("蓝牙 %s：%s" % (path.split("/")[-2] if "/dev_" in path else path, text))
        self.bluez_seen = seen

    def maintain_link(self, now=None):
        """链路维护：只跟随 BlueZ 的状态，从不主动断开或连接设备（策略见文件顶部「链路维护策略」）。"""
        now = time.time() if now is None else now
        try:
            cands, objects = self.bluez_devices()
        except Exception as exc:
            self.note_once("bluez-read", "读取 BlueZ 状态失败: %s" % str(exc)[:80])
            return
        self.note_bluez(cands)
        cur = pick_device(cands, self.link.get("peer"))
        if cur is None:
            if self.fds:
                self.drop_link("absent")
            with self.lock:
                self.link.update(state="absent", connected=False, resolved=False, peer="",
                                 adapter="", devices=[])
            return
        ready = cur["connected"] and cur["resolved"]
        epoch = cur["path"] if ready else None
        if epoch != self.epoch_key:
            self.epoch_key = epoch
            if epoch is not None:       # 新的连接周期：订阅计数从头来
                self.sub_attempts, self.sub_next_try, self.sub_gave_up = 0, 0.0, False
                self.sub_last_err = None
        with self.lock:
            self.link.update(connected=cur["connected"], resolved=cur["resolved"], peer=cur["path"],
                             adapter=cur["adapter"],
                             devices=[{"adapter": c["adapter"].rsplit("/", 1)[-1], "connected": c["connected"],
                                       "resolved": c["resolved"]} for c in cands],
                             attempts=self.sub_attempts, gave_up=self.sub_gave_up)
        if self.fds and self.sub_path != cur["path"]:
            self.drop_link("not-ready")     # 遥控器改从另一个适配器连上了，旧订阅作废
        if not ready:
            if self.fds:
                self.drop_link("not-ready")
            with self.lock:
                self.link["state"] = "waiting"
            if cur["connected"]:
                # 已连接但服务未解析：BlueZ 内部过程，不是本服务能修的；不断开，只记录
                if not self.half_open or self.half_open[0] != cur["path"]:
                    self.half_open = (cur["path"], now, False)
                elif not self.half_open[2] and now - self.half_open[1] > HALF_OPEN_NOTE_S:
                    self.half_open = (cur["path"], self.half_open[1], True)
                    log("蓝牙 %s：已连接但服务超过 %d 秒仍未解析；本服务不主动断开，"
                        "等 BlueZ 完成或遥控器重新连接" % (cur["adapter"].rsplit("/", 1)[-1], HALF_OPEN_NOTE_S))
            else:
                self.half_open = None
            return
        self.half_open = None
        if self.fds:
            with self.lock:
                self.link["state"] = "ready"
            if self.sub_attempts and now - self.sub_since > SUBSCRIBE_HEALTHY_S:
                self.sub_attempts = 0
            return
        # 不一致：BlueZ 已就绪，本服务没有订阅 → 重新订阅（有退避与次数上限）
        if self.sub_gave_up:
            with self.lock:
                self.link["state"] = "subscribe-failed"
            return
        if now < self.sub_next_try:
            return
        if self.sub_attempts >= SUBSCRIBE_MAX_ATTEMPTS:
            # 失败和「订阅上了又立刻断」都计数，同一连接周期内用完就停
            self.sub_gave_up = True
            log("本次连接内已订阅 %d 次仍未保持住（最后：%s），停止重试；遥控器下次重新连接时再试"
                % (self.sub_attempts, self.sub_last_err or "订阅后立即断开"))
            with self.lock:
                self.link.update(state="subscribe-failed", gave_up=True)
            return
        self.sub_attempts += 1
        self.sub_next_try = now + SUBSCRIBE_BACKOFF[min(self.sub_attempts, len(SUBSCRIBE_BACKOFF)) - 1]
        err = self.subscribe(cur, objects)
        with self.lock:
            self.link["attempts"] = self.sub_attempts
        if err is None:
            self.sub_since = now
            return
        self.sub_last_err = err
        log("订阅失败（第 %d 次：%s）%s" % (self.sub_attempts, err,
            "，%d 秒后重试" % int(self.sub_next_try - now) if self.sub_attempts < SUBSCRIBE_MAX_ATTEMPTS else ""))
        with self.lock:
            self.link["state"] = "no-atvv" if err == "no-atvv" else "subscribe-failed"

    def subscribe(self, cur, objects=None):
        """订阅 ATVV 的控制与音频通知。成功返回 None，失败返回原因（已获取的 fd 会关掉，不留半个订阅）。"""
        chars = self.collect_chars(cur["path"], objects)
        if not all(k in chars for k in ("tx", "audio", "ctl")):
            return "no-atvv"
        got = []
        try:
            tx = Gio.DBusProxy.new_sync(self.bus, Gio.DBusProxyFlags.NONE, None,
                                        "org.bluez", chars["tx"], "org.bluez.GattCharacteristic1", None)
            got.append(self.acquire(chars["ctl"]))
            got.append(self.acquire(chars["audio"]))
        except Exception as exc:
            for fd in got:
                try:
                    os.close(fd)
                except Exception:
                    pass
            return str(exc)[:80]
        cfd, afd = got
        with self.lock:
            self.tx = tx
            self.chars = chars
            self.fds = {cfd: "ctl", afd: "audio"}
            self.sub_path = cur["path"]
            self.link["subscribed"] = True
            self.link["state"] = "ready"
        threading.Thread(target=self.read_loop, args=(dict(self.fds),), daemon=True).start()
        self.write_tx(bytes([0x0A, 0x01, 0x00, 0x00, 0x03, 0x03]), "request")
        log("已订阅 %s（%s）" % (cur["address"], cur["adapter"].rsplit("/", 1)[-1]))
        return None

    def watch_bluez(self):
        """BlueZ 设备属性一变（连接、服务解析）就立即维护链路，不必等 2 秒轮询。只订阅信号，不调用任何方法。"""
        def on_signal(_conn, _sender, path, _iface, _signal, _params, *_data):
            addr = str(self.cfg.get("address") or "").upper().replace(":", "_")
            if addr and not path.endswith("dev_" + addr):
                return
            self.kick()
        try:
            self.bus.signal_subscribe("org.bluez", "org.freedesktop.DBus.Properties", "PropertiesChanged",
                                      None, "org.bluez.Device1", Gio.DBusSignalFlags.NONE, on_signal)
        except Exception as exc:
            log("监听 BlueZ 信号失败（退回 2 秒轮询）: %s" % str(exc)[:80])

    def kick(self):
        if not self.kick_pending:
            self.kick_pending = True
            GLib.timeout_add(100, self._kicked)

    def _kicked(self):
        self.kick_pending = False
        self.maintenance()
        return False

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
        """录制线程：等 /api/learn_key 唤醒，每次录一个组合键。"""
        while True:
            self.key_learn_evt.wait()
            self.key_learn_evt.clear()
            try:
                self.record_once()
            except Exception as exc:
                log("录制出错: %s" % str(exc)[:90])
                with self.lock:
                    if self.key_learn.get("on"):
                        self.key_learn.update(on=False, result=None, error="录制出错")

    def record_once(self, devices=None):
        """从物理键盘录一个组合键，录到后写入 key_learn["code"] 对应的映射。

        录制期间独占键盘（不独占带指针轴的设备），按下的键不会落到桌面上，
        避免 alt+f4、super 之类的组合键在录制时真的生效。独占前等所有键都松开，
        结束时等所有键松开再释放，桌面那边不会留下「按下未松开」的键。
        """
        if not self.key_learn.get("on"):
            return None
        if devices is None:
            devices = keyboard_devices()
        if not devices:
            self.finish_record(None, "没有找到可用的键盘")
            return None

        def held(dev):
            try:
                return bool(dev.active_keys())
            except Exception:
                return False

        grabbed = []
        result = None
        try:
            wait_until = time.time() + 1.0
            while time.time() < wait_until and any(held(d) for d, _ in devices):
                time.sleep(0.05)
            for dev, can_grab in devices:
                if can_grab and not held(dev):
                    try:
                        dev.grab()
                        grabbed.append(dev)
                    except OSError:
                        pass    # 已被别的程序独占（例如闪电说），它的镜像设备里能读到同样的按键
            live = [d for d, _ in devices]
            tracker = ComboTracker()
            while result is None and live:
                with self.lock:
                    on = self.key_learn.get("on")
                    until = self.key_learn.get("until", 0)
                if not on or time.time() > until:
                    break
                r, _, _ = select.select(live, [], [], 0.2)
                for dev in r:
                    try:
                        events = list(dev.read())
                    except OSError:
                        live.remove(dev)
                        continue
                    for ev in events:
                        if ev.type == evdev.ecodes.EV_KEY:
                            result = tracker.feed(ev.code, ev.value)
                            if result:
                                break
                    if result:
                        break
        finally:
            for dev in grabbed:
                try:
                    dev.ungrab()
                except Exception:
                    pass
            for dev, _ in devices:
                try:
                    dev.close()
                except Exception:
                    pass
        if result:
            self.finish_record(result, None)
        else:
            with self.lock:
                cancelled = not self.key_learn.get("on")
            self.finish_record(None, "已取消" if cancelled else "没有收到键盘按键")
        return result

    def finish_record(self, result, error):
        with self.lock:
            code = self.key_learn.get("code")
            if result and code:
                maps = dict(self.cfg.get("mappings") or {})
                entry = dict(maps.get(str(code)) or {})
                entry.update(action="key", value=result)
                maps[str(code)] = entry
                self.cfg["mappings"] = maps
                save_config(self.cfg)
            self.key_learn.update(on=False, result=result, error=error)
        if result:
            log("录制到要发送的按键: %s%s" % (result, "（写入键码 %s）" % code if code else ""))
        elif error and error != "已取消":
            log("录制结束: %s" % error)

    def name_of(self, code):
        return PRIMARY_NAME.get(code, "key%d" % code)

    def ensure_injector(self):
        """建立用于注入按键的 uinput 设备（不依赖 ydotool）。"""
        with self.injector_lock:
            if self.injector is not None:
                return self.injector
            try:
                codes = sorted(INJECTABLE | {int(self.cfg.get("inject_key", 97))})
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
        """发送组合键，例如 ctrl+v、Return：依次按下、停 20 ms、倒序松开，每个键单独同步。

        单个键时与旧实现的事件序列完全相同（按下+同步、20 ms、松开+同步）。
        """
        codes = parse_combo(expr)
        if not codes:
            log("组合键无法解析: %r" % expr)
            return
        for code in codes:
            self.emit([code], True)
        time.sleep(0.02)
        for code in reversed(codes):
            self.emit([code], False)

    # ---------------- 按键 ----------------
    def find_hid(self):
        """找遥控器的键盘接口，返回候选列表。

        闪电说这类工具会独占每个键盘并建一个同名镜像，所以同名设备可能有两个：
        真实设备（phys 是蓝牙地址）排在前面，镜像排在后面，由 hid_loop 挑能独占的那个。
        """
        found = []
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
            except Exception:
                continue
            name = (dev.name or "").lower()
            if "chromecast" in name and "keyboard" in name:
                found.append(dev)
            else:
                dev.close()
        found.sort(key=lambda d: 0 if d.phys else 1)
        return found

    def wait_input_change(self, timeout):
        """等 /dev/input 出现新节点（遥控器唤醒回连），最多等 timeout 秒；只读目录列表。"""
        try:
            before = set(os.listdir("/dev/input"))
        except OSError:
            time.sleep(timeout)
            return
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(0.1)
            try:
                if set(os.listdir("/dev/input")) - before:
                    time.sleep(0.05)        # 给 udev 一点时间设好权限
                    return
            except OSError:
                pass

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
                cands = self.find_hid()
                if not cands:
                    self.wait_input_change(2.0)
                    continue
                dev = cands[0]
                self.ui = self.make_passthrough(dev)
                grabbed = False
                if self.ui is None:
                    log("透传虚拟键盘不可用，改为只监听、不独占（遥控器按键仍由系统处理）")
                else:
                    err = None
                    for cand in cands:
                        try:
                            cand.grab()
                            dev, grabbed = cand, True
                            break
                        except Exception as exc:
                            err = exc
                    if not grabbed:
                        log("独占按键失败（将只监听不拦截）: %s" % str(err)[:60])
                for cand in cands:
                    if cand is not dev:
                        cand.close()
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
            if self.learn["on"] and time.time() > self.learn.get("until", 0):
                self.learn["on"] = False        # 界面关掉后学习不会一直挂着吞键
            if self.learn["on"] and value == 1:
                self.learn["on"] = False
                spot = self.learn.get("hotspot")
                spots_now = dict(DEFAULT_HOTSPOTS)
                spots_now.update(self.cfg.get("hotspots") or {})
                other = next((s for s, c in spots_now.items()
                              if spot and s != spot and str(c) == str(code)), None)
                if other:
                    # 一个实体键只对应一个键位；按到了别的键位上的键，多半是按错了
                    self.learn["result"] = {"code": code, "name": name, "hotspot": spot,
                                            "conflict": other}
                    log("学习按键 %s(%d)：已绑定在键位 %s，未修改" % (name, code, other))
                else:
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
        m = self.effective(code)
        action = m["action"]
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
        # 启动时就建好注入设备：闪电说、合成器要几十毫秒才接管新设备，
        # 等到第一次按键才建，那一下转发出去的键可能落空
        self.ensure_injector()
        threading.Thread(target=self.writer_loop, daemon=True).start()
        threading.Thread(target=self.capture_loop, daemon=True).start()
        threading.Thread(target=self.hid_loop, daemon=True).start()
        threading.Thread(target=self.http_loop, daemon=True).start()
        self.watch_bluez()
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
                    if not code.isdigit():
                        self._send(400, {"error": "缺少键码"}); return
                    entry, err = check_mapping(body.get("action", "passthrough"), body.get("value", ""))
                    if err:
                        # 拒绝保存：原来的映射保持不变，按键不会因为半填的参数失效
                        self._send(400, {"error": err}); return
                    maps = dict(daemon.cfg.get("mappings") or {})
                    label = (maps.get(code) or {}).get("label")
                    if label:
                        entry["label"] = label
                    maps[code] = entry
                    daemon.cfg["mappings"] = maps
                    save_config(daemon.cfg)
                    self._send(200, {"ok": True, "mapping": entry})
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
                    code = str(body.get("code", "") or "").strip()
                    if code and not code.isdigit():
                        self._send(400, {"error": "键码无效"}); return
                    with daemon.lock:
                        daemon.key_learn.update(on=True, result=None, error=None,
                                                code=code or None, until=time.time() + 10)
                    daemon.key_learn_evt.set()
                    self._send(200, {"ok": True})
                elif self.path == "/api/learn_key/cancel":
                    with daemon.lock:
                        if daemon.key_learn.get("on"):
                            daemon.key_learn.update(on=False, error="已取消")
                    self._send(200, {"ok": True})
                elif self.path == "/api/learn":
                    if str(body.get("hotspot") or "") in CHANNEL_HOTSPOTS:
                        self._send(400, {"error": "语音键走语音通道，不需要学习键码"}); return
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
