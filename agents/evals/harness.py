"""
평가 실행 공통부: 결과 파일 쓰기, 이어 돌리기, 요약 출력

출력 위치: .claude/hillclimb/chat-agent/<variant>/
  results.jsonl   케이스·반복(rep)마다 한 줄. 끝난 순서대로 바로 쓴다
  traces/         케이스별 대화 기록
  errors.jsonl    채점까지 가지 못한 시도(API 오류, 시간 초과). 점수에 넣지 않는다
variant 이름은 baseline(규칙 기반) 또는 v1, v2 ...(에이전트)로 쓴다.
"""

import json
import math
import os
import struct
import threading
import zlib
from typing import Any, Dict, List, Set, Tuple

from agents.evals.grader import summarize

FLOW_DIR = os.path.join(".claude", "hillclimb", "chat-agent")
_write_lock = threading.Lock()


def tiny_png(size: int = 64) -> bytes:
    """이미지 첨부 케이스에 쓰는 단색 PNG. 실제 사진 내용은 평가 대상이 아니다."""
    row = b"\x00" + b"\x30\x30\x30" * size
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * size)) + chunk(b"IEND", b""))


class RunDir:

    def __init__(self, variant: str):
        self.path = os.path.join(FLOW_DIR, variant)
        os.makedirs(os.path.join(self.path, "traces"), exist_ok=True)
        self.results_path = os.path.join(self.path, "results.jsonl")
        self.errors_path = os.path.join(self.path, "errors.jsonl")

    def done(self) -> Set[Tuple[str, int]]:
        """이미 채점된 (케이스, rep). 중간에 끊겨도 여기 있는 것은 다시 돌리지 않는다."""
        return {(r["prompt_id"], r["rep"]) for r in self.rows()}

    def rows(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.results_path):
            return []
        with open(self.results_path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def write_result(self, row: Dict[str, Any], trace: List[Dict[str, Any]]) -> None:
        with _write_lock:
            name = f"{row['prompt_id']}_rep{row['rep']}.json"
            with open(os.path.join(self.path, "traces", name), "w", encoding="utf-8") as f:
                json.dump(trace, f, ensure_ascii=False, indent=2)
            with open(self.results_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def write_error(self, row: Dict[str, Any]) -> None:
        with _write_lock:
            with open(self.errors_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")


def describe(case: Dict[str, Any]) -> str:
    """결과 행의 prompt 칸에 넣을 글. 발화만으로는 상황을 알 수 없어 시작 상태를 같이 적는다."""
    image = " + 이미지" if case["image"] else ""
    return f"[{case['setup']}{image}] {case['message'] or '(메시지 없음)'}"


def wilson(passed: int, n: int) -> Tuple[float, float]:
    """통과율의 95% 신뢰구간"""
    if n == 0:
        return (0.0, 0.0)
    z, p = 1.96, passed / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def print_summary(run: RunDir, errors: int) -> None:
    rows = run.rows()
    if not rows:
        print(f"채점된 케이스 없음 (오류 {errors}건, {run.errors_path})")
        return
    s = summarize(rows)

    def line(label, r):
        if not r["n"]:
            return f"  {label:<22} 해당 없음"
        lo, hi = wilson(r["passed"], r["n"])
        return f"  {label:<22} {r['passed']}/{r['n']} = {r['rate']:.1%}  (95% 구간 {lo:.0%}~{hi:.0%})"

    print(f"\n{run.path}: 채점 {len(rows)}건, 채점 못 한 시도 {errors}건")
    print(line("전체 통과", s["passed"]))
    print(line("도구 선택", s["tool_selection"]))
    print(line("입력 정확도", s["arguments"]))
    print(line("복합 요청 완료", s["compound_completion"]))
    print(line("확인 대기 준수", s["confirmation"]))
    print(line("확인 없는 실행 없음", s["no_unconfirmed_execution"]))
    for name, r in s["by_category"].items():
        print(line(f"· {name}", r))
    latencies = sorted(r["latency_ms"] for r in rows if r.get("latency_ms") is not None)
    if latencies:
        p50 = latencies[len(latencies) // 2]
        p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
        print(f"  응답 시간 p50 {p50}ms / p95 {p95}ms")
    usage: Dict[str, int] = {}
    for r in rows:
        for k, v in (r.get("usage") or {}).items():
            usage[k] = usage.get(k, 0) + v
    if usage:
        print(f"  사용량 합계 {usage}")
    with open(os.path.join(run.path, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
