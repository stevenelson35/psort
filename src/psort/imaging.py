"""Reading images and measuring them: EXIF, perceptual hash, sharpness, exposure, faces."""

import hashlib
from dataclasses import dataclass
from pathlib import Path

import cv2
import imagehash
import numpy as np
import pillow_heif
from PIL import Image

pillow_heif.register_heif_opener()
cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)  # hide backend chatter

IMAGE_EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".tif", ".tiff", ".gif", ".webp"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".3gp", ".mkv", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg",
              ".mod", ".tod", ".vob", ".webm", ".flv", ".dv"}
# Nokia Lumia Rich Capture packages: a ZIP of the frames behind a _Rich.jpg.
RICH_EXTS = {".nar"}
# Files that only describe another file and are safe to leave behind.
SIDECAR_EXTS = {
    ".thm": "camera preview image for a video (not needed)",
    ".aae": "iPhone edit settings (not needed)",
}
# Caches the OS rebuilds by itself: recorded, never copied.
JUNK_NAMES = {"thumbs.db", "ehthumbs.db", "desktop.ini", ".ds_store"}

ANALYSIS_SIZE = 1024  # long edge, pixels

_EXIF_IFD = 0x8769
_TAG_DATETIME = 306
_TAG_MAKE = 271
_TAG_MODEL = 272
_TAG_ORIENTATION = 274
_TAG_DATETIME_ORIGINAL = 36867
_TAG_OFFSET_TIME_ORIGINAL = 36881


def is_junk(path: Path) -> bool:
    return path.name.lower() in JUNK_NAMES


def normalize_ext(ext: str) -> str:
    ext = ext.lower()
    return {".jpeg": ".jpg", ".heif": ".heic", ".tiff": ".tif"}.get(ext, ext)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Analysis:
    exif_datetime: str | None
    exif_offset: str | None
    camera: str | None
    width: int
    height: int
    phash: str
    sharpness: float
    exposure: float
    faces: int | None
    face_sharpness: float | None
    subject_sharpness: float
    composition: float
    face_quality: float | None


class FaceDetector:
    """OpenCV YuNet. Optional: psort works without it, just without face signals."""

    def __init__(self, model: Path):
        self._detector = cv2.FaceDetectorYN.create(str(model), "", (320, 320), 0.8)

    @classmethod
    def load(cls, model: Path) -> "FaceDetector | None":
        return cls(model) if model.exists() else None

    def detect_rows(self, bgr: np.ndarray) -> np.ndarray:
        """Raw YuNet rows: box (4), five landmarks (10), confidence (1)."""
        h, w = bgr.shape[:2]
        self._detector.setInputSize((w, h))
        _, faces = self._detector.detect(bgr)
        return faces if faces is not None else np.empty((0, 15), np.float32)

    def detect(self, bgr: np.ndarray) -> list[tuple[int, int, int, int]]:
        return [tuple(int(v) for v in row[:4]) for row in self.detect_rows(bgr)]


def exposure_quality(gray: np.ndarray) -> float:
    """1.0 = well exposed. Penalizes clipped shadows/highlights and a mean far from mid-tone."""
    clipped = float(np.mean((gray <= 4) | (gray >= 251)))
    mean = float(gray.mean()) / 255
    return max(0.0, min(1.0, 1 - 2 * clipped - abs(mean - 0.46)))


def _sharpness(gray: np.ndarray) -> float:
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def face_framing(boxes: list[tuple[float, float, float, float]]) -> float:
    """Framing quality from normalized face boxes (x, y, width, height)."""
    framing = []
    thirds = (1 / 3, 2 / 3)
    for x, y, fw, fh in boxes:
        cx, cy = x + fw / 2, y + fh / 2
        left, top, right, bottom = x, y, x + fw, y + fh
        margin = max(0.0, min(left, top, 1 - right, 1 - bottom))
        edge = min(1.0, margin / 0.04)
        size = min(fw, fh)
        size_score = max(0.0, min(1.0, (size - 0.015) / 0.045)) * max(
            0.0, min(1.0, (0.55 - size) / 0.3)
        )
        placement = 1 - min(min(abs(cx - t), abs(cy - t)) for t in thirds)
        framing.append(0.45 * edge + 0.25 * size_score + 0.3 * placement)
    return float(np.mean(framing)) if framing else 0.5


def _face_metrics(gray: np.ndarray, rows: np.ndarray) -> tuple[float, float, float]:
    """Quality and framing signals for every detected face.

    YuNet returns eye, nose and mouth landmarks, but not reliable expressions or eye openness.
    Those are intentionally left out rather than pretending that landmark positions are labels.
    """
    height, width = gray.shape
    sharpness = []
    confidences = []
    boxes = []
    for row in rows:
        x, y, fw, fh = (float(v) for v in row[:4])
        x0, y0 = max(int(x), 0), max(int(y), 0)
        crop = gray[y0 : min(int(y + fh), height), x0 : min(int(x + fw), width)]
        if crop.size:
            sharpness.append(_sharpness(crop))
        confidences.append(float(row[14]))
        boxes.append((x / width, y / height, fw / width, fh / height))
    if not sharpness:
        return 0.0, 0.5, 0.0
    face_focus = min(sharpness)
    quality = (min(confidences) if confidences else 0.0) * min(
        1.0, face_focus / max(float(np.mean(sharpness)), 1.0)
    )
    return face_focus, face_framing(boxes), quality


_ORIENTATION_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def to_rgb(im: Image.Image) -> Image.Image:
    """8-bit RGB. Pillow's plain convert() clips 16-bit and float pixels (scanner/editor TIFFs) to
    near-white, so those are scaled into range first."""
    if im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I", "F"):
        data = np.asarray(im, dtype=np.float64)
        top = data.max() if data.size else 0
        data = data / (65535.0 if top > 255 and im.mode != "F" else max(top, 1.0)) * 255
        im = Image.fromarray(data.clip(0, 255).astype(np.uint8))
    return im.convert("RGB")


def upright(im: Image.Image) -> Image.Image:
    """Apply the EXIF orientation to the pixels. Unlike ImageOps.exif_transpose, this doesn't
    rebuild the EXIF block, which crashes Pillow on some odd metadata (e.g. Windows Phone
    'Rich Capture' photos). Always returns a new, loaded image."""
    try:
        method = _ORIENTATION_TRANSPOSE.get(im.getexif().get(_TAG_ORIENTATION, 1))
    except Exception:
        method = None
    return im.transpose(method) if method else im.copy()


def load_small(path: Path) -> tuple[Image.Image, Image.Exif, int, int]:
    """Upright RGB copy at analysis size, plus EXIF and the full upright width/height."""
    with Image.open(path) as im:
        exif = im.getexif()
        width, height = im.size
        if exif.get(_TAG_ORIENTATION) in (5, 6, 7, 8):
            width, height = height, width
        im.draft("RGB", (ANALYSIS_SIZE, ANALYSIS_SIZE))  # fast JPEG downscale; no-op otherwise
        small = to_rgb(upright(im))
    small.thumbnail((ANALYSIS_SIZE, ANALYSIS_SIZE))
    return small, exif, width, height


def analyze(path: Path, faces: FaceDetector | None = None) -> Analysis:
    small, exif, width, height = load_small(path)
    exif_ifd = exif.get_ifd(_EXIF_IFD)

    make = str(exif.get(_TAG_MAKE, "")).strip()
    model = str(exif.get(_TAG_MODEL, "")).strip()
    camera = model if model.lower().startswith(make.lower()) else f"{make} {model}".strip()

    rgb = np.asarray(small)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    face_count = face_sharpness = None
    subject_sharpness = _sharpness(gray)
    composition = 0.5
    face_quality = None
    if faces is not None:
        rows = faces.detect_rows(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
        boxes = [tuple(int(v) for v in row[:4]) for row in rows]
        face_count = len(boxes)
        crops = [gray[max(y, 0) : max(y, 0) + h, max(x, 0) : max(x, 0) + w] for x, y, w, h in boxes]
        crops = [c for c in crops if c.size > 0]
        face_sharpness = float(np.mean([_sharpness(c) for c in crops])) if crops else 0.0
        face_focus, composition, confidence = _face_metrics(gray, rows)
        if rows.size:
            subject_sharpness = face_focus
            face_quality = confidence

    return Analysis(
        exif_datetime=exif_ifd.get(_TAG_DATETIME_ORIGINAL) or exif.get(_TAG_DATETIME),
        exif_offset=exif_ifd.get(_TAG_OFFSET_TIME_ORIGINAL),
        camera=camera or None,
        width=width,
        height=height,
        phash=str(imagehash.phash(small)),
        sharpness=_sharpness(gray),
        exposure=exposure_quality(gray),
        faces=face_count,
        face_sharpness=face_sharpness,
        subject_sharpness=subject_sharpness,
        composition=composition,
        face_quality=face_quality,
    )
