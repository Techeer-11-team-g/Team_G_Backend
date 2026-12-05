"""
agents/agent_loop.py 단위 테스트

모델 응답을 미리 짜 둔 가짜 클라이언트와 가짜 서브 에이전트로 돌린다.
Django, DB, 네트워크 없이 anthropic 패키지만 있으면 된다.
    python -m unittest agents.tests.test_agent_loop
"""

import json
import unittest
from types import SimpleNamespace as NS

import anthropic

from agents.agent_loop import AgentConfig, AgentLoop, AgentUnavailable, CircuitBreaker, session_state
from agents.tests.test_tools import FakeAgent, product, search_response
from agents.tools import ToolExecutor


def text(t):
    return NS(type="text", text=t)


def tool_use(name, tool_input, id_="tu_1"):
    return NS(type="tool_use", name=name, input=tool_input, id=id_)


def reply(*blocks, stop_reason=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return NS(content=list(blocks), stop_reason=stop_reason,
              usage=NS(input_tokens=100, output_tokens=10,
                       cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeClient:
    """짜 둔 응답을 순서대로 돌려주고, 받은 요청을 기록한다."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.beta = NS(messages=NS(create=self._create_beta))
        self.messages = NS(create=self._create)

    def _create_beta(self, **params):
        return self._create(_beta=True, **params)

    def _create(self, **params):
        # messages 리스트는 루프가 계속 고치므로 요청 시점 길이를 따로 적어 둔다
        self.requests.append(dict(params, _n_messages=len(params["messages"])))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class AgentLoopTest(unittest.TestCase):

    def make(self, script, session=None, config=None, clock=None, **responses):
        self.client = FakeClient(script)
        self.session = session if session is not None else {}
        self.agents = {name: FakeAgent(responses) for name in ("search", "fitting", "commerce")}
        kwargs = {"clock": clock} if clock else {}
        return AgentLoop(
            self.client,
            config or AgentConfig(),
            executor_factory=lambda ctx: ToolExecutor(ctx, agent_factory=lambda uid: self.agents),
            **kwargs,
        )

    def calls(self, agent):
        return [c[0] for c in self.agents[agent].calls]

    # ---- 기본 흐름 ----

    def test_plain_answer_makes_one_call_and_no_tools(self):
        loop = self.make([reply(text("안녕하세요!"))])
        result = loop.run_turn(7, self.session, "안녕")
        self.assertEqual((result.text, result.stop, result.steps), ("안녕하세요!", "end_turn", []))
        self.assertEqual(result.usage["model_calls"], 1)

    def test_request_shape(self):
        loop = self.make([reply(text("네"))])
        loop.run_turn(7, self.session, "안녕")
        req = self.client.requests[0]
        self.assertTrue(req["_beta"])
        self.assertEqual(req["fallbacks"], "default")
        self.assertEqual(req["model"], "claude-opus-5-5")
        self.assertEqual(req["output_config"], {"effort": "low"})
        self.assertEqual(req["system"][0]["cache_control"], {"type": "ephemeral"})
        # 이 모델은 thinking 비활성화와 도구 강제 호출을 거부한다
        self.assertNotIn("thinking", req)
        self.assertNotIn("tool_choice", req)
        self.assertLessEqual(req["timeout"], 30.0)

    def test_fallbacks_can_be_turned_off(self):
        loop = self.make([reply(text("네"))], config=AgentConfig(use_fallbacks=False))
        loop.run_turn(7, self.session, "안녕")
        req = self.client.requests[0]
        self.assertNotIn("_beta", req)
        self.assertNotIn("fallbacks", req)

    def test_search_then_fitting_in_one_turn(self):
        """복합 요청: 규칙 기반 버전에서 TODO였던 '찾아서 입혀줘'"""
        products = [product(1), product(2)]

        def text_search(message, context, **kw):
            context["search_results"] = products
            return search_response(products)

        loop = self.make([
            reply(tool_use("search_products", {"query": "검정 후드티", "color": "black"}, "tu_a")),
            reply(tool_use("start_fitting", {"product_index": 1}, "tu_b")),
            reply(text("1번 상품으로 피팅을 시작했어요.")),
        ], single_fitting={"text": "피팅 중", "type": "fitting_pending",
                           "data": {"fitting_id": 55, "status_url": "/x"}})
        self.agents["search"].text_search = text_search

        result = loop.run_turn(7, self.session, "검정 후드티 찾아서 입혀줘")

        self.assertEqual([s["tool"] for s in result.steps], ["search_products", "start_fitting"])
        self.assertEqual(self.calls("fitting"), ["single_fitting"])
        self.assertEqual([b["type"] for b in result.blocks], ["search_results", "fitting_pending"])
        self.assertEqual(result.text, "1번 상품으로 피팅을 시작했어요.")
        self.assertEqual(result.usage["model_calls"], 3)

        # 두 번째 요청에는 assistant(tool_use)와 user(tool_result)가 짝지어 붙어 있어야 한다
        req = self.client.requests[1]
        self.assertEqual(req["_n_messages"], 3)
        self.assertEqual(req["messages"][1]["role"], "assistant")
        tool_result = req["messages"][2]["content"][0]
        self.assertEqual((tool_result["type"], tool_result["tool_use_id"]), ("tool_result", "tu_a"))
        self.assertEqual(json.loads(tool_result["content"])["products"][0]["name"], "name1")

    def test_parallel_tool_results_go_in_one_user_message(self):
        loop = self.make([
            reply(tool_use("view_cart", {}, "tu_a"), tool_use("get_order_status", {}, "tu_b")),
            reply(text("확인했어요.")),
        ])
        loop.run_turn(7, self.session, "장바구니랑 주문 보여줘")
        results = self.client.requests[1]["messages"][2]["content"]
        self.assertEqual([r["tool_use_id"] for r in results], ["tu_a", "tu_b"])

    def test_tool_error_is_returned_to_model_with_is_error(self):
        loop = self.make([
            reply(tool_use("start_fitting", {"product_index": 3})),
            reply(text("먼저 상품을 찾아볼까요?")),
        ])
        result = loop.run_turn(7, self.session, "3번 입혀줘")
        tool_result = self.client.requests[1]["messages"][2]["content"][0]
        self.assertTrue(tool_result["is_error"])
        self.assertTrue(result.steps[0]["is_error"])
        self.assertEqual(result.blocks, [])

    def test_only_last_block_of_each_type_is_kept(self):
        loop = self.make([
            reply(tool_use("search_products", {"query": "a"}, "tu_a")),
            reply(tool_use("search_products", {"query": "b"}, "tu_b")),
            reply(text("찾았어요.")),
        ], text_search=search_response([product(1)]))
        result = loop.run_turn(7, self.session, "찾아줘")
        self.assertEqual(len(result.blocks), 1)

    # ---- 상한 ----

    def test_step_limit_stops_the_loop(self):
        script = [reply(tool_use("view_cart", {}, f"tu_{n}")) for n in range(10)]
        loop = self.make(script, config=AgentConfig(max_steps=3))
        result = loop.run_turn(7, self.session, "장바구니")
        self.assertEqual(result.stop, "step_limit")
        self.assertEqual(len(self.client.requests), 3)
        self.assertTrue(result.text)
        self.assertEqual([b["type"] for b in result.blocks], ["view_cart"])

    def test_time_budget_stops_the_loop(self):
        now = [0.0]

        def clock():
            now[0] += 25.0   # 호출할 때마다 25초가 지난 것으로 본다
            return now[0]

        script = [reply(tool_use("view_cart", {}, f"tu_{n}")) for n in range(10)]
        loop = self.make(script, clock=clock)
        result = loop.run_turn(7, self.session, "장바구니")
        self.assertEqual(result.stop, "time_limit")
        self.assertLess(len(self.client.requests), 3)

    def test_max_tokens_does_not_run_truncated_tool_call(self):
        loop = self.make([reply(tool_use("checkout", {}), stop_reason="max_tokens")])
        result = loop.run_turn(7, self.session, "결제")
        self.assertEqual(result.stop, "max_tokens")
        self.assertEqual(result.steps, [])
        self.assertNotIn("pending_confirmation", self.session)

    def test_refusal_returns_safe_message(self):
        loop = self.make([reply(stop_reason="refusal")])
        result = loop.run_turn(7, self.session, "...")
        self.assertEqual(result.stop, "refusal")
        self.assertTrue(result.text)

    def test_api_error_raises_agent_unavailable(self):
        error = anthropic.APIConnectionError(request=None)
        loop = self.make([error])
        with self.assertLogs("agents.agent_loop", level="ERROR"):
            with self.assertRaises(AgentUnavailable):
                loop.run_turn(7, self.session, "안녕")
        # 실패한 턴은 대화 기록에 남기지 않는다
        self.assertNotIn("v2_history", self.session)

    def test_api_error_after_a_tool_ran_returns_partial_result(self):
        """도구 실행 뒤 모델이 실패하면 규칙 기반 버전으로 넘기지 않는다(중복 실행 방지)"""
        session = {"search_results": [product(1)]}
        added = {"text": "담았어요", "type": "cart_added", "data": {"size": "M"}}
        loop = self.make([
            reply(tool_use("add_to_cart", {"product_index": 1, "size": "M"})),
            anthropic.APIConnectionError(request=None),
        ], session=session, add_to_cart=added)
        with self.assertLogs("agents.agent_loop", level="ERROR"):
            result = loop.run_turn(7, session, "1번 M으로 담아줘")
        self.assertEqual(result.stop, "model_error")
        self.assertEqual(self.calls("commerce"), ["add_to_cart"])
        self.assertEqual([b["type"] for b in result.blocks], ["cart_added"])
        self.assertTrue(result.text)
        self.assertEqual(len(session["v2_history"]), 2)

    def test_confirmed_checkout_survives_model_outage(self):
        order = {"text": "주문 완료", "type": "order_created", "data": {"order_id": 9}}
        session = {"pending_confirmation": {"tool": "checkout", "input": {}}}
        loop = self.make([anthropic.APIConnectionError(request=None)], session=session, checkout=order)
        with self.assertLogs("agents.agent_loop", level="ERROR"):
            result = loop.run_turn(7, session, "", confirm=True)
        self.assertEqual(self.calls("commerce"), ["checkout"])
        self.assertEqual(result.stop, "model_error")
        self.assertEqual(result.blocks[0]["type"], "order_created")

    # ---- 사용자 확인 ----

    def test_checkout_waits_for_confirmation(self):
        cart = {"text": "장바구니", "type": "cart_list",
                "data": {"items": [{"quantity": 1}], "total_price": 30000}}
        loop = self.make([
            reply(tool_use("checkout", {})),
            reply(text("주문 내용을 확인하고 버튼을 눌러 주세요.")),
        ], view_cart=cart)
        result = loop.run_turn(7, self.session, "결제할게")

        self.assertEqual(self.calls("commerce"), ["view_cart"])          # checkout은 실행 안 됨
        self.assertEqual(result.confirmation, {"tool": "checkout", "input": {}})
        self.assertEqual(self.session["pending_confirmation"], {"tool": "checkout", "input": {}})
        self.assertEqual(result.blocks[0]["data"]["total_price"], 30000)  # 금액은 조회 결과에서
        sent = json.loads(self.client.requests[1]["messages"][2]["content"][0]["content"])
        self.assertEqual(sent["status"], "confirmation_required")

    def test_confirm_true_runs_the_pending_tool_in_code(self):
        order = {"text": "주문 완료", "type": "order_created",
                 "data": {"order_id": 9, "total_price": 30000}}
        session = {"pending_confirmation": {"tool": "checkout", "input": {}}}
        loop = self.make([reply(text("주문이 완료됐어요."))], session=session, checkout=order)
        result = loop.run_turn(7, session, "", confirm=True)

        self.assertEqual(self.calls("commerce"), ["checkout"])
        self.assertNotIn("pending_confirmation", session)
        self.assertEqual(result.blocks[0]["type"], "order_created")
        self.assertEqual(result.steps[0]["status"], "order_created")
        # 모델에는 실행 결과가 시스템 이벤트로 전달된다
        user_text = self.client.requests[0]["messages"][-1]["content"][-1]["text"]
        self.assertIn("system_event", user_text)
        self.assertIn("order_created", user_text)

    def test_confirm_false_runs_nothing(self):
        session = {"pending_confirmation": {"tool": "cancel_order", "input": {"order_id": 3}}}
        loop = self.make([reply(text("취소하지 않았어요."))], session=session)
        result = loop.run_turn(7, session, "", confirm=False)
        self.assertEqual(self.calls("commerce"), [])
        self.assertEqual(result.steps[0]["status"], "declined")
        self.assertNotIn("pending_confirmation", session)

    def test_other_message_drops_pending_confirmation(self):
        session = {"pending_confirmation": {"tool": "checkout", "input": {}}}
        loop = self.make([reply(text("네, 다른 상품을 찾아볼게요."))], session=session)
        loop.run_turn(7, session, "아니 잠깐, 다른 거 볼래")
        self.assertEqual(self.calls("commerce"), [])
        self.assertNotIn("pending_confirmation", session)

    def test_confirm_without_pending_runs_nothing(self):
        loop = self.make([reply(text("확인할 작업이 없어요."))])
        loop.run_turn(7, self.session, "", confirm=True)
        self.assertEqual(self.calls("commerce"), [])

    def test_tampered_pending_tool_is_not_executed(self):
        session = {"pending_confirmation": {"tool": "view_cart", "input": {}}}
        loop = self.make([reply(text("네"))], session=session)
        loop.run_turn(7, session, "", confirm=True)
        self.assertEqual(self.calls("commerce"), [])

    # ---- 비동기 작업 이어가기 ----

    PENDING = {"text": "분석 중", "type": "analysis_pending",
               "data": {"analysis_id": 33, "status_url": "/x"}}

    def test_async_tool_records_the_original_request(self):
        loop = self.make([
            reply(tool_use("analyze_image", {})),
            reply(text("사진을 분석하고 있어요. 끝나면 이어서 입혀 드릴게요.")),
        ], image_search=self.PENDING)
        loop.run_turn(7, self.session, "이 사진 옷 찾아서 입혀줘", image=b"\xff\xd8\xff0000")
        self.assertEqual(self.session["v2_async_jobs"],
                         {"analysis:33": {"request": "이 사진 옷 찾아서 입혀줘"}})

    def test_resume_continues_the_remaining_step(self):
        """분석이 끝나면 원래 요청의 남은 단계(피팅)를 모델이 이어서 호출한다"""
        products = [product(1), product(2)]
        session = {"v2_async_jobs": {"analysis:33": {"request": "이 사진 옷 찾아서 입혀줘"}},
                   "search_results": products, "last_search_type": "image"}
        loop = self.make([
            reply(tool_use("start_fitting", {"product_index": 1})),
            reply(text("1번 상품으로 피팅을 시작했어요.")),
        ], session=session,
            single_fitting={"text": "피팅 중", "type": "fitting_pending", "data": {"fitting_id": 55}})

        result = loop.resume(7, session, "analysis", 33, search_response(products))

        self.assertEqual(self.calls("fitting"), ["single_fitting"])
        self.assertEqual([b["type"] for b in result.blocks], ["search_results", "fitting_pending"])
        event = self.client.requests[0]["messages"][0]["content"][-1]["text"]
        self.assertIn("이 사진 옷 찾아서 입혀줘", event)
        self.assertIn("name1", event)
        # 분석 작업은 지워지고, 새로 시작한 피팅이 같은 요청으로 다시 기록된다
        self.assertEqual(session["v2_async_jobs"],
                         {"fitting:55": {"request": "이 사진 옷 찾아서 입혀줘"}})

    def test_resume_runs_once_per_job(self):
        session = {"v2_async_jobs": {"fitting:55": {"request": "1번 입혀줘"}}}
        done = {"text": "피팅 완료", "type": "fitting_result",
                "data": {"fitting_image_url": "https://img/f.jpg"}}
        loop = self.make([reply(text("피팅이 끝났어요."))], session=session)
        self.assertIsNotNone(loop.resume(7, session, "fitting", 55, done))
        self.assertIsNone(loop.resume(7, session, "fitting", 55, done))
        self.assertEqual(len(self.client.requests), 1)

    def test_resume_without_recorded_job_does_not_call_model(self):
        loop = self.make([])
        self.assertIsNone(loop.resume(7, self.session, "analysis", 1, search_response([])))
        self.assertEqual(self.client.requests, [])

    def test_resume_reports_failure_without_result_block(self):
        session = {"v2_async_jobs": {"fitting:55": {"request": "1번 입혀줘"}}}
        failed = {"text": "피팅 처리에 실패했어요.", "type": "error",
                  "data": {"error_type": "fitting_failed"}}
        loop = self.make([reply(text("피팅에 실패했어요. 다시 시도해 볼까요?"))], session=session)
        result = loop.resume(7, session, "fitting", 55, failed)
        self.assertEqual(result.blocks, [])
        self.assertIn("실패", self.client.requests[0]["messages"][-1]["content"][-1]["text"])

    def test_abandoned_async_jobs_are_capped(self):
        loop = self.make([
            step for n in range(8) for step in (
                reply(tool_use("get_fitting_status", {"fitting_id": n})),
                reply(text("처리 중이에요.")),
            )
        ])
        for n in range(8):
            self.agents["fitting"].responses["get_fitting_status"] = {
                "text": "피팅 중", "type": "fitting_pending", "data": {"fitting_id": n}}
            loop.run_turn(7, self.session, f"{n}번째")
        self.assertEqual(len(self.session["v2_async_jobs"]), 5)

    # ---- 세션 메모리 ----

    def test_history_is_replayed_and_capped(self):
        loop = self.make([reply(text("첫 답")), reply(text("둘째 답"))])
        loop.run_turn(7, self.session, "첫 질문")
        loop.run_turn(7, self.session, "둘째 질문")
        messages = self.client.requests[1]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user"])
        self.assertEqual(messages[0]["content"], "첫 질문")
        self.assertEqual(messages[1]["content"], "첫 답")

        self.session["v2_history"] = [{"role": "user", "text": "x"}] * 40
        loop = self.make([reply(text("ok"))], session=self.session)
        loop.run_turn(7, self.session, "y")
        self.assertEqual(len(self.session["v2_history"]), 20)

    def test_session_state_lists_products_by_index(self):
        state = session_state({"search_results": [product(1), product(2)],
                               "last_search_type": "text", "fitting_pending": True,
                               "current_fitting_id": 55})
        self.assertEqual(state["search_results"][1],
                         {"index": 2, "brand": "brand2", "name": "name2", "price": 20000})
        self.assertEqual(state["fitting_pending_id"], 55)
        self.assertNotIn("https://", json.dumps(state))

    def test_image_is_sent_to_model_when_recognised(self):
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
        loop = self.make([reply(text("사진을 확인했어요.")), reply(text("네"))])
        loop.run_turn(7, self.session, "이 옷 찾아줘", image=jpeg)
        content = self.client.requests[0]["messages"][-1]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertEqual(content[0]["source"]["media_type"], "image/jpeg")
        self.assertIn('"image_attached": true', content[1]["text"])

        loop.run_turn(7, self.session, "이건?", image=b"not-an-image")
        content = self.client.requests[1]["messages"][-1]["content"]
        self.assertEqual([c["type"] for c in content], ["text"])


class CircuitBreakerTest(unittest.TestCase):

    def setUp(self):
        self.now = 0.0
        self.breaker = CircuitBreaker(threshold=3, cooldown_s=30, clock=lambda: self.now)

    def test_opens_after_consecutive_failures(self):
        for _ in range(2):
            self.breaker.record_failure()
        self.assertTrue(self.breaker.allow())
        self.breaker.record_failure()
        self.assertFalse(self.breaker.allow())

    def test_success_resets_the_count(self):
        self.breaker.record_failure()
        self.breaker.record_failure()
        self.breaker.record_success()
        self.breaker.record_failure()
        self.assertTrue(self.breaker.allow())

    def test_lets_one_probe_through_after_cooldown(self):
        for _ in range(3):
            self.breaker.record_failure()
        self.now = 29
        self.assertFalse(self.breaker.allow())
        self.now = 30
        self.assertTrue(self.breaker.allow())    # 확인용 요청 하나
        self.assertFalse(self.breaker.allow())   # 그 요청의 결과가 나올 때까지는 계속 차단

    def test_probe_success_closes_and_probe_failure_keeps_open(self):
        for _ in range(3):
            self.breaker.record_failure()
        self.now = 30
        self.breaker.allow()
        self.breaker.record_failure()
        self.assertFalse(self.breaker.allow())
        self.now = 60
        self.breaker.allow()
        self.breaker.record_success()
        self.assertTrue(self.breaker.allow())
        self.assertFalse(self.breaker.is_open)


if __name__ == "__main__":
    unittest.main()
