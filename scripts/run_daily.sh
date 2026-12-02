#!/bin/bash
# 일일 파이프라인 실행 + macOS 알림. launchd(com.electerior.g2b.daily)가 매일 07:30 에 부른다.
# 설정: 저장소 루트의 .env(비밀·개인 정보)와 config.toml 은 python -m g2b 가 시작할 때 직접 읽는다(launchd 환경변수 불필요).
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

# 알림 문구: data/daily/last_run.json 의 검토대기·발송·수집 이상·연속 실패. 첫 줄 = 제목, 둘째 줄 = 내용
OUT="$("$PY" - "$ROOT/data/daily/last_run.json" "$RC" "$DAY" <<'PY' 2>/dev/null
import json, sys
path, rc, day = sys.argv[1], int(sys.argv[2]), sys.argv[3]
title = "나라장터 공고 점검"
if rc == 75:
    print(title); print("다른 실행이 진행 중이라 건너뜀"); raise SystemExit
try:
    j = json.load(open(path))
except Exception:
    j = {}
if j.get("day") != day:  # 오늘 요약이 없다 = 파이프라인이 끝까지 못 감
    print(title + " — 실행 실패"); print(f"오늘 요약이 만들어지지 않음(종료 코드 {rc}) — data/logs 확인"); raise SystemExit
fail = j.get("failed") or []
alerts = j.get("collect_alerts") or []
consec = int(j.get("consecutive_failures") or 0)
if not j.get("send_enabled"):
    send = ""
elif j.get("send_redirect"):
    send = f"시험 발송 {j.get('redirected', 0)}건 · "
else:
    send = f"발송 {j.get('sent', 0)}건 · 수동 송부 필요 {j.get('manual', 0)}건 · "
parts = [f"검토대기 {j.get('pending', '?')}건 · " + send + (f"실패 {len(fail)}단계({', '.join(fail)})" if fail else "실패 없음")]
if alerts:
    parts.insert(0, "수집 이상: " + alerts[0] + (f" 외 {len(alerts) - 1}건" if len(alerts) > 1 else ""))
if consec >= 2:
    title += f" — 연속 {consec}회 실패·이상"
elif alerts:
    title += " — 수집 이상"
elif fail or rc != 0:
    title += " — 확인 필요"
if j.get("llm_alert"):
    parts.append(j["llm_alert"])
    if consec < 2 and not alerts:
        title += " — LLM 판정 이상"
if j.get("today_count"):
    parts.insert(0, f"오늘 볼 것 {j['today_count']}건")
print(title); print(" / ".join(parts))
print(j.get("report_html") if j.get("open_report") else "")
PY
)"
TITLE="$(printf '%s\n' "$OUT" | sed -n 1p)"
MSG="$(printf '%s\n' "$OUT" | sed -n 2p)"
REPORT="$(printf '%s\n' "$OUT" | sed -n 3p)"
[ -n "$TITLE" ] || TITLE="나라장터 공고 점검 — 확인 필요"
[ -n "$MSG" ] || MSG="실행 종료(코드 $RC) — 로그 확인"
# 따옴표가 섞여도 깨지지 않게 인자로 넘긴다
/usr/bin/osascript - "$MSG" "$TITLE" <<'OSA' >>"$LOG" 2>&1 || true
on run argv
	display notification (item 1 of argv) with title (item 2 of argv)
end run
OSA
# [run] open_report = true 면 일일 HTML 보고를 연다(osascript 알림은 클릭 동작을 정할 수 없어서)
if [ -n "$REPORT" ] && [ -f "$REPORT" ]; then
  /usr/bin/open "$REPORT" >>"$LOG" 2>&1 || true
fi
exit $RC
