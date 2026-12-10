"""AI 파이프라인 단위 테스트 (OpenAI 호출은 모두 mock)."""
from datetime import datetime
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from notices.ai import pipeline, processor
from notices.ai.client import AIClientError, AIResponseParseError
from notices.crawlers.base import CrawledNotice
from notices.crawlers.mju_board import MjuAcademicNoticeCrawler
from notices.models import Notice, NoticeAIResult
from notices.serializers import NoticeDetailSerializer


# 30자 이상 (MIN_EFFECTIVE_CONTENT_LENGTH 통과용)
DEFAULT_TEST_CONTENT = '테스트용 공지 본문임. 충분히 길어서 LLM 호출이 진행되어야 한다는 것을 보장.'


def make_notice(content=DEFAULT_TEST_CONTENT, title='제목', source='academic') -> Notice:
    return Notice.objects.create(
        source=source,
        title=title,
        content=content,
        url=f'https://www.mju.ac.kr/test/{title}',
        published_at=timezone.now(),
    )


# --- pipeline 단계별 ---

class TruncateTests(TestCase):
    @override_settings(OPENAI_NOTICE_CONTENT_MAX_CHARS=10)
    def test_제한_초과시_앞부분만(self):
        self.assertEqual(pipeline.truncate_content('1234567890ABC'), '1234567890')

    @override_settings(OPENAI_NOTICE_CONTENT_MAX_CHARS=100)
    def test_제한_이하면_그대로(self):
        self.assertEqual(pipeline.truncate_content('짧은 본문'), '짧은 본문')


class ClassifyTests(TestCase):
    def test_정상_분류(self):
        with patch.object(pipeline, 'call_json', return_value={'type': '행동형'}):
            self.assertEqual(pipeline.classify('본문'), '행동형')

    def test_유효하지_않은_타입은_에러(self):
        with patch.object(pipeline, 'call_json', return_value={'type': '기타'}):
            with self.assertRaises(AIResponseParseError):
                pipeline.classify('본문')

    def test_type_키_없으면_에러(self):
        with patch.object(pipeline, 'call_json', return_value={}):
            with self.assertRaises(AIResponseParseError):
                pipeline.classify('본문')


class SummarizeTests(TestCase):
    def test_정상_요약(self):
        with patch.object(pipeline, 'call_text', return_value='수강신청 정정 기간 안내임.'):
            self.assertEqual(pipeline.summarize('본문'), '수강신청 정정 기간 안내임.')

    def test_빈_응답은_에러(self):
        with patch.object(pipeline, 'call_text', return_value=''):
            with self.assertRaises(AIResponseParseError):
                pipeline.summarize('본문')


class BuildCardsTests(TestCase):
    VALID = {
        'cards': [
            {'title': '🚨 지금 해야 할 행동', 'items': ['MSI 접속', '확인 필요']},
            {'title': '📞 문의', 'items': ['교학팀 02-XXX-XXXX']},
        ]
    }

    def test_정상_카드_파싱(self):
        with patch.object(pipeline, 'call_json', return_value=self.VALID):
            cards = pipeline.build_cards('본문', '행동형')
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]['title'], '🚨 지금 해야 할 행동')
        self.assertEqual(cards[0]['items'], ['MSI 접속', '확인 필요'])

    def test_정보형도_같은_검증(self):
        with patch.object(pipeline, 'call_json', return_value=self.VALID):
            cards = pipeline.build_cards('본문', '정보형')
        self.assertEqual(len(cards), 2)

    def test_유형이_잘못되면_ValueError(self):
        with self.assertRaises(ValueError):
            pipeline.build_cards('본문', '기타')

    def test_cards_누락은_에러(self):
        with patch.object(pipeline, 'call_json', return_value={}):
            with self.assertRaises(AIResponseParseError):
                pipeline.build_cards('본문', '행동형')

    def test_items_타입_불일치는_에러(self):
        bad = {'cards': [{'title': 'T', 'items': [1, 2]}]}
        with patch.object(pipeline, 'call_json', return_value=bad):
            with self.assertRaises(AIResponseParseError):
                pipeline.build_cards('본문', '행동형')

    def test_빈_cards_배열은_에러(self):
        with patch.object(pipeline, 'call_json', return_value={'cards': []}):
            with self.assertRaises(AIResponseParseError):
                pipeline.build_cards('본문', '행동형')


# --- Stage 4 (키워드 추출) — pipeline 단위 ---

class ExtractTagsTests(TestCase):
    """spec 9.1.6 — pipeline.extract_tags 단위."""

    def test_정상_추출(self):
        with patch.object(pipeline, 'call_json',
                          return_value={'tags': ['IT/개발', '해커톤']}):
            tags = pipeline.extract_tags('본문')
        self.assertEqual(tags, ['IT/개발', '해커톤'])

    def test_빈_list_허용(self):
        # 매칭 가능 키워드 없는 공지는 정상적으로 빈 list 반환 가능
        with patch.object(pipeline, 'call_json', return_value={'tags': []}):
            tags = pipeline.extract_tags('본문')
        self.assertEqual(tags, [])

    def test_중복_제거_대소문자_무관(self):
        with patch.object(pipeline, 'call_json', return_value={
            'tags': ['IT/개발', 'it/개발', '해커톤']
        }):
            tags = pipeline.extract_tags('본문')
        self.assertEqual(tags, ['IT/개발', '해커톤'])

    def test_빈_문자열_str_아닌값_제외_및_trim(self):
        with patch.object(pipeline, 'call_json', return_value={
            'tags': ['', '  ', 'ok', 123, None, '  good  ']
        }):
            tags = pipeline.extract_tags('본문')
        self.assertEqual(tags, ['ok', 'good'])

    def test_MAX_TAGS_초과는_절단(self):
        with patch.object(pipeline, 'call_json', return_value={
            'tags': [f't{i}' for i in range(20)]
        }):
            tags = pipeline.extract_tags('본문')
        self.assertEqual(len(tags), pipeline.MAX_TAGS)

    def test_tags가_list_아니면_에러(self):
        with patch.object(pipeline, 'call_json',
                          return_value={'tags': 'not a list'}):
            with self.assertRaises(AIResponseParseError):
                pipeline.extract_tags('본문')

    def test_tags_키_없으면_에러(self):
        with patch.object(pipeline, 'call_json',
                          return_value={'wrong_key': []}):
            with self.assertRaises(AIResponseParseError):
                pipeline.extract_tags('본문')


# --- processor (오케스트레이션) ---

class ProcessNoticeFlowTests(TestCase):
    """Notice 1건 → 전체 파이프라인 흐름 검증."""

    def setUp(self):
        self.notice = make_notice()
        # Stage 4(extract_tags)는 본 클래스 전 테스트가 거쳐가므로 setUp에서 기본 mock.
        # Stage 4 동작 자체 검증은 ProcessNoticeStage4Tests에서 별도.
        self._tags_patcher = patch.object(
            pipeline, 'extract_tags', return_value=['IT/개발', '해커톤']
        )
        self._tags_patcher.start()
        self.addCleanup(self._tags_patcher.stop)

    def _patch_pipeline(self, *, classify='행동형',
                       summarize='요약임.',
                       cards=None):
        cards = cards or [{'title': 'T', 'items': ['x']}]
        return (
            patch.object(pipeline, 'classify', return_value=classify),
            patch.object(pipeline, 'summarize', return_value=summarize),
            patch.object(pipeline, 'build_cards', return_value=cards),
        )

    def test_3단계_모두_성공(self):
        c, s, b = self._patch_pipeline()
        with c, s, b:
            result, action = processor.process_notice(self.notice)

        self.assertEqual(action, 'processed')
        self.assertEqual(result.status, 'success')
        self.assertEqual(result.notice_type, '행동형')
        self.assertEqual(result.summary, '요약임.')
        self.assertEqual(result.cards, [{'title': 'T', 'items': ['x']}])
        # Stage 4까지 성공 — last_stage='extract_tags' (spec 9.1.6)
        self.assertEqual(result.last_stage, 'extract_tags')
        self.notice.refresh_from_db()
        self.assertEqual(self.notice.tags, ['IT/개발', '해커톤'])
        self.assertNotEqual(result.content_hash, '')

    def test_재실행시_skipped(self):
        c, s, b = self._patch_pipeline()
        with c, s, b:
            processor.process_notice(self.notice)

        # 두 번째 실행 — pipeline이 호출되면 안 됨
        with patch.object(pipeline, 'classify') as c2, \
             patch.object(pipeline, 'summarize') as s2, \
             patch.object(pipeline, 'build_cards') as b2:
            result, action = processor.process_notice(self.notice)

        self.assertEqual(action, 'skipped')
        self.assertEqual(result.status, 'success')
        c2.assert_not_called()
        s2.assert_not_called()
        b2.assert_not_called()

    def test_본문_변경되면_재처리(self):
        c1, s1, b1 = self._patch_pipeline(classify='행동형', summarize='요약1')
        with c1, s1, b1:
            processor.process_notice(self.notice)

        # 본문 변경 (empty_content 가드 통과하도록 충분히 긴 본문)
        self.notice.content = '완전히 다른 본문임. 충분히 길어서 LLM 호출이 진행되어야 함.'
        self.notice.save()

        c2, s2, b2 = self._patch_pipeline(classify='정보형', summarize='요약2')
        with c2, s2, b2:
            result, action = processor.process_notice(self.notice)

        self.assertEqual(action, 'processed')
        self.assertEqual(result.notice_type, '정보형')
        self.assertEqual(result.summary, '요약2')

    def test_force는_무조건_재처리(self):
        c1, s1, b1 = self._patch_pipeline(summarize='요약1')
        with c1, s1, b1:
            processor.process_notice(self.notice)

        c2, s2, b2 = self._patch_pipeline(summarize='요약2')
        with c2, s2, b2:
            result, action = processor.process_notice(self.notice, force=True)

        self.assertEqual(action, 'processed')
        self.assertEqual(result.summary, '요약2')


class RecrawlRefreshTests(TestCase):
    def setUp(self):
        self.notice = make_notice()
        self.notice.tags = ['장학금']
        self.notice.save(update_fields=['tags'])
        self.result = NoticeAIResult.objects.create(
            notice=self.notice, status='success', last_stage='extract_tags',
            content_hash=processor.compute_content_hash(self.notice.content),
            notice_type='정보형', summary='마감 10일', cards=[{'title': '마감', 'items': ['10일']}],
        )
        self.crawler = MjuAcademicNoticeCrawler()

    def recrawl(self, content):
        source = CrawledNotice(
            source=self.notice.source, url=self.notice.url, title=self.notice.title,
            published_at=self.notice.published_at, content=content,
        )
        self.assertEqual(self.crawler.save([source]).updated, 1)
        self.notice.refresh_from_db()

    def test_동일_본문은_태그와_AI결과_보존(self):
        self.recrawl(self.notice.content)
        self.assertEqual(self.notice.tags, ['장학금'])
        self.assertFalse(processor.get_pending_notices().exists())
        self.assertEqual(self.notice.ai_result.summary, '마감 10일')

    def test_변경된_본문은_기존_태그를_유지하고_실패한_단계만_재시도(self):
        self.notice.extracted_content = '예전 이미지 추출 결과'
        self.notice.save(update_fields=['extracted_content'])
        revised = DEFAULT_TEST_CONTENT + ' 마감일은 17일입니다.'
        self.recrawl(revised)
        self.assertEqual(self.notice.effective_content, revised)
        detail = NoticeDetailSerializer(self.notice).data
        self.assertEqual(detail['ai_result']['status'], 'pending')
        self.assertEqual(detail['ai_result']['cards'], [])
        self.assertEqual(detail['ai_result']['summary'], '')

        cards = [{'title': '마감', 'items': ['17일']}]
        with patch.object(pipeline, 'summarize', return_value='마감 17일') as summarize, \
             patch.object(pipeline, 'classify') as classify, \
             patch.object(pipeline, 'extract_tags') as extract_tags, \
             patch.object(pipeline, 'build_cards', side_effect=[AIClientError('retry'), cards]) as build:
            self.assertEqual(processor.process_notices(processor.get_pending_notices()).failed, 1)
            self.notice.refresh_from_db()
            self.assertEqual(NoticeDetailSerializer(self.notice).data['ai_result']['summary'], '')
            self.assertEqual(processor.process_notices(processor.get_pending_notices()).success, 1)
            summarize.assert_called_once_with(revised)
            self.assertEqual(build.call_count, 2)
            classify.assert_not_called()
            extract_tags.assert_not_called()

        self.notice.refresh_from_db()
        self.assertEqual(self.notice.tags, ['장학금'])
        self.assertEqual(self.notice.ai_result.summary, '마감 17일')
        self.assertEqual(self.notice.ai_result.cards, cards)
        self.assertFalse(processor.get_pending_notices().exists())

    def test_빈_태그도_보존하고_처리중_새_본문이_오면_오래된_결과를_폐기(self):
        self.notice.tags = []
        self.notice.save(update_fields=['tags'])
        self.recrawl(DEFAULT_TEST_CONTENT + ' 변경 1')

        def newer_revision(_):
            self.recrawl(DEFAULT_TEST_CONTENT + ' 변경 2')
            return '오래된 결과'

        with patch.object(pipeline, 'summarize', side_effect=newer_revision):
            self.assertEqual(processor.process_notices(processor.get_pending_notices()).skipped, 1)
        self.result.refresh_from_db()
        self.assertEqual(self.result.status, 'pending')
        self.assertEqual(self.result.summary, '')
        with patch.object(pipeline, 'summarize', return_value='최신 요약'), \
             patch.object(pipeline, 'build_cards', return_value=[{'title': 'T', 'items': ['x']}]), \
             patch.object(pipeline, 'extract_tags') as extract:
            self.assertEqual(processor.process_notices(processor.get_pending_notices()).success, 1)
            extract.assert_not_called()


class ProcessNoticeStage4Tests(TestCase):
    """Stage 4(키워드 추출) 통합 — Notice.tags 저장, graceful 실패, 자동 재시도 (spec 9.1.6)."""

    def setUp(self):
        self.notice = make_notice()

    def _patch_123(self):
        """Stage 1-3 mock — Stage 4만 테스트별로 별도 mock."""
        return (
            patch.object(pipeline, 'summarize', return_value='요약임.'),
            patch.object(pipeline, 'classify', return_value='행동형'),
            patch.object(pipeline, 'build_cards',
                         return_value=[{'title': 'T', 'items': ['x']}]),
        )

    def test_정상_tags_저장(self):
        s, c, b = self._patch_123()
        with s, c, b, patch.object(
            pipeline, 'extract_tags', return_value=['IT/개발', '해커톤']
        ):
            result, action = processor.process_notice(self.notice)

        self.notice.refresh_from_db()
        self.assertEqual(self.notice.tags, ['IT/개발', '해커톤'])
        self.assertEqual(result.last_stage, 'extract_tags')
        self.assertEqual(result.status, 'success')
        self.assertEqual(action, 'processed')

    def test_stage4_실패는_graceful_status_success_유지(self):
        s, c, b = self._patch_123()
        with s, c, b, patch.object(
            pipeline, 'extract_tags', side_effect=AIClientError('rate limit')
        ):
            result, action = processor.process_notice(self.notice)

        self.notice.refresh_from_db()
        self.assertEqual(self.notice.tags, [])
        # Stage 4 실패 — last_stage는 build_cards에 머무름
        self.assertEqual(result.last_stage, 'build_cards')
        # status는 success 유지 (graceful)
        self.assertEqual(result.status, 'success')
        self.assertEqual(action, 'processed')

    def test_stage4_실패_공지는_다음_cron에서_stage4만_재시도(self):
        # 1차: Stage 4 실패 → status='success', last_stage='build_cards'
        s, c, b = self._patch_123()
        with s, c, b, patch.object(
            pipeline, 'extract_tags', side_effect=AIClientError('rate limit')
        ):
            processor.process_notice(self.notice)

        # get_pending_notices 에서 재시도 대상으로 잡혀야 함
        pending_ids = set(
            processor.get_pending_notices().values_list('id', flat=True)
        )
        self.assertIn(self.notice.id, pending_ids)

        # 2차: Stage 1-3는 결과 보존되어 skip, Stage 4만 재호출
        with patch.object(pipeline, 'summarize') as s2, \
             patch.object(pipeline, 'classify') as c2, \
             patch.object(pipeline, 'build_cards') as b2, \
             patch.object(pipeline, 'extract_tags', return_value=['해커톤']) as e2:
            result, action = processor.process_notice(self.notice)

        s2.assert_not_called()
        c2.assert_not_called()
        b2.assert_not_called()
        e2.assert_called_once()

        self.notice.refresh_from_db()
        self.assertEqual(self.notice.tags, ['해커톤'])
        self.assertEqual(result.last_stage, 'extract_tags')
        self.assertEqual(action, 'processed')

    def test_stage4_완료_공지는_재실행시_skipped(self):
        # 1차: 전 단계 완전 성공
        s, c, b = self._patch_123()
        with s, c, b, patch.object(
            pipeline, 'extract_tags', return_value=['IT/개발']
        ):
            processor.process_notice(self.notice)

        # 2차: status=success AND last_stage=extract_tags → skipped, 어떤 stage도 미호출
        with patch.object(pipeline, 'extract_tags') as e2:
            result, action = processor.process_notice(self.notice)

        self.assertEqual(action, 'skipped')
        e2.assert_not_called()

    def test_get_pending_notices_stage4_미완_포함(self):
        """status=success여도 last_stage가 extract_tags 아니면 pending에 포함."""
        # Stage 3까지만 성공한 상태 시뮬레이션
        NoticeAIResult.objects.create(
            notice=self.notice,
            status='success',
            last_stage='build_cards',
            content_hash=processor.compute_content_hash(self.notice.content),
        )
        ids = set(processor.get_pending_notices().values_list('id', flat=True))
        self.assertIn(self.notice.id, ids)

    def test_get_pending_notices_stage4_완료_제외(self):
        """status=success AND last_stage=extract_tags 면 제외."""
        NoticeAIResult.objects.create(
            notice=self.notice,
            status='success',
            last_stage='extract_tags',
            content_hash=processor.compute_content_hash(self.notice.content),
        )
        ids = set(processor.get_pending_notices().values_list('id', flat=True))
        self.assertNotIn(self.notice.id, ids)


class PartialFailureRecoveryTests(TestCase):
    """단계별 부분 실패 후 다음 실행에서 이어서 처리되는지."""

    def setUp(self):
        self.notice = make_notice()
        # Stage 4 기본 mock (이 클래스는 Stage 1-3 부분 실패 검증이라 4 단계 영향 회피)
        self._tags_patcher = patch.object(
            pipeline, 'extract_tags', return_value=['IT/개발']
        )
        self._tags_patcher.start()
        self.addCleanup(self._tags_patcher.stop)

    def test_stage3_실패시_다음실행에서_stage3만_재시도(self):
        # 1차: summarize, classify 성공 → build_cards 실패
        with patch.object(pipeline, 'classify', return_value='행동형') as c1, \
             patch.object(pipeline, 'summarize', return_value='요약임.') as s1, \
             patch.object(pipeline, 'build_cards', side_effect=AIClientError('API down')) as b1:
            result, action = processor.process_notice(self.notice)

        self.assertEqual(action, 'failed')
        self.assertEqual(result.status, 'failed')
        self.assertEqual(result.notice_type, '행동형')
        self.assertEqual(result.summary, '요약임.')
        self.assertEqual(result.cards, [])
        # spec 9.1.1 순서: 요약(1) → 분류(2) → 카드(3) — 카드 실패 시 직전 성공 단계는 분류
        self.assertEqual(result.last_stage, 'classify')
        self.assertEqual(result.retry_count, 1)
        c1.assert_called_once()
        s1.assert_called_once()
        b1.assert_called_once()

        # 2차: build_cards만 다시 호출돼야 함
        with patch.object(pipeline, 'classify') as c2, \
             patch.object(pipeline, 'summarize') as s2, \
             patch.object(pipeline, 'build_cards', return_value=[{'title': 'T', 'items': ['x']}]) as b2:
            result2, action2 = processor.process_notice(self.notice)

        self.assertEqual(action2, 'processed')
        self.assertEqual(result2.status, 'success')
        c2.assert_not_called()
        s2.assert_not_called()
        b2.assert_called_once()

    def test_stage1_실패시_재시도카운트_증가(self):
        # spec 9.1.1 순서: Stage 1 = 요약(summarize)
        with patch.object(pipeline, 'summarize', side_effect=AIClientError('boom')):
            r1, _ = processor.process_notice(self.notice)
            self.assertEqual(r1.retry_count, 1)

        with patch.object(pipeline, 'summarize', side_effect=AIClientError('boom')):
            r2, _ = processor.process_notice(self.notice)
            self.assertEqual(r2.retry_count, 2)


class GetPendingNoticesTests(TestCase):
    def setUp(self):
        self.n1 = make_notice(title='n1', source='academic')
        self.n2 = make_notice(title='n2', source='general')
        self.n3 = make_notice(title='n3', source='academic')

    def test_AI결과없는_공지는_pending(self):
        qs = processor.get_pending_notices()
        ids = set(qs.values_list('id', flat=True))
        self.assertEqual(ids, {self.n1.id, self.n2.id, self.n3.id})

    def test_success는_제외(self):
        # status=success AND last_stage=extract_tags 면 완전 종료 (spec 9.1.6)
        NoticeAIResult.objects.create(
            notice=self.n1, status='success', last_stage='extract_tags',
        )
        qs = processor.get_pending_notices()
        ids = set(qs.values_list('id', flat=True))
        self.assertNotIn(self.n1.id, ids)

    def test_failed는_포함(self):
        NoticeAIResult.objects.create(notice=self.n1, status='failed')
        qs = processor.get_pending_notices()
        self.assertIn(self.n1.id, qs.values_list('id', flat=True))

    def test_source_필터(self):
        qs = processor.get_pending_notices(sources=['general'])
        self.assertEqual(set(qs.values_list('id', flat=True)), {self.n2.id})

    def test_ids_필터(self):
        qs = processor.get_pending_notices(ids=[self.n1.id])
        self.assertEqual(set(qs.values_list('id', flat=True)), {self.n1.id})

    def test_reprocess는_success도_포함(self):
        NoticeAIResult.objects.create(notice=self.n1, status='success')
        qs = processor.get_pending_notices(reprocess=True)
        self.assertIn(self.n1.id, qs.values_list('id', flat=True))


class ProcessNoticesAggregateTests(TestCase):
    """여러 Notice 처리 집계 카운트."""

    def setUp(self):
        self._tags_patcher = patch.object(
            pipeline, 'extract_tags', return_value=['IT/개발']
        )
        self._tags_patcher.start()
        self.addCleanup(self._tags_patcher.stop)

    def test_success_skipped_failed_정확히_집계(self):
        n_ok = make_notice(title='ok')
        n_skip = make_notice(title='skip')
        n_fail = make_notice(title='fail')

        # n_skip은 미리 success(Stage 4까지 완료)로 만들어둠
        NoticeAIResult.objects.create(
            notice=n_skip,
            status='success',
            last_stage='extract_tags',
            content_hash=processor.compute_content_hash(n_skip.content),
        )

        def fake_classify(content):
            if '본문' in content and 'fail' not in content:
                # n_ok 본문은 그냥 '본문', n_fail도 '본문' — 구분 위해 title을 본문에 세팅 못함
                # 대신 mock side_effect 시퀀스로 처리
                pass
            return '행동형'

        # 좀 더 단순하게: 전체 mock 후 ID로 분기
        original_classify = pipeline.classify

        def routed_classify(content):
            # content 자체가 모두 같으므로 "어떤 notice를 처리 중인지" 알 방법이 없음.
            # 대신 호출 순서대로 결과/예외 반환 (n_ok가 먼저, n_fail이 다음)
            calls.append('c')
            if len(calls) == 1:
                return '행동형'
            raise AIClientError('boom on second')

        calls: list[str] = []
        with patch.object(pipeline, 'classify', side_effect=routed_classify), \
             patch.object(pipeline, 'summarize', return_value='요약'), \
             patch.object(pipeline, 'build_cards', return_value=[{'title': 'T', 'items': ['x']}]):
            qs = processor.get_pending_notices()
            # 정렬을 결정적으로: n_ok가 더 최신(나중에 생성됐으므로 published_at 동일하지만 id 큼)
            # qs는 -published_at, id 정렬이라 동일한 published_at에서는 작은 id가 먼저 → 순서 보장 필요
            notices = list(qs)
            result = processor.process_notices(notices)

        self.assertEqual(result.success + result.failed, 2)
        # n_skip은 미리 success였고, content_hash 일치하므로 skipped
        self.assertEqual(result.skipped, 0)  # qs에 안 잡혀서 skipped로도 안 카운트
        # 위 케이스가 좀 헷갈리니 별도로 skipped만 전용 테스트:

    def test_skipped_카운트(self):
        n = make_notice()
        NoticeAIResult.objects.create(
            notice=n,
            status='success',
            last_stage='extract_tags',  # Stage 4까지 완료된 상태
            content_hash=processor.compute_content_hash(n.content),
        )
        # reprocess로 강제 포함시킨 뒤 force=False면 skipped 처리됨
        qs = processor.get_pending_notices(reprocess=True)
        with patch.object(pipeline, 'classify') as c, \
             patch.object(pipeline, 'summarize') as s, \
             patch.object(pipeline, 'build_cards') as b:
            result = processor.process_notices(qs, force=False)

        self.assertEqual(result.skipped, 1)
        c.assert_not_called()
        s.assert_not_called()
        b.assert_not_called()
