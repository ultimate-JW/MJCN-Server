"""Swagger schemas for the JSON fields in B02 message responses."""
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .blocks import CARD_TITLE


def _variant(kind, properties):
    return {
        'type': 'object',
        'required': ['type', *properties],
        'properties': {'type': {'type': 'string', 'enum': [kind]}, **properties},
    }


_SOURCE_ACTION = {'oneOf': [
    _variant('navigate', {
        'screen': {'type': 'string', 'enum': ['news_detail']},
        'id': {'type': 'integer', 'minimum': 1},
    }),
    _variant('open_url', {'url': {'type': 'string', 'format': 'uri'}}),
]}

_SECTION = {
    'type': 'object', 'required': ['bullets'],
    'properties': {
        'heading': {'type': 'string'},
        'bullets': {'type': 'array', 'minItems': 1, 'items': {'type': 'string'}},
    },
}

_SOURCE = {
    'type': 'object', 'required': ['tag', 'title', 'action'],
    'properties': {
        'tag': {'type': 'string', 'enum': ['교내', '교외']},
        'title': {'type': 'string'},
        'action': _SOURCE_ACTION,
    },
}


# 과목 선택 카드 항목 — 선택 후 앱은 "과목명(학수번호), … 과목으로 시간표 짜줘"를 채팅으로 보낸다.
# term(선택)은 {year, semester}: 추천 자료의 개설 학기.
_COURSE_ITEM = {
    'type': 'object', 'required': ['course_code', 'name', 'category', 'reasons', 'section_count', 'schedule'],
    'properties': {
        'course_code': {'type': 'string'},
        'name': {'type': 'string'},
        'category': {'type': 'string'},
        'credits': {'type': 'integer'},
        'reasons': {'type': 'array', 'items': {'type': 'string'}, 'description': '추천 이유 태그 (최대 2개)'},
        'section_count': {'type': 'integer', 'description': '개설 분반 수'},
        'schedule': {'type': 'string', 'description': '대표 분반 시간 (예: "월 13:00 · 수 10:00", "사이버강의", 빈 문자열)'},
    },
}

# 대외활동 순위 카드 항목 — id가 있으면 앱 내 상세, url은 '신청 사이트 열기'.
_CONTEST_ITEM = {
    'type': 'object', 'required': ['rank', 'title', 'organizer', 'categories', 'end_date', 'url'],
    'properties': {
        'rank': {'type': 'integer', 'minimum': 1},
        'id': {'type': 'integer', 'minimum': 1},
        'title': {'type': 'string'},
        'organizer': {'type': 'string'},
        'categories': {'type': 'array', 'items': {'type': 'string'}},
        'end_date': {'type': 'string', 'format': 'date', 'nullable': True},
        'url': {'type': 'string', 'format': 'uri'},
    },
}


@extend_schema_field({
    'type': 'array',
    'items': {'oneOf': [
        _variant('text', {'markdown': {'type': 'string'}}),
        _variant('card', {
            'title': {'type': 'string', 'enum': [CARD_TITLE]},
            'sections': {'type': 'array', 'minItems': 1, 'items': _SECTION},
        }),
        _variant('sources', {'items': {'type': 'array', 'minItems': 1, 'items': _SOURCE}}),
        _variant('course_select', {
            'title': {'type': 'string'},
            'max_select': {'type': 'integer', 'minimum': 1},
            'submit_label': {'type': 'string'},
            'items': {'type': 'array', 'minItems': 1, 'items': _COURSE_ITEM},
            'fallback_text': {'type': 'string'},
        }),
        _variant('contest_list', {
            'title': {'type': 'string'},
            'items': {'type': 'array', 'minItems': 1, 'items': _CONTEST_ITEM},
            'fallback_text': {'type': 'string'},
        }),
        _variant('suggestions', {'items': {'type': 'array', 'minItems': 1, 'items': {
            'type': 'object', 'required': ['label', 'prompt'],
            'properties': {'label': {'type': 'string'}, 'prompt': {'type': 'string'}},
        }}}),
    ]},
    'example': [
        {'type': 'text', 'markdown': '신청 일정을 안내해 드릴게요.'},
        {'type': 'card', 'title': CARD_TITLE, 'sections': [{'bullets': ['신청 마감 17일']}]},
        {'type': 'sources', 'items': [{
            'tag': '교내', 'title': '신청 일정 안내',
            'action': {'type': 'navigate', 'screen': 'news_detail', 'id': 17},
        }]},
    ],
})
class ChatBlocksField(serializers.JSONField):
    """기존 JSON 응답을 유지하면서 블록별 구조를 OpenAPI에 노출한다."""


@extend_schema_field({
    'type': 'array',
    'items': {
        'type': 'object', 'required': ['type', 'title', 'url'],
        'properties': {
            'type': {'type': 'string', 'enum': ['notice', 'information']},
            'title': {'type': 'string'},
            'url': {'type': 'string', 'format': 'uri'},
        },
    },
})
class ChatReferencesField(serializers.JSONField):
    """이전 버전부터 제공하는 출처 목록."""
