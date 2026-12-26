"""Optional local ONNX models used after validated face detection."""

from pathlib import Path

import cv2
import numpy as np

EXPRESSION_LABELS = ("angry", "disgust", "fearful", "happy", "neutral", "sad", "surprised")
SEMANTIC_VERSION = 1
EXPRESSION_VERSION = 1


class ExpressionModel:
    def __init__(self, path: Path):
        self.net = cv2.dnn.readNet(str(path))
        self.standard = np.asarray(
            [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
             [41.5493, 92.3655], [70.7299, 92.2041]],
            dtype=np.float32,
        )

    @classmethod
    def load(cls, path: Path) -> "ExpressionModel | None":
        return cls(path) if path.exists() and path.stat().st_size > 1000 else None

    def infer(self, bgr: np.ndarray, row: np.ndarray) -> tuple[str, float, float]:
        landmarks = row[4:14].reshape(5, 2).astype(np.float32)
        transform, _ = cv2.estimateAffinePartial2D(landmarks, self.standard)
        if transform is None:
            raise ValueError("Could not align detected face landmarks.")
        aligned = cv2.warpAffine(bgr, transform, (112, 112))
        rgb = cv2.cvtColor(aligned, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        blob = np.ascontiguousarray(((rgb - 0.5) / 0.5).transpose(2, 0, 1)[None], dtype=np.float32)
        self.net.setInput(blob, "data")
        logits = self.net.forward("label").ravel().astype(np.float64)
        logits -= logits.max()
        probabilities = np.exp(logits)
        probabilities /= probabilities.sum() or 1.0
        label = int(np.argmax(probabilities))
        return EXPRESSION_LABELS[label], float(probabilities[label]), float(probabilities[3])


class SemanticModel:
    def __init__(self, path: Path):
        self.net = cv2.dnn.readNet(str(path))

    @classmethod
    def load(cls, path: Path) -> "SemanticModel | None":
        return cls(path) if path.exists() and path.stat().st_size > 1000 else None

    def infer(self, rgb: np.ndarray) -> bytes:
        image = cv2.resize(rgb, (224, 224), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
        mean = np.asarray([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.asarray([0.229, 0.224, 0.225], dtype=np.float32)
        blob = np.ascontiguousarray(((image - mean) / std).transpose(2, 0, 1)[None], dtype=np.float32)
        self.net.setInput(blob)
        logits = self.net.forward().ravel().astype(np.float64)
        logits -= logits.max()
        probabilities = np.exp(logits)
        probabilities /= probabilities.sum() or 1.0
        indexes = np.argsort(probabilities)[-32:].astype(np.uint16)
        values = probabilities[indexes].astype(np.float16)
        norm = float(np.linalg.norm(values.astype(np.float32)))
        values = (values / norm).astype(np.float16) if norm else values
        return indexes.tobytes() + values.tobytes()


def semantic_similarity(a: bytes | memoryview | None, b: bytes | memoryview | None) -> float:
    if not a or not b:
        return 0.0
    a_bytes, b_bytes = bytes(a), bytes(b)
    if len(a_bytes) != 128 or len(b_bytes) != 128:
        return 0.0
    ai = np.frombuffer(a_bytes[:64], np.uint16)
    av = np.frombuffer(a_bytes[64:], np.float16).astype(np.float32)
    bi = np.frombuffer(b_bytes[:64], np.uint16)
    bv = np.frombuffer(b_bytes[64:], np.float16).astype(np.float32)
    right = dict(zip(bi.tolist(), bv.tolist()))
    return float(sum(value * right.get(int(index), 0.0) for index, value in zip(ai, av)))


def semantic_distance(a: bytes | memoryview | None, b: bytes | memoryview | None) -> float:
    return 1.0 - max(0.0, min(1.0, semantic_similarity(a, b)))
