import argparse
import asyncio
import re
import threading
import time

import numpy as np
import open_xiaoai_server

from config import APP_CONFIG
from xiaozhi.bridges.oh2p_led import reset_led_state, suppress_native_xiaoai_playback
from xiaozhi.event import EventManager, Step
from xiaozhi.ref import get_speaker, get_xiaozhi, set_xiaoai
from xiaozhi.services.audio.aec_subband import SubbandAec
from xiaozhi.services.audio.stream import GlobalStream
from xiaozhi.services.protocols.typing import DeviceState
from xiaozhi.services.speaker import SpeakerManager
from xiaozhi.utils.base import json_decode

ASCII_BANNER = """
▄▖      ▖▖▘    ▄▖▄▖
▌▌▛▌█▌▛▌▚▘▌▀▌▛▌▌▌▐ 
▙▌▙▌▙▖▌▌▌▌▌█▌▙▌▛▌▟▖
  ▌                
                                                                                                                
v1.0.0  by: https://del.wang
"""


def _log_future_error(fut):
    try:
        fut.result()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"⚠️ XiaoAI 异步任务异常: {e}")


class XiaoAI:
    mode = "xiaoai"
    speaker = SpeakerManager()
    async_loop: asyncio.AbstractEventLoop = None
    _aec: SubbandAec = None
    _aec_lock = threading.Lock()
    _aec_metrics: dict = None
    _aec_last_log: float = 0.0
    _uplink_gain: float = 4.0
    _last_final_instruction_at: float = 0.0

    @classmethod
    def _is_luna_takeover_text(cls, text: str) -> bool:
        """Match explicit Luna wake phrases derived from APP_CONFIG['wakeup']['keywords']."""
        norm = re.sub(r"[\s，。！？,.!?、~～\"'“”‘’]+", "", text or "").lower()
        if not norm:
            return False
        keywords = APP_CONFIG.get("wakeup", {}).get("keywords", [])
        substring_phrases = []
        exact_phrases = set()
        for kw in keywords:
            if kw == "停一下":
                continue
            kw_norm = re.sub(r"[\s，。！？,.!?、~～\"'“”‘’]+", "", kw or "").lower()
            if not kw_norm:
                continue
            if len(kw_norm) <= 2:
                exact_phrases.add(kw_norm)
            else:
                substring_phrases.append(kw_norm)
        if any(p in norm for p in substring_phrases):
            return True
        return norm in exact_phrases

    @classmethod
    def setup_mode(cls):
        set_xiaoai(cls)
        parser = argparse.ArgumentParser(
            description="小爱音箱接入小智 AI | by: https://del.wang"
        )
        parser.add_argument(
            "--mode",
            type=str,
            choices=["xiaoai", "xiaozhi"],
            default="xiaoai",
            help="运行模式：【xiaoai】使用小爱音箱的输入输出音频（默认）、【xiaozhi】使用本地电脑的输入输出音频",
        )
        args = parser.parse_args()
        if args.mode == "xiaozhi":
            cls.mode = "xiaozhi"

    @classmethod
    def on_input_data(cls, data: bytes):
        GlobalStream.input(data)

    @classmethod
    def on_aec_frame(cls, mic: np.ndarray, ref: np.ndarray) -> bytes:
        with cls._aec_lock:
            aec = cls._aec
            gain = cls._uplink_gain
        if aec is None:
            return mic.astype("<i2", copy=False).tobytes()
        with cls._aec_lock:
            cleaned, metrics = aec.process(mic, ref)
            if gain != 1.0 and cleaned.size:
                out = np.rint(
                    np.clip(cleaned.astype(np.float32) * gain, -32768.0, 32767.0)
                ).astype("<i2")
                metrics["cleaned_rms"] = round(
                    float(np.sqrt(np.mean(out.astype(np.float32) ** 2))), 1
                )
            else:
                out = cleaned.astype("<i2", copy=False)
            cls._aec_metrics = metrics
            now = time.monotonic()
            if metrics.get("ref_active") and (now - cls._aec_last_log) >= 3.0:
                cls._aec_last_log = now
                print(
                    f"🎛️ AEC ref_rms={metrics['ref_rms']} cleaned_rms={metrics['cleaned_rms']} "
                    f"red={metrics['reduction_db']}dB best={metrics['best_reduction_db']}dB "
                    f"conv={metrics['aec_converged']} clip={metrics['ref_clipped']}"
                )
        return out.tobytes()

    @classmethod
    def get_aec_metrics(cls):
        with cls._aec_lock:
            return dict(cls._aec_metrics) if cls._aec_metrics else None

    @classmethod
    def reset_aec(cls):
        with cls._aec_lock:
            if cls._aec is not None:
                cls._aec.reset()
            cls._aec_metrics = None
            cls._aec_last_log = 0.0

    @classmethod
    def on_playback_reset(cls):
        with cls._aec_lock:
            if cls._aec is not None:
                cls._aec.on_playback_reset()
                cls._aec_metrics = dict(cls._aec.last_metrics)
            else:
                cls._aec_metrics = None
            cls._aec_last_log = 0.0

    @classmethod
    def on_output_data(cls, data: bytes):
        open_xiaoai_server.enqueue_output_data(data)

    @classmethod
    async def run_shell(cls, script: str, timeout: float = 10 * 1000):
        return await open_xiaoai_server.run_shell(script, timeout)

    @classmethod
    def _schedule_native_leak_suppression(cls, with_followup: bool = True) -> None:
        loop = cls.async_loop
        if loop is None or loop.is_closed():
            return

        async def _suppress():
            await suppress_native_xiaoai_playback(get_speaker())
            if with_followup:
                await asyncio.sleep(0.6)
                if EventManager.current_step not in (Step.idle, Step.on_interrupt):
                    await suppress_native_xiaoai_playback(get_speaker())

        def _spawn():
            task = asyncio.create_task(_suppress())
            task.add_done_callback(_log_future_error)

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            _spawn()
        else:
            loop.call_soon_threadsafe(_spawn)

    @classmethod
    async def on_event(cls, event: str):
        event_json = json_decode(event)
        if not isinstance(event_json, dict):
            return
        event_data = event_json.get("data")
        event_type = event_json.get("event")

        if not event_type:
            return

        if event_type == "instruction" and isinstance(event_data, dict) and event_data.get("NewLine"):
            line = json_decode(event_data.get("NewLine"))
            if not isinstance(line, dict):
                return
            header = line.get("header")
            if (
                isinstance(header, dict)
                and header.get("namespace") == "SpeechRecognizer"
                and header.get("name") == "RecognizeResult"
            ):
                payload = line.get("payload")
                if not isinstance(payload, dict):
                    payload = {}
                results = payload.get("results") or []
                text = (
                    results[0].get("text")
                    if isinstance(results, list) and results and isinstance(results[0], dict)
                    else ""
                )
                if text and EventManager.current_step == Step.idle and cls._is_luna_takeover_text(text):
                    # 统一复用 EventManager.wakeup 的 _state_lock 1.5s 跨源防抖锁（on_interrupt 自动清零）
                    print(f"⚡ 借力小爱硬件AEC识别到唤醒词「{text}」，立即硬切露娜")
                    await EventManager.wakeup(text, "xiaoai_takeover")
                    return
                if not text and not payload.get("is_vad_begin"):
                    ignore_reason = EventManager.should_ignore_xiaoai_wake(
                        cls._last_final_instruction_at
                    )
                    if ignore_reason:
                        print(f"🛡️ 忽略原厂小爱残留事件 ({ignore_reason})")
                        return
                    xz = get_xiaozhi()
                    xz_busy = xz is not None and xz.device_state != DeviceState.IDLE
                    if EventManager.current_step not in (Step.idle, Step.on_interrupt) or xz_busy:
                        print("🔥 唤醒小爱（立即让路原厂小爱）")
                        EventManager.on_interrupt()
                elif text and payload.get("is_final"):
                    cls._last_final_instruction_at = time.monotonic()
                    if EventManager.current_step == Step.idle:
                        print(f"🔥 收到指令: {text}")
                        await EventManager.wakeup(text, "xiaoai")
                    elif EventManager.current_step != Step.on_interrupt:
                        print(f"🛡️ 露娜活跃期拦截原厂小爱残留指令「{text}」，强制静默原厂播报")
                        cls._schedule_native_leak_suppression(with_followup=True)
                    else:
                        print(f"🔥 收到指令: {text}")
        elif event_type == "playing":
            status = str(event_data).lower()
            get_speaker().status = status
            if status == "playing" and EventManager.current_step not in (Step.idle, Step.on_interrupt):
                print("🛡️ 露娜活跃期检测到原厂小爱开始播报，立即静默原厂")
                cls._schedule_native_leak_suppression(with_followup=False)

    @classmethod
    def __init_background_event_loop(cls):
        ready = threading.Event()

        def run_event_loop():
            cls.async_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(cls.async_loop)
            ready.set()
            cls.async_loop.run_forever()

        thread = threading.Thread(target=run_event_loop, daemon=True)
        thread.start()
        ready.wait(timeout=5.0)

    @classmethod
    def __on_event(cls, event: str):
        if cls.async_loop is None:
            return
        fut = asyncio.run_coroutine_threadsafe(
            cls.on_event(event),
            cls.async_loop,
        )
        fut.add_done_callback(_log_future_error)

    @classmethod
    def __on_connect(cls, addr=None):
        reset_led_state()

    @classmethod
    def __on_disconnect(cls, addr=None):
        reset_led_state()
        if EventManager.current_step != Step.idle:
            EventManager.on_disconnected()

    @classmethod
    async def init_xiaoai(cls):
        barge_cfg = APP_CONFIG.get("barge_in", {})
        if barge_cfg.get("enabled"):
            cls._uplink_gain = float(barge_cfg.get("uplink_gain", 4.0))
            cls._aec = SubbandAec(
                n_fft=256,
                hop=128,
                taps=8,
                tau_s=1.0,
                solve_every=4,
                sample_rate=16000,
                min_reduction_db=float(barge_cfg.get("min_reduction_db", 6.0)),
            )
            open_xiaoai_server.register_fn("on_aec_frame", cls.on_aec_frame)
        GlobalStream.on_output_data = cls.on_output_data
        open_xiaoai_server.register_fn("on_input_data", cls.on_input_data)
        open_xiaoai_server.register_fn("on_event", cls.__on_event)
        open_xiaoai_server.register_fn("on_connect", cls.__on_connect)
        open_xiaoai_server.register_fn("on_disconnect", cls.__on_disconnect)
        cls.__init_background_event_loop()
        print(ASCII_BANNER)
        await open_xiaoai_server.start_server()
