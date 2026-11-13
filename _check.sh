#!/bin/sh
echo "=== 最近 15 条审计日志 ==="
tail -15 /opt/inferhub-pricer/data/pricing.log.jsonl | python3 -c '
import json,sys
for line in sys.stdin:
    line=line.strip()
    if not line: continue
    try: r=json.loads(line)
    except Exception: continue
    msg=r.get("msg") or ""
    if not msg and r.get("event")=="decision":
        msg=f"{r.get(\"model\")} {r.get(\"action\")}/{r.get(\"reason\")} pct={r.get(\"my_pct_off\")}->{r.get(\"target_pct_off\")} 我={r.get(\"my_units\")} 对手={r.get(\"rival_units\")}"
    print(f"[{r.get(\"level\",\"info\")}] {msg[:150]}")
'
echo
echo "=== recheck 状态 ==="
python3 -c '
import json
s=json.load(open("/opt/inferhub-pricer/data/state.json"))
print("recheck:", s.get("recheck"))
print("slots:", {k:(v if isinstance(v,dict) else v) for k,v in (s.get("supply",{}).get("slots") or {}).items()})
print("swap:", list((s.get("supply",{}).get("swap") or {}).keys()))
print("zero:", s.get("supply",{}).get("zero"))
'
echo
echo "=== 版本 ==="
curl -s --max-time 15 http://127.0.0.1:8787/api/status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("version",d["version"],"| dry",d["dryRun"],"| auto",d["autoRun"],"| nextRunIn",d["nextRunIn"])'
