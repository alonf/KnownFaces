"""Person proposals in pixels of the orientation-corrected RGB original."""

from dataclasses import replace
from functools import lru_cache
from io import BytesIO
from threading import Lock

import cv2
import numpy as np

from .models import DIRECTORY, PERSON_MODEL, verified

SIZE = 640
CONFIDENCE = 0.35
NMS_IOU = 0.5
_lock = Lock()


@lru_cache(maxsize=1)
def network():
    name, (_, digest) = PERSON_MODEL
    path = DIRECTORY / name
    verified(path, digest)
    return cv2.dnn.readNetFromONNX(str(path))


@lru_cache(maxsize=1)
def anchors():
    grids, strides = [], []
    for stride in (8, 16, 32):
        side = SIZE // stride
        y, x = np.indices((side, side), dtype=np.float32)
        grids.append(np.column_stack((x.ravel(), y.ravel())))
        strides.append(np.full((side * side, 1), stride, np.float32))
    return np.concatenate(grids), np.concatenate(strides)


def decode(rows, width, height, sx, sy):
    grid, strides = anchors()
    if rows.shape != (len(grid), 85):
        raise ValueError("Unexpected person detector output shape")
    # COCO class zero is person. Require it to win against the other classes.
    scores = rows[:, 4] * rows[:, 5]
    keep = (scores > CONFIDENCE) & (rows[:, 5:].argmax(axis=1) == 0)
    centers = (rows[keep, :2] + grid[keep]) * strides[keep]
    sizes = np.exp(rows[keep, 2:4]) * strides[keep]
    scale = np.array([sx, sy])
    starts = np.maximum(0, np.floor((centers - sizes / 2) / scale))
    ends = np.minimum([width, height], np.ceil((centers + sizes / 2) / scale))
    valid = (ends > starts).all(axis=1)
    boxes = np.column_stack((starts, ends - starts))[valid].astype(int).tolist()
    indices = cv2.dnn.NMSBoxes(boxes, scores[keep][valid].tolist(), CONFIDENCE, NMS_IOU)
    return [boxes[i] for i in np.asarray(indices).ravel()]


def body_boxes(image):
    w, h = image.size
    ratio = SIZE / max(w, h)
    rw, rh = max(1, int(w * ratio)), max(1, int(h * ratio))
    padded = np.full((SIZE, SIZE, 3), 114, np.uint8)
    padded[:rh, :rw] = cv2.resize(np.asarray(image), (rw, rh))
    blob = cv2.dnn.blobFromImage(padded)
    with _lock:
        net = network()
        net.setInput(blob)
        rows = net.forward()[0]
    return decode(rows, w, h, rw / w, rh / h)


def within_people(faces, regions, threshold):
    """Keep a weakly detected face only where a person region supports it."""
    return [
        face
        for face in faces
        if face.score >= threshold or any(contains(box, face.box) for box in regions)
    ]


def regional_faces(image, regions, full_faces, inspect):
    """Search up to four person regions that still lack a clear face."""
    faces = list(full_faces)
    windows = []
    for box in regions:
        x, y, w, h = box
        if any(contains(box, face.box) and face.clear for face in faces):
            continue
        px, py = max(8, w // 8), max(8, h // 8)
        left, top = max(0, x - px), max(0, y - py)
        right, bottom = min(image.width, x + w + px), min(image.height, y + h + py)
        width, height = right - left, bottom - top
        window = [left, top, width, height]
        if min(width, height) < 32 or max(width, height) >= max(image.size) * 0.85:
            continue
        if any(
            iou(window, prior) > 0.8
            and px0 <= x
            and py0 <= y
            and x + w <= px0 + pw
            and y + h <= py0 + ph
            for prior, (px0, py0, pw, ph) in windows
        ):
            continue
        windows.append((window, box))
        data = BytesIO()
        image.crop((left, top, right, bottom)).save(data, "JPEG", quality=92)
        _, found = inspect(data.getvalue())
        for face in found:
            fx, fy, fw, fh = face.box
            projected = [left + fx, top + fy, fw, fh]
            if contains(box, projected):
                merge_region_face(faces, replace(face, box=projected))
        if len(windows) >= 4:
            break
    return faces


def grade(face):
    """Rank a face as unusable, usable or clear."""
    return face.usable + face.clear


def merge_region_face(faces, candidate):
    duplicates = []
    for index, prior in enumerate(faces):
        # A tiny detection can sit inside its refined box with little IoU.
        if iou(prior.box, candidate.box) >= 0.4 or (
            grade(prior) != grade(candidate)
            and contains(prior.box, candidate.box)
            and contains(candidate.box, prior.box)
        ):
            # The earlier detection stays unless the retry found a better one.
            if grade(prior) >= grade(candidate):
                return
            duplicates.append(index)
    if len(duplicates) == 1:
        faces[duplicates[0]] = candidate
    else:
        # If multiple prior regions could be this face, preserve them for review.
        faces.append(candidate)


def contains(body, face):
    x, y, w, h = body
    fx, fy, fw, fh = face
    return x <= fx + fw / 2 < x + w and y <= fy + fh / 2 < y + h


def iou(first, second):
    x, y, w, h = first
    u, v, s, t = second
    overlap = max(0, min(x + w, u + s) - max(x, u)) * max(
        0, min(y + h, v + t) - max(y, v)
    )
    return overlap / (w * h + s * t - overlap)
