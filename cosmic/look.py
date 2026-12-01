"""Helpers for looking at raw shots. No statistics are decided here; these only load and draw."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import rustworkx as rx

ROOT = Path(__file__).resolve().parent


def stream(job_id: str) -> np.ndarray:
    """All copies of a stare job merged shot by shot into one time-ordered array (shots, qubits)."""
    z = np.load(ROOT / "raw" / f"{job_id}.npz")
    names = sorted(z.files, key=lambda s: int(s.split("_")[0][3:]))
    first = z[names[0]]
    out = np.empty((first.shape[0] * len(names), first.shape[1]), np.uint8)
    for i, name in enumerate(names):
        out[i:: len(names)] = z[name]
    return out


def chunk_seconds(job_id: str) -> float:
    """Wall time of the job's single execution chunk, parsed from the saved metadata."""
    import datetime  # noqa: F401  (used by eval of the repr below)
    import re

    text = json.loads((ROOT / "raw" / f"{job_id}.json").read_text())["result_metadata"]["executor"]
    stamps = re.findall(r"datetime\.datetime\(([^)]*?), tzinfo", text)
    to_s = lambda s: (lambda p: p[3] * 3600 + p[4] * 60 + p[5] + (p[6] if len(p) > 6 else 0) / 1e6)([int(v) for v in s.split(",")])
    return to_s(stamps[1]) - to_s(stamps[0])


def chip(name: str = "fez"):
    """Edges, hop-distance matrix and a 2D layout for drawing."""
    info = json.loads((ROOT / f"{name}_map.json").read_text())
    edges = [tuple(e) for e in info["edges"]]
    n = 1 + max(max(e) for e in edges)
    g = rx.PyGraph()
    g.add_nodes_from(range(n))
    g.add_edges_from_no_data(edges)
    dist = np.asarray(rx.distance_matrix(g)).astype(int)
    pos = rx.spring_layout(g, seed=7, num_iter=400)
    return info, edges, dist, np.array([pos[i] for i in range(n)])


def draw_chip(ax, values, title, cmap="RdBu_r", vmin=None, vmax=None, name="fez"):
    _, edges, _, pos = chip(name)
    for a, b in edges:
        ax.plot([pos[a, 0], pos[b, 0]], [pos[a, 1], pos[b, 1]], color="0.75", lw=0.8, zorder=1)
    sc = ax.scatter(pos[:, 0], pos[:, 1], c=values, cmap=cmap, s=85, vmin=vmin, vmax=vmax, zorder=2)
    for q in range(len(pos)):
        ax.text(pos[q, 0], pos[q, 1], str(q), fontsize=5, ha="center", va="center", zorder=3)
    ax.set_title(title)
    ax.axis("off")
    return sc
