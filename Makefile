# 나라장터 공고 점검 도구
PY := .venv/bin/python

.PHONY: setup test run run-now status run-offline review cases letters eval launchd-check install-launchd uninstall-launchd

setup:            ## 가상환경 + 의존성 + Chromium
	test -x $(PY) || python3 -m venv .venv
	$(PY) -m pip install -r requirements.txt
	$(PY) -m playwright install chromium
	test -f config.toml || cp config.example.toml config.toml

test:             ## 시험(네트워크 없음)
	$(PY) -m pytest -q tests

run:              ## 일일 파이프라인(전일 공고 수집 포함)
	bash scripts/run_daily.sh --since 1d

run-now:          ## 전체 작업을 백그라운드로 시작(이미 실행 중이면 중복 실행 안 함)
	$(PY) -m g2b automation start

status:           ## 자동 실행 등록·진행 단계·마지막 결과
	$(PY) -m g2b automation status

run-offline:      ## 수집·나라장터 재확인 없이(개발·시험용)
	$(PY) -m g2b run --no-collect --no-verify --llm-cached-only --no-send

review:           ## 검토대기 승인·기각·보류(대화형)
	$(PY) -m g2b review

cases:
	$(PY) -m g2b cases list

letters:          ## 생성된 공문 목록 → data/letters/공문목록.md
	$(PY) scripts/letters_index.py

eval:
	$(PY) -m g2b eval

launchd-check:    ## plist·스크립트 문법 검사(설치하지 않음)
	plutil -lint scripts/launchd/com.electerior.g2b.daily.plist.template
	bash -n scripts/run_daily.sh && bash -n scripts/install_launchd.sh && bash -n scripts/uninstall_launchd.sh
	bash scripts/install_launchd.sh --dry-run

install-launchd:  ## 매일 07:30 자동 실행 등록
	bash scripts/install_launchd.sh

uninstall-launchd:
	bash scripts/uninstall_launchd.sh
