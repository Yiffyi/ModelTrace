"""Evaluate held-out number sequences with the repository's fingerprint scorer."""

import argparse
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(variable, "1")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fingerprint import analyze_global_outputs  # noqa: E402


TARGET = "gpt-6.3-astra"
REJECT = "reject"


def packets(rows, source, size):
    buckets = defaultdict(list)
    for row in rows:
        bucket = row.get("account_bucket") if source == TARGET and size > 1 else "all"
        if bucket:
            buckets[bucket].append(row)

    for bucket, items in sorted(buckets.items()):
        items.sort(key=lambda row: (row.get("prompt_key") or "", row["row_id"]))
        for offset in range(0, len(items) - size + 1, size):
            group = items[offset:offset + size]
            yield bucket if bucket != "all" else None, group


def evaluate(source, size, rows, bank):
    records = []
    top1 = Counter()
    selected = Counter()
    for bucket, group in packets(rows, source, size):
        outputs = [
            {"text": row["text"], "expected_count": row["requested_count"]}
            for row in group
        ]
        score = analyze_global_outputs(outputs, bank)
        if score["used_outputs"] != size:
            raise ValueError(f"Held-out packet for {source} contains an invalid sample")
        prediction = score["prediction"]
        accepted = score["accepted_model"]
        expected = next((candidate for candidate in score["results"] if candidate["model"] == source), None)
        top1[prediction] += 1
        selected[accepted or REJECT] += 1
        records.append({
            "row_ids": [row["row_id"] for row in group],
            "account_bucket": bucket or (group[0].get("account_bucket") if source == TARGET else None),
            "first_candidate": prediction,
            "probability": score["probability"],
            "expected_probability": expected["probability"] if expected is not None else None,
            "runner_up_candidate": score["runner_up_candidate"],
            "runner_up_probability": score["runner_up_probability"],
            "unknown_probability": score["unknown_probability"],
            "accepted_model": accepted,
            "reject_reason": score["reject_reason"],
        })

    return {
        "source_in_bank": any(model["id"] == source for model in bank["models"]),
        "available_replies": len(rows),
        "packets": len(records),
        "used_replies": len(records) * size,
        "unused_replies": len(rows) - len(records) * size,
        "top1_correct": top1[source],
        "accepted_correct": selected[source],
        "accepted_incorrect": sum(count for name, count in selected.items() if name not in (source, REJECT)),
        "rejected": selected[REJECT],
        "top1_confusion": dict(sorted(top1.items())),
        "accepted_confusion": dict(sorted(selected.items())),
        "results": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", required=True, type=Path)
    parser.add_argument("--holdout", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    bank_content = args.bank.read_bytes()
    bank = json.loads(bank_content)
    holdout_content = args.holdout.read_bytes()
    rows_by_source = defaultdict(list)
    row_ids = set()
    for line in holdout_content.splitlines():
        if line.strip():
            row = json.loads(line)
            if row["row_id"] in row_ids:
                raise ValueError("Duplicate row ID in held-out samples")
            row_ids.add(row["row_id"])
            rows_by_source[row["source"]].append(row)

    metrics = {
        "bank_sha256": hashlib.sha256(bank_content).hexdigest(),
        "holdout_sha256": hashlib.sha256(holdout_content).hexdigest(),
        "operating_point": "default",
        "grouping": "Non-overlapping per size and model, same account for 6.3; sorted by prompt key and row ID.",
        "results_by_packet_size": {
            str(size): {
                source: evaluate(source, size, rows, bank)
                for source, rows in sorted(rows_by_source.items())
            }
            for size in (1, 2, 3)
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(metrics, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
