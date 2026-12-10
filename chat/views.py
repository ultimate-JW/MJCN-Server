from django.db.models import Prefetch
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiTypes,
    extend_schema,
    extend_schema_view,
)
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from notices.ai.client import AIClientError

from .models import ChatMessage, ChatRoom
from .serializers import (
    ChatGenerationErrorSerializer,
    ChatMessageCreateSerializer,
    ChatMessageSerializer,
    ChatRoomDetailSerializer,
    ChatRoomListSerializer,
)
from .queue import enqueue, process_turn, retry_message


_id_path_param = OpenApiParameter(
    'id', OpenApiTypes.INT, OpenApiParameter.PATH,
    description='채팅방 ID',
)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                'category', OpenApiTypes.STR, OpenApiParameter.QUERY,
                description='카테고리 폴더 필터 (spec 4.2 CHAT_CATEGORIES 중 하나)',
                required=False,
            ),
        ],
    ),
    retrieve=extend_schema(parameters=[_id_path_param]),
    destroy=extend_schema(parameters=[_id_path_param]),
)
class ChatRoomViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """AI 채팅방 CRUD + 메시지 전송 (spec 6.5).

    update 동작은 spec 외라 노출하지 않음 (ModelViewSet 대신 mixin 조합).
    본인 소유 채팅방만 조회·삭제 가능 — 다른 user 채팅방 접근은 404로 응답
    (enumeration 방어).
    """

    def get_queryset(self):
        qs = ChatRoom.objects.filter(user=self.request.user)
        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category=category)
        if self.action == 'retrieve':
            # 메시지·첨부 N+1 회피 (#139). list/destroy/create/send_message는 미적용.
            qs = qs.prefetch_related(
                Prefetch(
                    'messages',
                    queryset=ChatMessage.objects
                    .order_by('created_at')
                    .prefetch_related('attachments'),
                )
            )
        return qs

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return ChatRoomDetailSerializer
        if self.action == 'send_message':
            return ChatMessageCreateSerializer
        return ChatRoomListSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @extend_schema(
        parameters=[_id_path_param],
        request=ChatMessageCreateSerializer,
        responses={
            201: ChatMessageSerializer,
            202: ChatMessageSerializer,
            400: None,
            404: None,
            503: ChatGenerationErrorSerializer,
        },
        description=(
            '메시지 전송 + AI 응답 (spec 5.2.3 / 5.2.4). JSON 또는 multipart/form-data 모두 지원. '
            'multipart의 경우 `attachments` 필드로 여러 파일 동시 업로드 가능 '
            '(jpg/png/mp4/pdf/docx, 10MB/파일). 즉시 처리한 요청은 201과 assistant 메시지를 반환한다. '
            '같은 방에 처리 중이거나 앞서 대기 중인 메시지가 있으면 202와 대기 중인 user 메시지를 반환한다. '
            '채팅방 상세에서 queue_status와 reply_id로 진행 상태와 답변을 확인한다. '
            '도구 실행 중 도착한 메시지는 다음 모델 호출에 함께 반영하고 같은 답변에 연결한다. '
            '최종 답변 생성 중 도착한 메시지는 다음 턴으로 처리한다.'
        ),
    )
    @action(
        detail=True,
        methods=['post'],
        url_path='messages',
        parser_classes=[JSONParser, MultiPartParser],
    )
    def send_message(self, request, pk=None):
        serializer = ChatMessageCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data['content']
        attachments = serializer.validated_data.get('attachments', [])

        message, turn = enqueue(request.user, pk, content, attachments)
        return self._turn_response(message, turn)

    @extend_schema(
        parameters=[_id_path_param, OpenApiParameter('message_id', OpenApiTypes.INT, OpenApiParameter.PATH)],
        request=None,
        responses={200: ChatMessageSerializer, 201: ChatMessageSerializer, 202: ChatMessageSerializer,
                   404: None, 409: None, 503: ChatGenerationErrorSerializer},
        description='실패한 사용자 메시지와 기존 첨부를 그대로 재사용한다. 요청 본문은 필요 없다. '
                    '새 답변은 201, 이미 완료된 답변은 200, 대기·처리 중인 사용자 메시지는 202로 반환한다.',
    )
    @action(detail=True, methods=['post'], url_path=r'messages/(?P<message_id>[0-9]+)/retry')
    def retry(self, request, pk=None, message_id=None):
        message, turn = retry_message(request.user, pk, message_id)
        if message.queue_status == ChatMessage.State.ANSWERED and message.reply_id:
            return Response(ChatMessageSerializer(message.reply).data, status=status.HTTP_200_OK)
        if message.queue_status not in [ChatMessage.State.QUEUED, ChatMessage.State.PROCESSING]:
            return Response({'detail': '재시도할 수 없는 메시지입니다.'}, status=status.HTTP_409_CONFLICT)
        return self._turn_response(message, turn)

    def _turn_response(self, message, turn):
        if turn is None:
            return Response(ChatMessageSerializer(message).data, status=status.HTTP_202_ACCEPTED)

        try:
            assistant_msg = process_turn(self.request.user, *turn)
        except AIClientError:
            return Response(
                {'detail': 'AI 응답 생성에 실패했습니다. 잠시 후 다시 시도해주세요.', 'message_id': message.pk},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(ChatMessageSerializer(assistant_msg).data, status=status.HTTP_201_CREATED)
