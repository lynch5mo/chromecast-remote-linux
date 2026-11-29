#!/usr/bin/env python3
"""离线回归：点按模式的语音键状态机（handle_ctl）。不连蓝牙，不发真键。

由主责的 /tmp/test_toggle.py 改写：把「判定」四条从打印改成断言，并同时跑 HEAD 与新版，
要求两边的操作序列完全一致。用法：python3 test_toggle_asserts.py <新版> <HEAD 版>
"""
import importlib.util
import os
import sys
import tempfile
import threading
import time

os.environ["HOME"] = tempfile.mkdtemp(prefix="atvmic-toggle-")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def run(path, name):
    m = load(path, name)
    d = m.Daemon.__new__(m.Daemon)
    d.cfg = dict(m.DEFAULTS)
    d.cfg["voice_mode"] = "toggle"
    d.link = {"subscribed": True, "state": "ready"}
    d.lock = threading.RLock()
    d.active = False
    d.awaiting_start = 0.0
    d.hold_start = 0.0
    d.session = {"active": False, "frames": 0, "peak": 0, "fps": 0.0, "last": None}
    d.decoder = m.Decoder()
    ops, taps = [], [0]
    d.write_tx = lambda pkt, kind="command": (ops.append(("tx", bytes(pkt).hex(" "))), True)[1]
    d.send_mic_open = lambda: (ops.append(("tx", bytes(d.cfg["mic_open"]).hex(" "))),
                               setattr(d, "awaiting_start", time.time()), True)[2]

    def tap():
        ops.append(("tap", None))
        taps[0] += 1
    d.inject_tap = tap
    d.inject = lambda down: ops.append(("hold", down))
    d.start_player = lambda: None

    steps = []

    def ctl(b, tag):
        d.handle_ctl(bytes(b))
        steps.append((tag, d.active, taps[0], list(ops)))
        ops.clear()

    ctl([0x04, 0x03, 0x02, 0x06], "按下语音键")
    ctl([0x00, 0x02], "松手")
    ctl([0x04, 0x00, 0x02, 0x00], "自己 MIC_OPEN 的回应")
    d.awaiting_start = 0          # 让窗口过期，模拟用户第二次真正按下
    ctl([0x04, 0x03, 0x02, 0x07], "第二次按下")
    return steps


def main():
    new_path, old_path = sys.argv[1], sys.argv[2]
    results = {}
    for tag, path in (("new", new_path), ("head", old_path)):
        steps = run(path, "atvmicd_toggle_" + tag)
        s = {t: (a, n, o) for t, a, n, o in steps}
        checks = [
            ("按下后 active 为 True，且有 1 次 tap，并补发 MIC_OPEN",
             s["按下语音键"][0] is True and s["按下语音键"][1] == 1 and ("tx", "0c 00 01") in s["按下语音键"][2]),
            ("松手后 active 仍为 True，并补发一次开麦",
             s["松手"][0] is True and s["松手"][2] == [("tx", "0c 00 01")]),
            ("回应在窗口内被忽略（taps 不增加、无操作）",
             s["自己 MIC_OPEN 的回应"][1] == 1 and s["自己 MIC_OPEN 的回应"][2] == []),
            ("第二次按下后 active 为 False，taps 再 +1，并发 MIC_CLOSE",
             s["第二次按下"][0] is False and s["第二次按下"][1] == 2 and ("tx", "0d 00 01") in s["第二次按下"][2]),
        ]
        results[tag] = steps
        for name, ok in checks:
            print("%s [%s] %s" % ("PASS" if ok else "FAIL", tag, name))
            if not ok:
                print("   steps:", steps)
                sys.exit(1)
    same = [(t, a, n, o) for t, a, n, o in results["new"]] == [(t, a, n, o) for t, a, n, o in results["head"]]
    print("%s 新版与 HEAD 的操作序列完全一致" % ("PASS" if same else "FAIL"))
    for t, a, n, o in results["new"]:
        print("   %-12s active=%s taps=%d ops=%s" % (t, a, n, o))
    sys.exit(0 if same else 1)


if __name__ == "__main__":
    main()
