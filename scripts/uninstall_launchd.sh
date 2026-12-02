#!/bin/bash
# launchd 사용자 에이전트 제거. data/ 와 로그는 지우지 않는다.
set -euo pipefail
LABEL="com.electerior.g2b.daily"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "$DOMAIN/$LABEL"
  echo "등록 해제: $DOMAIN/$LABEL"
else
  echo "등록돼 있지 않음: $DOMAIN/$LABEL"
fi
if [ -f "$DEST" ]; then
  rm -f "$DEST"
  echo "삭제: $DEST"
fi
