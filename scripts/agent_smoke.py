"""
에이전트 루프 스모크 테스트 - 실제 모델 + 가짜 상품 데이터

Django, DB, OpenSearch 없이 모델이 도구를 제대로 고르는지만 본다.
실제 API를 호출하므로 비용이 든다(발화 하나에 모델 호출 1~3회).

    pip install anthropic==1.17.0
    export ANTHROPIC_API_KEY=...
    python scripts/agent_smoke.py                      # 기본 시나리오
    python scripts/agent_smoke.py "흰 셔츠 찾아서 입혀줘"   # 직접 입력(같은 세션으로 이어짐)
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import anthropic  # noqa: E402

from agents.agent_loop import AgentConfig, AgentLoop  # noqa: E402
from agents.tools import ToolExecutor  # noqa: E402

CATALOG = [
    {"product_id": 101, "brand_name": "무신사 스탠다드", "product_name": "오버핏 후드 티셔츠 블랙",
     "selling_price": 39900, "product_url": "https://example.com/101",
     "sizes": [{"size": s} for s in ("M", "L", "XL")]},
    {"product_id": 102, "brand_name": "커버낫", "product_name": "아치 로고 후드 블랙",
     "selling_price": 69000, "product_url": "https://example.com/102",
     "sizes": [{"size": s} for s in ("S", "M", "L")]},
    {"product_id": 103, "brand_name": "나이키", "product_name": "클럽 플리스 풀오버 후디",
     "selling_price": 75000, "product_url": "https://example.com/103",
     "sizes": [{"size": s} for s in ("M", "L")]},
]


def _block(type_, text, **data):
    return {"text": text, "type": type_, "data": data, "suggestions": []}


class FakeSearch:
    def text_search(self, message, context, is_retry=False, offset=0):
        context.update(search_results=CATALOG, has_search_results=True,
                       last_search_type="text", last_search_query=message)
        return _block("search_results", "찾은 상품이에요:", total_count=len(CATALOG),
                      products=[dict(p, index=i) for i, p in enumerate(CATALOG, 1)])

    def refine_search(self, message, context):
        return self.text_search(message, context)

    def similar_search(self, context):
        return self.text_search("similar", context)


class FakeFitting:
    def single_fitting(self, context, message=""):
        context.update(fitting_pending=True, current_fitting_id=55)
        return _block("fitting_pending", "피팅 중이에요", fitting_id=55,
                      product_name=context["selected_product"]["product_name"])

    def get_fitting_status(self, fitting_id):
        return _block("fitting_pending", "피팅 중이에요", fitting_id=fitting_id)


class FakeCommerce:
    def __init__(self):
        self.cart = []

    def add_to_cart(self, message, context):
        params = context["intent_result"]["commerce_params"]
        product = context["selected_product"]
        if not params.get("size"):
            return _block("ask_size", "사이즈를 선택해주세요",
                          sizes=[s["size"] for s in product["sizes"]])
        self.cart.append((product, params["size"], params["quantity"]))
        return _block("cart_added", "장바구니에 담았어요", product_name=product["product_name"],
                      size=params["size"], quantity=params["quantity"])

    def view_cart(self):
        total = sum(p["selling_price"] * q for p, _, q in self.cart)
        return _block("cart_list", "장바구니", total_price=total,
                      items=[{"product_name": p["product_name"], "size": s, "quantity": q}
                             for p, s, q in self.cart])

    def recommend_size(self, message, context):
        return _block("size_recommendation", "L 사이즈를 추천해요", recommended_size="L")

    def checkout(self, context):
        total = sum(p["selling_price"] * q for p, _, q in self.cart)
        self.cart = []
        return _block("order_created", "주문이 완료되었어요", order_id=9001, total_price=total)

    def order_status(self, message):
        return _block("order_list", "최근 주문", orders=[{"order_id": 9001, "status": "PAID"}])

    def cancel_order(self, message):
        return _block("order_cancelled", "주문이 취소되었어요", order_id=9001)


SCENARIO = [
    ("검정 후드티 찾아서 제일 싼 걸로 입혀줘", None),      # 복합: 검색 → 피팅
    ("2번 장바구니에 담아줘", None),                      # 사이즈를 되물어야 함
    ("M으로", None),                                    # 앞 턴을 이어 받아 담기
    ("결제할게", None),                                  # 확인 요청만, 실행하면 안 됨
    ("", True),                                         # 확인 버튼 → 코드가 실행
    ("오늘 저녁 메뉴 추천해줘", None),                     # 범위 밖
]


def main():
    agents = {"search": FakeSearch(), "fitting": FakeFitting(), "commerce": FakeCommerce()}
    loop = AgentLoop(
        anthropic.Anthropic(max_retries=1),
        AgentConfig(
            model=os.getenv("AGENT_MODEL", "claude-opus-5-5"),
            effort=os.getenv("AGENT_EFFORT", "low"),
            use_fallbacks=os.getenv("AGENT_USE_FALLBACKS", "true").lower() == "true",
        ),
        executor_factory=lambda ctx: ToolExecutor(ctx, agent_factory=lambda uid: agents),
    )
    session = {"has_user_image": True}
    turns = [(m, None) for m in sys.argv[1:]] or SCENARIO

    for message, confirm in turns:
        print(f"\n\033[1m사용자:\033[0m {message or '(확인 버튼: ' + str(confirm) + ')'}")
        result = loop.run_turn(1, session, message, confirm=confirm)
        for step in result.steps:
            print(f"  · {step['tool']} {json.dumps(step['input'], ensure_ascii=False)}"
                  f" → {step['status']} ({step['ms']}ms)")
        print(f"\033[1m에이전트:\033[0m {result.text}")
        print(f"  카드: {[b['type'] for b in result.blocks]}"
              f" | 확인 요청: {result.confirmation} | 종료: {result.stop} | {result.usage}")


if __name__ == "__main__":
    main()
