"""공지 AI 처리 오케스트레이터 (spec 9.1.1).

Notice 1건을 받아 3단계 파이프라인을 순차 실행한다.
- 각 단계 성공 즉시 NoticeAIResult를 DB에 저장 → 다음 실행 시 이어서 처리
- 본문(content) 변경은 sha256 해시로 감지 → 처음부터 재처리
- 단계별 실패는 즉시 status='failed'로 기록 후 다음 Notice로 진행 (격리)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from notices.models import Notice, NoticeAIResult, compute_content_hash

from . import pipeline
from .client import AIClientError

logger = logging.getLogger(__name__)

# 본문 텍스트가 이 길이 미만이면 의미 있는 LLM 처리 불가능
# → 'empty_content' 상태로 마킹하고 LLM 호출 건너뜀.
# (VLM 전처리도 image_urls가 있어야 가능하므로 그쪽도 적용 안 됨)
MIN_EFFECTIVE_CONTENT_LENGTH = 30


@dataclass
class ProcessResult:
    """파이프라인 실행 집계."""
    success: int = 0
    failed: int = 0
    skipped: int = 0  # 이미 success + content 변경 없음

    @property
    def total(self) -> int:
        return self.success + self.failed + self.skipped


@transaction.atomic
def _prepare_notice(notice: Notice, force: bool):
    # 목록을 읽은 뒤 크롤러가 원본을 수정했을 수 있다.
    notice.refresh_from_db(from_queryset=Notice.objects.select_for_update())
    result, _ = NoticeAIResult.objects.get_or_create(notice=notice)

    # AI 입력은 extracted_content 우선 (spec 9.1.5 VLM 전처리 결과).
    effective_content = notice.effective_content
    current_hash = compute_content_hash(effective_content)
    needs_reprocess = (
        force
        or result.status not in ('success', 'empty_content')
        or result.content_hash != current_hash
        # Stage 4(키워드 추출) 미완 — graceful 실패로 status=success지만 tags 없음 → 재시도 (spec 9.1.6)
        or (result.status == 'success' and result.last_stage != 'extract_tags')
    )
    if not needs_reprocess:
        return result, 'skipped'

    # LLM 호출 전 가드: 본문이 너무 짧으면 LLM 호출 안 함.
    # VLM 전처리(process_notice_images)가 나중에 image_urls를 채워주거나
    # 본문이 갱신되면 content_hash 변경으로 자연스럽게 재처리됨.
    if len(effective_content.strip()) < MIN_EFFECTIVE_CONTENT_LENGTH:
        result.status = 'empty_content'
        result.content_hash = current_hash
        result.error_message = (
            f'effective_content 길이 부족 ({len(effective_content.strip())}자)'
        )
        result.save(update_fields=[
            'status', 'content_hash', 'error_message', 'updated_at',
        ])
        return result, 'skipped'

    # 본문이 바뀌었거나 force면 처음부터 다시
    if force or result.content_hash != current_hash:
        result.notice_type = ''
        result.summary = ''
        result.cards = []
        if force or result.last_stage != 'extract_tags':
            result.last_stage = ''

    result.status = 'processing'
    result.error_message = ''
    result.content_hash = current_hash
    result.model_name = settings.OPENAI_MODEL
    result.save(update_fields=[
        'status', 'error_message', 'content_hash', 'model_name',
        'notice_type', 'summary', 'cards', 'last_stage', 'updated_at',
    ])

    return result, 'processing'


class _Superseded(Exception):
    """재수집 또는 다른 작업자가 이 처리 시도의 체크포인트를 교체했다."""


def _checkpoint(result, **fields):
    now = timezone.now()
    updated = NoticeAIResult.objects.filter(
        pk=result.pk, updated_at=result.updated_at, content_hash=result.content_hash,
    ).update(**fields, updated_at=now)
    if not updated:
        raise _Superseded
    result.updated_at = now
    for key, value in fields.items():
        setattr(result, key, value)


def process_notice(notice: Notice, *, force: bool = False) -> tuple[NoticeAIResult, str]:
    result, action = _prepare_notice(notice, force)
    if action == 'skipped':
        return result, action
    try:
        return _run_stages(notice, result)
    except _Superseded:
        result.refresh_from_db()
        return result, 'skipped'


def _run_stages(notice, result):
    effective_content = notice.effective_content
    # 완료된 태깅은 빈 배열도 유효하다. 본문 재처리·재시도 중에도 완료 표시를 유지한다.
    tags_complete = result.last_stage == 'extract_tags'

    def save_stage(stage, **fields):
        if not tags_complete:
            fields['last_stage'] = stage
        _checkpoint(result, **fields)

    try:
        # Stage 1: 요약 (이미 결과 있으면 skip)
        if not result.summary:
            save_stage('summarize', summary=pipeline.summarize(effective_content))

        # Stage 2: 분류
        if not result.notice_type:
            save_stage('classify', notice_type=pipeline.classify(effective_content))

        # Stage 3: 카드 구조화
        if not result.cards:
            save_stage('build_cards', cards=pipeline.build_cards(effective_content, result.notice_type))

        # Stage 4: 키워드 추출 → Notice.tags 저장 (spec 9.1.6)
        # graceful 처리 — 실패해도 NoticeAIResult.status는 success 유지하고
        # Notice.tags는 빈 채로 둠. last_stage='extract_tags' 마킹은 성공 시에만.
        if not tags_complete:
            try:
                tags = pipeline.extract_tags(effective_content)
                with transaction.atomic():
                    Notice.objects.select_for_update().get(pk=notice.pk)
                    _checkpoint(result, last_stage='extract_tags')
                    notice.tags = tags
                    notice.save(update_fields=['tags'])
            except (AIClientError, ValueError) as e:
                logger.warning(
                    '[AI:%s] Stage 4(키워드 추출) 실패 (graceful — tags 빈 채로 유지): %s',
                    notice.id, e,
                )

        _checkpoint(result, status='success')
        logger.info('[AI:%s] 처리 성공 (last_stage=%s)',
                    notice.id, result.last_stage)
        return result, 'processed'

    except (AIClientError, ValueError) as e:
        _checkpoint(result, status='failed', error_message=str(e)[:1000],
                    retry_count=result.retry_count + 1)
        logger.warning(
            '[AI:%s] 처리 실패 (last_stage=%s, err=%s)',
            notice.id, result.last_stage, e,
        )
        return result, 'failed'


def process_notices(
    notices: Iterable[Notice], *, force: bool = False,
) -> ProcessResult:
    """여러 Notice를 순차 처리하면서 집계."""
    summary = ProcessResult()
    for notice in notices:
        try:
            _, action = process_notice(notice, force=force)
            if action == 'processed':
                summary.success += 1
            elif action == 'skipped':
                summary.skipped += 1
            else:
                summary.failed += 1
        except Exception:
            # 오케스트레이터 자체에 예상 못한 버그가 있어도 다음 항목 계속 진행
            logger.exception('[AI:%s] 처리 중 예외', notice.id)
            summary.failed += 1
    return summary


def get_pending_notices(
    *, sources: list[str] | None = None,
    ids: list[int] | None = None,
    limit: int | None = None,
    reprocess: bool = False,
):
    """처리 대상 Notice 쿼리셋 반환.

    기본 동작:
      - status가 success가 아닌 결과를 가진 Notice
      - AI 결과가 없는 Notice (ai_result OneToOne reverse가 없음)
      - 재수집·이미지 추출로 본문이 바뀌면 저장 시 pending으로 전환된다.
    """
    qs = Notice.objects.all()

    if ids:
        qs = qs.filter(id__in=ids)
    if sources:
        qs = qs.filter(source__in=sources)

    if reprocess:
        # 모든 Notice 대상
        pass
    else:
        # 다음 중 하나라도 해당하면 처리 대상:
        #  (a) ai_result가 아예 없음
        #  (b) status가 success/empty_content가 아님
        #  (c) status='success'이지만 last_stage != 'extract_tags' — Stage 4(spec 9.1.6) 미완
        qs = qs.filter(
            Q(ai_result__isnull=True)
            | ~Q(ai_result__status__in=['success', 'empty_content'])
            | (Q(ai_result__status='success') & ~Q(ai_result__last_stage='extract_tags'))
        )

    qs = qs.distinct().order_by('-published_at', 'id')
    if limit:
        qs = qs[:limit]
    return qs
