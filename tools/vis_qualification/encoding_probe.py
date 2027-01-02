"""CPU-only, offline comparison. Requires scikit-learn for the KMeans baseline.

One matrix in site order (train then test). Input features must be generated
without fitting on the evaluation set. This is not a pretrained Earth encoder.
"""

from __future__ import annotations

import hashlib

import numpy as np

from .field_eval import Encoding, Site, check_holdout, compare_encodings, feature_matrix


def _topk(x, weights, k):
    scores = x @ weights
    indices = np.argpartition(scores, -k, axis=1)[:, -k:]
    codes = np.zeros_like(scores)
    np.put_along_axis(
        codes, indices, np.maximum(0, np.take_along_axis(scores, indices, axis=1)), axis=1
    )
    return codes


def _fit(train, width, k, seed):
    # Tied encoder/decoder, fixed top-k support within one gradient step.
    from sklearn.cluster import KMeans

    weights = np.random.default_rng(seed).normal(size=(train.shape[1], width))
    weights /= np.linalg.norm(weights, axis=0)
    for _ in range(100):
        codes = _topk(train, weights, k)
        error = codes @ weights.T - train
        gradient = error.T @ codes + train.T @ ((error @ weights) * (codes > 0))
        weights -= 0.05 / len(train) * gradient
        weights /= np.maximum(np.linalg.norm(weights, axis=0), 1e-12)
    baseline = KMeans(n_clusters=width, random_state=seed, n_init=5).fit(train)
    return weights, baseline


def fit_and_score(
    train: list[Site],
    test: list[Site],
    features,
    labels: list[str],
    *,
    buffer_m: float,
    width: int,
    k: int,
    seed: int,
):
    """Fit without labels; use the same train-only centering and paired 1-NN probe."""
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("seed must be an unsigned 32-bit integer")
    check_holdout(train, test, buffer_m)
    sites = train + test
    x = feature_matrix(features)
    if (
        x.ndim != 2
        or x.shape[0] != len(sites)
        or not x.shape[1]
        or not np.isfinite(x).all()
        or len(labels) != len(sites)
        or any(not isinstance(v, str) or not v.strip() for v in labels)
        or type(k) is not int
        or type(width) is not int
        or not 0 < k < width <= len(train)
    ):
        raise ValueError("invalid paired examples or capacity")
    n = len(train)
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        center = x[:n].mean(axis=0)
        x = x - center
        scale = np.linalg.norm(x[:n], axis=1).max()
        if not scale or len(np.unique(x[:n], axis=0)) < width:
            raise ValueError("insufficient distinct training vectors")
        x = x / scale
        weights, baseline = _fit(x[:n], width, k, seed)
        codes = _topk(x, weights, k)
        distances = baseline.transform(x)
        rows = [
            Encoding(site, label, tuple(code), tuple(dist))
            for site, label, code, dist in zip(sites, labels, codes, distances, strict=True)
        ]
        scores = compare_encodings(rows[:n], rows[n:], buffer_m=buffer_m)
        fingerprint = hashlib.sha256()
        for array in (center, scale, weights, baseline.cluster_centers_):
            fingerprint.update(np.asarray(array, dtype="<f8").tobytes())
        return {
            **scores,
            "fit_sha256": fingerprint.hexdigest(),
            "seed": seed,
            "train_n": n,
            "width": width,
            "k": k,
            "active_max": int(np.count_nonzero(codes[n:], axis=1).max()),
            "reconstruction_mse": float(np.mean((codes[n:] @ weights.T - x[n:]) ** 2)),
        }
