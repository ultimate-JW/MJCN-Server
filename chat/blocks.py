"""B02 읽기형 블록과 이전 클라이언트용 본문을 같은 답변에서 만든다."""
import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, OnErrorOmit, StringConstraints, ValidationError


from notices.ai.client import AIResponseParseError


BLOCK_VERSION = 1
CARD_TITLE = '주요 내용'
BLOCK_PROMPT = """최종 답변은 JSON 객체로 반환하세요.
markdown에는 사용자가 바로 읽을 답변 문단을 작성하세요.
요약 항목이 있으면 card에 {"sections":[{"bullets":["항목"]}]}를
넣으세요. 섹션에 heading을 추가할 수 있습니다. 요약 항목이 없으면 card를 생략하세요. 카드 제목은 서버가 붙입니다.
검색 결과 예시의 제목과 목록은 card로 표현하고 markdown에 중복하지 마세요.
markdown 안에는 굵게와 줄바꿈만 사용하세요. 출처 링크와 이동 액션은 서버가 추가합니다."""

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Section(BaseModel):
    heading: Annotated[str, StringConstraints(strip_whitespace=True)] | None = None
    bullets: list[OnErrorOmit[NonEmptyText]] = Field(min_length=1)


class Card(BaseModel):
    sections: list[OnErrorOmit[Section]] = Field(min_length=1)


class Answer(BaseModel):
    model_config = ConfigDict(extra='forbid')
    markdown: NonEmptyText
    card: Card | None = None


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

    lines = [answer.markdown]
    blocks = [{'type': 'text', 'markdown': answer.markdown}]
    if answer.card:
        blocks.append({'type': 'card', 'title': CARD_TITLE, **answer.card.model_dump(exclude_none=True)})
        lines.append(CARD_TITLE)
        for section in answer.card.sections:
            if section.heading:
                lines.append(section.heading)
            lines.extend(f'- {item}' for item in section.bullets)

    sources = []
    for ref in refs:
        is_notice = ref['type'] == 'notice'
        if is_notice and 'id' in ref:
            action = {'type': 'navigate', 'screen': 'news_detail', 'id': ref['id']}
        else:
            action = {'type': 'open_url', 'url': ref['url']}
        sources.append({'tag': '교내' if is_notice else '교외', 'title': ref['title'], 'action': action})
    if sources:
        blocks.append({'type': 'sources', 'items': sources})
    return '\n'.join(lines), blocks
