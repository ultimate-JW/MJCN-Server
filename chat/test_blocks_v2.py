"""B02 블록 v2 — 과목 선택 카드·대외활동 순위 카드·추천 질문 (chat-block-ui-design.md)."""
import json
from datetime import time
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from information.models import Information
from timetables.services.pipeline import recommend_timetables
from timetables.tests import _add_schedule, _make_course, _make_offering, _make_user

from .blocks import COURSE_SELECT_MAX, build_reply, course_select_message
from .models import ChatMessage, ChatRoom
from .services import _accumulate_refs, generate_assistant_reply
from .tests import _mock_text_response, _mock_tool_call_response, make_user, messages_url
from .tools import _search_information, dispatch_tool_call


COURSE_RESULT = {
    'target_year': 2026, 'target_semester': 2,
    'courses': [
        {
            'course_code': 'CS301', 'name': '알고리즘', 'category': '전공필수', 'credits': 3,
            'reasons': ['major_required', 'unknown_code', 'interest_match', 'grade_semester_match'],
            'offerings': [
                {'is_online': False, 'schedules': [
                    {'day_of_week': '월', 'start_time': '11:00:00'},
                    {'day_of_week': '수', 'start_time': '12:00:00'},
                ]},
                {'is_online': False, 'schedules': []},
            ],
        },
        {
            'course_code': 'GE100', 'name': '글쓰기', 'category': '공통교양', 'credits': 2,
            'reasons': [], 'offerings': [{'is_online': True, 'schedules': []}],
        },
        {'course_code': 'CS301', 'name': '알고리즘(중복)', 'offerings': []},
    ],
}


class CourseRefsTests(TestCase):
    def test_추천_과목은_course_ref로_적재되고_중복은_제외(self):
        refs, seen = [], set()
        _accumulate_refs('get_next_semester_courses', COURSE_RESULT, refs, seen)
        self.assertEqual(refs, [
            {
                'type': 'course', 'course_code': 'CS301', 'name': '알고리즘', 'category': '전공필수',
                'credits': 3, 'reasons': ['전공필수', '관심분야', '권장 학기'],
                'section_count': 2, 'schedule': '월 11:00 · 수 12:00', 'year': 2026, 'semester': 2,
            },
            {
                'type': 'course', 'course_code': 'GE100', 'name': '글쓰기', 'category': '공통교양',
                'credits': 2, 'reasons': [], 'section_count': 1, 'schedule': '사이버강의',
                'year': 2026, 'semester': 2,
            },
        ])

    def test_course_select_블록과_본문_fallback(self):
        refs, seen = [], set()
        _accumulate_refs('get_next_semester_courses', COURSE_RESULT, refs, seen)
        content, blocks = build_reply('{"markdown":"전공필수가 남았어요."}', refs)
        self.assertEqual([b['type'] for b in blocks], ['text', 'course_select'])
        card = blocks[1]
        self.assertEqual(card['max_select'], COURSE_SELECT_MAX)
        self.assertEqual(card['term'], {'year': 2026, 'semester': 2})
        self.assertEqual(card['items'][0]['reasons'], ['전공필수', '관심분야'])  # 태그 최대 2개
        self.assertEqual(card['items'][0]['credits'], 3)
        self.assertIn('알고리즘 (CS301)', content)  # 블록 미지원 클라이언트용
        self.assertEqual(
            course_select_message(card['items']),
            '알고리즘(CS301), 글쓰기(GE100) 과목으로 시간표 짜줘',
        )


class ContestListAndSuggestionsTests(TestCase):
    INFO = {
        'type': 'information', 'title': 'AI 공모전', 'url': 'https://wevity.com/a', 'id': 7,
        'organizer': '과기부', 'categories': ['공모전', 'AI'], 'end_date': '2026-12-30',
    }
    NOTICE = {'type': 'notice', 'title': '장학 공지', 'url': 'https://mju.ac.kr/n', 'id': 3}

    def test_대외활동은_순위_카드로_공지는_출처로(self):
        _, blocks = build_reply('{"markdown":"찾았어요."}', [self.INFO, self.NOTICE])
        self.assertEqual([b['type'] for b in blocks], ['text', 'contest_list', 'sources'])
        self.assertEqual(blocks[1]['items'], [{
            'rank': 1, 'title': 'AI 공모전', 'organizer': '과기부', 'categories': ['공모전', 'AI'],
            'end_date': '2026-12-30', 'url': 'https://wevity.com/a', 'id': 7,
        }])
        self.assertEqual(blocks[2]['items'], [{
            'tag': '교내', 'title': '장학 공지',
            'action': {'type': 'navigate', 'screen': 'news_detail', 'id': 3},
        }])

    def test_추천_질문은_중복_제거_후_최대_3개(self):
        raw = json.dumps({'markdown': '안내', 'suggestions': ['A?', 'A?', 'B?', '', 'C?', 'D?']})
        _, blocks = build_reply(raw, [])
        self.assertEqual(blocks[-1], {'type': 'suggestions', 'items': [
            {'label': 'A?', 'prompt': 'A?'}, {'label': 'B?', 'prompt': 'B?'}, {'label': 'C?', 'prompt': 'C?'},
        ]})

    def test_대외활동_검색_결과에_id와_주최가_포함(self):
        info = Information.objects.create(
            title='데이터 공모전', url='https://wevity.com/d', organizer='한국데이터원',
            categories=['공모전'], is_active=True,
        )
        result = _search_information({'query': '데이터 공모전'})
        self.assertEqual(result['results'][0]['id'], info.pk)
        self.assertEqual(result['results'][0]['organizer'], '한국데이터원')


class CourseSelectRoundTripTests(TestCase):
    """과목 추천 → 카드 저장 → referenced_items 에는 과목을 넣지 않음."""

    def setUp(self):
        self.user = make_user('blocks2@mju.ac.kr')
        self.room = ChatRoom.objects.create(user=self.user, title='수강')
        ChatMessage.objects.create(room=self.room, role='user', content='prev')
        ChatMessage.objects.create(room=self.room, role='assistant', content='prev_a')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    @patch('chat.tools._get_next_semester_courses', return_value=COURSE_RESULT)
    @patch('chat.services.get_client')
    def test_과목_추천_응답(self, mock_get_client, _courses):
        mock_get_client.return_value.chat.completions.create.side_effect = [
            _mock_tool_call_response('get_next_semester_courses'),
            _mock_text_response('{"markdown":"추천해 드릴게요.","suggestions":["교양만 추천해줘"]}'),
        ]
        res = self.client.post(messages_url(self.room.pk), {'content': '다음 학기 추천해줘'}, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual([b['type'] for b in res.data['blocks']], ['text', 'course_select', 'suggestions'])
        self.assertEqual(res.data['referenced_items'], [])


class TimetableCourseCodesTests(TestCase):
    def test_고른_과목_안에서만_조합(self):
        user = _make_user(email='pick@mju.ac.kr')
        for i in range(4):
            course = _make_course(course_code=f'Q00{i}', credits=3)
            offering = _make_offering(course, section_no=f'Q00{i}')
            _add_schedule(offering, ['월', '화', '수', '목'][i], time(10, 0), time(11, 0))

        result = recommend_timetables(
            user, 2026, 1, {'min_credits': 0}, course_codes=['Q001', 'Q003'],
        )
        codes = {o.course.course_code for plan in result['plans'] for o in plan['offerings']}
        self.assertTrue(result['plans'])
        self.assertLessEqual(codes, {'Q001', 'Q003'})

    @patch('chat.tools.recommend_timetables', return_value={'plans': [], 'note': None})
    def test_채팅_도구가_course_codes를_엔진에_전달(self, engine):
        user = make_user('tool@mju.ac.kr')
        result = dispatch_tool_call(user, 'get_timetable_recommendations', {
            'target_year': 2026, 'target_semester': 1, 'course_codes': ['CS301', ' ', 'GE100'],
        })
        self.assertEqual(engine.call_args.kwargs['course_codes'], ['CS301', 'GE100'])
        self.assertEqual(result['selected_course_codes'], ['CS301', 'GE100'])


class AnswerResponseFormatTest(SimpleTestCase):
    """모델이 markdown 없이 card만 보내 503이 나던 문제 — 답변 호출은 스키마를 강제해야 한다."""

    @patch('chat.services.get_client')
    def test_답변_호출은_markdown을_필수로_강제한다(self, get_client):
        create = get_client.return_value.chat.completions.create
        create.return_value = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason='stop', message=SimpleNamespace(content='{"markdown":"안녕하세요"}', tool_calls=None),
        )])
        with patch('chat.services.prompts.build_user_context', return_value=''):
            generate_assistant_reply(None, [])

        response_format = create.call_args.kwargs['response_format']
        self.assertEqual(response_format['type'], 'json_schema')
        self.assertTrue(response_format['json_schema']['strict'])
        self.assertIn('markdown', response_format['json_schema']['schema']['required'])

    @patch('chat.services.get_client')
    def test_채팅_모델과_추론_강도_설정을_전달한다(self, get_client):
        create = get_client.return_value.chat.completions.create
        create.return_value = _mock_text_response('{"markdown":"답"}')
        with self.settings(OPENAI_CHAT_MODEL='m', OPENAI_CHAT_REASONING_EFFORT='none'):
            generate_assistant_reply(None, [])
        self.assertEqual(create.call_args.kwargs['model'], 'm')
        self.assertEqual(create.call_args.kwargs['reasoning_effort'], 'none')
        with self.settings(OPENAI_CHAT_REASONING_EFFORT=''):
            generate_assistant_reply(None, [])
        self.assertNotIn('reasoning_effort', create.call_args.kwargs)

    def test_스키마대로_온_null_값도_처리한다(self):
        content, blocks = build_reply('{"markdown":"답","card":null,"suggestions":null}', [])
        self.assertEqual(content, '답')
        self.assertEqual([b['type'] for b in blocks], ['text'])


class NoDuplicateListTest(SimpleTestCase):
    """카드로 보여주는 검색 결과가 본문 링크·요약 카드에 또 나오지 않는다."""

    INFO = {'type': 'information', 'id': 1, 'title': 'AI 게임잼', 'url': 'https://www.wevity.com/?ix=1'}

    def test_카드에_있는_링크와_요약_카드는_뺀다(self):
        raw = json.dumps({
            'markdown': '1건 찾았어요.\n[자세히 보기](https://www.wevity.com/?ix=1)\n[학교](https://www.mju.ac.kr)',
            'card': {'sections': [{'heading': None, 'bullets': ['AI 게임잼']}]}, 'suggestions': None,
        })
        _, blocks = build_reply(raw, [self.INFO])
        self.assertEqual([b['type'] for b in blocks], ['text', 'contest_list'])
        self.assertEqual(blocks[0]['markdown'], '1건 찾았어요.\n[학교](https://www.mju.ac.kr)')

    def test_목록_카드가_없으면_요약_카드를_유지한다(self):
        _, blocks = build_reply('{"markdown":"답","card":{"sections":[{"bullets":["a"]}]}}', [])
        self.assertEqual([b['type'] for b in blocks], ['text', 'card'])
