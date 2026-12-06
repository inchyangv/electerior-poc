"""나라장터 공고 점검 도구.

  python -m g2b run [--since 1d] [--no-collect]                       # 일일 파이프라인(수집→탐지→등록→수정 확인→요약)
  python -m g2b collect --keywords 냉난방기 전자칠판 --per-keyword 10   # 공고 검색 + 첨부 내려받기
  python -m g2b scan [--llm]                                          # 파싱 + 탐지 → data/report_g2b.md
  python -m g2b letter <공고번호-차수> [--to agency|sme|both]          # 공문 초안 → data/letters/<id>/
  python -m g2b review [--list | --approve ID | --reject ID --reason ..]  # 검토대기 승인·기각·보류
  python -m g2b cases list|show|open|sent|verify|diff|migrate          # 사건 대장, 수정 여부 확인
  python -m g2b eval                                                  # 평가셋 대비 정밀도·재현율

  python -m g2b send [--dry-run | --check | --test-to ADDR] [--nid ID]  # 공문 이메일 발송(기본 꺼짐)
  python -m g2b settings                                              # .env·config.toml 적용 상태(비밀은 가림)
  python -m g2b recipients [--coverage | --nid ID | --unverified]     # 수신 이메일 결정 근거·확보율
  python -m g2b sme-batch [--list | --mark-sent DIR --via 문서24]   # 지방중기청 주간 일괄 신고(M, 승인 건)
  python -m g2b doctor                                                # 운영 점검(도구·설정·마지막 실행·launchd·디스크)
  python -m g2b dashboard [--port 8765]                               # 로컬 운영 대시보드

이메일 발송은 config.toml [send] enabled=true 일 때만 한다. 꺼져 있으면 사람이 review 에서 승인하고
직접 보낸 뒤 `cases sent` 로 기록한다.
"""
import argparse
import sys

DELEGATED = ("collect", "letter", "cases", "review", "run", "eval", "send", "settings", "recipients", "doctor", "automation", "sme-batch", "dashboard")


def main():
    from .config import load_dotenv
    load_dotenv()  # 저장소 루트 .env(이미 설정된 환경변수가 우선) — launchd 실행에서도 같다
    argv = sys.argv[1:]
    cmd = argv[0] if argv else ""
    if cmd == "dashboard":
        from . import dashboard
        return dashboard.main(argv[1:])
    if cmd == "automation":
        from . import automation
        return automation.main(argv[1:])
    if cmd == "collect":
        from . import browser
        sys.argv = ["g2b collect"] + argv[1:]
        return browser.main()
    if cmd == "letter":
        from . import letter
        sys.argv = ["g2b letter"] + argv[1:]
        return letter.main()
    if cmd == "cases":
        from . import cases
        sys.argv = ["g2b cases"] + argv[1:]
        return cases.main()
    if cmd == "review":
        from . import review
        return review.main(argv[1:])
    if cmd == "recipients":
        from . import recipients
        return recipients.main(argv[1:])
    if cmd == "sme-batch":
        from . import sme_batch
        raise SystemExit(sme_batch.main(argv[1:]))
    if cmd == "doctor":
        from . import doctor
        raise SystemExit(doctor.main(argv[1:]))
    if cmd == "settings":
        return settings()
    if cmd == "send":
        from . import send
        return send.main(argv[1:])
    if cmd == "run":
        from . import pipeline
        return pipeline.main(argv[1:])
    if cmd == "eval":
        try:
            from . import evalset
        except ImportError:
            raise SystemExit("평가셋 모듈(g2b/evalset.py)이 아직 없습니다(D-4 미적용).")
        raise SystemExit(evalset.main(argv[1:]) or 0)
    from . import cli
    ap = argparse.ArgumentParser(prog="g2b", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in DELEGATED:
        sub.add_parser(name, add_help=False)
    cli.add_parsers(sub)
    from . import linked
    linked.add_parsers(sub)
    a = ap.parse_args()
    a.fn(a)


def settings():
    """어떤 설정이 적용됐는지(비밀·주소는 가림)."""
    from . import config

    cfg = config.load()
    print(f".env: {'있음' if config.ENV_PATH.exists() else '없음'} ({config.ENV_PATH})")
    print(f"config.toml: {cfg.path or '없음'}")
    for k, v in config.env_status():
        print(f"  {k:22} {v or '-'}")
    sc = cfg.send
    print(f"발송: enabled={sc.enabled} 시험전환={'예' if sc.redirect_to else '아니오'} require_llm={sc.require_llm} "
          f"auto_grades={sc.auto_grades} daily_limit={sc.daily_limit}")
    print(f"채널: {sc.channel}  보내는 주소: {config.mask('from', sc.mail_from) or '-'}"
          + ("  (Resend 시험 주소 — 계정 소유자 주소로만 보낼 수 있음)" if sc.mail_from.lower().rstrip('>').endswith('@resend.dev') else ""))
    if sc.channel == "resend":
        print(f"Resend: API 키={'있음' if config.resend_api_key() else '없음'}")
    else:
        print(f"SMTP: host={sc.smtp_host or '-'} port={sc.smtp_port} starttls={sc.starttls} user={'있음' if sc.smtp_user else '-'} "
              f"비밀번호={'있음' if config.smtp_password() else '없음'}")
    miss = cfg.sender_missing()
    print("발신 정보: " + ("모두 있음" if not miss else "없음 — " + ", ".join(miss)))
    from .doctor import llm_backend

    info = llm_backend()
    print(f"LLM 판정: 백엔드 {info.get('backend') or '없음'}(요청 {info.get('requested', 'auto')}) — {info.get('detail', '')}")
    print(f"요약 메일: {config.mask('to', sc.digest_to or sc.redirect_to) or '-'}"
          + ("" if sc.enabled and sc.redirect_to else " (발송이 켜져 있고 시험 전환 중일 때만 보냄)"))


if __name__ == "__main__":
    main()
