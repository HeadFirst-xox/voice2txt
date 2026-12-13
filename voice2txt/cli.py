#!/usr/bin/env python3
"""
麦克风实时语音转文字工具
基于阿里云百炼平台 Fun-ASR 实时语音识别 API
Windows 使用 pyaudio、Linux 使用 PipeWire (pw-record) 采集麦克风音频

使用方式:
  1. 设置环境变量: export DASHSCOPE_API_KEY="sk-xxx"  (Windows: set DASHSCOPE_API_KEY=sk-xxx)
  2. 运行: python -m voice2txt.cli
  3. 对着麦克风说话，实时输出识别文字
  4. 按 Ctrl+C 停止
"""

import os
import sys
import signal
import struct
import subprocess
import argparse
from pathlib import Path

from voice2txt.net import disable_proxy_env

disable_proxy_env()

import dashscope
from dashscope.audio.asr import Recognition, RecognitionCallback, RecognitionResult

from voice2txt.polish import POLISH_MODEL, polish_text

IS_WINDOWS = sys.platform == "win32"
TARGET_RATE = 16000
CHANNELS = 1

recognition: Recognition | None = None
mic_stream = None  # PyAudio stream (Windows) 或 Popen (Linux)
pa_instance = None  # PyAudio 实例 (仅 Windows)
output_file = None
final_texts: list[str] = []
enable_polish = False
polish_model = POLISH_MODEL


def safe_print(*args, **kwargs):
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        sep = kwargs.get("sep", " ")
        end = kwargs.get("end", "\n")
        file = kwargs.get("file", sys.stdout)
        flush = kwargs.get("flush", False)
        encoding = getattr(file, "encoding", None) or "utf-8"
        text = sep.join(str(arg) for arg in args)
        fallback = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        file.write(fallback + end)
        if flush:
            file.flush()


def downsample_pcm16(data: bytes, from_rate: int, to_rate: int) -> bytes:
    if from_rate == to_rate:
        return data
    ratio = from_rate / to_rate
    samples = struct.unpack(f"<{len(data) // 2}h", data)
    out = []
    pos = 0.0
    while int(pos) < len(samples):
        out.append(samples[int(pos)])
        pos += ratio
    return struct.pack(f"<{len(out)}h", *out)


def open_mic():
    """打开麦克风，返回后可通过 read_mic() 读取数据"""
    global mic_stream, pa_instance
    if IS_WINDOWS:
        import pyaudio
        pa_instance = pyaudio.PyAudio()
        mic_stream = pa_instance.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=TARGET_RATE,
            input=True,
            frames_per_buffer=int(TARGET_RATE * 0.1),
        )
        safe_print(f"麦克风已就绪 (pyaudio {TARGET_RATE}Hz)，开始说话吧... (Ctrl+C 停止)\n")
    else:
        mic_stream = subprocess.Popen(
            ["pw-record", "--format", "s16", "--rate", str(TARGET_RATE),
             "--channels", str(CHANNELS), "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        safe_print(f"麦克风已就绪 (pw-record {TARGET_RATE}Hz)，开始说话吧... (Ctrl+C 停止)\n")


def read_mic() -> bytes:
    """从麦克风读取一帧 PCM16 数据"""
    if IS_WINDOWS:
        chunk = int(TARGET_RATE * 0.1)
        return mic_stream.read(chunk, exception_on_overflow=False)
    else:
        chunk_bytes = int(TARGET_RATE * 0.1) * 2
        data = mic_stream.stdout.read(chunk_bytes)
        if not data:
            return b""
        if len(data) % 2:
            data = data[:-1]
        return data


def close_mic():
    global mic_stream, pa_instance
    if IS_WINDOWS:
        if mic_stream:
            try:
                mic_stream.stop_stream()
                mic_stream.close()
            except Exception:
                pass
            mic_stream = None
        if pa_instance:
            pa_instance.terminate()
            pa_instance = None
    else:
        if mic_stream:
            try:
                mic_stream.terminate()
                mic_stream.wait()
            except Exception:
                pass
            mic_stream = None


class RealtimeCallback(RecognitionCallback):
    def on_open(self) -> None:
        open_mic()

    def on_close(self) -> None:
        close_mic()

    def on_complete(self) -> None:
        safe_print("\n识别完成")

    def on_error(self, message) -> None:
        safe_print(f"\n识别错误: {message.message} (request_id: {message.request_id})")
        cleanup()
        sys.exit(1)

    def on_event(self, result: RecognitionResult) -> None:
        sentence = result.get_sentence()
        if not isinstance(sentence, dict) or "text" not in sentence:
            return

        text = sentence["text"]
        if RecognitionResult.is_sentence_end(sentence):
            final_texts.append(text)
            sys.stdout.write(f"\r\033[K[完成] {text}\n")
            sys.stdout.flush()
            if output_file:
                output_file.write(text + "\n")
                output_file.flush()
        else:
            sys.stdout.write(f"\r\033[K[识别中] {text}")
            sys.stdout.flush()


def cleanup():
    close_mic()
    if output_file:
        output_file.close()


def signal_handler(sig, frame):
    safe_print("\n\n停止识别...")
    if recognition:
        recognition.stop()
        req_id = recognition.get_last_request_id()
        first_delay = recognition.get_first_package_delay()
        last_delay = recognition.get_last_package_delay()
        safe_print(f"   request_id: {req_id}")
        safe_print(f"   首包延迟: {first_delay}ms, 尾包延迟: {last_delay}ms")

    if final_texts:
        safe_print(f"\n共识别 {len(final_texts)} 句:")
        for i, t in enumerate(final_texts, 1):
            safe_print(f"   {i}. {t}")

        if enable_polish:
            raw = "".join(final_texts)
            safe_print("\n正在润色...")
            polished = polish_text(raw, dashscope.api_key, model=polish_model)
            safe_print(f"\n润色结果:\n   {polished}")
            if output_file:
                output_file.write(f"\n--- 润色结果 ---\n{polished}\n")
                output_file.flush()

    cleanup()
    sys.exit(0)


def main():
    global recognition, output_file, enable_polish, polish_model

    parser = argparse.ArgumentParser(description="麦克风实时语音转文字工具")
    parser.add_argument(
        "--model",
        default="fun-asr-realtime",
        help="语音识别模型 (默认: fun-asr-realtime)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="DashScope API Key (也可通过 DASHSCOPE_API_KEY 环境变量设置)",
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help="将识别结果保存到文件",
    )
    parser.add_argument(
        "--semantic-punctuation",
        action="store_true",
        help="启用语义断句 (默认使用 VAD 断句)",
    )
    parser.add_argument(
        "--polish",
        action="store_true",
        help="停止录音后使用 LLM 润色识别文本（去口头禅、去重复、通顺语序）",
    )
    parser.add_argument(
        "--polish-model",
        default=POLISH_MODEL,
        help=f"润色模型 (默认: {POLISH_MODEL})",
    )
    args = parser.parse_args()

    api_key = args.api_key or os.environ.get("DASHSCOPE_API_KEY")
    if not api_key:
        key_file = Path(__file__).resolve().parent.parent / ".dashscope_api_key"
        if key_file.is_file():
            api_key = key_file.read_text(encoding="utf-8").strip()
    if not api_key:
        safe_print("请设置 API Key:")
        safe_print("   export DASHSCOPE_API_KEY='sk-xxx'")
        safe_print("   或使用 --api-key 参数")
        sys.exit(1)

    dashscope.api_key = api_key
    dashscope.base_websocket_api_url = (
        "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
    )

    enable_polish = args.polish
    polish_model = args.polish_model

    if args.output:
        output_file = open(args.output, "a", encoding="utf-8")
        safe_print(f"识别结果将保存到: {args.output}")

    backend = "pyaudio" if IS_WINDOWS else "pw-record"
    safe_print(f"模型: {args.model}")
    safe_print(f"录音后端: {backend}")
    if enable_polish:
        safe_print(f"润色: 已启用 ({polish_model})")
    safe_print(f"输出采样率: {TARGET_RATE}Hz, 格式: PCM, 单声道")
    safe_print("-" * 50)

    callback = RealtimeCallback()
    recognition = Recognition(
        model=args.model,
        format="pcm",
        sample_rate=TARGET_RATE,
        callback=callback,
        **({"intermediate_result_enabled": True,
            "disfluency_removal_enabled": False,
            "vad_model": "near_meeting_16k"}
           if args.model == "qwen-audio-3.1-asr-flash-message"
           else {"semantic_punctuation_enabled": args.semantic_punctuation}),
    )

    recognition.start()
    signal.signal(signal.SIGINT, signal_handler)

    while True:
        if mic_stream:
            data = read_mic()
            if not data:
                break
            try:
                recognition.send_audio_frame(data)
            except Exception:
                break
        else:
            break

    recognition.stop()


if __name__ == "__main__":
    main()
