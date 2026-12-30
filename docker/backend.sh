#!/bin/bash

set -e

cd /app
umask "${UMASK:-000}"

# 后端用 mimalloc 管理 Python 小对象，空页及时归还，避免少量常驻对象占住整批扫描内存。
# 原生库仍用镜像预加载的 jemalloc。尊重自定义配置，旧解释器不支持时沿用其默认值。
if [ "${LD_PRELOAD:-}" = "/usr/local/lib/libjemalloc.so" ] && [ -z "${PYTHONMALLOC+x}" ] &&
    PYTHONMALLOC=mimalloc "${VENV_PATH:-/opt/venv}/bin/python3" -S -c 'pass' 2>/dev/null; then
    export PYTHONMALLOC=mimalloc
    export MIMALLOC_PURGE_DELAY="${MIMALLOC_PURGE_DELAY-0}"
fi

# 在导入原生扩展前启用崩溃诊断，线程栈经 stderr 交给 supervisor 收集。
if [ "${START_NOGOSU:-false}" = "true" ]; then
    exec "${VENV_PATH:-/opt/venv}/bin/python3" -X faulthandler app/main.py
fi

exec gosu moviepilot:moviepilot "${VENV_PATH:-/opt/venv}/bin/python3" -X faulthandler app/main.py
