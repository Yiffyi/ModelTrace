"""Fit a v6 bank with the existing project builder and frozen inputs."""
import argparse
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from bank_builder import build_bank, read_rows
from rebuild_unified_bank import SOURCES

HERE = Path(__file__).resolve().parent
p = argparse.ArgumentParser()
p.add_argument('--kind', choices=['control','validation','production','gpt'], required=True)
p.add_argument('--output', type=Path, required=True)
args = p.parse_args()
target = 'gpt-6.3-astra'
holdout = [json.loads(l) for l in (HERE/'holdout.jsonl').read_text().splitlines()]
excluded = {(r['source'],r['row_id']) for r in holdout}
rows = []
for family,(name,path) in SOURCES.items():
    if args.kind == 'gpt' and family!='gpt':
        continue
    source = [r for r in read_rows(path) if r['source']!=target]
    if family=='gpt' and args.kind!='control':
        source.extend(read_rows(HERE/'training-6.3.jsonl'))
    if args.kind in ('control','validation'):
        source = [r for r in source if (r['source'],r.get('row_id')) not in excluded]
        # Exclude duplicate numeric sequences even if legacy IDs differ.
        from fingerprint import parse_numbers
        held = {tuple(parse_numbers(r['text'])) for r in holdout}
        source = [r for r in source if tuple(r['numbers']) not in held]
    rows.extend({**r,'family_id':family,'family_name':name} for r in source)
print('Fitting',args.kind,'rows',len(rows),flush=True)
bank = build_bank(rows)
args.output.write_text(json.dumps(bank,ensure_ascii=False,separators=(',',':'))+'\n')
print('Wrote',args.output,flush=True)
