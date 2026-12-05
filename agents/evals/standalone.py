"""
Django 없이 규칙 기반 분류 코드를 불러오기 위한 대역(stub)

run_rule은 MainOrchestrator의 분류 로직(_classify_intent: 키워드 규칙, 검색 정책)과
CommerceAgent·FittingAgent의 파서만 쓴다. 이 코드는 순수 파이썬이지만, 같은 파일이
import 시점에 Django 모델, Redis, OpenSearch, 계측 모듈을 끌어온다. 그 모듈들을 아무 동작도
하지 않는 대역으로 바꿔 끼워, 실제 분류 코드는 한 줄도 고치지 않고 그대로 실행한다.

DB나 검색을 건드리는 메서드는 이 상태에서 호출하면 안 된다(평가는 호출하지 않는다).
"""

import sys
import types


class _Dummy:
    """무엇을 해도 받아 주는 객체. 데코레이터로 쓰이면 원래 함수를 그대로 돌려준다."""

    def __call__(self, *args, **kwargs):
        if len(args) == 1 and not kwargs and callable(args[0]) and not isinstance(args[0], _Dummy):
            return args[0]
        return self

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StubModule(types.ModuleType):
    __path__: list = []          # 하위 모듈 import를 허용한다

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Dummy()


STUBBED = [
    "django", "django.db", "django.conf", "django.core", "django.core.files",
    "django.core.files.uploadedfile",
    "services", "services.metrics", "services.opensearch_client",
    "config", "config.tracing",
    "products", "products.models",
]


def install() -> None:
    for name in STUBBED:
        sys.modules.setdefault(name, _StubModule(name))
