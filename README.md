# 나라장터 공고 점검 도구

나라장터 물품 입찰공고에서 법령에 어긋나 보이는 규격을 찾아, 근거가 붙은 추천 목록과 시정 요청 공문 초안을 만든다.

대표적인 대상은 이런 공고다.

- 직접생산 중소기업만 참가할 수 있는데 규격서는 대기업 제품을 요구한다.
- "반드시 ○○ 제품", "○○ 제품으로 한다"처럼 특정 상표를 강제한다.
- 동등 이상 문구 없이 완제품 하나를 상표·모델로만 적었다.
- 중소기업자간 경쟁제품인데 경쟁입찰·직접생산 요구가 없다.

**지금 범위는 탐지와 공문 작성까지다.** 공문을 보내는 것, 보낸 뒤 공고가 고쳐졌는지 확인하는 것, 사전규격 단계 수집은
만들어져 있지만 기본으로 꺼져 있다. 켜는 방법은 [운영 상세](docs/운영_상세.md)에 있다.

## 문서

| 문서 | 내용 |
|---|---|
| [안내서](docs/안내서.md) | 무엇을 하고, 무엇을 잘못으로 보고, 공문은 어떻게 생겼고, 어디로 접수하는지. 처음 읽을 문서 |
| [운영 상세](docs/운영_상세.md) | 모든 명령과 설정, 발송·수정 확인·사전규격을 켜는 법, 문제 해결 |
| [공문 서식](docs/공문서식.md) | 공문의 각 요소가 어느 조문·서식에서 왔는지 |
| [감사 보고서](docs/감사_codex_2026-11-30.md) | codex 독립 감사에서 나온 결함 29건(모두 수정) |
| [TICKET.md](TICKET.md) | 작업 이력과 남은 일 |

## 설치

```
make setup        # .venv, 의존 패키지, Chromium, config.toml(예시 복사)
make test
python -m g2b doctor
```

선택 도구는 없어도 나머지가 돈다.

- `pdftotext`(poppler): PDF를 더 잘 읽는다.
- `tesseract`와 한국어 데이터(`brew install tesseract tesseract-lang`): 스캔본 OCR.
- Claude 명령줄(`claude`) 로그인 또는 `ANTHROPIC_API_KEY`: LLM 선별과 2차 판정.

## 매일 하는 일

매일 07:30에 launchd가 `python -m g2b run`을 돌린다(`make install-launchd`로 등록).

```
수집 → 파싱 → 규칙 탐지 → LLM 선별 → LLM 2회 판정 → 사건 등록·공문 초안 → 일일 보고
```

사람이 할 일은 세 가지다.

1. 알림이 오면 `data/daily/날짜.html`의 "오늘 볼 것"을 본다.
2. 추천 건의 인용문을 원문(`data/letters/<공고번호>/attachments/`)과 대조한다.
3. `python -m g2b review`에서 승인하거나 기각한다. 승인한 공문(`letter_agency.docx`)은 직접 보낸다.

| 명령 | 쓰는 때 |
|---|---|
| `python -m g2b run` | 일일 흐름을 지금 한 번 실행 |
| `python -m g2b review` | 추천 건부터 하나씩 승인(a)·기각(r)·보류(h) |
| `python -m g2b review --list` | 대기열을 우선순위와 사유와 함께 보기 |
| `python -m g2b letter <공고번호-차수> --to both` | 공문 초안을 다시 만들기 |
| `python -m g2b eval` | 평가셋으로 탐지 정밀도·재현율 확인 |
| `python -m g2b doctor` | 도구, 설정, 마지막 실행, 자동 실행 등록 점검 |

## 우선순위

| 우선순위 | 조건 |
|---|---|
| 추천 | 규칙 등급이 A·T·S(또는 공공기관의 M), 기관이 공식 목록이나 나라장터 소관구분으로 공공 확인, LLM 판정 두 번이 모두 "위반 가능성 높음", 입찰 마감 전, 첨부가 완전 |
| 검토 | 규칙 후보이지만 위 조건 중 하나가 빠졌다. 무엇이 빠졌는지 표시된다 |
| 참고 | 마감 지남, 공공기관 아님, LLM이 낮게 봄, 현재 규칙으로는 후보 아님 |

등급의 뜻과 근거 조문은 [안내서](docs/안내서.md#무엇을-잘못으로-보나)에 있다.

## 공문

`data/letters/<공고번호-차수>/`에 만들어진다.

```
letter_agency.md / .docx   수요기관에 보내는 시정 요청
letter_sme.md / .docx      지방중소벤처기업청에 보내는 신고
review.md                  검토 메모(공문에 넣지 않음): 확인할 것, 기관 판정, LLM 판정, 인용 근거
attachments/               인용한 첨부 원본 사본
```

서식은 「행정업무의 운영 및 혁신에 관한 규정 시행규칙」 별지 제1호서식의 구조(두문·본문·결문)를 따른다.
발신 칸은 `.env`의 `G2B_SENDER_*`와 `config.toml`의 `[sender]`, `[letter]`를 채우면 들어간다. 비워 두면 괄호 자리표시로 남는다.

## 설정

- `.env`: 비밀과 개인 정보. `.env.example`을 복사해 채운다. 저장소에 올라가지 않는다.
- `config.toml`: 동작 설정. `config.example.toml`을 복사해 채운다. 저장소에 올라가지 않는다.
- `python -m g2b settings`: 적용된 값을 가려서 보여 준다.

탐지와 공문 작성에 필요한 항목은 이것뿐이다.

| 항목 | 위치 | 용도 |
|---|---|---|
| `G2B_SENDER_NAME`, `_ORG`, `_PERSON`, `_PHONE`, `_EMAIL`, `_ADDRESS` | `.env` | 공문의 발신명의와 결문 |
| `[letter] docno_prefix`, `docno_format`, `reply_days` | `config.toml` | 문서번호 규칙, 회신 기한 |
| `[run] max_new`, `time_budget_min` | `config.toml` | 하루 수집 상한(기본 1,200건, 180분) |
| `[run] llm_max`, `screen_max` | `config.toml` | 하루 LLM 판정·선별 상한 |
| `[run] model`, `extract_max` / `G2B_MODEL` | `config.toml` / `.env` | 탐지 모델(v1 기본, v2 는 구조화 추출 + 결정 규칙 — [안내서](docs/안내서.md#탐지-모델-v2선택-기본-꺼짐)), v2 하루 추출 상한 |
| `G2B_LLM=0` | `.env` | LLM 단계를 끈다 |

발송(`RESEND_API_KEY` 등)과 수정 확인, 사전규격 수집은 `[run] send`, `verify`, `prespec_max`로 켠다. 기본은 모두 꺼짐이다.

## 지금 수준

2026-12-01 기준, 공고 2,349건과 첨부 12,666개를 검사했다.

- 추천 대기열에 11건이 올라 있다. 에이전트의 원문 판정으로는 10건이 실제 공문 대상이고 그중 4건이 경계다.
- 7일치 1,559건 표본에서 추천 2건이 나왔고 둘 다 실제 위반이었다. 표본이 작다.
- 규칙만으로는 부족하다. 같은 표본에서 규칙이 A로 낸 3건은 전부 틀렸고 LLM이 막았다.
- LLM만으로도 부족하다. 동등 이상 문구가 있는 공고와 수술재료 품목표를 "높음"으로 본 적이 있다.
- 놓치는 것이 많다. 탈락 공고 199건을 무작위로 판정한 결과, 전체 재현율은 0.35(95% 0.15–0.59)로 추정된다. 추천의 정확도에는 강하고 빠짐없이 찾는 데는 약하다.
- 평가 라벨 222건은 에이전트가 붙였다. codex와 60건을 대조해 공문 대상 여부는 57건이 일치했다.

자세한 수치와 한계는 [안내서](docs/안내서.md#지금-수준과-한계)에 있다.

## 구조

```
g2b/
  browser.py      수집(Playwright, 나라장터 공개 화면)
  extract.py      첨부 → 텍스트      ocr.py        스캔본 OCR
  detect.py       규칙 탐지(brands.toml)   institution.py  기관 판정(refdata/ 공식 목록)
  screen.py       LLM 선별           llm_judge.py  LLM 2회 판정
  extractor.py    v2 구조화 추출     decide.py     v2 결정 규칙     exemplars.py  라벨 예시     v2.py  v2 실행
  priority.py     추천·검토·참고      letter.py     공문 초안
  cases.py        사건 대장           review.py     승인·기각
  pipeline.py     일일 실행           report_html.py 일일 보고
  send.py, recipients.py, prespec.py   발송·수신 주소·사전규격(기본 꺼짐)
scripts/          자동 실행 등록, 법령·경쟁제품·공공기관 목록 갱신
tests/            시험 461개, 평가 라벨 tests/eval/labels.json(505건, fresh 84건 포함)
docs/             안내서, 운영 상세, 공문 서식, 감사 보고서, 도식
data/             수집·탐지·사건·초안·로그(저장소 밖)
```

## 시험

```
make test       # .venv/bin/python -m pytest -q tests
```
