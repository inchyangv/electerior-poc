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
