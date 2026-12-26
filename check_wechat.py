from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from wechat_watch import Watcher, OpenDB

try:
    watcher = Watcher()
    if not watcher.keys:
        sys.exit("未找到可用密钥缓存，请检查 ~/.wechat_exporter/keys.json。")
    if not watcher.layouts:
        sys.exit("未发现消息库，请确认本机微信已登录，并检查终端的完全磁盘访问权限。")
    for layout in watcher.layouts:
        for path in [layout.contact_db, layout.session_db, *layout.message_dbs]:
            if path:
                with OpenDB(path, watcher.keys, layout.version):
                    pass
except PermissionError:
    sys.exit("无法访问微信目录。请在系统设置 → 隐私与安全性 → 完全磁盘访问权限中允许当前终端，完全退出终端后重新打开。")
except Exception as error:
    sys.exit(f"微信数据库校验失败（{type(error).__name__}），请检查当前账号的缓存密钥和数据库状态。")
print("微信数据库可读，密钥校验通过。")
