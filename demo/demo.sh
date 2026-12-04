#!/usr/bin/env bash
# 端到端演示：导入题录与别名 -> 全量核算 -> 查看更正前年报 ->
# 成批更正别名（增量重算）-> 查看更正后年报与旧版本年报 -> 演示整批退回。
#
# 用法：
#   docker compose up -d --build      # 先启动服务
#   ./demo/demo.sh                    # 再运行本脚本
#
# 依赖：curl。可选 jq（没有时自动退回 python3 -m json.tool）。
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8000}"
YEAR=2024

if command -v jq >/dev/null 2>&1; then
  pretty() { jq .; }
else
  pretty() { python3 -m json.tool; }
fi

post() {  # $1 = path, $2 = json body file
  curl -sS -X POST "${BASE}$1" -H 'Content-Type: application/json' --data "@$2"
}

section() { printf '\n========== %s ==========\n' "$1"; }

section "0. 健康检查"
curl -sS "${BASE}/health" | pretty

section "1. 按年导入题录（论文号 / 作者号 / 机构原名）"
post "/imports/records" demo/payloads/records.json | pretty

section "2. 导入别名对照（机构原名 -> 归并标准名；无对照者保留原名）"
post "/imports/aliases" demo/payloads/aliases_initial.json | pretty

section "3. 全量核算，生成第 1 个份额版本（整表换新）"
curl -sS -X POST "${BASE}/admin/recompute?note=initial%20full%20recompute" | pretty

section "4. 更正前年报（精确分数 share + 展示用小数 decimal）"
curl -sS "${BASE}/reports/year/${YEAR}" | pretty

section "5. 单篇核对 P2 的份额（每篇合计应为 1）"
curl -sS "${BASE}/papers/P2" | pretty

section "6. 成批更正别名：首都儿研所 -> 北京大学（仅回查用过该别名的论文）"
CORRECT_RESP=$(post "/aliases/batch-correct" demo/payloads/alias_correction.json)
echo "${CORRECT_RESP}" | pretty
OLD_VERSION=$(echo "${CORRECT_RESP}" | python3 -c 'import sys,json; print(json.load(sys.stdin)["old_version_id"])')
NEW_VERSION=$(echo "${CORRECT_RESP}" | python3 -c 'import sys,json; print(json.load(sys.stdin)["new_version_id"])')

section "7. 更正后年报（当前版本 v${NEW_VERSION}）：合作实验室 1/6 -> 1/4，别家份额确实变了"
curl -sS "${BASE}/reports/year/${YEAR}" | pretty

section "8. 重算后旧版本 v${OLD_VERSION} 仍可查（成功后是整表换新，不是覆盖）"
curl -sS "${BASE}/versions/${OLD_VERSION}/reports/year/${YEAR}" | pretty

section "9. 版本清单（is_current 指向当前生效版本；查年报只读份额表，不重读题录）"
curl -sS "${BASE}/versions" | pretty

section "10. 整批退回演示：同一别名在批内指向不同机构 -> HTTP 400，库内无改动"
curl -sS -o /tmp/batch_conflict.json -w 'HTTP %{http_code}\n' \
  -X POST "${BASE}/aliases/batch-correct" \
  -H 'Content-Type: application/json' \
  --data @demo/payloads/alias_conflict.json
cat /tmp/batch_conflict.json | pretty

section "11. 退回后再查年报，结果与第 7 步一致，证明整批未落库"
curl -sS "${BASE}/reports/year/${YEAR}" | pretty

section "12. 核算依据对照（同篇 P2，更正前 v${OLD_VERSION} vs 更正后 v${NEW_VERSION}）"
echo "---- 12a. 更正前依据：逐作者机构原名 -> 当时归并机构 + 去重后精确份额 ----"
curl -sS "${BASE}/versions/${OLD_VERSION}/papers/P2/basis" | pretty
echo "---- 12b. 更正后依据：首都儿研所当时已归到北京大学，B 的去重机构数 3 -> 2 ----"
curl -sS "${BASE}/versions/${NEW_VERSION}/papers/P2/basis" | pretty

section "13. 未留依据即无法追溯（不存在的论文号 -> HTTP 404）"
curl -sS -o /tmp/no_basis.json -w 'HTTP %{http_code}\n' \
  "${BASE}/versions/${NEW_VERSION}/papers/NO-SUCH-PAPER/basis"
cat /tmp/no_basis.json | pretty

echo
echo "演示完成。预期差异（2024 年报）："
echo "  更正前: 清华大学=1, 北京大学=2/3, 首都儿研所=1/6, 合作实验室=1/6"
echo "  更正后: 清华大学=1, 北京大学=3/4, 合作实验室=1/4（首都儿研所被归并消失）"
echo "依据接口 /versions/{版号}/papers/{论文号}/basis："
echo "  逐作者列出机构原名与当时归并机构；作者份额按机构加总与同版该论文份额一致；"
echo "  历史依据随版冻结，不随以后导入或更正而改变。"
