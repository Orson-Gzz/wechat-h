"""One local watcher. Each incoming message gets a separate Pi call."""
import argparse
import fcntl
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time

import wechat_send as sender
from wechat_watch import LOCK, Watcher, one_line

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "配置.json"
PROMPT = ROOT / "提示词.txt"
SESSION_ROOT = Path.home() / ".wechat-h" / "sessions"
SWITCHES = {"私聊自动回复", "群聊自动回复", "群聊仅被@时回复"}
LISTS = {"白名单", "黑名单", "我的群昵称"}


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"配置.json 存在重复字段：{key}")
        result[key] = value
    return result


def load_rules():
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置.json 格式错误，第 {exc.lineno} 行、第 {exc.colno} 列") from exc
    if not isinstance(cfg, dict) or set(cfg) - SWITCHES - LISTS - {"说明", "Pi启动命令"}:
        raise ValueError("配置.json 必须是对象，请检查是否有未知字段")
    command = cfg.get("Pi启动命令")
    if (not isinstance(command, list) or not command or command[0] != "pi"
            or not all(isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in command)):
        raise ValueError("配置.json 的「Pi启动命令」必须是以 pi 开头的非空字符串数组")
    reserved = {"--no-session", "--session", "--session-dir", "--session-id",
                "--continue", "-c", "--resume", "-r", "--fork", "--"}
    if any(arg.split("=", 1)[0] in reserved for arg in command):
        raise ValueError("会话由微信监听器按联系人和群管理，请移除 Pi启动命令 中的会话参数")
    for key in SWITCHES:
        if type(cfg.get(key)) is not bool:
            raise ValueError(f"配置.json 的「{key}」必须为 true 或 false")
    for key in LISTS:
        items = cfg.get(key)
        if not isinstance(items, list) or not all(isinstance(x, str) and one_line(x) for x in items):
            raise ValueError(f"配置.json 的「{key}」必须是名称数组")
        cfg[key] = {one_line(x) for x in items}
    prompt = PROMPT.read_text(encoding="utf-8-sig").strip()
    if not prompt or "\x00" in prompt:
        raise ValueError("提示词.txt 不能为空或包含空字符")
    return cfg, prompt


def allowed(cfg, event, group, mentioned):
    if not cfg["群聊自动回复" if group else "私聊自动回复"]:
        return False
    name = event["to"]
    if name in cfg["黑名单"] or (group and event["sender"] in cfg["黑名单"]):
        return False
    if cfg["白名单"] and name not in cfg["白名单"]:
        return False
    if not group or not cfg["群聊仅被@时回复"]:
        return True
    if mentioned is not None:
        return mentioned
    return any(re.search(r"@" + re.escape(alias) + r"(?=$|[\s，。！？、,:：!?])", event["content"])
               for alias in cfg["我的群昵称"])



def check_environment():
    print("正在检查微信数据库、Pi 和后台发送环境…")
    subprocess.run([sys.executable, str(ROOT / "check_wechat.py")], check=True)
    if not shutil.which("pi"):
        raise RuntimeError("未找到 Pi，请检查 ~/.pi/agent/bin/pi")
    settings = Path.home() / ".pi/agent/settings.json"
    cfg = json.loads(settings.read_text()) if settings.exists() else {}
    auth = ["pi", "auth", "check"]
    if cfg.get("defaultProvider"):
        auth.extend(["--provider", cfg["defaultProvider"]])
    if cfg.get("defaultModel"):
        auth.extend(["--model", cfg["defaultModel"]])
    if len(auth) == 3 or subprocess.run(auth, capture_output=True, timeout=30).returncode:
        raise RuntimeError("Pi 未就绪，请在 Pi 中登录并选择默认模型")
    print("Pi 默认模型认证通过")
    if not shutil.which(sender.DRIVER):
        raise RuntimeError("未找到 cua-driver")
    def running():
        p = subprocess.run([sender.DRIVER, "status"], capture_output=True, timeout=8)
        return p.returncode == 0 and b"daemon is running" in p.stdout
    if not running():
        subprocess.run(["/usr/bin/open", "-gj", "/Applications/CuaDriver.app"], check=True)
        for _ in range(12):
            time.sleep(.5)
            if running():
                break
        else:
            raise RuntimeError("Cua Driver 启动失败，请检查 CuaDriver.app")
    status = subprocess.run([sender.DRIVER, "permissions", "status"],
                            capture_output=True, text=True, timeout=10)
    for name in ("Accessibility", "Screen Recording"):
        if not any(name in line and "✅" in line for line in status.stdout.splitlines()):
            raise RuntimeError("请开启 Cua Driver 权限：" + name)
    try:
        window = sender.initialize()
        state = sender.snapshot(window)
        list(sender.recognize(state, (301, 5, 600, 46)))
    finally:
        sender.cua("end_session")
    print("Cua 权限、微信窗口与本机文字识别检查通过")


def session_dir(account_id, username, group):
    if not account_id or not username:
        raise ValueError("缺少微信账号或会话 ID")
    # 群内不同成员共用群 ID，备注和群名变更不影响历史。
    key = json.dumps([account_id, username, group], separators=(",", ":"))
    directory = SESSION_ROOT / hashlib.sha256(key.encode()).hexdigest()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def generate(event, group, prompt, command, directory):
    data = dict(event, chat_type="群聊" if group else "私聊")
    result = subprocess.run(command + ["--session-dir", str(directory), "--continue",
                                       "--system-prompt", prompt, "-p"], cwd=ROOT,
                            input=json.dumps(data, ensure_ascii=False), text=True,
                            capture_output=True, timeout=120, check=True)
    text = result.stdout.strip()
    if not text or "\x00" in text:
        raise RuntimeError("模型未生成可用回复")
    return text


def deliver(name, reply):
    # 进程参数不含聊天内容。只提交一次，即便驱动超时也不自动重发。
    p = subprocess.run([sys.executable, str(ROOT / "wechat_send.py"), "-"],
                       input=json.dumps({"to": name, "content": reply}, ensure_ascii=False),
                       text=True, capture_output=True, timeout=90)
    if p.returncode:
        error = p.stderr.strip().splitlines()
        if error and error[-1].startswith(("操作中止", "已有脚本")):
            raise RuntimeError(error[-1])
        raise RuntimeError("微信后台发送失败，请检查窗口和草稿")


class AutoWatcher(Watcher):
    def on_message(self, username, contact, msg, event):
        # Watcher 已排除本人的消息、系统消息和公众号；不使用模型生成的收件人。
        if msg.is_sender or contact.is_official or msg.timestamp < self.floor:
            return
        chat = "群聊" if contact.is_group else "私聊"
        try:
            cfg, prompt = load_rules()
            mentioned = msg.extra.get("mentioned_me")
            if not allowed(cfg, event, contact.is_group, mentioned):
                return
            name = self.name_of(username)
            if not name or name != event["to"] or name != one_line(contact.display_name):
                raise RuntimeError("无法确认来源会话")
            if sum(one_line(c.display_name) == name for c in self.contacts.values()) != 1:
                raise RuntimeError("会话名称重复，跳过自动回复")
            print(time.strftime("%H:%M:%S"), chat, "收到新消息，Pi 生成中…")
            directory = session_dir(self.layouts[0].account_id, username, contact.is_group)
            reply = generate(event, contact.is_group, prompt, cfg["Pi启动命令"], directory)
            # 生成期间如果规则收紧或提示词更改，丢弃旧回复。
            latest, current_prompt = load_rules()
            if (current_prompt != prompt or latest["Pi启动命令"] != cfg["Pi启动命令"]
                    or not allowed(latest, event, contact.is_group, mentioned)):
                print("设置已更新，已跳过旧回复。")
                return
            deliver(name, reply)
            print(time.strftime("%H:%M:%S"), chat, "已提交回复，未确认送达")
        except subprocess.TimeoutExpired:
            print("处理超时，不重发。请检查微信状态。")
        except subprocess.CalledProcessError:
            print("Pi 调用失败，跳过此条。请检查登录与网络。")
        except (RuntimeError, OSError, ValueError) as exc:
            print("本条处理停止，继续监听。", exc)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="只执行自检")
    args = parser.parse_args()
    Path(LOCK).parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("微信监听已经运行，请勿重复启动") from None
        cfg, _ = load_rules()
        print("提示词和配置检查通过。", " ".join(f"{key}={'开' if cfg[key] else '关'}" for key in sorted(SWITCHES)))
        print(f"白名单 {len(cfg['白名单'])} 项，黑名单 {len(cfg['黑名单'])} 项。")
        if "--no-tools" not in cfg["Pi启动命令"]:
            print("注意：通过过滤的微信消息可能触发 Pi 执行本机命令、读写文件。")
        check_environment()
        watcher = AutoWatcher()
        if len(watcher.layouts) != 1:
            raise RuntimeError("需要唯一微信账号，避免跨账号误回")
        watcher.refresh_contacts(watcher.layouts[0])
        if not watcher.contacts:
            raise RuntimeError("未能读取联系人，不能确认收件人")
        print("环境检查通过。")
        if args.check:
            return
        print("已启动监听，每条新消息按最新配置处理。按 Ctrl+C 退出。")
        print("会话名、发送人及新消息文字将交给 Pi 的模型服务商。请保持微信窗口最大化、会话列表可见。")
        watcher.floor = int(time.time()) + 1
        watcher.run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已停止自动回复。")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"启动失败：{exc}")
