# VAD / KWS 模型文件说明

由于 `.onnx` / `.model` 等二进制模型体积较大，本仓库不直接提交这些文件（仅保留可自定义编辑的 `keywords.txt`）。

## 下载方式

1. 前往上游 [Open-XiaoAI Releases (`vad-kws-models`)](https://github.com/idootop/open-xiaoai/releases/tag/vad-kws-models) 下载 VAD + KWS 模型压缩包；
2. 解压后，确保 `xiaozhi/models/` 目录下包含以下文件：
   - `encoder.onnx`
   - `decoder.onnx`
   - `joiner.onnx`
   - `tokens.txt`
   - `bpe.model`
   - `silero_vad.onnx`
   - `keywords.txt`（仓库已内置，可按需增减唤醒词）
3. 运行预检脚本确认全部就绪：

```bash
python scripts/doctor.py
```
