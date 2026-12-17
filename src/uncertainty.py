"""Paired bootstrap: how sure are we that the model beats the best baseline on the test set?

    python src/uncertainty.py --predictions models/<name>_test_predictions.csv --model <name> --baseline <name>
                              [--n-boot 2000] [--seed 7] [--out models/<name>_uncertainty.json]
    python src/uncertainty.py --self-test

The independent unit is the asteroid: the training table has one row per resolved asteroid (M6 serving_asteroid,
duplicate NASA ids counted once), so resampling test rows with replacement resamples asteroids. Each bootstrap
sample is drawn once and BOTH models are scored on it ("paired"), so the interval is for the difference itself,
not two separate intervals compared by eye.

Input: the test-set predictions written by train_model.py, one row per test asteroid:
    asteroid_key, y_true, <model>_score, <model>_pred, <baseline>_score, <baseline>_pred
<name>_score is a probability or any score where higher means "more likely hazardous" (for PR-AUC); <name>_pred is
the 0/1 decision at the threshold the model card reports (for precision, recall, F1). A baseline without a score
(e.g. a constant) may repeat its prediction as its score.

Output: point estimates on the full test set, the mean difference, a 95% percentile interval for each metric's
difference (model - baseline), and the share of resamples in which the model is not better. It reads the CSV
only; it never trains, refits or looks at the training rows.
"""
import argparse
import csv
import json
import sys
from pathlib import Path

import numpy as np
from sklearn.metrics import average_precision_score, f1_score, precision_score, recall_score

N_BOOT = 2000           # 2,000 resamples: the 2.5% / 97.5% percentiles move by well under 0.005 between seeds
SEED = 7                # fixed, so the interval in the report can be reproduced exactly
CONFIDENCE = 0.95
METRICS = ("pr_auc", "f1", "precision", "recall")


def scores(y, score, pred):
    """The four metrics on one sample. PR-AUC is NaN when the sample has no positive (undefined)."""
    has_positive = y.any()
    return {
        "pr_auc": average_precision_score(y, score) if has_positive else float("nan"),
        "f1": f1_score(y, pred, zero_division=0),
        "precision": precision_score(y, pred, zero_division=0),
        "recall": recall_score(y, pred, zero_division=0) if has_positive else float("nan"),
    }


def read_predictions(path, model, baseline):
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{path}: no rows")
    needed = ["asteroid_key", "y_true"] + [f"{m}_{k}" for m in (model, baseline) for k in ("score", "pred")]
    missing = [c for c in needed if c not in rows[0]]
    if missing:
        raise ValueError(f"{path}: missing columns {missing}; has {list(rows[0])}")
    keys = [r["asteroid_key"] for r in rows]
    if len(set(keys)) != len(keys):
        raise ValueError(f"{path}: {len(keys) - len(set(keys))} repeated asteroid_key: the unit must appear once")
    y = np.array([int(r["y_true"]) for r in rows])
    if set(np.unique(y)) - {0, 1}:
        raise ValueError(f"{path}: y_true must be 0 or 1")
    col = lambda name, cast: np.array([cast(r[name]) for r in rows])
    return (y,
            col(f"{model}_score", float), col(f"{model}_pred", int),
            col(f"{baseline}_score", float), col(f"{baseline}_pred", int))


def paired_bootstrap(y, model_score, model_pred, base_score, base_pred, n_boot=N_BOOT, seed=SEED):
    rng = np.random.default_rng(seed)
    n = len(y)
    point_model = scores(y, model_score, model_pred)
    point_base = scores(y, base_score, base_pred)
    diffs = {m: [] for m in METRICS}
    skipped = 0
    for _ in range(n_boot):
        idx = rng.integers(0, n, n)          # one draw of asteroids, used for both models
        yb = y[idx]
        if not yb.any():                     # no positive: PR-AUC and recall undefined for both
            skipped += 1
            continue
        a = scores(yb, model_score[idx], model_pred[idx])
        b = scores(yb, base_score[idx], base_pred[idx])
        for m in METRICS:
            diffs[m].append(a[m] - b[m])
    low, high = (1 - CONFIDENCE) / 2 * 100, (1 + CONFIDENCE) / 2 * 100
    result = {
        "unit": "asteroid (one test row each)",
        "n_test": int(n),
        "n_test_positives": int(y.sum()),
        "base_rate_test": round(float(y.mean()), 4),
        "n_boot": n_boot,
        "n_boot_used": n_boot - skipped,
        "seed": seed,
        "confidence": CONFIDENCE,
        "metrics": {},
    }
    for m in METRICS:
        d = np.array(diffs[m])
        result["metrics"][m] = {
            "model": round(point_model[m], 4),
            "baseline": round(point_base[m], 4),
            "difference": round(point_model[m] - point_base[m], 4),
            "ci_low": round(float(np.percentile(d, low)), 4),
            "ci_high": round(float(np.percentile(d, high)), 4),
            "share_model_not_better": round(float((d <= 0).mean()), 4),
        }
    return result


def print_result(result, model, baseline):
    print(f"PAIRED BOOTSTRAP · {model} vs {baseline} · unit: {result['unit']}")
    print(f"test asteroids {result['n_test']:,}, positives {result['n_test_positives']:,} "
          f"(base rate {result['base_rate_test']:.1%}); {result['n_boot_used']:,} of {result['n_boot']:,} "
          f"resamples used, seed {result['seed']}")
    print(f"{'metric':<10} {'model':>8} {'baseline':>9} {'diff':>8}   {result['confidence']:.0%} interval of diff"
          f"   share model not better")
    for m, r in result["metrics"].items():
        print(f"{m:<10} {r['model']:>8.4f} {r['baseline']:>9.4f} {r['difference']:>+8.4f}   "
              f"[{r['ci_low']:+.4f}, {r['ci_high']:+.4f}]   {r['share_model_not_better']:.3f}")


def self_test():
    """Two known cases: a model equal to the baseline (interval must contain 0), and an informative model
    against a constant baseline (interval must be above 0). Synthetic data, nothing read from disk."""
    rng = np.random.default_rng(0)
    n = 1000
    y = (rng.random(n) < 0.28).astype(int)                        # the training table's base rate, 28%
    informative = np.clip(y * 0.4 + rng.random(n) * 0.6, 0, 1)    # higher for positives, overlapping
    constant = np.full(n, y.mean())
    ok = True

    same = paired_bootstrap(y, informative, (informative > 0.5).astype(int),
                            informative, (informative > 0.5).astype(int), n_boot=500)
    r = same["metrics"]["pr_auc"]
    case1 = r["ci_low"] <= 0 <= r["ci_high"]
    print(f"1. model = baseline: PR-AUC diff interval [{r['ci_low']:+.4f}, {r['ci_high']:+.4f}] contains 0: "
          f"{'PASS' if case1 else 'FAIL'}")

    better = paired_bootstrap(y, informative, (informative > 0.5).astype(int),
                              constant, np.zeros(n, dtype=int), n_boot=500)
    r = better["metrics"]["pr_auc"]
    case2 = r["ci_low"] > 0
    print(f"2. informative model vs constant: PR-AUC diff interval [{r['ci_low']:+.4f}, {r['ci_high']:+.4f}] "
          f"above 0: {'PASS' if case2 else 'FAIL'}")

    again = paired_bootstrap(y, informative, (informative > 0.5).astype(int),
                             constant, np.zeros(n, dtype=int), n_boot=500)
    case3 = again == better
    print(f"3. same seed gives the same interval: {'PASS' if case3 else 'FAIL'}")
    ok = case1 and case2 and case3
    print(f"SELF-TEST {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Paired bootstrap of model - baseline on the test set.")
    parser.add_argument("--predictions", type=Path, help="test predictions CSV, one row per asteroid")
    parser.add_argument("--model", help="column prefix of the model")
    parser.add_argument("--baseline", help="column prefix of the best baseline")
    parser.add_argument("--n-boot", type=int, default=N_BOOT)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--out", type=Path, help="write the result as JSON (for the model card)")
    parser.add_argument("--self-test", action="store_true", help="check the method on synthetic data")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if not (args.predictions and args.model and args.baseline):
        parser.error("--predictions, --model and --baseline are required")
    try:
        data = read_predictions(args.predictions, args.model, args.baseline)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 1
    result = paired_bootstrap(*data, n_boot=args.n_boot, seed=args.seed)
    result.update({"model": args.model, "baseline": args.baseline, "predictions": args.predictions.as_posix()})
    print_result(result, args.model, args.baseline)
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"written: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
