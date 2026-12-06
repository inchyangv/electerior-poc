"""설정 읽기: config.toml(정책·서식) + .env(비밀·개인 정보).

- config.toml: 공문 서식, 자동 발송 정책([send] enabled·auto_grades 등). 예시 config.example.toml.
- .env: 발송 API 키(Resend)·SMTP 계정, 발신자 연락처, 시험 수신 주소, LLM API 키. 예시 .env.example.
  저장소 루트의 .env 를 시작할 때 읽는다(이미 설정된 환경변수가 우선). 같은 항목은 config.toml 보다 .env(환경변수)가 우선.
둘 다 저장소에 넣지 않는다(.gitignore). 비어 있는 항목은 공문에 빈칸으로 나간다.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "config.toml"
ENV_PATH = ROOT / ".env"
ENV_ERROR = ""  # .env 가 있는데 읽지 못했을 때의 사유 — 있으면 발송 전체를 거부한다(fail-closed)


@dataclass
class Sender:
    name: str = ""        # 발신 명의(예: ○○협동조합 이사장)
    org: str = ""         # 기관·단체명
    person: str = ""      # 담당자
    dept: str = ""
    phone: str = ""
    fax: str = ""
    email: str = ""
    address: str = ""


@dataclass
class LetterCfg:
    reply_days: int = 0                 # 0이면 회신 기한 빈칸
    docno_format: str = ""              # 예: "{prefix}-{year}-{seq:03d}" — 비면 문서번호 빈칸
    docno_prefix: str = ""
    route: str = "report"               # report: 조달청 신고(+M은 지방중기청 주간 일괄 신고)가 기본, 기관 공문은 선택 | agency: 기관 공문이 기본


@dataclass
class SendCfg:
    enabled: bool = False                       # 꺼져 있으면 어떤 경로로도 전송하지 않는다(config.toml 에서만 켠다)
    auto_grades: list = field(default_factory=lambda: ["A", "T"])
    min_hours_before_deadline: float = 24
    daily_limit: int = 5
    require_llm: bool = True                    # 자동 승인은 LLM 이 위반 가능성 '높음'으로 본 건만
    channel: str = "resend"                     # "resend"(이메일 API, 기본) | "smtp"
    mail_from: str = ""                         # 보내는 주소(From). config 의 예전 이름 smtp_from 도 받는다
    bcc: str = ""                               # 발신자 사본
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    starttls: bool = True
    cafile: str = ""                            # TLS 인증서 검증에 쓸 CA 파일(사설 인증서 서버용, 보통 비움)
    max_attach_mb: float = 10                   # 첨부 총량 상한
    redirect_to: str = ""                       # 시험 수신 전환: 있으면 모든 발송을 이 주소 하나로(.env 에서만)
    digest_to: str = ""                         # 일일 요약 메일 주소(.env 에서만, 없으면 redirect_to)
    check_latest: bool = True                   # 실제 발송 직전 나라장터에서 최신 차수·취소 여부 확인(확인 못 하면 보류)
    env_error: str = ""                         # .env 읽기 실패 사유(있으면 모든 발송 거부)
    recipients: dict = field(default_factory=dict)  # 수동 지정: 기관명 또는 dminsttCd → 주소(자동 발송 대상 아님)
    agency_domains: dict = field(default_factory=dict)  # 기관명 또는 dminsttCd → 그 기관 메일 도메인(목록). 본문 추출 주소 확인용


@dataclass
class RunCfg:
    max_new: int = 1200                # 한 번 실행에서 새로 받을 공고 상한(넘으면 다음 실행이 이어받음)
    time_budget_min: float = 180       # 수집 시간 예산(분). 넘으면 멈추고 다음 실행이 이어받음
    collect_workers: int = 1           # 입찰공고 동시 수집 브라우저 수(1~4). 2 이상이면 browser.collect_parallel
    max_backlog_days: int = 7          # 밀린 수집을 이어받을 때 검색 기간을 최대 며칠까지 넓힐지
    log_keep_days: int = 30            # data/logs/run-*.log 보존 기간
    alert_fail_rate: float = 0.3       # 상세·첨부 수집 실패율이 이 이상이면 '수집 이상'
    raw_warn_gb: float = 20            # data/raw 가 이보다 크면 doctor 경고
    prespec_max: int = 0               # 사전규격 공개 새로 받을 상한(0 = 받지 않음. 켜려면 150 정도)
    llm_max: int = 40                  # 하루 LLM 판정 상한 — 판정(공고) 건수 기준. 판정 1건 = 독립 호출 G2B_LLM_VOTES(기본 2)회
    screen_max: int = 300              # 하루 LLM 선별(작은 모델) 호출 상한 — 규칙이 등급을 내지 않은 공고 중 사전 필터 통과분
    llm_budget_min: float = 60         # LLM 단계 시간 예산(분) — 선별과 판정이 나눠 쓴다. 넘으면 남은 것은 다음 실행으로
    model: str = "v1"                  # 탐지 모델: v1(정규식 사전 필터 + 선별 + 2회 판정) | v2(구조화 추출 + 결정 규칙). G2B_MODEL 이 우선
    extract_max: int = 400             # v2: 하루 새 추출 호출 상한(1차 작은 모델 + 2차 큰 모델 2회 모두 셈)
    open_report: bool = False          # 실행이 끝나면 일일 HTML 보고를 연다(run_daily.sh)
    send: bool = False                 # 외부 발송은 별도 설정
    verify: bool = True                # 송부한 사건의 수정 확인(기본 켬)
    verify_max: int = 20               # 한 번 실행에서 재확인할 사건 상한
    linked_max: int = 60               # 연계기관 공고 원문(코레일·한수원·K-water·LH)을 한 번에 받을 상한(0 = 받지 않음)
    linked_budget_min: float = 30      # 연계기관 원문 수집 시간 예산(분)
    parse_workers: int = 4             # 첨부 파싱을 병렬로 처리할 프로세스 수(1이면 순차). 파서 버전이 바뀐 뒤 전체 재파싱 시간을 줄인다


@dataclass
class FollowCfg:
    """송부 뒤 후속 조치: 시정되지 않으면 재요청(리마인드), 시정이 분명하면 자동 종결."""
    remind: bool = True                # 리마인드 초안을 만들고, 발송이 켜져 있고 처음 공문을 이메일로 보냈으면 같은 주소로 보낸다
    remind_after_days: int = 7         # 송부 뒤 며칠 지나도 미수정이면 1차 재요청
    remind_interval_days: int = 7      # 재요청 사이 간격
    remind_max: int = 2                # 재요청 최대 횟수
    remind_min_hours: float = 48       # 입찰 마감까지 남은 시간이 이보다 짧으면 재요청하지 않는다(지방중기청 신고 검토로)
    skip_if_reply: bool = True         # 기관 회신이 기록된 사건은 자동 재요청하지 않는다(사람이 판단)
    auto_close: bool = True            # 수정 확인에서 시정이 분명하면(문구 삭제·직접생산 요구 추가, 다른 지정 없음) 자동 종결


@dataclass
class Config:
    sender: Sender = field(default_factory=Sender)
    letter: LetterCfg = field(default_factory=LetterCfg)
    send: SendCfg = field(default_factory=SendCfg)
    run: RunCfg = field(default_factory=RunCfg)
    follow: FollowCfg = field(default_factory=FollowCfg)
    path: str = ""

    def sender_missing(self) -> list[str]:
        """실제 발송에 필요한 발신 정보 중 빈 항목."""
        s = self.sender
        return [n for n, v in (("발신 명의", s.name), ("담당자", s.person), ("연락처", s.phone or s.email)) if not v]

    def reply_deadline(self, today: date | None = None) -> str:
        if not self.letter.reply_days:
            return ""
        d = (today or date.today()) + timedelta(days=int(self.letter.reply_days))
        return d.strftime("%Y. %m. %d.")

    def docno(self, seq: int, nid: str = "", today: date | None = None) -> str:
        fmt = self.letter.docno_format
        if not fmt:
            return ""
        t = today or date.today()
        try:
            return fmt.format(prefix=self.letter.docno_prefix, year=t.year, month=t.month, seq=seq, nid=nid)
        except (KeyError, IndexError, ValueError):
            return ""


# ---------------------------------------------------------------- .env


_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def parse_dotenv(text: str) -> dict[str, str]:
    """KEY=VALUE 줄만 읽는다. # 주석, export 접두어, 작은·큰따옴표 허용. 따옴표 없는 값의 ' #' 뒤는 주석."""
    out = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
            if m.group(2).strip()[0] == '"':
                val = val.replace("\\n", "\n").replace('\\"', '"')
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        out[key] = val
    return out


def load_dotenv(path: str | Path | None = None, environ: dict | None = None) -> list[str]:
    """.env 를 환경변수로 올린다. 이미 있는 환경변수는 덮어쓰지 않고, 빈 값은 올리지 않는다. 올린 키 목록 반환.

    파일이 없으면 조용히 넘어가지만, 있는데 읽지 못하면(권한·입출력·인코딩) ENV_ERROR 에 사유를 남긴다.
    그러면 시험 수신 전환 주소가 빠졌을 수 있으므로 send 가 모든 발송을 거부한다."""
    global ENV_ERROR
    p = Path(path) if path else ENV_PATH
    env = os.environ if environ is None else environ
    if not p.exists():
        return []
    try:
        pairs = parse_dotenv(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as e:
        ENV_ERROR = f"{p} 를 읽지 못함({type(e).__name__}: {e})"
        import sys

        print(f"경고: {ENV_ERROR} — 발송을 모두 막습니다.", file=sys.stderr)
        return []
    loaded = []
    for k, v in pairs.items():
        if v != "" and k not in env:
            env[k] = v
            loaded.append(k)
    return loaded


# .env(환경변수) → 설정 항목. 같은 항목이 config.toml 에 있어도 이쪽이 우선.
ENV_MAP = {
    "G2B_SEND_CHANNEL": ("send", "channel", str),
    "G2B_MAIL_FROM": ("send", "mail_from", str),
    "G2B_SMTP_HOST": ("send", "smtp_host", str),
    "G2B_SMTP_PORT": ("send", "smtp_port", int),
    "G2B_SMTP_USER": ("send", "smtp_user", str),
    "G2B_SMTP_FROM": ("send", "mail_from", str),   # 예전 이름(G2B_MAIL_FROM 이 우선)
    "G2B_SMTP_STARTTLS": ("send", "starttls", "bool"),
    "G2B_SMTP_CAFILE": ("send", "cafile", str),
    "G2B_SEND_REDIRECT_TO": ("send", "redirect_to", str),
    "G2B_SEND_BCC": ("send", "bcc", str),
    "G2B_DIGEST_TO": ("send", "digest_to", str),
    "G2B_SENDER_NAME": ("sender", "name", str),
    "G2B_SENDER_ORG": ("sender", "org", str),
    "G2B_SENDER_DEPT": ("sender", "dept", str),
    "G2B_SENDER_PERSON": ("sender", "person", str),
    "G2B_SENDER_PHONE": ("sender", "phone", str),
    "G2B_SENDER_FAX": ("sender", "fax", str),
    "G2B_SENDER_EMAIL": ("sender", "email", str),
    "G2B_SENDER_ADDRESS": ("sender", "address", str),
}
# 다른 모듈이 환경변수에서 직접 읽는 항목(설명·점검용)
OTHER_ENV = ("RESEND_API_KEY", "G2B_RESEND_API_URL", "G2B_SMTP_PASSWORD", "ANTHROPIC_API_KEY", "G2B_LLM_BACKEND", "G2B_LLM", "G2B_LLM_MODEL", "G2B_LLM_EFFORT",
             "G2B_MODEL", "G2B_LLM_PARALLEL", "G2B_V2_WIDE_MODEL", "G2B_V2_CONFIRM_MODEL", "G2B_EXTRACT_DAILY_CAP",
             "G2B_OCR", "G2B_OCR_LANGS", "G2B_OCR_MAX_PAGES", "G2B_TESSERACT", "G2B_OCR_CACHE")
SECRET = {"G2B_SMTP_PASSWORD", "ANTHROPIC_API_KEY", "RESEND_API_KEY"}
# 진단 출력에서 값을 보이지 않을 개인 정보(공문에는 그대로 들어간다)
PERSONAL = {"G2B_SENDER_PERSON", "G2B_SENDER_PHONE", "G2B_SENDER_FAX", "G2B_SENDER_EMAIL", "G2B_SENDER_ADDRESS"}


def _apply_env(cfg: "Config", env) -> None:
    # G2B_MAIL_FROM 이 G2B_SMTP_FROM 보다 우선하도록 예전 이름을 먼저 적용
    order = sorted(ENV_MAP, key=lambda k: k != "G2B_SMTP_FROM")
    for key in order:
        sec, attr, typ = ENV_MAP[key]
        val = (env.get(key) or "").strip()
        if not val:
            continue
        if typ is int:
            try:
                val = int(val)
            except ValueError:
                print(f"경고: {key}={val!r} 는 숫자가 아니라 무시합니다")
                continue
        elif typ == "bool":
            val = val.lower() in ("1", "true", "yes", "on")
        setattr(getattr(cfg, sec), attr, val)


def _pick(cls, d: dict):
    known = cls.__dataclass_fields__
    return cls(**{k: v for k, v in (d or {}).items() if k in known})


def load(path: str | Path | None = None, env: dict | None = None) -> Config:
    """config.toml 을 읽고 환경변수(.env 포함)로 덮어쓴다. env 를 주면 os.environ 대신 그것을 쓴다(시험용)."""
    p = Path(path) if path else DEFAULT_PATH
    cfg = Config()
    if p.exists():
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError) as e:
            print(f"경고: {p} 를 읽지 못해 빈칸으로 둡니다 ({e})")
            raw = None
        if raw is not None:
            sd = dict(raw.get("send") or {})
            sd.pop("redirect_to", None)  # 시험 수신 주소는 .env 에서만
            sd.pop("digest_to", None)
            if sd.get("smtp_from") and not sd.get("mail_from"):
                sd["mail_from"] = sd["smtp_from"]
            send = _pick(SendCfg, sd)
            send.enabled = sd.get("enabled") is True  # 문자열 "true" 등은 켜지 않는다
            send.require_llm = sd.get("require_llm", True) is not False
            send.check_latest = sd.get("check_latest", True) is not False
            send.recipients = {str(k): str(v) for k, v in (sd.get("recipients") or {}).items()}
            send.agency_domains = {str(k): ([str(x).lower() for x in v] if isinstance(v, list) else [str(v).lower()])
                                   for k, v in (sd.get("agency_domains") or {}).items()}
            cfg = Config(sender=_pick(Sender, raw.get("sender")), letter=_pick(LetterCfg, raw.get("letter")),
                         send=send, run=_pick(RunCfg, raw.get("run")), follow=_pick(FollowCfg, raw.get("follow")), path=str(p))
    _apply_env(cfg, os.environ if env is None else env)
    cfg.send.channel = (cfg.send.channel or "resend").strip().lower()
    cfg.send.env_error = ENV_ERROR
    return cfg


def resend_api_key(env: dict | None = None) -> str:
    """Resend API 키: 환경변수 RESEND_API_KEY(.env 포함)에서만. config.toml 에는 두지 않는다."""
    return ((os.environ if env is None else env).get("RESEND_API_KEY") or "").strip()


def mask(key: str, val: str) -> str:
    if not val:
        return ""
    if key in SECRET or key in PERSONAL:
        return "(설정됨)"
    if "@" in val:
        user, _, dom = val.partition("@")
        return f"{user[:1]}***@{dom[:1]}***"
    return val if len(val) <= 40 else val[:37] + "..."


def env_status(env: dict | None = None) -> list[tuple[str, str]]:
    """(.env 항목, 가린 값) — `python -m g2b settings` 용."""
    env = os.environ if env is None else env
    return [(k, mask(k, env.get(k, ""))) for k in (*ENV_MAP, *OTHER_ENV)]


KEYCHAIN_SERVICE = "g2b-smtp"


def smtp_password(env: dict | None = None) -> str:
    """SMTP 비밀번호: 환경변수 G2B_SMTP_PASSWORD(.env 포함) → macOS Keychain(서비스 g2b-smtp). config.toml 에는 두지 않는다."""
    import subprocess

    pw = (os.environ if env is None else env).get("G2B_SMTP_PASSWORD")
    if pw:
        return pw
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""
