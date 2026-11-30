#!/bin/bash
# 일일 파이프라인 실행 + macOS 알림. launchd(com.electerior.g2b.daily)가 매일 07:30 에 부른다.
# 직접 실행: scripts/run_daily.sh [python -m g2b run 에 넘길 인자...]   예) scripts/run_daily.sh --no-collect
# 이메일 발송은 config.toml [send] enabled=true 일 때만 파이프라인의 발송 단계가 한다. 알림은 이 Mac 화면에만 뜬다(osascript).
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
LOGDIR="$ROOT/data/logs"
mkdir -p "$LOGDIR"
DAY="$(date +%Y-%m-%d)"
LOG="$LOGDIR/run-$DAY.log"
PY="$ROOT/.venv/bin/python"

echo "===== $(date '+%Y-%m-%d %H:%M:%S') 시작 (인자: $*) =====" >>"$LOG"
"$PY" -m g2b run "$@" >>"$LOG" 2>&1
RC=$?
echo "===== $(date '+%Y-%m-%d %H:%M:%S') 끝 (종료 코드 $RC) =====" >>"$LOG"

# 알림 문구: data/daily/last_run.json 의 검토대기 건수·실패 단계
MSG="$("$PY" - "$ROOT/data/daily/last_run.json" "$RC" <<'PY' 2>/dev/null
import json, sys
path, rc = sys.argv[1], int(sys.argv[2])
if rc == 75:
    print("다른 실행이 진행 중이라 건너뜀"); raise SystemExit
try:
    j = json.load(open(path))
except Exception:
    print(f"실행 실패(종료 코드 {rc}) — 로그 확인"); raise SystemExit
fail = j.get("failed") or []
send = f"발송 {j.get('sent', 0)}건 · 수동 송부 필요 {j.get('manual', 0)}건 · " if j.get("send_enabled") else ""
print(f"검토대기 {j.get('pending', '?')}건 · " + send + (f"실패 {len(fail)}단계({', '.join(fail)})" if fail else "실패 없음"))
PY
)"
[ -n "$MSG" ] || MSG="실행 종료(코드 $RC) — 로그 확인"
TITLE="나라장터 공고 점검"
[ "$RC" -eq 0 ] || TITLE="나라장터 공고 점검 — 확인 필요"
# 따옴표가 섞여도 깨지지 않게 인자로 넘긴다
/usr/bin/osascript - "$MSG" "$TITLE" <<'OSA' >>"$LOG" 2>&1 || true
on run argv
	display notification (item 1 of argv) with title (item 2 of argv)
end run
OSA
exit $RC
