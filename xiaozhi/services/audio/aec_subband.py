import numpy as np


class SubbandAec:
    """Vectorized NumPy linear subband acoustic echo canceller.

    Adapted from xiaoai-plus `src/audio/subband_aec.cpp` (MIT, originally ported from
    OwnDing/open-xiaoai `aec.py`). Subtracts OH2P hardware loopback reference (ch3) from
    one microphone channel without nonlinear residual suppression so near-end speech
    stays intact for barge-in detection and STT.
    """

    def __init__(
        self,
        n_fft: int = 256,
        hop: int = 128,
        taps: int = 8,
        tau_s: float = 1.0,
        solve_every: int = 4,
        sample_rate: int = 16000,
        ref_active_rms: float = 20.0,
        min_reduction_db: float = 6.0,
        converge_frames: int = 15,
        max_dt_frames: int = 150,
        max_low_red_frames: int = 50,
    ) -> None:
        self.n_fft = int(n_fft)
        self.hop = int(hop)
        self.taps = int(taps)
        self.solve_every = max(1, int(solve_every))
        self.sample_rate = int(sample_rate)
        self.bins = self.n_fft // 2 + 1
        self.lam = float(np.exp(-self.hop / (self.sample_rate * max(0.05, float(tau_s)))))
        self.ref_active_rms = float(ref_active_rms)
        self.min_reduction_db = float(min_reduction_db)
        self.converge_frames = int(converge_frames)
        self.max_dt_frames = int(max_dt_frames)
        self.max_low_red_frames = int(max_low_red_frames)

        idx = np.arange(self.n_fft, dtype=np.float64)
        self.window = np.sqrt(0.5 - 0.5 * np.cos(2.0 * np.pi * idx / self.n_fft))
        self.win_sq = self.window * self.window
        self._eye_taps = np.eye(self.taps, dtype=np.complex128)[None, :, :]
        self.reset()

    def _reset_filter_state(self) -> None:
        self.rxx = np.zeros((self.bins, self.taps, self.taps), dtype=np.complex128)
        self.rxx[:] = 1e-12 * self._eye_taps
        self.rxy = np.zeros((self.bins, self.taps), dtype=np.complex128)
        self.filt = np.zeros((self.bins, self.taps), dtype=np.complex128)
        self.hist = np.zeros((self.bins, self.taps), dtype=np.complex128)
        self.frames = 0
        self.mic_power = 0.0
        self.out_power = 0.0
        self.reduction_db = -1.0
        self.best_reduction_db = -1.0
        self.aec_converged = False
        self.dt_streak = 0
        self.low_red_streak = 0
        self.ref_active = False
        self.ref_clipped = False

    def reset(self) -> None:
        self._reset_filter_state()
        self.mic_buf = np.zeros(self.n_fft - self.hop, dtype=np.float64)
        self.ref_buf = np.zeros(self.n_fft - self.hop, dtype=np.float64)
        self.overlap = np.zeros(self.n_fft, dtype=np.float64)
        self.norm = np.zeros(self.n_fft, dtype=np.float64)
        self.out_pending = np.zeros(self.hop, dtype=np.float64)
        self.ref_active = False
        self.ref_clipped = False
        self.last_metrics = self._make_metrics(0.0, 0.0)

    def on_playback_reset(self) -> None:
        """Keep adaptive echo filter warm across aplay restarts while clearing transient talk/power state.

        On OH2P hardware, physical mic-speaker loopback delay is DMA-fixed (24 samples).
        Clearing only transient counters preserves instant post-barge-in convergence; any
        genuine acoustic/phase shift is still handled by bounded dt_streak / low_red_streak.
        """
        self.hist.fill(0)
        self.mic_power = 0.0
        self.out_power = 0.0
        self.reduction_db = -1.0
        self.dt_streak = 0
        self.low_red_streak = 0
        self.ref_active = False
        self.ref_clipped = False
        self.last_metrics = self._make_metrics(0.0, 0.0)

    def _make_metrics(self, cleaned_rms: float, ref_rms: float) -> dict:
        return {
            "ref_active": self.ref_active,
            "ref_clipped": self.ref_clipped,
            "ref_rms": round(ref_rms, 1),
            "reduction_db": round(self.reduction_db, 2),
            "best_reduction_db": round(self.best_reduction_db, 2),
            "cleaned_rms": round(cleaned_rms, 1),
            "converged_frames": self.frames,
            "aec_converged": self.aec_converged,
        }

    def _solve_all(self) -> None:
        # Solve (Rxx^T + reg * I) * w = Rxy for all frequency bins in one vectorized call.
        # Matches `a[i][j] = conj(r[i, j]) + reg * I` (since Rxx is Hermitian, Rxx^H == Rxx).
        traces = np.real(np.trace(self.rxx, axis1=1, axis2=2))
        reg = (traces / self.taps) * 1e-3 + 1e-12
        mat = np.conj(self.rxx) + reg[:, None, None] * self._eye_taps
        try:
            self.filt = np.linalg.solve(mat, self.rxy[..., None])[..., 0]
        except np.linalg.LinAlgError:
            # Fallback bin-by-bin only if a singular bin ever appears.
            for b in range(self.bins):
                try:
                    self.filt[b] = np.linalg.solve(mat[b], self.rxy[b])
                except np.linalg.LinAlgError:
                    pass

    def _process_frame(self, mic_frame: np.ndarray, ref_frame: np.ndarray) -> None:
        x_spec = np.fft.rfft(ref_frame * self.window)
        y_spec = np.fft.rfft(mic_frame * self.window)

        tail_ref = ref_frame[self.n_fft - self.hop :]
        ref_rms = float(np.sqrt(np.mean(tail_ref * tail_ref))) if tail_ref.size else 0.0
        self.ref_active = ref_rms >= self.ref_active_rms
        frame_clipped = bool(np.max(np.abs(tail_ref)) >= 32700.0) if tail_ref.size else False
        self.ref_clipped = frame_clipped

        # Shift reference delay history right by 1 tap.
        self.hist[:, 1:] = self.hist[:, :-1]
        self.hist[:, 0] = x_spec

        # Compute predicted echo using current filter before updating (protects double-talk).
        echo_spec = np.sum(self.filt * self.hist, axis=1)
        err_spec = y_spec - echo_spec

        # Bounded double-talk freeze: pause filter adaptation during near-end speech,
        # but unfreeze after max_dt_frames (~1.2s) so phase shifts after playback reset
        # cannot lock the filter permanently.
        y_pow = float(np.mean(np.abs(y_spec) ** 2))
        err_pow = float(np.mean(np.abs(err_spec) ** 2))
        raw_dt = self.aec_converged and y_pow > 1e-6 and (err_pow > 0.60 * y_pow)
        if self.ref_active and not frame_clipped and raw_dt:
            self.dt_streak += 1
        else:
            self.dt_streak = 0
        double_talk = raw_dt and (self.dt_streak <= self.max_dt_frames)

        if self.ref_active and not frame_clipped and not double_talk:
            one_minus = 1.0 - self.lam
            conj_h = np.conj(self.hist)
            self.rxx = self.lam * self.rxx + one_minus * (self.hist[:, :, None] * conj_h[:, None, :])
            self.rxy = self.lam * self.rxy + one_minus * (y_spec[:, None] * conj_h)
            if self.frames % self.solve_every == 0:
                self._solve_all()
            echo_spec = np.sum(self.filt * self.hist, axis=1)
            err_spec = y_spec - echo_spec
            self.frames += 1

        time_err = np.fft.irfft(err_spec, n=self.n_fft)
        self.overlap += time_err * self.window
        self.norm += self.win_sq

        out_hop = self.overlap[: self.hop] / np.maximum(self.norm[: self.hop], 1e-6)
        self.out_pending = np.concatenate((self.out_pending, out_hop))

        self.overlap[: self.n_fft - self.hop] = self.overlap[self.hop :]
        self.overlap[self.n_fft - self.hop :] = 0.0
        self.norm[: self.n_fft - self.hop] = self.norm[self.hop :]
        self.norm[self.n_fft - self.hop :] = 0.0

        if self.ref_active and not frame_clipped:
            mp = float(np.mean(mic_frame[: self.hop] ** 2))
            op = float(np.mean(out_hop * out_hop))
            self.mic_power = 0.95 * self.mic_power + 0.05 * mp
            self.out_power = 0.95 * self.out_power + 0.05 * op
            if self.mic_power > 0.0 and self.out_power > 0.0:
                self.reduction_db = float(10.0 * np.log10(self.mic_power / self.out_power))
                if self.frames >= self.converge_frames and self.reduction_db > self.best_reduction_db:
                    self.best_reduction_db = self.reduction_db
                if self.frames >= self.converge_frames and self.reduction_db >= self.min_reduction_db:
                    self.aec_converged = True
                # Auto-deconverge only outside active double-talk if echo cancellation stays
                # poor (<3dB for ~1.0s), so long double-talk won't falsely wipe the filter.
                if self.aec_converged and not double_talk and self.reduction_db < 3.0:
                    self.low_red_streak += 1
                    if self.low_red_streak >= self.max_low_red_frames:
                        self._reset_filter_state()
                else:
                    self.low_red_streak = 0
        elif frame_clipped:
            # Severe clipping breaks linear echo path modeling; revoke convergence immediately.
            self.aec_converged = False

    def process(self, mic_i16: np.ndarray, ref_i16: np.ndarray) -> tuple[np.ndarray, dict]:
        n = min(int(mic_i16.size), int(ref_i16.size))
        if n == 0:
            return np.empty(0, dtype=np.int16), dict(self.last_metrics)

        mic_f = mic_i16[:n].astype(np.float64, copy=False)
        ref_f = ref_i16[:n].astype(np.float64, copy=False)
        self.mic_buf = np.concatenate((self.mic_buf, mic_f))
        self.ref_buf = np.concatenate((self.ref_buf, ref_f))

        while self.mic_buf.size >= self.n_fft:
            self._process_frame(self.mic_buf[: self.n_fft], self.ref_buf[: self.n_fft])
            self.mic_buf = self.mic_buf[self.hop :]
            self.ref_buf = self.ref_buf[self.hop :]

        take = min(n, int(self.out_pending.size))
        out_f = np.zeros(n, dtype=np.float64)
        if take > 0:
            out_f[:take] = self.out_pending[:take]
            self.out_pending = self.out_pending[take:]

        cleaned_i16 = np.rint(np.clip(out_f, -32768.0, 32767.0)).astype(np.int16)
        cleaned_rms = float(np.sqrt(np.mean(out_f * out_f)))
        ref_rms = float(np.sqrt(np.mean(ref_f * ref_f)))
        self.last_metrics = self._make_metrics(cleaned_rms, ref_rms)
        return cleaned_i16, dict(self.last_metrics)
