import os

from rest_framework import serializers

from .models import ChatAttachment, ChatMessage, ChatRoom
from .schemas import ChatBlocksField, ChatReferencesField


# spec 5.2.4 — 첨부파일 허용 확장자·크기 제한
ATTACHMENT_EXTENSIONS = {
    # image
    '.jpg': ChatAttachment.FILE_TYPE_IMAGE,
    '.jpeg': ChatAttachment.FILE_TYPE_IMAGE,
    '.png': ChatAttachment.FILE_TYPE_IMAGE,
    # video
    '.mp4': ChatAttachment.FILE_TYPE_VIDEO,
    # document
    '.pdf': ChatAttachment.FILE_TYPE_DOCUMENT,
    '.docx': ChatAttachment.FILE_TYPE_DOCUMENT,
}
ATTACHMENT_MAX_SIZE = 10 * 1024 * 1024  # 10MB


def classify_attachment(filename: str) -> str | None:
    """확장자 → file_type. 허용되지 않은 확장자는 None."""
    _, ext = os.path.splitext(filename or '')
    return ATTACHMENT_EXTENSIONS.get(ext.lower())


class ChatGenerationErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()
    message_id = serializers.IntegerField(help_text='답변 생성에 실패한 사용자 메시지 ID')


class ChatMessageCreateSerializer(serializers.Serializer):
    """메시지 전송 요청 body (spec 6.5 POST /rooms/<id>/messages/).

    JSON 또는 multipart/form-data 둘 다 지원. multipart의 경우 `attachments`
    필드에 여러 파일을 동시 업로드 가능 (spec 5.2.4).
    """
    content = serializers.CharField(min_length=1, max_length=4000)
    attachments = serializers.ListField(
        child=serializers.FileField(),
        required=False,
        default=list,
        max_length=10,  # 동시 첨부 상한 (UX·서버 부하 가드)
    )

    def validate_attachments(self, files):
        for f in files:
            if classify_attachment(f.name) is None:
                raise serializers.ValidationError(
                    f'지원하지 않는 파일 형식입니다: {f.name} (jpg/png/mp4/pdf/docx만 가능)'
                )
            if f.size > ATTACHMENT_MAX_SIZE:
                raise serializers.ValidationError(
                    f'파일 크기가 10MB를 초과합니다: {f.name}'
                )
        return files


class ChatAttachmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChatAttachment
        fields = ['id', 'file', 'file_type', 'original_name', 'created_at']
        read_only_fields = fields


class ChatMessageSerializer(serializers.ModelSerializer):
    reply_id = serializers.IntegerField(read_only=True, allow_null=True, help_text='이 질문을 처리한 assistant 메시지 ID')
    schema_version = serializers.IntegerField(
        read_only=True, allow_null=True, help_text='새 assistant 메시지는 1, 사용자·기존 메시지는 null.',
    )
    blocks = ChatBlocksField(
        read_only=True, help_text='표시 순서대로 반환. 요약 항목이 없으면 카드를 생략하며, 확인된 출처는 포함한다. 사용자·기존 메시지는 빈 배열.',
    )
    referenced_items = ChatReferencesField(read_only=True)
    attachments = ChatAttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = ChatMessage
        fields = ['id', 'role', 'content', 'queue_status', 'reply_id', 'schema_version', 'blocks', 'referenced_items', 'created_at', 'attachments']
        read_only_fields = fields


class ChatRoomListSerializer(serializers.ModelSerializer):
    """채팅방 목록·생성·삭제 응답 (spec 6.5).

    메시지는 포함하지 않아 N+1 회피 + 페이로드 경량화.
    """
    class Meta:
        model = ChatRoom
        fields = [
            'id', 'title', 'category', 'last_message_preview',
            'created_at', 'updated_at',
        ]
        read_only_fields = fields


class ChatRoomDetailSerializer(ChatRoomListSerializer):
    """채팅방 상세 응답 — 메시지 nested 포함 (spec 5.2).

    PR 1 범위에서는 메시지가 항상 빈 배열. PR 2에서 페이지네이션 도입 예정.
    """
    messages = ChatMessageSerializer(many=True, read_only=True)

    class Meta(ChatRoomListSerializer.Meta):
        fields = ChatRoomListSerializer.Meta.fields + ['messages']
        read_only_fields = fields
