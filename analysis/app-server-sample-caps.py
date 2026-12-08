import json
import math
import random
import re
import statistics
from collections import defaultdict
from pathlib import Path

from canary.detection import Detector
from fingerprint import parse_numbers

FAMILIES = ("gpt-6-astra", "gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol")
rng = random.Random(0)
rows = defaultdict(list)
for line in Path("data/gpt_reference.jsonl").open():
    row = json.loads(line)
    if row["source"] in FAMILIES and row["strict_valid"] and 308 <= row["requested_count"] <= 342:
        rows[row["source"]].append(row)
rows = dict(rows)

detector = Detector()
selected = [rng.sample(rows[source], 9) for source in FAMILIES]
source_packets = [(source, batch[i:i+3]) for source, batch in zip(FAMILIES, selected) for i in range(0, 9, 3)]
all_rows = [row for values in rows.values() for row in values]
chars = [len(row["text"]) for row in all_rows]
print("full char lengths n/min/p50/p90/p95/max", len(chars), min(chars), statistics.median(chars),
      *(statistics.quantiles(chars, n=100, method="inclusive")[p-1] for p in (90,95)), max(chars))
print("source/row ids selected", [(source,[r['row_id'] for r in packet]) for source,packet in source_packets])

def capped(text, kind, limit):
    if kind == "full":
        return text
    if kind == "chars":
        if len(text) <= limit:
            return text
        prefix = text[:limit]
        return re.sub(r"\d+\Z", "", prefix)
    values = parse_numbers(text)[:limit]
    return ",".join(map(str,values))

baseline = {}
for kind, limit in [("full", 0), ("chars", 600), ("chars", 800), ("chars", 1000), ("chars", 1200), ("chars", 1500),
                    ("numbers", 180), ("numbers", 225), ("numbers", 250), ("numbers", 300)]:
    all_accepted = sum(detector.validate_sample(capped(row["text"], kind, limit), row["requested_count"])["accepted"]
                       for row in all_rows)
    accepted1 = correct1 = same1 = confident1 = 0
    accepted3 = correct3 = same3 = confident3 = 0
    false_single = []
    for source, packet in source_packets:
        samples = []
        for row in packet:
            text = capped(row["text"], kind, limit)
            count = row["requested_count"]
            if detector.validate_sample(text, count)["accepted"]:
                sample = {"text": text, "expected_count": count}
                samples.append(sample)
                result = detector.score(source, [sample])
                key = row["row_id"]
                if kind == "full":
                    baseline[key] = result["prediction"]
                accepted1 += 1
                correct1 += result["prediction"] == source
                same1 += result["prediction"] == baseline[key]
                confident1 += result["probability"] > 0.95
                if result["prediction"] != source:
                    false_single.append((source, result["prediction"], round(result["probability"], 4)))
        if len(samples) == 3:
            result = detector.score(source, samples)
            key = tuple(r["row_id"] for r in packet)
            if kind == "full":
                baseline[key] = result["prediction"]
            accepted3 += 1
            correct3 += result["prediction"] == source
            same3 += result["prediction"] == baseline[key]
            confident3 += result["probability"] > 0.95

    print(kind, limit, f"global accepted {all_accepted}/{len(all_rows)}",
          f"single accepted/correct/same/confident {accepted1}/{correct1}/{same1}/{confident1}",
          f"packets accepted/correct/same/confident {accepted3}/{correct3}/{same3}/{confident3}",
          f"wrong singles {false_single}")
