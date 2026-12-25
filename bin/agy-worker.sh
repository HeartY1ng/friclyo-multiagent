#!/bin/bash
# agy 工人入口：复用宿主占轮、捕获、回执和版本锁，保留宿主 HOME 以维持登录。
# 方案 B：只用 agy 自带沙箱；settings 尽量挡文件工具，不保证阻止本机文件读取。
# 用法：<任务> <轮> <卡> <模型> [档位] [超时，默认1800]；超时码 124。
set -u
umask 077

# 先验参数再读配置，避免坏参数占用轮次或触发 CLI。
if [ "$#" -lt 4 ] || [ "$#" -gt 6 ]; then
  echo '用法：agy-worker.sh <任务> <轮> <卡> <模型> [档位] [超时秒]' >&2; exit 2
fi
for argument in "$@"; do
  case "$argument" in -*) echo "不支持选项：$argument" >&2; exit 2 ;; esac
done
TASK_ID="$1"; RUN_ID="$2"; TASK_FILE="$3"; MODEL="$4"; EFFORT="${5:-}"; TIMEOUT_SEC="${6:-1800}"
for value in "$TASK_ID" "$RUN_ID"; do
  [[ "$value" =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*$ ]] || { echo '任务/轮次编号无效' >&2; exit 2; }
done
[[ "$MODEL" =~ ^[A-Za-z0-9_][A-Za-z0-9._/-]*$ ]] || { echo '模型名称无效' >&2; exit 2; }
case "$EFFORT" in ''|low|medium|high|xhigh|max) ;; *) echo 'agy 档位只接受 low|medium|high|xhigh|max 或空串' >&2; exit 2 ;; esac
[[ "$TIMEOUT_SEC" =~ ^[1-9][0-9]*$ ]] || { echo '超时秒数必须为正整数' >&2; exit 2; }
[ -f "$TASK_FILE" ] || { echo '找不到任务卡' >&2; exit 2; }

# 固定到真实版本入口，持有读锁，防止发布清理删除正在使用的代码。
BIN_DIR=$(cd "$(dirname "$0")" && pwd -P) || exit 2
if [ "${FRCLYO_RELEASE_PIN:-}" != "$$:$BIN_DIR/agy-worker.sh" ]; then
  exec python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from frclyo.release import pin_worker; pin_worker(sys.argv[1], "agy", sys.argv[2:])' "$BIN_DIR" "$@"
fi
host_exec() { python3 -I -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from frclyo.execution import main; sys.exit(main())' "$BIN_DIR" "$@"; }
SETTINGS=$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from frclyo.worker import main; sys.exit(main())' "$BIN_DIR" agy) || exit 2
field() { python3 -I -c 'import json,sys; print(json.loads(sys.argv[1])[sys.argv[2]])' "$SETTINGS" "$1"; }
DATA_ROOT=$(field root) || exit 2
DELIVER=$(field deliver) || exit 2
AGY=$(field path) || exit 2
CLI_VER=$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from frclyo.models import cli_version; print(cli_version("agy"))' "$BIN_DIR") || exit 2

# 在创建和复制前验证真实路径；占轮沿用账本锁，拒绝覆盖已有目录。
RUN_DIR="$DELIVER/$TASK_ID/$RUN_ID"
python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from frclyo.isolation import validate_run; validate_run(sys.argv[2], sys.argv[3])' "$BIN_DIR" "$DATA_ROOT" "$RUN_DIR" || exit 2
if [ -e "$RUN_DIR" ]; then echo "已存在 ${RUN_DIR}，拒绝重复执行" >&2; exit 3; fi
python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from frclyo.ledger import claim_round; claim_round(sys.argv[2])' "$BIN_DIR" "$RUN_DIR" || exit 4
RUN_DIR=$(cd "$RUN_DIR" && pwd -P) || exit 4
RULE_SHA=$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from frclyo.isolation import inject_task; print(inject_task(sys.argv[2], sys.argv[3]))' "$BIN_DIR" "$TASK_FILE" "$RUN_DIR/任务.txt") || exit 4
host_exec inputs "$RUN_DIR" agy "$TASK_ID" "$RUN_ID" "$MODEL" "$EFFORT" "$RULE_SHA" || exit 2
CONTROL=$(host_exec control agy "$RUN_DIR") || exit 2
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
WORKER_PID=''

# 已创建控制证据后，所有可捕获退出都结算；监督器负责回收整个工人进程组。
cleanup() {
  local saved_rc=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [ -n "$WORKER_PID" ]; then
    kill -CONT "$WORKER_PID" 2>/dev/null || :
    kill -TERM "$WORKER_PID" 2>/dev/null || :
    wait "$WORKER_PID" 2>/dev/null || :
  fi
  host_exec finalize agy "$RUN_DIR" "$CONTROL" "$TASK_ID" "$RUN_ID" "$MODEL" "$EFFORT" \
    "$START" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$RULE_SHA" "$CLI_VER" '' "$saved_rc"
  saved_rc=$?
  host_exec summary "$CONTROL" "$RUN_DIR"
  exit "$saved_rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# .tmp 位于本轮内，符合 agy 沙箱的写范围；不新建 HOME，不叠加 seatbelt。
AGY_SETTINGS=$(python3 -I - "$BIN_DIR" "$SETTINGS" "$RUN_DIR" "$MODEL" "$EFFORT" "$START" "$TIMEOUT_SEC" "$$" <<'PY'
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from frclyo.isolation import agy_settings
from frclyo.execution import exclusive_directory, write_json
cfg, run = json.loads(sys.argv[2]), Path(sys.argv[3])
exclusive_directory(run / '.tmp')
write_json(run / '运行信息.json', {'工人': 'agy', '模型': sys.argv[4], '档位': sys.argv[5] or '默认',
    '开始': sys.argv[6], '超时秒': int(sys.argv[7]), '进程号': int(sys.argv[8])})
print(json.dumps(agy_settings(cfg['root'], run, cfg['sensitive']), ensure_ascii=False))
PY
) || exit 2

# 监督器为 agy 子进程清理密钥类环境（保留代理）；全文 -p 与 stdin 均由它读任务文件。
(
  export TMPDIR="$RUN_DIR/.tmp" TMP="$RUN_DIR/.tmp" TEMP="$RUN_DIR/.tmp"
  ARGS=("$AGY" --output-format stream-json --sandbox --dangerously-skip-permissions \
        --settings "$AGY_SETTINGS" --model "$MODEL" --print-timeout "${TIMEOUT_SEC}s")
  if [ -n "$EFFORT" ]; then ARGS+=(--effort "$EFFORT"); fi
  exec python3 -I -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from frclyo.execution import main; sys.exit(main())' \
    "$BIN_DIR" supervise agy "$CONTROL" "$TIMEOUT_SEC" "$$" 0 '' "$RUN_DIR/任务.txt" "${ARGS[@]}"
) &
WORKER_PID=$!
wait "$WORKER_PID"
RC=$?
WORKER_PID=''
exit "$RC"
