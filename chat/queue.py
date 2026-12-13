"""채팅방별 DB 대기열. 모델 호출 사이의 짧은 트랜잭션만 같은 방을 직렬화한다."""
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.http import Http404
from django.utils import timezone

from notices.ai.client import AIClientError

from .blocks import BLOCK_VERSION, build_reply
from .models import ChatAttachment, ChatMessage, ChatRoom
from .serializers import classify_attachment
from .services import classify_and_title, generate_assistant_reply


State = ChatMessage.State
# 워커가 종료되면 다른 프로세스가 미완료 메시지를 다시 가져간다.
LEASE = timedelta(minutes=15)


class TurnReclaimed(AIClientError):
    """방이 삭제됐거나 다른 워커가 만료된 턴을 인계받았다."""


@transaction.atomic
def enqueue(user, room_id, content, attachments):
    # 첫 쿼리가 쓰기여야 SQLite에서도 동시에 읽은 트랜잭션의 쓰기 승격 충돌이 없다.
    if not ChatRoom.objects.filter(pk=room_id, user=user).update(updated_at=timezone.now()):
        raise Http404
    message = ChatMessage.objects.create(
        room_id=room_id, role=ChatMessage.ROLE_USER, content=content, queue_status=State.QUEUED,
    )
    for upload in attachments:
        ChatAttachment.objects.create(
            message=message, file=upload, file_type=classify_attachment(upload.name),
            original_name=upload.name,
        )
    return message, claim_turn(room_id, expected_id=message.pk)


@transaction.atomic
def retry_message(user, room_id, message_id):
    # 새 전송·워커와 동일하게 방을 먼저 잠근다. 중복 요청은 현재 상태만 돌려준다.
    if not ChatRoom.objects.filter(pk=room_id, user=user).update(queue_token=F('queue_token')):
        raise Http404
    try:
        message = ChatMessage.objects.select_related('reply').get(
            pk=message_id, room_id=room_id, role=ChatMessage.ROLE_USER,
        )
    except ChatMessage.DoesNotExist:
        raise Http404
    if message.queue_status != State.FAILED:
        return message, None

    message.queue_status = State.QUEUED
    message.retry_requested_at = timezone.now()
    message.save(update_fields=['queue_status', 'retry_requested_at'])
    return message, claim_turn(room_id, expected_id=message.pk)


def _queued_messages(room_id):
    return ChatMessage.objects.filter(room_id=room_id, queue_status=State.QUEUED).order_by(
        Coalesce('retry_requested_at', 'created_at'), 'pk',
    )


@transaction.atomic
def claim_turn(room_id, expected_id=None):
    """FIFO 맨 앞 메시지를 선점한다. POST는 자기 메시지만 동기로 처리한다."""
    now = timezone.now()
    token = uuid4()
    available = Q(queue_token__isnull=True) | Q(queue_lease_until__lte=now)
    room = ChatRoom.objects.filter(available, pk=room_id)
    if not room.update(queue_token=token, queue_lease_until=now + LEASE):
        return None

    messages = ChatMessage.objects.filter(room_id=room_id)
    messages.filter(queue_status=State.PROCESSING).update(queue_status=State.QUEUED)
    first = _queued_messages(room_id).first()
    if first is None or (expected_id is not None and first.pk != expected_id):
        ChatRoom.objects.filter(pk=room_id).update(queue_token=None, queue_lease_until=None)
        return None
    first.queue_status = State.PROCESSING
    first.save(update_fields=['queue_status'])
    return first, token


def _update_owned_room(room_id, token, **fields):
    if not ChatRoom.objects.filter(pk=room_id, queue_token=token).update(**fields):
        raise TurnReclaimed('채팅방의 처리 권한이 변경되었습니다.')


@transaction.atomic
def _take_followups(room_id, token):
    _update_owned_room(room_id, token, queue_lease_until=timezone.now() + LEASE)
    messages = []
    for message in _queued_messages(room_id):
        # 과거 말풍선의 재시도는 독립된 턴이다. 그 뒤의 질문도 FIFO 순서를 지킨다.
        if message.retry_requested_at is not None:
            break
        messages.append(message)
    ChatMessage.objects.filter(pk__in=[m.pk for m in messages]).update(queue_status=State.PROCESSING)
    return messages


def _turn_history(first):
    # 늦게 답한 A의 응답도 B 앞에 오도록 완료 턴의 답변 ID를 기준으로 정렬한다.
    completed = ChatMessage.objects.filter(room_id=first.room_id).filter(
        Q(queue_status__isnull=True) | Q(queue_status=State.ANSWERED)
    ).order_by(Coalesce('reply_id', 'pk').desc(), '-pk')
    size = max(1, settings.OPENAI_CHAT_CONTEXT_MESSAGES)
    return list(reversed(list(completed[:size - 1]))) + [first]


def process_turn(user, first, token):
    room_id = first.room_id
    messages = ChatMessage.objects.filter(room_id=room_id)
    try:
        if (
            first.retry_requested_at is None
            and not messages.filter(pk__lt=first.pk).exists()
            and not first.room.title
        ):
            try:
                title, category = classify_and_title(first.content)
            except AIClientError:
                pass  # 기본 분류로 답변 생성을 계속한다.
            else:
                _update_owned_room(room_id, token, title=title, category=category)

        raw, refs = generate_assistant_reply(
            user, _turn_history(first),
            take_queued_messages=lambda: _take_followups(room_id, token),
        )
        text, blocks = build_reply(raw, refs)
        with transaction.atomic():
            _update_owned_room(
                room_id, token, queue_token=None, queue_lease_until=None,
                last_message_preview=text[:200], updated_at=timezone.now(),
            )
            reply = ChatMessage.objects.create(
                room_id=room_id, role=ChatMessage.ROLE_ASSISTANT, content=text,
                blocks=blocks, schema_version=BLOCK_VERSION,
                # 과목(course) 항목은 카드 조립용이라 기존 출처 목록에는 넣지 않는다
                referenced_items=[
                    {k: ref[k] for k in ('type', 'title', 'url')}
                    for ref in refs if ref['type'] in ('notice', 'information')
                ],
            )
            messages.filter(queue_status=State.PROCESSING).update(queue_status=State.ANSWERED, reply=reply)
        return reply
    except TurnReclaimed:
        raise
    except Exception:
        with transaction.atomic():
            _update_owned_room(room_id, token, queue_token=None, queue_lease_until=None)
            messages.filter(queue_status=State.PROCESSING).update(queue_status=State.FAILED)
        raise


def ready_rooms():
    return ChatRoom.objects.filter(
        Q(queue_token__isnull=True) | Q(queue_lease_until__lte=timezone.now()),
        messages__queue_status__in=[State.QUEUED, State.PROCESSING],
    ).select_related('user').order_by('pk').distinct()
