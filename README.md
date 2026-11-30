# 나라장터 공고 점검 도구

나라장터 물품 입찰공고에서 법령에 어긋나 보이는 공고(특정 상표·모델 지정, 경쟁제품인데 중소기업자간 경쟁 미적용 등)를 찾아,
시정 요청 공문 초안을 만들고, 사람의 승인 또는 정해 둔 정책에 따라 이메일로 보낸 뒤, 공고가 실제로 고쳐졌는지 매일 확인한다.

- 수집: 나라장터 공개 화면(로그인 없음)에서 공고와 첨부를 받는다.
- 탐지: 첨부(HWP·HWPX·PDF·DOCX·XLSX·ZIP 등)를 읽어 문구 패턴으로 후보 등급을 매긴다.
- 공문: 원문 인용(파일명 포함)과 근거 조문을 넣은 초안(MD·DOCX)과 검토 메모를 만든다.
- 발송: 기본은 꺼짐. 켜면 보류 사유가 하나도 없는 A·T 건만 자동 승인해 이메일로 보낸다.
- 확인: 보낸 건의 공고를 다시 열어 정정·취소·미수정 마감을 판정한다.

## 설치

```
make setup        # .venv, requirements.txt, Chromium, config.toml(예시 복사)
make test
```

선택 도구: `pdftotext`(poppler), `tesseract` + 한국어 데이터(`brew install tesseract tesseract-lang`, 스캔본 OCR),
`ANTHROPIC_API_KEY`(LLM 2차 판정). 없어도 나머지는 돈다.

## 처음 설정

### 1. config.toml

`config.example.toml` 을 복사한 `config.toml` 을 채운다. 저장소에 넣지 않는다(.gitignore).

| 구역 | 항목 | 비면 |
|---|---|---|
| `[sender]` | 발신 명의, 단체명, 담당 부서·담당자, 전화·팩스·이메일, 주소 | 공문에 빈칸. 자동 발송 불가 |
| `[letter]` | 회신 기한 일수, 문서번호 규칙(`{prefix} 제{year}-{seq:03d}호`) | 빈칸 |
| `[send]` | 자동 발송 설정(아래) | 꺼짐 |
| `[send.recipients]` | 공고에 담당자 이메일이 없을 때 쓸 주소(기관명 또는 dminsttCd → 주소) | 수동 송부 필요 |

### 2. SMTP 비밀번호(Keychain)

비밀번호는 설정 파일이나 저장소에 두지 않는다. 직접 Keychain 에 넣는다.

```
security add-generic-password -s g2b-smtp -a "<smtp_user>" -w      # 비밀번호를 묻는다
security find-generic-password -s g2b-smtp -w                       # 확인
security delete-generic-password -s g2b-smtp                        # 삭제
```

읽는 순서: 환경변수 `G2B_SMTP_PASSWORD` → Keychain `g2b-smtp`.

### 3. 자동 발송 켜기·끄기

1. `[sender]` 의 발신 명의·담당자·연락처, `[send]` 의 `smtp_host`·`smtp_port`·`smtp_user`·`smtp_from`, 필요하면 `bcc` 를 채운다.
2. 미리 본다: `python -m g2b send --check` (조건 점검), `python -m g2b send --dry-run` (`data/outbox/<id>/*.eml`).
3. 시험 전송: `enabled = true` 로 바꾼 뒤 `python -m g2b send --test-to 내주소 --nid <id>` (사건 상태는 그대로).
4. 켠 상태를 유지하면 다음 `run`(매일 07:30)부터 조건을 만족한 건이 자동으로 나간다.

끄기: `config.toml` 의 `[send] enabled = false`. 즉시 효력(다음 실행부터 점검만 하고 보내지 않는다).
`enabled` 는 TOML 불리언 `true` 일 때만 켜진다(`"true"` 문자열은 꺼짐).

## 하루 흐름

자동(launchd, 매일 07:30): `python -m g2b run`

```
수집(전일 공고) → 탐지 → LLM 판정(키 있을 때) → 신규 후보 검토대기 등록·공문 초안
  → 발송(자동 발송 켜졌을 때만: 정책 자동 승인 → 이메일 → 송부) → 송부 건 수정 확인
  → data/daily/YYYY-MM-DD.md 요약 + macOS 알림(검토대기·발송·수동 송부 필요·실패 건수)
```

사람이 할 일:

```
python -m g2b review                        # 검토대기: 승인(a) 기각(r) 보류(h)
python -m g2b send --nid <id>               # 승인한 건 이메일 발송(자동 발송 켜졌을 때)
#  또는 직접 보낸 뒤(문서24·국민신문고·팩스 등)
python -m g2b cases sent <id> --via 문서24
```

자동 정책은 사람이 승인한 건을 대신 보내지 않는다. 사람이 승인한 건은 `send --nid` 로 보내거나 직접 보낸다.

## 명령

| 명령 | 설명 |
|---|---|
| `run [--since 1d] [--no-collect] [--no-scan] [--no-llm] [--no-send] [--no-verify]` | 일일 파이프라인. 단계별 실패 격리, `data/run.lock` 동시 실행 방지, 재실행해도 사건 중복 없음 |
| `collect --since 1d` / `--keywords …` / `--items …` | 공고 검색·첨부 수집 |
| `scan [--llm]` | 파싱·탐지 → `data/report_g2b.md`·`.csv`, `data/findings_g2b.json` |
| `letter <id> [--to agency\|sme\|both]` | 공문 초안 → `data/letters/<id>/` |
| `review [--list \| --show ID \| --approve ID \| --reject ID --reason … \| --hold ID]` | 사람 승인 |
| `send --check [--nid …]` | 자동 승인 조건 점검(보류 사유) |
| `send --dry-run [--nid …]` | 전송 없이 `.eml` 생성(꺼져 있어도 됨) |
| `send --test-to ADDR --nid ID` | 지정 주소로만 시험 전송(상태 변화 없음) |
| `send [--nid …] [--yes]` | 승인된 건 전송 → 송부 |
| `send --log` | 발송 기록 |
| `cases list\|show\|open\|sent\|verify\|probe\|diff\|migrate` | 사건 대장(`data/cases.db`), 수정 확인 |
| `eval` | 평가셋(`tests/eval/labels.json`) 정밀도·재현율 |

## 등급

| 등급 | 뜻 | 검토대기 등록 | 자동 발송(기본) |
|---|---|---|---|
| A | 직접생산·제조 제한 공고인데 특정 상표·모델 지정, 동등 이상 문구 없음 | 예 | 대상 |
| T | 제한 여부와 무관하게 특정 상표 강제("반드시 ○○ 제품") | 예 | 대상 |
| M | 경쟁제품인데 중소기업자간 경쟁·직접생산 요구 없음 | 공공기관일 때 | 아님 |
| P | 브랜드명 없이 모델만 지정(오탐 많음) | 아니오 | 아님 |
| B | 상표·모델 기재, 동등 이상 또는 호환 문맥 | 아니오 | 아님 |
| C | 직접생산·제조 제한 공고에 브랜드명만 언급 | 아니오 | 아님 |

등급은 문구 패턴으로 매긴 후보다. 첨부를 받지 못했거나 연계기관 공고는 '판단 불가'로 따로 세고 등급을 매기지 않는다.
등급 목록은 `g2b/grades.py` 한 곳에서 관리한다.

## 사건 상태

```
탐지 → 검토대기 ─┬─ 승인(review:사람) ─┐
                ├─ 승인(auto-policy) ─┼→ 송부 → 확인중 → 종결(정정됨 | 취소됨 | 미수정 마감)
                └─ 기각                │
                   보류(상태 그대로)     └ 승인 유지: 수신 주소 없음(수동 송부 필요), 전송 실패(다음 실행에서 재시도)
```

- 허용되지 않은 전이는 예외. 모든 변경은 `history`, 재확인은 `checks`, 전송은 `sends` 테이블에 남는다.
- 이력의 행위자: 사람 승인 `review:<이름>`, 자동 승인·자동 발송 `auto-policy`, 사람이 send 로 보냄 `send:<이름>`, 수동 기록 `human:<이름>`.
- 송부는 승인된 건만 된다. 같은 사건은 한 번만 보낸다(전송 시작 기록이 남은 건도 다시 보내지 않는다).
- 수정 확인: 정정공고가 나오면 이전·새 차수 텍스트를 비교해 문제 문구가 빠졌는지, 그 자리에 무엇이 들어갔는지 요약한다.
  입찰 마감(`slprRcptDdlnDt`, 정정 시 새 차수 기준)이 지나도록 고쳐지지 않으면 '미수정 마감'으로 종결한다.

## 자동 발송 조건과 보류 사유

`send.enabled = true` 이고 아래를 **모두** 만족한 검토대기 건만 사람 없이 승인 → 발송 → 송부된다.

| 조건 | 기본값 |
|---|---|
| 등급이 `auto_grades` 안(M 을 넣으면 기관 판정 public=True 필수) | `["A", "T"]` |
| `[sender]` 발신 명의·담당자·연락처, `[send]` smtp_host·smtp_from 이 모두 있음 | |
| 수신 주소: 공고 수요기관 담당자 이메일 → `[send.recipients]` | |
| 입찰 마감까지 남은 시간 | `min_hours_before_deadline = 24` |
| 오늘 보낸 건수 | `daily_limit = 5` |
| 공고 초안(`letter_agency.md`)이 있음 | |

하나라도 해당하면 자동 승인하지 않고 검토대기에 둔다(사유는 일일 요약과 `send --check`):

- 인용 근거에 호환·연동 문맥(compat)
- 인용이 사전규격·발주계획 첨부에서만 나옴(공고 본문 아님)
- 기관 판정 public 이 True 가 아님(미상 포함)
- LLM 판정이 정당 사유 가능성 '높음'(인용 검증을 통과한 판정만)
- 읽지 못한 첨부가 있음
- 판단 불가 공고, 입찰 마감일 미상

메일: 제목은 공문 제목, 본문은 공문 텍스트, 첨부는 `letter_agency.docx` 와 `attachments/` 의 근거 파일(총량 `max_attach_mb`, 넘는 근거 파일은 빼고 본문 끝에 적는다), `bcc` 로 발신자 사본.

## 공문 초안 폴더

```
data/letters/<공고번호-차수>/
  letter_agency.md / .docx   수요기관 송부용(수신: 계약담당 부서장, 참조: 수요기관·공고 담당)
  letter_sme.md / .docx      지방중소벤처기업청 신고용(M 은 함께 만든다)
  review.md                  검토 메모(공문에 넣지 않음)
  attachments/               인용한 첨부 원본 사본(ZIP 안의 파일은 꺼내서)
data/outbox/<id>/*.eml       send --dry-run 결과
```

사전규격·발주계획 첨부에서 인용한 근거는 "공고 본문 아님"으로 표시한다.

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
  __main__.py    명령 분기              pipeline.py   일일 파이프라인
  browser.py     수집(Playwright)       extract.py    첨부 → 텍스트(OCR)    ocr.py
  detect.py      탐지 규칙(brands.toml)  institution.py 기관 유형·국가/지방
  cli.py         scan·보고서·파싱 캐시    llm_judge.py  LLM 2차 판정(선택)    evalset.py 평가셋
  letter.py      공문 초안              review.py     사람 승인
  send.py        이메일 발송·자동 승인 정책(외부 전송은 이 파일에만)
  cases.py       사건 대장·수정 확인      config.py     config.toml·비밀번호   grades.py 등급 목록
scripts/  run_daily.sh, install_launchd.sh, uninstall_launchd.sh, launchd/, backfill_attachments.py, fetch_*.py
tests/    시험(네트워크 없음, SMTP 는 가짜), tests/eval/labels.json
data/     수집·탐지·사건·초안·발송·로그(저장소 밖)
```

## 알려진 한계

- 공고 담당자 이메일이 있는 공고는 일부다(현재 수집분 약 18%). 없으면 `[send.recipients]` 에 넣거나 수동 송부.
- 나라장터 공개 검색은 최신 차수만 보여 준다. 차이 요약의 이전 차수는 처음 수집한 텍스트를 쓴다.
- 연계기관 공고(LH·국방 등)와 조달청 대행 공고 일부는 첨부를 받지 못한다('판단 불가').
- 암호 걸린 HWP는 읽지 못한다. HWPX 공문 출력은 양식 파일을 받은 뒤로 미뤘다.
- 지방 집행기준 인용은 2026. 7. 1. 시행본 기준이다. 현행본 항목 번호 확인이 필요하다.
- 탐지는 문구 패턴이다. 자동 발송을 켜면 보류 사유에 걸리지 않은 오탐은 사람 확인 없이 나간다.
- 나라장터 화면이 바뀌면 `g2b/browser.py` 의 선택자를 다시 맞춰야 한다.

## 문제 해결

| 증상 | 확인할 곳 |
|---|---|
| 자동 실행 결과 | `data/daily/YYYY-MM-DD.md`, `data/daily/last_run.json` |
| 실행 로그 | `data/logs/run-YYYY-MM-DD.log`, `data/logs/launchd.{out,err}.log` |
| 왜 안 보냈나 | `python -m g2b send --check`, 요약의 '발송' 절 |
| 무엇을 보냈나 | `python -m g2b send --log`, `python -m g2b cases show <id>` |
| "다른 실행이 진행 중" | 이전 실행이 끝났는지 확인. `data/run.lock` 은 잠금이 풀리면 무시된다 |
| SMTP 비밀번호 없음 | `security find-generic-password -s g2b-smtp -w` |

자동 실행 끄기:

```
make uninstall-launchd                                     # 등록 해제(데이터는 그대로)
launchctl print gui/$(id -u)/com.electerior.g2b.daily      # 상태
make install-launchd                                       # 다시 켜기
launchctl kickstart -p gui/$(id -u)/com.electerior.g2b.daily   # 지금 한 번
```

자동 발송만 끄려면 `config.toml` 의 `[send] enabled = false`.

## 시험

```
make test        # = .venv/bin/python -m pytest -q tests  (네트워크·SMTP 사용 안 함)
make launchd-check
```
