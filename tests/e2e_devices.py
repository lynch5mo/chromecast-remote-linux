#!/usr/bin/env python3
"""目标机真实设备端到端验证（不让任何按键落到桌面）。

A. 注入链路：Daemon.on_key → 注入设备 → 闪电说独占并转发 → 镜像设备。
   先确认注入设备已被闪电说独占、再由本脚本独占镜像，之后才发键；镜像被本脚本独占，
   gnome-shell 收不到这些键。任一前提不满足就中止，不发键。
B. 录制：建一个虚拟键盘，按 shift+F24（桌面无绑定），只把它（及闪电说的镜像）交给
   record_once，不碰主人的真实键盘；同时列出 keyboard_devices() 在本机挑中的设备。

用法：python3 e2e_devices.py <新版 atvmicd.py> <HEAD 版 atvmicd.py>
"""
import errno
import importlib.util
import os
import select
import subprocess
import sys
import tempfile
import threading
import time

os.environ["HOME"] = tempfile.mkdtemp(prefix="atvmic-e2e-")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


NEW = load(sys.argv[1], "atvmicd_e2e_new")
OLD = load(sys.argv[2], "atvmicd_e2e_old")
evdev = NEW.evdev
E = evdev.ecodes
failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  -> " + str(detail)), flush=True)
    if not cond:
        failures.append(name)


def find_pair(name, phys, timeout=2.0):
    """按唯一 phys 找到自己建的节点，同名其余节点即闪电说的镜像。"""
    end = time.time() + timeout
    mine = mirror = None
    while time.time() < end and not (mine and mirror):
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
            except Exception:
                continue
            if dev.name != name:
                dev.close()
                continue
            if dev.phys == phys and mine is None:
                mine = dev
            elif dev.phys != phys and mirror is None:
                mirror = dev
            else:
                dev.close()
        time.sleep(0.05)
    return mine, mirror


def grabbed_by_other(dev):
    try:
        dev.grab()
    except OSError as exc:
        return exc.errno == errno.EBUSY
    dev.ungrab()
    return False


def make_daemon(mappings):
    import json
    d = NEW.Daemon.__new__(NEW.Daemon)
    d.cfg = dict(NEW.DEFAULTS)
    d.cfg["mappings"] = json.loads(json.dumps(mappings))
    d.cfg["hotspots"] = dict(NEW.DEFAULT_HOTSPOTS)
    d.lock = threading.RLock()
    d.learn = {"on": False, "until": 0.0, "result": None, "hotspot": None}
    d.hid = {"device": "", "grabbed": False, "last_key": None}
    d.key_learn = {"on": False, "until": 0.0, "result": None, "error": None, "code": None}
    d.key_learn_evt = threading.Event()
    d.warned = set()
    d.injector_lock = threading.Lock()
    d.ui = None
    d.active = False
    d.env = dict(os.environ)
    return d


def part_a():
    print("== A. 注入链路（BackSpace / Return 经闪电说转发）")
    name, phys = "atvmic Inject e2e", "atvmic-e2e-%d" % os.getpid()
    inj = evdev.UInput({E.EV_KEY: sorted(NEW.INJECTABLE | {97})}, name=name,
                       vendor=0x18D1, product=0x9450, version=1, phys=phys)
    try:
        mine, mirror = find_pair(name, phys)
        check("注入设备出现，闪电说建了镜像", mine is not None and mirror is not None, (mine, mirror))
        if not (mine and mirror):
            return
        props = subprocess.run(["udevadm", "info", "-q", "property", mine.path],
                               capture_output=True, text=True).stdout
        check("新版注入设备被 udev 标为完整键盘（ID_INPUT_KEYBOARD=1，因补回了 KEY_ESC）",
              "ID_INPUT_KEYBOARD=1" in props, [l for l in props.splitlines() if l.startswith("ID_INPUT")])
        time.sleep(0.3)
        other = grabbed_by_other(mine)
        check("注入设备已被闪电说独占（按键经它转发）", other)
        try:
            mirror.grab()
            mine_grab = True
        except OSError as exc:
            mine_grab = False
            check("独占镜像（防止测试按键落到桌面）", False, exc)
        if not (other and mine_grab):
            print("   前提不满足，中止 A，不发任何键")
            return
        d = make_daemon({"158": {"action": "key", "value": "BackSpace"},
                         "353": {"action": "key", "value": "Return", "label": "确认"}})
        d.injector = inj
        for code, value in ((158, 1), (158, 2), (158, 0), (353, 1), (353, 0)):
            d.on_key(code, value)
        got = []
        end = time.time() + 0.6
        while time.time() < end:
            r, _, _ = select.select([mirror], [], [], 0.1)
            if r:
                got += [(e.code, e.value) for e in mirror.read() if e.type == E.EV_KEY]
        check("返回键→BackSpace、确认键→Return 依次出现在闪电说的镜像上",
              got == [(14, 1), (14, 0), (28, 1), (28, 0)], got)
        mirror.ungrab()
    finally:
        inj.close()


def part_b():
    print("== B. 录制")
    devs = NEW.keyboard_devices()
    listing = [(d.name, d.path, "可独占" if g else "只读", "phys=%s" % (d.phys or "-")) for d, g in devs]
    for row in listing:
        print("   新版录制会读取:", *row)
    for d, _ in devs:
        d.close()

    # 与 Lucky65 能力相同的虚拟键盘（全键 + 横向滚轮 + 音量轴），不发任何事件，只看两版筛选结果
    lname, lphys = "keymap-test lucky-like", "keymap-lucky-%d" % os.getpid()
    lucky = evdev.UInput({E.EV_KEY: sorted(NEW.INJECTABLE), E.EV_REL: [E.REL_HWHEEL],
                          E.EV_ABS: [(E.ABS_VOLUME, evdev.AbsInfo(0, 0, 100, 0, 0, 0))]},
                         name=lname, phys=lphys)
    try:
        time.sleep(0.4)
        found = NEW.keyboard_devices()
        picked = [(d.name, g) for d, g in found]
        for d, _ in found:
            d.close()
        mine = [g for n, g in picked if n == lname]
        check("新版录制选中「带滚轮/音量轴」的键盘，且可独占（没有指针 X/Y 轴）", mine and all(mine), picked)
        head_names = []
        for path in evdev.list_devices():
            dev = evdev.InputDevice(path)
            n = (dev.name or "").lower()
            caps = dev.capabilities()
            is_pointer = bool(caps.get(E.EV_REL) or caps.get(E.EV_ABS))
            if caps.get(E.EV_KEY, []) and not is_pointer and "atvmic" not in n and "chromecast" not in n \
                    and "mouse" not in n:
                head_names.append(dev.name)
            dev.close()
        check("对照：HEAD 的筛选排除这类键盘（Lucky65 录不到的原因）", lname not in head_names, head_names)
    finally:
        lucky.close()

    name, phys = "keymap-test kbd", "keymap-test-%d" % os.getpid()
    kbd = evdev.UInput({E.EV_KEY: sorted(NEW.INJECTABLE)}, name=name, phys=phys)
    try:
        mine, mirror = find_pair(name, phys)
        time.sleep(0.3)
        pick = [(d, g) for d, g in NEW.keyboard_devices() if d.name == name]
        check("虚拟键盘（及镜像）被 keyboard_devices 选中", len(pick) >= 1, pick)
        d = make_daemon({"158": {"action": "passthrough", "label": "返回"}})
        d.key_learn.update(on=True, result=None, error=None, code="158", until=time.time() + 5)
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("res", d.record_once(pick)))
        th.start()
        time.sleep(0.4)
        if mirror is not None:
            check("录制期间镜像被录制方独占（按键不落到桌面）", grabbed_by_other(mirror))
        for code, value in ((E.KEY_LEFTSHIFT, 1), (E.KEY_F24, 1), (E.KEY_F24, 0), (E.KEY_LEFTSHIFT, 0)):
            kbd.write(E.EV_KEY, code, value)
            kbd.syn()
            time.sleep(0.03)
        th.join(6)
        check("录到 shift+f24", out.get("res") == "shift+f24", out)
        check("录到后写入键码 158 的映射", d.cfg["mappings"]["158"] == {"action": "key", "value": "shift+f24",
                                                                 "label": "返回"}, d.cfg["mappings"]["158"])
        if mirror is not None:
            check("录制结束后释放独占", not grabbed_by_other(mirror))
        for dev in (mine, mirror):
            if dev is not None:
                dev.close()
    finally:
        kbd.close()


part_a()
part_b()
print("\n%d 项失败" % len(failures) if failures else "\n全部通过")
sys.exit(1 if failures else 0)
