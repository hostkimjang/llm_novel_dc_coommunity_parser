"""기존 공개 계약 경계를 감싸는 copy-on-write façade.

이 모듈은 공개 의미 규칙과 내구성 쓰기를 일부러 맡지 않는다. 계약 평가와 적용을 ``promotion_gate``에
넘기기만 하므로, 호출자는 기준 결과를 바꾸지 않고 실행 순서 코드를 옮길 수 있다.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Iterable, Mapping, MutableMapping, Optional

from ..promotion_gate import (
    EvidenceRecord,
    GroundingState,
    PublishContract,
    apply_publish_contract,
    evaluate_publish_contract,
)


class PublicationFinalizationError(RuntimeError):
    """façade가 완전한 복사본 결과를 만들 수 없으면 발생한다."""


class PublicationFinalizer:
    """기존 계약 함수를 감싸는 상태 없는 호환 경계.

    ``apply``는 전달받은 identity를 절대 바꾸지 않는다. 기준이 되는 apply 함수가 끝난 뒤에만 완전히 독립된
    복사본을 돌려준다. 그래서 중간에 실패해도 일부만 확정된 identity가 호출자에게 새어 나가지 않는다.
    """

    __slots__ = ()

    def evaluate(
        self,
        state: GroundingState,
        evidence: Optional[Iterable[EvidenceRecord]] = None,
        *,
        post_gate_context: Optional[Mapping[str, Any]] = None,
    ) -> PublishContract:
        try:
            return evaluate_publish_contract(
                state,
                evidence,
                post_gate_context=post_gate_context,
            )
        except Exception as exc:
            raise PublicationFinalizationError(
                "publication contract evaluation failed"
            ) from exc

    def apply(
        self,
        identity: Mapping[str, Any],
        contract: PublishContract,
    ) -> MutableMapping[str, Any]:
        if not isinstance(identity, Mapping):
            raise PublicationFinalizationError(
                "publication identity must be a mapping"
            )
        try:
            copied_identity: MutableMapping[str, Any] = deepcopy(dict(identity))
        except Exception as exc:
            raise PublicationFinalizationError(
                "publication identity copy failed"
            ) from exc

        try:
            applied_identity = apply_publish_contract(copied_identity, contract)
        except Exception as exc:
            raise PublicationFinalizationError(
                "publication contract application failed"
            ) from exc
        if applied_identity is not copied_identity:
            raise PublicationFinalizationError(
                "publication contract application replaced its copied identity"
            )
        return copied_identity

    def finalize(
        self,
        identity: Mapping[str, Any],
        state: GroundingState,
        evidence: Optional[Iterable[EvidenceRecord]] = None,
        *,
        post_gate_context: Optional[Mapping[str, Any]] = None,
    ) -> MutableMapping[str, Any]:
        contract = self.evaluate(
            state,
            evidence,
            post_gate_context=post_gate_context,
        )
        return self.apply(identity, contract)


__all__ = [
    "PublicationFinalizationError",
    "PublicationFinalizer",
]
