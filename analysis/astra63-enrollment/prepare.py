"""Freeze the reference split without copying account emails into report artifacts."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from fingerprint import parse_numbers

HERE = Path(__file__).resolve().parent
TARGET = 'gpt-6.3-astra'
NEIGHBORS = ('gpt-6.2-astra', 'gpt-6.2-sol')
def read(p):
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
def write(p, rows):
    p.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows))
def rank(s):
    return hashlib.sha256(('astra63-enrollment-v1/'+s).encode()).hexdigest()

def main():
    ref = read(ROOT/'data/gpt_reference.jsonl')
    previous = [r for r in ref if r['source'] != TARGET]
    candidates = read(ROOT/f'canary/effort-samples/{TARGET}.jsonl')
    by_account = defaultdict(list)
    seen = {tuple(parse_numbers(r['text'])) for r in previous}
    for r in candidates:
        if r['source'] != TARGET or r['reasoning_effort'] != 'disabled' or not r['account_email']:
            continue
        seq = tuple(parse_numbers(r['text']))
        if not r['strict_valid'] or r['truncated'] or r['timed_out'] or len(seq) < r['strict_threshold'] or seq in seen:
            continue
        seen.add(seq)
        email = r['account_email']
        by_account[email].append({k:v for k,v in r.items() if k!='account_email'})
    # Hold out the most-sampled account to allow a real three-reply trial.
    # Break ties reproducibly using opaque row IDs, independent of numeric output.
    accounts = sorted(by_account.values(), key=lambda rs:(-len(rs),rank(min(r['row_id'] for r in rs))))
    test = []
    train = []
    for i,rows in enumerate(accounts):
        if i<6:
            test.extend({**r, 'account_bucket':f'holdout-{i+1}'} for r in rows)
        else:
            train.extend(rows)
    # Same prompts held out on both near neighbors, one prompt per environment.
    prompts = defaultdict(set)
    for r in previous:
        if r['source']==NEIGHBORS[0]:
            prompts[r['condition_id']].add(r['prompt_key'])
    selected = {min(choices,key=rank) for choices in prompts.values()}
    neg = [r for r in previous if r['source'] in NEIGHBORS and r['prompt_key'] in selected]
    test.extend(neg)
    write(HERE/'holdout.jsonl',test)
    write(HERE/'training-6.3.jsonl',train)
    print('training',len(train),'6.3 holdout', len(test)-len(neg),'neighbors',len(neg))
if __name__ == '__main__':
    main()
