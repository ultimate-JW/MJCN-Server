from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .crawlers.base import _DEPT_PREFIX_RE
from .models import Notice, NoticeAIResult, compute_content_hash


@extend_schema_field({
    'type': 'array',
    'items': {
        'type': 'object', 'required': ['title', 'items'],
        'properties': {
            'title': {'type': 'string'},
            'items': {'type': 'array', 'items': {'type': 'string'}},
        },
    },
    'example': [{'title': '신청 일정', 'items': ['신청 마감 17일']}],
})
class NoticeCardsField(serializers.JSONField):
    """B01 핵심 정리 카드의 섹션 목록."""


class NoticeAIResultSerializer(serializers.ModelSerializer):
    """현재 본문의 처리 결과. success일 때 요약과 카드를 표시한다."""

    cards = NoticeCardsField(read_only=True, help_text='대기·처리 중·실패 시 빈 배열.')

    class Meta:
        model = NoticeAIResult
        fields = ['notice_type', 'summary', 'cards', 'status']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.content_hash and instance.content_hash != compute_content_hash(instance.notice.effective_content):
            data['status'] = 'pending'
        if data['status'] != 'success':
            data.update(summary='', cards=[], notice_type='')
        return data


class _NoticeBaseSerializerMixin:
    """List/Detail 공용 — department_display + title_without_dept 가공 (spec 6.7).

    - department_display: department 비어있으면 source_label로 fallback (항상 값 보장)
    - title_without_dept: title에서 [부서명] 접두사 제거된 깔끔한 버전
                         (department 비어있거나 접두사 없으면 원본 title 그대로)
    """

    def get_department_display(self, obj) -> str:
        return obj.department or obj.get_source_display()

    def get_title_without_dept(self, obj) -> str:
        if obj.department and obj.title:
            # 첫 [...] 만 제거 후 앞 공백 trim. base.py의 추출 정규식과 동일 패턴.
            return _DEPT_PREFIX_RE.sub('', obj.title, count=1).lstrip()
        return obj.title


class NoticeListSerializer(_NoticeBaseSerializerMixin, serializers.ModelSerializer):
    """목록 응답용 — 본문 제외, AI 요약 1줄만 포함."""

    source_label = serializers.CharField(source='get_source_display', read_only=True)
    summary = serializers.SerializerMethodField()
    department_display = serializers.SerializerMethodField()
    title_without_dept = serializers.SerializerMethodField()
    # spec 5.10 — 관심사 매칭 점수. view에서 instance에 attribute로 부여.
    match_score = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Notice
        fields = [
            'id', 'source', 'source_label',
            'department', 'department_display',
            'title', 'title_without_dept', 'summary',
            'published_at', 'end_date', 'url', 'tags',
            'match_score',
        ]

    def get_summary(self, obj) -> str:
        ai_result = getattr(obj, 'ai_result', None)
        return ai_result.summary if ai_result else ''


class NoticeDetailSerializer(_NoticeBaseSerializerMixin, serializers.ModelSerializer):
    """상세 응답 — 본문 + AI 카드 포함."""

    source_label = serializers.CharField(source='get_source_display', read_only=True)
    department_display = serializers.SerializerMethodField()
    title_without_dept = serializers.SerializerMethodField()
    ai_result = NoticeAIResultSerializer(
        read_only=True, allow_null=True,
        help_text='처리 결과가 없으면 null. 변경된 본문의 재처리 대기 중에는 pending이며 기존 요약과 카드를 숨긴다.',
    )

    class Meta:
        model = Notice
        fields = [
            'id', 'source', 'source_label',
            'department', 'department_display',
            'title', 'title_without_dept',
            'content', 'extracted_content',
            'image_urls', 'url', 'published_at', 'end_date',
            'tags', 'ai_result',
        ]
