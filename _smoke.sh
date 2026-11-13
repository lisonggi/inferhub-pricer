#!/bin/sh
# 部署后自检：先用 dry-run 跑一轮（不写任何价格），看清决策是否正确
B=http://127.0.0.1:8787
echo "=== 触发一轮演练（dry，不下发）==="
curl -s --max-time 30 -X POST -H 'Content-Type: application/json' -d '{"dry":true}' $B/api/run
echo
for i in $(seq 1 30); do
  sleep 4
  ST=$(curl -s --max-time 20 $B/api/job)
  echo "$ST" | grep -q '"state": "done"' && break
  echo "$ST" | grep -q '"state": "error"' && { echo "JOB ERROR"; echo "$ST"; break; }
done
echo "=== job ==="
curl -s --max-time 20 $B/api/job
echo
echo "=== 快照摘要 ==="
curl -s --max-time 30 $B/api/snapshot > /tmp/snap.json
python3 - <<'PY'
import json
d = json.load(open('/tmp/snap.json'))
print("summary:", json.dumps(d.get("summary"), ensure_ascii=False))
rows = d.get("rows") or []
print(f"rows={len(rows)}")
print(f"{'模型':26s}{'我':>4s}{'对手':>5s}{'档内':>5s}{'来源':>10s}{'pctOff':>8s}  {'动作':8s}{'原因':22s}")
for r in rows:
    print(f"{r['model'][:26]:26s}{str(r.get('myUnits')):>4s}{str(r.get('rivalUnits')):>5s}"
          f"{str(r.get('slotCount')):>5s}{str(r.get('myUnitsSource')):>10s}"
          f"{str(r.get('myPctOff')):>8s}  {r['action']:8s}{r['reason']:22s}")
if rows:
    print("\n示例说明:", rows[0].get("note"))
PY
