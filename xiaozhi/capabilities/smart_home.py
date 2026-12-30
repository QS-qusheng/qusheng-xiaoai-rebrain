"""Reusable smart-home control capability decoupled from any specific VoiceProvider.

Routes device commands (lights, curtains, AC, etc.) through native XiaoAI's MiHome
NLP endpoint (`speaker.ask_xiaoai`) so any LLM provider or MCP tool can control home
appliances without modifying the speaker bridge or hardware arbitration layers.
"""
from typing import Any


class SmartHomeCapability:
    """Thin adapter exposing MiHome device control via native XiaoAI."""

    def __init__(self, speaker: Any) -> None:
        self._speaker = speaker

    async def execute_command(self, text: str, silent: bool = True) -> bool:
        clean = (text or "").strip()
        if not clean or self._speaker is None or not hasattr(self._speaker, "ask_xiaoai"):
            return False
        return bool(await self._speaker.ask_xiaoai(clean, silent=silent))
