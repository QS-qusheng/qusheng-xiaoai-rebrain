"""VoiceProvider registry and default Xiaozhi WebSocket adapter."""
from typing import Callable, Dict, Optional

from xiaozhi.core.interfaces import VoiceProvider


def _create_default_xiaozhi_provider() -> VoiceProvider:
    from xiaozhi.services.protocols.websocket_protocol import WebsocketProtocol

    class _XiaozhiVoiceProvider(WebsocketProtocol, VoiceProvider):
        """Default VoiceProvider backed by xiaozhi.me WebSocket protocol."""

    return _XiaozhiVoiceProvider()


class XiaozhiVoiceProvider(VoiceProvider):
    """Public marker/wrapper class kept for backwards-compatible isinstance checks."""

    def __new__(cls):
        return _create_default_xiaozhi_provider()


_PROVIDER_REGISTRY: Dict[str, Callable[[], VoiceProvider]] = {
    "xiaozhi": _create_default_xiaozhi_provider,
}


def register_voice_provider(name: str, factory: Callable[[], VoiceProvider]) -> None:
    """Register a custom VoiceProvider implementation for hot-swap via APP_CONFIG['provider']."""
    _PROVIDER_REGISTRY[str(name).strip().lower()] = factory


def unregister_voice_provider(name: str) -> Optional[Callable[[], VoiceProvider]]:
    return _PROVIDER_REGISTRY.pop(str(name).strip().lower(), None)


def create_voice_provider(name: str = "xiaozhi") -> VoiceProvider:
    key = str(name or "xiaozhi").strip().lower()
    factory = _PROVIDER_REGISTRY.get(key)
    if factory is None:
        supported = ", ".join(sorted(_PROVIDER_REGISTRY.keys()))
        raise ValueError(f"Unknown voice provider '{name}'. Registered providers: {supported}")
    return factory()
