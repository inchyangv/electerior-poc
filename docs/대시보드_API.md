# 로컬 대시보드 API

2026-12-06 구현 기준이다. 운영자가 사용하는 화면은 [대시보드 사용법](대시보드.md)을 참고한다.
이 API는 같은 컴퓨터의 대시보드 화면을 위한 내부 인터페이스다. 원격 서비스용 인증, 사용자별 권한, 버전 호환성 보장은 제공하지 않는다.
구현은 [dashboard.py](../g2b/dashboard.py), 변경 처리는 [dashboard_actions.py](../g2b/dashboard_actions.py)에 있다.

## 1. 서버와 공통 규칙

- 기본 주소는 `http://127.0.0.1:8765`다. `--port`로 포트를 바꾸며 바인딩 주소는 고정돼 있다.
- `--read-only`이면 조회만 가능하다. 정상적인 변경 요청도 403으로 거부한다.
- JSON 응답은 UTF-8이며, 오류 응답은 `{"error":"설명"}` 형식이다.
- `nid`는 `[A-Za-z0-9_-]+` 형식이다. 보통 공고번호와 차수를 결합한다.
- 시각은 로컬 컴퓨터의 시각을 사용한다. 현재 생성 시각에는 시간대 오프셋이 붙지 않으므로 UTC로 해석하지 않는다.
- API·파일 응답에 `Cache-Control: no-store`, `nosniff`, `no-referrer`, `X-Frame-Options: DENY`를 적용한다.
- 브라우저 캐시와 별개로 전체 현황은 서버에서 최대 5초간 재사용한다. 상세 조회는 최신 파일·DB를 읽는다.
- `HEAD`는 GET과 같은 경로·상태 코드를 사용하며 본문을 보내지 않는다. GET과 HEAD는 사건을 변경하거나 DB를 생성·마이그레이션하지 않는다.

## 2. 경로

| 메서드 | 경로 | 결과 |
|---|---|---|
| GET | `/` | 대시보드 HTML |
| GET | `/app.js`, `/app.css`, `/favicon.svg` | 정적 자산 |
| GET | `/api/dashboard` | 실행 현황, 집계, 사건·보고 목록 |
| GET | `/api/cases/{nid}` | 사건 상세, 근거, 문서, 이력, 변경 토큰 |
| POST | `/api/cases/{nid}/actions` | 사람이 선택한 사건 변경 |
| GET | `/files/daily/YYYY-MM-DD.html` 또는 `.md` | 날짜별 보고 |
| GET | `/files/letters/{nid}/{허용 파일}` | 공문·검토 자료 |
| GET | `/files/letters/{nid}/attachments/` | 허용된 근거 첨부의 HTML 목록 |
| GET | `/files/letters/{nid}/attachments/{하위 경로}` | 허용된 근거 첨부 |

수집 시작, 이메일 전송, 신고 제출, 파일 업로드·삭제 API는 없다. PUT·PATCH·DELETE는 405다.
GET의 알 수 없는 경로는 404이며, 출처·토큰 검사를 통과한 POST의 알 수 없는 경로는 405다.

## 3. 전체 현황 응답

`GET /api/dashboard`의 최상위 필드다.

| 필드 | 형식 | 의미 |
|---|---|---|
| `generated_at` | 문자열 | 현황을 계산한 시각 |
| `data_updated_at` | 문자열 또는 null | `findings_g2b.json` 수정 시각 |
| `run` | 객체 | 실행 상태와 예약 정보 |
| `counts` | 객체 | 현재 데이터·사건 집계 |
| `cases` | 배열 | 운영 범위에 포함된 사건. 기각·종결도 포함할 수 있다 |
| `monitoring` | 배열 | 재확인·송부·종결 사건의 시정 추적 정보 |
| `reports` | 배열 | `{day, url}` 형태의 보고 목록. 날짜 내림차순이다 |
| `undecidable_reasons` | 배열 | `{reason, count}` 형태의 판단 불가 사유별 집계 |
| `undecidable` | 배열 | `{nid, title, agency, reason}` 형태의 판단 불가 공고 |

`run`은 다음 필드를 갖는다.

| 필드 | 의미 |
|---|---|
| `state`, `running`, `phase` | 실행 상태, 실행 여부, 현재 단계 |
| `started`, `finished` | 현재 실행의 시작·종료 시각. 없으면 null이다 |
| `steps` | 단계별 `name`, `status`, `message`, `seconds` 등 실행 정보 |
| `last_result_is_current` | 마지막 결과가 현재 실행에 해당하는지 |
| `report_url` | 현재 결과에 해당하고 실제 파일이 존재하는 보고 링크. 없으면 null이다 |
| `result` | 현재 결과일 때 `{finished, today_count, review_count, failed}`. 그 외에는 null이다 |
| `schedule` | `{registered, project_matches, hour, minute}`. 예약 조회 결과가 없으면 값이 null일 수 있다 |

`completed` 또는 `attention`이면서 `last_result_is_current=true`일 때만 이번 실행 결과로 사용한다.
과거 보고 목록은 별개로 남는다. 같은 날짜에 재실행하면 날짜별 보고가 덮어써질 수 있으므로 실행별 영구 보관 목록으로 해석하지 않는다.

| `counts` 필드 | 집계 기준 |
|---|---|
| `notices` | findings에 저장된 공고 수 |
| `in_scope` | 현재 직접생산 운영 범위에 포함된 findings 수 |
| `undecidable` | 판단 불가 사유가 있는 공고 수 |
| `queue` | 표시 가능한 사건 중 검토대기·승인 상태인 사건 수 |
| `recommended`, `review`, `reference` | 대기열의 현재 추천·검토·참고 건수 |
| `excluded` | DB에 있지만 범위 조건으로 화면에서 제외된 사건 수 |
| `monitoring` | 표시 가능한 사건 중 송부·확인중 상태인 사건 수 |
| `closed` | 표시 가능한 종결 사건 수 |

`in_scope`는 위반 의심 건수가 아니다. 판단 불가·범위·사건은 서로 다른 분류이므로 임의로 더하거나 빼서 전체 건수를 맞추지 않는다.

### 사건 행

`cases[]`와 상세 응답은 다음 공통 필드를 사용한다.

| 필드 | 의미 |
|---|---|
| `nid`, `title`, `agency` | 사건 식별자, 공고명, 기관명 |
| `status`, `kind`, `grade` | 사건 상태, 공문/사전규격 의견 구분, 탐지 등급 |
| `level`, `why`, `missing`, `ok` | 현재 우선순위와 사유, 미충족·충족 조건 |
| `hours`, `deadline`, `time_left` | 마감까지 남은 시간, 마감 시각, 표시용 문구 |
| `held` | 사람이 보류했는지. 독립된 사건 상태는 아니다 |
| `updated`, `outcome` | 사건 수정 시각과 종결 결과 |

우선순위는 요청 시각 기준으로 다시 계산한다. 기본 화면의 검토대기·승인 필터는 프런트엔드가 적용한다.
`scope_excluded` 사건은 제외하며, 송부·확인중·종결 사건은 저장된 `scope_kind`로 원래 범위를 보존할 수 있다.

### 시정 추적 행

`monitoring[]`에는 `nid`, `title`, `agency`, `status`, `latest_nid`, `deadline`, `sent_at`, `sent_via`,
`checked_at`, `verdict`, `error`, `reply_due`, `reply_overdue`, `reply`, `reply_count`, `reminders`, `filed`,
`email_only`, `diff`, `action`, `cmd`가 포함된다. `status`는 종결 결과를 포함한 표시 문구일 수 있다.
`diff`는 표시용 줄 배열이며 `action`은 다음 조치 안내다. `cmd`는 안내 문자열이므로 자동 실행하지 않는다.
송부 전에 개별 재확인한 사건도 목록에 들어갈 수 있어 `monitoring.length`와 `counts.monitoring`은 다를 수 있다.

## 4. 사건 상세 응답

`GET /api/cases/{nid}`는 공통 사건 행에 다음 필드를 추가한다.

| 필드 | 의미 |
|---|---|
| `quotes` | `{source, text, kind}`. 직접생산 참가자격·규칙·AI 인용 근거 |
| `documents` | `{name, url, size, kind}`. size는 바이트이며 kind는 공문·메모/근거 원본이다 |
| `history` | `{at, action, from_status, to_status, reason}`. 오래된 이력부터 반환한다 |
| `llm` | `verdict`, `ok`, `agree`, `n_votes`, `reason`, `reasoning`. 미판정 값은 null일 수 있다 |
| `counter_signals` | 반대 근거 목록 |
| `revision` | 현재 사건·근거·이력·문서의 SHA-256 식별값 |
| `csrf_token` | 해당 서버 프로세스에서 발급한 변경 요청 토큰 |
| `actions` | 현재 상태에서 가능한 작업 이름. 조회 전용이면 빈 배열이다 |
| `read_only` | 조회 전용 실행 여부 |

없는 사건, 범위 밖 사건, 잘못된 ID는 404다. 상세 응답에 이력의 내부 `actor`·`detail` 전체를 공개하지 않는다.
상세 응답의 `actions`는 상태에 따른 후보 목록이다. 실제 변경 시 근거·잠금·문서 조건을 다시 확인하므로 버튼이 보여도 변경이 거부될 수 있다.

## 5. 변경 요청

다음 순서로 처리한다.

1. 같은 주소의 상세 API에서 최신 `revision`과 `csrf_token`을 받는다.
2. 사용자가 근거·문서와 선택한 작업을 확인한다.
3. `Origin`을 현재 서버 주소로, `X-G2B-CSRF`를 받은 토큰으로 지정한다.
4. `Content-Type: application/json`으로 작업을 한 번 제출한다.
5. 성공하면 현황·상세를 다시 조회한다. 결과를 받지 못했으면 먼저 이력을 확인한다.

다음은 **가상 사건에 대한 형식 예시**다. revision 자리표시를 실제 값으로 바꾸지 않으면 유효하지 않다.

```http
POST /api/cases/EXAMPLE-000/actions HTTP/1.1
Host: 127.0.0.1:8765
Origin: http://127.0.0.1:8765
Content-Type: application/json
X-G2B-CSRF: <상세 응답에서 받은 토큰>
```

```json
{
  "action": "hold",
  "revision": "<상세 응답에서 받은 64자 값>",
  "reason": "가상 예시: 원문을 추가 확인합니다."
}
```

클라이언트는 JSON 본문의 실제 바이트 수로 `Content-Length`를 보내야 한다. 요청 본문은 1~16,384바이트이며 chunked 전송은 지원하지 않는다.
서버의 본문 읽기 제한 시간은 10초, 화면의 변경 요청 제한 시간은 90초다. 클라이언트의 대기 중단이 DB 변경 취소를 뜻하지 않는다.

### 필드와 상태 조건

허용 필드는 `action`, `revision`, `reason`, `via`, `reference`, `confirmed`뿐이다. 추가 필드는 400이다.
`reason`은 최대 2,000자, `via`는 100자, `reference`는 300자이며 문자열이어야 한다. NUL 문자는 허용하지 않는다.
길이는 앞뒤 공백을 제거하기 전에 검사한다. `revision`은 64자 문자열이어야 하며 누락·불일치는 409다.

| action | 가능한 상태 | 필수 입력 | 저장 결과 |
|---|---|---|---|
| `approve` | 검토대기 | `confirmed: true` | 승인·문서번호·문서 확인 이력을 기록한다. reason은 선택이다 |
| `reject` | 검토대기 | `reason` | 기각 상태와 사유를 기록한다 |
| `hold` | 보류하지 않은 검토대기 | 없음 | held를 켠다. reason은 선택이다 |
| `unhold` | 보류 중인 검토대기 | 없음 | held를 끈다. reason은 선택이다 |
| `sent` | 승인 | `via`, `confirmed: true` | 수동 송부 상태·경로·현재 시각을 기록한다. reason은 메모다 |
| `reply` | 송부·확인중·종결 | `reason` | 회신 내용과 선택 입력 reference를 이력에 추가한다 |
| `filed` | 송부·확인중·종결 | `via` | 공식 접수 경로와 선택 입력 reference를 이력에 추가한다 |

확인은 JSON 불리언 `true`여야 한다. 문자열 `"true"`는 허용하지 않는다.
`reference`는 reply/filed에서 사용하며, filed는 reason을 기록하지 않는다. 작업별 사용 필드만 보내는 것을 권장한다.
송부 시각을 과거 시각으로 지정하는 필드는 없다. 실제 송부·접수·회신 내용을 입력하는 기능이며 외부 전송을 하지 않는다.

성공 응답은 HTTP 200이며 다음 형태다.

```json
{"nid":"EXAMPLE-000","status":"검토대기","message":"보류 기록을 저장했습니다."}
```

## 6. 동시 변경과 문서 검증

변경은 프로세스 내부 잠금 → `data/run.lock` → SQLite `BEGIN IMMEDIATE` 순서로 진행한다.
일일 파이프라인 또는 다른 변경이 잠금을 갖고 있으면 409다. 상태를 읽은 뒤 다른 탭이 변경했다면 revision이 달라져 거부한다.
변경 성공·실패 뒤 전체 현황 캐시를 비운다. 기존 CLI 명령이 모두 같은 파일 잠금을 사용하는 것은 아니므로 별도 CLI 변경을 동시에 진행하지 않는다.

revision에는 사건 전체, 해당 findings, 마지막 이력 ID, `DRAFTS`에 정의된 문서 파일 해시가 들어간다.
수정 시각이 같은 연속 변경도 구분한다. **첨부 폴더 전체나 수집 원본의 바이트까지 해시하는 구조는 아니다.**

일반 공문 승인은 기존 검토 로직으로 공문을 다시 생성하고 문서번호를 부여한다. 사전규격 의견은 기존 `opinion.txt`가 있어야 한다.
웹 승인과 CLI 승인(`review`)은 모두 허용된 공문·메모 파일의 해시 목록을 `승인 문서 확인` 이력에 남긴다.
송부 기록 전 목록을 다시 대조하며, 파일 추가·삭제·변경도 불일치로 처리한다.
이 이력이 없는 예전 CLI 승인 건(2026-12-06 이전)은 저장된 기관 공문 해시를 대조한다.

DB 변경과 이력·문서번호는 한 트랜잭션으로 커밋하거나 롤백한다. 웹 승인은 공문을 다시 만들기 전에 공문 폴더를
`data/.approve-backup-*`로 복사해 두고, 승인 중 오류가 나면 실행 잠금을 가진 채로 승인 전 파일을 복원한 뒤 사본을 지운다.
전원 차단처럼 프로세스가 복원 전에 끝나면 사본이 남을 수 있으므로, 그때는 상세·문서·이력을 확인한 뒤 처리한다.
웹 기록의 행위자는 `local-dashboard`이며 개인별 신원을 인증하지 않는다. 승인·기각·송부를 되돌리는 API는 없다.

## 7. 로컬 접근과 파일 허용 범위

Host는 실제 포트의 `127.0.0.1` 또는 `localhost`만 허용한다. Origin이 있으면 Host와 정확히 같은 `http://` 주소여야 한다.
POST에는 Origin이 반드시 필요하고 서버 토큰도 일치해야 한다. 서버를 재시작하면 기존 토큰은 무효다.
`Sec-Fetch-Site: cross-site` 요청은 거부하되 사용자가 링크를 누른 최상위 문서 이동은 허용한다.
이 검사는 외부 웹페이지의 무단 변경 요청을 줄이기 위한 장치다. 같은 컴퓨터의 다른 프로세스를 사용자별로 격리하는 인증은 아니다.
포트 포워딩이나 외부 공개 프록시를 위한 기능을 제공하지 않는다.

파일은 다음 목록만 제공한다.

- 공문·메모: `review.md`, `opinion.txt`, `report_pps.txt`, `baseline.txt` 및 `letter_agency`, `letter_sme`, `letter_pps`, `opinion_letter`의 `.md`·`.docx`.
- 근거 첨부: `.pdf`, `.hwp`, `.hwpx`, `.doc`, `.docx`, `.xls`, `.xlsx`, `.xlsb`, `.ppt`, `.pptx`, `.txt`, `.zip`, `.7z`, `.rar`, `.png`, `.jpg`, `.jpeg`.
- 일일 보고: 정확히 `YYYY-MM-DD.html` 또는 `YYYY-MM-DD.md` 형식의 파일.

`..`, `.`, 빈 경로 요소, 역슬래시, NUL, 심볼릭 링크는 거부한다. data 내부를 가리키는 심볼릭 링크도 허용하지 않는다.
DB·설정·로그·`manifest.json`·`evidence.json`·재요청 파일·중기청 묶음 보고는 이 파일 API로 제공하지 않는다.
Markdown·텍스트는 plain text로, PDF는 브라우저에서, DOCX 등은 첨부 다운로드로 제공한다.
일일 HTML과 첨부 목록에는 스크립트를 허용하지 않는 CSP를 적용한다. 다운로드한 문서 자체를 무해화하는 기능은 아니다.

## 8. 오류 처리

| HTTP | 대표 원인 | 클라이언트 조치 |
|---|---|---|
| 400 | 잘못된 JSON·필드·작업·길이·필수 확인 누락 | 입력을 고친다 |
| 403 | Host/Origin/토큰 불일치 또는 조회 전용 | 로컬 주소·실행 모드를 확인하고 상세를 다시 연다 |
| 404 | 사건·파일·조회 경로 없음 | 현재 상세와 파일 목록을 확인한다 |
| 405 | 지원하지 않는 메서드·변경 경로 | 경로와 메서드를 확인한다 |
| 409 | 오래된 revision, 상태 충돌, 실행 잠금, 승인 문서 변경 | 최신 내용을 다시 확인하며 자동 재시도하지 않는다 |
| 413 | 본문이 없거나 크기 초과 | 본문 길이를 확인한다 |
| 415 | JSON이 아니거나 Transfer-Encoding 사용 | 전송 형식을 고친다 |
| 503 | 파일·DB 읽기 또는 변경 실패 | 최신 이력과 운영 파일 상태를 확인한다 |
| 500 | 예상하지 못한 형식의 수집 자료 등 처리 중 오류(서버 로그에 유형 기록) | 변경 요청이었다면 DB 는 되돌아가므로 처리 이력을 확인한다 |

통신 중단이나 503은 작업 미실행을 보장하지 않는다. 특히 이미 송부 기록이 있다면 다시 송부하지 않는다.
변경 요청을 무조건 재시도하는 로직을 추가하지 않는다. 회신·접수는 같은 상태에서도 새 이력이 생기는 작업이므로 새 revision을 받아 같은 내용을 반복 제출하면 중복 기록이 된다.

## 9. 검증 위치

[tests/test_dashboard.py](../tests/test_dashboard.py)에 조회, 파일 제한, 출처·CSRF, 상태 전이, 오래된 요청,
동시 제출, 파이프라인 잠금, 승인 후 문서 변경, DB 롤백과 공문 파일 복원, 사전규격 의견 검증이 있다.
개발 시 시험 데이터 격리와 실행 명령은 [개발 가이드](개발가이드.md)를 따른다.
