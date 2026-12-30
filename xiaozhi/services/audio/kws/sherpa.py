import numpy as np
import sherpa_onnx

from xiaozhi.utils.file import get_model_file_path


class KwsAgc:
    """RMS automatic gain control ported from xiaoai-plus (OH2P far-field tuning).

    Applies up to 15.85x (+24 dB) smoothing gain ONLY on the local KWS input stream;
    the raw microphone PCM uploaded to the cloud is untouched.
    """

    def __init__(self, target_rms: float = 0.0562, max_gain: float = 15.85):
        self.target_rms = target_rms
        self.max_gain = max_gain
        self.envelope = 0.0
        self.gain = 1.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        if samples.size == 0:
            return samples
        out = samples.copy()
        for offset in range(0, out.size, 160):
            chunk = out[offset : offset + 160]
            energy = float(np.mean(chunk * chunk))
            self.envelope = 0.9 * self.envelope + 0.1 * energy
            rms = max(float(np.sqrt(self.envelope)), 1e-6)
            desired = min(max(self.target_rms / rms, 1.0), self.max_gain)
            self.gain = 0.9 * self.gain + 0.1 * desired
            out[offset : offset + 160] = np.clip(chunk * self.gain, -1.0, 1.0)
        return out


class _SherpaOnnx:
    def start(self):
        self.agc = KwsAgc()
        self.keyword_spotter = sherpa_onnx.KeywordSpotter(
            provider="cpu",
            num_threads=2,
            max_active_paths=8,
            keywords_score=2.8,
            keywords_threshold=0.12,
            num_trailing_blanks=0,
            keywords_file=get_model_file_path("keywords.txt"),
            tokens=get_model_file_path("tokens.txt"),
            encoder=get_model_file_path("encoder.onnx"),
            decoder=get_model_file_path("decoder.onnx"),
            joiner=get_model_file_path("joiner.onnx"),
        )
        self.stream = self.keyword_spotter.create_stream()

    def kws(self, frames):
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        boosted = self.agc.process(samples)
        self.stream.accept_waveform(16000, boosted)
        while self.keyword_spotter.is_ready(self.stream):
            self.keyword_spotter.decode_stream(self.stream)
            result = self.keyword_spotter.get_result(self.stream)
            if result:
                self.keyword_spotter.reset_stream(self.stream)
                return result.lower()


SherpaOnnx = _SherpaOnnx()
