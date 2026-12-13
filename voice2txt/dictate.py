#!/usr/bin/env python3
"""
voice2txt 全局快捷键一键听写守护进程
默认启用 Push-to-Talk（按住说话、松开自动润色并上屏），默认监听计算器键 XF86Calculator：
  - 按住计算器键：立刻开始录音（fun-asr-realtime），弹出轻提示
  - 松开计算器键：停止录音 → qwen4-35b-a3b 润色 → 写入剪贴板并自动粘贴到当前输入框
  - 同时保留 Unix Socket 开关接口（--toggle / --status / --stop）

用法:
  python -m voice2txt.dictate --daemon                  # 启动后台守护进程（默认监听 XF86Calculator 按住说）
  python -m voice2txt.dictate --daemon --ptt-key F9     # 自定义按住说按键
  python -m voice2txt.dictate --status                  # 查看状态
  python -m voice2txt.dictate --stop                    # 停止守护进程
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
import ctypes.util
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from voice2txt.net import build_direct_env, disable_proxy_env

# 必须在导入 dashscope 前屏蔽代理环境变量，确保直连阿里云不走 VPN 代理
disable_proxy_env()

import dashscope
from dashscope.audio.asr import Recognition, RecognitionCallback, RecognitionResult

from voice2txt.polish import POLISH_MODEL, polish_text
from voice2txt.x11_paste import copy_and_paste

ROOT_DIR = Path(__file__).resolve().parent.parent
API_KEY_FILE = ROOT_DIR / ".dashscope_api_key"
SOCK_PATH = ROOT_DIR / ".dictate.sock"
PID_PATH = ROOT_DIR / ".dictate.pid"
LOG_PATH = ROOT_DIR / "dictate.log"

TARGET_RATE = 16000
DEFAULT_ASR_MODEL = "fun-asr-realtime"
QWEN_ASR_MODEL = "qwen-audio-3.1-asr-flash-message"
DEFAULT_PTT_KEY = "XF86Calculator"
MAX_RECORD_SECONDS = 180
MIN_HOLD_SECONDS = 0.25
DEBOUNCE_SECONDS = 0.35

_X_KEY_PRESS = 2
_X_KEY_RELEASE = 3
_GRAB_MODE_ASYNC = 1


class _XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xkey", _XKeyEvent),
        ("pad", ctypes.c_long * 24),
    ]


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _notify(title: str, body: str = "", timeout_ms: int = 2500, urgency: str = "normal") -> None:
    """发送可原地替换的桌面通知，避免通知栏堆积"""
    ns = shutil.which("notify-send")
    if not ns:
        return
    cmd = [
        ns,
        "-a", "voice2txt",
        "-u", urgency,
        "-t", str(timeout_ms),
        "-h", "string:x-canonical-private-synchronous:voice2txt-dictate",
        title,
    ]
    if body:
        cmd.append(body)
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")},
        )
    except Exception:
        pass


def get_api_key() -> str:
    env_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        return API_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class PipeWireMic:
    """Linux PipeWire 16kHz 单声道 PCM16 麦克风采集"""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._chunk_bytes = int(TARGET_RATE * 0.1) * 2
        self._tail = b""
        self._lock = threading.Lock()

    def open(self) -> None:
        self._tail = b""
        proc = subprocess.Popen(
            [
                "pw-record",
                "--format", "s16",
                "--rate", str(TARGET_RATE),
                "--channels", "1",
                "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.05)
        if proc.poll() is not None:
            err = proc.stderr.read().decode(errors="ignore").strip() if proc.stderr else ""
            raise RuntimeError(f"pw-record 启动失败: {err or proc.returncode}")
        self._proc = proc

    def read(self) -> bytes:
        proc = self._proc
        if not proc or not proc.stdout:
            return b""
        data = proc.stdout.read(self._chunk_bytes)
        if not data:
            return b""
        if self._tail:
            data = self._tail + data
            self._tail = b""
        if len(data) % 2:
            self._tail = data[-1:]
            data = data[:-1]
        return data

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if not proc:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream:
                try:
                    stream.close()
                except Exception:
                    pass


class DictateController:
    """管理全局快捷键听写状态机：idle -> recording -> finishing -> idle"""

    def __init__(
        self,
        asr_model: str = DEFAULT_ASR_MODEL,
        polish_model: str = POLISH_MODEL,
        enable_polish: bool = True,
    ):
        self.asr_model = asr_model
        self.polish_model = polish_model
        self.enable_polish = enable_polish

        self._op_lock = threading.Lock()
        self._data_lock = threading.Lock()
        self._state = "idle"  # idle | recording | finishing
        self._last_toggle_t = 0.0
        self._press_t = 0.0
        self._generation = 0

        self._mic: PipeWireMic | None = None
        self._recognition: Recognition | None = None
        self._feed_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._max_timer: threading.Timer | None = None

        self._sentences: list[str] = []
        self._current_text = ""
        self._error = ""
        self._frames_sent = 0
        self._api_key = ""

    @property
    def state(self) -> str:
        with self._data_lock:
            return self._state

    def start_ptt(self) -> str:
        """按住说话：按下时立刻开始听写"""
        with self._op_lock:
            if self._state != "idle":
                return f"ignored({self._state})"
            self._press_t = time.monotonic()
            return self._start_locked(ptt=True)

    def stop_ptt(self) -> str:
        """按住说话：松开时停止听写、润色并自动上屏"""
        with self._op_lock:
            if self._state != "recording":
                return f"ignored({self._state})"
            held = time.monotonic() - self._press_t
            self._state = "finishing"
            if held < MIN_HOLD_SECONDS:
                threading.Thread(target=self._cancel_short_press, args=(held,), daemon=True).start()
                return "cancelled_short"
            threading.Thread(target=self._finish_and_paste, daemon=True).start()
            return "finishing"

    def toggle(self) -> str:
        """开关模式（供 CLI 手动测试或备用）"""
        now = time.monotonic()
        with self._op_lock:
            if now - self._last_toggle_t < DEBOUNCE_SECONDS:
                return f"ignored(debounce:{self._state})"
            self._last_toggle_t = now

            if self._state == "idle":
                self._press_t = now
                return self._start_locked(ptt=False)
            if self._state == "recording":
                self._state = "finishing"
                threading.Thread(target=self._finish_and_paste, daemon=True).start()
                return "finishing"
            return "busy(finishing)"

    def _start_locked(self, ptt: bool = True) -> str:
        api_key = get_api_key()
        if not api_key:
            _notify("❌ 缺少 API Key", "请先在 voice2txt WebUI 中填写并保存 DashScope API Key", 4000, "critical")
            return "error:no_api_key"

        disable_proxy_env()
        dashscope.api_key = api_key
        dashscope.base_websocket_api_url = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
        self._api_key = api_key

        with self._data_lock:
            self._generation += 1
            gen = self._generation
            self._sentences = []
            self._current_text = ""
            self._error = ""
            self._frames_sent = 0
            self._state = "recording"

        stop_event = threading.Event()
        self._stop_event = stop_event

        mic = PipeWireMic()
        try:
            mic.open()
        except Exception as e:
            with self._data_lock:
                self._state = "idle"
            _log(f"麦克风打开失败: {e}")
            _notify("❌ 麦克风打开失败", str(e), 4000, "critical")
            return f"error:{e}"

        controller = self

        class Callback(RecognitionCallback):
            def on_open(self) -> None:
                _log(f"听写开始 (gen={gen}, mode={'ptt' if ptt else 'toggle'}, model={controller.asr_model})")

            def on_close(self) -> None:
                _log(f"ASR 连接关闭 (gen={gen})")

            def on_complete(self) -> None:
                _log(f"ASR 完成 (gen={gen})")

            def on_error(self, message) -> None:
                err = getattr(message, "message", str(message))
                _log(f"ASR 错误 (gen={gen}): {err}")
                with controller._data_lock:
                    if controller._generation != gen:
                        return
                    controller._error = err
                stop_event.set()

            def on_event(self, result: RecognitionResult) -> None:
                sentence = result.get_sentence()
                if not isinstance(sentence, dict) or "text" not in sentence:
                    return
                text = sentence["text"]
                with controller._data_lock:
                    if controller._generation != gen:
                        return
                    if RecognitionResult.is_sentence_end(sentence):
                        if text:
                            controller._sentences.append(text)
                        controller._current_text = ""
                    else:
                        controller._current_text = text

        rec_kwargs = (
            {
                "intermediate_result_enabled": True,
                "disfluency_removal_enabled": False,
                "vad_model": "near_meeting_16k",
            }
            if self.asr_model == QWEN_ASR_MODEL
            else {"semantic_punctuation_enabled": False}
        )
        recognition = Recognition(
            model=self.asr_model,
            format="pcm",
            sample_rate=TARGET_RATE,
            callback=Callback(),
            **rec_kwargs,
        )

        try:
            recognition.start()
        except Exception as e:
            mic.close()
            with self._data_lock:
                self._state = "idle"
            _log(f"连接 DashScope 失败: {e}")
            _notify("❌ 连接 DashScope 失败", str(e), 4000, "critical")
            return f"error:{e}"

        self._mic = mic
        self._recognition = recognition

        def feed_audio() -> None:
            try:
                while not stop_event.is_set():
                    try:
                        data = mic.read()
                    except Exception as e:
                        if not stop_event.is_set():
                            _log(f"读取麦克风异常 (gen={gen}): {e}")
                            with controller._data_lock:
                                if controller._generation == gen and not controller._error:
                                    controller._error = f"麦克风异常: {e}"
                            stop_event.set()
                        break
                    if not data:
                        if not stop_event.is_set():
                            _log(f"麦克风流中断 (gen={gen})")
                            stop_event.set()
                        break
                    try:
                        recognition.send_audio_frame(data)
                        with controller._data_lock:
                            if controller._generation == gen:
                                controller._frames_sent += 1
                    except Exception as e:
                        if not stop_event.is_set():
                            _log(f"发送音频帧失败 (gen={gen}): {e}")
                            with controller._data_lock:
                                if controller._generation == gen and not controller._error:
                                    controller._error = f"连接中断: {e}"
                            stop_event.set()
                        break
            finally:
                mic.close()

        self._feed_thread = threading.Thread(target=feed_audio, daemon=True)
        self._feed_thread.start()

        def auto_timeout() -> None:
            with self._op_lock:
                if self._state == "recording" and self._generation == gen:
                    _log(f"达到最大听写时长 {MAX_RECORD_SECONDS}s，自动收尾")
                    self._state = "finishing"
                    threading.Thread(target=self._finish_and_paste, daemon=True).start()

        self._max_timer = threading.Timer(MAX_RECORD_SECONDS, auto_timeout)
        self._max_timer.daemon = True
        self._max_timer.start()

        tip = "松开计算器键自动润色上屏" if ptt else "说完再按一次计算器键自动润色上屏"
        _notify("🎤 正在听写...", tip, 0)
        return "recording"

    def _teardown_capture(self, drain_tail: bool) -> tuple[str, str, int, str]:
        if drain_tail and not self._stop_event.is_set():
            time.sleep(0.22)

        self._stop_event.set()

        if self._max_timer:
            self._max_timer.cancel()
            self._max_timer = None

        mic = self._mic
        self._mic = None
        if mic:
            mic.close()

        feed_thread = self._feed_thread
        self._feed_thread = None
        if feed_thread and feed_thread.is_alive():
            feed_thread.join(timeout=1.5)

        recognition = self._recognition
        self._recognition = None
        if recognition:
            try:
                recognition.stop()
            except Exception as e:
                _log(f"recognition.stop 提示: {e}")

        with self._data_lock:
            if self._current_text.strip():
                self._sentences.append(self._current_text)
                self._current_text = ""
            raw_text = "".join(self._sentences).strip()
            err = self._error
            frames = self._frames_sent
            api_key = self._api_key
        return raw_text, err, frames, api_key

    def _cancel_short_press(self, held: float) -> None:
        try:
            self._teardown_capture(drain_tail=False)
            _log(f"按键时长过短 ({held*1000:.0f}ms)，已忽略")
            _notify("🎤 按住说话模式", "请按住计算器键不放说话，松开后自动上屏", 2200)
        finally:
            with self._op_lock:
                self._state = "idle"

    def _finish_and_paste(self) -> None:
        t0 = time.perf_counter()
        _notify("✨ 正在润色...", "稍候自动粘贴到当前输入框", 5000)

        try:
            raw_text, err, frames, api_key = self._teardown_capture(drain_tail=True)
            t_asr_done = time.perf_counter()

            if not raw_text:
                _log(f"听写为空 (frames={frames}, err={err!r})")
                if err:
                    _notify("❌ 听写失败", err, 3500, "critical")
                else:
                    _notify("⚠️ 未识别到语音", "请按住说话并确认麦克风音量正常", 2200)
                return

            final_text = raw_text
            if self.enable_polish and api_key:
                final_text = polish_text(raw_text, api_key, model=self.polish_model).strip() or raw_text

            t_polish_done = time.perf_counter()
            copied, pasted = copy_and_paste(final_text)
            total_ms = (time.perf_counter() - t0) * 1000
            asr_ms = (t_asr_done - t0) * 1000
            polish_ms = (t_polish_done - t_asr_done) * 1000
            _log(
                f"上屏完成 (frames={frames}, asr_stop={asr_ms:.0f}ms, polish={polish_ms:.0f}ms, "
                f"total={total_ms:.0f}ms, copied={copied}, pasted={pasted}): {final_text}"
            )

            preview = final_text if len(final_text) <= 60 else final_text[:57] + "..."
            if pasted:
                _notify(f"✅ 已上屏 ({total_ms/1000:.1f}s)", preview, 2500)
            elif copied:
                _notify("📋 已复制到剪贴板（请 Ctrl+V）", preview, 3000)
            else:
                _notify("❌ 写入剪贴板失败", preview, 3500, "critical")
        finally:
            with self._op_lock:
                self._state = "idle"

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._max_timer:
            self._max_timer.cancel()
        if self._mic:
            self._mic.close()
        if self._recognition:
            try:
                self._recognition.stop()
            except Exception:
                pass


class X11PushToTalkListener:
    """通过 X11 XGrabKey 监听单个物理按键的按下与松开（原生屏蔽键盘连发）"""

    def __init__(self, key_name: str, controller: DictateController, stop_event: threading.Event):
        self.key_name = key_name
        self.controller = controller
        self.stop_event = stop_event
        self._thread: threading.Thread | None = None
        self.grabbed_keycode = 0
        self.ready_event = threading.Event()
        self.startup_error = ""

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="x11-ptt-listener", daemon=True)
        self._thread.start()
        self.ready_event.wait(timeout=18.0)

    def _run(self) -> None:
        x11_path = ctypes.util.find_library("X11")
        if not x11_path:
            self.startup_error = "未找到 libX11"
            self.ready_event.set()
            return

        x11 = ctypes.cdll.LoadLibrary(x11_path)
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XConnectionNumber.argtypes = [ctypes.c_void_p]
        x11.XConnectionNumber.restype = ctypes.c_int
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XStringToKeysym.restype = ctypes.c_ulong
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XGrabKey.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        x11.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XPending.restype = ctypes.c_int
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XEvent)]
        x11.XPeekEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XEvent)]
        x11.XkbSetDetectableAutoRepeat.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        x11.XkbSetDetectableAutoRepeat.restype = ctypes.c_int

        err_handler_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        x11.XSetErrorHandler.argtypes = [err_handler_t]
        x11.XSetErrorHandler.restype = ctypes.c_void_p

        grab_errors: list[int] = []

        @err_handler_t
        def _on_x_error(_dpy, _ev_ptr):
            grab_errors.append(1)
            return 0

        display_name = os.environ.get("DISPLAY", ":0").encode("utf-8")
        mod_masks = (0, 0x2, 0x10, 0x12)
        dpy = None
        root = 0
        keycode = 0
        supported = ctypes.c_int(0)

        # 开机登录后 X11 与桌面环境可能尚在初始化，最多重试 15 秒
        for attempt in range(15):
            if self.stop_event.is_set():
                self.ready_event.set()
                return
            dpy = x11.XOpenDisplay(display_name)
            if not dpy:
                time.sleep(1.0)
                continue

            root = x11.XDefaultRootWindow(dpy)
            keysym = x11.XStringToKeysym(self.key_name.encode("utf-8"))
            keycode = x11.XKeysymToKeycode(dpy, keysym) if keysym else 0
            if not keycode:
                x11.XCloseDisplay(dpy)
                dpy = None
                time.sleep(1.0)
                continue

            x11.XkbSetDetectableAutoRepeat(dpy, 1, ctypes.byref(supported))
            grab_errors.clear()
            x11.XSetErrorHandler(_on_x_error)
            for mods in mod_masks:
                x11.XGrabKey(dpy, keycode, mods, root, 0, _GRAB_MODE_ASYNC, _GRAB_MODE_ASYNC)
            x11.XSync(dpy, 0)

            if not grab_errors:
                break

            for mods in mod_masks:
                x11.XUngrabKey(dpy, keycode, mods, root)
            x11.XSync(dpy, 0)
            x11.XCloseDisplay(dpy)
            dpy = None
            if attempt == 0:
                _log(f"等待按键 {self.key_name} 释放并重试绑定...")
            time.sleep(1.0)

        if not dpy:
            self.startup_error = (
                f"无法绑定按键 {self.key_name}（X11 显示 {display_name.decode(errors='ignore')} "
                f"未就绪或按键被其他程序占用）"
            )
            _log(f"WARNING: {self.startup_error}")
            self.ready_event.set()
            return

        self.grabbed_keycode = keycode
        _log(
            f"X11 按住说监听已就绪: key={self.key_name} (keycode={keycode}, "
            f"detectable_autorepeat={bool(supported.value)})"
        )
        self.ready_event.set()

        fd = x11.XConnectionNumber(dpy)
        ev = _XEvent()
        nxt = _XEvent()
        key_held = False

        try:
            while not self.stop_event.is_set():
                if x11.XPending(dpy) == 0:
                    r, _, _ = select.select([fd], [], [], 0.2)
                    if not r:
                        continue
                while x11.XPending(dpy) > 0:
                    x11.XNextEvent(dpy, ctypes.byref(ev))
                    if ev.type == _X_KEY_PRESS and ev.xkey.keycode == keycode:
                        if not key_held:
                            key_held = True
                            self.controller.start_ptt()
                    elif ev.type == _X_KEY_RELEASE and ev.xkey.keycode == keycode:
                        # 二次兜底过滤自动连发：若紧接着同时间戳 KeyPress，说明按键未松开
                        if x11.XPending(dpy) > 0:
                            x11.XPeekEvent(dpy, ctypes.byref(nxt))
                            if (
                                nxt.type == _X_KEY_PRESS
                                and nxt.xkey.keycode == keycode
                                and nxt.xkey.time == ev.xkey.time
                            ):
                                x11.XNextEvent(dpy, ctypes.byref(nxt))
                                continue
                        if key_held:
                            key_held = False
                            self.controller.stop_ptt()
        finally:
            for mods in mod_masks:
                x11.XUngrabKey(dpy, keycode, mods, root)
            x11.XSync(dpy, 0)
            x11.XCloseDisplay(dpy)


def _cleanup_socket() -> None:
    for p in (SOCK_PATH, PID_PATH):
        try:
            p.unlink()
        except OSError:
            pass


def run_daemon(
    asr_model: str,
    polish_model: str,
    enable_polish: bool,
    ptt_key: str | None = DEFAULT_PTT_KEY,
) -> None:
    if SOCK_PATH.exists():
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                s.connect(str(SOCK_PATH))
                s.sendall(b"status")
                resp = s.recv(256).decode(errors="ignore").strip()
                if resp:
                    _log(f"守护进程已在运行: {resp}")
                    return
        except OSError:
            try:
                SOCK_PATH.unlink()
            except OSError:
                pass

    controller = DictateController(
        asr_model=asr_model,
        polish_model=polish_model,
        enable_polish=enable_polish,
    )

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCK_PATH))
    os.chmod(SOCK_PATH, 0o600)
    srv.listen(8)

    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    atexit.register(_cleanup_socket)

    stop_server = threading.Event()

    ptt_listener: X11PushToTalkListener | None = None
    if ptt_key:
        ptt_listener = X11PushToTalkListener(ptt_key, controller, stop_server)
        ptt_listener.start()
        if ptt_listener.startup_error:
            _notify("⚠️ 听写快捷键绑定失败", ptt_listener.startup_error, 4000, "critical")
            _cleanup_socket()
            sys.exit(1)

    def _on_signal(signum, _frame):
        _log(f"收到信号 {signum}，正在退出听写守护进程")
        stop_server.set()
        controller.shutdown()
        try:
            srv.close()
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    _log(
        f"全局听写守护进程已就绪 (PID={os.getpid()}, asr={asr_model}, "
        f"polish={polish_model if enable_polish else 'off'}, ptt_key={ptt_key or 'off'})"
    )

    srv.settimeout(1.0)
    while not stop_server.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        with conn:
            try:
                cmd = conn.recv(128).decode(errors="ignore").strip().lower()
                if cmd == "toggle":
                    reply = controller.toggle()
                elif cmd == "status":
                    kc = ptt_listener.grabbed_keycode if ptt_listener else 0
                    reply = f"{controller.state} (pid={os.getpid()}, ptt={ptt_key or 'off'}:{kc})"
                elif cmd == "stop-daemon":
                    reply = "stopping"
                    stop_server.set()
                    controller.shutdown()
                else:
                    reply = f"unknown:{cmd}"
                conn.sendall(reply.encode("utf-8"))
            except Exception as e:
                _log(f"处理命令异常: {e}")

    _cleanup_socket()


def send_command(cmd: str, auto_start: bool = False) -> str:
    def _try_once() -> str | None:
        if not SOCK_PATH.exists():
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(2.0)
                s.connect(str(SOCK_PATH))
                s.sendall(cmd.encode("utf-8"))
                return s.recv(256).decode(errors="ignore").strip()
        except OSError:
            return None

    resp = _try_once()
    if resp is not None:
        return resp
    if not auto_start:
        return "not_running"

    py = ROOT_DIR / ".venv/bin/python"
    python_exe = str(py) if py.exists() else sys.executable
    env = build_direct_env()
    env["PYTHONUNBUFFERED"] = "1"
    with LOG_PATH.open("a", encoding="utf-8") as log:
        subprocess.Popen(
            [python_exe, "-u", "-m", "voice2txt.dictate", "--daemon"],
            cwd=str(ROOT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            env=env,
        )

    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        resp = _try_once()
        if resp is not None:
            return resp
        time.sleep(0.1)
    return "error:daemon_start_timeout"


def main() -> None:
    parser = argparse.ArgumentParser(description="voice2txt 全局快捷键一键听写")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--daemon", action="store_true", help="启动后台守护进程")
    group.add_argument("--toggle", action="store_true", help="切换开始/停止听写")
    group.add_argument("--status", action="store_true", help="查看状态")
    group.add_argument("--stop", action="store_true", help="停止守护进程")
    parser.add_argument("--model", default=DEFAULT_ASR_MODEL, help=f"语音模型 (默认: {DEFAULT_ASR_MODEL})")
    parser.add_argument("--polish-model", default=POLISH_MODEL, help=f"润色模型 (默认: {POLISH_MODEL})")
    parser.add_argument("--ptt-key", default=DEFAULT_PTT_KEY, help=f"按住说快捷键名 (默认: {DEFAULT_PTT_KEY}，传 none 禁用)")
    parser.add_argument("--no-polish", action="store_true", help="关闭 LLM 润色")
    args = parser.parse_args()

    ptt_key = None if (args.ptt_key or "").lower() in ("", "none", "off") else args.ptt_key

    if args.daemon:
        run_daemon(args.model, args.polish_model, not args.no_polish, ptt_key=ptt_key)
    elif args.status:
        print(send_command("status", auto_start=False))
    elif args.stop:
        print(send_command("stop-daemon", auto_start=False))
    else:
        print(send_command("toggle", auto_start=True))


if __name__ == "__main__":
    main()
