#!/usr/bin/env python3
"""
极速全局快捷键触发脚本（纯标准库，<20ms 响应）
供 GNOME 自定义快捷键（如计算器键 XF86Calculator）调用：
  - 若听写守护进程已运行：直接通过 Unix Socket 发送 toggle（~5ms）
  - 若未运行（如刚开机）：自动在后台拉起 voice2txt.dictate --daemon 并立即开始听写
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOCK_PATH = ROOT / ".dictate.sock"
LOG_PATH = ROOT / "dictate.log"
PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def _try_toggle() -> bool:
    if not SOCK_PATH.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2.0)
            s.connect(str(SOCK_PATH))
            s.sendall(b"toggle")
            s.recv(128)
            return True
    except OSError:
        return False


def _direct_env() -> dict:
    env = dict(os.environ)
    for k in PROXY_KEYS:
        env.pop(k, None)
    env["NO_PROXY"] = "dashscope.aliyuncs.com,.aliyuncs.com,127.0.0.1,localhost,::1"
    env["no_proxy"] = env["NO_PROXY"]
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("DISPLAY", ":0")
    return env


def main() -> None:
    if _try_toggle():
        return

    venv_py = ROOT / ".venv/bin/python"
    py_exe = str(venv_py) if venv_py.exists() else sys.executable
    with LOG_PATH.open("a", encoding="utf-8") as log:
        subprocess.Popen(
            [py_exe, "-u", "-m", "voice2txt.dictate", "--daemon"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            env=_direct_env(),
        )

    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if _try_toggle():
            return
        time.sleep(0.08)

    sys.stderr.write("voice2txt 听写守护进程启动超时，请查看 dictate.log\n")
    sys.exit(1)


if __name__ == "__main__":
    main()
