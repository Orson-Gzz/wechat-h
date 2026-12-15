import os, sys, tempfile
from pathlib import Path
root = Path(__file__).resolve().parent
repo = root / 'wechat-exporter-mac'
sys.path[:0] = [str(repo), str(repo/'tests')]
temp = tempfile.TemporaryDirectory()
os.environ['HOME'] = temp.name
import test_pipeline as fixture
import app
from flask import request, abort
layout = fixture.build_v4(temp.name)
keys = {'*': fixture.KEY}
session = app.Session(layout, keys, app.db_decryptor.decrypt_layout(layout, keys))
app._get_session = lambda account_id: session
app.locator.discover_accounts = lambda: [layout]
app.DEFAULT_OUT_DIR = str(root/'导出示例')
app.PAGE = app.PAGE.replace('本地运行 · 全程只读 · 仅用于导出你自己的聊天记录','演示模式 · 仅含模拟数据 · 保存到项目下的「导出示例」').replace('id="voice"', 'id="voice" disabled')
@app.app.before_request
def restrict():
    if request.host.split(':')[0] != '127.0.0.1' or request.args.get('voice') == '1':
        abort(403)
    if request.method == 'POST':
        data = request.get_json()
        if 'out_dir' in data or data.get('voice'):
            abort(400)
if '--serve' in sys.argv:
    app.app.run(host='127.0.0.1', port=8765, use_reloader=False)
else:
    app.main()
