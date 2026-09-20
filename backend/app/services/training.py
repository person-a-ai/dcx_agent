import hashlib
import numpy as np
from datetime import datetime

from app.services.s3 import load_data, load_json, save_jsonl, save_json
from app.services.conformal import (
    DEFAULT_CALIBRATION_SIZE, CALIBRATION_TARGET_RANGE,
    calibrate, calibration_requirements, prediction_set, validate_probabilities,
)
from app.utils.text import get_text
from app.jobs.manager import job_manager

MIN_TRAINING_SAMPLES = 5  # Existing minimum; not a calibration guarantee.


def _label(record: dict) -> int:
    value = record.get("label")
    if value in ("relevant", 1):
        return 1
    if value in ("irrelevant", 0):
        return 0
    raise ValueError("Human label must be relevant/irrelevant or 1/0")


def _validate_ids(records: list[dict]) -> None:
    ids = [r.get("doc_id") for r in records]
    if any(not isinstance(i, str) or not i.strip() for i in ids):
        raise ValueError("Every record requires doc_id; migrate legacy data first")
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate doc_id; resolve records before training")


def train_models(config: dict, *, alpha) -> None:
    """Train existing three-model ensemble on a disjoint proper-training set.

    alpha is supplied from the session snapshot. config.calibration_size defaults
    to the documented target's lower bound (300), capped to leave five training
    samples. Stable doc_id hashing is a reproducible, label-blind split, NOT a
    resolution of the still-open population sampling/stratification policy.
    No caller-supplied threshold is accepted.
    """
    sid = config.get("sid", "s0")
    job_manager.set("train", sid, {"status": "running", "phase": "init", "progress": 0})
    try:
        if "escalate_threshold" in config:
            raise ValueError("escalate_threshold is derived from alpha, never configurable")
        if "alpha" in config:
            raise ValueError("alpha is fixed by the session snapshot")
        calibration_requirements(0, alpha)
        size = config.get("calibration_size", DEFAULT_CALIBRATION_SIZE)
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise ValueError("calibration_size must be a positive integer")
        session = load_json(f"sessions/{sid}/session.json") or {}
        labeled = session.get("labeledData", [])
        _validate_ids(labeled)
        for record in labeled:
            _label(record)
        all_data = load_data(f"preprocessed/{sid}/")
        if not all_data:
            raise ValueError("No preprocessed data")
        _validate_ids(all_data)
        ordered = sorted(labeled, key=lambda d: (
            hashlib.sha256(d["doc_id"].encode()).digest(), d["doc_id"]))
        n = min(size, max(0, len(ordered) - MIN_TRAINING_SAMPLES))
        calibration_data, training_data = ordered[:n], ordered[n:]
        metadata = calibration_requirements(n, alpha)
        metadata.update(
            doc_ids=[r["doc_id"] for r in calibration_data],
            training_n=len(training_data), requested_n=size,
            target_range=list(CALIBRATION_TARGET_RANGE),
            below_target=n < CALIBRATION_TARGET_RANGE[0],
            split_method="sha256_doc_id_order",
            sampling_policy="unresolved; exchangeability is not verified",
            alpha_basis="provisional v1 review ratio; not empirically justified",
        )
        # relevant/irrelevant count confirmed output rows, excluding provisional
        # labels. escalated counts the separate review queue; all three sum to total.
        run = dict(alpha=alpha, escalate_threshold=None, calibration=metadata,
                   ensemble={"models": [], "scores": {}, "score_method": "training_accuracy"},
                   counts=dict(total=0, auto=0, escalated=0, human=0, relevant=0, irrelevant=0),
                   input_total=len(all_data))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        run_key = f"classified/{sid}/run_{ts}.json"
        if metadata["status"] == "insufficient":
            error = f"Insufficient calibration: n={n}, minimum={metadata['minimum_n']}; no nontrivial conformal guarantee, stopped"
            run["error"] = error
            save_json(run_key, run)
            job_manager.update("train", sid, status="error", phase="calibration_insufficient",
                               error=error, calibration=metadata, run_key=run_key)
            return
        if {_label(r) for r in training_data} != {0, 1}:
            raise ValueError("Proper training split needs both label classes; calibration is not reused")
        job_manager.update("train", sid, progress=10, phase="preparing")
        try:
            import tensorflow  # noqa: F401
            use_tf = True
        except ImportError:
            use_tf = False
        fit = _train_tensorflow if use_tf else _train_sklearn
        predict, scores, models = fit(sid, [get_text(r) for r in training_data],
                                     [_label(r) for r in training_data])
        result = calibrate(predict([get_text(r) for r in calibration_data]),
                           [_label(r) for r in calibration_data], alpha)
        run["escalate_threshold"] = result["escalate_threshold"]
        minimum_class_n = min(sum(_label(r) == y for r in training_data) for y in (0, 1))
        run["ensemble"].update(
            models=models, scores=scores, aggregation="equal_mean",
            score_method="training_accuracy" if use_tf or minimum_class_n < 2 else "cross_validation_accuracy",
        )
        job_manager.update("train", sid, progress=80, phase="classifying")
        probabilities = validate_probabilities(predict([get_text(r) for r in all_data]))
        if len(probabilities) != len(all_data):
            raise ValueError("Prediction count does not match records")
        humans = {r["doc_id"]: r for r in labeled}
        relevant, irrelevant, escalated = [], [], []
        missing_reviewers = 0
        for item, probability in zip(all_data, probabilities):
            # Argmax chooses a class; only conformal set cardinality accepts it.
            # Equal probabilities choose class 0 deterministically.
            predicted = int(np.argmax([1 - probability, probability]))
            accepted = prediction_set(probability, run["escalate_threshold"])
            human = humans.get(item["doc_id"])
            label = _label(human) if human is not None else predicted
            decision = "human" if human is not None else "auto" if len(accepted) == 1 else "escalated"
            reviewer = human.get("reviewed_by") if human is not None else None
            if human is not None and reviewer is None:
                missing_reviewers += 1
            record = dict(item, decision=decision,
                          label="relevant" if label else "irrelevant",
                          label_status="provisional" if decision == "escalated" else "confirmed",
                          reviewed_by=reviewer, relevance_score=probability)
            if decision == "escalated":
                escalated.append(record)
            else:  # Only auto/human decisions enter downstream classified inputs.
                (relevant if label else irrelevant).append(record)
            run["counts"][decision] += 1
        run["counts"].update(total=len(all_data), relevant=len(relevant), irrelevant=len(irrelevant))
        run["calibration"]["missing_reviewer_ids"] = missing_reviewers
        save_jsonl(f"classified/{sid}/relevant_{ts}.jsonl", relevant)
        save_jsonl(f"classified/{sid}/irrelevant_{ts}.jsonl", irrelevant)
        run["review_queue_key"] = f"classified/{sid}/escalated_{ts}.jsonl"
        save_jsonl(run["review_queue_key"], escalated)
        save_json(run_key, run)
        job_manager.set("train", sid, {
            "status": "done", "progress": 100,
            "phase": "complete" if use_tf else "complete (sklearn fallback)",
            **run["counts"], "scores": scores, "models": models,
            "alpha": alpha, "escalate_threshold": run["escalate_threshold"],
            "calibration": run["calibration"], "run_key": run_key,
            "review_queue_key": run["review_queue_key"],
        })
    except Exception as e:
        job_manager.update("train", sid, status="error", phase="error", error=str(e))


def _train_tensorflow(sid: str, texts: list[str], labels: list[int]):
    import tensorflow as tf
    from tensorflow.keras.preprocessing.text import Tokenizer
    from tensorflow.keras.preprocessing.sequence import pad_sequences
    from tensorflow.keras.models import Sequential
    from tensorflow.keras.layers import (
        Embedding, LSTM, GRU, Conv1D, GlobalMaxPooling1D, Dense, Dropout,
    )

    tf.keras.utils.set_random_seed(42)

    MAX_WORDS = 10000
    MAX_LEN = 200

    tokenizer = Tokenizer(num_words=MAX_WORDS, oov_token="<OOV>")
    tokenizer.fit_on_texts(texts)
    sequences = tokenizer.texts_to_sequences(texts)
    X = pad_sequences(sequences, maxlen=MAX_LEN, padding="post", truncating="post")
    y = np.array(labels)

    job_manager.update("train", sid, progress=20, phase="LSTM")

    # Model 1: LSTM
    m1 = Sequential([
        Embedding(MAX_WORDS, 128, input_length=MAX_LEN),
        LSTM(64, dropout=0.2, recurrent_dropout=0.2),
        Dense(32, activation="relu"), Dropout(0.5), Dense(1, activation="sigmoid"),
    ])
    m1.compile(optimizer="adam", loss="binary_crossentropy", metrics=["accuracy"])
    m1.fit(X, y, epochs=5, batch_size=32, verbose=0)
    s1 = m1.evaluate(X, y, verbose=0)[1]

    job_manager.update("train", sid, progress=40, phase="CNN")

    # Model 2: CNN
    m2 = Sequential([
        Embedding(MAX_WORDS, 128, input_length=MAX_LEN),
        Conv1D(64, 5, activation="relu"), GlobalMaxPooling1D(),
        Dense(32, activation="relu"), Dropout(0.5), Dense(1, activation="sigmoid"),
    ])
    m2.compile(optimizer="adam", loss="binary_crossentropy", metrics=["accuracy"])
    m2.fit(X, y, epochs=5, batch_size=32, verbose=0)
    s2 = m2.evaluate(X, y, verbose=0)[1]

    job_manager.update("train", sid, progress=60, phase="GRU")

    # Model 3: GRU
    m3 = Sequential([
        Embedding(MAX_WORDS, 128, input_length=MAX_LEN),
        GRU(64, dropout=0.2, recurrent_dropout=0.2),
        Dense(32, activation="relu"), Dropout(0.5), Dense(1, activation="sigmoid"),
    ])
    m3.compile(optimizer="adam", loss="binary_crossentropy", metrics=["accuracy"])
    m3.fit(X, y, epochs=5, batch_size=32, verbose=0)
    s3_score = m3.evaluate(X, y, verbose=0)[1]

    def predict(texts):
        seq = tokenizer.texts_to_sequences(texts)
        values = pad_sequences(seq, maxlen=MAX_LEN, padding="post", truncating="post")
        return np.mean([model.predict(values, verbose=0).flatten()
                        for model in (m1, m2, m3)], axis=0)

    return predict, {"LSTM": round(float(s1), 3), "CNN": round(float(s2), 3),
                     "GRU": round(float(s3_score), 3)}, ["LSTM", "CNN", "GRU"]


def _train_sklearn(sid: str, texts: list[str], labels: list[int]):
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.ensemble import RandomForestClassifier, GradientBoostingClassifier
    from sklearn.model_selection import cross_val_score

    vec = TfidfVectorizer(max_features=5000, ngram_range=(1, 2))
    X = vec.fit_transform(texts)
    y = np.array(labels)
    cv = min(3, int(np.bincount(y, minlength=2).min()))

    def accuracy(model):
        # Retain CV accuracy when both classes support folds; report the fallback
        # explicitly for tiny proper-training splits (never reuse calibration).
        return (cross_val_score(model, X, y, cv=cv, scoring="accuracy").mean()
                if cv >= 2 else model.score(X, y))

    job_manager.update("train", sid, progress=20, phase="LogisticRegression")

    m1 = LogisticRegression(max_iter=500, C=1.0, random_state=42)
    m1.fit(X, y)
    s1 = accuracy(m1)

    job_manager.update("train", sid, progress=40, phase="RandomForest")

    m2 = RandomForestClassifier(n_estimators=100, random_state=42)
    m2.fit(X, y)
    s2 = accuracy(m2)

    job_manager.update("train", sid, progress=60, phase="GradientBoosting")

    m3 = GradientBoostingClassifier(n_estimators=100, random_state=42)
    m3.fit(X, y)
    s3_score = accuracy(m3)

    def predict(texts):
        values = vec.transform(texts)
        return np.mean([model.predict_proba(values)[:, list(model.classes_).index(1)]
                        for model in (m1, m2, m3)], axis=0)

    return predict, {"LR": round(float(s1), 3), "RF": round(float(s2), 3),
                     "GB": round(float(s3_score), 3)}, ["LogisticRegression", "RandomForest", "GradientBoosting"]
