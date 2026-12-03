"""시험 공통: 외부 사이트에 접속하지 않는다."""
import os

os.environ.setdefault("G2B_LINKED", "0")  # 파이프라인 시험에서 연계기관 원문 수집(외부 접속) 끄기
