"""B02 읽기형 블록과 이전 클라이언트용 본문을 같은 답변에서 만든다.

모델은 답변 문단(markdown)·요약 카드(card)·추천 질문(suggestions)만 만든다.
과목 선택 카드(course_select)·대외활동 순위 카드(contest_list)·출처(sources)는
서버가 도구 실행 결과(refs)로 조립한다 — ID·링크를 모델이 지어내지 않게 하기 위함.
"""
import json
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, OnErrorOmit, StringConstraints, ValidationError


from notices.ai.client import AIResponseParseError


BLOCK_VERSION = 1
CARD_TITLE = '주요 내용'
COURSE_SELECT_TITLE = '다음 학기 추천 과목'
COURSE_SELECT_SUBMIT = '선택한 과목으로 시간표 짜기'
COURSE_SELECT_MAX = 10
CONTEST_LIST_TITLE = '맞춤 대외활동'
MAX_SUGGESTIONS = 3
MAX_REASON_TAGS = 2
_MD_LINK = re.compile(r'\[([^\]]*)\]\(([^)\s]+)\)')
BLOCK_PROMPT = """최종 답변은 JSON 객체로 반환하세요.
markdown에는 사용자가 바로 읽을 답변 문단을 작성하세요.
요약 항목이 있으면 card에 {"sections":[{"bullets":["항목"]}]}를
넣으세요. 섹션에 heading을 추가할 수 있습니다. 요약 항목이 없으면 card를 생략하세요. 카드 제목은 서버가 붙입니다.
markdown 안에는 굵게와 줄바꿈만 사용하세요. 출처 링크와 이동 액션은 서버가 추가합니다.
get_next_semester_courses 결과의 과목 목록은 앱이 선택 카드로, search_information 결과 목록은 앱이 순위 카드로 보여줍니다.
search_notices 결과는 앱이 출처 목록으로 보여줍니다.
이 목록들은 markdown과 card에 하나씩 나열하지 말고, 현재 상황 브리핑과 눈여겨볼 항목 2~3개의 이유만 문장으로 쓰세요.
suggestions에는 사용자가 이어서 물어볼 만한 짧은 질문을 최대 3개 넣으세요 (예: "전공필수만 다시 추천해줘"). 없으면 생략하세요."""

# 모델이 markdown을 빼고 card 내용만 보내는 경우가 있어, 답변 형식을 OpenAI 구조화 출력으로 강제한다.
# strict 모드는 모든 키를 required로 요구하므로 생략 가능한 값은 null로 받는다.
ANSWER_RESPONSE_FORMAT = {
    'type': 'json_schema',
    'json_schema': {
        'name': 'chat_answer',
        'strict': True,
        'schema': {
            'type': 'object',
            'properties': {
                'markdown': {'type': 'string', 'description': '사용자가 바로 읽을 답변 문단. 비울 수 없다.'},
                'card': {
                    'anyOf': [
                        {
                            'type': 'object',
                            'properties': {
                                'sections': {
                                    'type': 'array',
                                    'items': {
                                        'type': 'object',
                                        'properties': {
                                            'heading': {'type': ['string', 'null']},
                                            'bullets': {'type': 'array', 'items': {'type': 'string'}},
                                        },
                                        'required': ['heading', 'bullets'],
                                        'additionalProperties': False,
                                    },
                                },
                            },
                            'required': ['sections'],
                            'additionalProperties': False,
                        },
                        {'type': 'null'},
                    ],
                },
                'suggestions': {'type': ['array', 'null'], 'items': {'type': 'string'}},
            },
            'required': ['markdown', 'card', 'suggestions'],
            'additionalProperties': False,
        },
    },
}

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class Section(BaseModel):
    heading: Annotated[str, StringConstraints(strip_whitespace=True)] | None = None
    bullets: list[OnErrorOmit[NonEmptyText]] = Field(min_length=1)


class Card(BaseModel):
    sections: list[OnErrorOmit[Section]] = Field(min_length=1)


class Answer(BaseModel):
    model_config = ConfigDict(extra='forbid')
    markdown: NonEmptyText
    card: Card | None = None
    suggestions: list[OnErrorOmit[ShortText]] | None = None


def course_select_message(items: list[dict]) -> str:
    """선택한 과목을 다시 보낼 때의 메시지 형식 — 앱(Android·iOS)과 같은 형식. 테스트·문서 기준."""
    picked = ', '.join(f"{i['name']}({i['course_code']})" for i in items)
    return f'{picked} 과목으로 시간표 짜줘'


def _course_select_block(courses: list[dict]) -> dict | None:
    if not courses:
        return None
    items = []
    for c in courses:
        item = {
            'course_code': c['course_code'],
            'name': c['name'],
            'category': c.get('category') or '',
            'reasons': list(c.get('reasons') or [])[:MAX_REASON_TAGS],
            'section_count': c.get('section_count') or 0,
            'schedule': c.get('schedule') or '',
        }
        if isinstance(c.get('credits'), int):
            item['credits'] = c['credits']
        items.append(item)
    block = {
        'type': 'course_select',
        'title': COURSE_SELECT_TITLE,
        'max_select': COURSE_SELECT_MAX,
        'submit_label': COURSE_SELECT_SUBMIT,
        'items': items,
        'fallback_text': COURSE_SELECT_TITLE + '\n' + '\n'.join(
            f"- {i['name']} ({i['course_code']})" for i in items
        ),
    }
    first = courses[0]
    if first.get('year') and first.get('semester'):
        block['term'] = {'year': first['year'], 'semester': first['semester']}
    return block


def _contest_list_block(infos: list[dict]) -> dict | None:
    if not infos:
        return None
    items = []
    for rank, info in enumerate(infos, start=1):
        item = {
            'rank': rank,
            'title': info['title'],
            'organizer': info.get('organizer') or '',
            'categories': list(info.get('categories') or []),
            'end_date': info.get('end_date'),
            'url': info['url'],
        }
        if 'id' in info:
            item['id'] = info['id']
        items.append(item)
    return {
        'type': 'contest_list',
        'title': CONTEST_LIST_TITLE,
        'items': items,
        'fallback_text': CONTEST_LIST_TITLE + '\n' + '\n'.join(
            f"{i['rank']}. {i['title']}" for i in items
        ),
    }


def _strip_ref_links(markdown, refs):
    """카드·출처에 이미 있는 링크를 본문에서 뺀다. 링크만 있던 줄은 줄째로 지운다."""
    urls = {ref['url'] for ref in refs if ref.get('url')}
    out = []
    for line in markdown.split('\n'):
        stripped = _MD_LINK.sub(lambda m: '' if m.group(2) in urls else m.group(0), line)
        if stripped != line and not stripped.strip(' -*·/|'):
            continue
        out.append(stripped.rstrip() if stripped != line else line)
    return '\n'.join(out).strip() or markdown


def build_reply(raw, refs):
    """검증된 본문과 DB 검색 결과로 (content, blocks)를 구성한다."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None if raw.lstrip().startswith(("{", "[")) else raw

    try:
        answer = Answer.model_validate(data)
    except ValidationError:
        fallback = data.get('markdown') if isinstance(data, dict) else data
        if not isinstance(fallback, str) or not fallback.strip():
            raise AIResponseParseError('표시할 수 있는 답변 본문이 없습니다.')
        answer = Answer(markdown=fallback)

    # 목록 카드가 붙는 답변에서는 같은 목록을 담은 요약 카드를 뺀다 (모델이 지시를 어겨도 두 번 보이지 않게)
    if any(r['type'] in ('course', 'information') for r in refs):
        answer.card = None
    answer.markdown = _strip_ref_links(answer.markdown, refs)

    lines = [answer.markdown]
    blocks = [{'type': 'text', 'markdown': answer.markdown}]
    if answer.card:
        blocks.append({'type': 'card', 'title': CARD_TITLE, **answer.card.model_dump(exclude_none=True)})
        lines.append(CARD_TITLE)
        for section in answer.card.sections:
            if section.heading:
                lines.append(section.heading)
            lines.extend(f'- {item}' for item in section.bullets)

    courses = [r for r in refs if r['type'] == 'course']
    infos = [r for r in refs if r['type'] == 'information']
    notices = [r for r in refs if r['type'] == 'notice']

    # 목록 카드. 블록을 모르는 이전 클라이언트도 읽을 수 있게 content에 같은 목록을 남긴다
    for block in (_course_select_block(courses), _contest_list_block(infos)):
        if block:
            blocks.append(block)
            lines.append(block['fallback_text'])

    # 대외활동은 순위 카드가 대신하므로 출처에는 교내 공지만 남긴다
    sources = []
    for ref in notices:
        if 'id' in ref:
            action = {'type': 'navigate', 'screen': 'news_detail', 'id': ref['id']}
        else:
            action = {'type': 'open_url', 'url': ref['url']}
        sources.append({'tag': '교내', 'title': ref['title'], 'action': action})
    if sources:
        blocks.append({'type': 'sources', 'items': sources})

    suggestions = list(dict.fromkeys(answer.suggestions or []))[:MAX_SUGGESTIONS]
    if suggestions:
        blocks.append({'type': 'suggestions', 'items': [{'label': s, 'prompt': s} for s in suggestions]})
    return '\n'.join(lines), blocks
