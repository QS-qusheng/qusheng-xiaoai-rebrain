"""Default HardwareBridge adapter over open_xiaoai_server and OH2P ubus preemption."""
from typing import Any, Optional

import open_xiaoai_server

from xiaozhi.bridges.oh2p_led import (
    preempt_native_xiaoai,
    reset_led_state,
    set_led_mode,
)
from xiaozhi.core.interfaces import HardwareBridge


class OpenXiaoAIHardwareBridge(HardwareBridge):
    """Concrete HardwareBridge for Xiaomi Smart Speaker Pro (OH2P) via open-xiaoai."""

    async def preempt_native_assistant(self, speaker: Any, should_continue=None) -> bool:
        return await preempt_native_xiaoai(speaker, should_continue=should_continue)

    def set_led_mode(self, speaker: Any, mode: str, yield_to_xiaoai: bool = False) -> None:
        set_led_mode(speaker, mode, yield_to_xiaoai=yield_to_xiaoai)

    def reset_led_state(self) -> None:
        reset_led_state()

    async def set_recording_mode(
        self,
        channels: int,
        bits_per_sample: int = 16,
        shift_bits: int = 16,
        mic_ch: int = 0,
        ref_ch: int = 3,
    ) -> bool:
        return await open_xiaoai_server.set_recording_mode(
            channels=channels,
            bits_per_sample=bits_per_sample,
            shift_bits=shift_bits,
            mic_ch=mic_ch,
            ref_ch=ref_ch,
        )

    async def reset_playback(self) -> None:
        await open_xiaoai_server.reset_playback()

    def is_aec_active(self) -> bool:
        return bool(open_xiaoai_server.is_aec_active())


_DEFAULT_BRIDGE: HardwareBridge = OpenXiaoAIHardwareBridge()
_ACTIVE_BRIDGE: Optional[HardwareBridge] = None


def set_hardware_bridge(bridge: Optional[HardwareBridge]) -> None:
    global _ACTIVE_BRIDGE
    _ACTIVE_BRIDGE = bridge


def get_hardware_bridge() -> HardwareBridge:
    return _ACTIVE_BRIDGE if _ACTIVE_BRIDGE is not None else _DEFAULT_BRIDGE
