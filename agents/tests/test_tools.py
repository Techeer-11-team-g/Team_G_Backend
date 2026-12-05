"""
agents/tools.py 단위 테스트

서브 에이전트를 가짜로 바꿔 끼우므로 Django, DB, OpenSearch 없이 돈다.
    python -m unittest agents.tests.test_tools
"""

import json
import unittest

from agents.tools import (
    CONFIRMATION_REQUIRED_TOOLS,
    TOOL_DEFINITIONS,
    ToolContext,
    ToolExecutor,
)


def product(n, sizes=("M", "L")):
    return {
        "product_id": 100 + n,
        "brand_name": f"brand{n}",
        "product_name": f"name{n}",
        "selling_price": 10000 * n,
        "product_image_url": f"https://img/{n}.jpg",
        "product_url": f"https://shop/{n}",
        "sizes": [{"size": s, "size_code_id": i, "selected_product_id": None}
                  for i, s in enumerate(sizes)],
    }


def search_response(products):
    return {
        "text": "찾은 상품이에요:",
        "type": "search_results",
        "data": {
            "products": [
                {"index": i, "product_id": p["product_id"], "brand_name": p["brand_name"],
                 "product_name": p["product_name"], "selling_price": p["selling_price"],
                 "image_url": p["product_image_url"], "product_url": p["product_url"],
                 "sizes": p["sizes"]}
                for i, p in enumerate(products, 1)
            ],
            "total_count": len(products),
        },
        "suggestions": [],
    }


class FakeAgent:
    """호출을 기록하고, 호출 시점의 세션 값을 복사해 둔다."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __getattr__(self, method):
        def call(*args, **kwargs):
            snapshot = [json.loads(json.dumps(a)) if isinstance(a, dict) else a for a in args]
            self.calls.append((method, snapshot, kwargs))
            response = self.responses.get(method, {"text": "ok", "type": method, "data": {}})
            if isinstance(response, Exception):
                raise response
            return response
        return call


class ToolExecutorTest(unittest.TestCase):

    def make(self, session=None, image=None, **responses):
        self.agents = {
            "search": FakeAgent(responses),
            "fitting": FakeAgent(responses),
            "commerce": FakeAgent(responses),
        }
        self.ctx = ToolContext(user_id=7, session=session if session is not None else {}, image=image)
        return ToolExecutor(self.ctx, agent_factory=lambda user_id: self.agents)

    def last_call(self, agent):
        return self.agents[agent].calls[-1]

    # ---- 스키마 ----

    def test_every_schema_is_strict_and_closed(self):
        for tool in TOOL_DEFINITIONS:
            schema = tool["input_schema"]
            self.assertTrue(tool["strict"], tool["name"])
            self.assertIs(schema["additionalProperties"], False, tool["name"])
            self.assertTrue(set(schema["required"]) <= set(schema["properties"]), tool["name"])
            for spec in schema["properties"].values():
                # strict 스키마는 숫자·문자열 범위 제약을 지원하지 않는다
                self.assertFalse({"minimum", "maximum", "minLength", "maxLength"} & set(spec))
                self.assertIn("description", spec)

    def test_every_tool_has_a_runner(self):
        for tool in TOOL_DEFINITIONS:
            self.assertTrue(hasattr(ToolExecutor, f"_run_{tool['name']}"), tool["name"])

    # ---- 검색 ----

    def test_search_fills_search_params_and_resets_paging(self):
        ex = self.make(session={"search_offset": 10, "last_search_query": "old"},
                       text_search=search_response([product(1), product(2)]))
        result = ex.execute("search_products",
                            {"query": "검정 후드티", "color": "black", "category": "top"})

        method, args, _ = self.last_call("search")
        self.assertEqual(method, "text_search")
        self.assertEqual(args[0], "검정 후드티")
        self.assertEqual(args[1]["intent_result"]["search_params"],
                         {"color": "black", "target_categories": ["top"]})
        self.assertEqual(args[1]["search_offset"], 0)
        self.assertIsNone(args[1]["last_search_query"])

        self.assertFalse(result.is_error)
        self.assertEqual(result.summary["products"][1],
                         {"index": 2, "brand": "brand2", "name": "name2",
                          "price": 20000, "sizes": ["M", "L"]})

    def test_summary_drops_urls_but_ui_block_keeps_them(self):
        ex = self.make(text_search=search_response([product(1)]))
        result = ex.execute("search_products", {"query": "셔츠"})
        self.assertNotIn("https://", result.content)
        self.assertEqual(result.ui_block["data"]["products"][0]["image_url"], "https://img/1.jpg")

    def test_show_more_advances_offset_with_previous_params(self):
        ex = self.make(session={"last_search_type": "text", "last_search_query": "후드티",
                                "last_search_params": {"color": "black"}, "search_offset": 5})
        ex.execute("show_more_results", {})
        method, args, kwargs = self.last_call("search")
        self.assertEqual(method, "text_search")
        self.assertEqual(kwargs, {"is_retry": True, "offset": 10})
        self.assertEqual(args[1]["intent_result"]["search_params"], {"color": "black"})

    def test_show_more_after_image_search_uses_analysis(self):
        ex = self.make(session={"last_search_type": "image", "current_analysis_id": 33})
        ex.execute("show_more_results", {})
        method, args, _ = self.last_call("search")
        self.assertEqual((method, args[0]), ("retry_image_search", 33))

    def test_refine_without_previous_search_is_an_error(self):
        result = self.make().execute("refine_results", {"instruction": "검은색으로"})
        self.assertTrue(result.is_error)
        self.assertEqual(self.agents["search"].calls, [])

    def test_analyze_image_requires_attached_image(self):
        result = self.make().execute("analyze_image", {})
        self.assertTrue(result.is_error)

        ex = self.make(image=b"jpeg-bytes")
        ex.execute("analyze_image", {"focus": "신발만", "category": "shoes"})
        method, args, _ = self.last_call("search")
        self.assertEqual((method, args[0], args[1]), ("image_search", b"jpeg-bytes", "신발만"))

    # ---- 상품 참조 ----

    def test_product_index_selects_product_for_fitting(self):
        products = [product(1), product(2), product(3)]
        # 이전 턴에 1번을 골랐어도 이번 호출의 번호가 우선한다
        ex = self.make(session={"search_results": products, "selected_product": products[0]})
        ex.execute("start_fitting", {"product_index": 3})
        method, args, _ = self.last_call("fitting")
        self.assertEqual(method, "single_fitting")
        self.assertEqual(args[0]["selected_product"]["product_id"], 103)
        self.assertEqual(args[0]["intent_result"]["references"], {"indices": [3]})

    def test_product_index_out_of_range(self):
        ex = self.make(session={"search_results": [product(1)]})
        result = ex.execute("start_fitting", {"product_index": 2})
        self.assertTrue(result.is_error)
        self.assertIn("1~1", result.summary["message"])
        self.assertEqual(self.agents["fitting"].calls, [])

    def test_product_index_without_search_results(self):
        result = self.make().execute("add_to_cart", {"product_index": 1})
        self.assertTrue(result.is_error)
        self.assertIn("search_products", result.summary["message"])

    # ---- 커머스 ----

    def test_add_to_cart_passes_size_and_quantity(self):
        ex = self.make(session={"search_results": [product(1)]})
        ex.execute("add_to_cart", {"product_index": 1, "size": "m", "quantity": 2})
        method, args, _ = self.last_call("commerce")
        self.assertEqual(method, "add_to_cart")
        self.assertEqual(args[1]["intent_result"]["commerce_params"], {"quantity": 2, "size": "M"})

    def test_add_to_cart_rejects_unavailable_size(self):
        ex = self.make(session={"search_results": [product(1, sizes=("M", "L"))]})
        result = ex.execute("add_to_cart", {"product_index": 1, "size": "XXL"})
        self.assertTrue(result.is_error)
        self.assertIn("M, L", result.summary["message"])
        self.assertEqual(self.agents["commerce"].calls, [])

    def test_add_to_cart_without_size_returns_choices_and_clears_pending(self):
        ask = {"text": "사이즈를 선택해주세요", "type": "ask_size",
               "data": {"sizes": ["M", "L"]}, "suggestions": []}
        session = {"search_results": [product(1)], "pending_action": {"type": "select_size_for_cart"}}
        ex = self.make(session=session, add_to_cart=ask)
        result = ex.execute("add_to_cart", {"product_index": 1})
        self.assertEqual(result.summary["status"], "ask_size")
        self.assertEqual(result.summary["data"]["sizes"], ["M", "L"])
        self.assertIsNone(session["pending_action"])

    def test_remove_from_cart_needs_exactly_one_target(self):
        self.assertTrue(self.make().execute("remove_from_cart", {}).is_error)
        self.assertTrue(self.make().execute(
            "remove_from_cart", {"cart_index": 1, "clear_all": True}).is_error)

        ex = self.make()
        ex.execute("remove_from_cart", {"cart_index": 2})
        _, args, _ = self.last_call("commerce")
        self.assertEqual(args[1]["intent_result"]["references"], {"indices": [2]})

        ex = self.make()
        ex.execute("remove_from_cart", {"clear_all": True})
        _, args, _ = self.last_call("commerce")
        self.assertIn("전부", args[0])

    def test_update_cart_quantity_passes_index_and_quantity(self):
        ex = self.make()
        self.assertTrue(ex.execute("update_cart_quantity", {"cart_index": 1, "quantity": 0}).is_error)
        ex.execute("update_cart_quantity", {"cart_index": 2, "quantity": 3})
        method, args, _ = self.last_call("commerce")
        self.assertEqual((method, args[0]), ("update_cart", "3개로"))
        self.assertEqual(args[1]["intent_result"]["references"], {"indices": [2]})

    def test_recommend_size_validates_body_range(self):
        ex = self.make(session={"search_results": [product(1)]})
        self.assertTrue(ex.execute(
            "recommend_size", {"product_index": 1, "height_cm": 17}).is_error)
        ex.execute("recommend_size", {"product_index": 1, "height_cm": 175, "weight_kg": 70})
        _, args, _ = self.last_call("commerce")
        self.assertEqual(args[1]["intent_result"]["commerce_params"]["body_info"],
                         {"height": 175, "weight": 70})

    # ---- 확인 가드 ----

    def test_irreversible_tools_do_not_run_without_confirmation(self):
        self.assertEqual(CONFIRMATION_REQUIRED_TOOLS, {"checkout", "cancel_order"})
        for name, tool_input in (("checkout", {}), ("cancel_order", {"order_id": 12})):
            ex = self.make()
            result = ex.execute(name, tool_input)
            self.assertTrue(result.needs_confirmation)
            self.assertFalse(result.is_error)
            self.assertEqual(self.agents["commerce"].calls, [])

    def test_irreversible_tools_run_when_confirmed(self):
        ex = self.make()
        result = ex.execute("cancel_order", {"order_id": 12}, confirmed=True)
        method, args, _ = self.last_call("commerce")
        self.assertEqual((method, args[0]), ("cancel_order", "#12"))
        self.assertFalse(result.needs_confirmation)

    def test_confirmation_cannot_be_passed_as_tool_input(self):
        result = self.make().execute("checkout", {"confirmed": True})
        self.assertTrue(result.is_error)
        self.assertEqual(self.agents["commerce"].calls, [])

    # ---- 입력 검증 / 오류 ----

    def test_invalid_inputs_are_returned_as_errors(self):
        cases = [
            ("no_such_tool", {}),
            ("search_products", {}),                                   # 필수 누락
            ("search_products", {"query": "x", "category": "pants"}),  # enum 밖
            ("search_products", {"query": "x", "extra": 1}),           # 모르는 키
            ("start_fitting", {"product_index": "2"}),                 # 타입
            ("start_fitting", {"product_index": True}),                # bool은 integer가 아님
        ]
        for name, tool_input in cases:
            result = self.make(session={"search_results": [product(1), product(2)]}) \
                .execute(name, tool_input)
            self.assertTrue(result.is_error, (name, tool_input))
            self.assertEqual(result.summary["status"], "invalid_input")

    def test_sub_agent_exception_becomes_error_result(self):
        ex = self.make(text_search=RuntimeError("opensearch down"))
        with self.assertLogs("agents.tools", level="ERROR"):
            result = ex.execute("search_products", {"query": "셔츠"})
        self.assertTrue(result.is_error)
        self.assertEqual(result.summary["status"], "tool_error")
        self.assertNotIn("opensearch down", result.content)

    def test_sub_agent_error_response_is_marked_as_error(self):
        err = {"text": "주문을 찾을 수 없어요.", "type": "error",
               "data": {"error_type": "order_not_found"}, "suggestions": []}
        result = self.make(order_status=err).execute("get_order_status", {"order_id": 9})
        self.assertTrue(result.is_error)
        self.assertEqual(result.summary["error_type"], "order_not_found")


if __name__ == "__main__":
    unittest.main()
