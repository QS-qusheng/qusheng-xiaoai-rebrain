"""Slice 1 regression tests: OH2P LED V3 arbiter, speaker fixes, disconnect reset, takeover SSOT, KWS silence gate."""
import asyncio
import os
import shlex
import sys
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
from xiaozhi.bridges import oh2p_led
from xiaozhi.event import EventManager, Step
from xiaozhi.services.audio.kws.sherpa import KwsAgc, _SherpaOnnx
from xiaozhi.services.speaker import SpeakerManager
from xiaozhi.xiaoai import XiaoAI


class TestSlice1LedAndHardware(unittest.TestCase):
    def test_luna_led_v3_script_volume_debounce_mute_and_kill_tree(self):
        script = oh2p_led.LUNA_LED_SCRIPT
        self.assertEqual(oh2p_led.LUNA_LED_SCRIPT_VERSION, "LUNA_LED_V4")
        self.assertEqual(app_config_mod.LUNA_LED_SCRIPT_VERSION, "LUNA_LED_V4")
        self.assertIn("is_hw_override()", script)
        self.assertIn("check_yield_hw()", script)
        self.assertIn("while is_hw_override; do", script)
        self.assertIn("sleep 0.65", script)
        self.assertIn("/tmp/mipns/mute", script)
        self.assertIn("kill_tree()", script)
        self.assertIn("/proc/[0-9]*/stat", script)
        self.assertIn("ubus -t 1 call led sleepmode '{\"sleep\":0}'", script)
        self.assertIn("ubus -t 1 call led sleepmode '{\"sleep\":1}'", script)
        # Zeroing "$BUF" MUST happen BEFORE sleepmode=0 inside check_yield_hw
        check_block = script.split("check_yield_hw() {")[1].split("\n}")[0]
        self.assertIn('0x0', check_block)
        self.assertLess(
            check_block.index('0x0'),
            check_block.index('sleepmode \'{"sleep":0}\''),
        )
        # Polling cadence: BEFORE EVERY SINGLE frame (16 + 12 + 12 = 40 + 3 entry checks = 43)
        self.assertGreaterEqual(script.count("            check_yield_hw\n"), 43)
        self.assertIn("mphelper pause", oh2p_led._PREEMPT_XIAOAI_CMD)
        self.assertIn("sleep 0.30", oh2p_led._PREEMPT_XIAOAI_CMD)
        self.assertIn("mphelper pause", oh2p_led._SUPPRESS_NATIVE_PLAYBACK_CMD)
        self.assertNotIn("cut -d", script)
        self.assertNotIn("usleep", script)

    def test_led_controller_preempt_and_yield_serialized_no_race(self):
        async def _run():
            ctrl = oh2p_led.LedController()
            in_flight = 0
            max_concurrent = 0
            history = []
            preempt_started = asyncio.Event()
            release_preempt = asyncio.Event()

            class FakeSpeaker:
                async def run_shell(self, cmd, timeout=2000):
                    nonlocal in_flight, max_concurrent
                    in_flight += 1
                    max_concurrent = max(max_concurrent, in_flight)
                    tag = "preempt" if "aivs_event_post" in cmd else ("yield" if "yield" in cmd else "other")
                    history.append((tag, "start"))
                    try:
                        if tag == "preempt":
                            preempt_started.set()
                            await release_preempt.wait()
                        else:
                            await asyncio.sleep(0.01)
                        return types.SimpleNamespace(stdout="", stderr="", exit_code=0)
                    finally:
                        history.append((tag, "end"))
                        in_flight -= 1

            spk = FakeSpeaker()
            # (a) Start preempt, then trigger yield mid-preempt: must NOT overlap and yield runs LAST
            preempt_task = asyncio.create_task(ctrl.preempt(spk))
            await preempt_started.wait()
            ctrl.set_mode(spk, "off", yield_to_xiaoai=True)
            await asyncio.sleep(0.02)
            # While preempt holds lock, yield must NOT have started concurrently
            self.assertEqual(max_concurrent, 1)
            self.assertEqual([h for h in history if h[0] == "yield"], [])
            release_preempt.set()
            ok = await preempt_task
            self.assertTrue(ok)
            for _ in range(50):
                if not ctrl._worker_running:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(max_concurrent, 1)
            self.assertEqual(history[-1], ("yield", "end"))

            # (b) Preempt aborted when epoch changes via newer set_mode before lock acquisition
            preempt_started.clear()
            release_preempt.clear()
            history.clear()
            # Hold op_lock by launching yield first
            ctrl._script_installed = True
            ctrl.set_mode(spk, "listening")
            # Wait one tick so drain grabs op_lock, or call preempt with should_continue=False
            await asyncio.sleep(0.005)
            cancelled = await ctrl.preempt(spk, should_continue=lambda: False)
            self.assertFalse(cancelled)
            for _ in range(50):
                if not ctrl._worker_running:
                    break
                await asyncio.sleep(0.01)

            # (c) Epoch invalidation: queued preempt sees newer yield epoch and aborts without sending sleepmode=1
            op_lock = ctrl._get_op_lock()
            async with op_lock:
                queued_preempt = asyncio.create_task(ctrl.preempt(spk))
                await asyncio.sleep(0.01)
                # Newer yield bumps epoch while queued_preempt awaits op_lock
                ctrl.set_mode(spk, "off", yield_to_xiaoai=True)
            res = await queued_preempt
            self.assertFalse(res, "Stale queued preempt should abort after newer epoch!")
            self.assertFalse(any(tag == "preempt" for tag, _ in history))
            for _ in range(50):
                if not ctrl._worker_running:
                    break
                await asyncio.sleep(0.01)

        with mock.patch("xiaozhi.ref.get_xiaoai", return_value=None):
            asyncio.run(_run())

    def test_speaker_set_mic_direction_and_code_whitespace(self):
        cmds = []

        class RecordingSpeaker(SpeakerManager):
            def __init__(self):
                self._next_stdout = '{"code":0}'

            async def run_shell(self, script: str, timeout=10000):
                cmds.append(script)
                return types.SimpleNamespace(stdout=self._next_stdout, stderr="", exit_code=0)

        spk = RecordingSpeaker()
        # on=True (unmute) -> event:8, matches '{"code":0}'
        self.assertTrue(asyncio.run(spk.set_mic(True)))
        self.assertIn('"event":8', cmds[-1])
        # on=False (mute) -> event:7, matches '{"code": 0}'
        spk._next_stdout = '{"code": 0}'
        self.assertTrue(asyncio.run(spk.set_mic(False)))
        self.assertIn('"event":7', cmds[-1])
        # non-zero code returns False
        spk._next_stdout = '{"code": 1}'
        self.assertFalse(asyncio.run(spk.set_mic(True)))

    def test_speaker_shell_quoting_in_play_and_ask_xiaoai(self):
        cmds = []

        class RecordingSpeaker(SpeakerManager):
            async def run_shell(self, script: str, timeout=10000):
                cmds.append(script)
                return types.SimpleNamespace(stdout='{"code": 0}', stderr="", exit_code=0)

        spk = RecordingSpeaker()
        tricky_text = "What's up; id"
        tricky_url = "http://example.com/a'b;rm -rf /"
        asyncio.run(spk.ask_xiaoai(tricky_text))
        self.assertIn(shlex.quote('{"nlp": 1, "nlp_text": "What\'s up; id", "tts": 1}'), cmds[-1])
        asyncio.run(spk.play(url=tricky_url, blocking=True))
        self.assertEqual(cmds[-1], f"miplayer -f {shlex.quote(tricky_url)}")
        asyncio.run(spk.play(text=tricky_text, blocking=True))
        self.assertEqual(cmds[-1], f"/usr/sbin/tts_play.sh {shlex.quote(tricky_text)}")
        asyncio.run(spk.play(url=tricky_url, blocking=False))
        self.assertTrue(cmds[-1].startswith("ubus call mediaplayer player_play_url "))
        self.assertIn(shlex.quote('{"url": "http://example.com/a\'b;rm -rf /", "type": 1}'), cmds[-1])

    def test_xiaoai_takeover_uses_app_config_keywords_ssot(self):
        self.assertTrue(XiaoAI._is_luna_takeover_text("你好露娜"))
        self.assertTrue(XiaoAI._is_luna_takeover_text("Hi, Luna!"))
        self.assertTrue(XiaoAI._is_luna_takeover_text("露娜"))
        self.assertFalse(XiaoAI._is_luna_takeover_text("停一下"))
        self.assertFalse(XiaoAI._is_luna_takeover_text("打开客厅灯"))

        # Verify dynamic derivation from APP_CONFIG['wakeup']['keywords']
        orig_kws = list(app_config_mod.APP_CONFIG["wakeup"]["keywords"])
        try:
            app_config_mod.APP_CONFIG["wakeup"]["keywords"] = ["测试唤醒词", "停一下"]
            self.assertTrue(XiaoAI._is_luna_takeover_text("请测试唤醒词吧"))
            self.assertFalse(XiaoAI._is_luna_takeover_text("你好露娜"))
            self.assertFalse(XiaoAI._is_luna_takeover_text("停一下"))
        finally:
            app_config_mod.APP_CONFIG["wakeup"]["keywords"] = orig_kws

    def test_disconnect_and_connect_reset_led_and_session(self):
        oh2p_led._LED_CONTROLLER._script_installed = True
        oh2p_led._LED_CONTROLLER._applied_mode = "listening"
        orig_step = EventManager.current_step
        try:
            EventManager.current_step = Step.on_wait_speech
            with mock.patch.object(EventManager, "on_disconnected") as mock_disc:
                XiaoAI._XiaoAI__on_disconnect(("127.0.0.1", 1234))
                self.assertFalse(oh2p_led._LED_CONTROLLER._script_installed)
                self.assertEqual(oh2p_led._LED_CONTROLLER._applied_mode, "off")
                mock_disc.assert_called_once()

            oh2p_led._LED_CONTROLLER._script_installed = True
            XiaoAI._XiaoAI__on_connect(("127.0.0.1", 1234))
            self.assertFalse(oh2p_led._LED_CONTROLLER._script_installed)
        finally:
            EventManager.current_step = orig_step
            oh2p_led.reset_led_state()

    def test_sherpa_far_field_low_amplitude_not_gated(self):
        s = _SherpaOnnx()
        s.agc = KwsAgc()
        accepted = []

        class FakeSpotter:
            def is_ready(self, stream):
                return False

            def decode_stream(self, stream):
                pass

            def get_result(self, stream):
                return ""

            def reset_stream(self, stream):
                pass

        class FakeStream:
            def accept_waveform(self, sr, samples):
                accepted.append(float(np.max(np.abs(samples))))

        s.keyword_spotter = FakeSpotter()
        s.stream = FakeStream()

        # Quiet far-field audio (int16 amp=20, RMS ~0.0006 < 0.0012) must ALWAYS reach KwsAgc + Sherpa
        far_field = (np.ones(512, dtype=np.int16) * 20).tobytes()
        for _ in range(30):
            s.kws(far_field)
        self.assertEqual(len(accepted), 30)
        self.assertGreater(accepted[-1], 20.0 / 32768.0)

    def test_no_circular_import_from_oh2p_bridge(self):
        from xiaozhi.bridges.open_xiaoai_bridge import OpenXiaoAIHardwareBridge

        bridge = OpenXiaoAIHardwareBridge()
        self.assertTrue(callable(bridge.preempt_native_assistant))
        self.assertTrue(callable(bridge.set_led_mode))
        self.assertTrue(callable(bridge.reset_led_state))

    def test_active_luna_suppresses_leaked_xiaoai_final_and_playing(self):
        import json

        orig_step = EventManager.current_step
        calls = []

        def _record_suppress(with_followup=True):
            calls.append(with_followup)

        final_event = json.dumps({
            "event": "instruction",
            "data": {
                "NewLine": json.dumps({
                    "header": {"namespace": "SpeechRecognizer", "name": "RecognizeResult"},
                    "payload": {"is_vad_begin": False, "is_final": True, "results": [{"text": "你在不在"}]},
                })
            },
        })
        playing_event = json.dumps({"event": "playing", "data": "playing"})

        try:
            with mock.patch.object(XiaoAI, "_schedule_native_leak_suppression", side_effect=_record_suppress), \
                 mock.patch.object(EventManager, "wakeup", new=mock.AsyncMock()):
                # Active Luna -> both leaked is_final AND playing events trigger suppression
                EventManager.current_step = Step.on_wait_speech
                asyncio.run(XiaoAI.on_event(final_event))
                asyncio.run(XiaoAI.on_event(playing_event))
                self.assertEqual(calls, [True, False])

                # Idle -> neither triggers suppression
                calls.clear()
                EventManager.current_step = Step.idle
                asyncio.run(XiaoAI.on_event(final_event))
                asyncio.run(XiaoAI.on_event(playing_event))
                self.assertEqual(calls, [])
        finally:
            EventManager.current_step = orig_step

    def test_speaker_setup_script_autostart_and_anti_ota_guards(self):
        script_path = ROOT / "scripts" / "speaker_setup.sh"
        self.assertTrue(script_path.is_file(), "scripts/speaker_setup.sh must exist")
        raw = script_path.read_bytes()
        self.assertNotIn(b"\r", raw, "speaker_setup.sh must use LF line endings for BusyBox/Linux")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        for token in (
            "/data/init.sh",
            "/data/xiaoai-plus/boot.sh",
            "boot_part",
            "boot0",
            "/bin/ota",
            "/bin/flash.sh",
            "mount -o bind",
            "server.txt",
            "while true",
        ):
            self.assertIn(token, text, f"Missing required hardening directive: {token}")
        # BusyBox v1.27.2 lacks nohup, and watchdog must never log SERVER_URL / auth token
        self.assertNotIn("nohup ", text)
        self.assertNotIn('echo "[open-xiaoai] launching client -> $SERVER_URL"', text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
