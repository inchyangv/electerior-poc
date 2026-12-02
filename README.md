# 나라장터 공고 점검 도구

나라장터 물품 입찰공고에서 법령에 어긋나 보이는 공고(특정 상표·모델 지정, 경쟁제품인데 중소기업자간 경쟁 미적용 등)를 찾아,
시정 요청 공문 초안을 만들고, 사람이 승인하면 이메일로 보낸 뒤, 공고가 실제로 고쳐졌는지 매일 확인한다.

**운영 형태: 매일 근거 붙은 추천 목록 → 사람이 승인 한 번 → 나머지(발송·수정 확인)는 자동.**
매일 아침 `data/daily/YYYY-MM-DD.html` 의 "오늘 볼 것" 카드를 읽고, 맞으면 카드의 승인 명령 한 줄
(`python -m g2b review --approve <id> --send`)로 끝낸다. 사람 없는 자동 발송 경로(정책 자동 승인)도 코드에 있지만 기본 꺼짐이며,
**평가 근거상 권하지 않는다**(2026-11-30 평가: 규칙 신뢰도 high 가 수집분 790건 중 0건, LLM 이 실제 위반을 high 확신으로 확정한 적 없음).

- 수집: 나라장터 공개 화면(로그인 없음)에서 공고와 첨부를 받는다.
- 탐지: 첨부(HWP·HWPX·PDF·DOCX·XLSX·ZIP, 스캔본 OCR)를 읽어 문구 패턴으로 후보 등급을 매기고, 선택적으로 LLM 이 2차 판정한다.
- 공문: 원문 인용(파일명 포함)과 근거 조문을 넣은 초안(MD·DOCX)과 검토 메모를 만든다.
- 수신처: 나라장터 담당자 정보와 공고 문서 본문에서 담당자 이메일을 찾고, 기관 도메인과 맞는지 확인한다.
- 발송: 이메일(Resend API 기본, SMTP 선택). 기본은 꺼짐. 시험 수신 전환으로 본인 주소에 먼저 보내 본다.
- 확인: 보낸 건의 공고를 다시 열어 정정·취소·미수정 마감을 판정한다.
- 감시: 수집이 조용히 0건이 되거나 실패율이 뛰면 '수집 이상'으로 알리고, `doctor` 로 운영 상태를 한 번에 본다.

공문이 나가는 길은 **이메일 하나**다. 이메일로 못 보내는 건(수신 주소 없음 등)은 "수동 송부 필요"로 남고,
사람이 문서24·국민신문고·팩스 등으로 접수한 뒤 `python -m g2b cases sent <id> --via 문서24` 로 기록한다.
사전규격 단계 공고는 공문 대신 **규격 의견서**를 만들고, 나라장터 의견란에 사람이 붙여 넣는다(로그인 필요 — 자동화하지 않음).

## 설치

```
make setup        # .venv, requirements.txt, Chromium, config.toml(예시 복사)
cp .env.example .env && chmod 600 .env
make test
```

선택 도구: `pdftotext`(poppler), `tesseract` + 한국어 데이터(`brew install tesseract tesseract-lang`). 없어도 나머지는 돈다.

## 설정 파일 두 개

| 파일 | 담는 것 | 저장소 |
|---|---|---|
| `config.toml` | 정책·서식: 자동 발송 켜기(`[send] enabled`), 채널, 자동 승인 조건, 공문 서식, 기관별 수신 주소 | 넣지 않음(예시 `config.example.toml`) |
| `.env` | 비밀·개인 정보: API 키, 보내는 주소, 발신자 연락처, 시험 수신 주소 | 넣지 않음(예시 `.env.example`) |

`python -m g2b` 는 시작할 때 저장소 루트의 `.env` 를 읽는다(launchd 자동 실행 포함). 이미 설정된 환경변수가 우선하고,
같은 항목은 `config.toml` 보다 `.env` 가 우선한다. 적용 상태는 `python -m g2b settings`(비밀·주소는 가림).

### .env 에 넣을 것

| 항목 | 필수 | 용도 | 없으면 |
|---|---|---|---|
| `RESEND_API_KEY` | Resend 로 보낼 때 | Resend 이메일 API 인증 | 발송 보류("발송 설정 없음") |
| `G2B_MAIL_FROM` | 보낼 때 | 보내는 주소(From). 도메인 인증 전에는 `onboarding@resend.dev` | 발송 보류 |
| `G2B_SEND_REDIRECT_TO` | 시험할 때 | 시험 수신 전환: 모든 발송을 이 주소 하나로 | 실제 수신자에게 보냄(조건 충족 시) |
| `G2B_DIGEST_TO` | 아니오 | 일일 요약 메일 주소(시험 전환 중일 때만 보냄) | `G2B_SEND_REDIRECT_TO` 로 |
| `G2B_SENDER_NAME`·`_PERSON`·`_PHONE`(또는 `_EMAIL`) | 실제 발송 시 | 공문 발신 명의·담당자·연락처 | 공문에 빈칸, 실제 자동 발송 보류 |
| `G2B_SENDER_ORG`·`_DEPT`·`_FAX`·`_ADDRESS` | 아니오 | 공문 발신란 | 빈칸 |
| `G2B_SEND_BCC` | 아니오 | 실제 발송의 발신자 사본 | 사본 없음 |
| `ANTHROPIC_API_KEY` | 실제 자동 승인 시 | LLM 2차 판정(`require_llm=true` 기본) | LLM 판정 건너뜀, 실제 자동 승인은 "LLM 판정 없음"으로 보류 |
| `G2B_SEND_CHANNEL` | 아니오 | `resend`(기본) / `smtp` | config.toml 값 |
| `G2B_SMTP_HOST`·`_PORT`·`_USER`·`_PASSWORD`·`_STARTTLS`·`_CAFILE` | SMTP 채널일 때 | SMTP 서버. 비밀번호가 비면 Keychain `g2b-smtp` | SMTP 발송 보류 |
| `G2B_RESEND_API_URL` | 아니오 | 시험용 로컬 가짜 서버 주소(http 는 localhost 만) | `https://api.resend.com` |
| `G2B_LLM_BACKEND` | 아니오 | LLM 판정 백엔드: `api`(ANTHROPIC_API_KEY) / `claude-cli`(이 Mac 의 Claude Code) / `auto` | `auto`(있는 쪽) |
| `G2B_LLM`·`_MODEL`·`_EFFORT` | 아니오 | LLM 끄기(0)·모델·추론 강도 | 기본값 |
| `G2B_OCR`·`_LANGS`·`_MAX_PAGES`, `G2B_TESSERACT`, `G2B_OCR_CACHE` | 아니오 | OCR 끄기(0)·언어·쪽수 상한·경로·캐시 | 기본값(kor+eng, 10쪽) |

### Resend 준비

1. resend.com 가입.
2. 대시보드 **API Keys** 에서 키 발급(발송 권한이면 충분) → `.env` 의 `RESEND_API_KEY`.
3. 시험: `G2B_MAIL_FROM=onboarding@resend.dev`. 도메인 인증 전에는 **계정 소유자 주소로만** 보낼 수 있으므로
   `G2B_SEND_REDIRECT_TO` 에 가입한 주소를 넣는다. 이 도구도 `@resend.dev` 발신 주소로는 실제 수신자에게 보내지 않는다.
4. 실제 발송 전: 대시보드 **Domains → Add Domain**(하위 도메인 권장, 예: `notice.example.kr`) → 보여 주는 DNS 레코드
   (SPF·DKIM 의 TXT, MX 등)를 도메인 DNS 에 그대로 넣고 인증 완료를 기다린다(보통 15분 안팎) → `G2B_MAIL_FROM` 을 그 도메인 주소로.

Resend 호출: `POST /emails`, `Authorization: Bearer`, `User-Agent`, `Idempotency-Key`(실제 발송은 `g2b-letter/<사건 ID>`, 24시간 중복 방지),
첨부는 base64(인코딩 뒤 40MB 한도 → 원본 29MB 와 `max_attach_mb` 중 작은 값을 넘는 근거 파일은 빼고 본문 끝에 목록만 적는다).
응답의 메시지 id 는 발송 기록(`sends.provider_id`)에 남는다.

### config.toml

| 구역 | 항목 |
|---|---|
| `[send]` | `enabled`(기본 false, 불리언 true 만), `channel`(resend), `auto_grades`(["A","T"]), `min_hours_before_deadline`(24), `daily_limit`(5), `require_llm`(true), `max_attach_mb`(10) |
| `[send.recipients]` | 공고에 담당자 이메일이 없을 때 쓸 주소(기관명 또는 dminsttCd → 주소). 자동 발송에는 쓰지 않는다 |
| `[send.agency_domains]` | 기관 메일 도메인 확인 목록(기관명 또는 dminsttCd → 도메인 목록). 후보: `recipients --unverified` |
| `[run]` | `llm_max`(40, 하루 LLM 판정 상한 — 공고 건수 기준, 판정 1건은 독립 호출 2회라 호출은 약 2배), `prespec_max`(150, 사전규격 수집 상한), `open_report`(false, 끝나면 HTML 보고 열기), (실행 옵션 `--config <경로>` 로 다른 설정 파일 사용 가능) `max_new`(300), `time_budget_min`(120), `max_backlog_days`(7), `log_keep_days`(30), `alert_fail_rate`(0.3), `raw_warn_gb`(20) |
| `[letter]` | 회신 기한 일수, 문서번호 규칙(`{prefix} 제{year}-{seq:03d}호`) |
| `[sender]` | 발신 정보(.env 의 `G2B_SENDER_*` 가 우선. 개인 정보는 .env 권장) |

## 시험 발송(본인 주소로 돌려 보내기)

1. `.env`: `RESEND_API_KEY`, `G2B_MAIL_FROM=onboarding@resend.dev`, `G2B_SEND_REDIRECT_TO=<본인 주소>`.
2. `config.toml`: `[send] enabled = true`.
3. 미리 보기: `python -m g2b send --check`, `python -m g2b send --dry-run --nid <id>` (`data/outbox/<id>/*.eml`).
4. 보내기: `python -m g2b send --nid <id> --yes`. 또는 `python -m g2b run --no-collect` 의 발송 단계가 조건을 통과한 검토대기 건을 보낸다.

시험 수신 전환 중 `run` 은 검토대기의 **A·T·S 공문**을 전환 주소로 보내고(초안이 바뀌지 않으면 사건당 1회, 일일 한도),
실행 끝에 **일일 요약 메일**(`[나라장터 점검] YYYY-MM-DD 후보 N건 · 검토대기 M건`: 신규 후보마다 등급·신뢰도·기관·마감·핵심 인용·
실제 발송 보류 사유, 수집 이상, 사전규격 의견 마감)을 `G2B_DIGEST_TO`(없으면 전환 주소)로 보낸다.

시험 수신 전환 중에는:

- 실제 수신자는 전환 주소 하나뿐이다. 원래 수신자·bcc 에는 어떤 경우에도 가지 않는다(메시지·봉투·전송 직전 세 곳에서 확인, 다르면 전송 거부).
- 제목 앞 `[시험]`, 원래 수신자는 본문 맨 위와 `X-Original-To` 헤더에 적힌다.
- 수신 주소가 없는 사건, 발신 명의가 빈 사건도 보낼 수 있다(공문에 빈칸 그대로). LLM 동의 조건은 적용하지 않는다.
- 사건 상태는 바뀌지 않는다(송부로 가지 않음). 기록은 `redirect` 로 남고 이후 실제 발송을 막지 않는다. 같은 내용은 파이프라인이 한 번만 보낸다.

## 실제 발송으로 넘어가기

1. Resend 발신 도메인 인증 → `.env` 의 `G2B_MAIL_FROM` 을 그 도메인 주소로.
2. `.env` 의 `G2B_SENDER_NAME`·`G2B_SENDER_PERSON`·`G2B_SENDER_PHONE` 채우기, `ANTHROPIC_API_KEY` 넣기.
3. `python -m g2b send --check` 로 각 건의 "실제 자동 승인" 판정 확인.
4. `.env` 의 `G2B_SEND_REDIRECT_TO` 를 **비운다.** `python -m g2b settings` 에서 `시험전환=아니오` 확인.
5. 다음 `run`(매일 07:30)부터 조건을 모두 만족한 건이 자동 승인 → 발송 → 송부된다. 끄려면 `config.toml` 의 `enabled = false`.

## 하루 흐름

자동(launchd, 매일 07:30): `python -m g2b run`

```
수집(전일 공고 + 사전규격 공개, 상한·시간 예산 공유) → 탐지 → LLM 판정(하루 llm_max 건, 추천 가능성 높은 순, 캐시 재사용)
  → 신규 후보 검토대기 등록·공문(또는 사전규격 의견서) 초안 → 발송 단계(기본: 점검만 / 시험 전환이면 본인 주소로)
  → 송부 건 수정 확인 → 우선순위 계산 → data/daily/YYYY-MM-DD.md·.html + 알림(오늘 볼 것·검토대기·수집 이상·실패)
```

사람이 할 일(하루 한 번):

```
open data/daily/$(date +%F).html                       # 오늘 볼 것 카드(또는 [run] open_report = true 로 자동으로 열기)
python -m g2b review --approve <id> --send             # 승인 + (자동 발송 가능한 주소면) 바로 발송
python -m g2b review                                   # 대화형: a 승인 / s 승인+발송 / r 기각 / h 보류 / n 다음
python -m g2b cases sent <id> --via 문서24              # 이메일이 아닌 길로 보낸 뒤 기록(주소 없음·M 신고 등)
python -m g2b cases close <id> --outcome 정정됨         # 정정 추정 건을 확인하고 종결
```

승인 화면은 주소가 자동 발송 가능하면 `s`(승인+발송)를 함께 보여 주고, 아니면 문서24 등 수동 접수 안내와 `cases sent` 명령을 보여 준다.
시험 수신 전환이 켜져 있으면 "실제로는 시험 주소로만 가고 상태는 승인 그대로"라고 그 자리에서 표시한다.

### 우선순위(추천 / 검토 / 참고)

| 단계 | 조건 |
|---|---|
| 추천 | 규칙 A·T·S(또는 공공 M — 지방중기청 신고용 공문이 기본) + 기관이 공식 목록·나라장터 소관구분으로 공공 확인 + LLM 독립 판정 2회 모두 "위반 가능성 높음"(인용 검증 통과, 정당 사유 없음) + 첨부를 다 받고 다 읽음 + 마감 전. **B·C·P 는 LLM 이 높음이어도 추천이 아니다**(평가: 2회 일치로도 '참고용·동등 이상' B 오탐 1건이 높음으로 통과) |
| 검토 | 규칙 후보이나 위 조건 중 하나가 빠짐 — 무엇이 빠졌는지 표시(LLM 판정 없음·1회뿐·엇갈림, 공공 확인이 이름 추정, 첨부 일부만 읽음 등) |
| 참고 | 마감 지남, 공공기관 아님, LLM 위반 가능성 낮음, 지금은 후보가 아님 |

일일 요약(md·HTML·요약 메일)·`review` 는 추천 → 검토 → 참고, 같은 단계 안에서는 마감 임박 순. 사전규격 의견 추천은 의견 마감 임박순으로 맨 위.
참고는 접어 둔다. 사건 대장에 `priority`·`priority_why` 로 남는다.

## 명령

| 명령 | 설명 |
|---|---|
| `run [--since 1d] [--no-collect] [--no-scan] [--no-llm \| --llm-cached-only] [--no-send] [--no-verify] [--config 경로]` | 일일 파이프라인. 단계별 실패 격리, `data/run.lock` 동시 실행 방지. `--llm-cached-only` 는 새 LLM 호출 없이 캐시만 |
| `collect --since 1d` / `--keywords …` / `--items …` | 공고 검색·첨부 수집 |
| `refetch --list \| --missing-state \| --nid ID …` | 첨부를 새 방식으로 다시 받기(`--list` 는 접속 안 함) |
| `scan [--llm]` | 파싱·탐지 → `data/report_g2b.md`·`.csv`, `data/findings_g2b.json` |
| `letter <id> [--to agency\|sme\|both]` | 공문 초안 → `data/letters/<id>/` |
| `review [--list \| --show ID \| --approve ID \| --reject ID --reason … \| --hold ID]` | 사람 승인 |
| `send --check [--nid …]` | 자동 승인·시험 전환 조건 점검 |
| `send --dry-run [--nid …]` | 전송 없이 `.eml`(꺼져 있어도 됨) |
| `send --test-to ADDR --nid ID` | 지정 주소로 시험 전송(전환 중이면 전환 주소로) |
| `send [--nid …] [--yes]` | 승인된 건 전송 → 송부(전환 중이면 전환 주소로, 상태 그대로) |
| `send --log` | 발송 기록(주소는 가림) |
| `send --resolve ID sent\|failed` | 결과 불명(unknown) 발송을 사람이 확인해 기록 |
| `review --approve ID [--send]` / `review --unhold ID` | 승인(+바로 발송) / 사람 보류 해제 |
| `cases close ID --outcome 정정됨\|취소됨\|"미수정 마감"` | 정정 추정 건을 사람이 확인하고 종결 |
| `review --reject-stale [--yes]` | 지금 탐지 결과로는 후보가 아닌 검토대기 건 일괄 기각 |
| `cases scan-revisions [--max-search 800] [--max-fetch 30]` | 평가용: 받아 둔 차수 000 공고의 새 차수를 찾아 대조 → `data/eval/revision_pairs.md`(나라장터 접속) |
| `cases list\|show\|open\|sent\|verify\|probe\|diff\|migrate` | 사건 대장(`data/cases.db`), 수정 확인 |
| `settings` | `.env`·`config.toml` 적용 상태 |
| `recipients [--coverage \| --nid ID … \| --unverified]` | 수신 이메일 결정 근거·확보율·확인할 기관 도메인 |
| `doctor` | 운영 점검: 도구(Chromium·tesseract kor·pdftotext), 설정, 발송 준비, 마지막 실행, launchd, 디스크 |
| `eval [--split dev\|holdout\|…]` | 평가셋(`tests/eval/labels.json`) split 별 정밀도·재현율 |

## 등급

| 등급 | 뜻 | 검토대기 등록 | 자동 발송(기본) |
|---|---|---|---|
| A | 직접생산·제조 제한 공고인데 특정 상표·모델 지정, 동등 이상 문구 없음 | 예 | 대상 |
| T | 제한 여부와 무관하게 특정 상표 강제("반드시 ○○ 제품") | 예 | 대상 |
| S | 단일 상표·모델 지정(다른 제품을 허용하는 문구 없음) | 예 | 아님(`auto_grades` 에 넣으면 대상) |
| M | 경쟁제품인데 중소기업자간 경쟁·직접생산 요구 없음 | 공공기관일 때 | 아님 |
| P | 브랜드명 없이 모델만 지정(오탐 많음) | 아니오 | 아님 |
| B | 상표·모델 기재, 동등 이상 또는 호환 문맥 | 아니오 | 아님 |
| C | 직접생산·제조 제한 공고에 브랜드명만 언급 | 아니오 | 아님 |

첨부를 받지 못했거나 연계기관 공고는 '판단 불가'로 따로 세고 등급을 매기지 않는다. 등급 목록은 `g2b/grades.py`.

탐지는 등급과 함께 **신뢰도**(`confidence`: high·medium·low, 점수), 위반을 뒷받침하는 신호(`reasons`), 정당 사유·오탐 가능성 신호
(`counter_signals`, 예: 내역서 단가 출처, 여러 제조사 열거, 발주기관 자신의 상호)를 남긴다. 보고서·일일 요약·review 화면·review.md 에 보인다.
상표 언급은 역할(`role`)로 나뉘며 요구 규격(requirement)으로 쓰인 것만 공문 근거·보류 판단에 쓴다.

## 사건 상태

```
탐지 → 검토대기 ─┬─ 승인(review:사람) ─┐
                ├─ 승인(auto-policy) ─┼→ 송부 → 확인중 → 종결(정정됨 | 취소됨 | 미수정 마감)
                └─ 기각                │
                   보류(사람, 자동 처리 제외) └ 승인 유지: 수신 주소 없음(수동 송부 필요), 확실한 전송 실패(재시도)
```

- **보류**는 사건에 남아(held) 자동 승인·발송에서 빠진다. `review --unhold <id>` 또는 승인으로 풀린다.
- **발송 안전**: 기발송 확인·일일 한도·예약을 한 트랜잭션으로(동시 실행에도 중복·한도 초과 없음), 성공 기록과 송부 전이도 한 트랜잭션.
  보냈는지 알 수 없는 실패(데이터 전송 뒤 끊김·시간 초과·5xx)는 `unknown` 으로 남겨 **다시 보내지 않는다** —
  받은편지함·서비스 기록을 확인하고 `python -m g2b send --resolve <id> sent|failed`. Bcc 만 거부된 경우는 부분 성공으로 송부.
- 발송 직전에 **최신 차수·취소**를 확인하고(수집분 → 나라장터 검색 1회, 확인 못 하면 보내지 않음), **승인한 초안과 지금 초안이 같은지**(해시) 대조한다.
  자동 승인은 초안을 먼저 다시 만들고 성공했을 때만 한다. 초안은 임시 폴더에서 다 만든 뒤 바꿔 넣고, `manifest.json` 에 적힌 첨부만 보낸다.
- `.env` 가 있는데 읽지 못하면(권한 등) 시험 수신 전환을 확인할 수 없으므로 **발송 전체를 거부**한다.

- 허용되지 않은 전이는 예외. 변경은 `history`, 재확인은 `checks`, 전송은 `sends`(mode: smtp=실제 수신자 발송 / redirect / test / dry-run).
- 행위자: 사람 승인 `review:<이름>`, 자동 승인·자동 발송 `auto-policy`, 사람이 send 로 보냄 `send:<이름>`, 수동 기록 `human:<이름>`.
- 같은 사건은 실제 수신자에게 한 번만 보낸다(전송 시작 기록이 남은 건도 다시 보내지 않는다, Resend 멱등 키 병행).
- 수정 확인: 정정공고가 나오면 이전·새 차수 텍스트를 비교해 문제 문구가 빠졌는지, 그 자리에 무엇이 들어갔는지 요약한다.
  **자동 종결은 결과가 분명할 때만**: 취소공고 → 취소됨, 정정 없이 마감 지남 → 미수정 마감. 정정이 있으면 '정정 추정'(문구 삭제·다른 모델 지정·동등 허용 추가)이나
  '문구 유지'로 적고 사람이 `cases close <id> --outcome …` 로 종결한다. 새 차수 텍스트가 비었거나 기준 차수에서 근거 문구를 못 찾으면 '확인불가'.
  확인 대상은 오래전에 확인한 사건부터 돈다.

## 자동 발송 조건과 보류 사유

`enabled = true` 이고 아래를 **모두** 만족한 검토대기 건만 사람 없이 승인 → 발송 → 송부된다(시험 전환 중이면 승인 없이 본인 주소로만).

| 조건 | 기본값 | 시험 전환에서 |
|---|---|---|
| 등급이 `auto_grades` 안 | `["A","T"]` | 적용 |
| 탐지 신뢰도 `high` | | 보지 않음 |
| 발송 설정(채널별 API 키·호스트, 보내는 주소) | | 적용 |
| 발신 명의·담당자·연락처 | | 보지 않음 |
| 수신 주소가 있고, 출처가 나라장터 담당자 정보 또는 공고 문서(담당자 문맥)이며 기관 도메인과 일치 | | 보지 않음 |
| 보내는 주소가 Resend 시험 주소(@resend.dev)가 아님 | | 보지 않음 |
| LLM 동의(`require_llm`): `llm_judge.auto_send_ok`(검증 통과, 독립 판정 2회 이상 모두 "위반 가능성 높음", 정당 사유 없음) + 판정이 지금 근거 텍스트 해시와 같음 | true | 보지 않음 |
| 사람 보류 없음, 첨부 불완전(일부만 받음) 아님, 최신 차수·취소 확인 통과 | | 사람 보류·사전규격만 |
| 입찰 마감까지 남은 시간 | 24시간 | 적용 |
| 오늘 보낸 건수(실제·시험 따로) | 5 | 적용 |
| 공문 초안이 있음 | | 적용 |

하나라도 해당하면 자동 처리하지 않고 검토대기에 둔다: 인용 근거에 호환·연동 문맥(compat), 인용이 사전규격·발주계획 첨부에서만 나옴,
기관 판정 public 이 True 가 아님, 기관 판정이 이름 기준 추정, LLM 판정이 정당 사유 가능성 '높음', 읽지 못한 첨부,
판단 불가 공고, 입찰 마감일 미상. 사유는 일일 요약과 `send --check` 에 나온다.

## 사전규격 의견

`stage == "사전규격"` 인 공고에서 A·T·S 가 나오면 사건 유형 "사전규격 의견"으로 등록한다.

- 초안: `data/letters/<id>/opinion.txt`(나라장터 사전규격 의견란에 붙여 넣는 평문, 약 2,000자 이내 — 넘치면 인용을 줄이고 법 조문은 자르지 않음),
  `opinion_letter.md/.docx`(같은 내용의 공문 형식), `review.md`, `attachments/`.
- 이메일로 보내지 않는다(발송 단계가 "수동 등록 필요"로 둔다). 등록 후 `cases sent <id> --via "나라장터 사전규격 의견"`.
- 의견 마감(공개 종료일)을 사건에 넣고 일일 요약·요약 메일 맨 위에 마감 임박순으로 보인다.
- 본 공고 연결: 수집 쪽 연결 키 → 본 공고 상세의 사전규격 등록번호(`bfSpecRegNo`) → 기관·사업명·품목 유사도. 연결되면
  사전규격 텍스트와 본 공고 텍스트를 비교해 문제 문구가 빠졌으면 "의견 반영"(종결 정정됨), 남은 채 본 공고 마감이 지나면 "미반영"(미수정 마감).

## 수신 이메일

결정 순서: 나라장터 수요기관 담당자 정보(`contact.email`) → 공고문·규격서 본문에서 찾은 담당자 주소 → `[send.recipients]`.

- 본문 추출: "담당·문의·계약·이메일·E-mail" 근처의 주소를 모으고, 계약·입찰 담당 > 공고·규격 담당 > 수요기관·사업 담당 순으로 고른다.
  전자세금계산서 안내 주소, webmaster 같은 대표 주소, 기준서·규정 문서 안의 관련단체 주소는 뺀다. 개인 메일(gmail·naver 등)은 후보로만 표시한다.
- 기관 도메인 확인: 같은 기관의 나라장터 담당자 이메일 도메인(수집분에서 학습), `[send.agency_domains]`, 국가기관·지자체·교육청·공립학교의 정부 공용 도메인(korea.kr, *.go.kr).
- 자동 발송은 출처가 나라장터 담당자 정보이거나(개인 메일 제외), 공고 문서의 담당자 문맥 주소이면서 기관 도메인이 확인될 때만. `[send.recipients]` 주소는 사람이 `send --nid` 로 보낸다.
- 근거는 `send --check`, `recipients --nid`, review.md 의 "수신 이메일" 줄에 남는다.
- 확보율(2026-11-30 수집분 489건): 나라장터 담당자 이메일 14% → 공고 문서 추출을 더해 20%, 그중 자동 발송 가능 주소 15%.
  `recipients --unverified` 로 나온 기관 도메인을 확인해 `[send.agency_domains]` 에 넣으면 자동 발송 가능 주소가 늘어난다.

## 운영 감시

- **수집 이상**: 평일 검색 결과 0건, 최근 중앙값 대비 검색 건수 급감, 상세·첨부 수집 실패율(`alert_fail_rate`) 이상, 첨부 '받지 못함' 비율 급증,
  알 수 없는 공고 종류(상세 응답 형식 변화) 비율 30% 이상이면 일일 요약 맨 위와 알림 제목에 "수집 이상"으로 띄운다.
- **연속 실패**: 실패 단계나 수집 이상이 2회 이상 이어지면 알림 제목이 "연속 N회 실패·이상"이 된다. 이력은 `data/daily/run_history.jsonl`.
- **수집 상한·이어받기**: 한 번에 `max_new` 건, `time_budget_min` 분까지만 받는다. 다 못 받으면 다음 실행이 밀린 날부터(최대 `max_backlog_days`일) 다시 훑는다
  (이미 받은 공고는 건너뛴다). 상태는 `data/run_state.json`.
- **보존**: `data/logs/run-*.log` 는 `log_keep_days` 일 지나면 run 이 지운다. `data/raw` 는 지우지 않는다 — `doctor` 가 크기와
  "종결·기각 후 30일 지난 사건 원본"(압축 보관 후보)을 보여 준다.
- **검토대기 정리**: 규칙이 바뀌어 지금은 후보가 아닌 검토대기 사건을 일일 요약에 "기각 검토"로 따로 보여 준다.
- **doctor**: `python -m g2b doctor` — 문제가 있으면 종료 코드 1.

## 공문 초안 폴더

```
data/letters/<공고번호-차수>/
  letter_agency.md / .docx   수요기관 송부용
  letter_sme.md / .docx      지방중소벤처기업청 신고용(M 은 함께 만든다)
  review.md                  검토 메모(공문에 넣지 않음)
  attachments/               인용한 첨부 원본 사본(ZIP 안의 파일은 꺼내서)
data/outbox/<id>/*.eml       send --dry-run 결과
```

## 근거 법령

`data/law/` 에 원문(`scripts/fetch_laws.py` 로 갱신). 공문의 조문 문구(`g2b/letter.py` 의 `LAW`)는 원문 대조를 마친 것이다.

- 특정 상표·모델 지정 금지: (계약예규) 정부 입찰·계약 집행기준 제5조제4항제5호, 지방자치단체 입찰 및 계약집행기준 '계약담당자 주의사항'
- 경쟁제품 계약방법: 판로지원법 제7조제1항, 예외는 시행령 제7조제1항
- 직접생산 확인: 판로지원법 제9조제1항, 취소 사유는 제11조제2항제3호
- 개선 권고·입찰절차 중지: 판로지원법 제21조
- 이의신청: 국가계약법 제28조, 지방계약법 제34조

경쟁제품 지정 목록: `data/competition_products_2026.json`(`scripts/fetch_competition_products.py`).

## 구조

```
g2b/
  __main__.py    명령 분기·.env 읽기     pipeline.py   일일 파이프라인
  browser.py     수집(Playwright)       extract.py    첨부 → 텍스트         ocr.py  스캔본 OCR
  detect.py      탐지 규칙(brands.toml)  institution.py 기관 유형·국가/지방
  cli.py         scan·보고서·refetch     llm_judge.py  LLM 2차 판정(선택)    evalset.py 평가셋
  letter.py      공문 초안              review.py     사람 승인
  send.py        이메일 발송(Resend·SMTP)·자동 승인 정책·시험 전환(외부 전송은 이 파일에만)
  recipients.py  수신 이메일 결정(나라장터 담당자·공고 문서·config, 기관 도메인 확인)
  ops.py         수집 건전성·이어받기·실행 이력·로그 보존      doctor.py  운영 점검
  cases.py       사건 대장·수정 확인      config.py     config.toml·.env    grades.py 등급 목록
scripts/  run_daily.sh, install_launchd.sh, uninstall_launchd.sh, launchd/, fetch_*.py
tests/    시험(네트워크 없음: SMTP·HTTP 가짜, 로컬 127.0.0.1 소켓만), tests/eval/labels.json
data/     수집·탐지·사건·초안·발송·로그(저장소 밖)
```

## 알려진 한계

- 수신 이메일을 찾는 공고는 일부다(수집분 20%, 자동 발송 가능 15%). 없으면 `[send.recipients]` 에 넣거나 수동 송부.
- 공문은 이메일로만 보낸다. 문서24·국민신문고·팩스는 사람이 접수하고 `cases sent --via` 로 기록한다.
- 나라장터 공개 검색은 최신 차수만 보여 준다. 차이 요약의 이전 차수는 처음 수집한 텍스트를 쓴다.
- 연계기관 공고와 조달청 대행 공고 일부는 첨부를 받지 못한다('판단 불가').
- 암호 걸린 HWP는 읽지 못한다. HWPX 공문 출력은 양식 파일을 받은 뒤로 미뤘다.
- 탐지는 문구 패턴이다. 실제 자동 발송을 켜면 보류 사유에 걸리지 않은 오탐은 사람 확인 없이 나간다.
- 나라장터 화면이 바뀌면 `g2b/browser.py` 의 선택자를 다시 맞춰야 한다.

## 문제 해결

| 증상 | 확인할 곳 |
|---|---|
| 설정이 안 먹음 | `python -m g2b settings` |
| 자동 실행 결과 | `data/daily/YYYY-MM-DD.md`, `data/daily/last_run.json` |
| 실행 로그 | `data/logs/run-YYYY-MM-DD.log`, `data/logs/launchd.{out,err}.log` |
| 왜 안 보냈나 | `python -m g2b send --check`, 요약의 '발송' 절 |
| 무엇을 보냈나 | `python -m g2b send --log`, `python -m g2b cases show <id>` |
| 전체 점검 | `python -m g2b doctor` |
| 요약에 "LLM 판정 연속 실패 N회" | `python -m g2b doctor`(LLM 백엔드), `claude` 로그인 다시 하기 또는 `.env` 의 `ANTHROPIC_API_KEY`. doctor 는 로그인 만료일을 직접 읽지 않는다(자격 증명이 Keychain 에 있어 안전하게 읽을 방법이 없음) — 대신 연속 실패를 이상 신호로 본다 |
| 알림에 "수집 이상" | 일일 요약 맨 위 사유 → `data/logs/run-*.log`. 0건이면 나라장터 화면 구조 변화 의심(`g2b/browser.py`) |
| Resend 403 "only send testing emails to your own email address" | 발신 도메인 미인증. 시험 전환 주소를 가입 주소로 하거나 도메인 인증 |
| Resend 401/403 API key | `.env` 의 `RESEND_API_KEY` |
| "다른 실행이 진행 중" | 이전 실행이 끝났는지 확인(`data/run.lock` 은 잠금이 풀리면 무시) |

자동 실행 끄기:

```
make uninstall-launchd                                     # 등록 해제(데이터는 그대로)
launchctl print gui/$(id -u)/com.electerior.g2b.daily      # 상태
make install-launchd                                       # 다시 켜기
launchctl kickstart -p gui/$(id -u)/com.electerior.g2b.daily   # 지금 한 번
```

발송만 끄려면 `config.toml` 의 `[send] enabled = false`.

## 시험

```
make test        # = .venv/bin/python -m pytest -q tests  (외부 네트워크 사용 안 함)
make launchd-check
python -m g2b eval                    # 평가셋 split 별(all / dev / holdout / holdout_a / holdout_b) 정밀도·재현율
```

평가셋(`tests/eval/labels.json`)은 규칙을 만들 때 본 **dev** 와, 규칙을 고친 뒤 새로 수집해 라벨을 붙인 **holdout** 으로 나뉜다.
규칙 변경의 효과는 holdout 수치로 판단한다. 지표: 공문대상(A·T), 발송대상(A·T+공공기관), 자동발송(A·T+공공+high), M, P, 등급 일치, 기관 판정.
