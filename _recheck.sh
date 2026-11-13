#!/bin/sh
echo "=== 调一次 recheck（target=recoverable）==="
curl -s --max-time 180 -X POST -H 'Content-Type: application/json' \
     -d '{"target":"recoverable"}' http://127.0.0.1:8787/api/recheck
echo
echo "=== state.recheck ==="
python3 - <<'PY'
import json
s = json.load(open('/opt/inferhub-pricer/data/state.json'))
print(json.dumps(s.get('recheck'), ensure_ascii=False))
PY
echo "=== pool（看 routable 有没有因为 recheck 变化）==="
python3 - <<'PY'
import json
s = json.load(open('/opt/inferhub-pricer/data/state.json'))
print("keys:", sorted(s))
PY
