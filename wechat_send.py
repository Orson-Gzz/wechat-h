#!/usr/bin/env python3
"""macOS 微信：python3 wechat_send.py '{"to":"联系人备注","content":"你好"}'"""
import argparse
import base64
import io
import fcntl
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from PIL import Image

BUNDLE = "com.tencent.xinWeChat"
EDITOR = (375, 900)
DRIVER = shutil.which("cua-driver") or str(Path.home() / ".local/bin/cua-driver")
SESSION = "wx-" + uuid.uuid4().hex[:12]


def cua(tool, **args):
    # 通过 stdin 传参，避免把消息写入 cua-driver 的命令行。
    p = subprocess.run([DRIVER, "call", tool], capture_output=True, timeout=30,
                       input=json.dumps(dict(args, session=SESSION)).encode())
    if not p.stdout or p.returncode:
        raise RuntimeError(f"CUA {tool} 调用失败，检查 cua-driver status 和系统权限")
    data = json.loads(p.stdout)
    if data.get("ok") is False or data.get("error"):
        raise RuntimeError(f"CUA {tool} 失败：{data.get('code') or data.get('failed_step')}")
    return data


def mac(script, payload=None):
    return json.loads(subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
        input=payload, capture_output=True, check=True, timeout=45).stdout)


def target(w):
    return {"pid": w["pid"], "window_id": w["window_id"]}


def windows(**args):
    return cua("list_windows", **args)["windows"]


def initialize(*, resize=False):
    def main_window():
        matches = [w for w in windows(app=BUNDLE)
                   if w["layer"] == 0 and w["title"] in ("微信", "WeChat")
                   and w["bounds"]["width"] >= 500 and w["bounds"]["height"] >= 400]
        if len(matches) > 1:
            raise RuntimeError("找到多个微信主窗口，无法确定目标")
        return matches[0] if matches else None

    w = main_window()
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
        if not resize:
            raise RuntimeError("请先使用 --init 最大化微信窗口")
        cua("set_window_frame", **target(w), **rect)
        time.sleep(.25)
        new = main_window()
        if not new or target(new) != target(w) or not maximized(new["bounds"]):
            raise RuntimeError("微信最大化验证失败")
        w = new
    return w


def snapshot(w, limit=0):
    s = cua("get_window_state", **target(w), include_accessibility_tree=False,
            max_image_dimension=limit, screenshot_format="jpeg")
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


def steps(w, *actions, delay_ms=80):
    # 由调用方控制按键间隔，无需每次等待系统窗口变化或读取辅助功能树。
    batch = [{tool: dict(args, post_action_wait="none")}
             for action in actions for tool, args in action.items()]
    cua("run_steps", **target(w), steps=batch, delay_ms=delay_ms,
        delivery_mode="background", foreground_fallback=False)


def copy(text):
    cua("clipboard_write", text=text)


# 只对内存中的窗口局部截图做本机识别。坐标单位为微信窗口内的点。
VISION = """
ObjC.import('Vision')
const data=$.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
const request=$.VNRecognizeTextRequest.alloc.init
request.recognitionLanguages=$(['zh-Hans','en-US'])
request.usesLanguageCorrection=false
const handler=$.VNImageRequestHandler.alloc.initWithDataOptions(data,$({}))
if (!handler.performRequestsError($([request]),null)) throw Error('OCR failed')
const out=[]
for(let i=0;i<request.results.count;i++){
 const r=request.results.objectAtIndex(i),box=r.boundingBox
 out.push([ObjC.unwrap(r.topCandidates(1).firstObject.string),box.origin.x,box.origin.y,box.size.width,box.size.height])
}
JSON.stringify(out)
"""


def recognize(state, box):
    bounds = state["window_bounds"]
    sx = state["screenshot_width"] / bounds["width"]
    sy = state["screenshot_height"] / bounds["height"]
    x, y, right, bottom = box
    data = io.BytesIO()
    with Image.open(io.BytesIO(base64.b64decode(state["screenshot_png_b64"]))) as img:
        img.crop((round(x*sx), round(y*sy), round(right*sx), round(bottom*sy))).save(data, "PNG")
    for text, left, low, width, height in mac(VISION, data.getvalue()):
        yield text.strip(), x + left*(right-x), y + (1-low-height/2)*(bottom-y)


def group_title_matches(title, name):
    # 微信会在群名后显示人数。只接受完整群名和单个数字后缀。
    if not re.fullmatch(re.escape(name) + r"\s*(?:（\s*[0-9]+\s*）|\(\s*[0-9]+\s*\))", title):
        return False
    from wechat_watch import Watcher, one_line
    watcher = Watcher()
    if len(watcher.layouts) != 1:
        return False
    watcher.refresh_contacts(watcher.layouts[0])
    matches = [c for c in watcher.contacts.values()
               if one_line(c.display_name) in (name, title)]
    return (len(matches) == 1 and matches[0].is_group
            and one_line(matches[0].display_name) == name)


def verify_title(state, name):
    labels = [text for text, x, _ in recognize(state, (301, 5, 600, 46)) if x < 340]
    if len(labels) != 1 or not (labels[0] == name or group_title_matches(labels[0], name)):
        raise RuntimeError("未能核实当前聊天标题，已停止")


def select_chat(w, name):
    state = snapshot(w)
    b = w["bounds"]
    rows = []
    # 分段识别可见列表，过滤消息预览所在的第二行。
    for top in range(50, round(b["height"])-32, 390):
        box = (110, top, 251, min(top+390, round(b["height"])))
        for text, x, y in recognize(state, box):
            if text == name and x < 128 and abs((y-75+32.5) % 65-32.5) < 10:
                rows.append(y)
    if len(rows) != 1:
        raise RuntimeError("左侧可见列表没有唯一匹配项，已停止。请检查会话是否可见或重名")
    # 微信再次点击已选中的行会关闭聊天。遇到选中底色先核对标题。
    with Image.open(io.BytesIO(base64.b64decode(state["screenshot_png_b64"]))) as img:
        r, g, blue = img.convert("RGB").getpixel((
            round(113*img.width/b["width"]), round(rows[0]*img.height/b["height"])))
    if g > r+50 and g > blue+20:
        verify_title(state, name)
        return state
    steps(w, click(state, (b["x"]+143, b["y"]+rows[0])))
    selected = snapshot(w)
    verify_title(selected, name)
    return selected


def has_editor_text(state):
    # 短文字在整行宽图中容易被 Vision 忽略，先查看输入区左端。
    top = round(state["window_bounds"]["height"]) - 137
    for right in (500, min(1880, round(state["window_bounds"]["width"])-12)):
        if any(recognize(state, (308, top, right, top+61))):
            return True
    return False


def send(w, name, content, preview=False):
    selected = select_chat(w, name)
    if preview:
        return "已后台选中会话并核对标题，未输入或发送正文"
    if has_editor_text(selected):
        raise RuntimeError("输入区可能已有草稿，未输入或发送正文")
    steps(w, click(selected, EDITOR))
    copy(content)
    steps(w, hotkey("v"))
    state = snapshot(w)
    verify_title(state, name)
    # 后台点击后输入焦点可能仍在其他控件。正文区没有文字时不提交。
    if not has_editor_text(state):
        raise RuntimeError("正文区未检测到文字，未发送，请检查草稿")
    steps(w, {"press_key": {"key": "return"}})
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
    parser = argparse.ArgumentParser(description="通过 CUA 操作 macOS 微信，仅选择左侧可见会话并核对标题，默认实际发送")
    parser.add_argument("json", nargs="?", help='JSON 字符串，或 - 从标准输入读取')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="只初始化窗口")
    mode.add_argument("--preview", action="store_true", help="只选择会话并核对标题")
    args = parser.parse_args()
    if args.init == (args.json is not None):
        parser.error("请传入一条 JSON，或单独使用 --init")
    if not args.init:
        name, content = parse(sys.stdin.read() if args.json == "-" else args.json)
    with open(__file__, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            w = initialize(resize=args.init)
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
