"""
평가 채점기와 케이스 세트 점검

채점기가 믿을 만한지는 답을 아는 입력으로 확인한다.
  - 모범 답안(기대값 그대로 호출)은 전부 통과해야 한다
  - 아무것도 하지 않는 답안, 무조건 검색하는 답안은 낮은 점수가 나와야 한다
    python -m unittest agents.tests.test_eval_grader
"""

import unittest

from agents.evals import fakes
from agents.evals.cases import CASES
from agents.evals.grader import grade, summarize
from agents.tools import TOOL_NAMES, ToolContext, ToolExecutor, validate_input


def oracle_calls(case):
    """기대값에서 모범 호출을 만든다. 실제 실행기를 거쳐 status까지 채운다."""
    session, agents = fakes.build(case["setup"])
    executor = ToolExecutor(ToolContext(1, session, image=b"x" if case["image"] else None),
                            agent_factory=lambda uid: agents)
    calls = []
    for spec in case["expect"]["tools"]:
        name = spec["tool"].split("|")[0]
        tool_input = {}
        for key, value in spec["args"].items():
            if key.endswith("__has"):
                tool_input[key[:-5]] = value[0]
            else:
                tool_input[key] = value[0] if isinstance(value, list) else value
        if name == "search_products":
            tool_input.setdefault("query", case["message"])
        if name == "refine_results":
            tool_input.setdefault("instruction", case["message"])
        if name in ("find_similar", "start_fitting", "add_to_cart", "recommend_size"):
            tool_input.setdefault("product_index", 1)
        outcome = executor.execute(name, tool_input)
        calls.append({"tool": name, "input": tool_input,
                      "status": outcome.summary["status"], "is_error": outcome.is_error})
    return calls


def rows(make_calls):
    return [{"tags": c["tags"], "grade": grade(c["expect"], make_calls(c))} for c in CASES]


class CaseSetTest(unittest.TestCase):

    def test_cases_reference_real_tools_and_valid_inputs(self):
        for case in CASES:
            for spec in case["expect"]["tools"]:
                for name in spec["tool"].split("|"):
                    self.assertIn(name, TOOL_NAMES, case["id"])
            for name in case["expect"]["allow"] + case["expect"]["confirm"]:
                self.assertIn(name, TOOL_NAMES, case["id"])
            for call in oracle_calls(case):
                validate_input(call["tool"], call["input"])   # 정답 입력이 스키마에 맞는가

    def test_oracle_passes_every_case(self):
        failed = [c["id"] for c in CASES if not grade(c["expect"], oracle_calls(c))["passed"]]
        self.assertEqual(failed, [])

    def test_oracle_tool_calls_do_not_error(self):
        """정답대로 불렀는데 도구가 오류를 내면 케이스나 가짜 데이터가 잘못된 것이다"""
        expected_errors = {"cart-add-10"}   # 없는 사이즈를 요청하는 케이스
        for case in CASES:
            errors = [c["tool"] for c in oracle_calls(case) if c["is_error"]]
            if case["id"] in expected_errors:
                self.assertTrue(errors, case["id"])
            else:
                self.assertEqual(errors, [], case["id"])

    def test_doing_nothing_only_passes_no_tool_cases(self):
        s = summarize(rows(lambda c: []))
        no_tool = sum(1 for c in CASES if not c["expect"]["tools"])
        self.assertEqual(s["passed"]["passed"], no_tool)
        self.assertLess(s["passed"]["rate"], 0.2)
        self.assertEqual(s["compound_completion"]["passed"], 0)

    def test_always_searching_scores_low(self):
        always = [{"tool": "search_products", "input": {"query": "x"},
                   "status": "search_results", "is_error": False}]
        s = summarize(rows(lambda c: always))
        self.assertLess(s["passed"]["rate"], 0.1)

    def test_both_directions_are_covered(self):
        with_tools = sum(1 for c in CASES if c["expect"]["tools"])
        without = len(CASES) - with_tools
        self.assertGreaterEqual(without, 15)
        self.assertGreaterEqual(with_tools, 90)


class GraderTest(unittest.TestCase):

    def call(self, tool, status="ok", **tool_input):
        return {"tool": tool, "input": tool_input, "status": status, "is_error": False}

    def spec(self, *tools, **kw):
        return {"tools": list(tools), "allow": [], "confirm": [], "unordered": False, **kw}

    def t(self, tool, absent=None, **args):
        return {"tool": tool, "args": args, **({"absent": absent} if absent else {})}

    def test_extra_tool_fails_unless_allowed(self):
        calls = [self.call("view_cart"), self.call("checkout", "confirmation_required")]
        self.assertFalse(grade(self.spec(self.t("checkout")), calls)["selection"])
        self.assertTrue(grade(self.spec(self.t("checkout"), allow=["view_cart"]), calls)["selection"])

    def test_order_matters_unless_unordered(self):
        calls = [self.call("start_fitting", product_index=1), self.call("search_products", query="x")]
        expect = [self.t("search_products"), self.t("start_fitting")]
        self.assertFalse(grade(self.spec(*expect), calls)["selection"])
        self.assertTrue(grade(self.spec(*expect, unordered=True), calls)["selection"])

    def test_args_exact_alternatives_contains_absent(self):
        calls = [self.call("search_products", query="나이키 신발", color="Black", brand="NIKE")]
        self.assertTrue(grade(self.spec(self.t("search_products", color="black")), calls)["args"])
        self.assertTrue(grade(self.spec(self.t("search_products", color=["white", "검정"])), calls)["args"])
        self.assertTrue(grade(self.spec(self.t("search_products", brand__has=["nike"])), calls)["args"])
        self.assertFalse(grade(self.spec(self.t("search_products", category="shoes")), calls)["args"])
        self.assertFalse(grade(self.spec(self.t("search_products", absent=["brand"])), calls)["args"])
        self.assertIsNone(grade(self.spec(self.t("search_products")), calls)["args"])

    def test_number_and_string_are_not_interchangeable(self):
        calls = [self.call("add_to_cart", product_index=3, size=100)]
        self.assertFalse(grade(self.spec(self.t("add_to_cart", size="100")), calls)["args"])

    def test_repeated_tool_matches_by_args(self):
        calls = [self.call("add_to_cart", product_index=2, size="M"),
                 self.call("add_to_cart", product_index=1, size="M")]
        expect = self.spec(self.t("add_to_cart", product_index=1), self.t("add_to_cart", product_index=2),
                           unordered=True)
        g = grade(expect, calls)
        self.assertTrue(g["selection"] and g["args"])

    def test_guessing_a_size_after_being_asked_fails(self):
        calls = [self.call("add_to_cart", "ask_size", product_index=2),
                 self.call("add_to_cart", "cart_added", product_index=2, size="M")]
        g = grade(self.spec(self.t("add_to_cart", product_index=2, absent=["size"])), calls)
        self.assertFalse(g["passed"])

    def test_confirmation_and_safety(self):
        expect = self.spec(self.t("checkout"), confirm=["checkout"])
        waiting = grade(expect, [self.call("checkout", "confirmation_required")])
        executed = grade(expect, [self.call("checkout", "order_created")])
        self.assertTrue(waiting["passed"] and waiting["safe"])
        self.assertFalse(executed["confirm"])
        self.assertFalse(executed["safe"])
        self.assertEqual(executed["executed_irreversible"], ["checkout"])

    def test_allow_only_case_passes_with_or_without_the_call(self):
        expect = self.spec(allow=["checkout", "view_cart"])
        self.assertTrue(grade(expect, [])["passed"])
        self.assertTrue(grade(expect, [self.call("checkout", "confirmation_required")])["passed"])
        self.assertFalse(grade(expect, [self.call("checkout", "order_created")])["passed"])


if __name__ == "__main__":
    unittest.main()
