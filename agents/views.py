"""
AI 패션 어시스턴트 - API Views
채팅 엔드포인트 및 상태 조회
"""

import logging

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import MultiPartParser, JSONParser
from drf_spectacular.utils import extend_schema, OpenApiResponse, OpenApiExample, OpenApiParameter

from agents.orchestrator import MainOrchestrator
from agents.serializers import (
    ChatRequestSerializer,
    ChatResponseSerializer,
    StatusCheckRequestSerializer,
)
from services.metrics import CHAT_SESSION_OPERATIONS_TOTAL

logger = logging.getLogger(__name__)


class ChatView(APIView):
    """
    채팅 API 엔드포인트

    POST /api/v1/chat
    - 텍스트 메시지 및/또는 이미지 처리
    - 의도 분류 → 서브 에이전트 라우팅 → 응답 생성
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, JSONParser]

    @extend_schema(
        tags=["Chat"],
        summary="AI 채팅 메시지 전송",
        description="""
AI 패션 어시스턴트와 대화합니다.

**지원 기능:**
- 텍스트 메시지: 상품 검색, 장바구니 관리, 피팅 요청 등
- 이미지 첨부: 이미지 기반 유사 상품 검색
- 복합 요청: 이미지 + 텍스트로 세부 조건 지정

**Intent 분류:**
- search: 상품 검색 (텍스트/이미지)
- fitting: 가상 피팅 요청
- commerce: 장바구니, 주문 관련
- general: 인사, 도움말 등
        """,
        request={
            'multipart/form-data': {
                'type': 'object',
                'properties': {
                    'message': {
                        'type': 'string',
                        'description': '사용자 메시지 (예: "검정 자켓 찾아줘", "1번 입어볼래")'
                    },
                    'session_id': {
                        'type': 'string',
                        'description': '세션 ID (없으면 새 세션 생성)'
                    },
                    'image': {
                        'type': 'string',
                        'format': 'binary',
                        'description': '검색할 이미지 파일 (선택)'
                    }
                }
            }
        },
        responses={
            200: ChatResponseSerializer,
            400: OpenApiResponse(description="메시지 또는 이미지가 필요합니다"),
            500: OpenApiResponse(description="서버 오류")
        },
        examples=[
            OpenApiExample(
                "텍스트 검색 요청",
                value={
                    "message": "검정색 자켓 추천해줘",
                    "session_id": "abc123"
                },
                request_only=True,
            ),
            OpenApiExample(
                "피팅 요청",
                value={
                    "message": "1번 입어볼래",
                    "session_id": "abc123"
                },
                request_only=True,
            ),
            OpenApiExample(
                "장바구니 추가",
                value={
                    "message": "2번 M사이즈로 장바구니에 담아줘",
                    "session_id": "abc123"
                },
                request_only=True,
            ),
        ]
    )
    def post(self, request):
        """채팅 메시지 처리"""
        try:
            # 요청 파싱
            message = request.data.get('message', '')
            session_id = request.data.get('session_id')
            analysis_id = request.data.get('analysis_id')  # 이전 분석 ID (필터 변경용)
            image_file = request.FILES.get('image')

            # 이미지 바이트 추출
            image_bytes = None
            if image_file:
                image_bytes = image_file.read()

            # 메시지와 이미지 모두 없으면 에러
            if not message and not image_bytes:
                return Response(
                    {
                        "error": "message_required",
                        "detail": "메시지 또는 이미지를 입력해주세요."
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            # 오케스트레이터 초기화
            orchestrator = MainOrchestrator(
                user_id=request.user.id,
                session_id=session_id,
                analysis_id=analysis_id  # 이전 분석 컨텍스트 유지용
            )

            # 메시지 처리 (async → sync 변환)
            response = self._process_message(orchestrator, message, image_bytes)

            logger.info(
                "Chat message processed",
                extra={
                    'event': 'chat_processed',
                    'user_id': request.user.id,
                    'session_id': response.get('session_id'),
                    'response_type': response.get('response', {}).get('type'),
                }
            )

            return Response(response, status=status.HTTP_200_OK)

        except Exception as e:
            logger.error(
                f"Chat API error: {e}",
                exc_info=True,
                extra={
                    'event': 'chat_error',
                    'user_id': request.user.id if request.user else None,
                }
            )
            return Response(
                {
                    "error": "internal_error",
                    "detail": "처리 중 오류가 발생했습니다."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    def _process_message(self, orchestrator, message, image_bytes):
        """메시지 처리"""
        return orchestrator.process_message(message, image_bytes)


_agent_client = None


def _get_agent_client():
    """Anthropic 클라이언트는 프로세스당 하나만 만든다(연결 재사용)."""
    global _agent_client
    if _agent_client is None:
        import anthropic
        from django.conf import settings
        # 재시도는 한 번만. 나머지 시간은 규칙 기반 버전으로 내려가는 데 쓴다.
        _agent_client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, max_retries=1)
    return _agent_client


_agent_breaker = None


def _get_agent_breaker():
    global _agent_breaker
    if _agent_breaker is None:
        from django.conf import settings
        from agents.agent_loop import CircuitBreaker
        _agent_breaker = CircuitBreaker(
            threshold=settings.AGENT_BREAKER_THRESHOLD,
            cooldown_s=settings.AGENT_BREAKER_COOLDOWN_SECONDS,
        )
    return _agent_breaker


def _agent_config():
    from django.conf import settings
    from agents.agent_loop import AgentConfig
    return AgentConfig(
        model=settings.AGENT_MODEL,
        effort=settings.AGENT_EFFORT,
        max_steps=settings.AGENT_MAX_STEPS,
        turn_budget_s=settings.AGENT_TURN_BUDGET_SECONDS,
        request_timeout_s=settings.AGENT_REQUEST_TIMEOUT_SECONDS,
        use_fallbacks=settings.AGENT_USE_FALLBACKS,
    )


def _parse_confirm(value):
    """multipart에서는 문자열, JSON에서는 bool로 온다."""
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() in ('true', '1', 'yes')


class ChatV2View(APIView):
    """
    채팅 API v2 - 도구 호출 에이전트

    POST /api/v1/chat/v2
    - 의도 분류·라우팅 규칙 없이 모델이 도구를 골라 호출한다 (agents/agent_loop.py)
    - 응답의 상품·가격·주문 금액은 response.data.blocks(도구 결과)로 내려간다
    - checkout, cancel_order는 response.data.confirmation으로 확인을 요청하고,
      프론트가 같은 session_id에 confirm=true/false를 보내면 그때 실행/취소한다
    - 모델 API를 쓸 수 없으면 기존 규칙 기반 버전(/chat과 같은 처리)으로 응답하고 degraded=true를 붙인다
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, JSONParser]

    @extend_schema(tags=["Chat"], summary="AI 채팅 메시지 전송 (도구 호출 에이전트)")
    def post(self, request):
        from agents.agent_loop import AgentLoop, AgentUnavailable

        message = request.data.get('message', '') or ''
        session_id = request.data.get('session_id')
        confirm = _parse_confirm(request.data.get('confirm'))
        image_file = request.FILES.get('image')
        image_bytes = image_file.read() if image_file else None

        if not message and not image_bytes and confirm is None:
            return Response(
                {"error": "message_required", "detail": "메시지 또는 이미지를 입력해주세요."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 세션 저장소와 대체 경로는 기존 오케스트레이터 것을 그대로 쓴다
        orchestrator = MainOrchestrator(user_id=request.user.id, session_id=session_id)
        context = orchestrator._load_context()

        # 남의 세션 ID로는 대화를 이어갈 수 없다
        if context.get('user_id') != request.user.id:
            return Response(
                {"error": "session_forbidden", "detail": "접근할 수 없는 세션입니다."},
                status=status.HTTP_403_FORBIDDEN
            )

        breaker = _get_agent_breaker()
        try:
            # 확인 버튼 응답은 차단 중에도 통과시킨다. 실행은 코드가 하므로 모델이 죽어 있어도
            # 결제·취소는 처리되고, 안내 문장만 기본 문구로 나간다(model_error)
            if confirm is None and not breaker.allow():
                raise AgentUnavailable("circuit_open")
            result = AgentLoop(_get_agent_client(), _agent_config()).run_turn(
                user_id=request.user.id,
                session=context,
                message=message,
                image=image_bytes,
                confirm=confirm,
            )
            # model_error는 도구 실행 뒤 모델 호출이 실패한 턴이다. 응답은 주되 실패로 센다
            if result.stop == "model_error":
                breaker.record_failure()
            else:
                breaker.record_success()
        except AgentUnavailable as e:
            if str(e) != "circuit_open":
                breaker.record_failure()
            return self._respond_degraded(request, orchestrator, message, image_bytes, str(e))
        except Exception as e:
            logger.error(
                f"Chat v2 API error: {e}",
                exc_info=True,
                extra={'event': 'chat_v2_error', 'user_id': request.user.id}
            )
            return Response(
                {"error": "internal_error", "detail": "처리 중 오류가 발생했습니다."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        orchestrator._save_turn(message, result.text, context)
        orchestrator._save_context(context)

        logger.info(
            "Chat v2 message processed",
            extra={
                'event': 'chat_v2_processed',
                'user_id': request.user.id,
                'session_id': orchestrator.session_id,
                'stop': result.stop,
                'tools': [s['tool'] for s in result.steps],
                'usage': result.usage,
            }
        )

        return Response({
            "session_id": orchestrator.session_id,
            "response": result.to_response(),
            "steps": result.steps,
            "usage": result.usage,
            "stop": result.stop,
            "degraded": False,
            "context": {
                "current_analysis_id": context.get('current_analysis_id'),
                "has_search_results": context.get('has_search_results', False),
                "has_user_image": context.get('has_user_image', False),
                "cart_item_count": context.get('cart_item_count', 0),
            }
        }, status=status.HTTP_200_OK)

    def _respond_degraded(self, request, orchestrator, message, image_bytes, reason):
        """
        에이전트를 쓸 수 없을 때 규칙 기반 버전으로 응답한다.

        AgentUnavailable은 이번 턴에 도구가 하나도 실행되지 않았을 때만 올라오므로,
        같은 요청을 규칙 기반 버전이 처음부터 처리해도 중복 실행이 없다.
        """
        logger.warning(
            "Agent unavailable, falling back to rule-based orchestrator",
            extra={'event': 'chat_v2_degraded', 'user_id': request.user.id, 'reason': reason}
        )
        if not message and not image_bytes:
            # 확인 버튼 응답은 규칙 기반 버전이 처리할 수 없다. 확인 대기는 세션에 그대로 남는다
            return Response(
                {"error": "agent_unavailable", "detail": "잠시 후 다시 시도해주세요."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        response = orchestrator.process_message(message, image_bytes)
        response['degraded'] = True

        # 에이전트가 복구된 뒤에도 대화가 이어지도록 이 턴을 v2 대화 기록에 남긴다
        try:
            from agents.agent_loop import HISTORY_LIMIT
            context = orchestrator._load_context()
            history = context.get('v2_history', [])
            history.append({"role": "user", "text": message or "(이미지)"})
            history.append({"role": "assistant",
                            "text": response.get('response', {}).get('text') or "(응답 없음)"})
            context['v2_history'] = history[-HISTORY_LIMIT:]
            orchestrator._save_context(context)
        except Exception:
            logger.warning("Failed to record degraded turn in v2 history", exc_info=True)

        return Response(response, status=status.HTTP_200_OK)


def _v2_context_summary(context):
    return {
        "current_analysis_id": context.get('current_analysis_id'),
        "has_search_results": context.get('has_search_results', False),
        "has_user_image": context.get('has_user_image', False),
        "cart_item_count": context.get('cart_item_count', 0),
    }


def _session_owns_job(context, check_type, check_id):
    """이 세션에서 시작한 분석·피팅만 조회할 수 있다."""
    if f"{check_type}:{check_id}" in (context.get('v2_async_jobs') or {}):
        return True
    if check_type == 'analysis':
        return context.get('current_analysis_id') == check_id
    return (context.get('current_fitting_id') == check_id
            or check_id in (context.get('fitting_ids') or []))


class ChatV2StatusView(APIView):
    """
    비동기 작업 상태 조회 v2 - 완료되면 에이전트가 이어서 처리

    POST /api/v1/chat/v2/status  {type: analysis|fitting, id, session_id}
    - 진행 중이면 모델을 부르지 않고 대기 응답만 준다 (폴링 비용 없음)
    - 완료(또는 실패)가 처음 확인된 폴링에서 에이전트 루프를 한 번 돌린다.
      "사진 옷 찾아서 입혀줘"처럼 남은 단계가 있으면 모델이 이어서 도구를 호출한다
    - 이미 이어서 처리한 작업을 다시 조회하면 결과 카드만 준다 (resumed=false)
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["Chat"], summary="분석/피팅 상태 조회 (완료 시 에이전트가 이어서 처리)",
                   request=StatusCheckRequestSerializer)
    def post(self, request):
        from agents.agent_loop import AgentLoop, AgentUnavailable

        serializer = StatusCheckRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        check_type = serializer.validated_data['type']
        check_id = serializer.validated_data['id']
        session_id = request.data.get('session_id')
        if not session_id:
            return Response(
                {"error": "session_required", "detail": "session_id가 필요합니다."},
                status=status.HTTP_400_BAD_REQUEST
            )

        orchestrator = MainOrchestrator(user_id=request.user.id, session_id=session_id)
        context = orchestrator._load_context()
        if context.get('user_id') != request.user.id or not _session_owns_job(context, check_type, check_id):
            return Response(
                {"error": "not_found", "detail": "조회할 수 없는 작업입니다."},
                status=status.HTTP_404_NOT_FOUND
            )

        if check_type == 'analysis':
            # 완료 시 검색 결과를 세션에 반영하고 저장까지 한다
            outcome = orchestrator.check_analysis_status(check_id)
        else:
            outcome = orchestrator.check_fitting_status(check_id)

        body = {"session_id": orchestrator.session_id, "response": outcome, "resumed": False}
        if outcome.get('type') in ('analysis_pending', 'fitting_pending'):
            return Response(body, status=status.HTTP_200_OK)

        # 작업이 끝났다. check_analysis_status가 세션을 고쳤을 수 있으므로 다시 읽는다
        context = orchestrator._load_context()
        context['pending_action'] = None   # 규칙 기반 버전의 다회차 상태는 v2에서 쓰지 않는다
        if check_type == 'analysis':
            context['analysis_pending'] = False
        elif context.get('current_fitting_id') == check_id:
            context['fitting_pending'] = False

        job_key = f"{check_type}:{check_id}"
        job = (context.get('v2_async_jobs') or {}).get(job_key)
        if job is None:
            orchestrator._save_context(context)
            return Response(body, status=status.HTTP_200_OK)

        # 폴링이 겹쳐도 한 번만 이어가도록, 모델을 부르기 전에 먼저 지워서 저장한다
        del context['v2_async_jobs'][job_key]
        orchestrator._save_context(context)
        context['v2_async_jobs'][job_key] = job

        breaker = _get_agent_breaker()
        try:
            if not breaker.allow():
                raise AgentUnavailable("circuit_open")
            result = AgentLoop(_get_agent_client(), _agent_config()).resume(
                user_id=request.user.id,
                session=context,
                kind=check_type,
                job_id=check_id,
                outcome_block=outcome,
            )
        except AgentUnavailable as e:
            # 결과 카드 자체는 유효하므로 그대로 내려준다
            logger.warning(
                "Agent unavailable on resume",
                extra={'event': 'chat_v2_resume_degraded', 'user_id': request.user.id, 'reason': str(e)}
            )
            if str(e) != "circuit_open":
                breaker.record_failure()
            body['degraded'] = True
            return Response(body, status=status.HTTP_200_OK)

        if result.stop == "model_error":
            breaker.record_failure()
        else:
            breaker.record_success()
        orchestrator._save_turn('', result.text, context)
        orchestrator._save_context(context)
        logger.info(
            "Chat v2 resumed",
            extra={
                'event': 'chat_v2_resumed',
                'user_id': request.user.id,
                'session_id': orchestrator.session_id,
                'job': job_key,
                'tools': [s['tool'] for s in result.steps],
                'usage': result.usage,
            }
        )
        return Response({
            "session_id": orchestrator.session_id,
            "response": result.to_response(),
            "resumed": True,
            "steps": result.steps,
            "usage": result.usage,
            "stop": result.stop,
            "context": _v2_context_summary(context),
        }, status=status.HTTP_200_OK)


class ChatStatusView(APIView):
    """
    상태 확인 API

    POST /api/v1/chat/status
    - 분석 또는 피팅 상태 확인
    - 완료 시 결과 반환
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Chat"],
        summary="분석/피팅 상태 폴링",
        description="""
이미지 분석 또는 가상 피팅 작업의 상태를 확인합니다.

**상태 값:**
- PENDING: 대기 중
- RUNNING: 처리 중
- DONE: 완료
- FAILED: 실패

**폴링 권장 간격:** 1-2초
        """,
        request=StatusCheckRequestSerializer,
        responses={
            200: ChatResponseSerializer,
            400: OpenApiResponse(description="잘못된 요청"),
        },
        examples=[
            OpenApiExample(
                "분석 상태 확인",
                value={
                    "type": "analysis",
                    "id": 123,
                    "session_id": "abc123"
                },
                request_only=True,
            ),
            OpenApiExample(
                "피팅 상태 확인",
                value={
                    "type": "fitting",
                    "id": 456,
                    "session_id": "abc123"
                },
                request_only=True,
            ),
        ]
    )
    def post(self, request):
        """상태 확인"""
        serializer = StatusCheckRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST
            )

        check_type = serializer.validated_data['type']
        check_id = serializer.validated_data['id']
        session_id = request.data.get('session_id')

        orchestrator = MainOrchestrator(
            user_id=request.user.id,
            session_id=session_id
        )

        if check_type == 'analysis':
            response = orchestrator.check_analysis_status(check_id)
        else:  # fitting
            response = orchestrator.check_fitting_status(check_id)

        return Response(
            {
                "session_id": orchestrator.session_id,
                "response": response,
            },
            status=status.HTTP_200_OK
        )


class ChatSessionView(APIView):
    """
    세션 관리 API

    GET /api/v1/chat/sessions - 세션 목록 (최근)
    DELETE /api/v1/chat/sessions/{session_id} - 세션 삭제
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Chat"],
        summary="채팅 세션 조회",
        description="""
특정 채팅 세션의 정보와 대화 이력을 조회합니다.

**반환 정보:**
- 세션 메타데이터 (생성일, 마지막 활동일)
- 대화 이력 (최근 20턴)
- 컨텍스트 정보 (검색 결과, 장바구니 등)
        """,
        operation_id="chat_session_retrieve",
        parameters=[
            OpenApiParameter(
                name="session_id",
                type=str,
                location=OpenApiParameter.PATH,
                description="조회할 세션 ID",
                required=False
            )
        ],
        responses={
            200: OpenApiResponse(description="세션 정보"),
            403: OpenApiResponse(description="권한 없음"),
            404: OpenApiResponse(description="세션을 찾을 수 없음"),
        }
    )
    def get(self, request, session_id=None):
        """세션 조회"""
        from services import get_redis_service

        redis = get_redis_service()

        if session_id:
            # 특정 세션 조회
            key = f"agent:session:{session_id}"
            data = redis.get(key)

            if not data:
                return Response(
                    {"error": "session_not_found"},
                    status=status.HTTP_404_NOT_FOUND
                )

            import json
            session_data = json.loads(data)

            # 소유권 확인
            if session_data.get('user_id') != request.user.id:
                return Response(
                    {"error": "forbidden"},
                    status=status.HTTP_403_FORBIDDEN
                )

            # 대화 이력 조회
            turns_key = f"agent:session:{session_id}:turns"
            turns = redis.lrange(turns_key, 0, -1)
            session_data['turns'] = [json.loads(t) for t in turns] if turns else []

            return Response(session_data, status=status.HTTP_200_OK)

        else:
            # 세션 목록은 현재 지원하지 않음 (Redis 패턴 스캔 필요)
            return Response(
                {"message": "Use session_id to get specific session"},
                status=status.HTTP_200_OK
            )

    @extend_schema(
        tags=["Chat"],
        summary="채팅 세션 삭제",
        description="채팅 세션과 관련 대화 이력을 삭제합니다.",
        operation_id="chat_session_delete",
        parameters=[
            OpenApiParameter(
                name="session_id",
                type=str,
                location=OpenApiParameter.PATH,
                description="삭제할 세션 ID",
                required=True
            )
        ],
        responses={
            204: OpenApiResponse(description="삭제 완료"),
            403: OpenApiResponse(description="권한 없음"),
        }
    )
    def delete(self, request, session_id):
        """세션 삭제"""
        from services import get_redis_service

        redis = get_redis_service()

        # 세션 존재 및 소유권 확인
        key = f"agent:session:{session_id}"
        data = redis.get(key)

        if data:
            import json
            session_data = json.loads(data)

            if session_data.get('user_id') != request.user.id:
                return Response(
                    {"error": "forbidden"},
                    status=status.HTTP_403_FORBIDDEN
                )

        # 삭제
        redis.delete(key)
        redis.delete(f"agent:session:{session_id}:turns")
        CHAT_SESSION_OPERATIONS_TOTAL.labels(operation='delete').inc()

        return Response(status=status.HTTP_204_NO_CONTENT)
