# wechat-h

在 macOS 上用模拟数据测试聊天导出，或将本人微信收到的新消息交给 Pi 处理。发送脚本可单独使用。当前实现依赖 Mac 版微信和 macOS 窗口接口，不能直接在 Windows 或 Linux 上运行。

| 想做什么 | 需要完成的步骤 |
| --- | --- |
| 先验证安装，不接触真实聊天 | 1、2 |
| 在终端查看新消息 | 1、3 |
| 将新消息交给 Pi | 1、3、4 |
| 只测试微信窗口和发送定位 | 1、5 |

**加载 Pi 扩展前请确认数据范围。** 扩展会把符合条件的私聊和群聊的会话名、发送人和正文作为用户消息交给 Pi。使用云端模型时，这些信息会发给模型服务商。当前没有联系人白名单。建议先用测试账号，避免把陌生人的消息当成操作电脑的指令。

## 1. 在新 Mac 上安装

准备 Git 和 Python 3.12。缺少 Git 时可运行 `xcode-select --install` 并完成安装。已安装 Homebrew 的用户可用 `brew install python@3.12`。以下命令使用终端执行。

```bash
git clone --recurse-submodules https://github.com/Orson-Gzz/wechat-h.git
cd wechat-h
```

如果之前已普通克隆，在现有仓库根目录执行 `git submodule update --init --recursive` 即可。GitHub 下载的 ZIP 不含子模块源码，建议使用上面的克隆命令。

后续命令都从项目根目录运行。Pi 扩展和演示启动器都使用子模块里的 `.venv`，请保持这个路径，在新电脑上重新创建环境。

```bash
python3.12 -m venv wechat-exporter-mac/.venv
source wechat-exporter-mac/.venv/bin/activate
python -m pip install -r runtime.txt
python -c 'import wechat_watch; print("监听模块导入成功")'
```

每次新开终端，先进入项目目录，再执行上面的 `source` 命令。若提示找不到 `core`，检查 `wechat-exporter-mac/core` 是否存在并补拉子模块。

## 2. 用模拟数据验证

无需微信、Pi、Cua Driver 或真实数据库。运行以下命令后打开 [本地演示](http://127.0.0.1:8765/)。

```bash
python demo.py --serve
```

保持服务运行，在另一个终端进入项目根目录执行以下命令。

```bash
wechat-exporter-mac/.venv/bin/python verify_demo.py
```

看到 `PASS` 表示 7 条模拟消息已通过 HTML、CSV、TXT、PDF 和 PNG 导出检查。文件在 `导出示例/`。回到第一个终端按 Ctrl+C 停止服务。

## 3. 单独验证微信监听

1. 在新 Mac 安装并登录本人微信，确认本机已经能看到聊天记录。
2. 在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」中检查实际运行脚本的终端或 IDE 的权限。修改后退出并重开对应应用。
3. 监听器依赖当前电脑和账号可用的本地数据库密钥缓存，Git 仓库不包含缓存。若提示「没有密钥缓存」，请先核对 [上游项目说明](https://github.com/qwe11223/wechat-exporter-mac/blob/231884e745d03206629dafbc6e13339269dc96c3/README.md) 中的版本要求和风险。上游启动器涉及修改微信签名和管理员权限，可能导致微信无法启动。仅运行模拟演示无需这些操作。不要把密钥、数据库或聊天导出文件提交到 Git。
4. 在已激活虚拟环境的终端运行监听器。

```bash
python wechat_watch.py
```

看到「微信检测已开始」后，让测试联系人发一条新消息。终端应输出包含 `to`、`sender`、`content` 的 JSON。监听器只处理启动后的新消息，跳过系统消息、撤回消息和部分特殊会话。终端输出含真实聊天内容。

**按 Ctrl+C 退出监听器后再启动 Pi。** Pi 会自行启动监听进程。出现「已有微信检测在运行」时，先关闭其他监听终端或加载了扩展的 Pi 会话。

## 4. 配置 Pi 并加载扩展

以下示例使用本项目开发机上的 Pi 版本 1.10.0。通过 npm 安装此版本需要 Node.js 22.19.0 或更高版本。已有兼容的 Pi 可跳过安装。

```bash
node --version
npm install -g @earendil-works/pi-coding-agent@1.10.0
pi --version
pi
```

先在普通 Pi 会话中配置模型服务商的登录凭据或 API Key，选好模型，用一条普通消息确认可用，再退出。凭据保存在本机，不要写入仓库。

首次接入建议禁用工具并关闭其他扩展的自动发现，先观察消息是否到达。

```bash
pi --no-extensions --no-tools -e ./pi/wechat.ts
```

保持交互界面打开，检查状态栏并接收一条测试消息。扩展仅在交互界面或 RPC 模式启动。若状态栏反复显示「30秒后重试」，退出 Pi 后按第 3 步单独运行监听器查看具体错误。

扩展只负责把消息交给 Pi。**仓库没有预设自动回复规则，也不会由扩展直接发送回复。** 上面的无工具模式适合验证接收。启用工具后，模型可能根据收到的内容操作电脑，请勿在未限制工具权限和收件人的情况下无人值守运行。

## 5. 验证发送脚本的窗口定位

发送依赖单独安装的 Cua Driver。它不包含在仓库或 Python 依赖中。在新 Mac 上通过原安装渠道安装 CuaDriver.app，按应用提示检查「辅助功能」和「屏幕录制」权限。脚本会在 PATH 和 `~/.local/bin/cua-driver` 查找命令。

若应用已安装在开发机相同的位置，可在当前终端临时添加命令路径。

```bash
export PATH="/Applications/CuaDriver.app/Contents/MacOS:$HOME/.local/bin:$PATH"
command -v cua-driver
cua-driver status
```

确认驱动已运行，微信已登录，屏幕未锁定。下面第一条命令会最大化微信窗口，第二条会搜索并打开聊天、定位输入框，不发送正文。请把示例名称换成唯一的测试联系人备注。

```bash
python wechat_send.py --init
python wechat_send.py --preview '{"to":"测试联系人","content":"定位测试"}'
```

**去掉 `--preview` 会真实发送。** 脚本按坐标选取搜索结果，不核对联系人。换屏幕、缩放比例或微信版本后，务必目视确认聊天标题和输入框。若点错位置，先检查 `wechat_send.py` 顶部的 `SEARCH`、`RESULT`、`EDITOR`。默认输入框纵坐标为 970，窗口可用高度不足时需要重新测量。预览不能保证下一次搜索结果相同。
