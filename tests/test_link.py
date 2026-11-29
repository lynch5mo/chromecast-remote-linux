#!/usr/bin/env python3
"""链路维护离线回归（目标机运行，不连蓝牙、不调用任何 BlueZ 方法）。

用假 BlueZ 状态序列与模拟时钟驱动 Daemon.maintain_link，验证：
从不主动断开/连接；半连接只等待；双适配器跟随真正就绪的那个；订阅有退避与次数上限；
「订阅即断」不会死循环；断开后回连能无人值守地重新订阅；订阅失败不泄漏 fd。

用法：python3 test_link.py <新版 atvmicd.py> <HEAD 版 atvmicd.py>
"""
import ast
import importlib.util
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock

NEW_PATH, OLD_PATH = sys.argv[1], sys.argv[2]
sys.argv = sys.argv[:1]
os.environ["HOME"] = tempfile.mkdtemp(prefix="atvmic-link-")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


NEW = load(NEW_PATH, "atvmicd_link_new")
H0 = "/org/bluez/hci0/dev_B5_06_10_45_F2_52"
H1 = "/org/bluez/hci1/dev_B5_06_10_45_F2_52"


def dev(path, connected, resolved):
    return {"path": path, "adapter": path.split("/dev_")[0], "address": "B5:06:10:45:F2:52",
            "connected": connected, "resolved": resolved}


class Harness:
    """包一层 Daemon：BlueZ 状态由测试给定，subscribe 只记录调用。"""

    def __init__(self, fail=None):
        d = NEW.Daemon.__new__(NEW.Daemon)
        d.cfg = dict(NEW.DEFAULTS)
        d.cfg["address"] = "B5:06:10:45:F2:52"
        d.lock = threading.RLock()
        d.link = {"state": "init", "adapter": "", "subscribed": False, "connected": False,
                  "resolved": False, "peer": "", "since": 0}
        d.fds, d.chars, d.tx = {}, {}, None
        d.sub_path, d.sub_attempts, d.sub_next_try, d.sub_since = None, 0, 0.0, 0.0
        d.sub_gave_up, d.epoch_key, d.half_open, d.sub_last_err = False, None, None, None
        d.bluez_seen, d.noted, d.kick_pending = {}, set(), False
        d.active = False
        self.stops = []
        d.stop_session = lambda why: self.stops.append(why)
        self.cands = []
        d.bluez_devices = lambda: (list(self.cands), {})
        self.calls = []
        self.fail = fail            # None=成功；字符串=失败原因；"eof"=成功后立刻断
        self.rfds = []

        def fake_subscribe(cur, objects=None):
            self.calls.append((self.now, cur["path"]))
            if self.fail and self.fail != "eof":
                return self.fail
            r, w = os.pipe()
            os.close(w)
            self.rfds.append(r)
            with d.lock:
                d.fds = {r: "ctl"}
                d.sub_path = cur["path"]
                d.link["subscribed"] = True
                d.link["state"] = "ready"
            return None
        d.subscribe = fake_subscribe
        self.d = d
        self.now = 1000.0
        self.logs = []

    def tick(self, seconds=2.0, eof_after=False):
        with unittest.mock.patch.object(NEW, "log", lambda m: self.logs.append(m)):
            self.d.maintain_link(now=self.now)
            if eof_after and self.d.fds:
                self.d.drop_link("eof")
        self.now += seconds

    def run(self, seconds, step=2.0, **kw):
        end = self.now + seconds
        while self.now < end:
            self.tick(step, **kw)


class StaticGuarantee(unittest.TestCase):
    def methods(self, path):
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("call_sync", "call", "call_with_unix_fd_list_sync",
                                           "call_with_unix_fd_list") \
                    and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                names.add(node.args[0].value)
        return names

    def test_only_read_and_subscribe_methods(self):
        new = self.methods(NEW_PATH)
        self.assertEqual(new, {"GetManagedObjects", "AcquireNotify", "WriteValue"},
                         "守护进程只能读 BlueZ 对象、订阅通知、向遥控器写 ATVV 命令")
        old = self.methods(OLD_PATH)
        self.assertTrue({"Disconnect", "Connect"} <= old, "对照：HEAD 会主动断开再连接")
        with open(NEW_PATH, encoding="utf-8") as fh:
            src = fh.read()
        for word in ('"Disconnect"', '"Connect"', '"RemoveDevice"', '"Powered"', '"Trusted"', '"Blocked"'):
            self.assertNotIn(word, src)


class Policy(unittest.TestCase):
    def test_absent(self):
        h = Harness()
        h.tick()
        self.assertEqual(h.d.link["state"], "absent")
        self.assertEqual(h.calls, [])

    def test_half_open_only_waits(self):
        h = Harness()
        h.cands = [dev(H1, True, False)]
        h.run(120)
        self.assertEqual(h.d.link["state"], "waiting")
        self.assertEqual(h.calls, [], "服务未解析时不订阅、不做任何恢复动作")
        notes = [m for m in h.logs if "仍未解析" in m]
        self.assertEqual(len(notes), 1, "半连接只记一次说明")

    def test_dual_adapter_follows_ready_one(self):
        h = Harness()
        h.cands = [dev(H0, True, False), dev(H1, False, False)]     # 目标机现场：hci0 陈旧「已连接」
        h.run(10)
        self.assertEqual((h.d.link["peer"], h.d.link["state"], h.calls), (H0, "waiting", []))
        h.cands = [dev(H0, True, False), dev(H1, True, True)]       # 遥控器从 hci1 回连
        h.tick()
        self.assertEqual(h.calls, [(h.now - 2, H1)])
        self.assertEqual((h.d.link["peer"], h.d.link["state"], h.d.sub_path), (H1, "ready", H1))
        self.assertEqual(h.d.link["adapter"], "/org/bluez/hci1")
        self.assertEqual([x["adapter"] for x in h.d.link["devices"]], ["hci0", "hci1"])

    def test_subscribe_backoff_and_cap(self):
        h = Harness(fail="NotPermitted")
        h.cands = [dev(H1, True, True)]
        start = h.now
        h.run(600)
        times = [round(t - start) for t, _ in h.calls]
        self.assertEqual(times, [0, 2, 6, 14, 30, 62], "退避 2/4/8/16/32 秒，最多 6 次")
        self.assertTrue(h.d.sub_gave_up)
        self.assertEqual(h.d.link["state"], "subscribe-failed")
        self.assertEqual(sum("停止重试" in m for m in h.logs), 1)
        self.assertEqual(len(h.calls), 6, "放弃后 10 分钟内不再尝试")
        # 遥控器断开再回连 = 新的连接周期，重新开始尝试
        h.cands = [dev(H1, False, False)]
        h.tick()
        h.cands = [dev(H1, True, True)]
        n = len(h.calls)
        h.tick()
        self.assertEqual(len(h.calls), n + 1)
        self.assertFalse(h.d.sub_gave_up)

    def test_subscribe_then_eof_is_capped(self):
        h = Harness(fail="eof")
        h.cands = [dev(H1, True, True)]
        h.run(600, eof_after=True)
        self.assertEqual(len(h.calls), NEW.SUBSCRIBE_MAX_ATTEMPTS, "订阅即断也不会死循环")
        self.assertTrue(h.d.sub_gave_up)

    def test_healthy_subscription_resets_counter(self):
        h = Harness()
        h.cands = [dev(H1, True, True)]
        h.tick()
        self.assertEqual(h.d.sub_attempts, 1)
        h.run(32)
        self.assertEqual(h.d.sub_attempts, 0, "稳定 30 秒后计数清零")
        h.d.drop_link("eof")
        n = len(h.calls)
        h.tick()
        self.assertEqual(len(h.calls), n + 1, "偶发断开后立即重订")

    def test_sleep_and_wake_unattended(self):
        h = Harness()
        h.cands = [dev(H1, True, True)]
        h.tick()
        self.assertEqual(h.d.link["state"], "ready")
        h.cands = [dev(H1, False, False)]       # 遥控器休眠断开
        h.run(1800, step=2.0)
        self.assertEqual((h.d.link["state"], h.d.fds, len(h.calls)), ("waiting", {}, 1))
        self.assertIn("link-down", h.stops)
        h.cands = [dev(H1, True, False)]        # 按键唤醒：先连上，再解析服务
        h.tick(0.5)
        h.cands = [dev(H1, True, True)]
        h.tick()
        self.assertEqual((h.d.link["state"], len(h.calls)), ("ready", 2), "无人干预回到 ready 并重新订阅")
        self.assertTrue(any("已连接，服务已解析" in m for m in h.logs))

    def test_switch_adapter_while_subscribed(self):
        h = Harness()
        h.cands = [dev(H1, True, True), dev(H0, False, False)]
        h.tick()
        h.cands = [dev(H1, False, False), dev(H0, True, True)]
        h.tick()
        self.assertEqual((h.d.sub_path, [p for _, p in h.calls]), (H0, [H1, H0]))


class SubscribeNoLeak(unittest.TestCase):
    def test_partial_acquire_closes_fd(self):
        d = NEW.Daemon.__new__(NEW.Daemon)
        d.cfg = dict(NEW.DEFAULTS)
        d.lock = threading.RLock()
        d.link = {}
        d.bus = None
        d.collect_chars = lambda path, objects=None: {"tx": path + "/t", "audio": path + "/a", "ctl": path + "/c"}
        opened = []

        def acquire(path):
            if path.endswith("/c"):
                r, w = os.pipe()
                os.close(w)
                opened.append(r)
                return r
            raise RuntimeError("org.bluez.Error.NotPermitted: Notify acquired")
        d.acquire = acquire
        with unittest.mock.patch.object(NEW.Gio.DBusProxy, "new_sync", lambda *a, **k: object()):
            err = d.subscribe(dev(H1, True, True), {})
        self.assertIn("NotPermitted", err)
        with self.assertRaises(OSError):
            os.fstat(opened[0])             # 已关闭，不会让下次 AcquireNotify 报「已被获取」
        self.assertFalse(getattr(d, "fds", {}))


class SignalFilter(unittest.TestCase):
    def test_only_our_device_kicks(self):
        d = NEW.Daemon.__new__(NEW.Daemon)
        d.cfg = {"address": "B5:06:10:45:F2:52"}
        got = {}

        class Bus:
            def signal_subscribe(self, sender, iface, member, path, arg0, flags, cb):
                got.update(sender=sender, iface=iface, member=member, arg0=arg0, cb=cb)
                return 1
        d.bus = Bus()
        kicks = []
        d.kick = lambda: kicks.append(1)
        d.watch_bluez()
        self.assertEqual((got["sender"], got["member"], got["arg0"]),
                         ("org.bluez", "PropertiesChanged", "org.bluez.Device1"))
        got["cb"](None, ":1.2", "/org/bluez/hci0/dev_07_55_85_BA_56_2F", "", "", None)
        self.assertEqual(kicks, [], "别的设备（如键盘）的变化不触发")
        got["cb"](None, ":1.2", H0, "", "", None)
        self.assertEqual(kicks, [1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
