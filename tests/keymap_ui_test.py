#!/usr/bin/env python3
"""atvmic-ui 按键映射交互回归（目标机离屏运行，不访问真实后端）。

假后端复用新版 atvmicd 的 check_mapping，拒绝时返回与真实 call() 相同的 {"error", "status"}。
覆盖：语音键专用通道、需要参数的动作「待填写」、快捷键提交与拒绝、命令/程序、录制与取消、
学习冲突，以及原有交互回归中未受影响的各项。关键状态写 PNG 到 --snap 目录。

用法：python3 keymap_ui_test.py <atvmic-ui> <atvmicd.py> [--snap DIR]
"""
import copy
import importlib.util
import os
import sys
import tempfile
import time
import types

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

UI_SRC, D_SRC = sys.argv[1], sys.argv[2]
SNAP = sys.argv[sys.argv.index("--snap") + 1] if "--snap" in sys.argv else None

os.environ["HOME"] = tempfile.mkdtemp(prefix="atvmic-ui-test-")
spec = importlib.util.spec_from_file_location("atvmicd_for_ui", D_SRC)
D = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D)

mod = types.ModuleType("atvmicui")
mod.__file__ = UI_SRC
exec(compile(open(UI_SRC, encoding="utf-8").read(), UI_SRC, "exec"), mod.__dict__)

STATE = {
    "link": {"state": "ready", "adapter": "/org/bluez/hci1"},
    "session": {"active": False, "peak": 0, "fps": 0.0, "last": None},
    "hid": {"device": "remote", "grabbed": True, "last_key": None},
    "learn": {"on": False, "until": 0.0, "result": None, "hotspot": None},
    "key_learn": {"on": False, "until": 0.0, "result": None, "error": None, "code": None},
    "config": {"inject_key": 97, "gain_db": 0.0, "max_hold_s": 60, "voice_mode": "toggle",
               "mappings": {"353": {"action": "key", "value": "Return", "label": "确认"},
                            "158": {"action": "passthrough", "label": "返回"},
                            "172": {"action": "passthrough", "label": "主页"},
                            "588": {"action": "app", "value": "/opt/Paseo/Paseo"},
                            "589": {"action": "app", "value": "/usr/bin/google-chrome-stable"}},
               # 与目标机现场一致：yt/nf 已学习，语音键位被误学成了返回键
               "hotspots": {"voice": 158, "yt": 588, "nf": 589}},
    "labels": {"353": "确认", "158": "返回", "164": "播放/暂停", "582": "语音键", "172": "主页"},
}
APPS = [{"name": "Files", "exec": "nautilus"}, {"name": "Terminal", "exec": "gnome-terminal"}]
log = []


def daemon(path, body):
    cfg = STATE["config"]
    if path == "/api/config":
        for k in ("inject_key", "gain_db", "max_hold_s", "voice_mode", "tap_ms"):
            if k in body:
                cfg[k] = body[k]
    elif path == "/api/mapping":
        entry, err = D.check_mapping(body.get("action", "passthrough"), body.get("value", ""))
        if err:
            return {"error": err, "status": 400}
        label = (cfg["mappings"].get(body["code"]) or {}).get("label")
        if label:
            entry["label"] = label
        cfg["mappings"][body["code"]] = entry
    elif path == "/api/mapping/delete":
        cfg["mappings"].pop(body["code"], None)
    elif path == "/api/hotspot/clear":
        cfg["hotspots"].pop(body["hotspot"], None)
    elif path == "/api/learn":
        if body.get("hotspot") in D.CHANNEL_HOTSPOTS:
            return {"error": "语音键走语音通道，不需要学习键码", "status": 400}
        STATE["learn"].update(on=True, result=None, until=time.time() + 25, hotspot=body.get("hotspot"))
    elif path == "/api/learn_key":
        STATE["key_learn"].update(on=True, result=None, error=None, code=body.get("code"),
                                  until=time.time() + 10)
    elif path == "/api/learn_key/cancel":
        if STATE["key_learn"]["on"]:
            STATE["key_learn"].update(on=False, error="已取消")
    return {"ok": True}


def record_result(combo):
    """模拟 atvmicd.finish_record：录到后直接写映射。"""
    kl = STATE["key_learn"]
    code = kl["code"]
    entry = dict(STATE["config"]["mappings"].get(code) or {})
    entry.update(action="key", value=combo)
    STATE["config"]["mappings"][code] = entry
    kl.update(on=False, result=combo, error=None)


def press_key(code, name):
    """模拟学习模式下按遥控器实体键（含冲突判断，与 atvmicd.on_key 一致）。"""
    lr = STATE["learn"]
    if not lr["on"]:
        return
    lr["on"] = False
    spot = lr["hotspot"]
    spots = dict(D.DEFAULT_HOTSPOTS)
    spots.update(STATE["config"]["hotspots"])
    other = next((s for s, c in spots.items() if spot and s != spot and str(c) == str(code)), None)
    if other:
        lr["result"] = {"code": code, "name": name, "hotspot": spot, "conflict": other}
        return
    if spot:
        STATE["config"]["hotspots"][spot] = code
    entry = dict(STATE["config"]["mappings"].get(str(code)) or {"action": "passthrough"})
    entry["label"] = name
    STATE["config"]["mappings"][str(code)] = entry
    lr["result"] = {"code": code, "name": name, "hotspot": spot}


def fake_call_async(path, payload=None, done=None):
    if path == "/api/status":
        res = copy.deepcopy(STATE)
    elif path == "/api/apps":
        res = {"apps": APPS}
    else:
        log.append((path, copy.deepcopy(payload)))
        res = daemon(path, payload or {})
    if done:
        GLib.idle_add(lambda: (done(res), False)[1])


mod.call_async = fake_call_async
mod.call = None


def pump(seconds=0.3):
    end = time.time() + seconds
    while time.time() < end:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.01)


failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  -> " + str(detail)))
    if not cond:
        failures.append(name)


mod.install_css()
ui = mod.AtvUI()
win = Gtk.OffscreenWindow()
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
box.pack_start(ui.header, False, False, 0)
box.pack_start(ui.body, True, True, 0)
win.add(box)
win.set_size_request(1280, 800)
win.show_all()
ui.start()
pump(0.8)


def snap(name):
    if not SNAP:
        return
    os.makedirs(SNAP, exist_ok=True)
    rect = Gdk.Rectangle()
    rect.x, rect.y, rect.width, rect.height = 0, 0, 1280, 800
    for _ in range(2):
        box.size_allocate(rect)
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1280, 800)
    cr = cairo.Context(surf)
    cr.set_source_rgb(0.055, 0.059, 0.067)
    cr.paint()
    box.draw(cr)
    surf.write_to_png(os.path.join(SNAP, name + ".png"))


# 1. 键位命中（原有）
rv = ui.remote
_w, _h, s, ox, oy = rv.layout()
centers = {}
cx, cy, ro, ri = mod.DPAD
centers["ok"] = (cx, cy)
mid = (ro + ri) / 2
centers.update(up=(cx, cy - mid), down=(cx, cy + mid), left=(cx - mid, cy), right=(cx + mid, cy))
for k, (bx, by, _r) in mod.ROUND.items():
    centers[k] = (bx, by)
for k, (y0, y1) in mod.SIDE.items():
    centers[k] = (mod.SIDE_X + 4, (y0 + y1) / 2)
bad = {k: rv.hit(ox + x * s, oy + y * s) for k, (x, y) in centers.items()
       if rv.hit(ox + x * s, oy + y * s) != k}
check("15 个键位中心点击命中正确", not bad and len(centers) == 15, bad)


def click_spot(spot):
    ev = Gdk.Event.new(Gdk.EventType.BUTTON_PRESS)
    ev.x, ev.y = ox + centers[spot][0] * s, oy + centers[spot][1] * s
    rv.on_click(rv, ev)
    pump(0.4)


# 2. 语音键：专用通道，不学习、不绑定
voice = ui.rows["spot:voice"]
check("语音键忽略配置里误绑的 158", ui.spot_code("voice") is None, ui.spot_code("voice"))
check("语音键行显示「语音通道」与固定动作",
      voice.code_lab.get_text() == "语音通道" and voice.act.get_visible_child_name() == "fixed"
      and voice.fixed.get_text() == "语音触发", (voice.code_lab.get_text(), voice.act.get_visible_child_name()))
check("语音键行参数说明跟随语音方式", voice.note.get_text() == "点按开始 / 再按结束", voice.note.get_text())
click_spot("voice")
check("点语音键只选中，不进入学习、不写配置", ui.selected == "spot:voice" and ui.learning is None and log == [],
      (ui.selected, ui.learning, log))
check("语音键详情说明语音通道、隐藏学习/解绑", "语音通道" in ui.det_hint.get_text()
      and not ui.btn_relearn.get_visible() and not ui.btn_unbind.get_visible(), ui.det_hint.get_text())
check("返回行仍是 158 透传（不再与语音键共用）", ui.rows["spot:back"].code == 158
      and ui.rows["spot:back"].combo.get_active_id() == "passthrough")
snap("01-voice-channel")
STATE["config"]["voice_mode"] = "hold"
pump(1.0)
check("切到按住说话后语音键说明更新", voice.note.get_text() == "按住说话", voice.note.get_text())
STATE["config"]["voice_mode"] = "toggle"

# 3. 遍历选中不写配置（原有）；未绑定的「信源」沿用原有的自动学习，语音键不会
for rid in list(ui.rows):
    ui.select(rid)
pump(1.0)
check("快速遍历选中所有行不产生任何请求", log == [], log)
ui.select("spot:source")
pump(0.5)
check("停在未绑定的信源上仍自动进入学习（原有行为）",
      log == [("/api/learn", {"hotspot": "source"})] and ui.learning is not None, log)
ui.learning["until"] = time.time() - 1
pump(1.2)
check("自动学习超时退出", ui.learning is None)
ui.flash = None
log.clear()
# 快速连点：120 ms 内离开未绑定键位，不进入学习、不把选中拽回
ui.select("spot:source")
ui.select("spot:back")
pump(0.5)
check("离开未绑定键位后不自动学习", ui.learning is None and ui.selected == "spot:back" and log == [],
      (ui.learning, ui.selected, log))

# 4. 发送快捷键：空参数不写入，进入待填写
back = ui.rows["spot:back"]
ui.select("spot:back")
back.combo.set_active_id("key")
pump(0.4)
check("选「发送快捷键」且参数为空 → 不写 /api/mapping", log == [], log)
check("参数区显示快捷键输入框和录制按钮", back.param.get_visible_child_name() == "key")
pump(1.8)       # 经过两轮状态刷新
check("刷新后下拉仍停在「发送快捷键」（待填写）",
      back.combo.get_active_id() == "key" and back.pending == "key", (back.combo.get_active_id(), back.pending))
check("后端映射保持透传", STATE["config"]["mappings"]["158"]["action"] == "passthrough")
check("详情提示未生效且仍按透传处理", "还没生效" in ui.det_hint.get_text() and "透传" in ui.det_hint.get_text(),
      ui.det_hint.get_text())
check("圆点保持透传色（未生效）", back.dot.rgb is None, back.dot.rgb)
snap("02-key-pending")

# 5. 填 BackSpace 回车 → 写入
back.key_entry.set_text("BackSpace")
back.key_entry.activate()
pump(0.5)
check("回车提交 BackSpace", log[-1:] == [("/api/mapping", {"code": "158", "action": "key", "value": "BackSpace"})],
      log[-1:])
pump(1.0)
check("提交后退出待填写、后端为 key/BackSpace、保留标签",
      back.pending is None and STATE["config"]["mappings"]["158"] == {"action": "key", "value": "BackSpace",
                                                                         "label": "返回"},
      (back.pending, STATE["config"]["mappings"]["158"]))
n = len(log)
back.key_entry.activate()
pump(0.3)
check("内容没变时再次回车不重复写", len(log) == n, log[n:])

# 6. 无法识别的组合 → 被拒绝，原映射不变
back.key_entry.set_text("ctrl+foo")
back.key_entry.activate()
pump(0.5)
check("无法识别的组合被后端拒绝并提示原因", "无法识别的按键：foo" in ui.det_hint.get_text(), ui.det_hint.get_text())
check("被拒绝后后端仍是 BackSpace", STATE["config"]["mappings"]["158"]["value"] == "BackSpace")
snap("03-key-rejected")

# 7. 清空参数 → 不保存空值，恢复原值
pump(1.0)
n = len(log)
back.key_entry.set_text("")
back.key_entry.activate()
pump(0.4)
check("清空参数回车 → 不写入、恢复 BackSpace",
      len(log) == n and back.key_entry.get_text() == "BackSpace", (log[n:], back.key_entry.get_text()))

# 8. 执行命令：空参数待填写，填写后防抖写入
home = ui.rows["spot:home"]
ui.select("spot:home")
n = len(log)
home.combo.set_active_id("command")
pump(0.4)
check("选「执行命令」且参数为空 → 不写入", len(log) == n and home.pending == "command", log[n:])
home.entry.set_text("xdg-open ~")
pump(1.2)
check("命令防抖后写入", log[-1:] == [("/api/mapping", {"code": "172", "action": "command", "value": "xdg-open ~"})],
      log[-1:])

# 9. 启动程序：不自动选第一个，选了才写入
n = len(log)
home.combo.set_active_id("app")
pump(0.4)
check("选「启动程序」未选程序 → 不写入", len(log) == n and home.pending == "app"
      and home.app_combo.get_active_id() is None, (log[n:], home.app_combo.get_active_id()))
home.app_combo.set_active_id("nautilus")
pump(0.5)
check("选中程序后写入", log[-1:] == [("/api/mapping", {"code": "172", "action": "app", "value": "nautilus"})], log[-1:])

# 10. 禁用：不需要参数，立即写入
home.combo.set_active_id("disabled")
pump(0.4)
check("改为禁用立即写入", log[-1] == ("/api/mapping", {"code": "172", "action": "disabled", "value": ""})
      and home.pending is None, log[-1:])

# 11. 录制：写到对应键，界面不再自己猜是哪一行
ui.select("spot:back")
back.rec_btn.clicked()
pump(0.5)
check("录制写 /api/learn_key 带键码", log[-1] == ("/api/learn_key", {"code": "158"}), log[-1:])
check("录制中按钮变「取消」，其他行录制按钮不可用", back.rec_btn.get_label() == "取消"
      and back.rec_btn.get_sensitive() and not ui.rows["spot:ok"].rec_btn.get_sensitive())
check("录制中详情提示说明独占键盘", "正在录制" in ui.det_hint.get_text(), ui.det_hint.get_text())
snap("04-recording")
record_result("ctrl+shift+t")
pump(1.2)
check("录到后显示结果并写入参数框", "已设为发送 ctrl+shift+t" in ui.det_hint.get_text()
      and back.key_entry.get_text() == "ctrl+shift+t" and back.rec_btn.get_label() == "录制",
      (ui.det_hint.get_text(), back.key_entry.get_text()))

# 12. 录制取消
back.rec_btn.clicked()
pump(0.4)
back.rec_btn.clicked()
pump(1.0)
check("再点一次取消录制", log[-1] == ("/api/learn_key/cancel", {}) and ui.key_learning is None
      and back.rec_btn.get_label() == "录制", (log[-1:], ui.key_learning))
check("取消后映射不变", STATE["config"]["mappings"]["158"]["value"] == "ctrl+shift+t")

# 13. 从待填写状态直接录制
ok_row = ui.rows["spot:ok"]
STATE["config"]["mappings"]["172"] = {"action": "passthrough", "label": "主页"}
pump(1.0)
home.combo.set_active_id("key")
pump(0.4)
check("主页待填写", home.pending == "key")
home.rec_btn.clicked()
pump(0.5)
record_result("super")
pump(1.2)
check("录制完成后待填写解除、动作生效", home.pending is None and home.combo.get_active_id() == "key"
      and STATE["config"]["mappings"]["172"]["value"] == "super", (home.pending, STATE["config"]["mappings"]["172"]))

# 14. 学习冲突
ui.start_learn("spot:mute")
pump(0.4)
press_key(158, "返回")
pump(1.2)
check("学到已被别的键位占用的键 → 提示冲突、不改绑定", "已经绑定在「返回」" in ui.det_hint.get_text()
      and ui.spot_code("mute") == 113 and ui.learning is None, ui.det_hint.get_text())

# 15. 原有交互：清除映射、学习新按键、超时、测试、表单、电平
ui.select("spot:back")
pump(0.2)
ui.btn_clear.clicked()
pump(0.4)
check("清除映射写 /api/mapping/delete", log[-1] == ("/api/mapping/delete", {"code": "158"}), log[-1:])
ui.learn_other_btn.clicked()
pump(0.4)
check("学习新按键写 /api/learn {}", log[-1] == ("/api/learn", {}), log[-1:])
press_key(164, "播放/暂停")
pump(1.2)
check("新键出现在「其他按键」并被选中", "code:164" in ui.rows and ui.selected == "code:164", ui.selected)
ui.start_learn(None)
pump(0.4)
ui.learning["until"] = time.time() - 1
pump(1.2)
check("学习超时后退出学习状态并提示", ui.learning is None and "没有收到按键" in ui.det_hint.get_text(),
      ui.det_hint.get_text())
ui.test_btn.clicked()
pump(0.3)
check("测试写 /api/test", log[-1] == ("/api/test", {}), log[-1:])
ui.inject.set_active_id("29")
pump(0.3)
check("触发键写 /api/config", log[-1] == ("/api/config", {"inject_key": 29}), log[-1:])
STATE["session"].update(active=True, peak=16000, fps=62.4)
pump(1.2)
check("录音中：标题状态与电平刷新", ui.head_text.get_text() == "录音中" and ui.meter.level > 0.5)
STATE["session"].update(active=False, peak=0)
pump(1.5)
check("录音结束后电平回落", ui.meter.level < 0.05, ui.meter.level)

print("\n%d 项失败" % len(failures) if failures else "\n全部通过")
sys.exit(1 if failures else 0)
