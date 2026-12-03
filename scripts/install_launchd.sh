#!/bin/bash
# launchd 사용자 에이전트 설치(매일 07:30). 이 저장소 위치를 채운 plist 를 ~/Library/LaunchAgents 에 두고 등록한다.
#   scripts/install_launchd.sh            # 설치 + 등록
#   scripts/install_launchd.sh --dry-run  # plist 만 만들어 검사하고 경로를 출력(등록하지 않음)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.electerior.g2b.daily"
TEMPLATE="$ROOT/scripts/launchd/$LABEL.plist.template"
DEST_DIR="$HOME/Library/LaunchAgents"
DEST="$DEST_DIR/$LABEL.plist"
DOMAIN="gui/$(id -u)"

[ -x "$ROOT/.venv/bin/python" ] || { echo "가상환경이 없습니다: make setup 먼저" >&2; exit 1; }
case "$ROOT" in *"&"*|*"<"*|*">"*) echo "경로에 XML 특수문자가 있습니다: $ROOT" >&2; exit 1;; esac
mkdir -p "$ROOT/data/logs"

TMP="$(mktemp -t g2b-plist)"
trap 'rm -f "$TMP"' EXIT
# 경로의 | 는 sed 구분자와 겹치지 않게 처리
sed "s|__ROOT__|${ROOT//|/\\|}|g" "$TEMPLATE" >"$TMP"
plutil -lint "$TMP"

if [ "${1:-}" = "--dry-run" ]; then
  OUT="$ROOT/data/logs/$LABEL.plist"
  cp "$TMP" "$OUT"
  echo "검사 통과. 생성본: $OUT (등록하지 않음)"
  exit 0
fi

mkdir -p "$DEST_DIR"
# 재등록으로 진행 중인 수집을 끊지 않는다. 같은 설정이면 그대로 둔다.
if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
  if cmp -s "$TMP" "$DEST"; then
    launchctl enable "$DOMAIN/$LABEL"
    echo "이미 같은 설정으로 등록됨: 매일 07:30"
    exit 0
  fi
  if launchctl print "$DOMAIN/$LABEL" | /usr/bin/grep -q 'state = running'; then
    echo "실행 중입니다. 완료 후 다시 설치하세요(진행 중인 작업은 중단하지 않음)." >&2
    exit 75
  fi
fi
# 이미 등록돼 있으면 내렸다가 다시 올린다
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
cp "$TMP" "$DEST"
chmod 644 "$DEST"
launchctl bootstrap "$DOMAIN" "$DEST"
launchctl enable "$DOMAIN/$LABEL"
echo "설치: $DEST"
echo "상태 확인:   launchctl print $DOMAIN/$LABEL | head -30"
echo "지금 한 번:  launchctl kickstart -p $DOMAIN/$LABEL"
echo "로그:        $ROOT/data/logs/run-\$(date +%Y-%m-%d).log, 요약: $ROOT/data/daily/"
