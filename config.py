import os
from pathlib import Path
import numpy as np

from xiaozhi.bridges.oh2p_led import (
    LUNA_LED_SCRIPT,
    LUNA_LED_SCRIPT_VERSION,
    LedController,
    _LED_CONTROLLER,
    _PREEMPT_XIAOAI_CMD,
    _build_purple_pink_led_script,
    _rgb_to_bbggrr,
    preempt_native_xiaoai,
    reset_led_state,
    set_led_mode,
)


def _load_dotenv(env_path: Path | None = None) -> None:
    """Zero-dependency .env loader; existing shell/systemd env vars always take precedence."""
    path = env_path if env_path is not None else Path(__file__).resolve().parent / ".env"
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)
    except OSError:
        pass


_load_dotenv()

__all__ = [
    "APP_CONFIG",
    "LUNA_LED_SCRIPT",
    "LUNA_LED_SCRIPT_VERSION",
    "LedController",
    "_LED_CONTROLLER",
    "_PREEMPT_XIAOAI_CMD",
    "_WAKE_CHIME_PCM",
    "_build_purple_pink_led_script",
    "_rgb_to_bbggrr",
    "after_wakeup",
    "before_wakeup",
    "preempt_native_xiaoai",
    "reset_led_state",
    "set_led_mode",
]


def _build_wake_chime_pcm(sample_rate: int = 24000, duration_s: float = 0.20) -> bytes:
    """Precompute a gentle 200ms bell-like 'ding' chime (24kHz 16-bit mono PCM)."""
    t = np.linspace(0.0, duration_s, int(sample_rate * duration_s), endpoint=False, dtype=np.float32)
    attack = np.minimum(t / 0.006, 1.0)
    decay = np.exp(-12.0 * t)
    wave = 0.75 * np.sin(2.0 * np.pi * 880.0 * t) + 0.25 * np.sin(2.0 * np.pi * 1320.0 * t)
    wave = wave * attack * decay
    peak = float(np.max(np.abs(wave))) or 1.0
    pcm = (wave / peak * 0.20 * 32767.0).astype("<i2")
    return pcm.tobytes()


_WAKE_CHIME_PCM = _build_wake_chime_pcm()


async def before_wakeup(speaker, text, source, should_continue=None):
    """
    处理收到的用户消息，并决定是否唤醒小智 AI

    - source: 唤醒来源
        - 'kws': 关键字唤醒
        - 'xiaoai_takeover': 借力小爱硬件 AEC ASR 识别到唤醒词并硬切露娜
    """
    if source in ("kws", "xiaoai_takeover"):
        # 先硬停原厂小爱对话/TTS并隔离 ledd；期间若被“小爱同学”打断或断线则立刻放弃亮灯与提示音
        from xiaozhi.bridges import get_hardware_bridge

        await get_hardware_bridge().preempt_native_assistant(speaker)
        if should_continue is not None and not should_continue():
            return False
        set_led_mode(speaker, "listening")
        await speaker.play(buffer=_WAKE_CHIME_PCM)
        return True
    return False


async def after_wakeup(speaker, yield_to_xiaoai: bool = False):
    """
    退出唤醒状态
    """
    set_led_mode(speaker, "off", yield_to_xiaoai=yield_to_xiaoai)


APP_CONFIG = {
    # 默认语音大模型提供方（支持通过 register_voice_provider 热插拔替换）
    "provider": os.environ.get("LUNA_PROVIDER", "xiaozhi"),
    "wakeup": {
        # 自定义唤醒词列表（精简高频中文词，降低误唤醒）
        "keywords": [
            "你好露娜",
            "你好路娜",
            "你好卢娜",
            "你好鲁娜",
            "你好路那",
            "露娜你好",
            "路娜你好",
            "露娜同学",
            "路娜同学",
            "卢娜同学",
            "露娜露娜",
            "路娜路娜",
            "卢娜卢娜",
            "露娜",
            "路娜",
            "hi luna",
            "hey luna",
            "停一下",
        ],
        # 静音多久后自动退出唤醒（秒）
        "timeout": int(os.environ.get("LUNA_WAKEUP_TIMEOUT", "20")),
        # 语音识别结果回调
        "before_wakeup": before_wakeup,
        # 退出唤醒时的回调
        "after_wakeup": after_wakeup,
    },
    "vad": {
        # 语音检测阈值（0-1，越小越灵敏）
        "threshold": 0.08,
        # 最小语音时长（ms，修复字节/采样点计数后为真实毫秒）
        "min_speech_duration": 250,
        # 最小静默时长（ms，修复字节/采样点计数后为真实毫秒）
        "min_silence_duration": 700,
    },
    "barge_in": {
        # OH2P 1.62.41 实测 4ch 16-bit noop ch2/ch3 相关性 0.9524、零削波、CPU 余量充足
        "enabled": True,
        "channels": 4,
        "bits_per_sample": 16,
        "shift_bits": 16,
        "mic_ch": 2,
        "ref_ch": 3,
        # 与 xiaoai-plus kUplinkGain=4.0 对齐，将 s16 麦信号拉至正常语音量级
        "uplink_gain": 4.0,
        # 插话触发门槛（须在 AEC 收敛后同时满足）
        "vad_threshold": 0.55,
        "min_rms": 200.0,
        "min_speech_duration": 288,
        "warmup_ms": 400,
        "min_reduction_db": 6.0,
        "preroll_ms": 600,
        "tail_margin_ms": 150,
    },
    "xiaozhi": {
        "OTA_URL": os.environ.get("XIAOZHI_OTA_URL", "https://api.tenclass.net/xiaozhi/ota/"),
        "WEBSOCKET_URL": os.environ.get("XIAOZHI_WEBSOCKET_URL", "wss://api.tenclass.net/xiaozhi/v1/"),
        "WEBSOCKET_ACCESS_TOKEN": os.environ.get("XIAOZHI_WEBSOCKET_ACCESS_TOKEN", ""), #（可选）一般用不到这个值
        "VERIFICATION_CODE": os.environ.get("XIAOZHI_VERIFICATION_CODE", ""), # 首次对话时，验证码会在这里更新
        "DEVICE_ID": os.environ.get("XIAOZHI_DEVICE_ID", ""), # 留空时自动生成并写入 .luna_device.json；也可通过环境变量覆盖
    },
}
