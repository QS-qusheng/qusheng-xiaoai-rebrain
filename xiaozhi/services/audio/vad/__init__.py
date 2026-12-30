import threading
import time

import numpy as np

from config import APP_CONFIG
from xiaozhi.event import EventManager
from xiaozhi.ref import get_xiaoai, set_vad
from xiaozhi.services.audio.stream import MyAudio
from xiaozhi.services.audio.vad.silero import Silero
from xiaozhi.services.protocols.typing import AudioConfig
from xiaozhi.utils.base import get_env


class _VAD:
    def __init__(self):
        set_vad(self)

        config = APP_CONFIG.get("vad", {})
        barge_cfg = APP_CONFIG.get("barge_in", {})

        # 参数设置
        self.sample_rate = 16000
        self.frame_size = 512
        self.threshold = config.get("threshold", 0.08)
        self.min_speech_duration = config.get("min_speech_duration", 250)
        self.min_silence_duration = config.get("min_silence_duration", 700)

        # 插话打断（barge_in）参数
        self.barge_in_threshold = float(barge_cfg.get("vad_threshold", 0.55))
        self.barge_in_min_rms = float(barge_cfg.get("min_rms", 200.0))
        self.barge_in_min_speech_ms = float(barge_cfg.get("min_speech_duration", 288))
        self.barge_in_warmup_s = float(barge_cfg.get("warmup_ms", 400)) / 1000.0
        self.barge_in_min_reduction_db = float(barge_cfg.get("min_reduction_db", 6.0))
        self.barge_in_preroll_bytes = int(
            float(barge_cfg.get("preroll_ms", 600)) / 1000.0 * self.sample_rate * 2
        )
        self.wait_speech_tail_margin_s = float(barge_cfg.get("tail_margin_ms", 150)) / 1000.0

        # 状态变量
        self.paused = True
        self.thread = None
        self.speech_count = 0
        self.silence_count = 0
        self._resumed_at = 0.0
        self._ref_last_active_at = 0.0
        self._lock = threading.Lock()

        self.audio = None
        self.stream = None

        # 暂存的语音片段
        self.silence_frames = bytearray()  # 静音预缓冲
        self.speech_frames = bytearray()  # 语音片段
        self.target = None  # 检测目标 speech/silence/barge_in/wait_speech

    def _reset_state(self):
        """重置状态"""
        self.speech_count = 0
        self.silence_count = 0
        self._ref_last_active_at = 0.0
        self.speech_frames = bytearray()
        self.silence_frames = bytearray()

    def start(self):
        """启动VAD检测器"""
        if not get_env("CLI"):
            return

        self._initialize_audio_stream()

        # 启动检测线程
        self.paused = False
        self.thread = threading.Thread(target=self._detection_loop, daemon=True)
        self.thread.start()

    def _pause_locked(self):
        """无锁内部暂停方法（供已持有 self._lock 的分支调用）"""
        self.paused = True
        self.target = None
        self._reset_state()
        if self.stream:
            self.stream.stop_stream()

    def pause(self):
        """暂停VAD检测"""
        if not get_env("CLI"):
            return

        with self._lock:
            self._pause_locked()

    def resume(self, target: str):
        """恢复VAD检测"""
        if not get_env("CLI"):
            return

        with self._lock:
            self._reset_state()
            self.target = target
            self._resumed_at = time.monotonic()
            if target == "wait_speech":
                # 句尾进入 wait_speech 时立刻给予 150ms 余音衰减保护窗
                self._ref_last_active_at = self._resumed_at
            self.paused = False
            if self.stream:
                self.stream.start_stream()

    def transition_to_wait_speech(self) -> None:
        """原地切至 wait_speech：保留流、预缓冲及 tts:stop 前已积累的 speech_frames/speech_count"""
        if not get_env("CLI"):
            return

        with self._lock:
            now = time.monotonic()
            self.target = "wait_speech"
            self._resumed_at = now
            self._ref_last_active_at = now
            self.paused = False
            if self.stream:
                self.stream.start_stream()

    def _append_preroll(self, frames: bytes, max_bytes: int) -> None:
        self.silence_frames.extend(frames)
        if len(self.silence_frames) > max_bytes:
            del self.silence_frames[:-max_bytes]

    def _drain_unread_tail_locked(self) -> bytes:
        if self.stream is not None and hasattr(self.stream, "input_bytes"):
            try:
                return self.stream.read(None) or b""
            except Exception:
                return b""
        return b""

    def _is_in_ref_tail(self, now: float) -> bool:
        xiaoai = get_xiaoai()
        metrics = xiaoai.get_aec_metrics() if xiaoai and hasattr(xiaoai, "get_aec_metrics") else None
        if metrics and metrics.get("ref_active", False):
            self._ref_last_active_at = now
            return True
        return (now - self._ref_last_active_at) < self.wait_speech_tail_margin_s

    def _handle_speech_frame(self, frames: bytes, target: str, in_ref_tail: bool = False):
        """处理语音帧（计数单位统一为采样点，非字节；持锁下返回待派发事件）"""
        samples = len(frames) // 2
        self.speech_count += samples
        self.silence_count = 0

        if target in ("speech", "barge_in", "wait_speech"):
            if not self.speech_frames:
                # 补入触发前预缓冲，保留开口第一个字
                self.speech_frames.extend(self.silence_frames)
            self.speech_frames.extend(frames)

        if target == "wait_speech":
            if in_ref_tail:
                action_kind = "barge_in"
                min_ms = self.barge_in_min_speech_ms
            else:
                action_kind = "speech"
                min_ms = self.min_speech_duration
        elif target == "barge_in":
            action_kind = "barge_in"
            min_ms = self.barge_in_min_speech_ms
        elif target == "speech":
            action_kind = "speech"
            min_ms = self.min_speech_duration
        else:
            return None

        if self.speech_count >= min_ms * self.sample_rate / 1000:
            tail = self._drain_unread_tail_locked()
            if tail:
                self.speech_frames.extend(tail)
            speech_bytes = bytes(self.speech_frames)
            self._pause_locked()
            return (action_kind, speech_bytes)
        return None

    def _handle_silence_frame(self, frames: bytes, target: str):
        """处理静音帧（计数单位统一为采样点，非字节；持锁下返回待派发事件）"""
        samples = len(frames) // 2
        self.silence_count += samples
        self.speech_count = 0

        if target in ("speech", "barge_in", "wait_speech"):
            is_rolling = target in ("barge_in", "wait_speech")
            max_bytes = self.barge_in_preroll_bytes if is_rolling else int(0.5 * self.sample_rate * 2)
            if not self.speech_frames:
                self._append_preroll(frames, max_bytes)
            else:
                if is_rolling:
                    # 未达连续门槛回落静音：用 speech_frames（已含旧预缓冲）+ 本帧直接替换滚动预缓冲，避免重复拼接
                    self.silence_frames = bytearray(self.speech_frames)
                    self.silence_frames.extend(frames)
                    if len(self.silence_frames) > max_bytes:
                        del self.silence_frames[:-max_bytes]
                    self.speech_frames.clear()
                else:
                    self.speech_frames.extend(frames)

        if target == "silence" and self.silence_count >= self.min_silence_duration * self.sample_rate / 1000:
            self._pause_locked()
            return ("silence", None)
        return None

    def _initialize_audio_stream(self):
        """初始化独立的音频流"""
        try:
            self.audio = MyAudio.create()
            self.stream = self.audio.open(
                format=AudioConfig.FORMAT,
                channels=1,
                rate=self.sample_rate,
                input=True,
                frames_per_buffer=self.frame_size,
                start=True,
            )
            return True
        except Exception:
            return False

    def _close_audio_stream(self):
        """关闭音频流"""
        try:
            if self.stream:
                self.stream.stop_stream()
                self.stream.close()
                self.stream = None

            if self.audio:
                self.audio.terminate()
                self.audio = None
        except Exception:
            pass

    def _is_barge_in_speech(self, frames: bytes, speech_prob: float, apply_warmup: bool = True) -> bool:
        if apply_warmup and (time.monotonic() - self._resumed_at) < self.barge_in_warmup_s:
            return False
        xiaoai = get_xiaoai()
        metrics = xiaoai.get_aec_metrics() if xiaoai and hasattr(xiaoai, "get_aec_metrics") else None
        if not metrics:
            return False
        if metrics.get("ref_clipped", False):
            return False
        if metrics.get("ref_active", False):
            converged = bool(metrics.get("aec_converged", False))
            best_red = float(metrics.get("best_reduction_db", -1.0))
            if not converged or best_red < self.barge_in_min_reduction_db:
                return False
        audio_i16 = np.frombuffer(frames, dtype="<i2").astype(np.float32)
        rms = float(np.sqrt(np.mean(audio_i16 * audio_i16))) if audio_i16.size else 0.0
        return speech_prob >= self.barge_in_threshold and rms >= self.barge_in_min_rms

    def _detection_loop(self):
        """VAD检测主循环"""
        while True:
            if self.paused or not self.stream or self.target is None:
                time.sleep(0.05)
                continue

            target = self.target
            frames = self.stream.read(
                self.frame_size, exception_on_overflow=False
            )
            if len(frames) != self.frame_size * 2:
                time.sleep(0.01)
                continue

            speech_prob = Silero.vad(frames, self.sample_rate) or 0.0
            in_ref_tail = False
            if target == "barge_in":
                is_speech = self._is_barge_in_speech(frames, speech_prob, apply_warmup=True)
            elif target == "wait_speech":
                in_ref_tail = self._is_in_ref_tail(time.monotonic())
                if in_ref_tail:
                    is_speech = self._is_barge_in_speech(frames, speech_prob, apply_warmup=False)
                else:
                    is_speech = speech_prob >= self.threshold
            else:
                is_speech = speech_prob >= self.threshold

            action = None
            with self._lock:
                if self.paused or self.target != target:
                    continue
                if is_speech:
                    action = self._handle_speech_frame(frames, target, in_ref_tail=in_ref_tail)
                else:
                    action = self._handle_silence_frame(frames, target)

            # 释放 self._lock 后再回调 EventManager，防止死锁或锁序反转
            if action is not None:
                kind, payload = action
                if kind == "speech":
                    EventManager.on_speech(payload)
                elif kind == "barge_in":
                    EventManager.on_barge_in(payload)
                elif kind == "silence":
                    EventManager.on_silence()

            time.sleep(0.01)


VAD = _VAD()
