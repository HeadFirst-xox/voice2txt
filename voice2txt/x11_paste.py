"""
Linux X11 剪贴板写入与模拟粘贴工具
无需 root 安装额外包：优先使用 xclip/xdotool，未安装时自动回退系统 GTK3 Clipboard + libXtst XTestFakeKeyEvent
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import shutil
import subprocess
import time

_TERMINAL_CLASSES = (
    "gnome-terminal",
    "kitty",
    "alacritty",
    "konsole",
    "tilix",
    "terminator",
    "xfce4-terminal",
    "wezterm",
    "xterm",
    "urxvt",
    "st-256color",
    "foot",
    "ghostty",
)

_GTK_CLIPBOARD_HELPER = r"""
import sys, time
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk

text = sys.stdin.read()
cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
cb.set_text(text, -1)
cb.store()
end = time.monotonic() + 0.15
while time.monotonic() < end:
    while Gtk.events_pending():
        Gtk.main_iteration()
    time.sleep(0.01)
"""


def _x11_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    return env


def copy_to_clipboard(text: str) -> bool:
    """将文本写入 X11 CLIPBOARD 剪贴板并持久化到桌面剪贴板管理器"""
    if not text:
        return False

    env = _x11_env()

    xclip = shutil.which("xclip")
    if xclip:
        try:
            subprocess.run(
                [xclip, "-selection", "clipboard"],
                input=text.encode("utf-8"),
                env=env,
                timeout=3,
                check=True,
            )
            return True
        except Exception:
            pass

    xsel = shutil.which("xsel")
    if xsel:
        try:
            subprocess.run(
                [xsel, "--clipboard", "--input"],
                input=text.encode("utf-8"),
                env=env,
                timeout=3,
                check=True,
            )
            return True
        except Exception:
            pass

    # 回退系统自带 Python3 + GTK3 Clipboard（Ubuntu GNOME 默认预装）
    sys_py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else shutil.which("python3")
    if sys_py:
        try:
            subprocess.run(
                [sys_py, "-c", _GTK_CLIPBOARD_HELPER],
                input=text.encode("utf-8"),
                env=env,
                timeout=3,
                check=True,
            )
            return True
        except Exception:
            pass

    return False


def get_active_window_class() -> str:
    """获取当前焦点窗口的 WM_CLASS（小写），用于区分终端与普通应用"""
    xprop = shutil.which("xprop")
    if not xprop:
        return ""
    env = _x11_env()
    try:
        root_out = subprocess.check_output(
            [xprop, "-root", "_NET_ACTIVE_WINDOW"],
            env=env,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        parts = root_out.strip().split()
        win_id = parts[-1] if parts else ""
        if not win_id or win_id in ("0x0", "found."):
            return ""
        cls_out = subprocess.check_output(
            [xprop, "-id", win_id, "WM_CLASS"],
            env=env,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        return cls_out.lower()
    except Exception:
        return ""


def _is_terminal_window() -> bool:
    wm_class = get_active_window_class()
    return any(term in wm_class for term in _TERMINAL_CLASSES)


def _send_paste_via_xtest(use_shift: bool) -> bool:
    x11_path = ctypes.util.find_library("X11")
    xtst_path = ctypes.util.find_library("Xtst")
    if not x11_path or not xtst_path:
        return False

    x11 = ctypes.cdll.LoadLibrary(x11_path)
    xtst = ctypes.cdll.LoadLibrary(xtst_path)

    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
    x11.XStringToKeysym.restype = ctypes.c_ulong
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte

    xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeKeyEvent.restype = ctypes.c_int

    display_name = os.environ.get("DISPLAY", ":0").encode("utf-8")
    dpy = x11.XOpenDisplay(display_name)
    if not dpy:
        return False

    try:
        ctrl = x11.XKeysymToKeycode(dpy, x11.XStringToKeysym(b"Control_L"))
        shift = x11.XKeysymToKeycode(dpy, x11.XStringToKeysym(b"Shift_L"))
        v_key = x11.XKeysymToKeycode(dpy, x11.XStringToKeysym(b"v"))
        if not ctrl or not v_key:
            return False

        # 确保触发键已释放后再发送粘贴组合键
        xtst.XTestFakeKeyEvent(dpy, ctrl, 1, 0)
        if use_shift and shift:
            xtst.XTestFakeKeyEvent(dpy, shift, 1, 0)
        x11.XFlush(dpy)
        time.sleep(0.015)

        xtst.XTestFakeKeyEvent(dpy, v_key, 1, 0)
        x11.XFlush(dpy)
        time.sleep(0.02)
        xtst.XTestFakeKeyEvent(dpy, v_key, 0, 0)

        if use_shift and shift:
            xtst.XTestFakeKeyEvent(dpy, shift, 0, 0)
        xtst.XTestFakeKeyEvent(dpy, ctrl, 0, 0)
        x11.XFlush(dpy)
        return True
    finally:
        x11.XCloseDisplay(dpy)


def paste_into_active_window() -> bool:
    """向当前焦点窗口发送 Ctrl+V（终端窗口自动使用 Ctrl+Shift+V）"""
    use_shift = _is_terminal_window()
    xdotool = shutil.which("xdotool")
    if xdotool:
        combo = "ctrl+shift+v" if use_shift else "ctrl+v"
        try:
            subprocess.run(
                [xdotool, "key", "--clearmodifiers", combo],
                env=_x11_env(),
                timeout=2,
                check=True,
            )
            return True
        except Exception:
            pass

    return _send_paste_via_xtest(use_shift)


def copy_and_paste(text: str) -> tuple[bool, bool]:
    """写入剪贴板并自动粘贴到当前焦点窗口，返回 (copied, pasted)"""
    copied = copy_to_clipboard(text)
    if not copied:
        return False, False
    time.sleep(0.04)
    pasted = paste_into_active_window()
    return copied, pasted
