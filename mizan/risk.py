"""Explainable review prioritization, plus optional held-out anomaly model."""
from __future__ import annotations

import math
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from statistics import median

from .core import Transaction, safe_ratio

RULE_WEIGHTS = {
    "unusual_amount": 35,
    "velocity": 25,
    "new_merchant": 10,
    "recent_failures": 20,
    "repeated_amount": 15,
    "large_absolute": 20,
}


def _percentile(values: list[float], value: float) -> float:
    return bisect_right(values, value) / len(values) if values else 0


def features(transactions: list[Transaction]) -> list[dict]:
    """Compute strictly prior features per account; same-timestamp rows are peers."""
    history = defaultdict(lambda: deque(maxlen=250))
    windows = defaultdict(deque)
    window_matches = defaultdict(Counter)
    window_failures = Counter()
    merchants = defaultdict(set)
    rows = sorted(transactions, key=lambda tx: (tx.timestamp, tx.transaction_id))
    result = []
    i = 0
    while i < len(rows):
        j = i + 1
        while j < len(rows) and rows[j].timestamp == rows[i].timestamp:
            j += 1
        batch = rows[i:j]
        now = datetime.fromisoformat(batch[0].timestamp)
        for tx in batch:
            key = tx.account_id
            recent = windows[key]
            while recent and recent[0][0] < now - timedelta(minutes=15):
                _, expired = recent.popleft()
                match = (expired.amount_minor, expired.merchant)
                window_matches[key][match] -= 1
                if not window_matches[key][match]:
                    del window_matches[key][match]
                window_failures[key] -= int(expired.status == "FAILED")
            amounts = [prior.amount_minor for prior in history[key] if prior.direction == tx.direction and prior.is_posted]
            typical = median(amounts) if amounts else None
            ratio = tx.amount_minor / typical if typical and len(amounts) >= 8 else None
            same = window_matches[key][(tx.amount_minor, tx.merchant)]
            failures = window_failures[key]
            prior_count = len(history[key])
            result.append({
                "transaction_id": tx.transaction_id,
                "timestamp": tx.timestamp,
                "account_id": key,
                "merchant": tx.merchant,
                "amount_minor": tx.amount_minor,
                "channel": tx.channel,
                "status": tx.status,
                "direction": tx.direction,
                "prior_count": prior_count,
                "amount_ratio": ratio,
                "prior_15m": len(recent),
                "same_15m": same,
                "failed_15m": failures,
                "new_merchant": prior_count >= 8 and tx.merchant not in merchants[key],
                "hour_utc": now.hour,
            })
        for tx in batch:
            history[tx.account_id].append(tx)
            windows[tx.account_id].append((now, tx))
            window_matches[tx.account_id][(tx.amount_minor, tx.merchant)] += 1
            window_failures[tx.account_id] += int(tx.status == "FAILED")
            merchants[tx.account_id].add(tx.merchant)
        i = j
    return result


def rule_score(row: dict) -> dict:
    reasons = []
    def flag(code: str, evidence: str) -> None:
        reasons.append({"code": code, "points": RULE_WEIGHTS[code], "evidence": evidence})
    if row["amount_ratio"] is not None and row["amount_ratio"] >= 5:
        flag("unusual_amount", f"{row['amount_ratio']:.1f}x median of prior same-direction settled payments")
    if row["prior_15m"] >= 5:
        flag("velocity", f"{row['prior_15m']} prior transactions within 15 minutes")
    if row["new_merchant"]:
        flag("new_merchant", "merchant not previously observed on this account")
    if row["failed_15m"] >= 2:
        flag("recent_failures", f"{row['failed_15m']} prior failed attempts in window")
    if row["same_15m"] >= 2:
        flag("repeated_amount", f"{row['same_15m']} prior equal amounts at same merchant")
    if row["amount_minor"] >= 1_000_000:
        flag("large_absolute", "amount >= SAR 10,000 (demo threshold)")
    score = min(100, sum(reason["points"] for reason in reasons))
    return {**row, "score": score, "reasons": reasons, "risk_band": "HIGH" if score >= 60 else "MEDIUM" if score >= 30 else "LOW"}


def rule_alerts(transactions: list[Transaction]) -> list[dict]:
    return [rule_score(row) for row in features(transactions)]


def feature_vector(row: dict) -> list[float]:
    angle = 2 * math.pi * row["hour_utc"] / 24
    return [
        math.log1p(row["amount_minor"] / 100),
        math.log1p(row["amount_ratio"] or 0),
        float(row["prior_15m"]),
        float(row["same_15m"]),
        float(row["failed_15m"]),
        float(row["new_merchant"]),
        math.sin(angle),
        math.cos(angle),
        float(row["direction"] == "OUT"),
        float(row["channel"] == "ECOM"),
    ]


def anomaly_model(rows: list[dict], seed: int = 42) -> dict:
    """Train on earlier timestamps, calibrate scores on past training samples.

    Percentiles are relative ranks, not fraud probabilities. No future training.
    """
    if len(rows) < 80:
        return {"available": False, "reason": "at least 80 transactions required"}
    try:
        from sklearn.ensemble import IsolationForest
    except ImportError:
        return {"available": False, "reason": "install optional scikit-learn dependency"}
    rows = sorted(rows, key=lambda row: (row["timestamp"], row["transaction_id"]))
    split = rows[int(len(rows) * .7)]["timestamp"]
    training = [row for row in rows if row["timestamp"] < split]
    holdout = [row for row in rows if row["timestamp"] >= split]
    if len(training) < 50 or len(holdout) < 10:
        return {"available": False, "reason": "insufficient distinct timestamps for chronological split"}
    model = IsolationForest(n_estimators=100, random_state=seed, contamination="auto", n_jobs=1)
    train_x = [feature_vector(row) for row in training]
    model.fit(train_x)
    reference = sorted(-float(value) for value in model.score_samples(train_x))
    scores = [-float(value) for value in model.score_samples([feature_vector(row) for row in holdout])]
    ranked = []
    for row, score in zip(holdout, scores):
        percentile = round(100 * _percentile(reference, score), 2)
        ranked.append({
            "transaction_id": row["transaction_id"],
            "timestamp": row["timestamp"],
            "merchant": row["merchant"],
            "amount_minor": row["amount_minor"],
            "anomaly_percentile": percentile,
            "rule_score": row.get("score"),
        })
    ranked.sort(key=lambda row: (-row["anomaly_percentile"], row["transaction_id"]))
    return {
        "available": True,
        "algorithm": "Isolation Forest",
        "training_count": len(training),
        "holdout_count": len(holdout),
        "split_timestamp": split,
        "seed": seed,
        "ranked": ranked,
        "interpretation": "relative anomaly rank against training observations, not probability of fraud",
    }


def evaluate_labels(predictions: list[dict], labels: dict[str, bool], key: str, threshold: float) -> dict:
    """Evaluate only IDs with known labels; synthetic labels are not ground truth in production."""
    tp = fp = tn = fn = 0
    for row in predictions:
        label = labels.get(row["transaction_id"])
        if label is None:
            continue
        predicted = row[key] >= threshold
        if predicted and label:
            tp += 1
        elif predicted:
            fp += 1
        elif label:
            fn += 1
        else:
            tn += 1
    precision = safe_ratio(tp, tp + fp)
    recall = safe_ratio(tp, tp + fn)
    return {
        "threshold": threshold,
        "evaluated": tp + fp + tn + fn,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "f1": safe_ratio(2 * tp, 2 * tp + fp + fn),
        "false_positive_rate": safe_ratio(fp, fp + tn),
    }


def alert_summary(rows: list[dict]) -> dict:
    counts = {"LOW": 0, "MEDIUM": 0, "HIGH": 0}
    rules = defaultdict(int)
    for row in rows:
        counts[row["risk_band"]] += 1
        for reason in row["reasons"]:
            rules[reason["code"]] += 1
    return {
        "counts": counts,
        "rule_hits": dict(sorted(rules.items())),
        "high_share": safe_ratio(counts["HIGH"], len(rows)),
    }
