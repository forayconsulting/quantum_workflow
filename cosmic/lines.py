"""Periodic lines in per-qubit failed-flip rates. Fixed recipe used by the confirming test in notebook entry 10."""

import numpy as np

import look


def line_scan(job_id: str, lo: float = 3.0, hi: float = 60.0, overhead_s: float = 0.0):
    """Return (freqs, summed normalised power, per-qubit power over own median). 1 ms bins, first second dropped.

    overhead_s is the fixed non-shot time in the job chunk. 0 gives the naive time axis used in entry 10.
    """
    x = look.stream(job_id)
    period = (look.chunk_seconds(job_id) - overhead_s) / len(x)
    err = (x[:-1] == x[1:]).astype(np.float32)
    w = int(1e-3 / period)
    n = len(err) // w
    r = err[: n * w].reshape(n, w, x.shape[1]).mean(1)[int(1.0 / (w * period)) :]
    r = r - r.mean(0)
    f = np.fft.rfftfreq(len(r), w * period)
    p = np.abs(np.fft.rfft(r * np.hanning(len(r))[:, None], axis=0)) ** 2
    band = (f > lo) & (f < hi)
    rel = p / np.median(p[band], 0)
    return f, np.where(band, rel.sum(1), 0.0), rel
