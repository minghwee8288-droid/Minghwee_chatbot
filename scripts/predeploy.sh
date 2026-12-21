#!/usr/bin/env bash
# Pre-deploy gate: every offline suite, then the real-model eval set.
#
#   bash scripts/predeploy.sh              # all of it (the eval takes ~30 min)
#   bash scripts/predeploy.sh --skip-eval  # offline suites only
#   EVAL_MIN_PASS=90 bash scripts/predeploy.sh
#
# Exit 1 on ANY offline failure, or an eval pass rate under EVAL_MIN_PASS
# (default 95). Pending wording approvals are printed as a WARNING only.
# Run it before every `git push` to main (CLAUDE.md section 10).
#
# PREDEPLOY_SUITES / PREDEPLOY_EVAL_CMD override the commands (the self-check
# uses them to prove the exit codes); leave them unset otherwise.

set -u
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8

SKIP_EVAL=0
for arg in "$@"; do
  case "$arg" in
    --skip-eval) SKIP_EVAL=1 ;;
    *) echo "unknown argument: $arg"; exit 2 ;;
  esac
done

EVAL_MIN_PASS="${EVAL_MIN_PASS:-95}"
DEFAULT_SUITES=(
  "python scripts/smoke_nodes.py"
  "python scripts/selfcheck_flows.py"
  "python scripts/selfcheck_golive.py"
  "python scripts/selfcheck_reset_ui.py"
  "python scripts/smoke_resilience.py"
  "python scripts/selfcheck_suggest.py"
  "python scripts/selfcheck_help.py"
  "python scripts/selfcheck_kb_prep.py --offline"
  "python scripts/selfcheck_adlc.py"
)
if [ -n "${PREDEPLOY_SUITES:-}" ]; then
  IFS=';' read -r -a SUITES <<< "$PREDEPLOY_SUITES"
else
  SUITES=("${DEFAULT_SUITES[@]}")
fi
EVAL_CMD="${PREDEPLOY_EVAL_CMD:-python scripts/eval/run_eval.py --min-pass $EVAL_MIN_PASS}"

failed=0
summary=()
for cmd in "${SUITES[@]}"; do
  [ -z "$cmd" ] && continue
  echo "=============================================================="
  echo ">>> $cmd"
  if $cmd > /tmp/predeploy_suite.log 2>&1; then
    summary+=("PASS  $cmd")
  else
    failed=1
    summary+=("FAIL  $cmd")
    tail -n 40 /tmp/predeploy_suite.log
  fi
done

pending="$(python scripts/approvals.py --pending 2>/dev/null || echo '?')"

eval_line="SKIP  eval set (--skip-eval)"
if [ "$SKIP_EVAL" -eq 0 ]; then
  echo "=============================================================="
  echo ">>> $EVAL_CMD"
  if $EVAL_CMD; then
    eval_line="PASS  eval set (>= ${EVAL_MIN_PASS}%)"
  else
    failed=1
    eval_line="FAIL  eval set (< ${EVAL_MIN_PASS}%, or a network attempt)"
  fi
fi

echo
echo "================== PRE-DEPLOY GATE SUMMARY =================="
for line in "${summary[@]}"; do echo "$line"; done
echo "$eval_line"
echo "WARN  wording lines still PENDING THOMAS APPROVAL: $pending"
if [ "$failed" -eq 0 ]; then
  echo "RESULT: PASS - safe to push to main"
  exit 0
fi
echo "RESULT: FAIL - do not push"
exit 1
