#!/usr/bin/env python3
"""Open voice2txt in an app window, starting its local service if needed."""

import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import webbrowser


ROOT = Path(__file__).resolve().parent.parent
URL = "http://127.0.0.1:7860"
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)


def _direct_env():
    env = dict(os.environ)
    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for host in ("dashscope.aliyuncs.com", ".aliyuncs.com", "127.0.0.1", "localhost", "::1"):
        if host not in parts:
            parts.append(host)
    merged = ",".join(parts)
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    env["GRADIO_ANALYTICS_ENABLED"] = "False"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def is_ready():
    try:
        with DIRECT_OPENER.open(URL + "/config", timeout=1) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def main():
    # Serialize rapid clicks so they cannot start multiple service processes.
    with (ROOT / ".desktop-launch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not is_ready():
            with (ROOT / "webui.log").open("a") as log:
                process = subprocess.Popen(
                    [str(ROOT / ".venv/bin/python"), "-u", "-m", "voice2txt.webui",
                     "--idle-timeout", "0"],
                    cwd=ROOT, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log, start_new_session=True,
                    env=_direct_env(),
                )
            deadline = time.monotonic() + 45
            while not is_ready():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("语音工具启动失败，请查看项目中的 webui.log")
                time.sleep(0.25)

    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if chrome:
        subprocess.Popen(
            [chrome, "--app=" + URL, "--class=voice2txt"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    else:
        webbrowser.open(URL)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "语音转文字", str(error)], check=False)
        raise
