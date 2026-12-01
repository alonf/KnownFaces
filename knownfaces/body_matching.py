"""Home-only extraction and comparison of clothes-changing CAL descriptors."""

import os
from functools import lru_cache
from pathlib import Path
from threading import Lock

import cv2
import numpy as np
from PIL import Image

from .models import verified

VERSION = "cal-ltcc-ef15ec2e"
MODEL_SHA = "ef15ec2e61285f9321dd01557734f6f2bdc0f98d3b68b344cd3c168725a9571b"
_lock = Lock()


@lru_cache(maxsize=1)
def network(path):
    verified(path, MODEL_SHA)
    return cv2.dnn.readNetFromONNX(str(path))


def overlaps(a, b):
    x, y, w, h = a
    u, v, s, t = b
    area = max(0, min(x + w, u + s) - max(x, u)) * max(0, min(y + h, v + t) - max(y, v))
    return area / min(w * h, s * t)


def extract(image, box, others):
    x, y, w, h = box
    if w < 32 or h < 80 or not 1.25 <= h / w <= 4.5:
        return None, "Too little visible body"
    if any(overlaps(box, other) > 0.25 for other in others):
        return None, "Overlapping people"
    crop = image.crop((x, y, x + w, y + h)).resize(
        (192, 384), Image.Resampling.BILINEAR
    )
    rgb = np.asarray(crop, dtype=np.float32) / 255
    if rgb.std(axis=(0, 1)).mean() < 0.06 or rgb.mean() < 0.065:
        return None, "Insufficient light or contrast"
    path = Path(os.environ.get("KF_DATA", "data")) / "models" / "cal-ltcc.onnx"
    if not path.is_file():
        return None, "Body model unavailable"
    tensor = (rgb - np.array([0.485, 0.456, 0.406], np.float32)) / np.array(
        [0.229, 0.224, 0.225], np.float32
    )
    tensor = tensor.transpose(2, 0, 1)[None]
    try:
        with _lock:
            net = network(path)
            net.setInput(np.ascontiguousarray(tensor))
            result = net.forward().ravel().copy()
            net.setInput(np.ascontiguousarray(tensor[:, :, :, ::-1]))
            result += net.forward().ravel()
    except (OSError, RuntimeError, cv2.error):
        return None, "Body model unavailable"
    norm = np.linalg.norm(result)
    if not np.isfinite(norm) or norm <= 0 or result.size != 4096:
        return None, "Body model unavailable"
    return result / norm, None


def candidate(vector, rows):
    scores = {}
    for person, name, sample, snapshot, target in rows:
        score = float(vector @ np.frombuffer(sample, np.float32))
        if np.isfinite(score):
            scores.setdefault((person, name), []).append((snapshot, target, score))
    ranked = sorted(
        ((max(s for _, _, s in refs), identity) for identity, refs in scores.items()),
        reverse=True,
    )
    if not ranked:
        return None
    best, (person, name) = ranked[0]
    runner = ranked[1][0] if len(ranked) > 1 else -1
    # Each surviving example must independently clear both original cutoffs.
    evidence = [
        ref
        for ref in scores[(person, name)]
        if ref[2] >= 0.90 and ref[2] - runner >= 0.10
    ]
    if not evidence:
        return None
    return dict(
        personId=person, name=name, similarity=round(best, 4), modality="body"
    ), evidence
