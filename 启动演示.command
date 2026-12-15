#!/bin/zsh
cd "${0:A:h}" || exit 1
exec ./wechat-exporter-mac/.venv/bin/python demo.py
