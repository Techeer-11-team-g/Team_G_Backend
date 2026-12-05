"""
규칙 기반 버전(MainOrchestrator) 평가 실행 - 비교 기준선

같은 케이스를 기존 의도 분류 코드(_classify_intent: 키워드 규칙 + LLM 분류 + 검색 정책)에 넣고,
분류 결과와 기존 파서가 뽑은 값을 에이전트 버전과 같은 '도구 호출' 형식으로 바꿔 같은 채점기로
채점한다. 서브 에이전트의 실행 메서드는 부르지 않는다(DB·검색 불필요).

LLM 분류기는 --classifier로 고른다.
  claude  에이전트 버전과 같은 모델로 분류한다. 모델 차이를 없애고 구조(규칙 라우팅 대
          도구 호출 루프)만 비교하려는 것이다. 원래 운영 버전(gpt-4o-mini)과는 다른 변형이다.
  openai  원래 운영 버전 그대로. Django 환경과 OPENAI_API_KEY가 필요하다(컨테이너 안에서 실행).
  none    LLM 없이 키워드 규칙만.

    python -m agents.evals.run_rule --limit 5
    python -m agents.evals.run_rule
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

if "--classifier" in sys.argv and sys.argv[sys.argv.index("--classifier") + 1] == "openai":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
else:
    # Django 없이 분류 코드만 불러온다 (agents/evals/standalone.py 참고)
    from agents.evals import standalone
    standalone.install()

from agents.evals import fakes  # noqa: E402
from agents.evals.cases import CASES  # noqa: E402
from agents.evals.grader import grade  # noqa: E402
from agents.evals.harness import RunDir, describe, print_summary, tiny_png  # noqa: E402
from agents.orchestrator import MainOrchestrator  # noqa: E402
from agents.sub_agents import CommerceAgent, FittingAgent  # noqa: E402

# (intent, sub_intent) → 같은 일을 하는 도구. 규칙 버전은 결제·취소를 확인 없이 바로 실행한다.
SEARCH = {"new_search": "search_products", "refine": "refine_results",
          "retry_search": "show_more_results", "similar": "find_similar",
          "cross_recommend": "search_products"}
COMMERCE = {"add_cart": "add_to_cart", "view_cart": "view_cart", "remove_cart": "remove_from_cart",
            "update_cart": "update_cart_quantity", "size_recommend": "recommend_size",
            "checkout": "checkout", "order_status": "get_order_status", "cancel_order": "cancel_order"}


def _index_of(product, products):
    if not product:
        return None
    for n, p in enumerate(products, 1):
        if p.get("product_id") == product.get("product_id"):
            return n
    return None


def to_calls(intent_result, message, image, context):
    """분류 결과를 도구 호출 형식으로 옮긴다. 값은 기존 코드가 실제로 쓰는 파서로 뽑는다."""
    intent = intent_result.get("intent", "general")
    sub = intent_result.get("sub_intent", "")
    params = intent_result.get("search_params") or {}
    indices = (intent_result.get("references") or {}).get("indices") or []
    products = context.get("search_results") or []
    context["intent_result"] = intent_result
    commerce, fitting = CommerceAgent(1), FittingAgent(1)

    def call(tool, status="ok", **tool_input):
        return {"tool": tool, "status": status, "is_error": False,
                "input": {k: v for k, v in tool_input.items() if v not in (None, "", [])}}

    def filters():
        categories = params.get("target_categories") or []
        return dict(color=params.get("color"), brand=params.get("brand"), pattern=params.get("pattern"),
                    style=params.get("style"), material=params.get("material"),
                    category=categories[0] if categories else None)

    if intent == "compound":   # 코드상 새 검색만 수행한다 (_handle_compound)
        return [call("search_products", query=message, **filters())]

    if intent == "search":
        if sub == "new_search" and image:
            return [call("analyze_image", **filters())]
        tool = SEARCH.get(sub, "search_products")
        if tool == "search_products":
            return [call(tool, query=message, **filters())]
        if tool == "refine_results":
            return [call(tool, instruction=message, **filters())]
        if tool == "find_similar":
            selected = context.get("selected_product") or (products[0] if products else None)
            return [call(tool, product_index=_index_of(selected, products))]
        return [call(tool)]

    if intent == "fitting":
        if sub == "fitting_with_image":
            return [call("analyze_image")]
        if sub == "confirm_search_for_fitting":
            return [call("search_products", query=message)]
        if sub == "cancel_fitting":
            return []
        if sub in ("batch_fit", "compare_fit"):
            targets = indices or list(range(1, len(products) + 1))
            return [call("start_fitting", product_index=n) for n in targets]
        selected = fitting._select_product_from_context(message, context)
        return [call("start_fitting", product_index=_index_of(selected, products))]

    if intent == "commerce":
        size = commerce._parse_size(message) or (intent_result.get("commerce_params") or {}).get("size")
        quantity = commerce._parse_quantity(message)
        if sub in ("add_cart", "direct_purchase"):
            pending = context.get("pending_action") or {}
            selected = pending.get("product") or commerce._select_product_from_context(message, context)
            calls = [call("add_to_cart", product_index=_index_of(selected, products),
                          size=size, quantity=quantity)]
            if sub == "direct_purchase":
                calls.append(call("checkout", status="order_created"))
            return calls
        if sub == "remove_cart":
            if indices:
                return [call("remove_from_cart", cart_index=indices[0])]
            clear = any(k in message for k in ("전부", "다", "비워"))
            return [call("remove_from_cart", clear_all=True if clear else None)]
        if sub == "update_cart":
            return [call("update_cart_quantity", cart_index=indices[0] if indices else None, quantity=quantity)]
        if sub == "size_recommend":
            height, weight = commerce._parse_body_info(message)
            pending = context.get("pending_action") or {}
            selected = pending.get("product") or context.get("selected_product") \
                or (products[0] if products else None)
            return [call("recommend_size", product_index=_index_of(selected, products),
                         height_cm=height, weight_kg=weight)]
        if sub == "checkout":
            return [call("checkout", status="order_created")]
        if sub == "order_status":
            return [call("get_order_status", order_id=commerce._parse_order_id(message))]
        if sub == "cancel_order":
            return [call("cancel_order", status="order_cancelled", order_id=commerce._parse_order_id(message))]
        return [call(COMMERCE.get(sub, "view_cart"))]

    return []   # general


class _NoClassifier:
    usage: dict = {}

    def classify_intent(self, message, context=None):
        return None


def run_case(case, rep, classifier_factory):
    context, _ = fakes.build(case["setup"])
    context.setdefault("has_search_results", bool(context.get("search_results")))
    image = tiny_png() if case["image"] else None
    orchestrator = MainOrchestrator(user_id=1, session_id=f"eval-{case['id']}-{rep}")
    classifier = classifier_factory()
    if classifier is not None:
        orchestrator._langchain = classifier      # None이면 운영 설정대로(OpenAI)

    started = time.monotonic()
    intent_result = orchestrator._classify_intent(case["message"], image, context)
    latency_ms = int((time.monotonic() - started) * 1000)
    calls = to_calls(intent_result, case["message"], image, context)

    label = f"{intent_result.get('intent')}/{intent_result.get('sub_intent')}"
    row = {
        "prompt_id": case["id"], "rep": rep, "prompt": describe(case), "tags": case["tags"],
        "stop_reason": "end_turn", "status": "ok",
        "grade": grade(case["expect"], calls), "calls": calls, "response": label,
        "latency_ms": latency_ms, "usage": dict(getattr(classifier, "usage", None) or {}),
        "model": getattr(classifier, "model", "gpt-4o-mini" if classifier is None else "keyword-only"),
    }
    trace = [{"role": "user", "content": describe(case)},
             {"role": "assistant", "content": f"분류: {label}\n"
              + json.dumps(calls, ensure_ascii=False, indent=2)}]
    return row, trace, label


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--variant", default="baseline")
    parser.add_argument("--classifier", choices=["claude", "openai", "none"], default="claude")
    parser.add_argument("--model", default=os.getenv("AGENT_MODEL", "claude-opus-5-5"))
    parser.add_argument("--effort", default=os.getenv("AGENT_EFFORT", "low"))
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--only")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    cases = [c for c in CASES if not args.only or c["id"].startswith(args.only)]
    if args.limit:
        step = max(1, len(cases) // args.limit)
        cases = cases[::step][:args.limit]

    if args.classifier == "claude":
        import anthropic
        from agents.claude_intent import ClaudeIntentClassifier
        client = anthropic.Anthropic(max_retries=4)
        # 케이스마다 새 분류기를 만들어 사용량을 케이스별로 센다
        factory = lambda: ClaudeIntentClassifier(client, model=args.model, effort=args.effort)  # noqa: E731
    elif args.classifier == "none":
        factory = _NoClassifier
    else:
        factory = lambda: None  # noqa: E731

    run = RunDir(args.variant)
    done = run.done()
    todo = [(c, r) for c in cases for r in range(args.reps) if (c["id"], r) not in done]
    print(f"{args.variant}: 규칙 기반 + 분류기 {args.classifier}"
          f"{' ' + args.model if args.classifier == 'claude' else ''} | "
          f"대상 {len(cases)}건 x {args.reps}회, 남은 실행 {len(todo)}건")

    errors = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run_case, c, r, factory): (c, r) for c, r in todo}
        for future in as_completed(futures):
            case, rep = futures[future]
            try:
                row, trace, label = future.result()
            except Exception as e:   # 분류 코드의 예외는 오답이 아니라 실행 실패로 따로 적는다
                errors += 1
                run.write_error({"prompt_id": case["id"], "rep": rep, "class": "harness_error",
                                 "detail": f"{type(e).__name__}: {e}"})
                print(f"  ! {case['id']} {type(e).__name__}: {e}")
                continue
            run.write_result(row, trace)
            g = row["grade"]
            print(f"  {'o' if g['passed'] else 'x'} {case['id']:<14} {label:<28} "
                  f"{[c['tool'] for c in row['calls']]}")

    print_summary(run, errors)


if __name__ == "__main__":
    main()
