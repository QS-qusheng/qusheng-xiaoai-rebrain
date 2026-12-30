# 纯软件调教技术深挖：不改硬件如何解决“耳聋”与软硬件冲突

小爱音箱 Pro（OH2P）刷机并运行上游 `open-xiaoai` 的 Rust `client` 后，我们拿到了原始麦克风/回采音频流和 `ubus` / `sysfs` 控制权——**但并没有修改任何硬件电路或原厂固件**。实际长期体验中遇到的 7 大问题，全部是通过下面的纯软件机制逐一攻克的。

## 全模块文件索引（方便人与 AI 快速检索）

| 机制 | 核心文件 | 关键不变量 / 约束 |
| :--- | :--- | :--- |
| 远场唤醒（`KwsAgc` + `xiaoai_takeover`） | [`xiaozhi/services/audio/kws/sherpa.py`](../xiaozhi/services/audio/kws/sherpa.py)、[`xiaozhi/xiaoai.py`](../xiaozhi/xiaoai.py) | 严禁在 `KwsAgc` 放大前加 RMS 静音门限丢弱帧 |
| 4ch 回采 + `SubbandAec` 插话 | [`xiaozhi/services/audio/aec_subband.py`](../xiaozhi/services/audio/aec_subband.py)、[`open_xiaoai_server.py`](../open_xiaoai_server.py) | 待机 `1ch` / 活跃 `4ch`；`on_playback_reset()` 热保留收敛 |
| OH2P 12-LED 仲裁（`LUNA_LED_V4`） | [`xiaozhi/bridges/oh2p_led.py`](../xiaozhi/bridges/oh2p_led.py) | 每帧写前避让音量/静音、先清零 `$BUF` 再 `sleepmode=0`、`_epoch + Lock` |
| 双助手零重叠与残留播报压制 | [`xiaozhi/bridges/oh2p_led.py`](../xiaozhi/bridges/oh2p_led.py)、[`xiaozhi/xiaoai.py`](../xiaozhi/xiaoai.py) | `event:7` 保持 `0.30s` + 活跃期残留 `is_final`/`playing` 静默 |
| 断电自愈与运行时防 OTA | [`scripts/speaker_setup.sh`](../scripts/speaker_setup.sh) | BusyBox 无 `nohup`；用 `mount -o bind` + `killall -HUP crond` |
| 检索心跳看门狗与断线回退 | [`xiaozhi/event.py`](../xiaozhi/event.py)、[`websocket_protocol.py`](../xiaozhi/services/protocols/websocket_protocol.py) | `% web_search...` 续期不丢话；异常/超时必回退 `1ch` |
| 音箱 `ubus` 控制与安全加固 | [`xiaozhi/services/speaker.py`](../xiaozhi/services/speaker.py)、[`open_xiaoai_server.py`](../open_xiaoai_server.py) | `set_mic(True)`→`event:8`、`shlex.quote`、`hmac.compare_digest` |

---

## 1. 远场“耳聋”：为什么不要在 AGC 前加激进静音门限

- **文件**：[`xiaozhi/services/audio/kws/sherpa.py`](../xiaozhi/services/audio/kws/sherpa.py)、[`xiaozhi/xiaoai.py`](../xiaozhi/xiaoai.py)
- **现象**：OH2P 的 `1ch` 原始远场麦信号幅值很低（远场轻声说话时 RMS 常常低于 `0.0012`，即 int16 RMS `< 39`）。如果直接喂给 SherpaOnnx 或者提前加 RMS 静音门限，就会出现“明明在叫它，却像耳聋一样没反应”。
- **做法**：
  1. **前置 `KwsAgc` 平滑自动增益**（`target_rms=0.0562`，最高 `max_gain=15.85` 即 `+24 dB`），**只作用于本地 KWS 唤醒流**，不污染上传云端的原始音频；
  2. **全量送入解码**：严禁在 `KwsAgc` 放大之前用固定 RMS 门限丢弃弱信号（已由回归测试 `test_sherpa_far_field_low_amplitude_not_gated` 固化）；
  3. **双通道互补唤醒（`xiaoai_takeover`）**：当原厂小爱硬件 AEC 的 `SpeechRecognizer.RecognizeResult` 识别出 `APP_CONFIG["wakeup"]["keywords"]` 中的露娜唤醒词（单一真源，排除 `"停一下"`）时，立即硬切露娜；与本地 KWS 共享 `EventManager` 的 `1.5s` 跨源防抖锁，不重复响提示音。

## 2. 活跃期 4ch 回采 + 线性子带回声消除（Barge-in 插话）

- **文件**：[`xiaozhi/services/audio/aec_subband.py`](../xiaozhi/services/audio/aec_subband.py)、[`open_xiaoai_server.py`](../open_xiaoai_server.py)、[`xiaozhi/event.py`](../xiaozhi/event.py)
- **做法**：
  1. **按需切换通道**：待机期保持 `1ch/16bit` 省流量；唤醒进入活跃对话期才切至 `4ch/16bit noop`（`mic_ch=2`, `ref_ch=3`, `uplink_gain=4.0`），退出/超时/断线自动回落 `1ch`。
  2. **`SubbandAec` 线性子带回声消除**：参数 `n_fft=256, hop=128, taps=8, tau_s=1.0, solve_every=4, sample_rate=16000, min_reduction_db=6.0`。只减去参考通道 `ch3` 的线性回声，不做激进非线性压制，确保近端用户插话完整保留。
  3. **热重启保收敛**：OH2P 麦-扬声器硬件回环延迟固定，因此 `on_playback_reset()` 在 `aplay` 重启时保留自适应滤波器权重，仅清零瞬态功率与双讲计数；若声学路径真发生变化，仍由有界 `dt_streak` / `low_red_streak` 自动解收敛重学。
  4. **无损连续采音**：触发插话或 `on_speech` 时不清空 `input_stream`，把预缓冲人声帧与 `reset_playback()` 期间继续采集的音频无缝拼接上行。

## 3. OH2P 12-LED 灯环单所有者仲裁器（`LUNA_LED_V4`）

- **文件**：[`xiaozhi/bridges/oh2p_led.py`](../xiaozhi/bridges/oh2p_led.py)
- **硬件事实（实机验证）**：AW21036 12-LED 彩色灯环节点位于 `/sys/devices/i2c-2/2-0034/{buffer,brightness}`，像素字节序为 `0xBBGGRR`；`L=14/15` 为原厂硬件音量条；`/tmp/mipns/mute` 为物理静音标记；`ubus call led sleepmode '{"sleep":1}'` 可隔离原厂 `ledd` 防止抢灯。
- **为什么需要 `LUNA_LED_V4`**：
  - **解决音量 `+/-` 紫白频闪**：`check_yield_hw` 在**每一帧写入 `$BUF` 之前**都会检查音量条（`current id 14/15`）与静音状态；一旦触发，**先往 `$BUF` 写入全 `0x0` 立刻隐藏紫光**，再调 `sleepmode '{"sleep":0}'` 放行白光音量条/红灯静音环；每 `0.15s` 持续轮询，完全退出后再等 **`0.65s` 防抖**才重新接管紫光。
  - **解决进程残留闪灯**：`stop_anim()` 使用纯 BusyBox POSIX `sh` 遍历 `/proc/[0-9]*/stat` 实现 `kill_tree()`，把子进程树与父进程一并清理。
  - **解决快切互抢**：`LedController` 使用单调 `_epoch` 与按事件循环隔离的 `asyncio.Lock` 串行化 `preempt()` 和 `set_mode()`/`_drain()`，新让路请求会立刻作废排队中的 `preempt()`。
  - **解决重启失忆**：`open_xiaoai_server.py` 暴露 `on_connect` / `on_disconnect`，重连自动 `reset_led_state()`；同时远端脚本内嵌版本标记，缺失或版本不符返回 `exit 42` 触发自动重装。

## 4. 消除「小爱（豆包）+ 露娜」双双抢答

- **文件**：[`xiaozhi/bridges/oh2p_led.py`](../xiaozhi/bridges/oh2p_led.py)、[`xiaozhi/xiaoai.py`](../xiaozhi/xiaoai.py)
- **实机现象**：仅靠短促的 `pnshelper event:7`（50ms）无法彻底掐断原厂小爱进行中的 ASR 流，3~5 秒后原厂仍会吐出 `is_final` 指令并播放豆包 TTS。
- **做法**：
  1. `_PREEMPT_XIAOAI_CMD` 并行执行 `SpeechRecognizer.Cancel`、`player_play_operation stop`、`player_wakeup stop`、`pnshelper event:7`、`mphelper pause`，**保持 `0.30s` 闭麦**后再熄灭 `L=1/2` 白灯、切 `sleepmode=1` 并恢复 `event:8`；
  2. 露娜活跃期一旦在 `XiaoAI.on_event()` 收到残留原厂 `is_final` 指令 → 立刻执行不碰灯环的 `suppress_native_xiaoai_playback()`，并在 `0.6s` 后补打一次拦截迟到云端播报；一旦检测到原厂 `event_type == "playing"` → 立刻再次静默原厂。

## 5. 其他关键稳定性与安全修复

- **修复 `speaker.set_mic()` 反向 bug**：`on=True`（开麦）对应 `event:8`，`on=False`（闭麦）对应 `event:7`，并用正则匹配 `"code"\s*:\s*0`。
- **修复 shell 参数注入风险**：`speaker.play()` 与 `speaker.ask_xiaoai()` 全量使用 `shlex.quote()`。
- **零空转 heartbeat**：待机断开或 `on_interrupt` 退出期间不触发重连风暴；活跃会话前调用 `ensure_connected()` 并防并发重连。
- **WebSocket 令牌鉴权**：公网必须匹配 `/ws/<LUNA_WS_TOKEN>`，且使用 `hmac.compare_digest` 防时序攻击。

## 6. 断电自愈与未打补丁固件的运行时防 OTA（`scripts/speaker_setup.sh`）

- **实机踩坑**：OH2P 内置 BusyBox `v1.27.2` **没有 `nohup`**，且仅支持 `mount -o bind`（不支持 `--bind`）。同时部分补丁 ROM 的 `/etc/rc.local` 执行 `/data/xiaoai-plus/boot.sh` 而非 `/data/init.sh`，且 `/bin/ota` 未被 squashfs 补丁替换、`/etc/crontabs/root` 凌晨 3 点仍有 `* 3 * * * /bin/ota slient`。
- **解法**：
  1. 双入口同时落盘（`/data/xiaoai-plus/boot.sh` + `/data/init.sh` 代理跳转），使用 `( /bin/sh "$BOOT_SCRIPT" </dev/null >/dev/null 2>&1 ) &` 后台脱钩；
  2. 每次开机自动锁定 `boot0`，并在 `/bin/ota` 未打补丁时通过 `mount -o bind` 接管 `/bin/ota`、`/bin/flash.sh` 与过滤后的 `/etc/crontabs/root`，再发 `killall -HUP crond` 立即生效；
  3. 守护进程等待默认路由最多 60s，客户端掉线/崩溃 5s 后自动重拉，RAM 日志 `/tmp/open_xiaoai_client.log` 限 64KB 轮转且守护脚本本身不打印 Token URL。

## 7. 云端联网检索心跳看门狗与断线容错（`xiaozhi/event.py`）

- **联网检索不误超时**：云端下发 `% web_search...` 心跳包时触发 `on_search_progress` 续期回复看门狗（受总上限 `REPLY_TOTAL_TIMEOUT_S` 约束）；若后续直接下发正文音频而跳过 `tts:start`，`XiaoZhi._handle_tts_message()` 会自动补拉进 `SPEAKING` 态，避免丢声。
- **重连不撞车**：`WebsocketProtocol.ensure_connected()` 用锁序列化并发重连，旧 WS 的 `finally` 不会误清掉新 WS；任何云端断线或音箱断开都会复位会话并安全退回 `1ch` 待机。
