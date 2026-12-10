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


@extend_schema_field({
    'type': 'array',
    'items': {'oneOf': [
        _variant('text', {'markdown': {'type': 'string'}}),
        _variant('card', {
            'title': {'type': 'string', 'enum': [CARD_TITLE]},
            'sections': {'type': 'array', 'minItems': 1, 'items': _SECTION},
        }),
        _variant('sources', {'items': {'type': 'array', 'minItems': 1, 'items': _SOURCE}}),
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
