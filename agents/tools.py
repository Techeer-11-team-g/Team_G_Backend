"""
에이전트 도구 정의와 실행기 (/chat/v2용)

모델이 고를 수 있는 도구 목록(TOOL_DEFINITIONS)과, 도구 호출을 기존 서브 에이전트
(SearchAgent / FittingAgent / CommerceAgent) 메서드로 연결하는 ToolExecutor를 둔다.

설계 기준
- 도구 입력은 JSON Schema(strict)로 고정한다. 범위 검사처럼 스키마로 표현할 수 없는
  조건은 실행기에서 검사하고, 실패하면 is_error 결과로 모델에 돌려준다.
- 도구 결과는 둘로 나눈다.
    content  : 모델이 다음 행동을 정할 때 읽는 요약(JSON 문자열)
    ui_block : 프론트가 그대로 그리는 블록(상품 카드, 가격, 주문 금액)
  상품명·가격·주문 금액 같은 사실 데이터는 ui_block으로만 화면에 나간다.
- 되돌릴 수 없는 도구(checkout, cancel_order)는 confirmed=True 없이는 실행하지 않는다.
  confirmed는 모델 입력이 아니라 루프 코드가 사용자 확인을 받은 뒤 넘기는 값이다.
- 이 모듈은 import 시점에 Django에 의존하지 않는다. 서브 에이전트는 실제 호출 때 불러온다.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

CATEGORIES = ["top", "bottom", "outer", "shoes", "bag", "hat", "skirt"]

# 사용자 확인 없이는 실행하지 않는 도구
CONFIRMATION_REQUIRED_TOOLS = frozenset({"checkout", "cancel_order"})

MAX_PRODUCTS_IN_SUMMARY = 5


# ============ 도구 스키마 ============

def _tool(name: str, description: str, properties: Dict[str, Any],
          required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
            "additionalProperties": False,
        },
    }


_FILTER_PROPERTIES = {
    "category": {
        "type": "string",
        "enum": CATEGORIES,
        "description": "상품 카테고리. 사용자가 종류를 말했을 때만 넣는다.",
    },
    "brand": {"type": "string", "description": "브랜드명. 사용자가 말한 표기 그대로."},
    "color": {"type": "string", "description": "색상. 영어 소문자(black, white, navy 등)."},
    "pattern": {"type": "string", "description": "무늬. 영어 소문자(stripe, check, solid 등)."},
    "style": {"type": "string", "description": "스타일. 영어 소문자(casual, formal, street 등)."},
    "material": {"type": "string", "description": "소재. 영어 소문자(denim, leather, knit 등)."},
}

_PRODUCT_INDEX = {
    "type": "integer",
    "description": "가장 최근 검색 결과에서의 상품 번호(1부터). 사용자가 '2번', '두 번째 거'처럼 "
                   "가리킨 상품을 이 번호로 바꿔 넣는다.",
}

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    _tool(
        "search_products",
        "텍스트 조건으로 상품을 새로 검색한다. 사용자가 찾고 싶은 옷을 말로 설명했을 때 호출한다. "
        "직전 검색의 조건 일부만 바꾸는 요청이면 refine_results를, 같은 조건으로 다른 상품을 "
        "더 보고 싶다는 요청이면 show_more_results를 쓴다. 결과로 최대 5개 상품이 번호와 함께 온다.",
        {
            "query": {
                "type": "string",
                "description": "검색어. 사용자의 표현을 살린 짧은 문장(예: '오버핏 검정 후드티').",
            },
            **_FILTER_PROPERTIES,
        },
        ["query"],
    ),
    _tool(
        "refine_results",
        "직전 검색 결과를 조건을 바꿔 다시 찾는다. '검은색으로', '더 캐주얼하게', '나이키 말고'처럼 "
        "이전 검색을 전제로 한 요청일 때 호출한다. 이미지 분석 결과에도 쓸 수 있다. "
        "이전 검색이 없으면 search_products를 쓴다.",
        {
            "instruction": {
                "type": "string",
                "description": "사용자가 바꾸고 싶어 한 내용을 한국어 한 문장으로.",
            },
            **_FILTER_PROPERTIES,
        },
        ["instruction"],
    ),
    _tool(
        "show_more_results",
        "직전 검색과 같은 조건으로 아직 보여주지 않은 다음 상품들을 가져온다. "
        "'다른 거 보여줘', '더 없어?'처럼 조건 변경 없이 결과만 더 원할 때 호출한다.",
        {},
    ),
    _tool(
        "find_similar",
        "특정 상품과 비슷한 상품을 찾는다. '이거랑 비슷한 거', '2번 같은 스타일'처럼 "
        "검색 결과의 상품을 기준으로 삼을 때 호출한다.",
        {"product_index": _PRODUCT_INDEX},
        ["product_index"],
    ),
    _tool(
        "analyze_image",
        "사용자가 이번 메시지에 첨부한 이미지를 분석해 사진 속 옷과 비슷한 상품을 찾는다. "
        "이미지가 첨부됐고 사용자가 그 옷을 찾고 싶어 할 때 호출한다. 분석은 비동기로 돌아가므로 "
        "결과는 바로 오지 않고 analysis_id와 대기 상태가 온다. 이미지가 없으면 호출하지 않는다.",
        {
            "focus": {
                "type": "string",
                "description": "사진에서 특정 부분만 원할 때 그 요청(예: '신발만'). 없으면 생략.",
            },
            "category": _FILTER_PROPERTIES["category"],
        },
    ),
    _tool(
        "start_fitting",
        "검색 결과의 상품 하나를 사용자 전신 사진에 가상으로 입혀 본다. '입어볼래', '피팅해줘'일 때 "
        "호출한다. 먼저 검색 결과가 있어야 하므로, 결과가 없으면 search_products부터 호출한다. "
        "피팅은 비동기라 fitting_id와 대기 상태가 오고, 끝났는지는 get_fitting_status로 확인한다.",
        {"product_index": _PRODUCT_INDEX},
        ["product_index"],
    ),
    _tool(
        "get_fitting_status",
        "start_fitting으로 시작한 피팅이 끝났는지 확인한다. 사용자가 피팅 결과를 물었을 때 호출한다.",
        {"fitting_id": {"type": "integer", "description": "start_fitting이 돌려준 fitting_id."}},
        ["fitting_id"],
    ),
    _tool(
        "add_to_cart",
        "검색 결과의 상품을 장바구니에 담는다. 사용자가 사이즈를 말하지 않았으면 size를 비워서 "
        "호출한다. 그러면 선택 가능한 사이즈 목록이 오고, 그 목록을 사용자에게 물은 뒤 size를 채워 "
        "다시 호출한다. 사이즈를 추측해서 넣지 않는다.",
        {
            "product_index": _PRODUCT_INDEX,
            "size": {"type": "string", "description": "사용자가 고른 사이즈(예: M, 270, FREE)."},
            "quantity": {"type": "integer", "description": "수량. 말하지 않았으면 생략(1개)."},
        },
        ["product_index"],
    ),
    _tool(
        "view_cart",
        "장바구니에 담긴 상품과 합계를 조회한다. 장바구니를 보여 달라는 요청이거나, "
        "결제 전에 담긴 내용을 확인해야 할 때 호출한다.",
        {},
    ),
    _tool(
        "remove_from_cart",
        "장바구니에서 상품을 뺀다. cart_index는 view_cart 결과의 순번(1부터)이다. "
        "장바구니 전체를 비우라는 요청이면 clear_all을 true로 한다. 둘 중 하나는 반드시 넣는다.",
        {
            "cart_index": {"type": "integer", "description": "뺄 상품의 장바구니 순번(1부터)."},
            "clear_all": {"type": "boolean", "description": "전체 비우기 여부."},
        },
    ),
    _tool(
        "update_cart_quantity",
        "장바구니에 이미 담긴 상품의 수량을 바꾼다. cart_index는 view_cart 결과의 순번(1부터)이다. "
        "'장바구니 1번 3개로 바꿔줘'처럼 담긴 상품의 수량 변경일 때 호출한다. 새로 담는 것은 add_to_cart다.",
        {
            "cart_index": {"type": "integer", "description": "수량을 바꿀 상품의 장바구니 순번(1부터)."},
            "quantity": {"type": "integer", "description": "바꿀 수량(1~99)."},
        },
        ["cart_index", "quantity"],
    ),
    _tool(
        "recommend_size",
        "키와 몸무게로 상품의 사이즈를 추천한다. '무슨 사이즈가 맞을까'일 때 호출한다. "
        "사용자가 이번 대화에서 키·몸무게를 말했으면 넣고, 아니면 생략한다(저장된 프로필을 쓴다). "
        "프로필에도 없으면 신체 정보가 필요하다는 결과가 온다.",
        {
            "product_index": _PRODUCT_INDEX,
            "height_cm": {"type": "integer", "description": "키(cm)."},
            "weight_kg": {"type": "integer", "description": "몸무게(kg)."},
        },
        ["product_index"],
    ),
    _tool(
        "checkout",
        "장바구니에 담긴 상품 전부로 주문을 만든다. 되돌릴 수 없는 동작이다. 사용자가 결제·주문을 "
        "분명히 요청했을 때만 호출한다. 호출하면 시스템이 사용자에게 확인을 받은 뒤 실행한다.",
        {},
    ),
    _tool(
        "get_order_status",
        "주문 상태를 조회한다. order_id를 넣으면 그 주문을, 생략하면 최근 주문 목록을 돌려준다.",
        {"order_id": {"type": "integer", "description": "주문 번호."}},
    ),
    _tool(
        "cancel_order",
        "주문을 취소한다. 되돌릴 수 없는 동작이다. 사용자가 주문 번호를 말하며 취소를 분명히 "
        "요청했을 때만 호출한다. 번호를 모르면 get_order_status로 먼저 확인한다. "
        "호출하면 시스템이 사용자에게 확인을 받은 뒤 실행한다.",
        {"order_id": {"type": "integer", "description": "취소할 주문 번호."}},
        ["order_id"],
    ),
]

TOOL_NAMES = frozenset(t["name"] for t in TOOL_DEFINITIONS)
_SCHEMAS = {t["name"]: t["input_schema"] for t in TOOL_DEFINITIONS}

_JSON_TYPES = {"string": str, "integer": int, "boolean": bool}


# ============ 결과 / 컨텍스트 ============

@dataclass
class ToolResult:
    """도구 실행 결과"""
    summary: Dict[str, Any]                      # 모델에 돌려줄 요약
    ui_block: Optional[Dict[str, Any]] = None    # 프론트에 그대로 내려갈 블록
    is_error: bool = False
    needs_confirmation: bool = False             # 사용자 확인 대기(도구는 실행되지 않음)

    @property
    def content(self) -> str:
        """tool_result 블록의 content로 넣을 문자열"""
        return json.dumps(self.summary, ensure_ascii=False)


@dataclass
class ToolContext:
    """한 턴 동안 도구들이 공유하는 실행 환경"""
    user_id: int
    session: Dict[str, Any] = field(default_factory=dict)   # Redis 세션 컨텍스트(도구가 직접 고친다)
    image: Optional[bytes] = None                           # 이번 메시지에 첨부된 이미지


class ToolInputError(ValueError):
    """도구 입력이 스키마나 현재 상태와 맞지 않음. 모델에 is_error로 돌려준다."""


def _default_agents(user_id: int) -> Dict[str, Any]:
    from agents.sub_agents import SearchAgent, FittingAgent, CommerceAgent
    return {
        "search": SearchAgent(user_id),
        "fitting": FittingAgent(user_id),
        "commerce": CommerceAgent(user_id),
    }


# ============ 실행기 ============

class ToolExecutor:
    """
    도구 이름과 입력을 받아 기존 서브 에이전트 메서드를 호출한다.

    서브 에이전트는 검색 조건과 상품 참조를 context['intent_result']에서 읽도록 만들어져 있다.
    규칙 기반 버전에서는 의도 분류기가 그 값을 채웠고, 여기서는 모델이 준 도구 입력으로 채운다.
    """

    def __init__(self, ctx: ToolContext,
                 agent_factory: Callable[[int], Dict[str, Any]] = _default_agents):
        self.ctx = ctx
        self._agent_factory = agent_factory
        self._agents: Optional[Dict[str, Any]] = None

    def _agent(self, name: str):
        if self._agents is None:
            self._agents = self._agent_factory(self.ctx.user_id)
        return self._agents[name]

    def execute(self, name: str, tool_input: Dict[str, Any], confirmed: bool = False) -> ToolResult:
        """도구 하나를 실행한다. 예외는 밖으로 내보내지 않고 is_error 결과로 바꾼다."""
        try:
            if name not in TOOL_NAMES:
                raise ToolInputError(f"없는 도구입니다: {name}")
            tool_input = tool_input or {}
            validate_input(name, tool_input)

            if name in CONFIRMATION_REQUIRED_TOOLS and not confirmed:
                return ToolResult(
                    summary={
                        "status": "confirmation_required",
                        "message": "사용자 확인이 필요해 아직 실행하지 않았습니다. "
                                   "확인 요청이 사용자에게 표시됩니다.",
                    },
                    needs_confirmation=True,
                )

            response = getattr(self, f"_run_{name}")(tool_input)
            # 규칙 기반 버전의 다회차 상태 머신은 쓰지 않는다. 되묻기는 모델이 맡는다.
            self.ctx.session["pending_action"] = None
            return _to_result(response)

        except ToolInputError as e:
            return ToolResult(summary={"status": "invalid_input", "message": str(e)}, is_error=True)
        except Exception:
            logger.exception("tool failed: %s", name)
            return ToolResult(
                summary={"status": "tool_error",
                         "message": f"{name} 실행 중 오류가 발생했습니다. 같은 입력으로 다시 호출하지 마세요."},
                is_error=True,
            )

    # ---- 컨텍스트 채우기 ----

    def _set_intent(self, **parts: Dict[str, Any]) -> None:
        self.ctx.session["intent_result"] = parts

    def _select_product(self, index: int) -> Dict[str, Any]:
        products = self.ctx.session.get("search_results") or []
        if not products:
            raise ToolInputError("검색 결과가 없습니다. 먼저 search_products로 상품을 찾으세요.")
        if not 1 <= index <= len(products):
            raise ToolInputError(f"product_index는 1~{len(products)} 사이여야 합니다.")
        product = products[index - 1]
        self.ctx.session["selected_product"] = product
        return product

    @staticmethod
    def _search_params(tool_input: Dict[str, Any]) -> Dict[str, Any]:
        params = {k: tool_input[k] for k in ("brand", "color", "pattern", "style", "material")
                  if tool_input.get(k)}
        if tool_input.get("category"):
            params["target_categories"] = [tool_input["category"]]
        return params

    # ---- 검색 ----

    def _run_search_products(self, i):
        s = self.ctx.session
        s["last_search_params"] = None
        s["last_search_query"] = None
        s["search_offset"] = 0
        self._set_intent(search_params=self._search_params(i))
        return self._agent("search").text_search(i["query"], s)

    def _run_refine_results(self, i):
        s = self.ctx.session
        if not s.get("last_search_query") and not s.get("current_analysis_id"):
            raise ToolInputError("이전 검색이 없습니다. search_products를 사용하세요.")
        self._set_intent(search_params=self._search_params(i))
        return self._agent("search").refine_search(i["instruction"], s)

    def _run_show_more_results(self, i):
        s = self.ctx.session
        search = self._agent("search")
        if s.get("last_search_type") == "image":
            analysis_id = s.get("current_analysis_id")
            if not analysis_id:
                raise ToolInputError("이전 이미지 분석이 없습니다.")
            self._set_intent()
            return search.retry_image_search(analysis_id, s, "")
        query = s.get("last_search_query")
        if not query:
            raise ToolInputError("이전 검색이 없습니다. search_products를 사용하세요.")
        offset = s.get("search_offset", 0) + 5
        s["search_offset"] = offset
        self._set_intent(search_params=s.get("last_search_params") or {})
        return search.text_search(query, s, is_retry=True, offset=offset)

    def _run_find_similar(self, i):
        self._select_product(i["product_index"])
        self._set_intent()
        return self._agent("search").similar_search(self.ctx.session)

    def _run_analyze_image(self, i):
        if not self.ctx.image:
            raise ToolInputError("이번 메시지에 첨부된 이미지가 없습니다.")
        self._set_intent(search_params=self._search_params(i))
        return self._agent("search").image_search(self.ctx.image, i.get("focus") or "", self.ctx.session)

    # ---- 피팅 ----

    def _run_start_fitting(self, i):
        self._select_product(i["product_index"])
        self._set_intent(references={"indices": [i["product_index"]]})
        return self._agent("fitting").single_fitting(self.ctx.session, "")

    def _run_get_fitting_status(self, i):
        return self._agent("fitting").get_fitting_status(i["fitting_id"])

    # ---- 커머스 ----

    def _run_add_to_cart(self, i):
        product = self._select_product(i["product_index"])
        size = i.get("size")
        quantity = i.get("quantity", 1)
        if not 1 <= quantity <= 99:
            raise ToolInputError("quantity는 1~99 사이여야 합니다.")
        if size:
            size = size.strip().upper()
            available = _size_values(product)
            if available and size not in [a.upper() for a in available]:
                raise ToolInputError(
                    f"'{size}' 사이즈는 이 상품에 없습니다. 가능한 사이즈: {', '.join(available)}"
                )
        commerce_params = {"quantity": quantity}
        if size:
            commerce_params["size"] = size
        self._set_intent(references={"indices": [i["product_index"]]},
                         commerce_params=commerce_params)
        return self._agent("commerce").add_to_cart("", self.ctx.session)

    def _run_view_cart(self, i):
        return self._agent("commerce").view_cart()

    def _run_remove_from_cart(self, i):
        clear_all = bool(i.get("clear_all"))
        cart_index = i.get("cart_index")
        if clear_all == (cart_index is not None):
            raise ToolInputError("cart_index와 clear_all 중 하나만 넣어야 합니다.")
        if cart_index is not None and cart_index < 1:
            raise ToolInputError("cart_index는 1 이상이어야 합니다.")
        if clear_all:
            self._set_intent()
            # 기존 메서드는 메시지의 '전부'로 전체 비우기를 판단한다
            return self._agent("commerce").remove_from_cart("전부 비워줘", self.ctx.session)
        self._set_intent(references={"indices": [cart_index]})
        return self._agent("commerce").remove_from_cart("", self.ctx.session)

    def _run_update_cart_quantity(self, i):
        if i["cart_index"] < 1:
            raise ToolInputError("cart_index는 1 이상이어야 합니다.")
        if not 1 <= i["quantity"] <= 99:
            raise ToolInputError("quantity는 1~99 사이여야 합니다.")
        self._set_intent(references={"indices": [i["cart_index"]]})
        # 기존 메서드는 메시지의 'N개'에서 수량을 읽는다
        return self._agent("commerce").update_cart(f"{i['quantity']}개로", self.ctx.session)

    def _run_recommend_size(self, i):
        self._select_product(i["product_index"])
        body_info = {}
        if i.get("height_cm") is not None:
            if not 140 <= i["height_cm"] <= 220:
                raise ToolInputError("height_cm는 140~220 사이여야 합니다.")
            body_info["height"] = i["height_cm"]
        if i.get("weight_kg") is not None:
            if not 30 <= i["weight_kg"] <= 150:
                raise ToolInputError("weight_kg는 30~150 사이여야 합니다.")
            body_info["weight"] = i["weight_kg"]
        self._set_intent(commerce_params={"body_info": body_info})
        return self._agent("commerce").recommend_size("", self.ctx.session)

    def _run_checkout(self, i):
        return self._agent("commerce").checkout(self.ctx.session)

    def _run_get_order_status(self, i):
        order_id = i.get("order_id")
        return self._agent("commerce").order_status(f"#{order_id}" if order_id else "")

    def _run_cancel_order(self, i):
        return self._agent("commerce").cancel_order(f"#{i['order_id']}")


# ============ 입력 검증 / 결과 변환 ============

def validate_input(name: str, tool_input: Dict[str, Any]) -> None:
    """도구 입력을 스키마와 대조한다. strict를 쓰더라도 실행 전에 한 번 더 확인한다."""
    schema = _SCHEMAS[name]
    if not isinstance(tool_input, dict):
        raise ToolInputError("입력은 객체여야 합니다.")
    props = schema["properties"]
    unknown = set(tool_input) - set(props)
    if unknown:
        raise ToolInputError(f"알 수 없는 입력: {', '.join(sorted(unknown))}")
    missing = [k for k in schema["required"] if k not in tool_input]
    if missing:
        raise ToolInputError(f"필수 입력 누락: {', '.join(missing)}")
    for key, value in tool_input.items():
        spec = props[key]
        expected = _JSON_TYPES[spec["type"]]
        # bool은 int의 하위 타입이라 따로 막는다
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ToolInputError(f"{key}의 타입이 {spec['type']}이어야 합니다.")
        if "enum" in spec and value not in spec["enum"]:
            raise ToolInputError(f"{key}는 다음 중 하나여야 합니다: {', '.join(spec['enum'])}")


def _size_values(product: Dict[str, Any]) -> List[str]:
    sizes = product.get("sizes") or []
    if sizes and isinstance(sizes[0], dict):
        return [s["size"] for s in sizes if s.get("size")]
    return [str(s) for s in sizes]


def _product_brief(index: int, p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "index": p.get("index", index),
        "brand": p.get("brand_name", ""),
        "name": p.get("product_name", ""),
        "price": p.get("selling_price", 0),
        "sizes": _size_values(p),
    }


def _to_result(response: Dict[str, Any]) -> ToolResult:
    """
    서브 에이전트 응답({text, type, data, suggestions})을 ToolResult로 바꾼다.

    모델에는 판단에 필요한 만큼만 준다(이미지 URL, bbox 등은 뺀다). 원본은 ui_block으로 보존한다.
    """
    rtype = response.get("type", "unknown")
    data = response.get("data") or {}
    summary: Dict[str, Any] = {"status": rtype}

    if rtype == "search_results":
        products = data.get("products") or []
        summary["products"] = [
            _product_brief(n, p) for n, p in enumerate(products[:MAX_PRODUCTS_IN_SUMMARY], 1)
        ]
        summary["total_count"] = data.get("total_count", len(products))
    elif rtype == "error":
        summary["error_type"] = data.get("error_type")
        summary["message"] = response.get("text", "")
    else:
        # 그 외 응답은 data가 작으므로 URL만 빼고 그대로 준다
        summary["message"] = response.get("text", "")
        slim = _strip_urls(data)
        if slim:
            summary["data"] = slim

    return ToolResult(summary=summary, ui_block=response, is_error=(rtype == "error"))


def _strip_urls(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_urls(v) for k, v in value.items()
                if not (k.endswith("_url") or k in ("bbox", "image"))}
    if isinstance(value, list):
        return [_strip_urls(v) for v in value[:10]]
    return value
