"""탐지 등급 목록 — 한 곳에서 관리한다.

모르는 등급(다른 모듈이 새로 추가한 것)이 와도 죽지 않도록 order()/desc()는 기본값을 돌려준다.
"""
from __future__ import annotations

# 표시·정렬 순서
ORDER = ["A", "T", "S", "M", "P", "B", "C", "-"]

DESC = {
    "A": "직접생산·제조 제한 공고인데 특정 상표·모델 지정(동등 이상 없음)",
    "T": "제한 여부와 무관하게 특정 상표 강제",
    "S": "단일 상표·모델 지정(다른 제품을 허용하는 문구 없음)",
    "M": "경쟁제품인데 중소기업자간 경쟁·직접생산 요구 없음(의심)",
    "P": "브랜드명 없이 모델만 지정(오탐 많음)",
    "B": "상표·모델 기재, 동등 이상 또는 호환 문맥 있음",
    "C": "직접생산·제조 제한 공고에 브랜드명만 언급",
}

# 일일 파이프라인이 자동으로 검토대기에 올리는 등급(M은 기관이 공공기관으로 판정될 때만)
AUTO_CASE = ("A", "T", "S")
CASE_IF_PUBLIC = ("M",)
# 공문 초안을 만들 수 있는 등급
LETTER = ("A", "T", "S", "B", "M")
# LLM 2차 판정 대상
LLM = ("A", "T", "S", "M", "P", "B")


def order(g: str) -> int:
    return ORDER.index(g) if g in ORDER else len(ORDER) - 1  # 모르는 등급은 '-' 바로 앞


def desc(g: str) -> str:
    return DESC.get(g, f"(알 수 없는 등급 {g})")


def all_seen(grades) -> list[str]:
    """보고서용: 알려진 등급 + 실제로 나온 모르는 등급."""
    extra = sorted({g for g in grades if g not in ORDER})
    return ORDER[:-1] + extra + ["-"]
