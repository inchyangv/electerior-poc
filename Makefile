# 나라장터 직접생산 공고 점검 도구 — `make` 만 입력하면 명령 목록이 나온다.
PY := .venv/bin/python
PORT ?= 8765

.DEFAULT_GOAL := help
.PHONY: help setup doctor test dashboard dashboard-ro run-now status run run-offline review cases monitor letters \
        eval warm-cache launchd-check install-launchd uninstall-launchd

help:             ## 명령 목록
	@echo "나라장터 직접생산 공고 점검 — 자주 쓰는 명령"
	@echo
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | awk -F'\t' '{printf "  make %-18s %s\n", $$1, $$2}'
	@echo
	@echo "처음이면: make setup → make doctor → make dashboard   (자세히: README.md)"

# ---------------------------------------------------------------- 준비
setup:            ## 처음 설치: 가상환경·패키지·Chromium·설정 파일(config.toml, .env) 준비
	test -x $(PY) || python3 -m venv .venv
	$(PY) -m pip install -r requirements.txt
	$(PY) -m playwright install chromium
	test -f config.toml || cp config.example.toml config.toml
	test -f .env || (cp .env.example .env && chmod 600 .env)

doctor:           ## 도구·설정·AI 백엔드·마지막 실행·예약 상태 점검
	$(PY) -m g2b doctor

test:             ## 시험(네트워크 없음)
	$(PY) -m pytest -q tests

# ---------------------------------------------------------------- 매일 쓰는 것
dashboard:        ## 로컬 대시보드 http://127.0.0.1:8765 (PORT=8766 으로 변경, 종료 Ctrl+C)
	$(PY) -m g2b dashboard --port $(PORT)

dashboard-ro:     ## 대시보드를 조회 전용으로(승인·기록 버튼 없음)
	$(PY) -m g2b dashboard --read-only --port $(PORT)

run-now:          ## 전체 일일 작업을 지금 백그라운드로 시작(실행 중이면 중복 시작 안 함)
	$(PY) -m g2b automation start

status:           ## 진행 단계·마지막 결과·예약 상태
	$(PY) -m g2b automation status

review:           ## 터미널에서 검토대기 승인·기각·보류(대시보드와 같은 기록)
	$(PY) -m g2b review

monitor:          ## 송부한 사건의 시정·회신·다음 조치
	$(PY) -m g2b cases monitor

cases:            ## 사건 목록
	$(PY) -m g2b cases list

letters:          ## 생성된 공문 목록 → data/letters/공문목록.md
	$(PY) scripts/letters_index.py

# ---------------------------------------------------------------- 개발·유지보수
run:              ## 일일 파이프라인을 이 터미널에서 끝날 때까지 실행(로그는 data/logs/)
	bash scripts/run_daily.sh --since 1d

run-offline:      ## 수집·재확인·새 AI 호출 없이 실행(개발·시험용)
	$(PY) -m g2b run --no-collect --no-verify --llm-cached-only --no-send

eval:             ## 평가셋 회귀 확인(탐지 규칙을 바꿨을 때)
	$(PY) -m g2b eval

warm-cache:       ## 파싱 캐시만 병렬 갱신(PARSER_VERSION 을 올린 뒤 정기 실행 전에)
	$(PY) -m g2b scan --warm-cache

launchd-check:    ## 예약 실행 스크립트 문법 검사(등록 안 함)
	plutil -lint scripts/launchd/com.electerior.g2b.daily.plist.template
	bash -n scripts/run_daily.sh && bash -n scripts/install_launchd.sh && bash -n scripts/uninstall_launchd.sh
	bash scripts/install_launchd.sh --dry-run

install-launchd:  ## 매일 07:30 자동 실행 등록
	bash scripts/install_launchd.sh

uninstall-launchd: ## 자동 실행 해제(실행 중 작업도 멈추므로 make status 먼저)
	bash scripts/uninstall_launchd.sh
