import json,sys
d=json.load(open(sys.argv[1])); tl=d['timeline']; dur=d['args']['duration']
print("events:",[(e['sec'],e['label']) for e in d['events']])
bounds=[int(x) for x in sys.argv[2].split(',')]
for a,b in zip(bounds,bounds[1:]):
    rows=[r for r in tl if a<=r['sec']<b]; ok=sum(r['ok'] for r in rows); n=max(1,len(rows))
    p50=sorted(r['p50_ms'] for r in rows if r['ok']); mx=max([r['max_ms'] for r in rows] or [0])
    print(f"{a:>3}-{b:<3}s  {ok/n:5.1f}/s  typical p50 {p50[len(p50)//2] if p50 else 0:>5} ms  worst {mx:>6} ms  zero-ack seconds {sum(1 for r in rows if r['ok']==0)}")
print("zero-ack seconds:", [r['sec'] for r in tl if r['ok']==0 and r['sec']<=dur])
s=d['summary']; print({k:s[k] for k in ('acknowledged','retries','unknown_outcome','p50_ms','p95_ms','p99_ms','max_ms','seconds_without_ack','balance_mismatches')}); print(s['errors'])
