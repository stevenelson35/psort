"""A small, explainable personal ranker learned from confirmed review choices."""

import json
import sqlite3
from dataclasses import dataclass
from itertools import groupby

import numpy as np

FEATURES = (
    "sharpness",
    "subject focus",
    "exposure",
    "faces",
    "face focus",
    "resolution",
    "composition",
    "face quality",
    "known-person history",
    "saliency",
    "edge safety",
    "horizon level",
    "smile",
    "expression confidence",
)
MIN_PAIRS = 8
PURPOSE = "moment"
MODEL_VERSION = 3
RECOMMENDATION_KINDS = ("favorite", "top")
RECOMMENDATION_MIN = 12


@dataclass
class Model:
    weights: np.ndarray
    training_pairs: int
    validation: float | None

    @property
    def confidence(self) -> float:
        if self.validation is None:
            return 0.0
        return max(0.0, min(1.0, (self.validation - 0.5) * 2))

    def score(self, features: np.ndarray) -> float:
        return float(np.dot(features, self.weights))


def feature_rows(conn: sqlite3.Connection, moments: set[str] | None = None) -> dict[str, np.ndarray]:
    where, params = ("1", [])
    if moments is not None:
        marks = ",".join("?" * len(moments)) or "NULL"
        where, params = f"p.moment_id IN ({marks})", sorted(moments)
    rows = conn.execute(
        f"""SELECT p.*, EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256) AS favorite
            FROM photos p WHERE p.duplicate_of IS NULL AND {where}
            ORDER BY p.moment_id, p.taken_at, p.sha256""",
        params,
    ).fetchall()
    photo_people = {}
    face_where, face_params = ("1", [])
    if moments is not None:
        marks = ",".join("?" * len(moments)) or "NULL"
        face_where, face_params = f"p.moment_id IN ({marks})", sorted(moments)
    for row in conn.execute(
        f"""SELECT DISTINCT f.sha256, f.person_id FROM faces f JOIN photos p ON p.sha256 = f.sha256
            WHERE {face_where} AND f.person_id IS NOT NULL AND f.ignored = 0""",
        face_params,
    ):
        photo_people.setdefault(row["sha256"], []).append(row["person_id"])
    person_ids = sorted({person for people in photo_people.values() for person in people})
    person_history = {}
    if person_ids:
        marks = ",".join("?" * len(person_ids))
        for row in conn.execute(
            f"""SELECT f.person_id, COUNT(DISTINCT f.sha256) AS seen,
                       COUNT(DISTINCT fav.sha256) AS favorites
                FROM faces f LEFT JOIN favorites fav ON fav.sha256 = f.sha256
                WHERE f.person_id IN ({marks}) AND f.ignored = 0 GROUP BY f.person_id""",
            person_ids,
        ):
            person_history[row["person_id"]] = row["favorites"] / max(row["seen"], 1)
    result = {}
    for _, group in groupby(rows, key=lambda row: row["moment_id"]):
        members = list(group)
        max_sharp = max(r["sharpness"] for r in members) or 1.0
        max_subject = max(r["subject_sharpness"] or r["sharpness"] for r in members) or 1.0
        max_faces = max(r["faces"] or 0 for r in members) or 1
        max_face_sharp = max(r["face_sharpness"] or 0 for r in members) or 1.0
        max_pixels = max((r["width"] or 0) * (r["height"] or 0) for r in members) or 1
        for r in members:
            result[r["sha256"]] = np.asarray([
                r["sharpness"] / max_sharp,
                (r["subject_sharpness"] or r["sharpness"]) / max_subject,
                r["exposure"] or 0.0,
                (r["faces"] or 0) / max_faces,
                (r["face_sharpness"] or 0.0) / max_face_sharp,
                ((r["width"] or 0) * (r["height"] or 0)) / max_pixels,
                r["composition"] if r["composition"] is not None else 0.5,
                r["face_quality"] if r["face_quality"] is not None else 0.0,
                (sum(person_history.get(person, 0.0) for person in photo_people.get(r["sha256"], []))
                 / len(photo_people[r["sha256"]]) if photo_people.get(r["sha256"]) else 0.0),
                r["saliency"] if r["saliency"] is not None else 0.5,
                1 - min(1.0, (r["edge_truncation"] or 0.0) * 8),
                1 - min(1.0, (r["horizon_tilt"] or 0.0) / 10),
                r["smile"] or 0.0,
                r["expression_confidence"] or 0.0,
            ], dtype=float)
    return result


def _pairs(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        """SELECT p.moment_id, p.sha256, p.user_best, p.taken_at,
                  EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256) AS favorite,
                  EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256 AND f.top = 1) AS top
           FROM photos p WHERE p.duplicate_of IS NULL ORDER BY p.taken_at, p.sha256"""
    ).fetchall()
    pairs = []
    for _, group in groupby(rows, key=lambda row: row["moment_id"]):
        members = list(group)
        positives = [r for r in members if r["user_best"] or r["top"] or r["favorite"]]
        for positive in positives:
            for other in members:
                if other["sha256"] == positive["sha256"] or positive["favorite"] and other["favorite"]:
                    continue
                pairs.append((positive["sha256"], other["sha256"], positive["taken_at"]))
    return pairs


def _fit(differences: np.ndarray) -> np.ndarray:
    """Pairwise ridge logistic regression. Nine dimensions keeps this fast and interpretable."""
    weights = np.zeros(len(FEATURES), dtype=float)
    regularization = 0.08
    rate = 0.12
    for _ in range(500):
        z = np.clip(differences @ weights, -30, 30)
        gradient = differences.T @ (1 / (1 + np.exp(z))) / len(differences) - regularization * weights
        weights += rate * gradient
    return weights


def train(conn: sqlite3.Connection) -> Model | None:
    pairs = _pairs(conn)
    if len(pairs) < MIN_PAIRS:
        return load(conn)
    features = feature_rows(conn)
    pairs.sort(key=lambda pair: pair[2])
    differences = np.stack([features[a] - features[b] for a, b, _ in pairs if a in features and b in features])
    split = int(len(differences) * 0.8)
    if split < 4 or len(differences) - split < 2:
        weights = _fit(differences)
        validation = None
    else:
        weights = _fit(differences[:split])
        validation = float(np.mean(differences[split:] @ weights > 0))
    model = Model(weights, len(differences), validation)
    conn.execute(
        """INSERT INTO ranking_models (purpose, version, weights, training_pairs, validation, trained_at)
           VALUES (?, ?, ?, ?, ?, datetime('now'))
           ON CONFLICT(purpose) DO UPDATE SET version = excluded.version, weights = excluded.weights,
             training_pairs = excluded.training_pairs, validation = excluded.validation,
             trained_at = excluded.trained_at""",
        (PURPOSE, MODEL_VERSION, json.dumps(dict(zip(FEATURES, weights.tolist()))),
         model.training_pairs, model.validation),
    )
    conn.commit()
    return model


def load(conn: sqlite3.Connection, purpose: str = PURPOSE) -> Model | None:
    row = conn.execute(
        "SELECT weights, training_pairs, validation FROM ranking_models WHERE purpose = ?", (purpose,)
    ).fetchone()
    if row is None:
        return None
    data = json.loads(row["weights"])
    names = FEATURES + (("baseline",) if purpose in RECOMMENDATION_KINDS else ())
    return Model(np.asarray([data.get(feature, 0.0) for feature in names]), row["training_pairs"],
                 row["validation"])


def personal_scores(conn: sqlite3.Connection, moments: set[str] | None = None) -> dict[str, float]:
    model = load(conn)
    if model is None or model.confidence <= 0:
        return {}
    return {sha: model.score(features) for sha, features in feature_rows(conn, moments).items()}


def summary(conn: sqlite3.Connection) -> dict:
    model = load(conn)
    if model is None:
        return {"enabled": False, "pairs": 0, "accuracy": None, "top": []}
    ranked = sorted(zip(FEATURES, model.weights), key=lambda pair: abs(pair[1]), reverse=True)
    return {
        "enabled": model.confidence > 0,
        "pairs": model.training_pairs,
        "accuracy": model.validation,
        "top": [{"name": name, "weight": float(weight)} for name, weight in ranked[:4]],
    }


def _global_features(conn: sqlite3.Connection) -> dict[str, np.ndarray]:
    rows = conn.execute(
        """SELECT p.sha256, p.sharpness, p.subject_sharpness, p.exposure, p.faces,
                  p.face_sharpness, p.width, p.height, p.composition, p.face_quality,
                  COALESCE((
                    SELECT AVG(h.favorites * 1.0 / h.seen) FROM (
                      SELECT f.person_id, COUNT(DISTINCT f.sha256) AS seen,
                             COUNT(DISTINCT fav.sha256) AS favorites
                      FROM faces f LEFT JOIN favorites fav ON fav.sha256 = f.sha256
                      WHERE f.ignored = 0 AND f.person_id IS NOT NULL GROUP BY f.person_id
                    ) h JOIN faces current ON current.person_id = h.person_id
                    WHERE current.sha256 = p.sha256 AND current.ignored = 0
                  ), 0) AS person_history,
                  p.saliency, p.edge_truncation, p.horizon_tilt, p.smile, p.expression_confidence
           FROM photos p WHERE p.duplicate_of IS NULL"""
    ).fetchall()
    features = {
        r["sha256"]: np.asarray([
            r["sharpness"],
            r["subject_sharpness"] if r["subject_sharpness"] is not None else r["sharpness"],
            r["exposure"] or 0.0,
            r["faces"] or 0.0,
            r["face_sharpness"] or 0.0,
            (r["width"] or 0) * (r["height"] or 0),
            r["composition"] if r["composition"] is not None else 0.5,
            r["face_quality"] if r["face_quality"] is not None else 0.0,
            r["person_history"],
            r["saliency"] if r["saliency"] is not None else 0.5,
            1 - min(1.0, (r["edge_truncation"] or 0.0) * 8),
            1 - min(1.0, (r["horizon_tilt"] or 0.0) / 10),
            r["smile"] or 0.0,
            r["expression_confidence"] or 0.0,
        ], dtype=float)
        for r in rows
    }
    if not features:
        return {}
    matrix = np.stack(list(features.values()))
    low = np.percentile(matrix, 5, axis=0)
    high = np.percentile(matrix, 95, axis=0)
    scale = np.where(high > low, high - low, 1.0)
    return {sha: np.clip((values - low) / scale, 0.0, 1.0) for sha, values in features.items()}


def _recommendation_samples(conn: sqlite3.Connection, kind: str) -> list[tuple[str, int, str]]:
    rows = {}
    favorite_sql = """
        SELECT f.sha256, 1, f.added_at FROM favorites f
        JOIN photos p ON p.sha256 = f.sha256
    """ if kind == "favorite" else """
        SELECT f.sha256, 1, f.added_at FROM favorites f
        JOIN photos p ON p.sha256 = f.sha256 WHERE f.top = 1
    """
    for row in conn.execute(favorite_sql):
        rows[row[0]] = (row[0], 1, row[2])
    for row in conn.execute(
        """SELECT sha256, status, COALESCE(reviewed_at, created_at)
           FROM photo_suggestions WHERE kind = ? AND status != 'pending'""",
        (kind,),
    ):
        rows[row["sha256"]] = (row["sha256"], int(row["status"] == "accepted"), row[2])
    return list(rows.values())


def _fit_classifier(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    weights = np.zeros(x.shape[1], dtype=float)
    rate = 0.08
    regularization = 0.06
    for _ in range(700):
        z = np.clip(x @ weights, -30, 30)
        probability = 1 / (1 + np.exp(-z))
        gradient = x.T @ (probability - y) / len(y) + regularization * weights
        weights -= rate * gradient
    return weights


def train_recommendation(conn: sqlite3.Connection, kind: str) -> Model | None:
    if kind not in RECOMMENDATION_KINDS:
        raise ValueError(f"Unknown recommendation kind: {kind}")
    samples = _recommendation_samples(conn, kind)
    if len(samples) < RECOMMENDATION_MIN or len({label for _, label, _ in samples}) != 2:
        return load(conn, kind)
    samples.sort(key=lambda sample: sample[2] or "")
    features = _global_features(conn)
    samples = [(sha, label, when) for sha, label, when in samples if sha in features]
    if len(samples) < RECOMMENDATION_MIN:
        return load(conn, kind)
    split = int(len(samples) * 0.8)
    if split < 6 or len(samples) - split < 3:
        matrix = np.stack([features[sha] for sha, _, _ in samples])
        matrix = np.column_stack((matrix, np.ones(len(matrix))))
        weights = _fit_classifier(
            matrix,
            np.asarray([label for _, label, _ in samples], dtype=float),
        )
        validation = None
    else:
        train_x = np.stack([features[sha] for sha, _, _ in samples[:split]])
        train_x = np.column_stack((train_x, np.ones(len(train_x))))
        weights = _fit_classifier(
            train_x,
            np.asarray([label for _, label, _ in samples[:split]], dtype=float),
        )
        x = np.stack([features[sha] for sha, _, _ in samples[split:]])
        x = np.column_stack((x, np.ones(len(x))))
        truth = np.asarray([label for _, label, _ in samples[split:]])
        predictions = 1 / (1 + np.exp(-(x @ weights))) >= 0.5
        class_accuracy = [
            float(np.mean(predictions[truth == label] == label))
            for label in (0, 1)
            if np.any(truth == label)
        ]
        validation = float(np.mean(class_accuracy)) if class_accuracy else None
    model = Model(weights, len(samples), validation)
    conn.execute(
        """INSERT INTO ranking_models (purpose, version, weights, training_pairs, validation, trained_at)
           VALUES (?, ?, ?, ?, ?, datetime('now'))
           ON CONFLICT(purpose) DO UPDATE SET version = excluded.version, weights = excluded.weights,
             training_pairs = excluded.training_pairs, validation = excluded.validation,
             trained_at = excluded.trained_at""",
        (kind, 1, json.dumps(dict(zip(FEATURES + ("baseline",), weights.tolist()))),
         model.training_pairs, model.validation),
    )
    conn.commit()
    return model


def recommendation_scores(conn: sqlite3.Connection, kind: str) -> dict[str, float]:
    model = load(conn, kind)
    if model is None or model.confidence <= 0:
        return {}
    probabilities = {}
    for sha, features in _global_features(conn).items():
        score = np.clip(model.score(np.append(features, 1.0)), -30, 30)
        probabilities[sha] = float(1 / (1 + np.exp(-score)))
    return probabilities


def recommendation_summary(conn: sqlite3.Connection, kind: str) -> dict:
    model = load(conn, kind)
    if model is None:
        return {"enabled": False, "pairs": 0, "accuracy": None, "top": []}
    ranked = sorted(zip(FEATURES + ("baseline",), model.weights), key=lambda pair: abs(pair[1]), reverse=True)
    ranked = [(name, weight) for name, weight in ranked if name != "baseline"]
    return {
        "enabled": model.confidence > 0,
        "pairs": model.training_pairs,
        "accuracy": model.validation,
        "top": [{"name": name, "weight": float(weight)} for name, weight in ranked[:3]],
    }
