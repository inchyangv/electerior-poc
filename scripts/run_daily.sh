#!/bin/bash
# 매일 직접생산 관련 수집·탐지·공문 초안·시정 확인·보고. 외부 발송은 별도 사람 작업.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
LOGDIR="$ROOT/data/logs"
mkdir -p "$LOGDIR"
DAY="$(date +%Y-%m-%d)"
LOG="$LOGDIR/run-$DAY.log"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "가상환경 없음: make setup" >&2; exit 1; }
export G2B_RUN_ID="$("$PY" -c 'import uuid; print(uuid.uuid4().hex)')"
export PYTHONUNBUFFERED=1

echo "===== $(date '+%Y-%m-%d %H:%M:%S') 시작 ($G2B_RUN_ID) =====" >>"$LOG"
# 작업 중 유휴 잠자기를 방지한다. 전원이 꺼진 Mac을 깨우는 기능은 아니다.
# --lock-wait: 대시보드 승인·기록이 잠깐 잡은 실행 잠금 때문에 그날 실행을 건너뛰지 않도록 최대 5분 기다린다.
if [ -x /usr/bin/caffeinate ]; then
  /usr/bin/caffeinate -i "$PY" -m g2b run --since 1d --no-send --lock-wait 300 "$@" >>"$LOG" 2>&1
else
  "$PY" -m g2b run --since 1d --no-send --lock-wait 300 "$@" >>"$LOG" 2>&1
fi
RC=$?
echo "===== $(date '+%Y-%m-%d %H:%M:%S') 끝 (종료 코드 $RC) =====" >>"$LOG"
# 생성된 공문 목록(data/letters/공문목록.md). 실패해도 실행 결과에는 영향 없음
"$PY" "$ROOT/scripts/letters_index.py" >>"$LOG" 2>&1 || true

# 이번 실행 ID가 맞는 결과만 알린다. 같은 날 이전 보고를 성공으로 재사용하지 않는다.
OUT="$("$PY" - "$ROOT/data/daily/last_run.json" "$G2B_RUN_ID" "$RC" <<'PYNOTE' 2>/dev/null
import sys
from pathlib import Path
from g2b.automation import notification
print("\n".join(notification(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))))
PYNOTE
)"
TITLE="$(printf '%s\n' "$OUT" | sed -n 1p)"
MSG="$(printf '%s\n' "$OUT" | sed -n 2p)"
REPORT="$(printf '%s\n' "$OUT" | sed -n 3p)"
[ -n "$TITLE" ] || TITLE="나라장터 직접생산 점검 — 확인 필요"
[ -n "$MSG" ] || MSG="실행 종료(코드 $RC) — 로그 확인"
if [ "${G2B_NOTIFY:-1}" != "0" ] && [ -x /usr/bin/osascript ]; then
  /usr/bin/osascript - "$MSG" "$TITLE" <<'OSA' >>"$LOG" 2>&1 || true
on run argv
  display notification (item 1 of argv) with title (item 2 of argv)
end run
OSA
fi
if [ "${G2B_NOTIFY:-1}" != "0" ] && [ -n "$REPORT" ] && [ -f "$REPORT" ]; then
  /usr/bin/open "$REPORT" >>"$LOG" 2>&1 || true
fi
exit $RC
