"""
에이전트 버전 평가 실행 - 실제 모델 + 가짜 서브 에이전트

운영 코드와 같은 AgentLoop, 같은 시스템 프롬프트, 같은 도구 정의를 그대로 쓴다.
Django 없이 anthropic 패키지와 API 키만 있으면 된다. 실제 API를 호출하므로 비용이 든다.

    export ANTHROPIC_API_KEY=...
    python -m agents.evals.run_agent --limit 5          # 먼저 5건만 돌려 비용·동작 확인
    python -m agents.evals.run_agent                    # 전체 (끊겼으면 이어서 돈다)
    python -m agents.evals.run_agent --variant v2 --model claude-sonnet-5-5 --reps 2
"""

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic

from agents.agent_loop import AgentConfig, AgentLoop, AgentUnavailable
from agents.evals import fakes
from agents.evals.cases import CASES
from agents.evals.grader import grade
from agents.evals.harness import RunDir, describe, print_summary, tiny_png
from agents.tools import ToolExecutor


def run_case(client, config, case, rep):
    session, agents = fakes.build(case["setup"])   # 케이스마다 새 상태
    loop = AgentLoop(client, config,
                     executor_factory=lambda ctx: ToolExecutor(ctx, agent_factory=lambda uid: agents))
    image = tiny_png() if case["image"] else None

    started = time.monotonic()
    result = loop.run_turn(1, session, case["message"], image=image)
    latency_ms = int((time.monotonic() - started) * 1000)

    calls = [{"tool": s["tool"], "input": s["input"], "status": s["status"], "is_error": s["is_error"]}
             for s in result.steps]
    trace = [{"role": "user", "content": describe(case)}]
    for s in result.steps:
        trace.append({"role": "tool_call", "name": s["tool"],
                      "content": json.dumps(s["input"], ensure_ascii=False, indent=2)})
        trace.append({"role": "tool_result", "content": f"{s['status']} ({s['ms']}ms)"})
    trace.append({"role": "assistant", "content": result.text})

    row = {
        "prompt_id": case["id"], "rep": rep, "prompt": describe(case), "tags": case["tags"],
        "stop_reason": result.stop,
        # 잘린 응답과 상한에 걸린 턴은 오답과 구분해서 본다
        "status": "ok" if result.stop == "end_turn" else "truncated" if result.stop == "max_tokens" else result.stop,
        "grade": grade(case["expect"], calls),
        "calls": calls, "response": result.text,
        "latency_ms": latency_ms, "usage": result.usage,
        "model": config.model, "served_models": result.models, "effort": config.effort,
    }
    return row, trace


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--variant", default="v1", help="결과 폴더 이름 (v1, v2 ...)")
    parser.add_argument("--model", default=os.getenv("AGENT_MODEL", "claude-opus-5-5"))
    parser.add_argument("--effort", default=os.getenv("AGENT_EFFORT", "low"))
    parser.add_argument("--reps", type=int, default=1, help="케이스당 반복 횟수")
    parser.add_argument("--limit", type=int, help="앞에서 N건만 (범주가 고루 섞이게 뽑는다)")
    parser.add_argument("--only", help="id가 이 글자로 시작하는 케이스만")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--no-fallbacks", action="store_true")
    args = parser.parse_args()

    cases = [c for c in CASES if not args.only or c["id"].startswith(args.only)]
    if args.limit:
        step = max(1, len(cases) // args.limit)
        cases = cases[::step][:args.limit]

    config = AgentConfig(model=args.model, effort=args.effort, use_fallbacks=not args.no_fallbacks)
    # 429·과부하는 SDK가 지수 백오프로 재시도한다
    client = anthropic.Anthropic(max_retries=4)
    run = RunDir(args.variant)
    done = run.done()
    todo = [(c, r) for c in cases for r in range(args.reps) if (c["id"], r) not in done]
    print(f"{args.variant}: {args.model} effort={args.effort} | 대상 {len(cases)}건 x {args.reps}회, "
          f"남은 실행 {len(todo)}건")

    errors = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run_case, client, config, c, r): (c, r) for c, r in todo}
        for future in as_completed(futures):
            case, rep = futures[future]
            try:
                row, trace = future.result()
            except AgentUnavailable as e:
                errors += 1
                run.write_error({"prompt_id": case["id"], "rep": rep, "class": "api_error",
                                 "detail": str(e), "model": config.model})
                print(f"  ! {case['id']} API 오류: {e}")
                continue
            run.write_result(row, trace)
            g = row["grade"]
            mark = "o" if g["passed"] else "x"
            detail = "" if g["passed"] else f"  누락={g['missing']} 초과={g['extras']} 입력={g['args']}"
            print(f"  {mark} {case['id']:<14} {[c['tool'] for c in row['calls']]}{detail}")

    print_summary(run, errors)


if __name__ == "__main__":
    main()
