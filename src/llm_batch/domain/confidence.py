"""작품 식별 confidence 라벨을 한곳에서 해석한다.

LLM 전문가와 코드가 쓰는 라벨의 순서는 Max > High > Medium > Low > None이다.
대소문자와 앞뒤 공백은 무시하고 ``mid``는 ``medium``으로 읽는다.
라벨 비교는 ``confidence_is``(그 라벨 가운데 하나인지)와 ``confidence_at_least``(그 라벨 이상인지)를 쓴다.
이 모듈이 돌려주는 숫자는 라벨의 순서나 정렬용 점수일 뿐 교정된 확률이 아니다.
"""

from __future__ import annotations

from typing import Any, Optional

CONFIDENCE_LABELS: tuple[str, ...] = ("none", "low", "medium", "high", "max")
UNKNOWN_CONFIDENCE = "unknown"

_RANKS = {label: rank for rank, label in enumerate(CONFIDENCE_LABELS)}
_ALIASES = {"mid": "medium"}
_HIGH_RANK = _RANKS["high"]

# 0~1 숫자 confidence를 기존 0~3 순위로 읽던 경계값이다. 숫자는 max가 되지 않는다.
_NUMERIC_RANK_FLOORS = ((0.7, 3), (0.5, 2), (0.3, 1))

# 후보 정렬과 점수 계산에 쓰던 0~1 값이다. 확률이 아니다.
_UNIT_SCORES = {"max": 1.0, "high": 0.9, "medium": 0.65, "low": 0.35, "none": 0.0}
# Verifier가 예전부터 받아 주던 표기다. 다섯 라벨의 순서에는 넣지 않는다.
_EXTRA_UNIT_SCORES = {"very_high": 0.95, "very high": 0.95}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def normalize_confidence_label(value: Any) -> Optional[str]:
    """라벨을 소문자 표준형으로 바꾼다. 다섯 라벨 가운데 하나가 아니면 None을 돌려준다."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    text = _ALIASES.get(text, text)
    return text if text in _RANKS else None


def confidence_rank(
    value: Any,
    *,
    collapse_max: bool = False,
    default: int = 0,
    numeric: bool = True,
) -> int:
    """라벨 순위(none 0, low 1, medium 2, high 3, max 4)를 돌려준다.

    ``collapse_max=True``이면 max를 high와 같은 3으로 본다. 기존 0~3 척도를 쓰는 호출부용이다.
    ``numeric=True``이면 0~1 숫자를 0.7/0.5/0.3 경계로 3/2/1/0에 대응시키고,
    ``numeric=False``이면 숫자를 라벨이 아닌 값으로 보고 ``default``를 돌려준다.
    라벨도 숫자도 아닌 값에는 ``default``를 돌려준다.
    """
    if _is_number(value):
        if not numeric:
            return default
        number = float(value)
        for floor, rank in _NUMERIC_RANK_FLOORS:
            if number >= floor:
                return rank
        return 0
    label = normalize_confidence_label(value)
    if label is None:
        return default
    rank = _RANKS[label]
    return min(rank, _HIGH_RANK) if collapse_max else rank


def confidence_label_from_rank(rank: int) -> str:
    """0~4 순위를 표준 표기(None/Low/Medium/High/Max)로 바꾼다. 범위 밖 값은 가까운 끝으로 맞춘다."""
    clamped = max(0, min(int(rank), len(CONFIDENCE_LABELS) - 1))
    return CONFIDENCE_LABELS[clamped].capitalize()


def canonical_confidence_label(value: Any, *, collapse_max: bool = False) -> str:
    """값을 표준 표기(Max/High/Medium/Low/None)로 바꾼다. 다섯 라벨이 아니면 None 표기다.

    ``collapse_max=True``이면 Max를 High로 낮춘다.
    """
    return confidence_label_from_rank(
        confidence_rank(value, collapse_max=collapse_max, numeric=False)
    )


def _label_rank(label: str) -> int:
    """호출부가 비교 기준으로 넘긴 라벨의 순위다. 다섯 라벨이 아니면 코드 오류로 본다."""
    normalized = normalize_confidence_label(label)
    if normalized is None:
        raise ValueError(f"unknown confidence label: {label!r}")
    return _RANKS[normalized]


def confidence_is(value: Any, *labels: str) -> bool:
    """값이 주어진 라벨 가운데 하나인지 본다.

    대소문자와 앞뒤 공백은 무시하고 ``mid``는 ``medium``으로 읽는다. 라벨이 아닌 값
    (None, 빈 문자열, 숫자, 처음 보는 문자열)은 어느 라벨과도 같지 않다.
    """
    if not labels:
        raise ValueError("confidence_is needs at least one label")
    targets = {_label_rank(label) for label in labels}
    current = normalize_confidence_label(value)
    return current is not None and _RANKS[current] in targets


def confidence_at_least(value: Any, label: str) -> bool:
    """값의 순위가 기준 라벨 이상인지 본다(Max > High > Medium > Low > None).

    라벨이 아닌 값은 None 라벨보다 낮게 보아 늘 False다. 숫자는 라벨로 읽지 않는다.
    """
    minimum = _label_rank(label)
    current = normalize_confidence_label(value)
    return current is not None and _RANKS[current] >= minimum


def confidence_unit_score(value: Any, *, default: float = 0.0) -> float:
    """후보 정렬과 점수 계산에 쓰는 0~1 값을 돌려준다. 교정된 확률이 아니다.

    숫자가 1보다 크면 백분율로 보고 100으로 나눈 뒤 0~1 범위로 자른다.
    숫자 문자열은 백분율로 보지 않고 그대로 0~1 범위로 자른다.
    """
    if _is_number(value):
        number = float(value)
        if number > 1.0:
            number = number / 100.0 if number <= 100.0 else 1.0
        return max(0.0, min(1.0, number))
    if not isinstance(value, str):
        return default
    text = value.strip().lower()
    if not text:
        return default
    label = normalize_confidence_label(text)
    if label is not None:
        return _UNIT_SCORES[label]
    if text in _EXTRA_UNIT_SCORES:
        return _EXTRA_UNIT_SCORES[text]
    try:
        return max(0.0, min(1.0, float(text)))
    except ValueError:
        return default


def expert_confidence_label(value: Any, *, default: str) -> str:
    """전문가가 스스로 매긴 confidence를 표준 라벨로 바꾼다.

    값이 없거나 비어 있으면 ``default``를, 다섯 라벨이 아니면 ``unknown``을 돌려준다.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return normalize_confidence_label(default) or UNKNOWN_CONFIDENCE
    return normalize_confidence_label(value) or UNKNOWN_CONFIDENCE


def confidence_display_label(value: Any) -> str:
    """프롬프트와 로그에 쓰는 표기(Max/High/Medium/Low/None)를 돌려준다.

    다섯 라벨이 아니면 Unknown이다. 예전 형식의 숫자는 소수 둘째 자리까지 그대로 보여 준다.
    """
    label = normalize_confidence_label(value)
    if label is not None:
        return label.capitalize()
    if _is_number(value):
        return f"{float(value):.2f}"
    return "Unknown"
