# 完整刷机与部署教程（OH2P / LX06）

> **重要说明**：小爱音箱底层的**刷机补丁固件与音箱端 Rust `client` 均来自上游大佬们的开源项目**：
> - [rolazd/xiaoai-doubao](https://github.com/rolazd/xiaoai-doubao) —— 本次实机（`1.62.41`）实际采用的补丁路线
> - [cxjava/open-xiaoai](https://github.com/cxjava/open-xiaoai) —— 音箱端 client / 服务端桥接的参考实现（MIT）
> - [idootop/open-xiaoai](https://github.com/idootop/open-xiaoai) —— Open-XiaoAI 早期项目（已归档，作历史参考）
>
> 本文第一、二部分梳理了刷机要点与加固流程以便群友一站式复现；第三部分开始部署本仓库 **`qusheng-xiaoai-rebrain`**（深度调教后的纯 Python 服务端）。
>
> **5 条铁律**：① USB-A 转 Type-C **数据线** + 原装 12V 电源；② **先四分区（`boot0`/`boot1`/`system0`/`system1`）双读备份、哈希一致再刷**；③ 抓上电后约 **2 秒 USB 窗口**（先跑轮询再插电）；④ **补丁必须与固件版本严格对版**（跨版本硬刷有变砖风险）；⑤ **风险自担，刷后勿点系统更新**。

---

## 第一部分：小爱音箱 Pro 刷机（基于上游 Open-XiaoAI）

> **仅限机型**：
> - **Xiaomi 智能音箱 Pro（OH2P）**：底部自带 Type-C 口，**无需拆机**
> - **小爱音箱 Pro（LX06）**：需拆机连接主板上的 Micro USB 调试口
>
> 其他型号请勿刷入！

### 1.1 准备物品

- 一根**支持数据传输**的 USB 线（不能是仅充电线）：
  - OH2P：Type-C 数据线
  - LX06：Micro USB 数据线（拆机参考上游 [docs/flash.md](https://github.com/idootop/open-xiaoai/blob/main/docs/flash.md)）
- 补丁固件 `root_patched.squashfs`：前往上游 [packages/client-patch](https://github.com/idootop/open-xiaoai/tree/main/packages/client-patch) 下载或自行构建
- Amlogic 刷机工具：
  - Windows：下载 [Amlogic Flash Tool](https://androidmtk.com/download-amlogic-flash-tool)，解压并重命名为 `Amlogic_Flash_Tool_v6.0.0`，先运行其中的 `AMLLogic driver installer.exe` 安装 USB 驱动
  - macOS：参考上游 [packages/flash-tool](https://github.com/idootop/open-xiaoai/tree/main/packages/flash-tool)

### 1.2 刷入补丁系统（以 Windows + Git Bash 为例）

1. 将数据线连接电脑与小爱音箱（暂勿插音箱电源）；
2. 打开 `Amlogic_Flash_Tool_v6.0.0/bin` 目录，右键打开 **Git Bash**；
3. 按顺序执行以下命令：

```bash
# 第 1 步：给音箱插上电源，立即在终端执行 identify（若未识别，快速重试或重新断电上电）
./update.exe identify
# 成功时会返回类似：This firmware version is 0-7-0-16-0-0-0-0

# 第 2 步：设置启动等待时长与启动分区为 boot0
./update.exe bulkcmd "setenv bootdelay 15"
./update.exe bulkcmd "setenv boot_part boot0"
./update.exe bulkcmd "saveenv"

# 第 3 步：刷入补丁固件到 system0（把路径换成你的实际文件路径）
./update.exe partition system0 root_patched.squashfs
```

4. 刷写成功后，拔掉数据线与电源，稍等重新插电开机。

### 1.3 验证 SSH 登录

补丁固件默认开启 SSH，默认密码为 `open-xiaoai`：

```bash
ssh -o HostKeyAlgorithms=+ssh-rsa root@<你的小爱音箱局域网IP>
```

> **如何随时切回原厂系统？**
> 小爱音箱 Pro 是双分区（`boot0`/`system0` 与 `boot1`/`system1`），我们只修改了 `system0`：
> ```bash
> # SSH 内执行（或通过刷机模式 ./update.exe bulkcmd 执行并 saveenv）
> fw_env -s boot_part boot1
> reboot
> ```

---

## 第二部分：在音箱上安装上游 Rust Client（含开机自启与防固件更新加固）

> **为什么断电重启后“你好露娜”可能会消失？**
> 1. **未安装或未正确配置 `/data/init.sh`**：如果之前只是手动拉起 `/data/open-xiaoai/client`，断电重启后 Rust 客户端不会自动启动（上游 `04-start.patch` 会在 `/etc/rc.local` 自动执行 `/data/init.sh`）；
> 2. **未锁定 `boot_part=boot0`**：双分区音箱若意外切回原厂 `boot1`，不仅没有 SSH 与自启，还会恢复小米官方 OTA 更新。
>
> 上游补丁固件已通过 `03-ota.patch` 在只读 squashfs 中屏蔽 `/bin/ota`、`/bin/flash.sh` 和 `/etc/init.d/wireless` 的自动升级流程，并通过 `04-start.patch` 挂载 `/data/init.sh` 实现开机自启。

SSH 登录小爱音箱后，先安装上游 Rust `client`，再用本仓库提供的 **`scripts/speaker_setup.sh`** 一键加固：

```bash
# 1. 创建目录并写入服务端地址（公网推荐带 Token）
mkdir -p /data/open-xiaoai
echo 'ws://<你的服务器IP或域名>:4399/ws/<你的LUNA_WS_TOKEN>' > /data/open-xiaoai/server.txt
# 仅限受信任局域网免鉴权测试（服务端需设 LUNA_ALLOW_NO_AUTH=1）：
# echo 'ws://192.168.x.x:4399' > /data/open-xiaoai/server.txt

# 2. 安装上游 Rust client（来源：idootop/open-xiaoai）
curl -sSfL https://gitee.com/idootop/artifacts/releases/download/open-xiaoai-client/init.sh | sh
```

### 一键加固：锁定 `boot0` + 防 OTA 校验 + 断电自愈守护 `/data/init.sh`

在本机仓库目录通过 SSH 推送执行（也可 `scp` 到音箱后 `sh /tmp/speaker_setup.sh "ws://..."`）：

```bash
ssh -o HostKeyAlgorithms=+ssh-rsa root@<你的小爱音箱局域网IP> \
  "sh -s 'ws://<你的服务器IP或域名>:4399/ws/<你的LUNA_WS_TOKEN>'" \
  < scripts/speaker_setup.sh
```

该脚本会幂等完成：
1. 写入 `/data/open-xiaoai/server.txt`；
2. 核对并锁定 `fw_env -s boot_part boot0`（防止断电回滚原厂 `boot1`）；
3. 核验 `/bin/ota` 中上游 `03-ota.patch`（`no upgrade`）防更新补丁是否生效，并写标记 `/data/open-xiaoai/ota_disabled.flag`；对于未在 squashfs 中打补丁的固件（例如部分仅开 SSH 的 ROM），自动启用 BusyBox `mount -o bind` 运行时拦截 `/bin/ota`、`/bin/flash.sh` 并过滤 `/etc/crontabs/root` 中的定时 OTA 任务；
4. 同时写入 `/data/xiaoai-plus/boot.sh` 与 `/data/init.sh`（兼容上游 `open-xiaoai` 与 `xiaoai-plus` 两种 `/etc/rc.local` 挂载入口），内置**开机等网（最多 60s）+ 缺失客户端自动补装 + 断线/崩溃 5 秒自动拉起 + 64KB RAM 日志轮转**，并使用 BusyBox 兼容后台拉起（不依赖 `nohup`）。

验证命令（在音箱 SSH 内执行）：

```bash
fw_env -g boot_part
ps | grep -E 'client|init.sh' | grep -v grep
tail -n 10 /tmp/open_xiaoai_client.log
```

> **日志脱敏提醒**：上游 Rust `client` 启动时会把完整 `ws://<HOST>:4399/ws/<TOKEN>` 写入 `/tmp/open_xiaoai_client.log`。往群里发日志排查时，**请务必先遮盖 `/ws/` 后面的令牌**！
>
> **安全提醒**：`open-xiaoai` 的 Rust `client` 默认具备接收服务端脚本指令的能力。只要服务监听在公网，**务必启用强随机 `LUNA_WS_TOKEN`**，切勿把音箱连向不明地址。

---

## 第三部分：部署本项目服务端（`open-xiaoai-luna`）

本项目服务端为**纯 Python 实现，不需要安装 Rust / Cargo / maturin**。

### 3.1 系统依赖

- Python `>= 3.10`（推荐 `3.12`）
- `libopus0`（Opus 音频编解码动态库）
- Linux 无声卡服务器如需安装 `pyaudio`，建议顺带安装 `libportaudio2 portaudio19-dev gcc`

Ubuntu / Debian 示例：

```bash
sudo apt-get update
sudo apt-get install -y python3-venv python3-pip libopus0 libportaudio2 portaudio19-dev gcc
```

### 3.2 拉取代码、安装依赖与模型

```bash
git clone https://github.com/QS-qusheng/qusheng-xiaoai-rebrain.git
cd qusheng-xiaoai-rebrain

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

下载模型文件：
- 从上游 [Open-XiaoAI Releases (`vad-kws-models`)](https://github.com/idootop/open-xiaoai/releases/tag/vad-kws-models) 下载压缩包；
- 解压到 `xiaozhi/models/`，确保包含 `encoder.onnx`、`decoder.onnx`、`joiner.onnx`、`tokens.txt`、`bpe.model`、`silero_vad.onnx`（仓库已内置 `keywords.txt`）。

### 3.3 配置 `.env` 并自检

```bash
cp .env.example .env
# 生成强随机 Token：
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

编辑 `.env`（至少确认以下项）：

```env
CLI=1
LUNA_WS_TOKEN=<上面生成的随机Token>
LUNA_PROVIDER=xiaozhi
LUNA_WAKEUP_TIMEOUT=20
XIAOZHI_OTA_URL=https://api.tenclass.net/xiaozhi/ota/
XIAOZHI_WEBSOCKET_URL=wss://api.tenclass.net/xiaozhi/v1/
```

运行预检脚本确认全部就绪：

```bash
python scripts/doctor.py
```

看到 `Doctor passed: environment looks good!` 即可启动。

### 3.4 方式 A：前台直接运行

```bash
python main.py
```

正常启动且音箱接入后，日志会依次出现：

```text
✅ 已启动: "0.0.0.0:4399" (已开启令牌鉴权)
✅ 已连接: ('<音箱IP>', <端口>)
🎙️ 音箱录音与播放通道已就绪
```

### 3.5 方式 B：云服务器 systemd 后台常驻（推荐）

```bash
sudo cp deploy/open-xiaoai-luna.service.example /etc/systemd/system/open-xiaoai-luna.service
# 按实际用户名与安装路径修改 User / WorkingDirectory / EnvironmentFile / ExecStart
sudo nano /etc/systemd/system/open-xiaoai-luna.service

sudo systemctl daemon-reload
sudo systemctl enable --now open-xiaoai-luna
sudo systemctl status open-xiaoai-luna
sudo journalctl -u open-xiaoai-luna -f
```

别忘了在云服务器安全组 / 防火墙放行 **TCP `4399`** 端口。

### 3.6 方式 C：Docker 运行

```bash
docker build -t open-xiaoai-luna .
docker run -d --name open-xiaoai-luna --restart unless-stopped \
  -p 4399:4399 \
  --env-file .env \
  -v $(pwd)/xiaozhi/models:/app/xiaozhi/models \
  open-xiaoai-luna
```

### 3.7 首次绑定小智 AI 设备

第一次唤醒并对话时，若未绑定过设备，音箱会播报验证码（日志与 `.luna_device.json` 中也会保存）。登录 [xiaozhi.me](https://xiaozhi.me/) 创建 Agent 并输入验证码完成绑定即可。如需重新生成设备 ID，删除本地 `.luna_device.json` 并确保 `.env` 中 `XIAOZHI_DEVICE_ID=` 为空后重启。

---

## 第四部分：高频问题排查

| 现象 | 排查与解决 |
| :--- | :--- |
| `./update.exe identify` 识别不到音箱 | 确认数据线能传数据（换线/换口）；确认已装 AMLogic USB 驱动；尝试断电后插电瞬间立刻重试命令 |
| 刷机后 SSH 连不上 | 检查 `boot_part` 是否为 `boot0` 且已 `saveenv`；确认电脑与音箱在同一局域网；确认加上了 `-o HostKeyAlgorithms=+ssh-rsa` |
| 服务端日志提示 `403` / 拒绝未授权连接 | 检查 `.env` 中 `LUNA_WS_TOKEN` 与音箱 `/data/open-xiaoai/server.txt` 中 `/ws/<TOKEN>` 是否完全一致 |
| 音箱显示已连接但喊“你好露娜”没反应 | 确认 `xiaozhi/models/` 下 7 个模型文件齐全（跑 `python scripts/doctor.py`）；确认 `.env` 中 `CLI=1`；查看日志是否有 `🔥 触发唤醒` |
| 想改用自建 `xiaozhi-esp32-server` | 修改 `.env` 中 `XIAOZHI_OTA_URL` 与 `XIAOZHI_WEBSOCKET_URL` 后重启服务 |
| 公网部署流量消耗 | 待机为 `1ch` 音频流，活跃对话期才按需切到 `4ch` 回采，大幅降低无谓上行流量 |
