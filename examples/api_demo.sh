#!/usr/bin/env bash
# 端到端 API 示例：跨版重看去重 + 整份换表前后计数变化。
# 用法：
#   ./examples/api_demo.sh            # 默认 http://127.0.0.1:8000
#   BASE_URL=http://localhost:8000 ./examples/api_demo.sh
#
# 依赖：curl、jq（jq 缺失时自动降级为原始 JSON 输出）。
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
if command -v jq >/dev/null 2>&1; then
  pretty() { jq .; }
else
  pretty() { cat; }
fi

req() {
  local method="$1" path="$2" body="${3:-}"
  echo ">>> $method $path ${body:+$body}"
  if [[ -n "$body" ]]; then
    curl -sS -X "$method" "${BASE_URL}${path}" \
      -H 'Content-Type: application/json' -d "$body" | pretty
  else
    curl -sS -X "$method" "${BASE_URL}${path}" | pretty
  fi
  echo
}

echo "================ 1. 登记长版 long 的剪辑表 ================"
# 成片 [0,120)   -> 原片 A [0,120)
# 成片 [120,180) -> 原片 B [200,260)
req PUT /cut-tables '{
  "version_id": "long",
  "segments": [
    {"edit_start": 0,   "edit_end": 120, "source_no": "A", "source_start": 0},
    {"edit_start": 120, "edit_end": 180, "source_no": "B", "source_start": 200}
  ]
}'

echo "================ 2. 登记短版 short 的剪辑表 ================"
# 成片 [0,60) -> 原片 A [30,90)；成片 [60,90) -> 原片 B [210,240)
req PUT /cut-tables '{
  "version_id": "short",
  "segments": [
    {"edit_start": 0,  "edit_end": 60, "source_no": "A", "source_start": 30},
    {"edit_start": 60, "edit_end": 90, "source_no": "B", "source_start": 210}
  ]
}'

echo "================ 3. 观众 u1 看长版，跨剪接点 [100,140) ================"
echo "# [100,120)->A[100,120)；剪接点 120 之后 [120,140)->B[200,220)"
req POST /viewings '{
  "viewer_id": "u1", "version_id": "long",
  "watch_start": 100, "watch_end": 140
}'

echo "================ 4. 同一观众 u1 改看短版（跨版重看）================"
echo "# short [0,40) -> A[30,70)，与长版在 A 的覆盖不重叠但同一人，去重"
req POST /viewings '{
  "viewer_id": "u1", "version_id": "short",
  "watch_start": 0, "watch_end": 40
}'

echo "================ 5. 观众 u2 只看短版 ================"
req POST /viewings '{
  "viewer_id": "u2", "version_id": "short",
  "watch_start": 0, "watch_end": 20
}'

echo "================ 6. 换表前：查原片 A [0,90) 覆盖 ================"
echo "# u1 长版落在 A[100,120) 不在本窗口；短版：u1->A[30,70)，u2->A[30,50)"
echo "# 预期 A[0,30):0  A[30,50):2  A[50,70):1  A[70,90):0"
req GET '/coverage?source_no=A&start=0&end=90'

echo "================ 7. 整份换表：long 第一段改映射到 A[1000,...) ================"
req PUT /cut-tables '{
  "version_id": "long",
  "segments": [
    {"edit_start": 0,   "edit_end": 120, "source_no": "A", "source_start": 1000},
    {"edit_start": 120, "edit_end": 180, "source_no": "B", "source_start": 200}
  ]
}'

echo "================ 8. 换表后：旧记录自动按新表计数 ================"
echo "# u1 的长版记录现在落在 A[1100,1120)（100+1000 起），旧位置 A[100,120) 归零"
req GET '/coverage?source_no=A&start=0&end=90'
req GET '/coverage?source_no=A&start=1100&end=1130'

echo "================ 9. 失败的换表沿用旧表（成片区间重叠，400）================"
req PUT /cut-tables '{
  "version_id": "long",
  "segments": [
    {"edit_start": 0,  "edit_end": 10, "source_no": "A", "source_start": 0},
    {"edit_start": 5,  "edit_end": 20, "source_no": "A", "source_start": 90}
  ]
}'
echo "# 复查 long 仍是 revision 2 的已提交表："
req GET /cut-tables/long
