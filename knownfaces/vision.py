import os
from dataclasses import dataclass
from io import BytesIO
from threading import Lock

import cv2
import numpy as np
from PIL import Image, UnidentifiedImageError

from .models import DIRECTORY, MODELS, verified

# Detect on the delivered pixels. Shrinking a 1280 or 1920 pixel camera still
# first removed most distant faces before the detector could see them.
FACE_FRAME_LIMIT = 1920
# A person region is enlarged toward this side so a small face reaches a size
# the detector was trained on. Alignment still reads the unscaled pixels.
REGION_SIDE = 640
REGION_ZOOM = 3.0
# Below this size or detector confidence an embedding mostly describes blur.
# Such a face is kept for review but is not compared or enrolled.
CLEAR_SIDE = 24
CLEAR_SCORE = 0.7
MAX_BYTES = 12 * 1024 * 1024
MODEL_VERSION = "yunet-2023mar+sface-2021dec/bgr-v1"


@dataclass
class Face:
    box: list[int]
    score: float
    vector: np.ndarray
    crop: bytes

    @property
    def usable(self) -> bool:
        return bool(
            min(self.box[2:]) >= 16
            and self.crop
            and np.isfinite(self.vector).all()
            and np.linalg.norm(self.vector) > 0
        )

    @property
    def clear(self) -> bool:
        return bool(
            self.usable
            and min(self.box[2:]) >= CLEAR_SIDE
            and self.score >= CLEAR_SCORE
        )


class Vision:
    def __init__(self):
        paths = []
        for name, (_, digest) in MODELS.items():
            path = DIRECTORY / name
            verified(path, digest)
            paths.append(str(path))
        cv2.setNumThreads(int(os.getenv("KF_THREADS", "4")))
        self.threshold = float(os.getenv("KF_DETECT", "0.82"))
        # Applies only where a person detector or the owner already found someone.
        self.region_threshold = min(
            self.threshold, float(os.getenv("KF_REGION_DETECT", "0.6"))
        )
        self.detector = cv2.FaceDetectorYN.create(
            paths[0], "", (640, 640), self.threshold
        )
        self.encoder = cv2.FaceRecognizerSF.create(paths[1], "")
        self.lock = Lock()

    def inspect(self, data, *, lenient=False, region=False):
        """Find and describe faces. A lenient caller keeps only faces inside a
        known person. A region is one person's crop and is searched enlarged."""
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError("Supply an image of at most 12 MiB")
        try:
            with Image.open(BytesIO(data)) as info:
                if (
                    info.format not in {"JPEG", "PNG"}
                    or info.width * info.height > 16_000_000
                ):
                    raise ValueError("Expected a JPEG or PNG of at most 16 megapixels")
                media = Image.MIME[info.format]
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("Invalid image") from exc
        image = cv2.imdecode(
            np.frombuffer(data, np.uint8),
            cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION,
        )
        if image is None:
            raise ValueError("Image decoding failed")
        h, w = image.shape[:2]
        ratio = min(1.0, FACE_FRAME_LIMIT / max(h, w))
        if region:
            ratio = min(
                FACE_FRAME_LIMIT / max(h, w),
                max(1.0, min(REGION_ZOOM, REGION_SIDE / max(h, w))),
            )
        small = cv2.resize(
            image,
            (max(1, round(w * ratio)), max(1, round(h * ratio))),
            interpolation=cv2.INTER_CUBIC if ratio > 1 else cv2.INTER_LINEAR,
        )
        sy, sx = small.shape[:2]
        found = []
        with self.lock:
            self.detector.setInputSize((sx, sy))
            self.detector.setScoreThreshold(
                self.region_threshold if lenient or region else self.threshold
            )
            _, rows = self.detector.detect(small)
            for row in [] if rows is None else rows:
                row[:14:2] *= w / sx
                row[1:14:2] *= h / sy
                x, y, width, height = row[:4]
                left, top = max(0, int(x)), max(0, int(y))
                right, bottom = min(w, int(x + width + 1)), min(h, int(y + height + 1))
                if left >= right or top >= bottom:
                    continue
                aligned = self.encoder.alignCrop(image, row)
                vec = self.encoder.feature(aligned).flatten()
                vec /= np.linalg.norm(vec)
                crop = cv2.resize(image[top:bottom, left:right], (112, 112))
                found.append(
                    Face(
                        [left, top, right - left, bottom - top],
                        float(row[-1]),
                        vec,
                        cv2.imencode(".jpg", crop)[1].tobytes(),
                    )
                )
        return media, found
