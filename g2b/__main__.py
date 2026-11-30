"""나라장터 공고 점검 도구.

  python -m g2b run [--since 1d] [--no-collect]                       # 일일 파이프라인(수집→탐지→등록→수정 확인→요약)
  python -m g2b collect --keywords 냉난방기 전자칠판 --per-keyword 10   # 공고 검색 + 첨부 내려받기
  python -m g2b scan [--llm]                                          # 파싱 + 탐지 → data/report_g2b.md
  python -m g2b letter <공고번호-차수> [--to agency|sme|both]          # 공문 초안 → data/letters/<id>/
  python -m g2b review [--list | --approve ID | --reject ID --reason ..]  # 검토대기 승인·기각·보류
  python -m g2b cases list|show|open|sent|verify|diff|migrate          # 사건 대장, 수정 여부 확인
  python -m g2b eval                                                  # 평가셋 대비 정밀도·재현율

  python -m g2b send [--dry-run | --check | --test-to ADDR] [--nid ID]  # 공문 이메일 발송(기본 꺼짐)

이메일 발송은 config.toml [send] enabled=true 일 때만 한다. 꺼져 있으면 사람이 review 에서 승인하고
직접 보낸 뒤 `cases sent` 로 기록한다.
"""
import argparse
import sys

DELEGATED = ("collect", "letter", "cases", "review", "run", "eval", "send")


def main():
    argv = sys.argv[1:]
    cmd = argv[0] if argv else ""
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
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
