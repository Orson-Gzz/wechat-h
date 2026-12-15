#!/usr/bin/env python3
"""macOS 微信：python3 wechat_send.py '{"to":"联系人备注","content":"你好"}'"""
import argparse
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager

BUNDLE = "com.tencent.xinWeChat"
SEARCH, RESULT, EDITOR = (144, 65), (152, 142), (354, 970)
DRIVER = shutil.which("cua-driver") or str(Path.home() / ".local/bin/cua-driver")
SESSION = "wx-" + uuid.uuid4().hex[:12]


def cua(tool, **args):
    # 通过 stdin 传参，避免把消息写入 cua-driver 的命令行。
    p = subprocess.run([DRIVER, "call", tool], capture_output=True, timeout=30,
                       input=json.dumps(dict(args, session=SESSION)).encode())
    if not p.stdout or (p.returncode and tool != "bring_to_front"):
        raise RuntimeError(f"CUA {tool} 调用失败，检查 cua-driver status 和系统权限")
    data = json.loads(p.stdout)
    if data.get("ok") is False or data.get("error"):
        raise RuntimeError(f"CUA {tool} 失败：{data.get('code') or data.get('failed_step')}")
    return data


def mac(script):
    return json.loads(subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
        capture_output=True, check=True, timeout=45).stdout)


def target(w):
    return {"pid": w["pid"], "window_id": w["window_id"]}


def windows(**args):
    return cua("list_windows", **args)["windows"]


def active():
    pid = next((a["pid"] for a in cua("list_apps")["apps"] if a["active"]), None)
    if not pid:
        raise RuntimeError("未能确定前台应用")
    return pid


def initialize():
    def main_window():
        matches = [w for w in windows(app=BUNDLE)
                   if w["layer"] == 0 and w["title"] in ("微信", "WeChat")
                   and w["bounds"]["width"] >= 500 and w["bounds"]["height"] >= 400]
        if len(matches) > 1:
            raise RuntimeError("找到多个微信主窗口，无法确定目标")
        return matches[0] if matches else None

    w = main_window()
    if not w:
        cua("launch_app", bundle_id=BUNDLE)
        for _ in range(20):
            time.sleep(.25)
            w = main_window()
            if w:
                break
    if not w:
        raise RuntimeError("未找到微信主窗口，请先登录微信")
    # AppKit 原点在左下角，CUA 的原点在左上角。全屏窗口可能覆盖 Dock。
    rect = mac("""ObjC.import('AppKit')
    const s = $.NSScreen.screens.objectAtIndex(0), v = s.visibleFrame
    JSON.stringify({x:v.origin.x, y:s.frame.size.height-v.origin.y-v.size.height,
                    width:v.size.width, height:v.size.height})""")

    def maximized(b):
        return (abs(b["x"]-rect["x"]) <= 2 and abs(b["y"]-rect["y"]) <= 2
                and b["width"] >= rect["width"]-2 and b["height"] >= rect["height"]-2)

    if not maximized(w["bounds"]):
        cua("set_window_frame", **target(w), **rect)
        time.sleep(.25)
        new = main_window()
        if not new or target(new) != target(w) or not maximized(new["bounds"]):
            raise RuntimeError("微信最大化验证失败")
        w = new
    return w


def snapshot(w):
    s = cua("get_window_state", **target(w), include_accessibility_tree=False,
            max_image_dimension=0, screenshot_format="jpeg")
    if not s.get("screenshot_frame_valid") or s["window_bounds"] != w["bounds"]:
        raise RuntimeError("窗口不可见或尺寸发生变化，已停止")
    return s


def click(s, point):
    b = s["window_bounds"]
    x, y = point[0]-b["x"], point[1]-b["y"]
    if not (0 <= x < b["width"] and 0 <= y < b["height"]):
        raise RuntimeError(f"坐标 {point} 超出微信窗口，请核对分辨率和 Dock 设置")
    return {"click": {"x": round(x*s["screenshot_width"]/b["width"]),
                      "y": round(y*s["screenshot_height"]/b["height"])}}


def hotkey(key):
    return {"hotkey": {"keys": ["cmd", key]}}


def steps(w, *actions, front=False):
    cua("run_steps", **target(w), steps=actions, delay_ms=100,
        delivery_mode="foreground" if front else "background",
        observe={"query": "AXWindow", "include_screenshot": False})


def clipboard():
    return cua("clipboard_read", include_text=True).get("text")


def copy(text):
    cua("clipboard_write", text=text)
    if clipboard() != text:
        raise RuntimeError("剪贴板校验失败")


def popup(w):
    # 微信 4.x 的搜索结果属于独立的浮动窗口。
    for p in windows(pid=w["pid"]):
        b = p["bounds"]
        if (p["layer"] == 3 and p["is_on_screen"] and b["width"] >= 240
                and b["x"] < RESULT[0] < b["x"]+b["width"]
                and b["y"] < RESULT[1] < b["y"]+b["height"]):
            return p


@contextmanager
def temporary_focus(w):
    pid = active()
    if pid == w["pid"]:
        yield
        return
    candidates = [i for i in windows(pid=pid) if i["layer"] == 0 and i["is_on_screen"]
                  and i["z_index"] is not None and i["bounds"]["height"] > 40]
    previous = target(max(candidates, key=lambda i: i["z_index"])) if candidates else {"pid": pid}
    try:
        result = cua("bring_to_front", **target(w))
        time.sleep(.65)
        # macOS 全屏标题栏可能位于主窗口上方，必须确认实际键盘焦点。
        if active() != w["pid"] or not result.get("exact_window_effect", {}).get("focused"):
            raise RuntimeError("无法聚焦微信主窗口")
        yield
    finally:
        if active() == w["pid"]:
            restored = cua("bring_to_front", **previous)
            time.sleep(.65)
            if active() != pid or not restored.get("activated"):
                raise RuntimeError("原窗口未恢复，已停止")


def select_chat(w, name):
    s = snapshot(w)
    click(s, EDITOR)  # 在操作前检查坐标范围
    steps(w, click(s, SEARCH))
    panel = popup(w)

    def choose(front):
        if not popup(w):
            raise RuntimeError("微信未显示搜索框弹窗")
        copy(name)
        steps(w, hotkey("a"), hotkey("v"), front=front)
        time.sleep(0.2)  # 粘贴用户名后等待搜索结果
        if not popup(w):
            raise RuntimeError("搜索弹窗已关闭，未点击结果")
        time.sleep(0.1)
        # 搜索浮窗可能仍在，按屏幕坐标重新定位点击所属窗口。
        result_window = popup(w) or w
        steps(result_window, click(snapshot(result_window), RESULT))
        time.sleep(0.1)
        steps(w, click(snapshot(w), EDITOR))

    if panel:
        choose(False)
    else:
        with temporary_focus(w):
            if not popup(w):
                steps(w, click(snapshot(w), SEARCH), front=True)
            choose(True)


def send(w, name, content, preview=False):
    select_chat(w, name)
    if preview:
        return "已点击搜索结果和输入框，未核对联系人，未粘贴或发送正文"
    copy(content)
    steps(w, hotkey("v"))
    # 全选复制回读，避免旧草稿、粘贴失败或剪贴板被改写时误发。
    copy(uuid.uuid4().hex)
    steps(w, hotkey("a"), hotkey("c"))
    if clipboard() != content:
        raise RuntimeError("输入框回读与正文不一致，未按回车，请检查草稿")
    # 取消全选后只提交一次。即使 CUA 超时，也不自动重发。
    steps(w, {"press_key": {"key": "right"}}, {"press_key": {"key": "return"}})
    return "已向微信提交回车，未确认送达"


def parse(raw):
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("传入的 JSON 必须是对象")
    name = obj.get("to", obj.get("发送对象"))
    content = obj.get("content", obj.get("发送内容"))
    if not all(isinstance(s, str) and s.strip() and "\0" not in s for s in (name, content)):
        raise ValueError("发送对象和发送内容必须是非空字符串")
    if len(name.strip().splitlines()) != 1:
        raise ValueError("发送对象不能换行")
    return name.strip(), content


def main():
    parser = argparse.ArgumentParser(description="通过 CUA 操作 macOS 微信，按坐标选择搜索结果，不核对联系人，默认实际发送")
    parser.add_argument("json", nargs="?", help='JSON 字符串，或 - 从标准输入读取')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="只初始化窗口")
    mode.add_argument("--preview", action="store_true", help="只定位聊天和输入框")
    args = parser.parse_args()
    if args.init == (args.json is not None):
        parser.error("请传入一条 JSON，或单独使用 --init")
    if not args.init:
        name, content = parse(sys.stdin.read() if args.json == "-" else args.json)
    with open(__file__, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            w = initialize()
            print("微信窗口已最大化" if args.init else send(w, name, content, args.preview))
        finally:
            cua("end_session")


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        sys.exit("已有脚本在操作微信")
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError, KeyError) as error:
        sys.exit(f"操作中止：{error}。请核对微信状态后再执行。")
