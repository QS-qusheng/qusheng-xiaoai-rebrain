# PROJECT_MAP.md — 小I音响 · Qusheng XiaoAI Rebrain

供人类开发者与 AI Agent 在 10 秒内定位核心入口、音频链路、硬件仲裁与测试命令。

## 入口与配置
- `main.py` — 启动入口（先 `import config` 加载 `.env`，再启动 `XiaoAI` 与 `XiaoZhi`）。
- `config.py` — 零依赖 `.env` 加载器、`APP_CONFIG`（唤醒词、VAD、4ch Barge-in 参数、小智端点）、向后兼容导出。
- `.env.example` — 环境变量模板（含 `LUNA_WS_TOKEN` 鉴权说明；运行时动态 `DEVICE_ID` / `VERIFICATION_CODE` 落盘 `.luna_device.json`）。

## 通信与音频链路
- `open_xiaoai_server.py` — 异步 WebSocket 服务端（默认 `0.0.0.0:4399`、`hmac.compare_digest` Token 鉴权、1ch/4ch 动态切换、`on_connect`/`on_disconnect` 回调）。
- `xiaozhi/services/audio/kws/sherpa.py` — `KwsAgc`（最高 `+24 dB` 平滑增益，仅作用于本地 KWS）+ `SherpaOnnx` 唤醒词检测。
- `xiaozhi/services/audio/kws/keywords.py` — 从 `APP_CONFIG["wakeup"]["keywords"]` 生成 `xiaozhi/models/keywords.txt`。
- `xiaozhi/services/audio/aec_subband.py` — NumPy 线性子带回声消除 `SubbandAec`（`256-FFT / 128-hop / 8 taps`，支持 `on_playback_reset()` 热保留收敛）。
- `xiaozhi/services/audio/vad/` — Silero VAD（惰性加载 `.onnx`）+ `barge_in` / `wait_speech` 无缝衔接与滚动预缓冲。
- `xiaozhi/services/audio/stream.py` / `codec.py` — 音频流与 Opus 编解码（支持连续无损采音）。

## 硬件仲裁与状态机
- `xiaozhi/bridges/oh2p_led.py` — **`LUNA_LED_V4`** 单所有者 AW21036 12-LED 灯环仲裁器（每帧检查音量条 `L=14/15` 与静音 `/tmp/mipns/mute`、先清零 `$BUF` 再让路、`0.65s` 防抖、`kill_tree()`、`_epoch + asyncio.Lock` 串行化抢占/让路、残留原厂播报压制 `suppress_native_xiaoai_playback()`）。
- `xiaozhi/bridges/open_xiaoai_bridge.py` — 默认 OH2P `HardwareBridge` 实现。
- `xiaozhi/services/speaker.py` — 音箱 `ubus` 封装（已修复 `set_mic` 方向与 `shlex.quote` 转义）。
- `xiaozhi/event.py` — 会话状态机（唤醒防抖、插话打断、检索心跳看门狗、断线安全回退 `1ch`）。
- `xiaozhi/xiaoai.py` — 音箱事件解析、硬件 AEC `xiaoai_takeover` 双通道唤醒、活跃期残留指令/播报压制。
- `xiaozhi/xiaozhi.py` — 应用主循环、协议回调与设备状态调度。

## 可插拔扩展接口
- `xiaozhi/core/interfaces.py` — `VoiceProvider`、`LedDriver`、`HardwareBridge` 抽象基类。
- `xiaozhi/providers/` — 语音大模型提供方注册表（默认 `xiaozhi`）。
- `xiaozhi/capabilities/smart_home.py` — 米家语音指令能力封装（`ask_xiaoai`）。

## 脚本、部署与文档
- `scripts/doctor.py` — 一键环境/依赖/模型/Token 预检（支持 `--ci`）。
- `scripts/speaker_setup.sh` — 音箱端一键加固（`boot0` 锁定、双启动入口 `/data/xiaoai-plus/boot.sh` + `/data/init.sh`、BusyBox 60s 等网 + 5s 断线守护、运行时 `mount -o bind` 防 OTA 拦截 + `crond` 重载）。
- `deploy/open-xiaoai-luna.service.example` — Linux `systemd` 常驻模板。
- `docs/FLASHING_AND_DEPLOY.md` — 刷机、加固、服务端部署与排障全教程。
- `docs/TUNING_DEEP_DIVE.md` — 不改硬件的纯软件调教原理解析。

## 验证命令
- 全量离线单测：`python -m unittest discover -s tests -p "test_*.py" -v`（32/32 PASS）
- CI 环境自检：`python scripts/doctor.py --ci`
