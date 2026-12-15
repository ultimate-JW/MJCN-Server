"""chat 앱 AI 서비스 레이어 (spec 5.2).

- classify_and_title: 첫 메시지 1회로 (title, category) 동시 생성
- generate_assistant_reply: 멀티턴 대화 응답 (컨텍스트 = 최근 N개 메시지)

notices/ai/client의 get_client 싱글톤만 재사용. notices의 call_text는 단일
user 입력만 받는 형태라 멀티턴 대화에는 부적합.
"""

import json
from typing import Iterable

from django.conf import settings
from jsonschema import Draft202012Validator

from notices.ai.client import AIClientError, AIResponseParseError, get_client

from . import prompts
from .blocks import ANSWER_RESPONSE_FORMAT, BLOCK_PROMPT
from .models import CHAT_CATEGORIES, ChatMessage
from .tools import TOOLS_SCHEMA, dispatch_tool_call, serialize_tool_result


# tool calling 안전 가드 — 무한 루프 방지. 보통 1~2회면 끝남.
_MAX_TOOL_ROUNDS = 3


_VALID_CATEGORIES = {value for value, _ in CHAT_CATEGORIES}


_TOOL_VALIDATORS = {
    tool['function']['name']: Draft202012Validator(tool['function']['parameters'])
    for tool in TOOLS_SCHEMA
}


def _completed_message(response, *, allow_tools=False):
    if not response.choices:
        raise AIResponseParseError('모델 응답에 선택지가 없습니다.')
    choice = response.choices[0]
    msg = choice.message
    if allow_tools and choice.finish_reason == 'tool_calls' and msg.tool_calls:
        return msg
    if choice.finish_reason != 'stop' or msg.tool_calls:
        raise AIResponseParseError('모델 응답이 정상적으로 완료되지 않았습니다.')
    if not isinstance(msg.content, str) or not msg.content.strip():
        raise AIResponseParseError('모델 응답 본문이 비었습니다.')
    return msg


def _run_model_tool(user, name, raw_arguments):
    validator = _TOOL_VALIDATORS.get(name)
    if validator is None:
        return {'error': 'Unknown tool. Choose one of the provided functions.'}
    try:
        arguments = json.loads(raw_arguments)
    except (ValueError, TypeError):
        return {'error': 'Invalid JSON. Send the arguments as a complete JSON object.'}
    error = next(validator.iter_errors(arguments), None)
    if error is not None:
        return {'error': f'Invalid arguments at {error.json_path}: {error.message}'}
    return dispatch_tool_call(user, name, arguments)


def classify_and_title(first_user_message: str) -> tuple[str, str]:
    """첫 메시지 → (title, category). OpenAI JSON mode 1회 호출."""
    client = get_client()
    try:
        response = client.chat.completions.create(
            model=settings.OPENAI_MODEL,
            messages=[
                {'role': 'system', 'content': prompts.TITLE_CATEGORY_SYSTEM},
                {'role': 'user', 'content': first_user_message},
            ],
            response_format={'type': 'json_object'},
            timeout=settings.OPENAI_REQUEST_TIMEOUT,
        )
    except Exception as e:
        raise AIClientError(f'OpenAI 호출 실패 (classify_and_title): {e}') from e

    raw = _completed_message(response).content
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise AIResponseParseError('분류 응답의 JSON 형식이 잘못됐습니다.') from e
    if not isinstance(data, dict):
        raise AIResponseParseError('분류 응답은 JSON 객체여야 합니다.')

    title = data.get('title')
    title = title.strip()[:100] if isinstance(title, str) else ''
    category = data.get('category')
    category = category.strip() if isinstance(category, str) else '기타'
    if category not in _VALID_CATEGORIES:
        category = '기타'
    return title, category


def _chat_model_options() -> dict:
    options = {'model': settings.OPENAI_CHAT_MODEL}
    if settings.OPENAI_CHAT_REASONING_EFFORT:
        options['reasoning_effort'] = settings.OPENAI_CHAT_REASONING_EFFORT
    return options


def generate_assistant_reply(
    user, history: Iterable[ChatMessage], *, take_queued_messages=None,
) -> tuple[str, list[dict]]:
    """대화 히스토리 + 사용자 컨텍스트 + tool calling으로 assistant 응답 생성 (spec 5.2).

    호출 측이 컨텍스트 윈도우(최근 N개)를 잘라서 넘기는 책임을 진다.

    동작:
      1. system prompt = CHAT_SYSTEM + build_user_context(user)
      2. OpenAI chat completion 호출 (tools=TOOLS_SCHEMA)
      3. 응답이 tool_calls면 dispatch_tool_call로 실행 → messages에 tool 결과 추가 → 재호출
      4. 최대 _MAX_TOOL_ROUNDS회까지 반복 (무한 루프 방어)
      5. 최종 JSON 응답 원문 + 누적된 참조 항목(refs) 반환

    tool 호출은 AI 판단 — 일반 잡담은 tool 안 부르고 일반 응답만 함.
    "시간표 짜줘"·"몇 학기 남았어" 류의 데이터 의존 질문에서만 tool 호출.

    반환:
      (assistant_text, refs)
        - assistant_text: 블록 검증 전 모델 응답 문자열
        - refs: search_notices / search_information이 반환한 결과의
                {type, title, url} snapshot. 공지 PK가 확인되면 id도 포함한다.
                프론트는 이걸 카드 UI에 그대로 사용 (#147).
    """
    system_parts = [prompts.CHAT_SYSTEM, BLOCK_PROMPT, prompts.build_today_context()]
    user_context = prompts.build_user_context(user)
    if user_context:
        system_parts.append(user_context)
    api_messages: list = [{'role': 'system', 'content': '\n\n'.join(system_parts)}]
    for m in history:
        api_messages.append({'role': m.role, 'content': m.content})

    client = get_client()
    refs: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for round_index in range(_MAX_TOOL_ROUNDS):
        try:
            response = client.chat.completions.create(
                **_chat_model_options(),
                messages=api_messages,
                response_format=ANSWER_RESPONSE_FORMAT,
                tools=TOOLS_SCHEMA,
                timeout=settings.OPENAI_REQUEST_TIMEOUT,
            )
        except Exception as e:
            raise AIClientError(f'OpenAI 호출 실패 (generate_assistant_reply): {e}') from e

        msg = _completed_message(response, allow_tools=True)
        tool_calls = getattr(msg, 'tool_calls', None) or []

        if not tool_calls:
            # 일반 응답 — tool 안 부름. 최종 자연어 응답으로 반환.
            return msg.content.strip(), refs

        # tool calls 있음 → assistant tool_call 메시지 + 각 tool 결과를 history에 append
        api_messages.append(_assistant_tool_call_message(msg, tool_calls))
        for call in tool_calls:
            name = call.function.name
            result = _run_model_tool(user, name, call.function.arguments)
            _accumulate_refs(name, result, refs, seen)
            api_messages.append({
                'role': 'tool',
                'tool_call_id': call.id,
                'content': serialize_tool_result(result),
            })

        # 모든 tool_call_id에 결과를 붙인 다음, 다음 모델 호출에 후속 지시를 전달한다.
        if take_queued_messages and round_index + 1 < _MAX_TOOL_ROUNDS:
            for message in take_queued_messages():
                api_messages.append({'role': 'user', 'content': message.content})

    # _MAX_TOOL_ROUNDS 초과 — 마지막으로 tool 없이 한 번 더 호출해 자연어 응답 강제
    try:
        response = client.chat.completions.create(
            **_chat_model_options(),
            messages=api_messages,
            response_format=ANSWER_RESPONSE_FORMAT,
            timeout=settings.OPENAI_REQUEST_TIMEOUT,
        )
    except Exception as e:
        raise AIClientError(f'OpenAI 호출 실패 (final answer): {e}') from e
    return _completed_message(response).content.strip(), refs


# tool name → referenced_items 페이로드의 'type' 매핑.
# 이 dict에 없는 tool 결과는 적재하지 않음 (#147 — title+url 카드 UI 대상 tool만).
_TOOL_REF_TYPE: dict[str, str] = {
    'search_notices': 'notice',
    'search_information': 'information',
}


def _accumulate_refs(
    tool_name: str,
    result: dict,
    refs: list[dict],
    seen: set[tuple[str, str]],
) -> None:
    """search_notices / search_information 결과에서 title·url을 뽑아 refs에 추가.

    한 turn에서 같은 query로 두 번 호출되는 케이스 가드 — (type, url) 중복 dedup.
    {'error': '...'} 같은 dispatcher 실패 응답은 'results' 키가 없어 자연스럽게 skip.
    """
    if tool_name == 'get_next_semester_courses':
        _accumulate_course_refs(result, refs, seen)
        return
    ref_type = _TOOL_REF_TYPE.get(tool_name)
    if ref_type is None:
        return
    for item in result.get('results', []) or []:
        title = (item.get('title') or '').strip()
        url = (item.get('url') or '').strip()
        if not title or not url:
            continue
        key = (ref_type, url)
        if key in seen:
            continue
        seen.add(key)
        ref = {'type': ref_type, 'title': title, 'url': url}
        if type(item.get('id')) is int and item['id'] > 0:
            ref['id'] = item['id']
        if ref_type == 'information':
            # B04 순위 카드용 (값이 있을 때만 — 블록 조립에서 사용, referenced_items에는 저장 안 함)
            for key in ('organizer', 'categories', 'end_date'):
                if item.get(key):
                    ref[key] = item[key]
        refs.append(ref)


# 추천 이유 코드 → 과목 선택 카드 태그 (get_next_semester_courses note와 같은 의미)
_COURSE_REASON_LABELS = {
    'major_required': '전공필수',
    'designated_required': '필수 교양',
    'backlog_required': '밀린 필수',
    'category_short': '부족 영역 보완',
    'interest_match': '관심분야',
    'grade_semester_match': '권장 학기',
}


def _schedule_summary(offering: dict) -> str:
    """대표 분반 시간 한 줄 (예: '월 13:00 · 수 10:00'). 사이버강의는 '사이버강의'."""
    if offering.get('is_online'):
        return '사이버강의'
    parts = []
    for s in offering.get('schedules') or []:
        day, start = s.get('day_of_week'), s.get('start_time')
        if day and start:
            parts.append(f'{day} {start[:5]}')
    return ' · '.join(parts)


def _accumulate_course_refs(result: dict, refs: list[dict], seen: set[tuple[str, str]]) -> None:
    """get_next_semester_courses 결과 → 과목 선택 카드(course_select)용 항목. 서버가 확인한 과목만 담는다."""
    year, semester = result.get('target_year'), result.get('target_semester')
    for course in result.get('courses', []) or []:
        code = (course.get('course_code') or '').strip()
        name = (course.get('name') or '').strip()
        if not code or not name or ('course', code) in seen:
            continue
        seen.add(('course', code))
        offerings = course.get('offerings') or []
        refs.append({
            'type': 'course',
            'course_code': code,
            'name': name,
            'category': course.get('category') or '',
            'credits': course.get('credits'),
            'reasons': [
                _COURSE_REASON_LABELS[r] for r in course.get('reasons') or [] if r in _COURSE_REASON_LABELS
            ],
            'section_count': len(offerings),
            'schedule': _schedule_summary(offerings[0]) if offerings else '',
            'year': year,
            'semester': semester,
        })


def _assistant_tool_call_message(msg, tool_calls) -> dict:
    """OpenAI 응답의 assistant message(tool_calls 포함)를 messages 배열용 dict로 직렬화."""
    return {
        'role': 'assistant',
        'content': msg.content or '',
        'tool_calls': [
            {
                'id': c.id,
                'type': 'function',
                'function': {
                    'name': c.function.name,
                    'arguments': c.function.arguments,
                },
            }
            for c in tool_calls
        ],
    }
