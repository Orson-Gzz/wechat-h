import { spawn, type ChildProcess } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const python = join(root, "wechat-exporter-mac/.venv/bin/python");
const script = join(root, "wechat_watch.py");

export default function (pi: ExtensionAPI) {
  let child: ChildProcess | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let buffer = "";
  let stopped = false;

  function stop() {
    if (timer) clearTimeout(timer);
    timer = undefined;
    const proc = child;
    child = undefined;
    if (proc && proc.exitCode === null && !proc.killed) proc.kill("SIGTERM");
  }

  function arm(ctx: ExtensionContext) {
    if (stopped) return;
    buffer = "";
    const proc = spawn(python, ["-u", script], {
      cwd: root,
      env: {
        HOME: process.env.HOME ?? "",
        PATH: process.env.PATH ?? "/usr/bin:/bin:/usr/sbin:/sbin",
        LANG: "zh_CN.UTF-8",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    child = proc;
    proc.stdout?.setEncoding("utf8");
    proc.stdout?.on("data", (chunk: string) => {
      if (stopped) return;
      buffer += chunk;
      let nl = buffer.indexOf("\n");
      while (nl >= 0) {
        const line = buffer.slice(0, nl).trim();
        buffer = buffer.slice(nl + 1);
        nl = buffer.indexOf("\n");
        if (!line.startsWith("{")) continue;
        let msg: { to?: unknown; sender?: unknown; content?: unknown };
        try {
          msg = JSON.parse(line);
        } catch {
          continue;
        }
        if (typeof msg.to !== "string" || typeof msg.sender !== "string" || typeof msg.content !== "string") continue;
        if (!msg.to.trim() || !msg.sender.trim() || !msg.content.trim()) continue;
        const text = `微信新消息\n对象: ${msg.to}\n发送人: ${msg.sender}\n内容: ${msg.content}`;
        const send = ctx.isIdle()
          ? pi.sendUserMessage(text)
          : pi.sendUserMessage(text, { deliverAs: "followUp" });
        void Promise.resolve(send).catch(() => {
          void pi.sendUserMessage(text, { deliverAs: "followUp" });
        });
      }
    });
    proc.stderr?.setEncoding("utf8");
    proc.stderr?.on("data", (chunk: string) => {
      const line = chunk.toString().trim().split("\n").filter(Boolean).pop();
      if (line && ctx.hasUI) ctx.ui.setStatus("wechat", line.slice(0, 80));
    });
    proc.once("exit", (code) => {
      if (stopped || child !== proc) return;
      child = undefined;
      if (!code) {
        if (ctx.hasUI) ctx.ui.setStatus("wechat", "微信检测已停止");
        return;
      }
      if (ctx.hasUI) ctx.ui.setStatus("wechat", "微信检测已退出，30秒后重试");
      timer = setTimeout(() => arm(ctx), 30_000);
    });
    if (ctx.hasUI) ctx.ui.setStatus("wechat", "微信检测启动中");
  }

  pi.on("session_shutdown", async () => {
    stopped = true;
    stop();
  });

  pi.on("session_start", async (_event, ctx) => {
    if (ctx.mode !== "tui" && ctx.mode !== "rpc") return;
    stopped = false;
    stop();
    arm(ctx);
  });
}
