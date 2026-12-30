import asyncio
import hmac
import json
import os
import uuid
from http import HTTPStatus
from typing import Any, Callable, Dict, Optional

import numpy as np
import websockets
from websockets.asyncio.server import ServerConnection

VERSION = "1.0.0"


def _get_auth_token() -> str:
    return os.environ.get("LUNA_WS_TOKEN", "").strip()

_callbacks: Dict[str, Callable[..., Any]] = {}
_server_loop: Optional[asyncio.AbstractEventLoop] = None
_active_ws: Optional[ServerConnection] = None
_pending_rpcs: Dict[str, asyncio.Future] = {}
_init_task: Optional[asyncio.Task] = None
_play_queue: Optional[asyncio.Queue] = None
_play_sender_task: Optional[asyncio.Task] = None
_play_generation: int = 0
_play_lock: Optional[asyncio.Lock] = None
_rec_lock: Optional[asyncio.Lock] = None
_rec_channels: int = 1
_rec_bits: int = 16
_rec_shift: int = 16
_mic_ch: int = 0
_ref_ch: int = 3
_server_task: Optional[asyncio.Task] = None
_server_obj: Optional[Any] = None
_stop_event: Optional[asyncio.Event] = None

_DEFAULT_PLAY_PARAMS = {
    "pcm": "noop",
    "channels": 1,
    "bits_per_sample": 16,
    "sample_rate": 24000,
    "period_size": 480,
    "buffer_size": 1920,
}


def register_fn(name: str, fn: Callable[..., Any]) -> None:
    _callbacks[name] = fn


def _call_cb(name: str, arg: Any) -> None:
    fn = _callbacks.get(name)
    if fn is not None:
        try:
            fn(arg)
        except Exception as e:
            print(f"❌ 回调 {name} 异常: {e}")


async def _send_json_text(payload: dict) -> None:
    ws = _active_ws
    if ws is None:
        raise RuntimeError("WebSocket is not connected")
    await ws.send(json.dumps(payload, ensure_ascii=False))


async def _send_stream_bytes(ws: ServerConnection, tag: str, data: bytes, extra: Any = None) -> None:
    stream: Dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "tag": tag,
        "bytes": list(data),
    }
    if extra is not None:
        stream["data"] = extra
    await ws.send(json.dumps(stream).encode("utf-8"))


async def _play_sender_loop(ws: ServerConnection, queue: asyncio.Queue) -> None:
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            gen, data = item
            if gen != _play_generation:
                continue
            await _send_stream_bytes(ws, "play", data)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"⚠️ 音频播放队列发送异常: {e}")


def _enqueue_on_server_loop(data: bytes) -> None:
    q = _play_queue
    if q is None or _active_ws is None:
        return
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        q.put_nowait((_play_generation, data))
    except asyncio.QueueFull:
        pass


def enqueue_output_data(data: bytes) -> None:
    """Thread-safe ordered audio enqueue with bounded drop-oldest backpressure."""
    loop = _server_loop
    if loop is None or loop.is_closed() or _active_ws is None or _play_queue is None:
        return
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        _enqueue_on_server_loop(data)
    else:
        loop.call_soon_threadsafe(_enqueue_on_server_loop, data)


def _clear_queue_on_server_loop() -> None:
    global _play_generation
    _play_generation += 1
    q = _play_queue
    if q is None:
        return
    while True:
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            break


def clear_output_queue() -> None:
    """Thread-safe drain of pending playback frames to cut tail audio on interrupt."""
    loop = _server_loop
    if loop is None or loop.is_closed() or _play_queue is None:
        return
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        _clear_queue_on_server_loop()
    else:
        loop.call_soon_threadsafe(_clear_queue_on_server_loop)


def is_aec_active() -> bool:
    return _rec_channels == 4 and _active_ws is not None


async def _reset_playback_impl() -> None:
    global _play_generation
    lock = _play_lock
    if lock is None:
        _clear_queue_on_server_loop()
        return
    async with lock:
        _play_generation += 1
        _clear_queue_on_server_loop()
        if _active_ws is None:
            return
        try:
            await _call_remote("stop_play", None, timeout_millis=2000)
        except Exception as e:
            print(f"⚠️ stop_play RPC 异常（继续重启播放通道）: {e}")
        if _active_ws is None:
            return
        try:
            await _call_remote("start_play", dict(_DEFAULT_PLAY_PARAMS), timeout_millis=3000)
        except Exception as e:
            print(f"⚠️ start_play RPC 异常: {e}")


async def reset_playback() -> None:
    """Drop server queue and restart speaker aplay to kill buffered tail audio immediately."""
    try:
        await _run_on_server_loop(_reset_playback_impl())
    except Exception as e:
        print(f"⚠️ reset_playback 异常: {e}")


async def _set_recording_mode_impl(
    channels: int,
    bits_per_sample: int = 16,
    shift_bits: int = 16,
    mic_ch: int = 0,
    ref_ch: int = 3,
) -> bool:
    global _rec_channels, _rec_bits, _rec_shift, _mic_ch, _ref_ch
    if _active_ws is None:
        return False
    lock = _rec_lock
    if lock is None:
        return False
    async with lock:
        if _active_ws is None:
            return False
        if (
            _rec_channels == channels
            and _rec_bits == bits_per_sample
            and _rec_shift == shift_bits
            and _mic_ch == mic_ch
            and _ref_ch == ref_ch
        ):
            return True
        prev = (_rec_channels, _rec_bits, _rec_shift, _mic_ch, _ref_ch)
        try:
            await _call_remote("stop_recording", None, timeout_millis=3000)
        except Exception as e:
            print(f"⚠️ stop_recording RPC 异常: {e}")
        await asyncio.sleep(0.05)
        if _active_ws is None:
            return False
        try:
            await _call_remote(
                "start_recording",
                {
                    "pcm": "noop",
                    "channels": channels,
                    "bits_per_sample": bits_per_sample,
                    "sample_rate": 16000,
                    "period_size": 360,
                    "buffer_size": 1440,
                },
                timeout_millis=5000,
            )
            _rec_channels = channels
            _rec_bits = bits_per_sample
            _rec_shift = shift_bits
            _mic_ch = mic_ch
            _ref_ch = ref_ch
            print(f"🎚️ 录音通道已切换: {channels}ch/{bits_per_sample}bit (mic=ch{mic_ch}, ref=ch{ref_ch})")
            return True
        except Exception as e:
            print(f"❌ 切换录音模式 {channels}ch/{bits_per_sample}bit 失败，尝试回退 1ch: {e}")
            if _active_ws is not None and (channels != 1 or bits_per_sample != 16):
                try:
                    await _call_remote(
                        "start_recording",
                        {
                            "pcm": "noop",
                            "channels": 1,
                            "bits_per_sample": 16,
                            "sample_rate": 16000,
                            "period_size": 360,
                            "buffer_size": 1440,
                        },
                        timeout_millis=5000,
                    )
                    _rec_channels, _rec_bits, _rec_shift, _mic_ch, _ref_ch = 1, 16, 16, 0, 3
                except Exception as restore_err:
                    print(f"❌ 回退 1ch 失败: {restore_err}")
                    _rec_channels, _rec_bits, _rec_shift, _mic_ch, _ref_ch = prev
            return False


async def set_recording_mode(
    channels: int,
    bits_per_sample: int = 16,
    shift_bits: int = 16,
    mic_ch: int = 0,
    ref_ch: int = 3,
) -> bool:
    try:
        return bool(
            await _run_on_server_loop(
                _set_recording_mode_impl(channels, bits_per_sample, shift_bits, mic_ch, ref_ch)
            )
        )
    except Exception as e:
        print(f"⚠️ set_recording_mode 异常: {e}")
        return False


async def _call_remote(
    command: str,
    payload: Any = None,
    timeout_millis: float = 10000,
) -> Dict[str, Any]:
    if _active_ws is None:
        raise RuntimeError("WebSocket is not connected")
    req_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    _pending_rpcs[req_id] = fut
    req_msg = {
        "Request": {
            "id": req_id,
            "command": command,
            "payload": payload,
        }
    }
    try:
        await _send_json_text(req_msg)
        return await asyncio.wait_for(fut, timeout=timeout_millis / 1000.0)
    finally:
        _pending_rpcs.pop(req_id, None)


async def _run_on_server_loop(coro):
    loop = _server_loop
    if loop is None or loop.is_closed():
        coro.close()
        raise RuntimeError("Server loop is not running")
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        return await coro
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return await asyncio.wrap_future(fut)


async def on_output_data(data: bytes) -> None:
    enqueue_output_data(data)


async def run_shell(script: str, timeout_millis: float = 10000) -> str:
    try:
        res = await _run_on_server_loop(
            _call_remote("run_shell", script, timeout_millis)
        )
        return json.dumps(res.get("data"), ensure_ascii=False)
    except Exception as e:
        return f"run_shell error: {e}"


async def _safe_close(ws: ServerConnection) -> None:
    try:
        await ws.close()
    except Exception:
        pass


def _fail_pending_rpcs(reason: str) -> None:
    for fut in list(_pending_rpcs.values()):
        if not fut.done():
            fut.set_exception(RuntimeError(reason))
    _pending_rpcs.clear()


async def _post_connect_init(ws: ServerConnection) -> None:
    try:
        await asyncio.sleep(0.5)
        if _active_ws is not ws:
            return
        await _call_remote(
            "start_recording",
            {
                "pcm": "noop",
                "channels": 1,
                "bits_per_sample": 16,
                "sample_rate": 16000,
                "period_size": 360,
                "buffer_size": 1440,
            },
            timeout_millis=10000,
        )
        await _call_remote(
            "start_play",
            dict(_DEFAULT_PLAY_PARAMS),
            timeout_millis=10000,
        )
        print("🎙️ 音箱录音与播放通道已就绪")
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"❌ 初始化音箱通道失败，主动断开触发重连: {e}")
        if _active_ws is ws:
            await _safe_close(ws)


async def _handle_text(text: str) -> None:
    try:
        msg = json.loads(text)
    except Exception:
        return
    if not isinstance(msg, dict):
        return

    if "Event" in msg:
        _call_cb("on_event", json.dumps(msg["Event"], ensure_ascii=False))
    elif "Response" in msg:
        resp = msg["Response"]
        req_id = resp.get("id") if isinstance(resp, dict) else None
        if req_id and req_id in _pending_rpcs:
            fut = _pending_rpcs[req_id]
            if not fut.done():
                fut.set_result(resp)
    elif "Request" in msg:
        req = msg["Request"]
        if isinstance(req, dict) and req.get("command") == "get_version":
            await _send_json_text(
                {"Response": {"id": req.get("id", "0"), "data": VERSION}}
            )


async def _handle_binary(raw: bytes) -> None:
    try:
        stream = json.loads(raw.decode("utf-8"))
    except Exception:
        return
    if not isinstance(stream, dict):
        return
    if stream.get("tag") != "record":
        return
    b = stream.get("bytes")
    if not isinstance(b, list):
        return
    raw_pcm = bytes(b)
    if _rec_channels == 1:
        _call_cb("on_input_data", raw_pcm)
        return
    if _rec_channels == 4:
        frame_bytes = 8 if _rec_bits == 16 else 16
        usable = (len(raw_pcm) // frame_bytes) * frame_bytes
        if usable == 0:
            return
        if _rec_bits == 16:
            arr = np.frombuffer(raw_pcm[:usable], dtype="<i2").reshape(-1, 4)
            mic = arr[:, _mic_ch]
            ref = arr[:, _ref_ch]
        else:
            arr32 = np.frombuffer(raw_pcm[:usable], dtype="<i4").reshape(-1, 4)
            mic = np.clip(arr32[:, _mic_ch] >> _rec_shift, -32768, 32767).astype("<i2")
            ref = np.clip(arr32[:, _ref_ch] >> _rec_shift, -32768, 32767).astype("<i2")
        aec_fn = _callbacks.get("on_aec_frame")
        if aec_fn is not None:
            try:
                out_pcm = aec_fn(mic, ref)
                if out_pcm:
                    _call_cb("on_input_data", out_pcm)
                return
            except Exception as e:
                print(f"⚠️ AEC 回调异常，降级为原始麦: {e}")
        _call_cb("on_input_data", mic.astype("<i2", copy=False).tobytes())


async def _handle_connection(ws: ServerConnection) -> None:
    global _active_ws, _init_task, _play_queue, _play_sender_task
    global _play_generation, _rec_channels, _rec_bits, _rec_shift, _mic_ch, _ref_ch
    addr = ws.remote_address
    old_ws = _active_ws
    if old_ws is not None and old_ws is not ws:
        print(f"⚠️ 检测到新音箱连接，立即接管并后台关闭旧连接: {addr}")
        _fail_pending_rpcs("Replaced by new speaker connection")
        asyncio.create_task(_safe_close(old_ws))

    if _init_task is not None and not _init_task.done():
        _init_task.cancel()
    if _play_sender_task is not None and not _play_sender_task.done():
        _play_sender_task.cancel()

    _active_ws = ws
    _play_generation = 0
    _rec_channels = 1
    _rec_bits = 16
    _rec_shift = 16
    _mic_ch = 0
    _ref_ch = 3
    _play_queue = asyncio.Queue(maxsize=64)
    _play_sender_task = asyncio.create_task(_play_sender_loop(ws, _play_queue))
    print(f"✅ 已连接: {addr}")
    _call_cb("on_connect", addr)
    _init_task = asyncio.create_task(_post_connect_init(ws))

    try:
        async for message in ws:
            if isinstance(message, str):
                await _handle_text(message)
            elif isinstance(message, (bytes, bytearray)):
                await _handle_binary(bytes(message))
    except Exception as e:
        print(f"❌ 消息处理异常: {e}")
    finally:
        if _active_ws is ws:
            if _init_task is not None and not _init_task.done():
                _init_task.cancel()
            _init_task = None
            if _play_sender_task is not None and not _play_sender_task.done():
                _play_sender_task.cancel()
            _play_sender_task = None
            _play_queue = None
            _fail_pending_rpcs("WebSocket disconnected")
            _active_ws = None
            print("❌ 已断开连接")
            _call_cb("on_disconnect", addr)


async def _process_request(connection, request):
    auth_token = _get_auth_token()
    if not auth_token:
        if os.environ.get("LUNA_ALLOW_NO_AUTH") == "1":
            return None
        print(f"⛔ 未配置 LUNA_WS_TOKEN，拒绝连接: {connection.remote_address}")
        return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")
    expected = f"/ws/{auth_token}"
    if not hmac.compare_digest(request.path, expected):
        print(f"⛔ 拒绝未授权连接: {connection.remote_address}")
        return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")
    return None


async def start_server() -> None:
    global _server_loop, _server_task, _server_obj, _stop_event, _play_lock, _rec_lock
    _server_loop = asyncio.get_running_loop()
    _server_task = asyncio.current_task()
    _stop_event = asyncio.Event()
    _play_lock = asyncio.Lock()
    _rec_lock = asyncio.Lock()
    host = "0.0.0.0"
    port = 4399
    async with websockets.serve(
        _handle_connection,
        host,
        port,
        max_size=None,
        ping_interval=30,
        ping_timeout=20,
        process_request=_process_request,
    ) as server:
        _server_obj = server
        auth_state = "已开启令牌鉴权" if _get_auth_token() else "未设置令牌"
        print(f'✅ 已启动: "{host}:{port}" ({auth_state})')
        await _stop_event.wait()
