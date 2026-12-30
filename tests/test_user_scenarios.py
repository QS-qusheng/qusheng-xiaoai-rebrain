"""End-to-end real-user simulation tests for OpenXiaoAI + Xiaozhi Luna bridge.

Exercises the REAL Protocol, EventManager, XiaoZhi._handle_tts_message /
_on_incoming_audio, VAD lock mechanics, and SubbandAec with deterministic
fake cloud WebSocket and fake speaker RPCs (no network or hardware required).

Run:
    .venv\\Scripts\\python.exe tests\\test_user_scenarios.py
"""
import asyncio
import json
import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ["CLI"] = "1"

import config as app_config_mod
from xiaozhi.event import EventManager, Step
from xiaozhi.ref import (
    set_audio_codec,
    set_kws,
    set_speaker,
    set_speech_frames,
    set_vad,
    set_xiaoai,
    set_xiaozhi,
)
from xiaozhi.services.audio.aec_subband import SubbandAec
from xiaozhi.services.protocols.protocol import Protocol
from xiaozhi.services.protocols.typing import DeviceState


class FakeSpeakerServer:
    def __init__(self, rpc_delay_s: float = 0.02):
        self.rpc_delay_s = rpc_delay_s
        self.events = []
        self.rec_channels = 1
        self.reset_count = 0

    async def reset_playback(self):
        self.events.append(("reset_playback_start", time.monotonic()))
        await asyncio.sleep(self.rpc_delay_s)
        self.reset_count += 1
        self.events.append(("reset_playback_end", time.monotonic()))

    async def set_recording_mode(self, channels, bits_per_sample=16, shift_bits=16, mic_ch=0, ref_ch=3):
        await asyncio.sleep(0.005)
        self.rec_channels = channels
        self.events.append(("rec_mode", channels))
        return True

    def is_aec_active(self):
        return self.rec_channels == 4

    def clear_output_queue(self):
        self.events.append(("clear_output_queue", time.monotonic()))


class FakeInputStream:
    def __init__(self):
        self.active = False

    def start_stream(self):
        self.active = True

    def stop_stream(self):
        self.active = False

    def is_active(self):
        return self.active


class FakeAudioCodec:
    def __init__(self):
        self.input_stream = FakeInputStream()
        self.output_stream = FakeInputStream()
        self.played_frames = []
        self.decoder_resets = 0

    def write_audio(self, opus_data):
        self.played_frames.append(opus_data)

    def reset_decoder(self):
        self.decoder_resets += 1

    def stop_streams(self):
        self.input_stream.stop_stream()
        self.output_stream.stop_stream()


class FakeVAD:
    def __init__(self):
        self.mode = None
        self.history = []

    def pause(self):
        self.mode = None
        self.history.append(("pause", time.monotonic()))

    def resume(self, target):
        self.mode = target
        self.history.append(("resume", target))

    def transition_to_wait_speech(self):
        self.mode = "wait_speech"
        self.history.append(("transition", "wait_speech"))


class FakeKWS:
    def __init__(self):
        self.paused = False

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False


class FakeSpeaker:
    def __init__(self):
        self.chimes = 0
        self.led_events = []

    async def play(self, buffer=None, **kwargs):
        self.chimes += 1

    async def run_shell(self, cmd, timeout=2000):
        self.led_events.append(cmd)
        return types.SimpleNamespace(stdout="", stderr="", exit_code=0)


class FakeCloudProtocol(Protocol):
    """Uses REAL Protocol.send_abort_speaking / send_start_listening / send_stop_listening."""

    def __init__(self, initial_sid="sid-1"):
        super().__init__()
        self.session_id = initial_sid
        self.connected = True
        self.sent_messages = []
        self.reconnect_count = 0
        self.stop_listening_delay_s = 0.0
        self.on_stop_listening_hook = None
        self._sid_counter = 1

    def is_audio_channel_opened(self):
        return self.connected

    async def ensure_connected(self):
        if self.connected:
            return True
        await asyncio.sleep(0.01)
        self._sid_counter += 1
        self.session_id = f"sid-{self._sid_counter}"
        self.connected = True
        self.reconnect_count += 1
        return True

    async def send_text(self, message):
        if not self.connected:
            raise RuntimeError("received 1005 (no status received [internal])")
        payload = json.loads(message)
        # Strict protocol invariant matching 78/xiaozhi-esp32/docs/websocket.md
        if payload.get("type") == "wake_word_detected":
            raise AssertionError(f"INVALID WIRE PACKET: {payload}")
        self.sent_messages.append(payload)
        if payload.get("type") == "listen" and payload.get("state") == "stop":
            if self.on_stop_listening_hook:
                self.on_stop_listening_hook()
            if self.stop_listening_delay_s > 0:
                await asyncio.sleep(self.stop_listening_delay_s)

    def simulate_close_1005(self):
        self.connected = False


class Harness:
    """Runs XiaoZhi.loop and XiaoAI.async_loop on dedicated threads matching production."""

    def __init__(self, server_mock: FakeSpeakerServer, orig_wakeup_timeout=0.35):
        from xiaozhi.xiaozhi import XiaoZhi

        self.server_mock = server_mock
        self.loop = asyncio.new_event_loop()
        self.xiaoai_loop = asyncio.new_event_loop()
        self._threads = []
        self.state_transitions = []

        self._running = True
        t1 = threading.Thread(target=self._run_loop, args=(self.loop,), daemon=True)
        t2 = threading.Thread(target=self._run_loop, args=(self.xiaoai_loop,), daemon=True)
        t1.start()
        t2.start()
        self._threads.extend([t1, t2])
        time.sleep(0.02)

        # Build lightweight XiaoZhi instance bypassing singleton init side-effects
        xz = object.__new__(XiaoZhi)
        xz.config = types.SimpleNamespace(update_config_file=lambda *a, **kw: None)
        xz.device_state = DeviceState.IDLE
        xz.voice_detected = False
        xz.current_text = ""
        xz.current_emotion = "neutral"
        xz.audio_codec = FakeAudioCodec()
        xz.loop = self.loop
        xz.running = True
        xz.main_tasks = []
        xz.mutex = threading.Lock()
        xz.protocol = FakeCloudProtocol()
        xz.on_state_changed_callbacks = []
        xz.display = types.SimpleNamespace(
            update_status=lambda *a: None,
            update_emotion=lambda *a: None,
            update_text=lambda *a: None,
        )
        # Execute scheduled lambdas immediately for deterministic tests
        xz.schedule = lambda cb: cb()
        xz.set_device_state = self._wrap_set_state(xz, XiaoZhi.set_device_state)
        self.xiaozhi = xz
        self.codec = xz.audio_codec
        self.protocol = xz.protocol
        self.vad = FakeVAD()
        self.kws = FakeKWS()
        self.speaker = FakeSpeaker()
        self.playback_resets_on_xiaoai = 0
        self.aec_resets = 0

        harness = self

        class FakeXiaoAI:
            async_loop = harness.xiaoai_loop

            @classmethod
            def reset_aec(cls):
                harness.aec_resets += 1

            @classmethod
            def on_playback_reset(cls):
                harness.playback_resets_on_xiaoai += 1

        self.xiaoai = FakeXiaoAI

        # Reset EventManager, XiaoAI trailing timestamp, and LED controller cleanly
        from xiaozhi.xiaoai import XiaoAI

        app_config_mod.reset_led_state()
        EventManager.session_id = 0
        EventManager.current_step = Step.idle
        EventManager.next_step_future = None
        EventManager._session_task = None
        EventManager._tts_seq = 0
        EventManager._last_barge_in_at = 0.0
        EventManager._last_wakeup_at = 0.0
        XiaoAI._last_final_instruction_at = 0.0

        set_xiaozhi(self.xiaozhi)
        set_xiaoai(self.xiaoai)
        set_audio_codec(self.codec)
        set_vad(self.vad)
        set_kws(self.kws)
        set_speaker(self.speaker)
        set_speech_frames([])

        self._saved_timeout = app_config_mod.APP_CONFIG["wakeup"]["timeout"]
        app_config_mod.APP_CONFIG["wakeup"]["timeout"] = orig_wakeup_timeout
        self._saved_before = app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"]
        self._saved_after = app_config_mod.APP_CONFIG["wakeup"]["after_wakeup"]

        async def _before(spk, text, source):
            await spk.play(buffer=b"\x00\x00")
            spk.led_events.append("show")
            return True

        async def _after(spk):
            spk.led_events.append("shut")

        app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = _before
        app_config_mod.APP_CONFIG["wakeup"]["after_wakeup"] = _after

    def _wrap_set_state(self, xz, orig_fn):
        harness = self

        def _inner(state, preserve_input: bool = False, preserve_vad: bool = False):
            harness.state_transitions.append((state, time.monotonic()))
            harness.server_mock.events.append(("state", state))
            orig_fn(xz, state, preserve_input=preserve_input, preserve_vad=preserve_vad)

        return _inner

    @staticmethod
    def _run_loop(loop):
        asyncio.set_event_loop(loop)
        loop.run_forever()

    def run_on_xiaoai(self, coro, timeout=5.0):
        return asyncio.run_coroutine_threadsafe(coro, self.xiaoai_loop).result(timeout=timeout)

    def wait_until(self, pred, timeout=2.5, step=0.01):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(step)
        return False

    def close(self):
        app_config_mod.reset_led_state()
        app_config_mod.APP_CONFIG["wakeup"]["timeout"] = self._saved_timeout
        app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = self._saved_before
        app_config_mod.APP_CONFIG["wakeup"]["after_wakeup"] = self._saved_after
        if EventManager._session_task and not EventManager._session_task.done():
            self.xiaoai_loop.call_soon_threadsafe(EventManager._session_task.cancel)
        time.sleep(0.03)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.xiaoai_loop.call_soon_threadsafe(self.xiaoai_loop.stop)
        for t in self._threads:
            t.join(timeout=1.0)
        for loop in (self.loop, self.xiaoai_loop):
            if not loop.is_closed():
                loop.close()


def _patch_server(server_mock: FakeSpeakerServer):
    import open_xiaoai_server

    return mock.patch.multiple(
        open_xiaoai_server,
        reset_playback=server_mock.reset_playback,
        set_recording_mode=server_mock.set_recording_mode,
        is_aec_active=server_mock.is_aec_active,
        clear_output_queue=server_mock.clear_output_queue,
    )


class TestUserScenarios(unittest.TestCase):
    def test_1_normal_turn_and_idle_timeout_returns_1ch(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv):
            h = Harness(srv, orig_wakeup_timeout=0.25)
            try:
                h.run_on_xiaoai(EventManager.wakeup("你好露娜", "kws"))
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 4))
                self.assertTrue(h.wait_until(lambda: h.vad.mode == "speech"))
                # User doesn't speak -> timeout exits back to 1ch + LED shut
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1, timeout=1.5))
                self.assertEqual(EventManager.current_step, Step.idle)
                self.assertIn("shut", h.speaker.led_events)
            finally:
                h.close()

    def test_2_barge_in_during_long_tts_sends_valid_abort_and_plays_new_reply(self):
        srv = FakeSpeakerServer(rpc_delay_s=0.04)
        with _patch_server(srv), mock.patch("xiaozhi.event.BARGE_IN_ABORT_SETTLE_S", 0.02):
            h = Harness(srv)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                h.xiaozhi.set_device_state(DeviceState.SPEAKING)
                srv.events.clear()

                # User barges in mid-sentence with 288ms pre-roll
                preroll = b"\x10\x00" * 4608
                EventManager.on_barge_in(preroll)
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))

                # Must set IDLE BEFORE reset_playback() starts!
                idle_idx = next(i for i, e in enumerate(srv.events) if e == ("state", DeviceState.IDLE))
                reset_idx = next(i for i, e in enumerate(srv.events) if e[0] == "reset_playback_start")
                self.assertLess(idle_idx, reset_idx, "Must enter IDLE before reset_playback()")
                self.assertGreaterEqual(h.playback_resets_on_xiaoai, 1)

                # Verify wire abort packet matches 78/xiaozhi-esp32 spec
                aborts = [m for m in h.protocol.sent_messages if m.get("type") == "abort"]
                self.assertEqual(len(aborts), 1, f"Expected 1 abort packet, got {h.protocol.sent_messages}")
                self.assertEqual(aborts[0]["session_id"], "sid-1")
                self.assertEqual(aborts[0]["reason"], "wake_word_detected")

                # User finishes speaking -> cloud replies with tts:start + Opus frames
                EventManager.on_silence()
                self.assertTrue(h.wait_until(lambda: any(
                    m.get("type") == "listen" and m.get("state") == "stop" for m in h.protocol.sent_messages
                )))
                h.xiaozhi._handle_tts_message({"type": "tts", "state": "start", "session_id": "sid-1"})
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.SPEAKING))
                h.xiaozhi._on_incoming_audio(b"NEW_REPLY_OPUS")
                self.assertEqual(h.codec.played_frames, [b"NEW_REPLY_OPUS"])
            finally:
                h.close()

    def test_3_web_search_extends_watchdog_and_recovers_audio_without_tts_start(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv), \
             mock.patch("xiaozhi.event.REPLY_STEP_TIMEOUT_S", 0.30), \
             mock.patch("xiaozhi.event.REPLY_TOTAL_TIMEOUT_S", 1.50):
            h = Harness(srv)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                EventManager.on_barge_in(b"\x01\x00" * 512)
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))
                EventManager.on_silence()
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.IDLE))

                # Send % web_search... heartbeats across 0.6s (> 0.30s step timeout!)
                for _ in range(4):
                    time.sleep(0.15)
                    h.xiaozhi._handle_tts_message({
                        "type": "tts", "state": "sentence_start",
                        "text": "% web_search...", "session_id": "sid-1",
                    })
                # Must NOT have been kicked back to 1ch idle
                self.assertEqual(srv.rec_channels, 4)
                self.assertEqual(EventManager.current_step, Step.on_search_progress)

                # Now cloud sends real spoken sentence + Opus WITHOUT repeating tts:start
                h.xiaozhi._handle_tts_message({
                    "type": "tts", "state": "sentence_start",
                    "text": "2024年推荐《沙丘2》！", "session_id": "sid-1",
                })
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.SPEAKING))
                h.xiaozhi._on_incoming_audio(b"SEARCH_RESULT_OPUS")
                self.assertEqual(h.codec.played_frames, [b"SEARCH_RESULT_OPUS"])
            finally:
                h.close()

    def test_4_barge_in_during_web_search_blocks_stale_packets(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv), mock.patch("xiaozhi.event.BARGE_IN_ABORT_SETTLE_S", 0.01):
            h = Harness(srv)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_search_progress
                EventManager.on_barge_in(b"\x02\x00" * 512)
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))

                # Stale % web_search... and stale old sentence arrive while user is speaking
                h.xiaozhi._handle_tts_message({
                    "type": "tts", "state": "sentence_start",
                    "text": "% web_search...", "session_id": "sid-1",
                })
                h.xiaozhi._handle_tts_message({
                    "type": "tts", "state": "sentence_start",
                    "text": "旧的电影列表...", "session_id": "sid-1",
                })
                time.sleep(0.05)
                self.assertEqual(h.xiaozhi.device_state, DeviceState.LISTENING)
                h.xiaozhi._on_incoming_audio(b"STALE_OPUS")
                self.assertEqual(h.codec.played_frames, [])
            finally:
                h.close()

    def test_5_farewell_ws_1005_close_and_immediate_rewake(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv):
            h = Harness(srv, orig_wakeup_timeout=0.5)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                # Simulate cloud closing WS (1005) right after "有事再喊我！"
                h.protocol.simulate_close_1005()
                EventManager.on_disconnected()
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1))
                self.assertEqual(EventManager.current_step, Step.idle)

                # Immediate re-wake 50ms later must auto-reconnect, get new sid-2, and enter 4ch
                time.sleep(0.05)
                h.run_on_xiaoai(EventManager.wakeup("露娜", "kws"))
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 4))
                self.assertTrue(h.protocol.connected)
                self.assertEqual(h.protocol.session_id, "sid-2")
                self.assertEqual(h.protocol.reconnect_count, 1)
                self.assertTrue(h.wait_until(lambda: any(
                    m.get("type") == "abort" and m.get("session_id") == "sid-2"
                    for m in h.protocol.sent_messages
                )))
            finally:
                h.close()

    def test_6_kws_dedupe_after_barge_in_and_stop_vs_xiaoai_scenes(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv), mock.patch("xiaozhi.event.BARGE_IN_ABORT_SETTLE_S", 0.01):
            h = Harness(srv)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                EventManager.on_barge_in(b"\x03\x00" * 512)
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))
                chimes_before = h.speaker.chimes

                # Late KWS "你好露娜" 100ms later must be ignored (no chime, stays LISTENING)
                h.run_on_xiaoai(EventManager.wakeup("你好露娜", "kws"))
                self.assertEqual(h.speaker.chimes, chimes_before)
                self.assertEqual(h.xiaozhi.device_state, DeviceState.LISTENING)

                # "停一下" stops playback WITHOUT exiting 4ch idle
                h.run_on_xiaoai(EventManager.wakeup("停一下", "kws"))
                self.assertTrue(h.wait_until(lambda: EventManager.current_step == Step.on_stop_listen))
                self.assertTrue(h.wait_until(lambda: h.vad.mode == "speech"))
                self.assertEqual(srv.rec_channels, 4)

                # "小爱同学" yields to idle and switches back to 1ch
                EventManager.on_interrupt()
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1))
                self.assertEqual(EventManager.current_step, Step.idle)
            finally:
                h.close()

    def test_7_fast_cloud_tts_start_race_during_stop_listening(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv), mock.patch("xiaozhi.event.REPLY_STEP_TIMEOUT_S", 0.25):
            h = Harness(srv)
            try:
                srv.rec_channels = 4
                h.protocol.stop_listening_delay_s = 0.08

                def _early_tts():
                    h.xiaozhi._handle_tts_message({"type": "tts", "state": "start", "session_id": "sid-1"})

                h.protocol.on_stop_listening_hook = _early_tts
                EventManager.on_barge_in(b"\x04\x00" * 512)
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))
                EventManager.on_silence()
                # Wait past the accelerated 0.25s watchdog timeout
                time.sleep(0.45)
                self.assertEqual(h.xiaozhi.device_state, DeviceState.SPEAKING)
                self.assertEqual(srv.rec_channels, 4)
            finally:
                h.close()

    def test_8_subband_aec_phase_shift_after_reset_unfreezes_and_reconverges(self):
        rng = np.random.default_rng(123)
        sr = 16000
        aec = SubbandAec(
            n_fft=256, hop=128, taps=8, tau_s=1.0, solve_every=4,
            sample_rate=sr, max_dt_frames=150, max_low_red_frames=50,
        )
        # Converge at lag=24
        ref1 = rng.normal(0.0, 1200.0, size=sr).astype(np.int16)
        mic1 = np.zeros(sr, dtype=np.int16)
        mic1[24:] = np.clip(0.6 * ref1[:-24], -32768, 32767).astype(np.int16)
        for i in range(0, sr, 1440):
            _, m1 = aec.process(mic1[i : i + 1440], ref1[i : i + 1440])
        self.assertGreaterEqual(m1["reduction_db"], 12.0)
        self.assertTrue(m1["aec_converged"])

        # (a) Warm continuity: after on_playback_reset() with SAME lag=24, filter stays converged
        #     and hits >= 12 dB within 0.25s without cold re-learning.
        aec.on_playback_reset()
        self.assertEqual(aec.dt_streak, 0)
        self.assertEqual(aec.low_red_streak, 0)
        self.assertEqual(aec.reduction_db, -1.0)
        self.assertTrue(aec.aec_converged)
        self.assertGreaterEqual(aec.best_reduction_db, 12.0)

        n_warm = int(sr * 0.25)
        ref_w = rng.normal(0.0, 1200.0, size=n_warm).astype(np.int16)
        mic_w = np.zeros(n_warm, dtype=np.int16)
        mic_w[24:] = np.clip(0.6 * ref_w[:-24], -32768, 32767).astype(np.int16)
        for i in range(0, n_warm, 1440):
            _, mw = aec.process(mic_w[i : i + 1440], ref_w[i : i + 1440])
        self.assertTrue(mw["aec_converged"])
        self.assertGreaterEqual(mw["reduction_db"], 12.0, f"Warm AEC lost lag=24 lock: {mw}")

        # (b) Genuine phase shift lag=24 -> lag=32 after reset still unfreezes & re-converges
        aec.on_playback_reset()
        n2 = int(sr * 3.0)
        ref2 = rng.normal(0.0, 1200.0, size=n2).astype(np.int16)
        mic2 = np.zeros(n2, dtype=np.int16)
        mic2[32:] = np.clip(0.6 * ref2[:-32], -32768, 32767).astype(np.int16)
        for i in range(0, n2, 1440):
            _, m2 = aec.process(mic2[i : i + 1440], ref2[i : i + 1440])
        self.assertGreaterEqual(
            m2["reduction_db"], 10.0,
            f"AEC stayed frozen after phase shift! metrics={m2}",
        )

        # (c) Persistent uncorrelated loud error (>1.6s) triggers auto-deconvergence
        bad_ref = rng.normal(0.0, 1200.0, size=int(sr * 2.2)).astype(np.int16)
        bad_mic = rng.normal(0.0, 2000.0, size=int(sr * 2.2)).astype(np.int16)
        for i in range(0, bad_ref.size, 1440):
            _, m3 = aec.process(bad_mic[i : i + 1440], bad_ref[i : i + 1440])
        self.assertFalse(m3["aec_converged"], f"Expected auto-deconvergence, got {m3}")

    def test_9_real_websocket_protocol_hello_sid_old_ws_and_lock(self):
        from xiaozhi.services.protocols.websocket_protocol import WebsocketProtocol
        from xiaozhi.xiaoai import XiaoAI

        class FakeWS:
            def __init__(self, sid, close_event):
                self.sid = sid
                self.sent = []
                self._queue = asyncio.Queue()
                self._close_event = close_event
                self.closed = False

            async def send(self, text):
                payload = json.loads(text)
                self.sent.append(payload)
                if payload.get("type") == "hello":
                    await self._queue.put(json.dumps({
                        "type": "hello",
                        "transport": "websocket",
                        "session_id": self.sid,
                    }))

            async def close(self):
                self.closed = True
                await self._queue.put(None)
                self._close_event.set()

            def __aiter__(self):
                return self

            async def __anext__(self):
                msg = await self._queue.get()
                if msg is None:
                    raise StopAsyncIteration
                return msg

        async def _run():
            ws_list = []
            connect_calls = 0

            async def fake_connect(uri, additional_headers=None):
                nonlocal connect_calls
                connect_calls += 1
                await asyncio.sleep(0.02)
                ws = FakeWS(f"real-sid-{connect_calls}", asyncio.Event())
                ws_list.append(ws)
                return ws

            with mock.patch("xiaozhi.services.protocols.websocket_protocol.websockets.connect", side_effect=fake_connect):
                proto = WebsocketProtocol()
                # Avoid infinite background heartbeat task during unit test
                proto._is_heartbeat_running = True
                closed_events = []

                async def _on_closed():
                    closed_events.append(proto.session_id)

                proto.on_audio_channel_closed = _on_closed

                # Concurrent ensure_connected() calls must serialize to 1 connection
                results = await asyncio.gather(proto.ensure_connected(), proto.ensure_connected())
                self.assertEqual(results, [True, True])
                self.assertEqual(connect_calls, 1)
                self.assertEqual(proto.session_id, "real-sid-1")
                self.assertEqual(ws_list[0].sent[0].get("features"), {"aec": True})

                # Reconnect replaces ws1 with ws2; ws1 late exit must NOT clobber ws2!
                ws1 = ws_list[0]
                ok = await proto.connect()
                self.assertTrue(ok)
                self.assertEqual(connect_calls, 2)
                self.assertEqual(proto.session_id, "real-sid-2")
                self.assertTrue(proto.is_audio_channel_opened())
                await asyncio.sleep(0.05)
                self.assertTrue(proto.is_audio_channel_opened(), "Old ws finally clobbered new ws!")
                self.assertIs(proto.websocket, ws_list[1])
                self.assertEqual(closed_events, [], f"Old ws erroneously fired closed callback: {closed_events}")
                self.assertTrue(ws1.closed)

                # Closing active ws2 cleanly clears state and fires callback once
                await proto.close_audio_channel()
                self.assertFalse(proto.is_audio_channel_opened())
                self.assertEqual(len(closed_events), 1)

        asyncio.run(_run())

        # Also exercise real XiaoAI.on_aec_frame + warm on_playback_reset vs full reset_aec
        XiaoAI._aec = SubbandAec(n_fft=256, hop=128, taps=8, tau_s=1.0, solve_every=4, sample_rate=16000)
        XiaoAI._uplink_gain = 4.0
        rng = np.random.default_rng(9)
        ref = rng.normal(0.0, 500.0, size=1440).astype(np.int16)
        mic = (0.5 * ref).astype(np.int16)
        out_bytes = XiaoAI.on_aec_frame(mic, ref)
        self.assertEqual(len(out_bytes), 1440 * 2)
        self.assertIsNotNone(XiaoAI.get_aec_metrics())
        XiaoAI.on_playback_reset()
        warm_metrics = XiaoAI.get_aec_metrics()
        self.assertIsNotNone(warm_metrics)
        self.assertFalse(warm_metrics["ref_active"])
        self.assertFalse(warm_metrics["ref_clipped"])
        XiaoAI.reset_aec()
        self.assertIsNone(XiaoAI.get_aec_metrics())

    def test_10_web_search_total_timeout_and_wakeup_wait_speech_stale_guards(self):
        # (a) Persistent % web_search... past REPLY_TOTAL_TIMEOUT_S forces return to 1ch
        srv = FakeSpeakerServer()
        with _patch_server(srv), \
             mock.patch("xiaozhi.event.REPLY_STEP_TIMEOUT_S", 0.20), \
             mock.patch("xiaozhi.event.REPLY_TOTAL_TIMEOUT_S", 0.45):
            h = Harness(srv)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                EventManager.on_barge_in(b"\x01\x00" * 512)
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))
                EventManager.on_silence()
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.IDLE))
                for _ in range(5):
                    time.sleep(0.11)
                    h.xiaozhi._handle_tts_message({
                        "type": "tts", "state": "sentence_start",
                        "text": "% web_search...", "session_id": "sid-1",
                    })
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1, timeout=1.5))
                self.assertEqual(EventManager.current_step, Step.idle)
            finally:
                h.close()

        # (b) Stale sentence_start / tts:start during wakeup() and on_wait_speech MUST NOT leak 4ch
        srv2 = FakeSpeakerServer(rpc_delay_s=0.06)
        with _patch_server(srv2):
            h2 = Harness(srv2, orig_wakeup_timeout=0.35)
            try:
                srv2.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                h2.xiaozhi.set_device_state(DeviceState.SPEAKING)
                # Fire wakeup asynchronously and inject stale sentence_start + tts:start during reset_playback window
                fut = asyncio.run_coroutine_threadsafe(EventManager.wakeup("露娜", "kws"), h2.xiaoai_loop)
                time.sleep(0.02)
                h2.xiaozhi._handle_tts_message({"type": "tts", "state": "start", "session_id": "sid-1"})
                h2.xiaozhi._handle_tts_message({"type": "tts", "state": "sentence_start", "text": "旧回答", "session_id": "sid-1"})
                fut.result(timeout=2.0)
                self.assertTrue(h2.wait_until(lambda: EventManager.current_step == Step.on_wait_speech))
                # Late % web_search..., stale sentence_start AND late tts:start during on_wait_speech must NOT hijack session or leak 4ch
                h2.xiaozhi._handle_tts_message({"type": "tts", "state": "start", "session_id": "sid-1"})
                h2.xiaozhi._handle_tts_message({"type": "tts", "state": "sentence_start", "text": "% web_search...", "session_id": "sid-1"})
                h2.xiaozhi._handle_tts_message({"type": "tts", "state": "sentence_start", "text": "旧句残留", "session_id": "sid-1"})
                self.assertEqual(EventManager.current_step, Step.on_wait_speech)
                self.assertNotEqual(h2.xiaozhi.device_state, DeviceState.SPEAKING)
                # When user stays silent, timeout cleanly returns to 1ch
                self.assertTrue(h2.wait_until(lambda: srv2.rec_channels == 1, timeout=1.5))

                # Also verify wakeup() with non-kws source (before_wakeup returns False) restores Step.idle!
                orig_before = app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"]

                async def _only_kws(spk, text, source):
                    return source == "kws"

                app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = _only_kws
                try:
                    h2.run_on_xiaoai(EventManager.wakeup("小爱查天气", "xiaoai"))
                    self.assertEqual(EventManager.current_step, Step.idle)
                finally:
                    app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = orig_before
            finally:
                h2.close()

    def test_11_short_double_talk_preserves_aec_convergence(self):
        rng = np.random.default_rng(77)
        sr = 16000
        aec = SubbandAec(
            n_fft=256, hop=128, taps=8, tau_s=1.0, solve_every=4,
            sample_rate=sr, max_dt_frames=150, max_low_red_frames=50,
        )
        ref = rng.normal(0.0, 1200.0, size=sr).astype(np.int16)
        mic = np.zeros(sr, dtype=np.int16)
        mic[24:] = np.clip(0.6 * ref[:-24], -32768, 32767).astype(np.int16)
        for i in range(0, sr, 1440):
            _, m1 = aec.process(mic[i : i + 1440], ref[i : i + 1440])
        self.assertTrue(m1["aec_converged"])
        self.assertGreaterEqual(m1["reduction_db"], 12.0)

        # 0.4s double-talk burst (50 hops << max_dt_frames=150) must NOT wipe convergence
        n_dt = int(sr * 0.4)
        ref_dt = rng.normal(0.0, 1200.0, size=n_dt).astype(np.int16)
        t = np.arange(n_dt, dtype=np.float64) / sr
        near = 2500.0 * np.sin(2.0 * np.pi * 500.0 * t)
        mic_dt = np.clip(
            0.6 * np.concatenate([ref[-24:], ref_dt[:-24]]).astype(np.float64) + near,
            -32768, 32767,
        ).astype(np.int16)
        for i in range(0, n_dt, 1440):
            _, m2 = aec.process(mic_dt[i : i + 1440], ref_dt[i : i + 1440])
        self.assertTrue(m2["aec_converged"], f"Short double-talk wrongly wiped convergence: {m2}")
        self.assertGreaterEqual(m2["best_reduction_db"], 12.0)

    def test_12_end_of_sentence_wait_speech_no_silence_blackhole(self):
        # (a) With 4ch AEC active, Step.on_tts_end skips pause/silence and calls transition_to_wait_speech()
        srv = FakeSpeakerServer()
        with _patch_server(srv):
            h = Harness(srv, orig_wakeup_timeout=0.5)
            try:
                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                h.vad.mode = "barge_in"
                h.vad.history.clear()
                EventManager.on_tts_end("sid-1")
                self.assertTrue(h.wait_until(lambda: EventManager.current_step == Step.on_wait_speech))
                self.assertTrue(h.wait_until(lambda: h.vad.mode == "wait_speech"))
                ops = [(x[0], x[1]) for x in h.vad.history if x[0] in ("pause", "resume", "transition")]
                self.assertEqual(ops, [("transition", "wait_speech")], f"Unexpected VAD sequence: {h.vad.history}")
            finally:
                h.close()

        # (b) Real VAD wait_speech behavior: in-place transition preserves <288ms speech frames,
        #     zero warmup delay, tail residual suppression, ref_active barge_in trigger, and seamless carryover.
        import xiaozhi.services.audio.vad as vad_mod

        v = vad_mod.VAD
        v.stream = None
        loud = (np.ones(512, dtype=np.int16) * 600).tobytes()
        quiet = (np.ones(512, dtype=np.int16) * 30).tobytes()

        fake_metrics = {
            "ref_active": True,
            "ref_clipped": False,
            "aec_converged": True,
            "best_reduction_db": 14.0,
        }
        fake_xiaoai = types.SimpleNamespace(get_aec_metrics=lambda: fake_metrics)
        with mock.patch("xiaozhi.services.audio.vad.get_xiaoai", return_value=fake_xiaoai):
            # 0) User starts speaking 160ms (5 frames < 288ms) BEFORE tts:stop arrives;
            #    transition_to_wait_speech() preserves frames & speech_count so only 4 more frames trigger!
            v.resume("barge_in")
            with v._lock:
                for _ in range(5):
                    self.assertIsNone(v._handle_speech_frame(loud, "barge_in"))
            v.transition_to_wait_speech()
            self.assertEqual(v.target, "wait_speech")
            self.assertEqual(len(v.speech_frames), 5 * len(loud))
            with v._lock:
                for _ in range(3):
                    self.assertIsNone(v._handle_speech_frame(loud, "wait_speech", in_ref_tail=True))
                action0 = v._handle_speech_frame(loud, "wait_speech", in_ref_tail=True)
            self.assertIsNotNone(action0)
            self.assertEqual(action0[0], "barge_in")
            self.assertEqual(len(action0[1]), 9 * len(loud))

            # 1) ref_active=True immediately after resume("wait_speech") passes with apply_warmup=False
            v.resume("wait_speech")
            self.assertFalse(v._is_barge_in_speech(quiet, 0.40, apply_warmup=False))
            self.assertFalse(v._is_barge_in_speech(loud, 0.40, apply_warmup=False))
            self.assertTrue(v._is_barge_in_speech(loud, 0.70, apply_warmup=False))
            action = None
            with v._lock:
                for _ in range(8):
                    action = v._handle_speech_frame(loud, "wait_speech", in_ref_tail=True)
                    self.assertIsNone(action)
                action = v._handle_speech_frame(loud, "wait_speech", in_ref_tail=True)
            self.assertIsNotNone(action)
            self.assertEqual(action[0], "barge_in")
            self.assertEqual(len(action[1]), 9 * len(loud))

            # 2) Speech starts during ref_active tail (4 frames = 128ms) and continues past tail exit
            #    -> seamlessly carries over speech_count & speech_frames and triggers "speech" at frame 8 (256ms)!
            v.resume("wait_speech")
            with v._lock:
                for _ in range(4):
                    self.assertIsNone(v._handle_speech_frame(loud, "wait_speech", in_ref_tail=True))
                for _ in range(3):
                    self.assertIsNone(v._handle_speech_frame(loud, "wait_speech", in_ref_tail=False))
                action2 = v._handle_speech_frame(loud, "wait_speech", in_ref_tail=False)
            self.assertIsNotNone(action2)
            self.assertEqual(action2[0], "speech")
            self.assertEqual(len(action2[1]), 8 * len(loud))

            # 3) _is_in_ref_tail enforces tail_margin_ms after ref_active turns False
            v.resume("wait_speech")
            fake_metrics["ref_active"] = False
            self.assertTrue(v._is_in_ref_tail(v._resumed_at + 0.05))
            self.assertFalse(v._is_in_ref_tail(v._resumed_at + v.wait_speech_tail_margin_s + 0.05))

    def test_13_barge_in_lossless_continuous_capture_across_reset_and_listening(self):
        try:
            from xiaozhi.services.audio.codec import AudioCodec
        except Exception:
            with mock.patch.dict(sys.modules, {"opuslib_next": types.SimpleNamespace()}):
                from xiaozhi.services.audio.codec import AudioCodec
        from xiaozhi.services.audio.stream import GlobalStream, MyStream
        from xiaozhi.services.protocols.typing import AudioConfig

        srv = FakeSpeakerServer(rpc_delay_s=0.06)
        with _patch_server(srv), mock.patch("xiaozhi.event.BARGE_IN_ABORT_SETTLE_S", 0.03):
            h = Harness(srv)
            try:
                # Replace FakeAudioCodec with REAL MyStream + REAL AudioCodec.read_audio()
                real_in = MyStream(16000, 1, AudioConfig.FORMAT, input=True, start=False)
                real_out = MyStream(24000, 1, AudioConfig.FORMAT, output=True, start=False)
                codec = object.__new__(AudioCodec)
                codec.input_stream = real_in
                codec.output_stream = real_out
                codec.temp_frames = b""
                codec.opus_decoder = None
                codec.reset_decoder = lambda: None
                # Fake encoder returns raw PCM frame verbatim so we can verify exact byte continuity
                codec.encode_audio = lambda buf, frame_size=AudioConfig.FRAME_SIZE: (
                    [buf[i : i + frame_size * 2] for i in range(0, len(buf) // (frame_size * 2) * (frame_size * 2), frame_size * 2)],
                    buf[len(buf) // (frame_size * 2) * (frame_size * 2) :],
                )
                h.xiaozhi.audio_codec = codec
                h.codec = codec
                set_audio_codec(codec)

                srv.rec_channels = 4
                EventManager.current_step = Step.on_tts_start
                h.xiaozhi.set_device_state(DeviceState.SPEAKING)

                preroll = b"\x01\x00" * 960
                mid_reset = b"\x02\x00" * 960
                post_listen = b"\x03\x00" * 960

                EventManager.on_barge_in(preroll)
                # Inject frames DURING reset_playback() / BARGE_IN_ABORT_SETTLE_S!
                time.sleep(0.01)
                self.assertTrue(real_in.is_active(), "input_stream must capture continuously during reset_playback!")
                GlobalStream.input(mid_reset)

                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))
                # Inject post-LISTENING frames and flush through real AudioCodec.read_audio()
                GlobalStream.input(post_listen)
                encoded = codec.read_audio()
                self.assertIsNotNone(encoded)
                self.assertEqual(b"".join(encoded), preroll + mid_reset + post_listen)

                # Also verify read_audio() flushes pre-buffered speech_frames immediately even with zero new input
                set_speech_frames(b"\x04\x00" * 960)
                flushed = codec.read_audio()
                self.assertEqual(b"".join(flushed), b"\x04\x00" * 960)

                real_in.close()
                real_out.close()
            finally:
                h.close()

    def test_14_xiaoai_newfile_string_and_always_yield_during_listening(self):
        from xiaozhi.xiaoai import XiaoAI

        srv = FakeSpeakerServer()
        with _patch_server(srv):
            h = Harness(srv, orig_wakeup_timeout=2.0)
            try:
                # (a) FileMonitorEvent::NewFile serializes as bare string "NewFile" -> zero crash
                h.run_on_xiaoai(XiaoAI.on_event(json.dumps({"event": "instruction", "data": "NewFile"})))
                h.run_on_xiaoai(XiaoAI.on_event("not-json"))
                h.run_on_xiaoai(XiaoAI.on_event(json.dumps({"event": "instruction", "data": {"NewLine": "bad"}})))

                wake_event = json.dumps({
                    "event": "instruction",
                    "data": {
                        "NewLine": json.dumps({
                            "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                            "payload": {"is_vad_begin": False, "results": []},
                        })
                    },
                })

                # (b) When ALREADY idle, do NOT fire spurious on_interrupt() (keep native XiaoAI LED intact)
                EventManager.current_step = Step.idle
                h.xiaozhi.device_state = DeviceState.IDLE
                sid_before = EventManager.session_id
                h.run_on_xiaoai(XiaoAI.on_event(wake_event))
                self.assertEqual(EventManager.session_id, sid_before)

                # (c) During Step.on_wait_speech -> IMMEDIATELY yields to native XiaoAI & returns 1ch idle
                srv.rec_channels = 4
                EventManager.current_step = Step.on_wait_speech
                h.run_on_xiaoai(XiaoAI.on_event(wake_event))
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1))
                self.assertEqual(EventManager.current_step, Step.idle)

                # (d) During DeviceState.LISTENING -> IMMEDIATELY yields to native XiaoAI & returns 1ch idle
                srv.rec_channels = 4
                EventManager.current_step = Step.on_speech
                h.xiaozhi.device_state = DeviceState.LISTENING
                h.run_on_xiaoai(XiaoAI.on_event(wake_event))
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1))
                self.assertEqual(EventManager.current_step, Step.idle)
            finally:
                h.close()

    def test_15_led_controller_multistate_dedupe_and_serialization(self):
        # Static validation of precomputed AW21036 purple-pink RAM-only script
        script = app_config_mod.LUNA_LED_SCRIPT
        self.assertIn(app_config_mod.LUNA_LED_SCRIPT_VERSION, script)
        self.assertIn("/sys/devices/i2c-2/2-0034/buffer", script)
        self.assertIn("</dev/null >/dev/null 2>&1 &", script)
        self.assertIn("grep -q \"luna_led\"", script)
        self.assertNotIn("usleep", script)
        self.assertNotIn("LUNA_EOF", script)
        # Every color frame line must contain exactly 12 0x hex values and be purple-pink (green < red & blue)
        import re
        frame_lines = re.findall(r'echo "(0x[0-9a-f]+(?: 0x[0-9a-f]+)*)" > "\$BUF"', script)
        self.assertGreaterEqual(len(frame_lines), 40)
        for line in frame_lines:
            vals = line.split()
            self.assertEqual(len(vals), 12)
            for v in vals:
                num = int(v, 16)
                if num == 0:
                    continue
                r = num & 0xFF
                g = (num >> 8) & 0xFF
                b = (num >> 16) & 0xFF
                self.assertLess(g, max(r, b), f"Unexpected non-purple-pink pixel {v} (r={r}, g={g}, b={b})")
        # Ensure script yield branch stops animation and restores ledd sleepmode=0 without shutting L=1
        yield_block = script.split("    yield)")[1].split("    *)")[0]
        self.assertIn("stop_anim", yield_block)
        self.assertIn('sleepmode \'{"sleep":0}\'', yield_block)
        self.assertNotIn('"$BUF"', yield_block)
        self.assertNotIn("led shut", yield_block)
        # Ensure LUNA_LED_V2 isolates ledd (sleepmode=1), yields to hardware volume bars (L=14/15), and restores sleepmode=0 on off/TTL
        self.assertIn('sleepmode \'{"sleep":1}\'', script)
        self.assertIn('*"current id 14"*|*"current id 15"*', script)
        self.assertGreaterEqual(script.count('sleepmode \'{"sleep":0}\''), 5)

        calls = []
        in_flight = 0
        max_concurrent = 0
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        class SlowSpeaker:
            def __init__(self):
                self.next_rc = 0
                self.block_cancel = False

            async def run_shell(self, cmd, timeout=2000):
                nonlocal in_flight, max_concurrent
                in_flight += 1
                max_concurrent = max(max_concurrent, in_flight)
                calls.append(cmd)
                try:
                    if self.block_cancel:
                        await asyncio.sleep(5.0)
                    elif len(calls) == 1:
                        first_started.set()
                        await release_first.wait()
                    else:
                        await asyncio.sleep(0.01)
                    rc = self.next_rc
                    self.next_rc = 0
                    return types.SimpleNamespace(stdout="", stderr="", exit_code=rc)
                finally:
                    in_flight -= 1

        async def _wait_idle(ctrl):
            for _ in range(50):
                if not ctrl._worker_running:
                    break
                await asyncio.sleep(0.01)

        async def _run():
            ctrl = app_config_mod.LedController()
            spk = SlowSpeaker()

            # First call atomically installs /tmp/luna_led.sh and runs listening; duplicate call dedupes
            ctrl.set_mode(spk, "listening")
            ctrl.set_mode(spk, "listening")
            await first_started.wait()
            self.assertIn('TMP=/tmp/luna_led.sh.tmp.$$', calls[0])
            self.assertIn('mv -f "$TMP" /tmp/luna_led.sh', calls[0])
            self.assertIn('rm -f "$TMP"', calls[0])
            self.assertIn("/tmp/luna_led.sh listening", calls[0])
            self.assertNotIn("cut -d", script)

            # Rapid burst while listening RPC is in-flight: thinking -> speaking
            # Single-flight latest-wins skips intermediate thinking and emits speaking once!
            ctrl.set_mode(spk, "thinking")
            ctrl.set_mode(spk, "speaking")
            release_first.set()
            await _wait_idle(ctrl)

            self.assertEqual(max_concurrent, 1, "LED RPCs must be strictly serialized (single-flight)")
            self.assertEqual(len(calls), 2)
            self.assertIn("if [ -x /tmp/luna_led.sh ]", calls[1])
            self.assertIn("then /tmp/luna_led.sh speaking; else exit 42; fi", calls[1])

            # thinking and speaking are now DISTINCT animations!
            ctrl.set_mode(spk, "thinking")
            await _wait_idle(ctrl)
            self.assertEqual(len(calls), 3)
            self.assertIn("/tmp/luna_led.sh thinking", calls[2])

            # Duplicate thinking emits zero extra RPC
            ctrl.set_mode(spk, "thinking")
            await asyncio.sleep(0.02)
            self.assertEqual(len(calls), 3)

            # exit_code == 42 (simulated speaker reboot clearing /tmp) triggers automatic reinstall!
            spk.next_rc = 42
            ctrl.set_mode(spk, "speaking")
            await _wait_idle(ctrl)
            self.assertEqual(len(calls), 5)
            self.assertIn("/tmp/luna_led.sh speaking", calls[3])
            self.assertIn('mv -f "$TMP" /tmp/luna_led.sh', calls[4])
            self.assertIn("/tmp/luna_led.sh speaking", calls[4])
            self.assertEqual(ctrl._applied_mode, "speaking")

            # In-flight failure (exit_code=-1) while a newer state arrives MUST NOT swallow the newer state!
            fail_started = asyncio.Event()
            release_fail = asyncio.Event()
            orig_shell = spk.run_shell

            async def _failing_once(cmd, timeout=2000):
                calls.append(cmd)
                fail_started.set()
                await release_fail.wait()
                spk.run_shell = orig_shell
                return types.SimpleNamespace(stdout="", stderr="", exit_code=-1)

            spk.run_shell = _failing_once
            ctrl.set_mode(spk, "thinking")
            await fail_started.wait()
            ctrl.set_mode(spk, "speaking")
            release_fail.set()
            await _wait_idle(ctrl)
            self.assertIn("/tmp/luna_led.sh thinking", calls[-2])
            self.assertIn("/tmp/luna_led.sh speaking", calls[-1])
            self.assertEqual(ctrl._applied_mode, "speaking")

            # Initial off -> listening timeout (exit_code=-1) leaves _applied_mode=None,
            # so subsequent off (yield_to_xiaoai=True) MUST STILL execute yield!
            ctrl2 = app_config_mod.LedController()
            calls2 = []

            class TimeoutThenOkSpeaker:
                def __init__(self):
                    self.count = 0

                async def run_shell(self, cmd, timeout=2000):
                    calls2.append(cmd)
                    self.count += 1
                    rc = -1 if self.count == 1 else 0
                    return types.SimpleNamespace(stdout="", stderr="", exit_code=rc)

            spk2 = TimeoutThenOkSpeaker()
            ctrl2.set_mode(spk2, "listening")
            await _wait_idle(ctrl2)
            self.assertIsNone(ctrl2._applied_mode)
            ctrl2.set_mode(spk2, "off", yield_to_xiaoai=True)
            await _wait_idle(ctrl2)
            self.assertEqual(len(calls2), 2)
            self.assertIn("/tmp/luna_led.sh yield", calls2[1])
            self.assertEqual(ctrl2._applied_mode, "off")

            # Failed exit_code=-1 on off clears _applied_mode, so retrying off runs again
            n_before = len(calls)
            spk.next_rc = -1
            ctrl.set_mode(spk, "off", yield_to_xiaoai=True)
            await _wait_idle(ctrl)
            self.assertIsNone(ctrl._applied_mode)
            self.assertIn("/tmp/luna_led.sh yield", calls[-1])

            # Retrying yield_to_xiaoai=True succeeds and commits "off"
            ctrl.set_mode(spk, "off", yield_to_xiaoai=True)
            await _wait_idle(ctrl)
            self.assertEqual(ctrl._applied_mode, "off")
            self.assertTrue(ctrl._applied_yield)
            self.assertIn("/tmp/luna_led.sh yield", calls[-1])
            self.assertEqual(len(calls), n_before + 2)

            # In-flight off(yield=False) superseded by off(yield=True) MUST still execute yield!
            off_started = asyncio.Event()
            release_off = asyncio.Event()
            orig_shell2 = spk.run_shell

            async def _slow_off_once(cmd, timeout=2000):
                calls.append(cmd)
                off_started.set()
                await release_off.wait()
                spk.run_shell = orig_shell2
                return types.SimpleNamespace(stdout="", stderr="", exit_code=0)

            ctrl.set_mode(spk, "listening")
            await _wait_idle(ctrl)
            spk.run_shell = _slow_off_once
            ctrl.set_mode(spk, "off", yield_to_xiaoai=False)
            await off_started.wait()
            ctrl.set_mode(spk, "off", yield_to_xiaoai=True)
            release_off.set()
            await _wait_idle(ctrl)
            self.assertIn("/tmp/luna_led.sh off", calls[-2])
            self.assertIn("/tmp/luna_led.sh yield", calls[-1])
            self.assertTrue(ctrl._applied_yield)

            # Cancelled _drain() MUST clear _worker_running so future LED updates still run
            spk.block_cancel = True
            ctrl.set_mode(spk, "listening")
            await asyncio.sleep(0.02)
            self.assertIsNotNone(ctrl._active_task)
            ctrl._active_task.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(ctrl._worker_running, "CancelledError permanently locked LedController!")

            spk.block_cancel = False
            ctrl.set_mode(spk, "listening")
            await _wait_idle(ctrl)
            self.assertEqual(ctrl._applied_mode, "listening")
            ctrl.set_mode(spk, "off", yield_to_xiaoai=False)
            await _wait_idle(ctrl)
            self.assertIn("/tmp/luna_led.sh off", calls[-1])

        with mock.patch("xiaozhi.ref.get_xiaoai", return_value=None):
            asyncio.run(_run())

        # Cross-thread scheduling via xiaoai.async_loop
        bg_loop = asyncio.new_event_loop()
        bg_thread = threading.Thread(target=lambda: (asyncio.set_event_loop(bg_loop), bg_loop.run_forever()), daemon=True)
        bg_thread.start()
        try:
            bg_calls = []

            class BgSpeaker:
                async def run_shell(self, cmd, timeout=2000):
                    bg_calls.append(cmd)
                    return types.SimpleNamespace(stdout="", stderr="", exit_code=0)

            ctrl3 = app_config_mod.LedController()
            fake_xiaoai = types.SimpleNamespace(async_loop=bg_loop)
            with mock.patch("xiaozhi.ref.get_xiaoai", return_value=fake_xiaoai):
                ctrl3.set_mode(BgSpeaker(), "listening")
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and (ctrl3._worker_running or not bg_calls):
                    time.sleep(0.01)
            self.assertEqual(len(bg_calls), 1)
            self.assertEqual(ctrl3._applied_mode, "listening")
        finally:
            bg_loop.call_soon_threadsafe(bg_loop.stop)
            bg_thread.join(timeout=1.0)
            bg_loop.close()

    def test_17_stale_timeout_wakeup_interrupt_and_commit_tts_guards(self):
        srv = FakeSpeakerServer(rpc_delay_s=0.05)
        with _patch_server(srv), mock.patch("xiaozhi.event.BARGE_IN_ABORT_SETTLE_S", 0.01):
            h = Harness(srv, orig_wakeup_timeout=2.0)
            try:
                # (a) source="xiaoai" skips reset_playback() and does NOT bump session_id
                sid_before = EventManager.session_id
                resets_before = srv.reset_count
                orig_before = app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"]

                async def _only_kws(spk, text, source):
                    if source == "kws":
                        await asyncio.sleep(0.06)
                        return True
                    return False

                app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = _only_kws
                try:
                    h.run_on_xiaoai(EventManager.wakeup("小爱查天气", "xiaoai"))
                    self.assertEqual(EventManager.session_id, sid_before)
                    self.assertEqual(srv.reset_count, resets_before)
                    self.assertEqual(EventManager.current_step, Step.idle)

                    # (b) wakeup("kws") interrupted by "小爱同学" during before_wakeup() MUST NOT hijack back to 4ch
                    fut = asyncio.run_coroutine_threadsafe(EventManager.wakeup("你好露娜", "kws"), h.xiaoai_loop)
                    time.sleep(0.065)
                    EventManager.on_interrupt()
                    fut.result(timeout=2.0)
                    time.sleep(0.08)
                    self.assertEqual(EventManager.current_step, Step.idle)
                    self.assertEqual(srv.rec_channels, 1)
                finally:
                    app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = orig_before

                # (c) commit_tts_start refuses to flip to SPEAKING after on_interrupt / on_barge_in
                EventManager.current_step = Step.on_tts_start
                h.xiaozhi.device_state = DeviceState.IDLE
                EventManager.on_interrupt()
                h.xiaozhi._handle_tts_start()
                self.assertNotEqual(h.xiaozhi.device_state, DeviceState.SPEAKING)
                self.assertTrue(h.wait_until(lambda: EventManager.current_step == Step.idle))

                # (d) on_barge_in keeps current_step == Step.on_barge_in before LISTENING (blocks stale tts:start)
                srv.rec_channels = 4
                EventManager.on_barge_in(b"\x09\x00" * 512)
                self.assertEqual(EventManager.current_step, Step.on_barge_in)
                h.xiaozhi._handle_tts_message({"type": "tts", "state": "start", "session_id": "sid-1"})
                self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING))

                # (e) on_interrupt superseded by a newer on_barge_in during abort MUST NOT tear down new session's 4ch
                orig_send_abort = h.protocol.send_abort_speaking

                async def _slow_abort(reason):
                    await asyncio.sleep(0.08)
                    await orig_send_abort(reason)

                h.protocol.send_abort_speaking = _slow_abort
                try:
                    srv.rec_channels = 4
                    EventManager.on_interrupt()
                    time.sleep(0.02)
                    EventManager.on_barge_in(b"\x0a\x00" * 512)
                    self.assertTrue(h.wait_until(lambda: h.xiaozhi.device_state == DeviceState.LISTENING, timeout=1.0))
                    time.sleep(0.05)
                    self.assertEqual(srv.rec_channels, 4, "Cancelled on_interrupt tore down new session 4ch!")
                    self.assertEqual(h.xiaozhi.device_state, DeviceState.LISTENING)
                finally:
                    h.protocol.send_abort_speaking = orig_send_abort
            finally:
                h.close()

    def test_16_tts_end_1ch_legacy_fallback_keeps_silence_wait(self):
        srv = FakeSpeakerServer()
        with _patch_server(srv):
            h = Harness(srv, orig_wakeup_timeout=0.5)
            try:
                srv.rec_channels = 1  # AEC inactive -> legacy 1ch fallback
                EventManager.current_step = Step.on_tts_start
                h.vad.history.clear()
                EventManager.on_tts_end("sid-1")
                self.assertTrue(h.wait_until(lambda: h.vad.mode == "silence"))
                EventManager.on_silence()
                self.assertTrue(h.wait_until(lambda: h.vad.mode == "speech"))
                resumed_targets = [x[1] for x in h.vad.history if x[0] == "resume"]
                self.assertEqual(resumed_targets, ["silence", "speech"])
            finally:
                h.close()

    def test_18_bidirectional_preemption_led_yield_and_trailing_event_guard(self):
        from xiaozhi.xiaoai import XiaoAI

        # (a) Luna -> XiaoAI: on_interrupt() triggers yield LED IMMEDIATELY before reset_playback finishes
        srv = FakeSpeakerServer(rpc_delay_s=0.08)
        with _patch_server(srv):
            h = Harness(srv)
            try:
                led_calls = []

                def _track_led(spk, mode, yield_to_xiaoai=False):
                    led_calls.append((mode, yield_to_xiaoai, len(srv.events)))
                    srv.events.append(("led_yield", mode))

                with mock.patch("xiaozhi.event.set_led_mode", side_effect=_track_led):
                    srv.rec_channels = 4
                    EventManager.current_step = Step.on_tts_start
                    srv.events.clear()
                    EventManager.on_interrupt()
                    # Must have fired yield LED synchronously at entry, before reset_playback_end!
                    self.assertTrue(led_calls, "on_interrupt did not yield LED immediately!")
                    self.assertEqual(led_calls[0][0], "off")
                    self.assertTrue(led_calls[0][1])
                    self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1))
                    yield_idx = next(i for i, e in enumerate(srv.events) if e == ("led_yield", "off"))
                    reset_end_idx = next(i for i, e in enumerate(srv.events) if e[0] == "reset_playback_end")
                    self.assertLess(yield_idx, reset_end_idx, "LED yield must happen before reset_playback completes!")
            finally:
                h.close()

        # (b) XiaoAI -> Luna: real before_wakeup(kws) preempts native XiaoAI BEFORE listening LED & chime
        order = []

        class _PreemptSpeaker:
            async def run_shell(self, cmd, timeout=2000):
                order.append(("preempt_shell", cmd, timeout))
                return types.SimpleNamespace(stdout="", stderr="", exit_code=0)

            async def play(self, buffer=None, **kwargs):
                order.append(("chime", len(buffer or b"")))

        async def _run_before():
            with mock.patch.object(app_config_mod, "set_led_mode", side_effect=lambda s, m, yield_to_xiaoai=False: order.append(("led", m))):
                ok = await app_config_mod.before_wakeup(_PreemptSpeaker(), "你好露娜", "kws")
                self.assertTrue(ok)

        # Harness restores before_wakeup on close(), so real app_config_mod.before_wakeup is active here
        asyncio.run(_run_before())
        self.assertEqual([x[0] for x in order], ["preempt_shell", "led", "chime"])
        preempt_cmd = order[0][1]
        self.assertGreaterEqual(order[0][2], 6000, "preempt_native_xiaoai timeout must cover phased ubus budget!")
        self.assertIn('"src":3,"event":7', preempt_cmd)
        self.assertIn("aivs_event_post", preempt_cmd)
        self.assertIn("SpeechRecognizer", preempt_cmd)
        self.assertIn('player_play_operation \'{"action":"stop","media":"common"}\'', preempt_cmd)
        self.assertIn("player_wakeup", preempt_cmd)
        shut_idx = preempt_cmd.index('led shut \'{"L":2}\'')
        sleep_idx = preempt_cmd.index('led sleepmode \'{"sleep":1}\'')
        self.assertLess(shut_idx, sleep_idx, "led shut must execute BEFORE sleepmode=1!")
        self.assertIn('led shut \'{"L":1}\'', preempt_cmd)
        self.assertIn('"src":3,"event":8', preempt_cmd)
        self.assertEqual(order[1], ("led", "listening"))

        # (b2) Real config.before_wakeup cancelled mid-preempt MUST skip listening LED and chime!
        cancelled_calls = []

        class _CancelPreemptSpeaker:
            async def run_shell(self, cmd, timeout=2000):
                cancelled_calls.append("preempt")
                return types.SimpleNamespace(stdout="", stderr="", exit_code=0)

            async def play(self, buffer=None, **kwargs):
                cancelled_calls.append("chime")

        with mock.patch.object(app_config_mod, "set_led_mode", side_effect=lambda *a, **kw: cancelled_calls.append("led")):
            ok_cancelled = asyncio.run(
                app_config_mod.before_wakeup(
                    _CancelPreemptSpeaker(), "你好露娜", "kws", should_continue=lambda: False
                )
            )
        self.assertFalse(ok_cancelled)
        self.assertEqual(cancelled_calls, ["preempt"])

        # (c) Trailing native empty RecognizeResult within 1.5s post-wakeup grace or 1.2s post-final
        #     MUST NOT kill Luna; genuine wake outside grace window MUST interrupt Luna immediately.
        srv2 = FakeSpeakerServer()
        with _patch_server(srv2):
            h2 = Harness(srv2, orig_wakeup_timeout=2.0)
            try:
                empty_wake = json.dumps({
                    "event": "instruction",
                    "data": {
                        "NewLine": json.dumps({
                            "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                            "payload": {"is_vad_begin": False, "results": []},
                        })
                    },
                })
                final_instr = json.dumps({
                    "event": "instruction",
                    "data": {
                        "NewLine": json.dumps({
                            "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                            "payload": {"is_vad_begin": False, "is_final": True, "results": [{"text": "在的时候"}]},
                        })
                    },
                })

                # Post-wakeup grace (<1.5s) ignores trailing empty wake
                srv2.rec_channels = 4
                EventManager.current_step = Step.on_wait_speech
                EventManager._last_wakeup_at = time.monotonic()
                h2.run_on_xiaoai(XiaoAI.on_event(empty_wake))
                self.assertEqual(EventManager.current_step, Step.on_wait_speech)
                self.assertEqual(srv2.rec_channels, 4)

                # Post-final trailing (<1.2s) ignores trailing empty wake (12:47:05 repro)
                EventManager._last_wakeup_at = time.monotonic() - 5.0
                h2.run_on_xiaoai(XiaoAI.on_event(final_instr))
                h2.run_on_xiaoai(XiaoAI.on_event(empty_wake))
                self.assertEqual(EventManager.current_step, Step.on_wait_speech)
                self.assertEqual(srv2.rec_channels, 4)

                # Outside both grace windows -> genuine "小爱同学" wake interrupts immediately
                EventManager._last_wakeup_at = time.monotonic() - 5.0
                XiaoAI._last_final_instruction_at = time.monotonic() - 5.0
                h2.run_on_xiaoai(XiaoAI.on_event(empty_wake))
                self.assertTrue(h2.wait_until(lambda: EventManager.current_step == Step.idle))
                self.assertTrue(h2.wait_until(lambda: srv2.rec_channels == 1))
            finally:
                h2.close()

    def test_19_modular_voice_provider_registry_and_led_driver_interface(self):
        from xiaozhi.core import LedDriver, VoiceProvider
        from xiaozhi.providers import create_voice_provider, register_voice_provider
        from xiaozhi.providers.xiaozhi_provider import unregister_voice_provider
        from xiaozhi.services.protocols.websocket_protocol import WebsocketProtocol

        self.assertIsInstance(app_config_mod._LED_CONTROLLER, LedDriver)

        provider = create_voice_provider("xiaozhi")
        self.assertIsInstance(provider, VoiceProvider)
        self.assertIsInstance(provider, WebsocketProtocol)

        class MockProvider(VoiceProvider):
            def is_audio_channel_opened(self): return False
            async def open_audio_channel(self): pass
            async def ensure_connected(self): return True
            async def close_audio_channel(self): pass
            async def send_audio(self, frames): pass
            async def send_start_listening(self, mode): pass
            async def send_stop_listening(self): pass
            async def send_abort_speaking(self, reason=None): pass

        register_voice_provider("mock_llm", MockProvider)
        try:
            mock_p = create_voice_provider("mock_llm")
            self.assertIsInstance(mock_p, MockProvider)
        finally:
            unregister_voice_provider("mock_llm")
        with self.assertRaises(ValueError):
            create_voice_provider("nonexistent_provider")

    def test_20_idle_heartbeat_no_churn(self):
        from xiaozhi.services.protocols.websocket_protocol import WebsocketProtocol

        async def _run():
            proto = WebsocketProtocol()
            reconnect_calls = 0

            async def _fake_ensure():
                nonlocal reconnect_calls
                reconnect_calls += 1
                return False

            proto.ensure_connected = _fake_ensure
            fake_xz = types.SimpleNamespace(device_state=DeviceState.IDLE)
            orig_step = EventManager.current_step
            try:
                with mock.patch("xiaozhi.services.protocols.websocket_protocol.get_xiaozhi", return_value=fake_xz):
                    # Idle disconnected -> must NOT churn reconnects
                    EventManager.current_step = Step.idle
                    task = asyncio.create_task(proto.heartbeat())
                    await asyncio.sleep(0.05)
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    self.assertEqual(reconnect_calls, 0, "Idle heartbeat churned ensure_connected()!")

                    # Idle connected with ping failure -> must NOT churn reconnects
                    proto.connected = True
                    proto.websocket = object()
                    async def _fail_send(_msg): raise RuntimeError("idle ping dropped")
                    proto.send_text = _fail_send
                    task_ping = asyncio.create_task(proto.heartbeat())
                    await asyncio.sleep(0.05)
                    task_ping.cancel()
                    try:
                        await task_ping
                    except asyncio.CancelledError:
                        pass
                    self.assertEqual(reconnect_calls, 0, "Idle ping failure churned ensure_connected()!")

                    # Exiting (on_interrupt) disconnected -> must NOT churn reconnects
                    proto.connected = False
                    proto.websocket = None
                    EventManager.current_step = Step.on_interrupt
                    task_int = asyncio.create_task(proto.heartbeat())
                    await asyncio.sleep(0.05)
                    task_int.cancel()
                    try:
                        await task_int
                    except asyncio.CancelledError:
                        pass
                    self.assertEqual(reconnect_calls, 0, "on_interrupt heartbeat churned ensure_connected()!")

                    # Active session disconnected -> MUST attempt reconnect
                    EventManager.current_step = Step.on_wait_speech
                    task2 = asyncio.create_task(proto.heartbeat())
                    await asyncio.sleep(0.05)
                    task2.cancel()
                    try:
                        await task2
                    except asyncio.CancelledError:
                        pass
                    self.assertGreaterEqual(reconnect_calls, 1, "Active heartbeat failed to reconnect!")
            finally:
                EventManager.current_step = orig_step

        asyncio.run(_run())

    def test_21_xiaoai_hardware_aec_takeover_and_kws_dedupe(self):
        from xiaozhi.xiaoai import XiaoAI

        srv = FakeSpeakerServer()
        with _patch_server(srv):
            h = Harness(srv, orig_wakeup_timeout=1.5)
            orig_before = app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"]

            async def _real_filter(spk, text, source):
                if source in ("kws", "xiaoai_takeover"):
                    await spk.play(buffer=b"\x00\x00")
                    spk.led_events.append("show")
                    return True
                return False

            app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = _real_filter
            try:
                # Normal native XiaoAI command must NOT trigger Luna takeover
                normal_cmd = json.dumps({
                    "event": "instruction",
                    "data": {
                        "NewLine": json.dumps({
                            "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                            "payload": {"is_vad_begin": False, "is_final": True, "results": [{"text": "关闭窗帘"}]},
                        })
                    },
                })
                h.run_on_xiaoai(XiaoAI.on_event(normal_cmd))
                self.assertEqual(EventManager.current_step, Step.idle)
                self.assertEqual(srv.rec_channels, 1)
                self.assertEqual(h.speaker.chimes, 0)

                # Partial RecognizeResult "露娜同学" while XiaoAI talks -> immediate takeover + 4ch!
                partial_luna = json.dumps({
                    "event": "instruction",
                    "data": {
                        "NewLine": json.dumps({
                            "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                            "payload": {"is_vad_begin": False, "is_final": False, "results": [{"text": "露娜同学"}]},
                        })
                    },
                })
                final_luna = json.dumps({
                    "event": "instruction",
                    "data": {
                        "NewLine": json.dumps({
                            "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                            "payload": {"is_vad_begin": False, "is_final": True, "results": [{"text": "露娜同学"}]},
                        })
                    },
                })
                h.run_on_xiaoai(XiaoAI.on_event(partial_luna))
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 4))
                self.assertEqual(h.speaker.chimes, 1)

                # Trailing final "露娜同学" AND late server KWS "你好露娜" within 1.5s MUST dedupe (chimes stays 1)
                h.run_on_xiaoai(XiaoAI.on_event(final_luna))
                h.run_on_xiaoai(EventManager.wakeup("你好露娜", "kws"))
                self.assertEqual(h.speaker.chimes, 1)

                # After on_interrupt resets _last_wakeup_at, immediate re-wake via xiaoai_takeover MUST succeed!
                EventManager.on_interrupt()
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 1))
                h.run_on_xiaoai(XiaoAI.on_event(partial_luna))
                self.assertTrue(h.wait_until(lambda: srv.rec_channels == 4))
                self.assertEqual(h.speaker.chimes, 2)
            finally:
                app_config_mod.APP_CONFIG["wakeup"]["before_wakeup"] = orig_before
                h.close()

    def test_22_hardware_bridge_and_smart_home_capability(self):
        from xiaozhi.bridges import OpenXiaoAIHardwareBridge, get_hardware_bridge
        from xiaozhi.capabilities import SmartHomeCapability
        from xiaozhi.core import HardwareBridge

        bridge = get_hardware_bridge()
        self.assertIsInstance(bridge, HardwareBridge)
        self.assertIsInstance(bridge, OpenXiaoAIHardwareBridge)

        asked = []

        class _MiSpeaker:
            async def ask_xiaoai(self, text, silent=False):
                asked.append((text, silent))
                return True

        cap = SmartHomeCapability(_MiSpeaker())
        self.assertTrue(asyncio.run(cap.execute_command("打开客厅灯", silent=True)))
        self.assertEqual(asked, [("打开客厅灯", True)])
        self.assertFalse(asyncio.run(cap.execute_command("   ")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
