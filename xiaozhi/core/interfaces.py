"""Provider-agnostic core interfaces decoupling hardware/LED/AEC arbitration from any LLM backend."""
from abc import ABC, abstractmethod
from typing import Any, Callable, Optional


class VoiceProvider(ABC):
    """Pluggable real-time voice backend contract (e.g., Xiaozhi, Doubao, Gemini Live, OpenAI Realtime)."""

    on_incoming_json: Optional[Callable[[Any], None]] = None
    on_incoming_audio: Optional[Callable[[bytes], None]] = None
    on_audio_channel_opened: Optional[Callable[[], Any]] = None
    on_audio_channel_closed: Optional[Callable[[], Any]] = None
    on_network_error: Optional[Callable[[str], None]] = None

    @abstractmethod
    def is_audio_channel_opened(self) -> bool:
        ...

    @abstractmethod
    async def open_audio_channel(self) -> None:
        ...

    @abstractmethod
    async def ensure_connected(self) -> bool:
        ...

    @abstractmethod
    async def close_audio_channel(self) -> None:
        ...

    @abstractmethod
    async def send_audio(self, frames: list[bytes]) -> None:
        ...

    @abstractmethod
    async def send_start_listening(self, mode: Any) -> None:
        ...

    @abstractmethod
    async def send_stop_listening(self) -> None:
        ...

    @abstractmethod
    async def send_abort_speaking(self, reason: Any = None) -> None:
        ...


class LedDriver(ABC):
    """Abstract LED ring controller contract."""

    @abstractmethod
    def set_mode(self, speaker: Any, mode: str, yield_to_xiaoai: bool = False) -> None:
        ...

    @abstractmethod
    def reset(self) -> None:
        ...


class HardwareBridge(ABC):
    """Abstract speaker hardware bridge contract."""

    @abstractmethod
    async def preempt_native_assistant(self, speaker: Any) -> bool:
        ...

    @abstractmethod
    async def set_recording_mode(
        self,
        channels: int,
        bits_per_sample: int = 16,
        shift_bits: int = 16,
        mic_ch: int = 0,
        ref_ch: int = 3,
    ) -> bool:
        ...

    @abstractmethod
    async def reset_playback(self) -> None:
        ...

    @abstractmethod
    def is_aec_active(self) -> bool:
        ...
