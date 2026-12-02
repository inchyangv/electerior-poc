"""config.toml 읽기. 파일이 없거나 항목이 비어 있으면 빈칸으로 둔다.

예시는 config.example.toml. 실제 config.toml 은 저장소에 넣지 않는다(.gitignore).
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "config.toml"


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


@dataclass
class SendCfg:
    enabled: bool = False                       # 꺼져 있으면 어떤 경로로도 전송하지 않는다
    auto_grades: list = field(default_factory=lambda: ["A", "T"])
    min_hours_before_deadline: float = 24
    daily_limit: int = 5
    bcc: str = ""                               # 발신자 사본
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_from: str = ""
    starttls: bool = True
    max_attach_mb: float = 10                   # 첨부 총량 상한
    recipients: dict = field(default_factory=dict)  # 수동 지정: 기관명 또는 dminsttCd → 주소


@dataclass
class Config:
    sender: Sender = field(default_factory=Sender)
    letter: LetterCfg = field(default_factory=LetterCfg)
    send: SendCfg = field(default_factory=SendCfg)
    path: str = ""

    def sender_missing(self) -> list[str]:
        """자동 발송에 필요한 발신 정보 중 빈 항목."""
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


def _pick(cls, d: dict):
    known = cls.__dataclass_fields__
    return cls(**{k: v for k, v in (d or {}).items() if k in known})


def load(path: str | Path | None = None) -> Config:
    p = Path(path) if path else DEFAULT_PATH
    if not p.exists():
        return Config()
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as e:
        print(f"경고: {p} 를 읽지 못해 빈칸으로 둡니다 ({e})")
        return Config()
    sd = dict(raw.get("send") or {})
    send = _pick(SendCfg, sd)
    send.enabled = sd.get("enabled") is True  # 문자열 "true" 등은 켜지 않는다
    send.recipients = {str(k): str(v) for k, v in (sd.get("recipients") or {}).items()}
    return Config(sender=_pick(Sender, raw.get("sender")), letter=_pick(LetterCfg, raw.get("letter")), send=send, path=str(p))


KEYCHAIN_SERVICE = "g2b-smtp"


def smtp_password() -> str:
    """SMTP 비밀번호: 환경변수 G2B_SMTP_PASSWORD → macOS Keychain(서비스 g2b-smtp). 설정 파일에는 두지 않는다."""
    import os
    import subprocess

    pw = os.environ.get("G2B_SMTP_PASSWORD")
    if pw:
        return pw
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""
