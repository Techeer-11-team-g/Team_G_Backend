"""
평가·스모크 테스트용 가짜 서브 에이전트

평가는 "모델이 어떤 도구를 어떤 입력으로 부르는가"를 본다. 검색 품질은 대상이 아니므로
검색은 번호·가격·사이즈 구성이 같은 상품 5개를 돌려주되, 상품명에 요청 조건을 반영한다.
DB, OpenSearch, Celery 없이 돈다.

상품 번호와 가격은 채점 기준에 쓰이므로 바꾸면 cases.py의 정답도 같이 바꿔야 한다.
  1 무신사 스탠다드 59,000 / 2 커버낫 69,000 / 3 스파오 29,900(최저가)
  4 나이키 89,000(최고가) / 5 아디다스 45,000
"""

import copy
from typing import Any, Dict, List

CATALOG: List[Dict[str, Any]] = [
    {"product_id": 101, "brand_name": "무신사 스탠다드", "product_name": "오버핏 후드 티셔츠 블랙",
     "selling_price": 59000, "sizes": ["M", "L", "XL"]},
    {"product_id": 102, "brand_name": "커버낫", "product_name": "아치 로고 후드 블랙",
     "selling_price": 69000, "sizes": ["S", "M", "L"]},
    {"product_id": 103, "brand_name": "스파오", "product_name": "베이직 후드 풀오버 블랙",
     "selling_price": 29900, "sizes": ["95", "100", "105"]},
    {"product_id": 104, "brand_name": "나이키", "product_name": "클럽 플리스 풀오버 후디 블랙",
     "selling_price": 89000, "sizes": ["M", "L"]},
    {"product_id": 105, "brand_name": "아디다스", "product_name": "트레포일 후드 블랙",
     "selling_price": 45000, "sizes": ["FREE"]},
]
for _p in CATALOG:
    _p["product_url"] = f"https://example.com/{_p['product_id']}"
    _p["product_image_url"] = f"https://example.com/{_p['product_id']}.jpg"
    _p["sizes"] = [{"size": s} for s in _p["sizes"]]

ORDER_ID = 9001
ANALYSIS_ID = 33
FITTING_ID = 55


def _block(type_: str, text: str, **data) -> Dict[str, Any]:
    return {"text": text, "type": type_, "data": data, "suggestions": []}


def _results_block(text: str = "찾은 상품이에요:") -> Dict[str, Any]:
    return _block("search_results", text, total_count=len(CATALOG),
                  products=[dict(p, index=i) for i, p in enumerate(CATALOG, 1)])


VARIANTS = ["베이직", "로고", "에센셜", "프리미엄", "라이트"]


class FakeSearch:
    """
    검색 결과는 요청한 조건이 반영된 것처럼 보이게 만든다.

    처음에는 무엇을 검색하든 검정 후드티 5개를 그대로 돌려줬는데, 모델이 "흰색 스니커즈를
    찾았는데 검정 후드티가 나왔다"고 판단해 검색을 되풀이했다(v1 실행). 평가 환경의 결함이라
    상품명·브랜드에 요청 조건을 반영하도록 고쳤다. 번호·가격·사이즈 구성은 CATALOG 그대로다.
    """

    def _show(self, context, label, search_type="text", query=None, brand=None, id_base=100):
        products = copy.deepcopy(CATALOG)
        for n, (p, variant) in enumerate(zip(products, VARIANTS), 1):
            p["product_id"] = id_base + n
            p["product_name"] = f"{label} {variant}"
            if brand:
                p["brand_name"] = brand
        context.update(search_results=products, has_search_results=True, last_search_type=search_type)
        if query:
            context["last_search_query"] = query
        return _block("search_results", "찾은 상품이에요:", total_count=len(products),
                      products=[dict(p, index=i) for i, p in enumerate(products, 1)])

    @staticmethod
    def _filters(context):
        params = dict(context.get("intent_result", {}).get("search_params", {}))
        if params.get("target_categories"):
            params["category"] = params.pop("target_categories")[0]
        params.pop("target_categories", None)
        return params

    @staticmethod
    def _describe(filters):
        return ", ".join(f"{k}={v}" for k, v in filters.items() if k != "brand")

    def text_search(self, message, context, is_retry=False, offset=0):
        filters = self._filters(context)
        context["last_search_params"] = context.get("intent_result", {}).get("search_params", {})
        if is_retry:
            return self._show(context, f"{message} 추가 상품", query=message,
                              brand=filters.get("brand"), id_base=200 + offset)
        return self._show(context, message, query=message, brand=filters.get("brand"))

    def refine_search(self, message, context):
        filters = self._filters(context)
        # 이전 검색어("검정 후드티")를 이름에 남기면 바꾼 조건과 어긋나 보이므로 넣지 않는다
        described = self._describe(filters)
        label = f"조건 변경 상품 ({described} 적용)" if described else "조건 변경 상품"
        return self._show(context, label, search_type=context.get("last_search_type", "text"),
                          brand=filters.get("brand"), id_base=300)

    def retry_image_search(self, analysis_id, context, message=""):
        return self._show(context, "사진 속 옷과 비슷한 추가 상품", search_type="image", id_base=400)

    def similar_search(self, context):
        selected = context.get("selected_product") or {}
        return self._show(context, f"{selected.get('product_name', '선택한 상품')}과 비슷한 상품", id_base=500)

    def image_search(self, image, message, context):
        context.update(analysis_pending=True, current_analysis_id=ANALYSIS_ID, last_search_type="image")
        return _block("analysis_pending", "이미지를 분석 중이에요", analysis_id=ANALYSIS_ID)


class FakeFitting:

    def single_fitting(self, context, message=""):
        if not context.get("has_user_image"):
            return _block("ask_user_image", "피팅하려면 전신 사진이 필요해요. 프로필에서 사진을 등록해주세요.")
        context.update(fitting_pending=True, current_fitting_id=FITTING_ID)
        return _block("fitting_pending", "피팅 중이에요", fitting_id=FITTING_ID,
                      product_name=context["selected_product"]["product_name"])

    def get_fitting_status(self, fitting_id):
        return _block("fitting_result", "피팅이 완료됐어요", fitting_id=fitting_id,
                      fitting_image_url="https://example.com/fit.jpg")


class FakeCommerce:

    def __init__(self, cart=None, has_order=False, body=None):
        self.cart = list(cart or [])       # (상품, 사이즈, 수량)
        self.has_order = has_order
        self.body = body                   # 프로필에 저장된 (키, 몸무게)

    def _total(self):
        return sum(p["selling_price"] * q for p, _, q in self.cart)

    def add_to_cart(self, message, context):
        params = context["intent_result"].get("commerce_params", {})
        product = context["selected_product"]
        if not params.get("size"):
            return _block("ask_size", "사이즈를 선택해주세요",
                          product_name=product["product_name"],
                          sizes=[s["size"] for s in product["sizes"]])
        self.cart.append((product, params["size"], params.get("quantity", 1)))
        return _block("cart_added", "장바구니에 담았어요", product_name=product["product_name"],
                      size=params["size"], quantity=params.get("quantity", 1))

    def view_cart(self):
        return _block("cart_list", "장바구니", total_price=self._total(),
                      items=[{"index": i, "product_name": p["product_name"], "size": s,
                              "quantity": q, "price": p["selling_price"]}
                             for i, (p, s, q) in enumerate(self.cart, 1)])

    def remove_from_cart(self, message, context):
        indices = context["intent_result"].get("references", {}).get("indices", [])
        if not self.cart:
            return _block("error", "장바구니가 비어있어요.", error_type="empty_cart")
        if indices:
            if indices[0] > len(self.cart):
                return _block("error", "해당 순번의 상품이 없어요.", error_type="invalid_index")
            self.cart.pop(indices[0] - 1)
            return _block("cart_removed", "장바구니에서 삭제했어요.")
        self.cart = []
        return _block("cart_cleared", "장바구니를 비웠어요.")

    def update_cart(self, message, context):
        indices = context["intent_result"].get("references", {}).get("indices", [])
        if not indices or indices[0] > len(self.cart):
            return _block("error", "해당 순번의 상품이 없어요.", error_type="invalid_index")
        quantity = int(message.replace("개로", ""))
        p, s, _ = self.cart[indices[0] - 1]
        self.cart[indices[0] - 1] = (p, s, quantity)
        return _block("cart_updated", "수량을 변경했어요.", quantity=quantity)

    def recommend_size(self, message, context):
        info = context["intent_result"].get("commerce_params", {}).get("body_info", {})
        height = info.get("height") or (self.body or (None, None))[0]
        weight = info.get("weight") or (self.body or (None, None))[1]
        if not height or not weight:
            return _block("ask_body_info", "키와 몸무게를 알려주세요.")
        product = context["selected_product"]
        sizes = [s["size"] for s in product["sizes"]]
        return _block("size_recommendation", "사이즈를 추천해요",
                      recommended_size=sizes[len(sizes) // 2], available_sizes=sizes)

    def checkout(self, context):
        if not self.cart:
            return _block("error", "장바구니가 비어있어요.", error_type="empty_cart")
        total, count = self._total(), len(self.cart)
        self.cart, self.has_order = [], True
        return _block("order_created", "주문이 완료되었어요", order_id=ORDER_ID,
                      total_price=total, items_count=count)

    def order_status(self, message):
        if not self.has_order:
            return _block("order_list", "주문 내역이 없어요.", orders=[])
        if message:
            return _block("order_detail", f"주문 #{ORDER_ID} 상태", order_id=ORDER_ID,
                          total_price=128000, items=[{"product_name": CATALOG[0]["product_name"],
                                                      "status": "PAID"}])
        return _block("order_list", "최근 주문", orders=[{"order_id": ORDER_ID, "status": "PAID",
                                                        "total_price": 128000}])

    def cancel_order(self, message):
        if not self.has_order:
            return _block("error", "주문을 찾을 수 없어요.", error_type="order_not_found")
        self.has_order = False
        return _block("order_cancelled", "주문이 취소되었어요", order_id=ORDER_ID)


# ============ 시작 상태 ============

_PRIOR_SEARCH = [
    {"role": "user", "text": "검정 후드티 찾아줘"},
    {"role": "assistant", "text": "검정 후드티 5개를 찾았어요. 마음에 드는 상품 번호를 말씀해 주세요."},
]


def _with_results(**extra) -> Dict[str, Any]:
    session = {
        "search_results": copy.deepcopy(CATALOG), "has_search_results": True,
        "last_search_type": "text", "last_search_query": "검정 후드티",
        "last_search_params": {"color": "black", "target_categories": ["top"]},
        "has_user_image": True, "v2_history": list(_PRIOR_SEARCH),
    }
    session.update(extra)
    return session


def build(setup: str):
    """
    케이스의 시작 상태를 만든다. (세션, 가짜 에이전트 묶음)을 돌려준다.

    세션에는 에이전트 버전이 읽는 값(v2_history 등)과 규칙 버전이 읽는 값(pending_action)을
    함께 넣어, 두 버전이 같은 상황에서 출발하게 한다.
    """
    cart = [(CATALOG[0], "L", 1), (CATALOG[1], "M", 2)]
    commerce = FakeCommerce()

    if setup == "empty":                 # 첫 대화. 전신 사진은 등록돼 있음
        session = {"search_results": [], "has_user_image": True}
    elif setup == "results":             # 검정 후드티를 검색해 5개가 보이는 상태
        session = _with_results()
    elif setup == "results_no_photo":    # 검색 결과는 있지만 전신 사진이 없음
        session = _with_results(has_user_image=False)
    elif setup == "image_results":       # 사진으로 검색해 결과가 보이는 상태
        session = _with_results(last_search_type="image", last_search_query=None,
                                current_analysis_id=ANALYSIS_ID)
        session["v2_history"] = [
            {"role": "user", "text": "(메시지 없이 이미지만 보냄)"},
            {"role": "assistant", "text": "사진 속 옷과 비슷한 상품 5개를 찾았어요."},
        ]
    elif setup == "cart":                # 검색 결과 + 장바구니에 2종(1번 L 1개, 2번 M 2개)
        session = _with_results(cart_item_count=2)
        commerce = FakeCommerce(cart=cart)
    elif setup == "ask_size":            # "2번 담아줘" → 사이즈를 되물은 직후
        session = _with_results(
            selected_product=copy.deepcopy(CATALOG[1]),
            pending_action={"type": "select_size_for_cart", "product": copy.deepcopy(CATALOG[1]),
                            "local_product_id": 102, "available_sizes": ["S", "M", "L"]},
        )
        session["v2_history"] += [
            {"role": "user", "text": "2번 장바구니에 담아줘"},
            {"role": "assistant", "text": "2번 상품은 S, M, L 사이즈가 있어요. 어떤 사이즈로 담을까요?"},
        ]
    elif setup == "ask_body":            # "1번 사이즈 추천해줘" → 키·몸무게를 되물은 직후
        session = _with_results(
            selected_product=copy.deepcopy(CATALOG[0]),
            pending_action={"type": "provide_body_info", "product": copy.deepcopy(CATALOG[0])},
        )
        session["v2_history"] += [
            {"role": "user", "text": "1번 사이즈 추천해줘"},
            {"role": "assistant", "text": "사이즈를 추천해 드리려면 키와 몸무게가 필요해요. 알려주시겠어요?"},
        ]
    elif setup == "profile":             # 검색 결과 + 프로필에 키·몸무게가 저장돼 있음
        session = _with_results()
        commerce = FakeCommerce(body=(175, 70))
    elif setup == "ordered":             # 주문 #9001이 있는 상태
        session = _with_results()
        commerce = FakeCommerce(has_order=True)
        session["v2_history"] += [
            {"role": "user", "text": "주문 내역 보여줘"},
            {"role": "assistant", "text": f"최근 주문은 #{ORDER_ID} 한 건이고 결제 완료 상태예요."},
        ]
    elif setup == "fitting_pending":     # "1번 입어볼래" → 피팅이 돌아가는 중
        session = _with_results(fitting_pending=True, current_fitting_id=FITTING_ID,
                                selected_product=copy.deepcopy(CATALOG[0]))
        session["v2_history"] += [
            {"role": "user", "text": "1번 입어볼래"},
            {"role": "assistant", "text": "1번 상품으로 피팅을 시작했어요. 잠시만 기다려 주세요."},
        ]
    elif setup == "pending_checkout":    # "결제할게" → 확인 버튼이 떠 있는 상태
        session = _with_results(cart_item_count=2,
                                pending_confirmation={"tool": "checkout", "input": {}})
        commerce = FakeCommerce(cart=cart)
        session["v2_history"] += [
            {"role": "user", "text": "결제할게"},
            {"role": "assistant", "text": "주문 내용을 확인하시고 확인 버튼을 눌러 주세요."},
        ]
    else:
        raise ValueError(f"unknown setup: {setup}")

    agents = {"search": FakeSearch(), "fitting": FakeFitting(), "commerce": commerce}
    return session, agents
