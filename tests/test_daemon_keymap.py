#!/usr/bin/env python3
"""atvmicd 按键映射离线回归（目标机运行，需要 python3-evdev 与 gi，不碰蓝牙、不发真键）。

用法：python3 test_daemon_keymap.py <新版 atvmicd.py> <HEAD 版 atvmicd.py>
HOME 指向临时目录，不读写真实配置。
"""
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

NEW_PATH = sys.argv[1] if len(sys.argv) > 1 else "/tmp/keymap-fix/atvmicd.py"
OLD_PATH = sys.argv[2] if len(sys.argv) > 2 else "/tmp/keymap-fix/atvmicd_head.py"
sys.argv = sys.argv[:1]

TMP_HOME = tempfile.mkdtemp(prefix="atvmic-test-home-")
os.environ["HOME"] = TMP_HOME


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


NEW = load(NEW_PATH, "atvmicd_new")
OLD = load(OLD_PATH, "atvmicd_old")
E = NEW.evdev.ecodes
assert NEW.CONFIG_PATH.startswith(TMP_HOME), NEW.CONFIG_PATH


class FakeUInput:
    """记录 write/syn 调用序列，代替真实 uinput。"""

    def __init__(self):
        self.calls = []

    def write(self, etype, code, value):
        self.calls.append(("w", etype, code, value))

    def syn(self):
        self.calls.append(("syn",))


def make_daemon(mod, mappings, voice_mode="toggle"):
    d = mod.Daemon.__new__(mod.Daemon)
    d.cfg = dict(mod.DEFAULTS)
    d.cfg["mappings"] = json.loads(json.dumps(mappings))
    d.cfg["hotspots"] = dict(mod.DEFAULT_HOTSPOTS)
    d.cfg["voice_mode"] = voice_mode
    d.lock = threading.RLock()
    d.learn = {"on": False, "until": 0.0, "result": None, "hotspot": None}
    d.hid = {"device": "", "grabbed": False, "last_key": None}
    d.key_learn = {"on": False, "until": 0.0, "result": None, "error": None, "code": None}
    d.key_learn_evt = threading.Event()
    d.warned = set()
    d.injector_lock = threading.Lock()
    d.injector = FakeUInput()
    d.ui = FakeUInput()
    d.active = False
    d.sessions = []
    d.start_session = lambda source="映射键": d.sessions.append("start")
    d.stop_session = lambda why: d.sessions.append("stop:" + why)
    d.env = dict(os.environ)
    return d


LIVE_LIKE = {   # 与目标机当前配置同形（含主责留下的空参数条目）
    "103": {"action": "passthrough", "label": "方向上"},
    "353": {"action": "key", "value": "Return", "label": "确认"},
    "158": {"action": "key", "value": "BackSpace"},
    "172": {"action": "key", "value": ""},
    "588": {"action": "app", "value": "/opt/Paseo/Paseo"},
    "113": {"action": "disabled"},
    "200": {"action": "key", "value": "ctrl+v"},
    "201": {"action": "trigger"},
    "202": {"action": "command", "value": "true"},
}


class KeyTable(unittest.TestCase):
    def test_esc_restored(self):
        self.assertEqual(NEW.KEY_NAMES["esc"], 1)
        self.assertEqual(NEW.KEY_NAMES["escape"], 1)
        self.assertIn(1, NEW.INJECTABLE)
        self.assertNotIn("esc", OLD.KEY_NAMES, "HEAD 里 esc 被别名补丁覆盖成 None 后删掉了")

    def test_no_invalid_codes(self):
        k_max = E.KEY_MAX
        self.assertTrue(all(0 < c < k_max for c in NEW.INJECTABLE))
        btn = [c for c in NEW.INJECTABLE if 0x100 <= c < 0x160 or 0x2c0 <= c < 0x2e8]
        self.assertEqual(btn, [], "可发送键里不能有鼠标/手柄键")

    def test_backward_compatible_names(self):
        """HEAD 能解析的每个名字，新版解析成同一个键码（已有配置不受影响）。"""
        diff = {n: (c, NEW.KEY_NAMES.get(n)) for n, c in OLD.KEY_NAMES.items() if NEW.KEY_NAMES.get(n) != c}
        self.assertEqual(diff, {})

    def test_injector_codes_superset(self):
        old = set(OLD.KEY_NAMES.values())
        self.assertTrue(old <= NEW.INJECTABLE)
        self.assertEqual(NEW.INJECTABLE - old, {1}, "新版注入设备只多出 KEY_ESC")

    def test_round_trip_every_key(self):
        bad = {c: NEW.PRIMARY_NAME[c] for c in NEW.INJECTABLE if NEW.parse_combo(NEW.PRIMARY_NAME[c]) != [c]}
        self.assertEqual(bad, {})

    def test_parse(self):
        p = NEW.parse_combo
        self.assertEqual(p("BackSpace"), [14])
        self.assertEqual(p("Return"), [28])
        self.assertEqual(p("ctrl+shift+t"), [29, 42, 20])
        self.assertEqual(p(" Ctrl + V "), [29, 47])
        self.assertEqual(p("alt+Left"), [56, 105])
        self.assertEqual(p("super"), [125])
        self.assertEqual(p("F5"), [63])
        self.assertEqual(p("esc"), [1])
        self.assertEqual(p("ctrl+ctrl+c"), [29, 46])
        self.assertEqual(p("ctrl+foo"), [], "有无法识别的片段就整体作废")
        self.assertEqual(NEW.parse_combo_checked("ctrl+foo"), ([29], ["foo"]))
        self.assertEqual(p(""), [])
        self.assertEqual(p("+"), [])
        self.assertEqual(p("9999"), [], "超出范围的数字键码不接受")

    def test_format(self):
        f = NEW.format_combo
        self.assertEqual(f([20, 42, 29]), "ctrl+shift+t")
        self.assertEqual(f([97, 105]), "rightctrl+left")
        self.assertEqual(f([14]), "backspace")
        self.assertEqual(f([113]), "mute")
        self.assertEqual(f([125]), "super")


class Mapping(unittest.TestCase):
    def test_check_mapping(self):
        c = NEW.check_mapping
        self.assertIsNotNone(c("key", "")[1])
        self.assertIsNotNone(c("key", "   ")[1])
        self.assertIn("foo", c("key", "ctrl+foo")[1])
        self.assertIsNotNone(c("command", " ")[1])
        self.assertIsNotNone(c("app", "")[1])
        self.assertIsNotNone(c("bogus", "x")[1])
        self.assertEqual(c("key", "BackSpace"), ({"action": "key", "value": "BackSpace"}, None))
        self.assertEqual(c("trigger", ""), ({"action": "trigger"}, None))
        self.assertEqual(c("passthrough", None), ({"action": "passthrough"}, None))
        self.assertEqual(c("disabled"), ({"action": "disabled"}, None))

    def test_sanitize(self):
        cfg = {"mappings": {
            "158": {"action": "key", "value": "BackSpace", "label": "返回"},
            "172": {"action": "key", "value": "", "label": "主页"},
            "353": {"action": "key", "value": "Return", "label": "确认"},
            "588": {"action": "app", "value": "/opt/Paseo/Paseo"},
            "999": {"action": "key", "value": "ctrl+foo"},
            "998": {"action": "command", "value": ""},
            "201": {"action": "trigger", "value": ""},
        }, "hotspots": {"voice": 158, "back": 158, "yt": 588}}
        before = json.loads(json.dumps(cfg))
        notes = NEW.sanitize_config(cfg)
        m = cfg["mappings"]
        self.assertEqual(len(notes), 4, notes)
        self.assertEqual(m["172"], {"action": "passthrough", "label": "主页"})
        self.assertEqual(m["999"], {"action": "passthrough"})
        self.assertEqual(m["998"], {"action": "passthrough"})
        for code in ("158", "353", "588", "201"):
            self.assertEqual(m[code], before["mappings"][code], "可执行的条目原样保留")
        self.assertEqual(cfg["hotspots"], {"back": 158, "yt": 588})
        self.assertEqual(NEW.sanitize_config(cfg), [], "第二次运行无改动")

    def test_load_config_sanitizes_and_saves(self):
        os.makedirs(NEW.CONFIG_DIR, exist_ok=True)
        with open(NEW.CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump({"mappings": {"172": {"action": "key", "value": ""}}, "hotspots": {"voice": 158}}, fh)
        cfg = NEW.load_config()
        self.assertEqual(cfg["mappings"]["172"], {"action": "passthrough"})
        with open(NEW.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertNotIn("voice", saved["hotspots"])
        os.remove(NEW.CONFIG_PATH)


class OnKey(unittest.TestCase):
    def run_both(self, code, value, mappings=LIVE_LIKE):
        """同一按键事件分别交给 HEAD 与新版，返回两边的注入/透传序列。"""
        out = []
        for mod in (OLD, NEW):
            d = make_daemon(mod, mappings)
            d.learn = {"on": False, "until": 0.0, "result": None, "hotspot": None}
            popen = []
            with unittest.mock.patch.object(mod.subprocess, "Popen",
                                            lambda *a, **k: popen.append((a, k.get("shell")))):
                d.on_key(code, value)
            out.append((d.injector.calls, d.ui.calls, d.sessions, popen))
        return out

    def test_return_identical_to_head(self):
        old, new = self.run_both(353, 1)
        self.assertEqual(new, old)
        self.assertEqual(new[0], [("w", E.EV_KEY, 28, 1), ("syn",), ("w", E.EV_KEY, 28, 0), ("syn",)])

    def test_backspace_sent_on_press_only(self):
        for value, want in ((1, [("w", E.EV_KEY, 14, 1), ("syn",), ("w", E.EV_KEY, 14, 0), ("syn",)]),
                            (0, []), (2, [])):
            old, new = self.run_both(158, value)
            self.assertEqual(new[0], want, value)
            self.assertEqual(new, old, "BackSpace 的发送逻辑与 HEAD 一致（HEAD 的问题不在这一步）")

    def test_app_and_command_identical(self):
        for code in (588, 202):
            old, new = self.run_both(code, 1)
            self.assertEqual(new, old)
            self.assertEqual(len(new[3]), 1)

    def test_trigger_and_disabled_and_passthrough_identical(self):
        for code in (201, 113, 103, 999):
            for value in (1, 0):
                old, new = self.run_both(code, value)
                self.assertEqual(new, old, (code, value))

    def test_empty_key_falls_back_to_passthrough(self):
        _old, new = self.run_both(172, 1)
        self.assertEqual(new[0], [])
        self.assertEqual(new[1], [("w", E.EV_KEY, 172, 1), ("syn",)])

    def test_unparseable_key_not_swallowed(self):
        maps = {"300": {"action": "key", "value": "ctrl+foo"}}
        old, new = self.run_both(300, 1, maps)
        self.assertEqual(new[1], [("w", E.EV_KEY, 300, 1), ("syn",)], "不可执行的条目按透传处理")
        self.assertEqual(old[0], [("w", E.EV_KEY, 29, 1), ("syn",), ("w", E.EV_KEY, 29, 0), ("syn",)],
                         "HEAD 会只发出半个组合（ctrl）")

    def test_combo_each_key_synced(self):
        _old, new = self.run_both(200, 1)
        self.assertEqual(new[0], [("w", E.EV_KEY, 29, 1), ("syn",), ("w", E.EV_KEY, 47, 1), ("syn",),
                                  ("w", E.EV_KEY, 47, 0), ("syn",), ("w", E.EV_KEY, 29, 0), ("syn",)])

    def test_learn_conflict_and_expiry(self):
        d = make_daemon(NEW, LIVE_LIKE)
        d.learn = {"on": True, "until": time.time() + 20, "result": None, "hotspot": "home"}
        d.on_key(158, 1)
        self.assertEqual(d.learn["result"]["conflict"], "back")
        self.assertEqual(d.cfg["hotspots"]["home"], 172, "冲突时不改绑定")
        d.learn = {"on": True, "until": time.time() + 20, "result": None, "hotspot": "yt"}
        d.on_key(588, 1)
        self.assertEqual(d.cfg["hotspots"]["yt"], 588)
        d.learn = {"on": True, "until": time.time() - 1, "result": None, "hotspot": "nf"}
        d.injector.calls.clear()
        d.on_key(158, 1)
        self.assertFalse(d.learn["on"])
        self.assertIsNone(d.learn["result"], "过期的学习不吞键")
        self.assertEqual(d.injector.calls[0], ("w", E.EV_KEY, 14, 1))


class Tracker(unittest.TestCase):
    def feed(self, seq):
        t = NEW.ComboTracker()
        results = [t.feed(c, v) for c, v in seq]
        return [r for r in results if r]

    def test_sequences(self):
        K = E
        cases = [
            ([(K.KEY_LEFTCTRL, 1), (K.KEY_LEFTSHIFT, 1), (K.KEY_T, 1), (K.KEY_T, 0),
              (K.KEY_LEFTSHIFT, 0), (K.KEY_LEFTCTRL, 0)], ["ctrl+shift+t"]),
            ([(K.BTN_LEFT, 1), (K.BTN_LEFT, 0), (K.KEY_BACKSPACE, 1), (K.KEY_BACKSPACE, 0)], ["backspace"]),
            ([(K.KEY_RIGHTCTRL, 1), (K.KEY_LEFT, 1), (K.KEY_LEFT, 0), (K.KEY_RIGHTCTRL, 0)], ["rightctrl+left"]),
            ([(K.KEY_LEFTMETA, 1), (K.KEY_LEFTMETA, 0)], ["super"]),
            ([(K.KEY_A, 1), (K.KEY_A, 2), (K.KEY_A, 2), (K.KEY_A, 0)], ["a"]),
            ([(K.KEY_X, 0), (K.KEY_Y, 1), (K.KEY_Y, 0)], ["y"]),
            ([(K.KEY_ESC, 1), (K.KEY_ESC, 0)], ["esc"]),
            ([(K.KEY_F12, 1), (K.KEY_F12, 0)], ["f12"]),
            ([(K.KEY_SELECT, 1), (K.KEY_SELECT, 0)], ["select"]),
            ([(K.KEY_LEFTALT, 1), (K.KEY_F4, 1), (K.KEY_LEFTALT, 0), (K.KEY_F4, 0)], ["alt+f4"]),
            ([(K.BTN_LEFT, 1), (K.BTN_RIGHT, 1), (K.BTN_RIGHT, 0), (K.BTN_LEFT, 0)], []),
        ]
        for seq, want in cases:
            self.assertEqual(self.feed(seq), want, seq)

    def test_result_parses_back(self):
        t = NEW.ComboTracker()
        seq = [(E.KEY_LEFTCTRL, 1), (E.KEY_LEFTALT, 1), (E.KEY_DELETE, 1),
               (E.KEY_DELETE, 0), (E.KEY_LEFTALT, 0), (E.KEY_LEFTCTRL, 0)]
        res = [t.feed(c, v) for c, v in seq][-1]
        self.assertEqual(NEW.parse_combo(res), [29, 56, 111])


class FakeKbd:
    """可 select 的假键盘：fileno 来自 pipe，事件按时间表投递。"""

    def __init__(self, name, schedule, held_until=0.0):
        self.name = name
        self.r, self.w = os.pipe()
        self.schedule = list(schedule)
        self.held_until = held_until
        self.grab_log = []
        self.t0 = time.time()
        self.closed = False
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for delay in [d for d, _ev in self.schedule]:     # 复制一份：读取端会 pop 原列表
            time.sleep(delay)
            os.write(self.w, b"x")

    def fileno(self):
        return self.r

    def active_keys(self):
        return [30] if time.time() - self.t0 < self.held_until else []

    def grab(self):
        self.grab_log.append(("grab", round(time.time() - self.t0, 2)))

    def ungrab(self):
        self.grab_log.append(("ungrab", round(time.time() - self.t0, 2)))

    def read(self):
        os.read(self.r, 1)
        _delay, (code, value) = self.schedule.pop(0)
        return [NEW.evdev.InputEvent(0, 0, E.EV_KEY, code, value)]

    def close(self):
        self.closed = True


class Record(unittest.TestCase):
    def setUp(self):
        self.d = make_daemon(NEW, {"158": {"action": "passthrough", "label": "返回"}})

    def start(self, seconds=3.0):
        self.d.key_learn.update(on=True, result=None, error=None, code="158", until=time.time() + seconds)

    def test_ctrl_v_with_grab_policy(self):
        kb = FakeKbd("kbd", [(0.05, (E.KEY_LEFTCTRL, 1)), (0.02, (E.KEY_V, 1)),
                             (0.02, (E.KEY_V, 0)), (0.02, (E.KEY_LEFTCTRL, 0))])
        mouse = FakeKbd("mouse-ish", [])
        self.start()
        res = self.d.record_once([(kb, True), (mouse, False)])
        self.assertEqual(res, "ctrl+v")
        self.assertEqual([x[0] for x in kb.grab_log], ["grab", "ungrab"])
        self.assertEqual(mouse.grab_log, [], "带指针轴的设备不独占")
        self.assertTrue(kb.closed and mouse.closed)
        self.assertEqual(self.d.cfg["mappings"]["158"], {"action": "key", "value": "ctrl+v", "label": "返回"})
        self.assertEqual((self.d.key_learn["on"], self.d.key_learn["result"]), (False, "ctrl+v"))

    def test_wait_for_release_before_grab(self):
        kb = FakeKbd("kbd", [(0.5, (E.KEY_F5, 1)), (0.02, (E.KEY_F5, 0))], held_until=0.3)
        self.start()
        res = self.d.record_once([(kb, True)])
        self.assertEqual(res, "f5")
        self.assertGreaterEqual(kb.grab_log[0][1], 0.3, "按着键时不独占")

    def test_mouse_buttons_ignored_then_timeout(self):
        kb = FakeKbd("kbd", [(0.05, (E.BTN_LEFT, 1)), (0.02, (E.BTN_LEFT, 0))])
        self.start(seconds=0.6)
        res = self.d.record_once([(kb, True)])
        self.assertIsNone(res)
        self.assertEqual(self.d.key_learn["error"], "没有收到键盘按键")
        self.assertEqual(self.d.cfg["mappings"]["158"], {"action": "passthrough", "label": "返回"})

    def test_cancel(self):
        kb = FakeKbd("kbd", [])
        self.start(seconds=5)
        threading.Timer(0.3, lambda: self.d.key_learn.update(on=False, error="已取消")).start()
        t0 = time.time()
        res = self.d.record_once([(kb, True)])
        self.assertIsNone(res)
        self.assertLess(time.time() - t0, 1.5)
        self.assertEqual(self.d.key_learn["error"], "已取消")
        self.assertEqual([x[0] for x in kb.grab_log], ["grab", "ungrab"])


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = make_daemon(NEW, {"158": {"action": "passthrough", "label": "返回"}})
        d.cfg["http_port"] = free_port()
        d.cfg["bind"] = "127.0.0.1"
        d.link = {"state": "ready"}
        d.session = {"active": False}
        d.dropped = 0
        d.gain = 1.0
        cls.d = d
        threading.Thread(target=d.http_loop, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % d.cfg["http_port"]
        for _ in range(50):
            try:
                urllib.request.urlopen(cls.base + "/api/keys", timeout=0.2)
                break
            except Exception:
                time.sleep(0.05)

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=2) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_mapping_validation(self):
        st, body = self.post("/api/mapping", {"code": "158", "action": "key", "value": ""})
        self.assertEqual(st, 400)
        self.assertIn("BackSpace", body["error"])
        self.assertEqual(self.d.cfg["mappings"]["158"], {"action": "passthrough", "label": "返回"}, "拒绝时不改原映射")
        st, body = self.post("/api/mapping", {"code": "158", "action": "key", "value": "ctrl+foo"})
        self.assertEqual((st, "foo" in body["error"]), (400, True))
        st, _ = self.post("/api/mapping", {"code": "158", "action": "app", "value": ""})
        self.assertEqual(st, 400)
        st, _ = self.post("/api/mapping", {"code": "x", "action": "passthrough"})
        self.assertEqual(st, 400)
        st, body = self.post("/api/mapping", {"code": "158", "action": "key", "value": "BackSpace"})
        self.assertEqual(st, 200)
        self.assertEqual(self.d.cfg["mappings"]["158"], {"action": "key", "value": "BackSpace", "label": "返回"},
                         "保存时保留标签")
        st, _ = self.post("/api/mapping", {"code": "158", "action": "disabled", "value": ""})
        self.assertEqual((st, self.d.cfg["mappings"]["158"]), (200, {"action": "disabled", "label": "返回"}))

    def test_learn_voice_rejected(self):
        st, body = self.post("/api/learn", {"hotspot": "voice"})
        self.assertEqual(st, 400)
        self.assertFalse(self.d.learn["on"])
        st, _ = self.post("/api/learn", {"hotspot": "home"})
        self.assertEqual((st, self.d.learn["on"]), (200, True))
        self.d.learn["on"] = False

    def test_learn_key_and_cancel(self):
        st, _ = self.post("/api/learn_key", {"code": "abc"})
        self.assertEqual(st, 400)
        st, _ = self.post("/api/learn_key", {"code": "158"})
        self.assertEqual(st, 200)
        kl = self.d.key_learn
        self.assertEqual((kl["on"], kl["code"], kl["result"], kl["error"]), (True, "158", None, None))
        self.assertTrue(self.d.key_learn_evt.is_set())
        self.assertLessEqual(kl["until"] - time.time(), 10.1)
        st, _ = self.post("/api/learn_key/cancel", {})
        self.assertEqual((st, kl["on"], kl["error"]), (200, False, "已取消"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
