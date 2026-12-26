#!/bin/zsh
cd "${0:A:h}" || exit 1
export PATH="$HOME/.pi/agent/bin:$HOME/.local/bin:/Applications/CuaDriver.app/Contents/MacOS:$PATH"
py=./wechat-exporter-mac/.venv/bin/python
if [[ -x "$py" ]]; then
    "$py" -u wechat_auto.py "$@"
    result=$?
else
    echo "未找到项目 Python 环境，请检查 app/wechat-exporter-mac/.venv"
    result=1
fi
if (( result != 0 )) && [[ -t 0 ]]; then
    read -r 'reply?启动或运行失败，请查看上方提示。按回车退出。'
fi
exit $result
