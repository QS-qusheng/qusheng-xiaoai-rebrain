# 小I音响 · Qusheng XiaoAI Rebrain

> 曲生（Reed Wang）的个人开源记录：把一台小米智能音箱 Pro（型号 OH2P）刷开，换上大模型大脑，让它不再只会「小爱同学」。

刷机本身用的是上游大佬们的开源项目（见下「上游引用」），本项目**没有改动小爱音箱硬件**，聚焦于刷机之后的**纯软件深度调教**——系统性解决远场“耳聋”、播报期插话、音量按键紫白灯频闪、原厂小爱（豆包）与自定义 AI 双双抢答、断电重启掉线与固件自动更新隐患，并提供可插拔接口与开箱即用的开源工程结构。

## 现在做到哪了（v1.0.0）

- [x] OH2P（固件 1.62.41）刷机完成，原厂小爱仍可正常应答
- [x] 刷前四分区（`boot0`/`boot1`/`system0`/`system1`）双读备份，哈希一致才动手
- [x] 音箱经纯 Python 云端桥接通大模型对话与全双工插话
- [x] 桥接代码整理入仓（免 Rust 编译、零硬编码设备 ID/密钥、32 项自动化回归测试全绿）
- [x] 完整刷机/部署/调教出版文档与音箱端断电自愈 + 防 OTA 加固脚本（`scripts/speaker_setup.sh`）

## 上游引用（刷机用的是谁的）

刷机与音箱端客户端来自这些开源项目，本仓库不收录其代码，请到原仓库获取并遵循其许可证：

- [rolazd/xiaoai-doubao](https://github.com/rolazd/xiaoai-doubao) —— 本次实机采用的同版本（1.62.41）补丁路线
- [cxjava/open-xiaoai](https://github.com/cxjava/open-xiaoai) —— 音箱端 client / 服务端桥接的参考实现（MIT）
- [idootop/open-xiaoai](https://github.com/idootop/open-xiaoai) —— Open-XiaoAI 的早期项目（已归档，作历史参考）
- [78/xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) 与 [Huang-junsen/py-xiaozhi](https://github.com/Huang-junsen/py-xiaozhi) —— 小智 AI 通信协议与 Python 客户端基础
- [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 与 Silero VAD —— 本地关键词唤醒与语音活动检测
- **xiaoai-plus** 与 **OwnDing/open-xiaoai** —— 线性子带回声消除（`SubbandAec`）与远场 `KwsAgc` 调参思路参考

## 核心架构

```mermaid
flowchart LR
    subgraph Speaker["小爱音箱 Pro (OH2P / LX06)"]
        MIC["4ch/1ch noop 录音"]
        SPK["aplay 24kHz 播放"]
        LED["AW21036 12-LED 灯环 / ubus"]
        RUST["上游 Rust client + speaker_setup.sh 守护"]
    end

    subgraph Server["qusheng-xiaoai-rebrain (纯 Python · 端口 4399)"]
        WS["open_xiaoai_server.py\nWebSocket + Token 鉴权"]
        AUDIO["音频链路\nKwsAgc(+24dB) + SubbandAec\nSilero VAD + 无损预缓冲"]
        ARB["仲裁层\nEventManager 状态机\nLUNA_LED_V4 + 残留播报压制"]
        CORE["可插拔接口\nVoiceProvider / HardwareBridge\nLedDriver / SmartHomeCapability"]
    end

    CLOUD["小智 AI / 自建大模型\n(wss://.../v1/)"]

    MIC --> RUST
    RUST <-->|"WS /ws/&lt;LUNA_WS_TOKEN&gt;"| WS
    RUST --> SPK
    RUST --> LED
    WS <--> AUDIO
    AUDIO <--> ARB
    ARB <--> CORE
    CORE <--> CLOUD
```

## 上游刷机方案 vs 本项目纯软件调教

| 痛点 | 仅用上游默认演示时的常见现象 | 本项目的纯软件调教（不改硬件） |
| :--- | :--- | :--- |
| **远场“耳聋” / 叫不醒** | 音箱原生 1ch 弱麦信号直接进 KWS，远场识别率差 | `KwsAgc`（`target_rms=0.0562`，最高 `+24 dB` / `15.85x` 平滑增益）仅作用于本地 KWS；活跃期切 `4ch 16-bit noop`（`mic=ch2, ref=ch3, uplink_gain=4.0`）；支持借力原厂硬件 AEC 的 `xiaoai_takeover` 双通道唤醒（共享 `1.5s` 防抖） |
| **播报期间无法自然插话** | TTS 播放时喇叭回声淹没麦信号，只能等说完 | 引入线性子带回声消除 `SubbandAec`（`256-FFT / 128-hop / 8 taps`），消除 `ch3` 硬件回采后保留近端人声；`on_playback_reset()` 热保留收敛，配合 `MyStream` 无损连续采音与预缓冲 |
| **音量 `+/-` 紫白灯频闪 & 静音灯冲突** | 原厂 `ledd` 与自定义动画争抢控制权；按音量键紫白闪烁、静音红灯被盖 | 单所有者仲裁器 **`LUNA_LED_V4`**（`xiaozhi/bridges/oh2p_led.py`）：三态紫粉灯效（呼吸/彗星/波纹），**每帧写前**检测硬件音量条（`current id 14/15`）与物理静音（`/tmp/mipns/mute`），触发后**先清零 `$BUF` 再 `sleepmode=0` 让路**，防抖 `0.65s`；`kill_tree()` 清理子进程树 |
| **小爱（豆包）与露娜同时听、同时说话** | 抢占指令只短暂停麦，原厂 ASR 尾包数秒后仍触发回复 | 抢占时拉长 `pnshelper event:7` 闭麦保持至 `0.30s` 并补 `mphelper pause`；`_epoch + asyncio.Lock` 串行化抢占与让路；露娜活跃期主动压制原厂残留 `is_final` 指令（`0.6s` 补打一次）和意外 `playing` 事件 |
| **断电重启掉线 & 固件悄悄升级** | 未配开机自启重启即失联；部分 ROM `/bin/ota` 未打补丁、凌晨 3 点有定时更新 | 新增 `scripts/speaker_setup.sh`：兼容 `/data/xiaoai-plus/boot.sh` 与 `/data/init.sh` 双启动入口，内置开机 60s 等网 + 断线 5s 自动拉起守护（适配 BusyBox 无 `nohup`），锁定 `boot0`，并用 `mount -o bind` 运行时拦截 `/bin/ota`、`/bin/flash.sh` 与 crontab 定时任务（立即 `HUP` 刷新 `crond`） |
| **部署与二次开发门槛** | 示例依赖 Rust/maturin 编译，配置与个人设备 ID 耦合 | **纯 Python 服务端（免 Rust 编译）**；零依赖 `.env` 加载；动态设备 ID 落盘 `.luna_device.json`；`Token` 鉴权 + `scripts/doctor.py` 预检；抽象 `VoiceProvider` / `HardwareBridge` / `LedDriver` / `SmartHomeCapability`；附 **32 项自动化回归测试** |

## 复现要点与文档导航

1. **准备**：一根能传数据的 USB-A 转 Type-C 线（纯充电线不行）、音箱原装 12V 电源、一台电脑。OH2P 走底部 Type-C 口，无需拆壳。
2. **先备份，后刷机**：没备份不刷。原机四分区双读、哈希对上，才写补丁；写完读回校验一致才重启。
3. **抓开机窗口**：难点是上电后约两秒的 USB 窗口。电脑端先把轮询跑起来，再插电源上电，命中窗口立刻接管。
4. **版本对版**：补丁必须和固件版本对上（如实机 `1.62.41`），刷后务必启用防 OTA 拦截。
5. **风险自担**：刷机有变砖风险，动手前想清楚退路（备份就是退路）。

完整文档：
- [**完整刷机、加固与部署教程（`docs/FLASHING_AND_DEPLOY.md`）**](docs/FLASHING_AND_DEPLOY.md)
- [**纯软件调教技术深挖（`docs/TUNING_DEEP_DIVE.md`）**](docs/TUNING_DEEP_DIVE.md)
- [**代码结构地图（`PROJECT_MAP.md`）**](PROJECT_MAP.md)
- [**模型下载说明（`xiaozhi/models/README.md`）**](xiaozhi/models/README.md)

## 5 分钟快速开始（服务端）

> 如果你的音箱尚未刷机或尚未安装 Rust `client`，请先完成 [**docs/FLASHING_AND_DEPLOY.md**](docs/FLASHING_AND_DEPLOY.md) 第一、二部分。

```bash
# 1. 克隆仓库
git clone https://github.com/QS-qusheng/qusheng-xiaoai-rebrain.git
cd qusheng-xiaoai-rebrain

# 2. 创建虚拟环境并安装纯 Python 依赖（无需 Rust 编译）
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 3. 下载 VAD/KWS 模型到 xiaozhi/models/（见 xiaozhi/models/README.md）
#    https://github.com/idootop/open-xiaoai/releases/tag/vad-kws-models

# 4. 配置环境变量
cp .env.example .env
# 生成并填入 LUNA_WS_TOKEN（公网必设！）：
python -c "import secrets; print(secrets.token_urlsafe(24))"

# 5. 运行环境自检
python scripts/doctor.py

# 6. 启动服务（.env 中的 CLI=1 会自动生效）
python main.py
```

> **自定义唤醒词**：编辑 `config.py` 中的 `APP_CONFIG["wakeup"]["keywords"]`，然后运行 `python xiaozhi/services/audio/kws/keywords.py` 重新生成 `xiaozhi/models/keywords.txt`（需已下载 `tokens.txt` 和 `bpe.model`）。
>
> **音箱端加固**：SSH 上音箱运行 [`scripts/speaker_setup.sh`](scripts/speaker_setup.sh)（详见 [docs/FLASHING_AND_DEPLOY.md](docs/FLASHING_AND_DEPLOY.md) 第二部分），一次搞定开机自启、断电自愈、`boot0` 锁定与防 OTA 拦截。

## 接入你自己的 AI（二次开发）

服务端已通过 [`xiaozhi/core/interfaces.py`](xiaozhi/core/interfaces.py) 将硬件、AEC、灯环、状态机与云端大模型解耦。实现 `VoiceProvider` 并注册到 `register_voice_provider()`，在 `.env` 里设置 `LUNA_PROVIDER` 即可热插拔替换：

```python
from xiaozhi.core.interfaces import VoiceProvider
from xiaozhi.providers import register_voice_provider

class MyCustomProvider(VoiceProvider):
    def is_audio_channel_opened(self) -> bool: ...
    async def open_audio_channel(self) -> None: ...
    async def ensure_connected(self) -> bool: ...
    async def close_audio_channel(self) -> None: ...
    async def send_audio(self, frames: list[bytes]) -> None: ...
    async def send_start_listening(self, mode) -> None: ...
    async def send_stop_listening(self) -> None: ...
    async def send_abort_speaking(self, reason=None) -> None: ...

register_voice_provider("my_ai", MyCustomProvider)
```

## 运行测试与检查

```bash
# 运行全部 32 项回归测试（纯离线仿真，无需真机与公网）
python -m unittest discover -s tests -p "test_*.py" -v

# CI 风格环境检查（跳过本地大模型文件与生产 Token 校验）
python scripts/doctor.py --ci
```

## 关于作者与许可

曲生（Reed Wang），「曲生的未完成计划」。这个仓库是其中一个未完成计划的完成过程。

- 本项目为非官方开源研究项目，与小米集团及其关联方无隶属关系；涉及的商标、固件与云服务权利归各自权利方所有。
- 公网部署**务必**设置强随机 `LUNA_WS_TOKEN`，因为音箱端协议包含远程执行脚本能力；分享音箱端日志（`/tmp/open_xiaoai_client.log`）前请先脱敏其中的 WebSocket 连接地址。
- 采用 [MIT License](LICENSE) 开源。
