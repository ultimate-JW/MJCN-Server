import hashlib

from django.db import models
from django.utils import timezone


def compute_content_hash(content: str) -> str:
    return hashlib.sha256((content or '').encode('utf-8')).hexdigest()


class Notice(models.Model):
    SOURCE_CHOICES = [
        ('academic', '학사공지'),
        ('general', '일반공지'),
        ('event', '행사공지'),
        ('scholarship', '장학공지'),
        ('overseas', '해외공지'),
        ('student_activity', '학생활동공지'),
        ('career', '진로/취업/창업'),
        ('contest', '공모전공지'),
        ('opentalk', '오픈톡'),
    ]

    source = models.CharField(max_length=30, choices=SOURCE_CHOICES)
    # 게시 부서명 (spec 4.4) — 제목 앞 [부서명] 접두사를 정규식으로 분리 추출.
    # 패턴 없으면 빈 문자열. 모든 source에 동일 적용.
    department = models.CharField(max_length=100, blank=True, default='')
    title = models.CharField(max_length=300)
    content = models.TextField(blank=True, default='')
    # VLM 전처리(spec 9.1.6) 결과 저장. 본문이 이미지로만 구성된 공지에 대해
    # gpt-4o-mini Vision으로 추출한 텍스트.
    extracted_content = models.TextField(blank=True, default='')
    # 본문(div.artclView) 내 이미지 URL 절대경로 배열. VLM 입력용.
    image_urls = models.JSONField(default=list, blank=True)
    url = models.URLField(max_length=500)
    published_at = models.DateTimeField()
    end_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    tags = models.JSONField(default=list, blank=True)

    @property
    def effective_content(self) -> str:
        """AI 파이프라인 입력용 본문 (extracted_content 있으면 우선 사용)."""
        return self.extracted_content or self.content

    class Meta:
        db_table = 'notices_notice'
        ordering = ['-published_at']
        # 동일 출처 + 동일 URL은 동일 공지로 간주 → 크롤링 재실행 시 upsert 키
        unique_together = ('source', 'url')
        indexes = [
            models.Index(fields=['source', '-published_at']),
            models.Index(fields=['-published_at']),
        ]

    def __str__(self):
        return f"[{self.get_source_display()}] {self.title}"


class NoticeAIResult(models.Model):
    """공지사항 AI 처리 결과 (spec 9.1.1).

    Notice 1:1로 매칭. 3단계 파이프라인의 각 결과와 처리 상태를 보관.
    Notice 모델과 분리해 재처리·실패 추적·LLM 모델 버전 관리를 단순화.
    """

    NOTICE_TYPE_CHOICES = [
        ('정보형', '정보형'),
        ('행동형', '행동형'),
    ]

    STATUS_CHOICES = [
        ('pending', '대기'),
        ('processing', '처리중'),
        ('success', '성공'),
        ('failed', '실패'),
        # 본문 텍스트도 없고 추출 가능한 이미지도 없어 처리 불가능한 공지
        # (예: 첨부파일만 있는 공지). 매일 cron 재시도 비용 누적 방지.
        ('empty_content', '본문 없음'),
    ]

    STAGE_CHOICES = [
        ('summarize', '요약'),
        ('classify', '유형 분류'),
        ('build_cards', '카드 구조화'),
        ('extract_tags', '키워드 추출'),
    ]

    notice = models.OneToOneField(
        Notice, on_delete=models.CASCADE, related_name='ai_result'
    )

    # Stage 1: 분류
    notice_type = models.CharField(
        max_length=10, choices=NOTICE_TYPE_CHOICES, blank=True, default=''
    )

    # Stage 2: 요약 (spec 9.1.3 - 100자 이내)
    summary = models.CharField(max_length=200, blank=True, default='')

    # Stage 3: 카드 구조화 (spec 9.1.4 / 9.1.5)
    # [{"title": "📌 등록 기간", "items": ["...", "..."]}, ...]
    cards = models.JSONField(default=list, blank=True)

    # 처리 상태 추적
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='pending'
    )
    last_stage = models.CharField(
        max_length=20, choices=STAGE_CHOICES, blank=True, default=''
    )
    error_message = models.TextField(blank=True, default='')
    retry_count = models.IntegerField(default=0)

    # 멱등성 / 재처리 트리거
    content_hash = models.CharField(max_length=64, blank=True, default='')
    model_name = models.CharField(max_length=50, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'notices_ai_result'
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['-updated_at']),
        ]

    @classmethod
    def queue_changed_content(cls, notice, *, input_changed):
        """본문 저장 트랜잭션 안에서 호출한다. 이미 완료된 태깅과 분류는 보존한다."""
        digest = compute_content_hash(notice.effective_content)
        stale = cls.objects.filter(notice=notice).exclude(content_hash=digest)
        if not input_changed:
            # 해시가 없는 기존 성공 결과는 이번 수집에서 원본이 실제 바뀔 때 갱신한다.
            stale = stale.exclude(content_hash='')
        stale.update(
            status='pending', content_hash=digest, summary='', cards=[], error_message='',
            last_stage=('extract_tags' if notice.tags else models.Case(
                models.When(status='success', then=models.Value('extract_tags')),
                default=models.F('last_stage'),
            )),
            updated_at=timezone.now(),
        )

    def __str__(self):
        return f"AI[{self.status}] {self.notice_id}"
