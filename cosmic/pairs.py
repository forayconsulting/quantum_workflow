"""Pair co-movement of failed-flip rates. One fixed recipe so the confirming run uses the same numbers."""

import numpy as np

import look


def fast_rates(job_id: str, bin_ms: float = 5.0, drop_s: float = 1.0, trend_s: float = 0.5) -> np.ndarray:
    """Standardised failed-flip rate per qubit in bins, first second dropped, slow trend removed."""
    x = look.stream(job_id)
    period = look.chunk_seconds(job_id) / len(x)
    err = (x[:-1] == x[1:]).astype(np.float32)
    w = int(bin_ms * 1e-3 / period)
    n = len(err) // w
    r = err[: n * w].reshape(n, w, x.shape[1]).mean(1)[int(drop_s / (w * period)) :]
    k = int(trend_s / (w * period))
    pad = np.pad(r, ((k // 2, k // 2), (0, 0)), mode="edge")
    f = r - np.stack([np.median(pad[i : i + k], 0) for i in range(len(r))])
    return (f - f.mean(0)) / (f.std(0) + 1e-9)


def corr(z: np.ndarray) -> np.ndarray:
    c = z.T @ z / len(z)
    np.fill_diagonal(c, 0)
    return c
