"""Single-owner OH2P AW21036 RGB LED controller and native XiaoAI preemption."""
import asyncio
import math
import threading
from typing import Callable, Optional

from xiaozhi.core.interfaces import LedDriver

# Verified on live OH2P 1.62.41:
# - AW21036 12-LED full-color ring exposed at /sys/devices/i2c-2/2-0034/{buffer,brightness,led_rgb}
# - Byte order documented by led_rgb: bits 0-7=R, 8-15=G, 16-23=B => 0xBBGGRR
# - /bin/show_led 8 <rgb> is ignored by ledd; BusyBox sleep supports fractional seconds (no usleep)
# - L=14/15 are hardware volume bar LEDs; /tmp/mipns/mute marks physical mic mute
# - sleepmode '{"sleep":1}' isolates ledd from fighting Luna's purple-pink ring
LUNA_LED_SCRIPT_VERSION = "LUNA_LED_V4"
_VALID_LED_MODES = ("listening", "thinking", "speaking", "off")


def _rgb_to_bbggrr(r: int, g: int, b: int) -> str:
    r = max(0, min(255, int(r)))
    g = max(0, min(255, int(g)))
    b = max(0, min(255, int(b)))
    return f"0x{(b << 16) | (g << 8) | r:06x}"


def _build_purple_pink_led_script() -> str:
    """Precompute RAM-only /tmp/luna_led.sh with 3 purple-pink AW21036 animations (0xBBGGRR)."""
    num_leds = 12

    # 1) listening: 16-frame smooth lavender-purple (#A832FF) <-> rose-pink (#FF3CA8) breathing
    listening_frames = []
    for f in range(16):
        breath = 0.22 + 0.78 * (0.5 - 0.5 * math.cos(2.0 * math.pi * f / 16.0))
        pixels = []
        for i in range(num_leds):
            blend = 0.5 + 0.5 * math.sin(2.0 * math.pi * (i / num_leds + f / 16.0))
            r = (168.0 * (1.0 - blend) + 255.0 * blend) * breath
            g = (50.0 * (1.0 - blend) + 60.0 * blend) * breath
            b = (255.0 * (1.0 - blend) + 168.0 * blend) * breath
            pixels.append(_rgb_to_bbggrr(r, g, b))
        listening_frames.append(" ".join(pixels))

    # 2) thinking: 12-frame rotating magenta-pink comet marquee on deep violet base
    comet_trail = [
        (255, 64, 192),  # head: bright magenta-pink
        (220, 48, 228),  # trail 1: pink-violet
        (176, 40, 255),  # trail 2: vibrant purple
        (110, 24, 184),  # trail 3: medium violet
        (54, 10, 96),    # trail 4: deep plum
    ]
    thinking_frames = []
    for f in range(12):
        pixels = []
        for i in range(num_leds):
            dist = (f - i) % num_leds
            rgb = comet_trail[dist] if dist < len(comet_trail) else (18, 4, 34)
            pixels.append(_rgb_to_bbggrr(*rgb))
        thinking_frames.append(" ".join(pixels))

    # 3) speaking: 12-frame dual opposing neon-pink <-> violet shimmer wave
    speaking_frames = []
    for f in range(12):
        pixels = []
        for i in range(num_leds):
            w1 = 0.5 + 0.5 * math.sin(2.0 * math.pi * (i / num_leds - f / 12.0))
            w2 = 0.5 + 0.5 * math.sin(2.0 * math.pi * (2.0 * i / num_leds + f / 12.0))
            amp = 0.25 + 0.75 * (0.45 * w1 + 0.55 * w2)
            r = (160.0 * (1.0 - w1) + 255.0 * w1) * amp
            g = (40.0 * (1.0 - w1) + 58.0 * w1) * amp
            b = (255.0 * (1.0 - w1) + 178.0 * w1) * amp
            pixels.append(_rgb_to_bbggrr(r, g, b))
        speaking_frames.append(" ".join(pixels))

    zero_frame = " ".join(["0x0"] * num_leds)

    def _emit_case(name: str, frames: list[str], delay: str, max_cycles: int) -> str:
        lines = []
        for idx, fr in enumerate(frames):
            lines.append('            [ "$(cat "$GEN_FILE" 2>/dev/null)" = "$gen" ] || exit 0')
            # Poll hardware volume bar (L=14/15) and physical mic mute BEFORE EVERY frame
            lines.append('            check_yield_hw')
            lines.append(f'            echo "{fr}" > "$BUF"')
            lines.append(f"            sleep {delay}")
        body = "\n".join(lines)
        return (
            f"        {name})\n"
            f"            check_yield_hw\n"
            f"            n=0\n"
            f"            while [ $n -lt {max_cycles} ]; do\n"
            f"{body}\n"
            f"                n=$((n+1))\n"
            f"            done\n"
            f'            if [ "$(cat "$GEN_FILE" 2>/dev/null)" = "$gen" ]; then\n'
            f'                echo "{zero_frame}" > "$BUF" 2>/dev/null || true\n'
            f'                ubus -t 1 call led sleepmode \'{{"sleep":0}}\' >/dev/null 2>&1 || true\n'
            f'                ubus -t 1 call led shut \'{{"L":2}}\' >/dev/null 2>&1 &\n'
            f'                ubus -t 1 call led shut \'{{"L":1}}\' >/dev/null 2>&1 &\n'
            f'                wait\n'
            f'                rm -f "$PID_FILE" "$GEN_FILE"\n'
            f'            fi\n'
            f"            ;;"
        )

    script_lines = [
        "#!/bin/sh",
        f"# {LUNA_LED_SCRIPT_VERSION}",
        'BUF="/sys/devices/i2c-2/2-0034/buffer"',
        'BR="/sys/devices/i2c-2/2-0034/brightness"',
        'PID_FILE="/tmp/luna_led.pid"',
        'GEN_FILE="/tmp/luna_led.gen"',
        "",
        "is_hw_override() {",
        '    if [ -f /tmp/mipns/mute ]; then',
        '        mv="$(cat /tmp/mipns/mute 2>/dev/null || true)"',
        '        [ "$mv" != "0" ] && return 0',
        '    fi',
        '    led_st="$(ubus -t 1 call led status \'{}\' 2>/dev/null || true)"',
        '    case "$led_st" in',
        '        *"current id 14"*|*"current id 15"*|*\'\"current\":14\'*|*\'\"current\": 14\'*|*\'\"current\":15\'*|*\'\"current\": 15\'*)',
        "            return 0",
        "            ;;",
        "    esac",
        "    return 1",
        "}",
        "",
        "check_yield_hw() {",
        "    is_hw_override || return 0",
        f'    echo "{zero_frame}" > "$BUF" 2>/dev/null || true',
        '    ubus -t 1 call led sleepmode \'{"sleep":0}\' >/dev/null 2>&1 || true',
        "    while is_hw_override; do",
        '        [ "$(cat "$GEN_FILE" 2>/dev/null)" = "$gen" ] || exit 0',
        "        sleep 0.15",
        "        if ! is_hw_override; then",
        "            sleep 0.65",
        '            [ "$(cat "$GEN_FILE" 2>/dev/null)" = "$gen" ] || exit 0',
        "        fi",
        "    done",
        '    [ "$(cat "$GEN_FILE" 2>/dev/null)" = "$gen" ] || exit 0',
        '    ubus -t 1 call led sleepmode \'{"sleep":1}\' >/dev/null 2>&1 || true',
        '    echo 160 > "$BR" 2>/dev/null || true',
        "}",
        "",
        "kill_tree() {",
        '    target="$1"',
        '    [ -n "$target" ] || return 0',
        "    for statf in /proc/[0-9]*/stat; do",
        '        [ -r "$statf" ] || continue',
        '        child="${statf#/proc/}"',
        '        child="${child%/stat}"',
        '        [ "$child" = "$target" ] && continue',
        '        read -r stat_line < "$statf" 2>/dev/null || continue',
        '        rest="${stat_line##*) }"',
        "        set -- $rest",
        '        if [ "$2" = "$target" ]; then',
        '            kill -9 "$child" 2>/dev/null || true',
        "        fi",
        "    done",
        '    kill -9 "$target" 2>/dev/null || true',
        "}",
        "",
        "stop_anim() {",
        '    rm -f "$GEN_FILE"',
        '    if [ -f "$PID_FILE" ]; then',
        '        old_pid="$(cat "$PID_FILE" 2>/dev/null)"',
        '        rm -f "$PID_FILE"',
        '        case "$old_pid" in',
        "            ''|*[!0-9]*) ;;",
        "            *)",
        '                if [ -r "/proc/$old_pid/cmdline" ] && tr "\\0" " " < "/proc/$old_pid/cmdline" 2>/dev/null | grep -q "luna_led"; then',
        '                    kill_tree "$old_pid"',
        "                    i=0",
        '                    while [ -d "/proc/$old_pid" ] && [ $i -lt 5 ]; do sleep 0.01; i=$((i+1)); done',
        "                fi",
        "                ;;",
        "        esac",
        "    fi",
        "}",
        "",
        'if [ "$1" = "_loop" ]; then',
        '    mode="$2"',
        '    gen="$3"',
        '    trap "exit 0" TERM INT',
        '    case "$mode" in',
        _emit_case("listening", listening_frames, "0.075", 83),
        _emit_case("thinking", thinking_frames, "0.06", 133),
        _emit_case("speaking", speaking_frames, "0.07", 117),
        "    esac",
        "    exit 0",
        "fi",
        "",
        'case "$1" in',
        "    listening|thinking|speaking)",
        "        stop_anim",
        "        if is_hw_override; then",
        '            ubus -t 1 call led sleepmode \'{"sleep":0}\' >/dev/null 2>&1 || true',
        "        else",
        '            ubus -t 1 call led shut \'{"L":2}\' >/dev/null 2>&1 &',
        '            ubus -t 1 call led shut \'{"L":1}\' >/dev/null 2>&1 &',
        "            wait",
        '            ubus -t 1 call led sleepmode \'{"sleep":1}\' >/dev/null 2>&1 || true',
        '            echo 160 > "$BR" 2>/dev/null || true',
        "        fi",
        "        up=0",
        '        read -r up _ < /proc/uptime 2>/dev/null || true',
        '        gen="$$_$up"',
        '        echo "$gen" > "$GEN_FILE"',
        '        /bin/sh /tmp/luna_led.sh _loop "$1" "$gen" </dev/null >/dev/null 2>&1 &',
        '        echo "$!" > "$PID_FILE"',
        "        ;;",
        "    off)",
        "        stop_anim",
        f'        echo "{zero_frame}" > "$BUF" 2>/dev/null || true',
        '        ubus -t 1 call led sleepmode \'{"sleep":0}\' >/dev/null 2>&1 || true',
        '        ubus -t 1 call led shut \'{"L":2}\' >/dev/null 2>&1 &',
        '        ubus -t 1 call led shut \'{"L":1}\' >/dev/null 2>&1 &',
        "        wait",
        "        ;;",
        "    yield)",
        "        # Stop Luna animation and restore ledd immediately so native XiaoAI white ring takes over cleanly",
        "        stop_anim",
        '        ubus -t 1 call led sleepmode \'{"sleep":0}\' >/dev/null 2>&1 || true',
        "        ;;",
        "    version)",
        f'        echo "{LUNA_LED_SCRIPT_VERSION}"',
        "        ;;",
        "    *)",
        "        exit 2",
        "        ;;",
        "esac",
        "exit 0",
    ]
    return "\n".join(script_lines)


LUNA_LED_SCRIPT = _build_purple_pink_led_script()

_PREEMPT_XIAOAI_CMD = (
    # Phase 1: abort native dialog/ASR/playback in parallel and hold mute long enough to drop stream
    'ubus -t 1 call mibrain aivs_event_post \'{"namespace":"SpeechRecognizer","name":"Cancel","payload":"{}"}\' >/dev/null 2>&1 & '
    'ubus -t 1 call mediaplayer player_play_operation \'{"action":"stop","media":"common"}\' >/dev/null 2>&1 & '
    'ubus -t 1 call mediaplayer player_wakeup \'{"action":"stop"}\' >/dev/null 2>&1 & '
    'ubus -t 1 call pnshelper event_notify \'{"src":3,"event":7}\' >/dev/null 2>&1 & '
    'mphelper pause >/dev/null 2>&1 & '
    'wait; '
    'sleep 0.30; '
    # Phase 2: shut white L=1/2 rings BEFORE putting ledd into sleepmode
    'ubus -t 1 call led shut \'{"L":2}\' >/dev/null 2>&1 & '
    'ubus -t 1 call led shut \'{"L":1}\' >/dev/null 2>&1 & '
    'wait; '
    # Phase 3: isolate ledd and restore pns mic event
    'ubus -t 1 call led sleepmode \'{"sleep":1}\' >/dev/null 2>&1 || true; '
    'sleep 0.05; '
    'ubus -t 1 call pnshelper event_notify \'{"src":3,"event":8}\' >/dev/null 2>&1 || true'
)

_SUPPRESS_NATIVE_PLAYBACK_CMD = (
    'ubus -t 1 call mibrain aivs_event_post \'{"namespace":"SpeechRecognizer","name":"Cancel","payload":"{}"}\' >/dev/null 2>&1 & '
    'ubus -t 1 call mediaplayer player_play_operation \'{"action":"stop","media":"common"}\' >/dev/null 2>&1 & '
    'ubus -t 1 call mediaplayer player_wakeup \'{"action":"stop"}\' >/dev/null 2>&1 & '
    'mphelper pause >/dev/null 2>&1 & '
    'wait'
)


async def suppress_native_xiaoai_playback(speaker) -> bool:
    """Silence leaked native XiaoAI/Doubao TTS or playback without touching LED state."""
    if speaker is None:
        return False
    try:
        res = await speaker.run_shell(_SUPPRESS_NATIVE_PLAYBACK_CMD, timeout=2500)
        return res is not None and getattr(res, "exit_code", -1) == 0
    except Exception as e:
        print(f"⚠️ 静默原厂小爱残留播报异常: {e}")
        return False


class LedController(LedDriver):
    """Thread-safe, deduplicated, single-flight latest-wins OH2P AW21036 RGB LED controller.

    Serializes both `set_mode()` and `preempt()` under one shared monotonic `_epoch`
    and per-event-loop `asyncio.Lock`, preventing concurrent `sleepmode=1` / `yield(sleepmode=0)`
    races during rapid Luna <-> XiaoAI switching.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._epoch: int = 0
        self._op_locks: dict[int, asyncio.Lock] = {}
        self._desired_mode: str = "off"
        self._desired_yield: bool = False
        self._applied_mode: Optional[str] = "off"
        self._applied_yield: bool = False
        self._speaker = None
        self._worker_running: bool = False
        self._active_task: Optional[asyncio.Task] = None
        self._script_installed: bool = False

    def _get_op_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        key = id(loop)
        with self._lock:
            op_lock = self._op_locks.get(key)
            if op_lock is None:
                op_lock = asyncio.Lock()
                self._op_locks[key] = op_lock
            return op_lock

    def reset(self) -> None:
        with self._lock:
            self._epoch += 1
            self._desired_mode = "off"
            self._desired_yield = False
            self._applied_mode = "off"
            self._applied_yield = False
            self._speaker = None
            self._worker_running = False
            self._active_task = None
            self._script_installed = False

    def set_mode(self, speaker, mode: str, yield_to_xiaoai: bool = False) -> None:
        if speaker is None:
            return
        norm_mode = mode if mode in _VALID_LED_MODES else "off"
        norm_yield = bool(yield_to_xiaoai) if norm_mode == "off" else False

        with self._lock:
            self._epoch += 1
            self._speaker = speaker
            self._desired_mode = norm_mode
            self._desired_yield = norm_yield
            if self._worker_running:
                return
            if self._applied_mode == norm_mode and (
                norm_mode != "off" or self._applied_yield == norm_yield
            ):
                return
            self._worker_running = True

        self._schedule_drain()

    async def preempt(
        self,
        speaker,
        should_continue: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Abort active native XiaoAI dialog and isolate ledd under the shared LED arbiter lock."""
        if speaker is None:
            return False
        with self._lock:
            self._epoch += 1
            my_epoch = self._epoch

        op_lock = self._get_op_lock()
        async with op_lock:
            with self._lock:
                if my_epoch != self._epoch:
                    return False
            if should_continue is not None and not should_continue():
                return False
            try:
                # Worst-case budget: Phase1 (~1s) + Phase2 (~1s) + sleepmode (~1s) + 0.05s + event:8 (~1s) = ~4.05s < 7.0s
                res = await speaker.run_shell(_PREEMPT_XIAOAI_CMD, timeout=7000)
                return res is not None and getattr(res, "exit_code", -1) == 0
            except Exception as e:
                print(f"⚠️ 抢占终止原厂小爱异常: {e}")
                return False

    def _start_task(self) -> None:
        task = asyncio.create_task(self._drain())
        with self._lock:
            self._active_task = task

    def _schedule_drain(self) -> None:
        loop = None
        try:
            from xiaozhi.ref import get_xiaoai

            xiaoai = get_xiaoai()
            cand = getattr(xiaoai, "async_loop", None) if xiaoai is not None else None
            if cand is not None and not cand.is_closed():
                loop = cand
        except Exception:
            loop = None

        try:
            if loop is not None:
                try:
                    current = asyncio.get_running_loop()
                except RuntimeError:
                    current = None
                if current is loop:
                    self._start_task()
                else:
                    loop.call_soon_threadsafe(self._start_task)
                return

            asyncio.get_running_loop()
            self._start_task()
        except Exception:
            with self._lock:
                self._worker_running = False
                self._active_task = None

    def _build_cmd(self, action: str, installed: bool) -> str:
        if not installed:
            return (
                'TMP=/tmp/luna_led.sh.tmp.$$; '
                f"if cat <<'LUNA_EOF' > \"$TMP\"\n{LUNA_LED_SCRIPT}\nLUNA_EOF\n"
                f'then {{ chmod +x "$TMP" && mv -f "$TMP" /tmp/luna_led.sh && /tmp/luna_led.sh {action}; }} '
                '|| { rm -f "$TMP"; exit 1; }; '
                'else rm -f "$TMP"; exit 1; fi'
            )
        return (
            f"if [ -x /tmp/luna_led.sh ] && grep -q {LUNA_LED_SCRIPT_VERSION} /tmp/luna_led.sh; "
            f"then /tmp/luna_led.sh {action}; else exit 42; fi"
        )

    async def _drain(self) -> None:
        reinstall_attempted_for = None
        op_lock = self._get_op_lock()
        try:
            while True:
                with self._lock:
                    target_mode = self._desired_mode
                    yield_flag = self._desired_yield
                    spk = self._speaker
                    prev_mode = self._applied_mode
                    prev_yield = self._applied_yield
                    installed = self._script_installed

                    if target_mode == prev_mode and (
                        target_mode != "off" or yield_flag == prev_yield
                    ):
                        return

                if spk is None:
                    return

                action = ("yield" if yield_flag else "off") if target_mode == "off" else target_mode
                cmd = self._build_cmd(action, installed)

                succeeded = False
                needs_reinstall = False
                async with op_lock:
                    with self._lock:
                        # Re-check latest desired target after waiting for any in-flight preempt/drain
                        if (
                            self._desired_mode != target_mode
                            or (self._desired_mode == "off" and self._desired_yield != yield_flag)
                        ):
                            continue
                    try:
                        rpc_timeout = 3000 if (not installed or action == "off") else 2500
                        res = await spk.run_shell(cmd, timeout=rpc_timeout)
                        rc = getattr(res, "exit_code", None) if res is not None else None
                        if rc == 0:
                            succeeded = True
                        elif rc == 42 and installed and reinstall_attempted_for != (target_mode, yield_flag):
                            needs_reinstall = True
                            reinstall_attempted_for = (target_mode, yield_flag)
                        else:
                            print(f"⚠️ LED {action} 返回失败: exit_code={rc}")
                    except Exception as e:
                        print(f"⚠️ LED {action} 异常: {e}")

                with self._lock:
                    if needs_reinstall:
                        self._script_installed = False
                        continue
                    if not succeeded:
                        # Remote state is uncertain (e.g., timeout after launching _loop);
                        # clear _applied_mode so off/yield or retry won't be deduped,
                        # and keep draining if a newer desired state arrived in-flight.
                        self._applied_mode = None
                        if (
                            self._desired_mode != target_mode
                            or (self._desired_mode == "off" and self._desired_yield != yield_flag)
                        ):
                            continue
                        return
                    self._script_installed = True
                    self._applied_mode = target_mode
                    self._applied_yield = yield_flag
                    reinstall_attempted_for = None
                    if (
                        self._desired_mode == self._applied_mode
                        and (self._desired_mode != "off" or self._desired_yield == yield_flag)
                    ):
                        return
        finally:
            with self._lock:
                self._worker_running = False
                self._active_task = None


_LED_CONTROLLER = LedController()


def set_led_mode(speaker, mode: str, yield_to_xiaoai: bool = False) -> None:
    _LED_CONTROLLER.set_mode(speaker, mode, yield_to_xiaoai=yield_to_xiaoai)


def reset_led_state() -> None:
    _LED_CONTROLLER.reset()


async def preempt_native_xiaoai(
    speaker,
    should_continue: Optional[Callable[[], bool]] = None,
) -> bool:
    """Abort any active native XiaoAI listening/TTS dialog, shut L=1/2, then isolate ledd."""
    return await _LED_CONTROLLER.preempt(speaker, should_continue=should_continue)
