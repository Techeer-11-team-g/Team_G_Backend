"""
의도 분류기 - Claude 구현

규칙 기반 버전(MainOrchestrator)이 쓰는 의도 분류를 OpenAI(gpt-4o-mini, LangChain function
calling) 대신 Claude로 수행한다. 프롬프트(agents/intent_prompt.py)와 출력 필드, 반환 형태는
services/langchain_service.py의 LangChainService.classify_intent와 같다.

출력은 JSON 스키마로 고정한다(output_config.format). OpenAI 쪽의 function calling 강제 호출과
같은 역할이다. 실패하면 None을 돌려주고, 호출한 쪽이 키워드 분류로 넘어간다(기존 동작과 동일).
"""

import json
import logging
from typing import Any, Dict, List, Optional

import anthropic

from agents.intent_prompt import INTENT_SYSTEM_PROMPT, INTENT_USER_TEMPLATE

logger = logging.getLogger(__name__)


def _nullable_enum(values: List[str], description: str) -> Dict[str, Any]:
    return {"anyOf": [{"type": "string", "enum": values}, {"type": "null"}], "description": description}


def _nullable(type_: Dict[str, Any], description: str) -> Dict[str, Any]:
    return {"anyOf": [type_, {"type": "null"}], "description": description}


# services/langchain_service.py의 FashionIntent(Pydantic)와 같은 필드·같은 선택지.
# 선택 필드는 "필수 + null 허용"으로 옮겼다.
INTENT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["search", "fitting", "commerce", "general"],
                   "description": "주요 의도"},
        "sub_intent": {
            "type": "string",
            "enum": [
                "new_search", "retry_search", "refine", "similar", "cross_recommend",
                "single_fit", "batch_fit", "compare_fit",
                "add_cart", "direct_purchase", "view_cart", "remove_cart", "size_recommend", "checkout",
                "greeting", "help", "feedback", "unknown",
            ],
            "description": "세부 의도",
        },
        "target_categories": _nullable({"type": "array", "items": {"type": "string"}},
                                       "대상 카테고리 목록 (shoes, top, bottom, outer, bag 등)"),
        "item_type": _nullable_enum([
            "coat", "padding", "jacket", "cardigan", "jumper",
            "sneakers", "loafers", "boots", "sandals", "slippers",
            "tshirt", "shirt", "knit", "hoodie", "sweatshirt",
            "jeans", "slacks", "jogger", "shorts",
        ], "세부 아이템 타입"),
        "reference_type": _nullable_enum(["index", "temporal", "none"], "참조 표현 유형"),
        "reference_indices": _nullable({"type": "array", "items": {"type": "integer"}},
                                       "번호 참조 시 인덱스 목록"),
        "reference_temporal": _nullable_enum(["current", "last", "previous", "first"], "시간 참조 유형"),
        "size": _nullable({"type": "string"}, "사이즈 정보 (S, M, L, XL, 95, 100 등)"),
        "color": _nullable({"type": "string"}, "색상 정보"),
        "brand": _nullable({"type": "string"}, "브랜드명 (영문 소문자)"),
        "pattern": _nullable_enum([
            "stripe", "polka_dot", "check", "solid", "floral", "paisley", "camo", "animal", "graphic", "argyle",
        ], "패턴/문양"),
        "style": _nullable_enum([
            "casual", "formal", "sporty", "vintage", "minimal", "street", "classic", "overfit", "slim",
        ], "스타일"),
        "material": _nullable_enum([
            "denim", "leather", "wool", "cotton", "linen", "velvet", "corduroy", "fur", "suede",
            "polyester", "silk",
        ], "소재"),
        "confidence": {"type": "number", "description": "분류 확신도 (0-1)"},
    },
    "additionalProperties": False,
}
INTENT_SCHEMA["required"] = list(INTENT_SCHEMA["properties"])


class ClaudeIntentClassifier:
    """LangChainService.classify_intent와 같은 인터페이스"""

    def __init__(self, client: Any, model: str = "claude-opus-5-5", effort: str = "low",
                 timeout_s: float = 20.0):
        self.client = client
        self.model = model
        self.effort = effort
        self.timeout_s = timeout_s
        self.usage: Dict[str, int] = {}      # 누적 사용량(평가에서 읽는다)

    def classify_intent(self, message: str, context: Optional[dict] = None) -> Optional[dict]:
        ctx = context or {}
        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=4000,
                system=[{"type": "text", "text": INTENT_SYSTEM_PROMPT,
                         "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": INTENT_USER_TEMPLATE.format(
                    message=message,
                    has_search_results=ctx.get("has_search_results", False),
                    has_user_image=ctx.get("has_user_image", False),
                    cart_count=ctx.get("cart_item_count", 0),
                )}],
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": INTENT_SCHEMA},
                },
                timeout=self.timeout_s,
            )
            self._add_usage(response)
            # 거절이나 잘린 응답은 스키마를 지키지 않을 수 있다
            if response.stop_reason != "end_turn":
                logger.warning("Claude intent classification stopped: %s", response.stop_reason)
                return None
            raw = json.loads(next(b.text for b in response.content if b.type == "text"))
        except (anthropic.APIError, StopIteration, ValueError) as e:
            logger.error("Claude intent classification failed: %s: %s", type(e).__name__, e)
            return None

        result = {
            "intent": raw["intent"],
            "sub_intent": raw["sub_intent"],
            "search_params": {
                "target_categories": raw.get("target_categories") or [],
                "color": raw.get("color"),
                "brand": raw.get("brand"),
                "item_type": raw.get("item_type"),
                "pattern": raw.get("pattern"),
                "style": raw.get("style"),
                "material": raw.get("material"),
            },
            "commerce_params": {"size": raw.get("size")},
            "references": {
                "type": raw.get("reference_type") or "none",
                "indices": raw.get("reference_indices") or [],
                "temporal": raw.get("reference_temporal"),
            },
            "confidence": raw.get("confidence", 0.0),
        }
        logger.info("Claude Intent Classification: %s/%s (confidence: %.2f)",
                    result["intent"], result["sub_intent"], result["confidence"])
        return result

    def _add_usage(self, response: Any) -> None:
        usage = getattr(response, "usage", None)
        for key in ("input_tokens", "output_tokens",
                    "cache_read_input_tokens", "cache_creation_input_tokens"):
            self.usage[key] = self.usage.get(key, 0) + (getattr(usage, key, 0) or 0)
        self.usage["model_calls"] = self.usage.get("model_calls", 0) + 1
