import asyncio
import inspect
import threading
import time
from typing import Optional

from config import APP_CONFIG, set_led_mode
from xiaozhi.bridges import get_hardware_bridge
from xiaozhi.ref import (
    get_audio_codec,
    get_kws,
    get_speaker,
    get_vad,
    get_xiaoai,
    get_xiaozhi,
    set_speech_frames,
)
from xiaozhi.services.protocols.typing import AbortReason, DeviceState, ListeningMode
from xiaozhi.utils.base import get_env


REPLY_STEP_TIMEOUT_S = 15.0
REPLY_TOTAL_TIMEOUT_S = 35.0
BARGE_IN_ABORT_SETTLE_S = 0.08


class Step:
    idle = "idle"
    on_interrupt = "on_interrupt"
    on_stop_listen = "on_stop_listen"
    on_barge_in = "on_barge_in"
    on_wakeup = "on_wakeup"
    on_wait_speech = "on_wait_speech"
    on_tts_start = "on_tts_start"
    on_tts_end = "on_tts_end"
    on_search_progress = "on_search_progress"
    on_speech = "on_speech"
    on_silence = "on_silence"


def _log_task_error(task: asyncio.Task) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"⚠️ EventManager 任务异常: {e}")


async def _run_on_xiaozhi_loop(xiaozhi, coro):
    loop = getattr(xiaozhi, "loop", None)
    if loop is None or loop.is_closed():
        coro.close()
        raise RuntimeError("XiaoZhi event loop is not running")
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        return await coro
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return await asyncio.wrap_future(fut)


async def _enter_4ch_if_enabled() -> bool:
    barge_cfg = APP_CONFIG.get("barge_in", {})
    if not barge_cfg.get("enabled"):
        return False
    return await get_hardware_bridge().set_recording_mode(
        channels=int(barge_cfg.get("channels", 4)),
        bits_per_sample=int(barge_cfg.get("bits_per_sample", 16)),
        shift_bits=int(barge_cfg.get("shift_bits", 16)),
        mic_ch=int(barge_cfg.get("mic_ch", 2)),
        ref_ch=int(barge_cfg.get("ref_ch", 3)),
    )


def _begin_continuous_input_capture() -> None:
    codec = get_audio_codec()
    stream = getattr(codec, "input_stream", None) if codec is not None else None
    if stream is None:
        return
    if stream.is_active():
        stream.stop_stream()
    stream.start_stream()


async def _exit_to_1ch_idle(xiaoai, speaker, yield_to_xiaoai: bool = False) -> None:
    codec = get_audio_codec()
    stream = getattr(codec, "input_stream", None) if codec is not None else None
    if stream is not None and stream.is_active():
        stream.stop_stream()
    if APP_CONFIG.get("barge_in", {}).get("enabled"):
        await get_hardware_bridge().set_recording_mode(channels=1, bits_per_sample=16)
        if hasattr(xiaoai, "reset_aec"):
            xiaoai.reset_aec()
    after_wakeup = APP_CONFIG["wakeup"]["after_wakeup"]
    if "yield_to_xiaoai" in inspect.signature(after_wakeup).parameters:
        await after_wakeup(speaker, yield_to_xiaoai=yield_to_xiaoai)
    else:
        await after_wakeup(speaker)


class __EventManager:
    def __init__(self):
        self._state_lock = threading.RLock()
        self.session_id = 0
        self.current_step = Step.idle
        self.next_step_future: Optional[asyncio.Future] = None
        self._session_task: Optional[asyncio.Task] = None
        self._tts_seq = 0
        self._last_barge_in_at = 0.0
        self._last_wakeup_at = 0.0

    def should_ignore_xiaoai_wake(self, last_final_instruction_at: float = 0.0) -> Optional[str]:
        """过滤原厂小爱退场/指令尾包误触发：仅允许真正的“小爱同学”唤醒打断露娜"""
        now = time.monotonic()
        with self._state_lock:
            step = self.current_step
            last_wake = self._last_wakeup_at
        if last_wake > 0.0 and (now - last_wake) < 1.5 and step != Step.idle:
            return "post_wakeup_grace"
        if last_final_instruction_at > 0.0 and (now - last_final_instruction_at) < 1.2 and step != Step.idle:
            return "post_final_trailing"
        return None

    def _set_step_future(self, step: Step, step_data=None):
        fut = self.next_step_future
        if fut is not None and not fut.done():
            fut.set_result((step, step_data))
            self.next_step_future = None

    def update_step(self, step: Step, step_data=None):
        if not get_env("CLI"):
            return

        with self._state_lock:
            self.current_step = step
        loop = get_xiaoai().async_loop
        if loop is None:
            return
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            self._set_step_future(step, step_data)
        else:
            loop.call_soon_threadsafe(self._set_step_future, step, step_data)

    def commit_tts_start(self, apply_fn) -> bool:
        """与状态迁移同锁原子校验 current_step == Step.on_tts_start 并提交 SPEAKING/VAD/LED"""
        with self._state_lock:
            if self.current_step != Step.on_tts_start:
                return False
            apply_fn()
            return True

    async def wait_next_step(self, timeout=None):
        current_session = self.session_id
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.next_step_future = fut

        try:
            if timeout is not None:
                res = await asyncio.wait_for(fut, timeout=timeout)
            else:
                res = await fut
        except asyncio.TimeoutError:
            if self.next_step_future is fut:
                self.next_step_future = None
            return ("timeout", None)
        except asyncio.CancelledError:
            if self.next_step_future is fut:
                self.next_step_future = None
            raise

        if current_session != self.session_id:
            return ("interrupted", None)
        return res

    def on_interrupt(self):
        """用户喊小爱同学：入口毫秒级停掉露娜紫粉灯环并恢复 ledd（零闪烁让路），随后打断并退回 1ch 待机"""
        set_led_mode(get_speaker(), "off", yield_to_xiaoai=True)
        with self._state_lock:
            self._last_wakeup_at = 0.0
            self.session_id += 1
            self.update_step(Step.on_interrupt)
        self.start_session(Step.on_interrupt)

    def on_stop_listen(self):
        """用户喊“停一下”：秒停播报但不退回待机，直接继续聆听"""
        with self._state_lock:
            self.session_id += 1
            self.update_step(Step.on_stop_listen)
        self.start_session(Step.on_stop_listen)

    def on_barge_in(self, speech_buffer: bytes):
        """AEC + VAD 检测到播报期间真人插话：立即连续采音、秒停播报并携带预缓冲无缝续聊"""
        with self._state_lock:
            self._last_barge_in_at = time.monotonic()
            _begin_continuous_input_capture()
            self.session_id += 1
            self.update_step(Step.on_barge_in, speech_buffer)
        print(f"⚡ 检测到播报期间插话，立即打断并续聊 ({len(speech_buffer)} bytes)")
        self.start_session(Step.on_barge_in, speech_buffer)

    def on_disconnected(self):
        """云端断线/报错/外部中止：取消挂起会话并安全回退 1ch 待机熄灯"""
        with self._state_lock:
            self.session_id += 1
            self.update_step(Step.idle)
        xiaoai = get_xiaoai()
        loop = getattr(xiaoai, "async_loop", None) if xiaoai else None
        if loop is None or loop.is_closed():
            return

        def _cleanup():
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()
            task = asyncio.create_task(_exit_to_1ch_idle(xiaoai, get_speaker()))
            task.add_done_callback(_log_task_error)
            self._session_task = task

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            _cleanup()
        else:
            loop.call_soon_threadsafe(_cleanup)

    def on_wakeup(self):
        """用户唤醒（你好露娜）"""
        with self._state_lock:
            self._last_wakeup_at = time.monotonic()
            self.session_id += 1
            self.update_step(Step.on_wakeup)
        self.start_session(Step.on_wakeup)

    def on_tts_end(self, session_id):
        """TTS 正常结束（忽略打断/聆听/空闲阶段的迟到 stop 包）"""
        with self._state_lock:
            if self.current_step not in (Step.on_tts_start, Step.on_search_progress):
                return
            self.session_id += 1
            self.update_step(Step.on_tts_end)
        self.start_session(Step.on_tts_end)

    def on_tts_start(self, session_id):
        """TTS 开始"""
        with self._state_lock:
            self._tts_seq += 1
            self.update_step(Step.on_tts_start)

    def on_search_progress(self, text: str):
        """云端联网检索心跳（如 % web_search...）：仅在等待回复期间续期看门狗，不抢占聆听态"""
        with self._state_lock:
            if self.current_step in (Step.on_silence, Step.on_search_progress):
                self.update_step(Step.on_search_progress, text)

    def on_speech(self, speech_buffer: bytes):
        """检测到声音（开始说话）"""
        with self._state_lock:
            if self.current_step != Step.on_wait_speech:
                return
            _begin_continuous_input_capture()
            self.update_step(Step.on_speech, speech_buffer)

    def on_silence(self):
        """检测到静音（说话结束）"""
        with self._state_lock:
            self.update_step(Step.on_silence)

    def start_session(self, initial_step: Optional[str] = None, speech_buffer: Optional[bytes] = None):
        loop = get_xiaoai().async_loop
        if loop is None:
            return

        step_snapshot = initial_step if initial_step is not None else self.current_step

        def _replace_session():
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()
            task = asyncio.create_task(self.__start_session(step_snapshot, speech_buffer))
            task.add_done_callback(_log_task_error)
            self._session_task = task

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            _replace_session()
        else:
            loop.call_soon_threadsafe(_replace_session)

    async def __start_session(self, initial_step: str, pre_speech_buffer: Optional[bytes] = None):
        if not get_env("CLI"):
            return

        my_session = self.session_id
        vad = get_vad()
        codec = get_audio_codec()
        speaker = get_speaker()
        xiaoai = get_xiaoai()
        xiaozhi = get_xiaozhi()

        # 1) 先切 IDLE 截断迟到 Opus 下行包，再停掉音箱本地 aplay 缓冲与解码器残留；
        #    barge_in 分支保持 input_stream 持续采音，避免丢失 reset_playback() 期间说的话；
        #    on_tts_end + 4ch AEC 保留 VAD 流与预积累的句尾 <288ms 开口帧；
        #    on_wakeup 不在此清，以免清掉 before_wakeup 刚塞进去的提示音
        with self._state_lock:
            if self.session_id != my_session:
                return
            if initial_step == Step.on_barge_in:
                self.current_step = Step.on_barge_in
        aec_active = get_hardware_bridge().is_aec_active()
        preserve_input = initial_step == Step.on_barge_in and bool(pre_speech_buffer)
        preserve_vad = initial_step == Step.on_tts_end and aec_active
        xiaozhi.set_device_state(
            DeviceState.IDLE,
            preserve_input=preserve_input,
            preserve_vad=preserve_vad,
        )
        if initial_step in (Step.on_interrupt, Step.on_stop_listen, Step.on_barge_in):
            await get_hardware_bridge().reset_playback()
            if hasattr(xiaoai, "on_playback_reset"):
                xiaoai.on_playback_reset()
            codec.reset_decoder()
            if self.session_id != my_session:
                return

        # 2) 小爱同学打断：若连接仍在线则礼貌发 abort，随后让路原厂小爱、切回 1ch 省流量（不灭原厂 L=1）
        if initial_step == Step.on_interrupt:
            try:
                if xiaozhi.protocol.is_audio_channel_opened():
                    await _run_on_xiaozhi_loop(
                        xiaozhi, xiaozhi.protocol.send_abort_speaking(AbortReason.ABORT)
                    )
            except Exception as e:
                print(f"⚠️ on_interrupt 发送 abort 异常（继续让路回退 1ch）: {e}")
            finally:
                with self._state_lock:
                    if self.session_id != my_session:
                        return
                    self.current_step = Step.idle
                await _exit_to_1ch_idle(xiaoai, speaker, yield_to_xiaoai=True)
            return

        # 3) 活跃会话开始前确保云端 WS 已连接并拿到有效 session_id（修复“退下”1005 断连后立刻重唤醒失联）
        if initial_step in (Step.on_wakeup, Step.on_stop_listen, Step.on_barge_in):
            if hasattr(xiaozhi.protocol, "ensure_connected"):
                connected = await _run_on_xiaozhi_loop(
                    xiaozhi, xiaozhi.protocol.ensure_connected()
                )
                if self.session_id != my_session:
                    return
                if not connected:
                    print("❌ 无法连接小智云端，退回待机")
                    xiaozhi.set_device_state(DeviceState.IDLE)
                    with self._state_lock:
                        if self.session_id == my_session:
                            self.current_step = Step.idle
                    await _exit_to_1ch_idle(xiaoai, speaker)
                    return

        abort_reason = (
            AbortReason.WAKE_WORD_DETECTED
            if initial_step == Step.on_barge_in
            else AbortReason.ABORT
        )
        if xiaozhi.protocol.is_audio_channel_opened():
            try:
                await _run_on_xiaozhi_loop(
                    xiaozhi, xiaozhi.protocol.send_abort_speaking(abort_reason)
                )
            except Exception as e:
                print(f"⚠️ 发送 abort 异常，退回 1ch 待机: {e}")
                with self._state_lock:
                    if self.session_id != my_session:
                        return
                    self.current_step = Step.idle
                xiaozhi.set_device_state(DeviceState.IDLE)
                await _exit_to_1ch_idle(xiaoai, speaker)
                return
            if self.session_id != my_session:
                return
            if initial_step == Step.on_barge_in and BARGE_IN_ABORT_SETTLE_S > 0:
                await asyncio.sleep(BARGE_IN_ABORT_SETTLE_S)
                if self.session_id != my_session:
                    return

        # 3) 唤醒进入活跃会话时按需开启 4ch 回采（仅活跃对话期耗流量）
        if initial_step in (Step.on_wakeup, Step.on_stop_listen):
            await _enter_4ch_if_enabled()
            if self.session_id != my_session:
                return

        # 4) 确定是否已拿到插话预缓冲人声（barge_in 跳过等待说话，直接续传！）
        if initial_step == Step.on_barge_in and pre_speech_buffer:
            speech_buffer = pre_speech_buffer
            set_led_mode(speaker, "listening")
        else:
            # 4ch AEC 活跃时跳过句尾 700ms silence 黑洞，原地保留 <288ms 预积累帧并切至 wait_speech
            if initial_step == Step.on_tts_end and not aec_active:
                vad.resume("silence")
                step, _ = await self.wait_next_step(timeout=6.0)
                if step not in (Step.on_silence, "timeout") or self.session_id != my_session:
                    return

            # 等待用户开口说话（切换为独立 Step.on_wait_speech，防止迟到 sentence_start 误唤醒并泄漏 4ch）
            with self._state_lock:
                if self.session_id != my_session:
                    return
                self.current_step = Step.on_wait_speech
            set_led_mode(speaker, "listening")
            if initial_step == Step.on_tts_end and aec_active:
                if hasattr(vad, "transition_to_wait_speech"):
                    vad.transition_to_wait_speech()
                else:
                    vad.resume("wait_speech")
            else:
                vad.resume("speech")
            step, speech_buffer = await self.wait_next_step(
                timeout=APP_CONFIG["wakeup"]["timeout"]
            )
            if self.session_id != my_session:
                return
            if step == "timeout":
                with self._state_lock:
                    if self.session_id != my_session:
                        return
                    self.current_step = Step.idle
                xiaozhi.set_device_state(DeviceState.IDLE)
                print("👋 已退出唤醒（切回 1ch 待机）")
                await _exit_to_1ch_idle(xiaoai, speaker)
                return
            if step != Step.on_speech:
                return

        # 5) 携带预缓冲上行语音，开始聆听（若输入流已处于连续采音态，切勿清空缓冲）
        if self.session_id != my_session:
            return
        set_speech_frames(speech_buffer)
        if not codec.input_stream.is_active():
            codec.input_stream.start_stream()
        try:
            await _run_on_xiaozhi_loop(
                xiaozhi, xiaozhi.protocol.send_start_listening(ListeningMode.MANUAL)
            )
        except Exception as e:
            print(f"⚠️ 发送 start_listening 异常，退回 1ch 待机: {e}")
            with self._state_lock:
                if self.session_id != my_session:
                    return
                self.current_step = Step.idle
            xiaozhi.set_device_state(DeviceState.IDLE)
            await _exit_to_1ch_idle(xiaoai, speaker)
            return
        if self.session_id != my_session:
            return
        xiaozhi.set_device_state(DeviceState.LISTENING)

        # 等待说话结束（45s 兜底超时，防断流/环境持续噪音时永久滞留 4ch）
        vad.resume("silence")
        step, _ = await self.wait_next_step(timeout=45.0)
        if self.session_id != my_session:
            return
        if step == "timeout":
            try:
                await _run_on_xiaozhi_loop(xiaozhi, xiaozhi.protocol.send_stop_listening())
            except Exception as e:
                print(f"⚠️ 聆听超时发送 stop_listening 异常: {e}")
            finally:
                with self._state_lock:
                    if self.session_id != my_session:
                        return
                    self.current_step = Step.idle
                xiaozhi.set_device_state(DeviceState.IDLE)
                print("⏱️ 聆听超时，自动退出唤醒（切回 1ch 待机）")
                await _exit_to_1ch_idle(xiaoai, speaker)
            return
        if step != Step.on_silence:
            return

        # 停止说话（记录 tts_seq 防止云端抢先 tts:start 后被本协程覆盖回 IDLE 或误触发 15s 看门狗）
        tts_seq_before = self._tts_seq
        try:
            await _run_on_xiaozhi_loop(xiaozhi, xiaozhi.protocol.send_stop_listening())
        except Exception as e:
            print(f"⚠️ 发送 stop_listening 异常，退回 1ch 待机: {e}")
            with self._state_lock:
                if self.session_id != my_session:
                    return
                self.current_step = Step.idle
            xiaozhi.set_device_state(DeviceState.IDLE)
            await _exit_to_1ch_idle(xiaoai, speaker)
            return
        with self._state_lock:
            if (
                self.session_id != my_session
                or self._tts_seq != tts_seq_before
                or self.current_step == Step.on_tts_start
            ):
                return
            xiaozhi.set_device_state(DeviceState.IDLE)
            set_led_mode(speaker, "thinking")

        # 回复超时看门狗（支持 % web_search... 检索心跳续期，总上限 REPLY_TOTAL_TIMEOUT_S）
        reply_deadline = time.monotonic() + REPLY_TOTAL_TIMEOUT_S
        while True:
            if (
                self.session_id != my_session
                or self._tts_seq != tts_seq_before
                or self.current_step == Step.on_tts_start
            ):
                return
            remaining = reply_deadline - time.monotonic()
            if remaining <= 0:
                break
            step, _ = await self.wait_next_step(timeout=min(REPLY_STEP_TIMEOUT_S, remaining))
            if step == Step.on_search_progress:
                set_led_mode(speaker, "thinking")
                print("🔎 云端联网检索中，续期等待回复...")
                continue
            if step == Step.on_tts_start or self._tts_seq != tts_seq_before:
                return
            if step == "timeout":
                break
            return

        with self._state_lock:
            if self.session_id != my_session or self._tts_seq != tts_seq_before:
                return
            self.current_step = Step.idle
        xiaozhi.set_device_state(DeviceState.IDLE)
        print("⏱️ 等待回复超时，自动退出唤醒（切回 1ch 待机）")
        await _exit_to_1ch_idle(xiaoai, speaker)

    async def wakeup(self, text, source):
        if text == "停一下":
            get_kws().resume()
            if (
                self.current_step != Step.idle
                or get_xiaozhi().device_state == DeviceState.SPEAKING
            ):
                self.on_stop_listen()
            else:
                self.on_interrupt()
            return

        # 同句防抖：若刚才已由 VAD(barge_in) 触发打断并进入聆听，忽略迟到 ~600ms 抵达的 KWS 重复唤醒
        if (
            (time.monotonic() - self._last_barge_in_at) < 1.5
            and (
                get_xiaozhi().device_state == DeviceState.LISTENING
                or self.current_step == Step.on_barge_in
            )
        ):
            print("🛡️ 刚触发插话，忽略同句重复唤醒")
            get_kws().resume()
            return

        before_wakeup = APP_CONFIG["wakeup"]["before_wakeup"]
        if source not in ("kws", "xiaoai_takeover"):
            # 非露娜唤醒（如 source="xiaoai"）不做无谓 session_id 递增与 reset_playback RPC
            ok = await before_wakeup(get_speaker(), text, source)
            if ok:
                self.on_wakeup()
            return

        with self._state_lock:
            now = time.monotonic()
            if (
                self._last_wakeup_at > 0.0
                and (now - self._last_wakeup_at) < 1.5
                and self.current_step in (Step.on_wakeup, Step.on_wait_speech)
            ):
                print(f"🛡️ 1.5s 内已触发露娜唤醒，忽略重复唤醒 ({source}: {text})")
                get_kws().resume()
                return
            was_active = self.current_step != Step.idle
            self._last_wakeup_at = now
            self.session_id += 1
            my_wake_session = self.session_id
            self.update_step(Step.on_wakeup)
        get_kws().pause()
        try:
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()
            # 先置 IDLE 截断迟到云端 TTS 下行，再彻底停掉音箱本地残留播放并播 200ms 提示音
            get_xiaozhi().set_device_state(DeviceState.IDLE)
            await get_hardware_bridge().reset_playback()
            if self.session_id != my_wake_session:
                return
            with self._state_lock:
                if self.session_id != my_wake_session:
                    return
                self._last_wakeup_at = time.monotonic()
            xiaoai = get_xiaoai()
            if hasattr(xiaoai, "on_playback_reset"):
                xiaoai.on_playback_reset()
            if "should_continue" in inspect.signature(before_wakeup).parameters:
                wakeup = await before_wakeup(
                    get_speaker(),
                    text,
                    source,
                    should_continue=lambda: self.session_id == my_wake_session,
                )
            else:
                wakeup = await before_wakeup(get_speaker(), text, source)
        finally:
            get_kws().resume()
        if wakeup and self.session_id == my_wake_session:
            self.on_wakeup()
        elif self.session_id == my_wake_session:
            # before_wakeup 返回 False 时必须复位 Step.idle，防永久卡死在 on_wakeup
            with self._state_lock:
                if self.session_id == my_wake_session:
                    self._last_wakeup_at = 0.0
                    self.update_step(Step.idle)
            if was_active:
                await _exit_to_1ch_idle(get_xiaoai(), get_speaker())


EventManager = __EventManager()
