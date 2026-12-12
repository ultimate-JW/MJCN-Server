"""
courses 앱 서비스 레이어.

View / dashboard / chat 등 여러 곳에서 재사용 가능한 도메인 로직을 모아둔
순수 함수 모음이다. 모델 조회는 하되 DRF Request / Response에 의존하지 않는다.

주요 함수:
  - _resolve_graduation_date(user)            : 졸업일 결정 (spec 5.3.4)
  - calc_graduation_progress(user)            : 졸업까지 진척도 % (spec 5.3.5)
  - calculate_recommendation_score(...)       : 다음학기 추천 점수 (spec 5.3.1)
  - recommend_next_semester_courses(user)     : 다음학기 추천 호출자 (spec 5.3.1)
  - generate_curriculum_plans(user, **knobs)  : 전체 커리큘럼 추천 (spec 5.3.2)
"""

import re
from collections import defaultdict
from datetime import date

from django.db.models import Prefetch, Q

from accounts.semesters import regular_semester

from .advice import build_advice, build_quick_questions
from .career_roadmap import (
    CAREER_STEP5_SIZE,
    NOTE_NO_CAREER_GOAL,
    NOTE_UNSUPPORTED_CAREER_GOAL,
    build_career_roadmap,
)
from .required_courses import (
    MAJOR_DEPT_PREFIXES,
    MAJOR_REQUIRED_BY_MAJOR,
    get_required_courses,
)
from .models import (
    AcademicCalendar,
    Course,
    CourseOffering,
    CoursePrerequisite,
    GraduationRequirement,
)


def _foreign_major_versions_to_exclude(user_major):
    """학생 전공의 전공필수 8과목 이름과 같은 이름인데 다른 학과코드(타과·교양 버전)인 Course.course_code set.

    예) 컴공 학생 → 'C언어' 이름의 기컴101(교양)을 추천 후보에서 차단.
    전공 버전(컴정101)은 그대로 후보에 남음.
    학칙 §9 동일과목 정신 + UX (학생이 같은 이름 두 개 동시 노출 시 혼란 방지).
    """
    if not user_major or user_major not in MAJOR_REQUIRED_BY_MAJOR:
        return set()
    names = MAJOR_REQUIRED_BY_MAJOR[user_major]
    prefixes = MAJOR_DEPT_PREFIXES.get(user_major, ())
    if not prefixes:
        return set()
    prefix_q = Q()
    for p in prefixes:
        prefix_q |= Q(course_code__startswith=p)
    return set(
        Course.objects.filter(name__in=names).exclude(prefix_q).values_list('course_code', flat=True)
    )


# ────────────────────────────────────────
# 5.3.4 졸업일 추정
# ────────────────────────────────────────

def _regular_terms_after_grade(grade, profile_semester):
    semester = regular_semester(profile_semester)
    if grade is None or semester is None:
        return None
    return max((4 - grade) * 2 + (2 - semester), 0)


def _estimate_graduation_year_month(user):
    """
    사용자가 graduation_year / graduation_month를 직접 입력하지 않은 경우,
    grade / semester + 오늘 시즌(봄/가을) 정보를 기반으로 졸업희망 (연/월)을
    자동 추정한다. (spec 5.3.4)

    추정 규칙:
      - 잔여 학기 R = (4 - grade) * 2 + (2 - semester)   (음수면 0으로 보정)
      - 오늘 시즌: 3~8월 → 봄, 9~2월 → 가을
        (1~2월은 직전 calendar year의 가을학기로 본다)
      - R번 시즌 교차하여 마지막 학기 시즌 결정
        - 봄 → 가을 (같은 학년도)
        - 가을 → 봄 (다음 calendar year)
      - 마지막 학기가 봄 → 그 해 8월 하계졸업 → (year, 8)
      - 마지막 학기가 가을 → 다음 해 2월 동계졸업 → (year + 1, 2)

    엇학기 (예: 봄 시즌에 4-2 입력) 케이스는 사용자 입력 학기를
    "현재 듣고 있는 학기"로 우선 신뢰한다.

    반환: (graduation_year, graduation_month) 또는 (None, None)
      - grade 또는 semester가 None이면 추정 불가 → (None, None)
    """
    R = _regular_terms_after_grade(user.grade, user.semester)
    if R is None:
        return None, None

    today = date.today()
    if 3 <= today.month <= 8:
        season = 'spring'
        year = today.year
    elif today.month >= 9:
        season = 'fall'
        year = today.year
    else:
        # 1~2월 — 직전 calendar year의 가을학기
        season = 'fall'
        year = today.year - 1

    for _ in range(R):
        if season == 'spring':
            season = 'fall'
            # year 그대로 (봄→가을은 같은 학년도)
        else:
            season = 'spring'
            year += 1  # 가을→봄은 다음 calendar year

    if season == 'spring':
        return year, 8           # 봄학기 종료 → 그 해 8월 하계
    return year + 1, 2           # 가을학기 종료 → 다음 해 2월 동계


def _resolve_graduation_date(user):
    """
    사용자의 졸업 희망 (연/월)을 기준으로 졸업일을 결정한다. (spec 5.3.4)

    우선순위:
      1. 사용자가 graduation_year / graduation_month 입력 (graduation_month ∈ {2, 8})
      2. 미입력 또는 잘못된 값이면 _estimate_graduation_year_month로 자동 추정
      3. 추정도 불가능하면 (None, None)

    졸업일 결정:
      - AcademicCalendar.semester_end 등록되어 있으면 그 값 (is_estimated=False)
      - 미등록 시 폴백 — 동계 2/10, 하계 8/20 (is_estimated=True)

    AcademicCalendar 조회 키:
      - 동계졸업(month=2) → year = graduation_year - 1, semester = 2
      - 하계졸업(month=8) → year = graduation_year, semester = 1

    추정값은 응답 시점 계산용으로만 사용하며 DB에 저장하지 않는다.

    반환: (graduation_date, is_estimated)
    """
    grad_year = user.graduation_year
    grad_month = user.graduation_month

    if not grad_year or grad_month not in (2, 8):
        grad_year, grad_month = _estimate_graduation_year_month(user)
        if grad_year is None:
            return None, None

    if grad_month == 2:
        cal_year = grad_year - 1
        cal_semester = 2
        fallback = date(grad_year, 2, 10)
    else:
        cal_year = grad_year
        cal_semester = 1
        fallback = date(grad_year, 8, 20)

    cal = AcademicCalendar.objects.filter(year=cal_year, semester=cal_semester).first()
    if cal and cal.semester_end:
        return cal.semester_end, False
    return fallback, True


# ────────────────────────────────────────
# 5.3.5 졸업까지 진척도
# ────────────────────────────────────────

def calc_graduation_progress(user):
    """
    졸업까지 진척도(%)를 계산한다. (spec 5.3.5)

    공식: (오늘 - 시작일) / (졸업일 - 시작일) * 100  (반올림 정수)
      - 시작일: admission_year-03-01 (1학년 1학기 시작일)
      - 졸업일: _resolve_graduation_date(user) 결과 사용 (자동 추정 포함)

    예외:
      - admission_year 미입력 또는 졸업일 결정 불가 → 0
      - 오늘 ≤ 시작일 → 0
      - 오늘 ≥ 졸업일 → 100
      - 시작일 == 졸업일 (이상 케이스) → 0

    반환: int (0 ~ 100)
    """
    # 입학연도 미입력 — 시작일을 정할 수 없으므로 진척도 계산 불가
    if not user.admission_year:
        return 0

    # 졸업일 결정 실패 (graduation_year/month 미입력 + 자동 추정도 불가) → 분모 못 만듦
    graduation_date, _ = _resolve_graduation_date(user)
    if graduation_date is None:
        return 0

    start_date = date(user.admission_year, 3, 1)  # 1학년 1학기 시작일 = 입학년도 3/1
    today = date.today()

    # 입학 전 (admission_year 미래 입력 등) — 아직 시작 안 함
    if today <= start_date:
        return 0
    
    # 이미 졸업일 지남 — 100%로 고정
    if today >= graduation_date:
        return 100

    total_days = (graduation_date - start_date).days
    # 시작일 == 졸업일 같은 이상 케이스 (0으로 나눔 방지)
    if total_days <= 0:
        return 0

    pct = round((today - start_date).days / total_days * 100)
    return max(0, min(100, pct))  # 부동소수점 반올림 보정 — 0~100 범위 강제


# ────────────────────────────────────────
# 이수현황 집계 (spec — 졸업요건 대비 카테고리별 이수/필요/잔여)
# ────────────────────────────────────────

# 카테고리 → 응답 areas 분해 대상 (공통교양 / 핵심교양 — core_area 4영역) (#68)
_AREA_DECOMPOSED_CATEGORIES = ('공통교양', '핵심교양')


def build_completion_status(user):
    """
    졸업요건 대비 사용자의 이수현황을 집계해 dict로 반환한다.

    CompletionStatusView(GET /api/v1/courses/status/)의 응답 본문 로직을 그대로
    옮긴 순수 도메인 함수. view와 chat tool(get_completion_status)이 공유한다 —
    챗이 "다음학기 추천 전 현재 상황 브리핑"에 쓸 학점 현황을 같은 출처에서 얻게 하기 위함.

    반환 dict 구조 (CompletionStatusSerializer 입력과 동일):
      {
        'categories': [
          {'category', 'completed', 'required', 'remaining', 'areas', 'required_courses'}, ...
        ],                                   # 학칙 7분류
        'chapel': {'completed', 'required', 'remaining'},
        'total_completed', 'total_required', 'total_remaining',
      }
    """
    from accounts.models import CourseHistory, CurrentCourse

    # 카테고리별 이수학점 합산
    completed_by_category = defaultdict(int)
    # 카테고리 + 영역별 이수학점 (공통교양/핵심교양 영역 분해용, #68)
    completed_by_area = defaultdict(int)  # key: (category, core_area)
    # 학생이 이수한 과목명 set (전공필수/학문기초 과목별 충족 판정용, #68)
    completed_course_names = set()

    for h in CourseHistory.objects.filter(user=user):
        completed_by_category[h.category] += h.credits
        if h.core_area:
            completed_by_area[(h.category, h.core_area)] += h.credits
        if h.course_name:
            completed_course_names.add(h.course_name)

    # 현재 수강 중인 과목도 포함 (course_code로 Course 매칭)
    for cc in CurrentCourse.objects.filter(user=user):
        course = Course.objects.filter(course_code=cc.course_code).first()
        if course:
            completed_by_category[course.category] += course.credits
            if course.core_area:
                completed_by_area[(course.category, course.core_area)] += course.credits
            completed_course_names.add(course.name)

    # 졸업요건 조회
    requirements = GraduationRequirement.objects.filter(
        department=user.major,
        admission_year=user.admission_year,
    )

    # 자유선택 초과 인정분은 이미 과목 학점에 포함되어 있다.
    total_completed = sum(completed_by_category.values())

    # 자유선택 overflow 자동 합산 (graduation_requirements.md §6) — 다른 카테고리 required 초과분이 자유선택 채움.
    # 예) 전공 70 required인데 71학점 들으면 초과 1학점이 자유선택으로 자동 인정.
    overflow = 0
    for cat in ['전공필수', '전공선택', '공통교양', '핵심교양', '학문기초교양', '일반교양']:
        cat_required = sum(r.required_credits for r in requirements.filter(category=cat))
        cat_done = completed_by_category.get(cat, 0)
        if cat_done > cat_required:
            overflow += cat_done - cat_required
    completed_by_category['자유선택'] = completed_by_category.get('자유선택', 0) + overflow

    categories = []

    # 학칙 7분류 순회 (#47 Phase 3). 핵심교양은 GR이 4영역으로 분해돼 있어 sum 필요.
    for cat in ['전공필수', '공통교양', '핵심교양', '학문기초교양', '전공선택', '일반교양', '자유선택']:
        cat_reqs = requirements.filter(category=cat)
        required = sum(r.required_credits for r in cat_reqs)
        completed = completed_by_category.get(cat, 0)
        remaining = max(0, required - completed)

        # 영역 분해 (공통교양 / 핵심교양) — GR core_area row를 1:1 펼침 (#68)
        areas = None
        if cat in _AREA_DECOMPOSED_CATEGORIES:
            areas = [
                {
                    'area': req.core_area,
                    'completed': completed_by_area.get((cat, req.core_area), 0),
                    'required': req.required_credits,
                    'remaining': max(0, req.required_credits - completed_by_area.get((cat, req.core_area), 0)),
                }
                for req in cat_reqs if req.core_area
            ]

        # 필수 과목 분해 (전공필수 / 학문기초교양) — 학과별 강제 과목 cross-check (#68)
        required_courses = None
        course_names = get_required_courses(cat, user.major)
        if course_names:
            required_courses = [
                {'name': name, 'completed': name in completed_course_names}
                for name in course_names
            ]

        categories.append({
            'category': cat,
            'completed': completed,
            'required': required,
            'remaining': remaining,
            'areas': areas,
            'required_courses': required_courses,
        })

    # 졸업 총학점 — GR 어디서든 total_required 가져옴 (모든 row 동일값)
    first_req = requirements.first()
    graduation_total = first_req.total_required if first_req else 0

    # 채플 이수 회수 (graduation_requirements.md §2.1)
    # 학번별 required: 1996~1998 = 2회 / 1999학번 이후 = 4회 / 학번 미입력 시 4회 default
    if user.admission_year and 1996 <= user.admission_year <= 1998:
        chapel_required = 2
    else:
        chapel_required = 4
    chapel_completed = user.chapel_count or 0
    chapel = {
        'completed': chapel_completed,
        'required': chapel_required,
        'remaining': max(0, chapel_required - chapel_completed),
    }

    status = {
        'categories': categories,
        'chapel': chapel,
        'total_completed': total_completed,
        'total_required': graduation_total,
        'total_remaining': max(0, graduation_total - total_completed),
    }
    # 졸업 가능 판정 — 남은 학점만으로는 "졸업 가능?"을 못 답하므로 남은 학기·게이트와 결합 (#5).
    status['feasibility'] = compute_graduation_feasibility(user, status)
    return status


# 졸업 가능 판정용 학기당 최대 수강학점 가정 (내부 튜닝, #25 안 B). 한국 4년제 일반 상한 수준.
# "최대로 들으면 가능한가" 판정용이라 표준 default(18)가 아니라 상한(21)을 쓴다.
GRAD_FEASIBILITY_SEMESTER_CAP = 21


def compute_graduation_feasibility(user, status):
    """이수현황(status) + 남은 학기 수로 '졸업 가능 여부'를 판정한다 (#5).

    남은 학점(total_remaining)만으로는 "졸업 가능?"을 답할 수 없다. (남은 학기 × 학기당 상한)
    으로 도달 가능 학점을 만들어 비교하고, 학점 외 게이트(미이수 전공필수/학문기초 과목, 채플)를
    blockers로 모은다. 판정 로직/입력이 없어 LLM이 가능 여부를 지어내던 결함 해소.

    남은 학기: grade/semester 기반의 '현재 학기 이후' 학기 수. 현재 수강분(CurrentCourse)은
    이미 status.completed에 반영돼 있으므로 향후 학기만 센다. grade/semester 미입력이면
    timeline 판정 불가 → remaining_semesters/on_track = None (게이트 blockers는 그대로 산출).
    """
    total_remaining = status['total_remaining']

    # 남은 학기(현재 학기 이후). 초과학기(4-2 이후)는 0으로 깔림 → on_track 판정이 그걸 드러냄.
    remaining_semesters = _regular_terms_after_grade(user.grade, user.semester)
    if remaining_semesters is not None:
        max_attainable = remaining_semesters * GRAD_FEASIBILITY_SEMESTER_CAP
        # 남은 학점이 향후 학기 용량 안에 들어오면 (학점 기준) 일정상 졸업 가능
        on_track = total_remaining <= max_attainable
    else:
        max_attainable = None
        on_track = None

    blockers = []
    # 학점이 남은 학기 용량을 초과 — timeline 판정 가능할 때만 (R=0 & 잔여>0 케이스 포함)
    if on_track is False:
        blockers.append({
            'code': 'credits_over_capacity',
            'meta': {
                'remaining_credits': total_remaining,
                'remaining_semesters': remaining_semesters,
                'max_attainable': max_attainable,
            },
        })
    # 미이수 전공필수/학문기초 필수과목 — 학점 채워도 이 과목 못 들으면 졸업 불가
    unmet = []
    for c in status['categories']:
        for rc in (c['required_courses'] or []):
            if not rc['completed']:
                unmet.append(rc['name'])
    if unmet:
        blockers.append({'code': 'unmet_required_courses', 'meta': {'courses': unmet}})
    # 채플 미충족
    chapel_remaining = status['chapel']['remaining']
    if chapel_remaining > 0:
        blockers.append({'code': 'chapel_short', 'meta': {'remaining': chapel_remaining}})

    return {
        'remaining_semesters': remaining_semesters,   # 현재 학기 이후 남은 학기 (None=판정불가)
        'per_semester_cap': GRAD_FEASIBILITY_SEMESTER_CAP,
        'max_attainable_credits': max_attainable,     # 향후 학기에 최대로 채울 수 있는 학점
        'remaining_credits': total_remaining,
        'on_track': on_track,                         # 학점 기준 일정상 졸업 가능 (None=판정불가)
        'blockers': blockers,                         # 졸업을 막는 요인 머신 코드 목록
    }


# ────────────────────────────────────────
# 5.8 메인 대시보드 — 학사일정 마감 안내 (AI 가이드 / 지금 해야 할 일)
# ────────────────────────────────────────

# 마감 임박 안내를 노출할 최대 선행 일수. 이보다 멀리 있는 마감은 "지금 해야 할 일"이
# 아니므로 배너를 숨긴다(None). (CLAUDE.md 이슈 #159 — 튜닝 대상)
ACADEMIC_GUIDE_LEAD_DAYS = 30

# 안내 대상 학사 액션 기간 — (머신키, 표시명). 실제 날짜 필드는 '{키}_start' / '{키}_end'.
# 종강(semester_end)은 "해야 할 행동"이 아니라 칩 영역 담당이므로 여기서 제외.
_GUIDE_PERIODS = [
    ('pre_registration', '수강신청 미리담기'),
    ('registration', '수강신청'),
    ('adjustment', '수강신청 정정기간'),
]


def _subject_particle(word):
    """한글 끝글자 받침 유무로 주격조사 '이/가' 선택 (예: 정정기간→'이', 미리담기→'가')."""
    code = ord(word[-1]) - 0xAC00          # 한글 음절 영역 오프셋
    has_batchim = 0 <= code <= 11171 and code % 28 != 0  # 종성 인덱스 0이면 받침 없음
    return '이' if has_batchim else '가'


def build_academic_guide(today=None):
    """메인 대시보드 'AI 가이드 - 지금 해야 할 일' 배너 데이터 (spec 5.8).

    AcademicCalendar의 학사 액션 기간(미리담기/수강신청/정정기간) 중 가장 임박한
    마감 1건을 골라 D-day 문구를 만든다. 임박한 게 없으면 None(배너 숨김).

    각 기간은 오늘 기준 3분기:
      - 시작 전 (today < start)        → "{기간명}이 N일 남았어요"  (D-day = start - today)
      - 진행 중 (start ≤ today ≤ end)  → "{기간명} 마감 N일 전"     (D-day = end - today)
      - 종료 후 (today > end)          → 후보 제외

    여러 기간이 후보면 D-day가 가장 작은(임박한) 것을 채택. 동률이면 _GUIDE_PERIODS 순서.
    채택 후보의 D-day가 ACADEMIC_GUIDE_LEAD_DAYS를 넘으면 "지금 할 일" 아님 → None.

    반환: {'event_type', 'message', 'd_day', 'target_date'} 또는 None.
    """
    today = today or date.today()

    candidates = []  # (d_day, period_idx, payload dict)
    for cal in AcademicCalendar.objects.all():
        for idx, (key, label) in enumerate(_GUIDE_PERIODS):
            start = getattr(cal, f'{key}_start')
            end = getattr(cal, f'{key}_end')
            # 시작·종료 둘 중 하나라도 미등록이면 안내 불가 — skip
            if start is None or end is None:
                continue

            if today < start:
                # 시작 전 — 기간 시작까지 카운트다운 (today<start 이므로 d_day≥1)
                d_day = (start - today).days
                particle = _subject_particle(label)
                message = f'{label}{particle} {d_day}일 남았어요'
                candidates.append((d_day, idx, {
                    'event_type': f'{key}_upcoming',  # 머신 코드 (프론트/AI가 표현 재가공 가능)
                    'message': message,
                    'd_day': d_day,
                    'target_date': start,
                }))
            elif start <= today <= end:
                # 진행 중 — 기간 마감까지 카운트다운
                d_day = (end - today).days
                message = (
                    f'오늘 {label} 마감이에요' if d_day == 0
                    else f'{label} 마감 {d_day}일 전이에요'
                )
                candidates.append((d_day, idx, {
                    'event_type': f'{key}_ongoing',
                    'message': message,
                    'd_day': d_day,
                    'target_date': end,
                }))
            # today > end (종료 후) — 후보 아님

    if not candidates:
        return None

    # D-day 오름차순 → 동률 시 기간 우선순위(_GUIDE_PERIODS 순서)
    d_day, _idx, payload = min(candidates, key=lambda c: (c[0], c[1]))

    # 너무 먼 마감은 "지금 해야 할 일"이 아니므로 배너 숨김
    if d_day > ACADEMIC_GUIDE_LEAD_DAYS:
        return None
    return payload


# ────────────────────────────────────────
# 5.3.1 다음학기 추천 — 점수 계산
# ────────────────────────────────────────

# 점수 가감산 상수 (CLAUDE.md 이슈 #24 참조, 튜닝 대상)
BONUS_INTEREST_MATCH = 20          # 사용자 관심사 카테고리 일치
BONUS_CATEGORY_SHORT = 15          # 졸업요건상 잔여학점이 남은 카테고리에 속한 과목이면 가산
BONUS_MAJOR_REQUIRED = 25          # 전공필수 가산
BONUS_DESIGNATED_REQUIRED = 15     # 학칙 의무 영역(공통/핵심/학문기초) 가산 (#47 Phase 3, 기존 BONUS_LIBERAL_REQUIRED 대체)
BONUS_GRADE_SEMESTER_MATCH = 10    # 과목 권장 "학년/학기"가 사용자 현재 "학년/학기"와 정확히 일치
BONUS_BACKLOG_REQUIRED = 10        # 권장 학년이 지났는데 안 들은 필수/지정 과목
PENALTY_GRADE_EXCEEDED = 10        # 권장 학년이 사용자 학년보다 위 (상위 학년 과목)
PENALTY_PREREQUISITE_MISSING = 15  # 동일 학과 학생이 선수과목을 안 들음 (타과생은 영향 없음)

# 학칙 의무 영역 — 학생이 지정된 과목을 들어야 하는 카테고리 (graduation_requirements.md §4.2~4.4)
# 일반교양/자유선택/전공선택은 "학점만 채우면 됨"이라 제외, 전공필수는 별도 +25 가산
DESIGNATED_CATEGORIES = {'공통교양', '핵심교양', '학문기초교양'}

# 권장 학년이 지난 필수/지정 과목 가산점 적용 대상 카테고리
BACKLOG_REQUIRED_CATEGORIES = ('전공필수',) + tuple(DESIGNATED_CATEGORIES)

# 정렬 2차 키 — 동점 시 카테고리 우선순위 (숫자낮을수록 상위)
CATEGORY_PRIORITY = {
    '전공필수': 1,
    '공통교양': 2,
    '핵심교양': 3,
    '학문기초교양': 4,
    '전공선택': 5,
    '일반교양': 6,
    '자유선택': 7,
}


def calculate_recommendation_score(
    course,
    *,
    user_grade,
    user_semester,
    user_major,
    user_interest_categories,
    short_categories,
    completed_course_ids,
    course_prerequisite_ids,
    course_tags=None,
):
    """
    한 과목에 대한 다음학기 추천 점수를 계산한다. (spec 5.3.1)

    순수 함수 — DB 조회를 하지 않는다. 호출자는 사전에 다음을 빌드해 넘긴다:
      - short_categories: 졸업요건상 잔여학점이 남은 (category, liberal_subtype, core_area) 트리플 set.
        liberal_subtype은 4종(공통/핵심/학문기초/일반) 또는 None(전공·자유선택).
        core_area는 핵심교양 4영역(역사·철학/사회·공동체/문화·예술/과학기술·정보) 또는 None.
        교양은 같은 category='교양선택' 안에서도 4종을 따로 카운트하고, 핵심교양은
        4영역을 또 따로 카운트한다 (#47 Phase 2).
      - completed_course_ids: 사용자가 이수 완료한 강의 ID set
      - course_prerequisite_ids: 해당 course의 선수과목 강의 ID set
      - course_tags: course의 관심사 태그 리스트. 모델에 Course.tags가 추가되기
        전까지는 인자로 직접 넘긴다. None이면 빈 리스트로 처리.

    인자:
      course: Course 인스턴스 (category / year_open / semester_open / major 사용)
      user_grade: 사용자 현재 학년 (1~4 또는 None)
      user_semester: 사용자 현재 학기 (1, 2 또는 None)
      user_major: 사용자 전공 문자열 (빈 문자열이면 동일 학과 판정 안 함)
      user_interest_categories: InterestArea.category 모음 (예: {"IT/개발"})

    반환: int

    가감 규칙:
      +20  관심사 매칭 (course_tags ∩ user_interest_categories 비어있지 않음)
      +15  졸업요건 잔여 카테고리에 속함
      +25  전공필수 카테고리
      +15  학칙 의무 영역(공통교양/핵심교양/학문기초교양) 카테고리
      +10  course.year_open == user_grade AND course.semester_open == user_semester
      +10  course.year_open < user_grade AND category ∈ {전공필수, 공통교양, 핵심교양, 학문기초교양}
            (밀린 필수 과목 — 졸업 지연 방지용 우선 노출)
      -10  course.year_open > user_grade
      -15  user_major == course.major AND 선수과목 미이수

    학년 무관 sentinel:
      course.year_open == 0 은 "전학년 대상" (강의시간표 import에서 매핑, #36).
      위 학년 비교 분기(==/</> 셋 다)는 전부 skip — 어떤 학년 학생에게도
      중립 노출. 카테고리/관심사/선수 가감산은 정상 적용.
    """
    score = 100  # 기준점. 여기에 항목별 가감산

    # 관심사 매칭 가산
    tags = list(course_tags) if course_tags else []
    if tags and set(tags) & set(user_interest_categories or []):
        score += BONUS_INTEREST_MATCH

    # 졸업요건 부족 카테고리 가산 — 키는 (category, liberal_subtype, core_area) 트리플
    # 교양 4종은 같은 category 안에서도 별개 진척도, 핵심교양은 4영역까지 별개 진척도 (#47 Phase 2)
    if (course.category, course.liberal_subtype, course.core_area) in short_categories:
        score += BONUS_CATEGORY_SHORT

    # 전공필수 가산
    if course.category == '전공필수':
        score += BONUS_MAJOR_REQUIRED

    # 학칙 의무 영역(공통/핵심/학문기초) 가산 — graduation_requirements.md §4.2~4.4 지정 과목 우선 (#47 Phase 3)
    if course.category in DESIGNATED_CATEGORIES:
        score += BONUS_DESIGNATED_REQUIRED

    # 학년/학기 적합성 — year_open=0 은 "전학년 대상" sentinel (#36 import에서 매핑)
    # 어떤 학년 학생에게도 동일하게 적합해야 하므로 학년 관련 가감산 전부 skip
    if user_grade is not None and course.year_open != 0:
        # 권장 학년/학기와 일치 가산
        if user_semester is not None and course.year_open == user_grade and course.semester_open == user_semester:
            score += BONUS_GRADE_SEMESTER_MATCH
        # 권장 학년이 사용자보다 위 감점
        if course.year_open > user_grade:
            score -= PENALTY_GRADE_EXCEEDED
        # 권장 학년이 지난 필수 영역(전공필수 + 공통/핵심/학문기초) 가산 — 졸업 지연 방지 (전공선택/일반/자유선택 제외)
        if course.year_open < user_grade and course.category in BACKLOG_REQUIRED_CATEGORIES:
            score += BONUS_BACKLOG_REQUIRED

    # 선수과목 미이수는 점수 계산 전에 hard filter로 제외됨 (#47 7번 — 5.3.1·5.3.2 일원화).
    # PENALTY_PREREQUISITE_MISSING은 호환용 상수로 남겨두되 점수식에서는 적용 안 함.

    return score


# 추천 이유 코드 — 챗/화면이 "왜 추천됐는지"를 자연어로 풀기 위한 머신 코드 (#202).
# calculate_recommendation_score의 가산 분기를 그대로 미러링한다. 점수·순위는 안 바꾸고
# 표시 전용 — score 함수의 가산 조건이 바뀌면 본 함수도 반드시 함께 갱신할 것.
REASON_MAJOR_REQUIRED = 'major_required'              # 전공필수 (+25)
REASON_DESIGNATED_REQUIRED = 'designated_required'    # 공통/핵심/학문기초 지정 영역 (+15)
REASON_CATEGORY_SHORT = 'category_short'              # 졸업요건 부족 카테고리 (+15)
REASON_INTEREST_MATCH = 'interest_match'              # 관심사 매칭 (+20)
REASON_GRADE_SEMESTER_MATCH = 'grade_semester_match'  # 권장 학년·학기 일치 (+10)
REASON_BACKLOG_REQUIRED = 'backlog_required'          # 밀린 필수 — 권장 학년 지남 (+10)


def recommendation_reasons(
    course,
    *,
    user_grade,
    user_semester,
    user_interest_categories,
    short_categories,
    course_tags=None,
):
    """한 과목이 추천된 이유 코드 리스트를 반환한다 (#202, 표시 전용).

    calculate_recommendation_score와 같은 입력·같은 조건을 평가하되, 점수 대신
    어떤 가산이 걸렸는지를 코드로 돌려준다. 순위·점수에는 영향 없음.
    가산이 걸리는 양(+)의 신호만 반환 — 감점(PENALTY_GRADE_EXCEEDED)은 추천 이유가
    아니므로 제외한다. score 함수의 가산 분기가 바뀌면 본 함수도 동기화할 것.

    user_major / completed / prerequisite 인자는 점수식에서 hard filter 단계로 빠져
    이유 노출에는 불필요 (선수 미이수 과목은 후보에서 이미 제외됨).
    """
    reasons = []

    # 관심사 매칭 (+20) — course.tags ∩ 사용자 관심 카테고리
    tags = list(course_tags) if course_tags else []
    if tags and set(tags) & set(user_interest_categories or []):
        reasons.append(REASON_INTEREST_MATCH)

    # 졸업요건 부족 카테고리 (+15) — 키는 (category, liberal_subtype, core_area) 트리플
    if (course.category, course.liberal_subtype, course.core_area) in short_categories:
        reasons.append(REASON_CATEGORY_SHORT)

    # 전공필수 (+25)
    if course.category == '전공필수':
        reasons.append(REASON_MAJOR_REQUIRED)

    # 학칙 의무 영역(공통/핵심/학문기초) (+15)
    if course.category in DESIGNATED_CATEGORIES:
        reasons.append(REASON_DESIGNATED_REQUIRED)

    # 학년/학기 적합성 — year_open=0(전학년 sentinel)은 학년 분기 전부 skip (score 함수와 동일)
    if user_grade is not None and course.year_open != 0:
        # 권장 학년·학기와 정확히 일치 (+10)
        if user_semester is not None and course.year_open == user_grade and course.semester_open == user_semester:
            reasons.append(REASON_GRADE_SEMESTER_MATCH)
        # 권장 학년이 지난 필수 영역 — 밀린 필수 (+10)
        if course.year_open < user_grade and course.category in BACKLOG_REQUIRED_CATEGORIES:
            reasons.append(REASON_BACKLOG_REQUIRED)

    return reasons


def _apply_free_election_overflow(taken_credits_by_key, requirements):
    """카테고리별 required 초과분을 자유선택 completed에 자동 합산 (graduation_requirements.md §6).

    학교 정책: 전공/교양에서 최소 이수학점을 초과한 학점은 자동으로 자유선택으로 인정.
    예) 컴공 전공 70 required인데 71학점 들으면 초과 1학점 → 자유선택 1학점 추가.

    taken_credits_by_key를 in-place mutate한다. 자유선택 키(('자유선택', None, None))에 overflow 합산.
    """
    cat_taken = {}
    for (cat, _, _), credits in taken_credits_by_key.items():
        cat_taken[cat] = cat_taken.get(cat, 0) + credits
    cat_required = {}
    for r in requirements:
        cat_required[r.category] = cat_required.get(r.category, 0) + r.required_credits

    overflow = sum(
        max(0, cat_taken.get(cat, 0) - cat_required.get(cat, 0))
        for cat in cat_required
        if cat != '자유선택'
    )
    free_key = ('자유선택', None, None)
    taken_credits_by_key[free_key] = taken_credits_by_key.get(free_key, 0) + overflow


def _build_short_categories(user):
    """
    졸업요건상 잔여학점이 남은 (category, liberal_subtype, core_area) 트리플 set을 빌드한다.

    department + admission_year 기준으로 GraduationRequirement를 조회하고,
    CourseHistory의 (category, liberal_subtype, core_area)별 합산 학점과 비교하여
    부족분이 있는 키만 set에 담는다. 교양 4종은 별개 진척도, 핵심교양은 4영역까지 별개
    진척도 (#47 Phase 2). 전공·자유선택 row는 liberal_subtype/core_area 모두 None.

    자유선택은 다른 카테고리에서 required 초과한 학점을 자동 합산해서 short 판정 (graduation_requirements.md §6).

    user.major 또는 admission_year 미입력 시 빈 set 반환 → 졸업요건 가산점 0점.
    """
    # 졸업요건 조회 불가 — 학과 또는 입학연도 미입력
    if not user.major or not user.admission_year:
        return set()

    requirements = list(GraduationRequirement.objects.filter(
        department=user.major,
        admission_year=user.admission_year,
    ))

    # 사용자 이수이력의 (category, liberal_subtype, core_area)별 학점 합산
    taken_credits_by_key = {}
    for history in user.course_histories.all():
        key = (history.category, history.liberal_subtype, history.core_area)
        taken_credits_by_key[key] = taken_credits_by_key.get(key, 0) + history.credits

    # 자유선택 overflow 합산 — 다른 카테고리 초과분이 자유선택 채움
    _apply_free_election_overflow(taken_credits_by_key, requirements)

    # 키별 필요학점 > 이수학점 인 경우만 short으로 분류
    return {
        (req.category, req.liberal_subtype, req.core_area) for req in requirements
        if taken_credits_by_key.get((req.category, req.liberal_subtype, req.core_area), 0) < req.required_credits
    }


# 다음학기 추천 노출 상한 — chat tool(get_next_semester_courses)·themes 상세가 공유하는
# canonical 풀 크기. 사용자에게 실제 보여주는 "추천 과목"은 점수 상위 이 개수까지로 통일 (#164).
MAX_NEXT_SEMESTER_RECOMMENDATIONS = 10


def recommend_next_semester_courses(user, *, target_year=None, target_semester=None):
    """
    한 사용자에 대해 다음학기 추천 과목 리스트를 반환한다. (spec 5.3.1, #36)

    DRF Request/Response에 의존하지 않는 순수 도메인 함수. view 등 호출자가
    User 인스턴스를 넘기면 (점수, Course) 튜플 리스트를 정렬해 반환한다.

    학기 인자:
      target_year / target_semester 둘 다 None 이면 _curriculum_first_slot(user)
      로 자동 결정 (5.3.2와 동일 로직 — 1학기 듣는 중 → 같은 해 2학기, 2학기 듣는
      중 → 다음 해 1학기).
      값이 지정되면 그 학기에 개설된 CourseOffering 이 있는 Course 만 후보.
      Offering 자체가 없는 Course (기존 더미 시드 등)는 학기 정보 없음 → 통과.

    처리 흐름:
      1. 사용자 데이터 조회 — 수강이력 / 현재수강 / 관심사
      2. target 학기 결정 (인자 우선, 미지정 시 자동)
      3. Hard Filter — 이수/수강 중 제외 + 학기 Offering 매칭
      4. 졸업요건 잔여학점 분석 → 부족 카테고리 set 빌드
      5. 후보 과목 각각에 calculate_recommendation_score 호출
      6. 정렬 — score DESC → CATEGORY_PRIORITY ASC → course_code ASC
      7. (score, Course) 튜플 리스트 반환

    반환: list[tuple[int, Course]] — 정렬된 추천 결과 (상위가 가장 추천 강함)
    """
    # target 학기 결정 — 인자 우선, 둘 중 하나라도 빠지면 자동 결정값으로 보충
    if target_year is None or target_semester is None:
        auto_year, auto_sem = _curriculum_first_slot(user)
        if target_year is None:
            target_year = auto_year
        if target_semester is None:
            target_semester = auto_sem

    # 사용자 관심사 카테고리 집합 — InterestArea.category 값 모음
    user_interest_categories = set(
        user.interests.values_list('category', flat=True)
    )

    # 이수 / 현재 수강 중 course_code 집합 (Hard Filter용)
    taken_codes = set(
        user.course_histories.values_list('course_code', flat=True)
    )
    current_codes = set(
        user.current_courses.values_list('course_code', flat=True)
    )
    excluded_codes = taken_codes | current_codes

    # 같은 이름 다른 코드 추천 제외 — 학칙 §9 동일과목 정신 (#47).
    # 예: 컴공 학생이 컴정101 C언어 들었으면 기컴101 C언어도 후보에서 제외.
    # 주의: foreign_major_versions는 코드 기준만 제외 (이름 제외에 포함하면 전공 버전도 같이 제외돼버림)
    excluded_names = set(
        Course.objects.filter(course_code__in=excluded_codes).values_list('name', flat=True)
    )
    # 학생 전공의 전공필수와 같은 이름의 타과·교양 버전은 코드 기준만 추가 제외 (#47)
    excluded_codes = excluded_codes | _foreign_major_versions_to_exclude(user.major)

    # Hard Filter — 이수/수강 중(같은 코드 + 같은 이름) 제외 + 학기 Offering 매칭
    # Offering 있는 Course 는 target 학기 매칭만 통과, Offering 자체 없으면 통과 (#36)
    # 후자는 기존 #24/#25 더미 시드 호환용 — 운영 데이터는 전부 Offering 동반
    has_offering_qs = CourseOffering.objects.values_list('course_id', flat=True)
    matching_qs = CourseOffering.objects.filter(
        year=target_year, semester=target_semester,
    ).values_list('course_id', flat=True)

    # prefetch_related로 선수과목 + target 학기 분반·시간표 N+1 회피 (#111).
    # offerings는 target_year/target_semester 매칭분만 prefetch — view가 그대로 직렬화.
    term_offerings_qs = CourseOffering.objects.filter(
        year=target_year, semester=target_semester,
    ).prefetch_related('schedules')
    candidates = list(
        Course.objects
        .exclude(course_code__in=excluded_codes)
        .exclude(name__in=excluded_names)
        .filter(Q(pk__in=matching_qs) | ~Q(pk__in=has_offering_qs))
        .distinct()
        .prefetch_related(
            'prerequisites',
            Prefetch('offerings', queryset=term_offerings_qs),
        )
    )

    # 졸업요건 부족 카테고리 (점수 +15용)
    short_categories = _build_short_categories(user)

    # 이수 완료한 Course.id 집합 (선수과목 검사용)
    # CourseHistory는 course_code만 저장하므로 Course.id로 변환 필요
    completed_course_ids = set(
        Course.objects.filter(course_code__in=taken_codes).values_list('id', flat=True)
    )

    # 후보별 점수 계산
    # 선수과목 hard filter — 동일 학과 학생이 선수과목 안 들었으면 후보에서 제외 (#47 7번, 5.3.1·5.3.2 일원화)
    # 타과생은 prereq 제한 면제 (학과 외부 학생이 prereq 모두 들었을 가능성 거의 없음 — 강제하면 결과 빈 학기)
    user_regular_semester = regular_semester(user.semester)
    scored = []
    for course in candidates:
        prereq_ids = {cp.prerequisite_id for cp in course.prerequisites.all()}
        if user.major and course.major == user.major and prereq_ids and not prereq_ids.issubset(completed_course_ids):
            continue  # 선수과목 미이수 — 추천 결과에서 제외
        score = calculate_recommendation_score(
            course,
            user_grade=user.grade,
            user_semester=user_regular_semester,
            user_major=user.major,
            user_interest_categories=user_interest_categories,
            short_categories=short_categories,
            completed_course_ids=completed_course_ids,
            course_prerequisite_ids=prereq_ids,
            course_tags=course.tags,
        )
        # 추천 이유 코드를 course에 부착 (#202) — 반환 타입(list[(score, course)])은 그대로 두고
        # 표시가 필요한 호출자(챗 tool)만 course.recommend_reasons를 읽는다. 점수·순위 영향 없음.
        course.recommend_reasons = recommendation_reasons(
            course,
            user_grade=user.grade,
            user_semester=user_regular_semester,
            user_interest_categories=user_interest_categories,
            short_categories=short_categories,
            course_tags=course.tags,
        )
        scored.append((score, course))

    # 정렬 — score DESC → 카테고리 우선순위 ASC → course_code ASC
    scored.sort(key=lambda x: (
        -x[0],
        CATEGORY_PRIORITY.get(x[1].category, 99),
        x[1].course_code,
    ))
    return scored


# ────────────────────────────────────────
# 수강신청 테마 상세 — 2섹션 추천 조합 (이슈 #164)
# 같은 풀(recommend_next_semester_courses 상위 N = 챗 tool과 동일)을 두 가지 다른
# 우선순위로 재구성:
#   interest_courses : 관심사(custom_text) 키워드 ↔ course.name 부분일치, 키워드 라운드로빈
#   linked_courses   : 직전 학기 후수과목 우선 → 나머지는 추천 점수순(필수·부족 카테고리 반영)
# ────────────────────────────────────────

# 각 섹션 노출 칸 수 (Figma 160-1144 — 섹션당 3개)
SECTION_SIZE = 3

# custom_text 자유입력 토큰 분리 — 콤마/공백/슬래시/가운뎃점 (common.matching와 동일 구분자)
_INTEREST_SPLIT_RE = re.compile(r'[,\s/·]+')


def _custom_text_keywords(area):
    """InterestArea.custom_text 한 건을 소문자 토큰 set으로 (#164).

    category·전공은 제외 — 관심분야 추천은 사용자가 직접 입력한 자유 키워드만 사용 (확정 2026-06-01).
    """
    text = (getattr(area, 'custom_text', '') or '').strip()
    return {t.strip().lower() for t in _INTEREST_SPLIT_RE.split(text) if t.strip()}


def _last_semester_taken_codes(user):
    """직전(가장 최근) 수강학기에 이수한 course_code set — ③-b 후수과목 판정용 (#164)."""
    histories = list(user.course_histories.values('course_code', 'year', 'semester'))
    if not histories:
        return set()
    last = max((h['year'], h['semester']) for h in histories)
    return {h['course_code'] for h in histories if (h['year'], h['semester']) == last}


def _prerequisite_codes(course):
    """course의 선수과목 course_code set (prefetch된 prerequisites 사용)."""
    return {cp.prerequisite.course_code for cp in course.prerequisites.all()}


def _build_interest_section(user, pool_courses, *, size=SECTION_SIZE):
    """③-a 관심분야 추천 — custom_text 키워드 ↔ course.name 부분일치 + 라운드로빈 (#164).

    관심사(InterestArea) 순서대로 각 1개씩 → 다시 돌며 채움. 어떤 관심사가 매칭 0건이면
    다른 관심사가 더 채움. size 미달 시 기본 추천(pool 상위)으로 보충.
    """
    interests = list(user.interests.all())
    # 관심사별 매칭 과목 — pool(점수) 순서 유지, name에 키워드 토큰 부분일치
    per_interest = []
    for area in interests:
        tokens = _custom_text_keywords(area)
        if not tokens:
            per_interest.append([])
            continue
        per_interest.append([
            c for c in pool_courses
            if any(tok in c.name.lower() for tok in tokens)
        ])

    chosen, chosen_ids = [], set()
    # 라운드로빈: 관심사 순서로 미사용 과목 1개씩 → size 채울 때까지 반복
    progressed = True
    while len(chosen) < size and progressed:
        progressed = False
        for matched in per_interest:
            picked = next((c for c in matched if c.id not in chosen_ids), None)
            if picked is not None:
                chosen.append(picked)
                chosen_ids.add(picked.id)
                progressed = True
                if len(chosen) >= size:
                    break

    # 부족분 → 기본 추천 상위(비매칭 포함)로 보충
    if len(chosen) < size:
        for c in pool_courses:
            if c.id not in chosen_ids:
                chosen.append(c)
                chosen_ids.add(c.id)
                if len(chosen) >= size:
                    break
    return chosen[:size]


def _build_linked_section(user, pool_courses, *, size=SECTION_SIZE):
    """③-b 지난학기 맞춤형 — 직전 학기 후수과목 우선 → 나머지 추천 점수순 (#164).

    직전 학기 이수과목이 선수과목인 과목을 맨 위로(연계 끊김 방지), 부족하면 전체 수강이력
    후수과목까지 확장, 그 뒤는 pool(추천 점수) 순서 그대로. pool_courses는 ③-a 과목 제외된 상태.
    """
    last_codes = _last_semester_taken_codes(user)
    all_taken = set(user.course_histories.values_list('course_code', flat=True))

    last_succ, all_succ, rest = [], [], []
    for c in pool_courses:
        prereqs = _prerequisite_codes(c)
        if last_codes and (prereqs & last_codes):
            last_succ.append(c)              # 직전 학기 직접 연계 후수과목
        elif all_taken and (prereqs & all_taken):
            all_succ.append(c)               # 전체 이력 후수과목 (확장)
        else:
            rest.append(c)                   # 나머지 (추천 점수순 그대로)
    # 각 구간 내부는 pool 순서(추천 점수) 유지
    return (last_succ + all_succ + rest)[:size]


def _recommendation_signals(user, pool_courses):
    """② 띵똥이의 조언(파트1)용 신호 추출 — 추천 결과를 숫자로 요약 (#164).

    반환: {backlog, successor, interest, dominant}
      backlog   : 권장학년 지났는데 추천에 뜬 필수/지정 과목 수 (calculate_recommendation_score와 동일 기준)
      successor : 직전 학기 이수과목이 선수과목인 후수과목 수
      interest  : 관심사 custom_text 키워드 ↔ course.name 매칭 과목 수
      dominant  : 추천 풀에서 가장 많은 이수구분 (없으면 None)
    """
    from collections import Counter

    grade = user.grade
    last_codes = _last_semester_taken_codes(user)
    interest_kw = set()
    for area in user.interests.all():
        interest_kw |= _custom_text_keywords(area)

    backlog = sum(
        1 for c in pool_courses
        if c.year_open and grade and c.year_open < grade
        and c.category in BACKLOG_REQUIRED_CATEGORIES
    )
    successor = sum(
        1 for c in pool_courses
        if last_codes and (_prerequisite_codes(c) & last_codes)
    )
    interest = sum(
        1 for c in pool_courses
        if interest_kw and any(tok in c.name.lower() for tok in interest_kw)
    )
    cats = Counter(c.category for c in pool_courses)
    dominant = cats.most_common(1)[0][0] if cats else None

    return {'backlog': backlog, 'successor': successor, 'interest': interest, 'dominant': dominant}


def _resolve_offering_term(target_year, target_semester):
    """target 학기에 개설(CourseOffering) 데이터가 있으면 그대로, 없으면 fallback (#164 발견1).

    다음 학기 개설 정보가 아직 안 올라온 경우(예: 2026-2 미공개) 빈 추천 대신
    개설 기록이 있는 학기(예: 2025-2) 데이터로 추천하도록 학기를 바꿔준다.

    반환: (year, semester, is_fallback)
      - target에 데이터 있음 → (target_year, target_semester, False)
      - 없음 → 같은 semester의 직전 연도 중 가장 최근 (year < target) → (그해, semester, True)
      - 같은 semester 데이터 자체가 없음 → 전체에서 가장 최근 학기 (최후 fallback, True)
      - 개설 데이터 전무 → target 그대로 (False)
    """
    has_target = CourseOffering.objects.filter(
        year=target_year, semester=target_semester,
    ).exists()
    if has_target:
        return target_year, target_semester, False

    # 같은 학기 개설 기록이 있는 가장 최근의 이전 연도
    prior_year = (
        CourseOffering.objects
        .filter(semester=target_semester, year__lt=target_year)
        .order_by('-year')
        .values_list('year', flat=True)
        .first()
    )
    if prior_year is not None:
        return prior_year, target_semester, True

    # 같은 학기 데이터가 아예 없으면 전체에서 가장 최근 학기
    latest = (
        CourseOffering.objects
        .order_by('-year', '-semester')
        .values_list('year', 'semester')
        .first()
    )
    if latest:
        return latest[0], latest[1], True

    # 개설 데이터 전무 (더미 시드 등) — target 그대로, fallback 아님
    return target_year, target_semester, False


def build_next_semester_sections(user, *, target_year=None, target_semester=None):
    """수강신청 테마 상세 ②조언 + ③2섹션 추천을 반환한다 (#164, spec 5.3.1 확장).

    같은 추천 엔진(recommend_next_semester_courses) 상위 N 풀을 두 우선순위로 재구성.
    챗 tool(get_next_semester_courses)과 동일 풀이라 화면-챗 추천이 어긋나지 않음.

    반환: {
      'target_year': int, 'target_semester': int,
      'advice': {user_insight, stage_message, text},   # ② 띵똥이의 조언
      'interest_courses': [Course, ...],   # ③-a (최대 SECTION_SIZE)
      'linked_courses':   [Course, ...],   # ③-b (최대 SECTION_SIZE, ③-a 과목 제외)
    }
    """
    if target_year is None or target_semester is None:
        auto_year, auto_sem = _curriculum_first_slot(user)
        if target_year is None:
            target_year = auto_year
        if target_semester is None:
            target_semester = auto_sem

    # 다음 학기 개설 정보가 아직 없으면 개설 자료가 있는 학기로 fallback (#164 발견1) — 빈 화면 방지
    target_year, target_semester, is_fallback_term = _resolve_offering_term(
        target_year, target_semester,
    )

    scored = recommend_next_semester_courses(
        user, target_year=target_year, target_semester=target_semester,
    )
    # 챗과 동일하게 상위 N 풀에서만 노출 (#164)
    pool_courses = [course for _score, course in scored[:MAX_NEXT_SEMESTER_RECOMMENDATIONS]]

    interest_courses = _build_interest_section(user, pool_courses)
    interest_ids = {c.id for c in interest_courses}

    # ③-b는 ③-a에 뽑힌 과목 제외 (두 섹션 중복 노출 방지)
    linked_pool = [c for c in pool_courses if c.id not in interest_ids]
    linked_courses = _build_linked_section(user, linked_pool)

    # ② 띵똥이의 조언 — 추천 신호 기반 (파트1) + 학년/학기 고정 멘트 (파트2) + fallback 안내
    signals = _recommendation_signals(user, pool_courses)
    # fallback 시 target_year/target_semester는 이미 치환된 학기 → 안내 문구에 그대로 명시 (#192)
    advice = build_advice(
        user, signals, is_fallback_term=is_fallback_term,
        fallback_year=target_year, fallback_semester=target_semester,
    )

    return {
        'target_year': target_year,
        'target_semester': target_semester,
        'advice': advice,
        'interest_courses': interest_courses,
        'linked_courses': linked_courses,
        # ④ 띵똥이에게 물어보기 — 탭하면 챗으로 전송될 숏컷 칩
        'quick_questions': build_quick_questions(user),
    }


# ────────────────────────────────────────
# 취업·진로 로드맵 테마 상세 (이슈 #171, Figma 221-5848)
# 대부분 진로 도메인 지식(LLM 영역)이라 career_roadmap.py 직무별 템플릿으로 채우되,
# 실제 계산 가능한 두 조각만 grounded 값으로 주입:
#   ② 전공 기초 status : 졸업요건상 전공필수 잔여 여부 (_build_short_categories)
#   ③ STEP 5 학기 전략  : 5.3.1 추천 상위 과목 (recommend_next_semester_courses)
# ────────────────────────────────────────

# 전공 기초 충족 판정 키 — 졸업요건 트리플 키 (전공필수는 liberal_subtype/core_area None)
_MAJOR_REQUIRED_KEY = ('전공필수', None, None)


def build_career_roadmap_sections(user, *, target_year=None, target_semester=None):
    """취업·진로 로드맵 응답을 조립한다 (#171). 직무 미지원 시 note 동반 빈 상태.

    grounded 2조각만 실데이터:
      - 전공 기초: 졸업요건상 전공필수 잔여 없으면 충분(ok) → ②전공기초·①조언에 반영
      - STEP 5 학기 전략: 5.3.1 추천 상위 CAREER_STEP5_SIZE개 (target 학기 fallback 포함)

    반환: {
      target_job, note, target_year, target_semester,
      advice|None, readiness:[...], roadmap:[...], quick_questions:[...]
    }
    """
    # 전공 기초 grounded 판정 — 전공필수 잔여 키가 short set에 없으면 충분.
    # 졸업요건 데이터 없으면(_build_short_categories 빈 set) 충분으로 간주(데이터 있다는 전제, #171).
    short = _build_short_categories(user)
    major_basics_ok = _MAJOR_REQUIRED_KEY not in short

    # STEP 5 학기 전략용 학기 결정 — 5.3.1과 동일 (자동 결정 → 개설 데이터 fallback)
    if target_year is None or target_semester is None:
        auto_year, auto_sem = _curriculum_first_slot(user)
        if target_year is None:
            target_year = auto_year
        if target_semester is None:
            target_semester = auto_sem
    target_year, target_semester, _is_fallback = _resolve_offering_term(
        target_year, target_semester,
    )

    # 추천 상위에서 STEP 5 과목 추출 (Course 인스턴스 — target 학기 offerings prefetch 완료)
    scored = recommend_next_semester_courses(
        user, target_year=target_year, target_semester=target_semester,
    )
    step5_courses = [course for _score, course in scored[:CAREER_STEP5_SIZE]]

    roadmap = build_career_roadmap(
        user, major_basics_ok=major_basics_ok, step5_courses=step5_courses,
    )
    job = (getattr(user, 'target_job', '') or '').strip()

    # 직무 미입력/미지원 — note 머신 코드 동반 빈 상태 (프론트/LLM이 톤 결정)
    if roadmap is None:
        note = NOTE_NO_CAREER_GOAL if not job else NOTE_UNSUPPORTED_CAREER_GOAL
        return {
            'target_job': job,
            'note': note,
            'target_year': target_year,
            'target_semester': target_semester,
            'advice': None,
            'readiness': [],
            'roadmap': [],
            'quick_questions': [],
        }

    return {
        'target_job': job,
        'note': None,
        'target_year': target_year,
        'target_semester': target_semester,
        **roadmap,
    }


# ────────────────────────────────────────
# 5.3.2 전체 커리큘럼 추천
# ────────────────────────────────────────

# 학기 매핑 (spec 5.3.2, #25)
#   semester_open=1 = 1학기
#   semester_open=2 = 2학기
#   semester_open=3 = 하계 계절학기 (1↔2 사이)
#   semester_open=4 = 동계 계절학기 (2↔1 사이)

# 노브 기본값 — LLM이 사용자 방향성을 못 받은 경우 폴백용
DEFAULT_MAX_CREDITS = 18           # 베이스 학기 학점 상한
DEFAULT_NUM_PLANS = 3              # 변형 plan 개수 (2~5)
DEFAULT_INTEREST_WEIGHT = 1.0      # 관심사 가중치 (1.0이면 5.3.1과 동일)

# 변형 plan을 만들 때 베이스 max_credits에 더할 오프셋
#   index 0=베이스 / 1=+3(빡센) / 2=-3(여유) / 3=+1 / 4=-1 — 최대 5안까지
CREDIT_OFFSETS = [0, +3, -3, +1, -1]

# 전공선택 쿼터 — 학기당 최소 6학점 보장 (#112).
# score-greedy가 전공필수·교양 backlog를 우선 채워서 전공선택이 0건 되는 갭 보완.
# 전공선택 잔여 < 6이면 잔여만큼만 채움 (overshoot 1회 허용).
MAJOR_ELECTIVE_QUOTA_CREDITS = 6
KEY_MAJOR_ELECTIVE = ('전공선택', None, None)  # remaining_by_cat 트리플 키


def _next_curriculum_slot(year, sem, *, include_summer, include_winter):
    """현재 학기 슬롯의 다음 학기 슬롯을 반환한다.

    진행 순서: 1 → 하계(3) → 2 → 동계(4) → 다음해 1 → ...
    include_summer/winter가 False면 해당 계절학기 슬롯을 건너뜀.
    """
    if sem == 1:
        return (year, 3) if include_summer else (year, 2)   # 1학기 → 하계 또는 2학기
    if sem == 3:
        return year, 2                                       # 하계 → 2학기
    if sem == 2:
        return (year, 4) if include_winter else (year + 1, 1)  # 2학기 → 동계 또는 다음해 1학기
    # sem == 4 (동계) → 다음해 1학기
    return year + 1, 1


def _curriculum_first_slot(user):
    """추천 시작 학기 슬롯 결정. 사용자 입력 학기를 우선 신뢰 (spec 5.3.4 정책 동일)."""
    today = date.today()
    semester = regular_semester(user.semester)
    if semester is None:
        semester = 1 if 3 <= today.month <= 8 else 2
    if semester == 1:
        return today.year, 2
    # 1~2월은 전년도 2학기 직후이므로 곧 시작하는 1학기는 올해다.
    spring_year = today.year if today.month <= 2 else today.year + 1
    return spring_year, 1


def _remaining_regular_semesters(user, first_year, first_sem):
    """졸업까지 남은 정규학기 수 (계절학기 제외)."""
    if user.graduation_year and user.graduation_month:
        # 2월 졸업의 마지막 정규학기는 전년도 2학기, 8월 졸업은 당해 1학기.
        if user.graduation_month == 2:
            last_year, last_sem = user.graduation_year - 1, 2
        else:
            last_year, last_sem = user.graduation_year, 1
        return max(1, (last_year - first_year) * 2 + last_sem - first_sem + 1)
    remaining = _regular_terms_after_grade(user.grade or 1, user.semester or 1)
    return max(1, remaining or 0)


def generate_curriculum_plans(
    user,
    *,
    max_credits=DEFAULT_MAX_CREDITS,  # 한 학기 최대 학점 (예: 18, 21)
    category_weights=None,            # 카테고리별 가중치 (예: 핵심교양 더 듣고싶으면 {"핵심교양": 1.5})
    interest_weight=DEFAULT_INTEREST_WEIGHT, # 관심사 매칭 가중치
    include_summer=False,             # 계절학기 포함 여부
    include_winter=False,
    num_plans=DEFAULT_NUM_PLANS,      # 만들 plan 개수
):  
    """졸업까지 학기별 추천 커리큘럼을 2~5안 반환한다 (spec 5.3.2, #25).

    학기 매핑: semester_open=1/2 정규, =3 하계, =4 동계.

    노브:
      max_credits         : 한 학기 학점 상한 베이스. 변형 plan은 ±오프셋 적용
      category_weights    : {카테고리: 배수} — 점수 함수 카테고리 가산점에 추가 배수
      interest_weight     : 관심사 매칭 시 추가 배수
      include_summer/winter: 계절학기 슬롯 포함 여부
      num_plans           : 생성할 변형 plan 개수 (2~5로 clamp)

    반환: list[dict] — 각 plan은 {plan_number, max_credits, semesters: [...]}.
          semesters의 각 학기는 {year, semester, courses: [Course, ...]}.
          courses를 4키(major_required 등)로 분리하는 건 view/serializer 책임.
          데이터 부족으로 1안만 만들어지면 1안만 반환 (복제 X).
    """
    num_plans = max(2, min(5, num_plans))               # spec 2~5 clamp
    category_weights = category_weights or {}
    context = _build_curriculum_context(
        user, include_summer=include_summer, include_winter=include_winter,
    )

    plans = []
    seen_signatures = set()                              # 동일 plan dedupe
    for offset in CREDIT_OFFSETS[:num_plans]:
        variant_credits = max(9, max_credits + offset)   # 너무 낮으면 의미 없음, 최소 9
        semesters = _build_single_plan(
            context, user=user,
            max_credits=variant_credits,
            category_weights=category_weights,
            interest_weight=interest_weight,
            include_summer=include_summer,
            include_winter=include_winter,
        )
        if not semesters:
            continue
        signature = _plan_signature(semesters)
        if signature in seen_signatures:                 # 변형이 같은 결과 내면 skip
            continue
        seen_signatures.add(signature)
        plans.append({
            'plan_number': len(plans) + 1,
            'max_credits': variant_credits,
            'semesters': semesters,
        })
        if len(plans) >= num_plans:
            break
    return plans


def _plan_signature(semesters):
    """plan dedupe용 시그니처 — 학기별 과목코드 sorted tuple."""
    return tuple(
        (s['year'], s['semester'], tuple(sorted(c.course_code for c in s['courses'])))
        for s in semesters
    )


def _build_curriculum_context(user, *, include_summer, include_winter):
    """plan 생성에 필요한 사용자 컨텍스트를 한 번에 빌드 (학기 루프 안 N+1 방지)."""
    interest_categories = set(user.interests.values_list('category', flat=True))

    # Hard filter — 이수 + 현재 수강 중 제외
    taken_codes = set(user.course_histories.values_list('course_code', flat=True))
    current_codes = set(user.current_courses.values_list('course_code', flat=True))
    excluded_codes = taken_codes | current_codes
    # 같은 이름 다른 코드 추천 제외 — 학칙 §9 동일과목 정신 (#47)
    excluded_names = set(
        Course.objects.filter(course_code__in=excluded_codes).values_list('name', flat=True)
    )
    # 학생 전공의 전공필수와 같은 이름의 타과·교양 버전은 코드 기준만 추가 제외 (학과별 교양 블랙리스트, #47)
    excluded_codes = excluded_codes | _foreign_major_versions_to_exclude(user.major)

    # 학기 슬롯 필터 — include_summer/winter에 따라 3/4 토글
    allowed_sems = [1, 2]
    if include_summer:
        allowed_sems.append(3)                          # 하계
    if include_winter:
        allowed_sems.append(4)                          # 동계

    # 후보 — 사용자 전공 또는 교양 4종 중에서 위 학기 슬롯에 열리는 것만 (#47 Phase 3)
    liberal_categories = ['공통교양', '핵심교양', '학문기초교양', '일반교양']
    candidates = list(
        Course.objects.filter(
            Q(major=user.major) | Q(category__in=liberal_categories),
            semester_open__in=allowed_sems,
        )
        .exclude(course_code__in=excluded_codes)
        .exclude(name__in=excluded_names)
        .prefetch_related('offerings__schedules', 'prerequisites')
    )

    # 졸업요건 잔여학점 — 키는 (category, liberal_subtype, core_area) 트리플 (#47 Phase 2).
    # 교양 4종 + 핵심교양 4영역까지 별개 진척도.
    completed_credits_by_key = {}
    for h in user.course_histories.all():
        key = (h.category, h.liberal_subtype, h.core_area)
        completed_credits_by_key[key] = completed_credits_by_key.get(key, 0) + h.credits
    remaining_by_cat = {}  # 변수명은 호환 유지, 값 키는 트리플
    if user.major and user.admission_year:
        requirements = list(GraduationRequirement.objects.filter(
            department=user.major, admission_year=user.admission_year,
        ))
        # 자유선택 overflow 합산 — 다른 카테고리 초과분이 자유선택 채움 (graduation_requirements.md §6)
        _apply_free_election_overflow(completed_credits_by_key, requirements)
        for req in requirements:
            key = (req.category, req.liberal_subtype, req.core_area)
            done = completed_credits_by_key.get(key, 0)
            remaining_by_cat[key] = max(0, req.required_credits - done)

    # 이수 Course.id set — plan_completed_ids의 시작점 (선수과목 검사용)
    completed_ids = set(
        Course.objects.filter(course_code__in=taken_codes).values_list('id', flat=True)
    )

    # 선수과목 인덱스 한 번에 — 루프 안에서 매번 쿼리 안 날리도록
    prereq_ids_by_course_id = {}
    for cp in CoursePrerequisite.objects.filter(
        course__in=candidates,
    ).values('course_id', 'prerequisite_id'):
        prereq_ids_by_course_id.setdefault(cp['course_id'], set()).add(cp['prerequisite_id'])

    first_year, first_sem = _curriculum_first_slot(user)

    return {
        'candidates': candidates,
        'completed_ids': completed_ids,
        'remaining_by_cat': remaining_by_cat,
        'prereq_ids_by_course_id': prereq_ids_by_course_id,
        'first_year': first_year,
        'first_sem': first_sem,
        'remaining_semesters': _remaining_regular_semesters(user, first_year, first_sem),
        'interest_categories': interest_categories,
    }


def _build_single_plan(context, *, user, max_credits, category_weights, interest_weight,
                       include_summer, include_winter):
    """한 변형 plan 빌드 — 학기마다 점수 계산 후 학점 상한까지 채움.

    선수과목 정책: hard filter (5.3.1과 다름). 같은 plan 안에서 prereq 학기가
    먼저 와야 함. 미래 학기를 미리 계획하는 5.3.2 성격상 자연스러움.
    """
    remaining_by_cat = dict(context['remaining_by_cat'])  # 학기마다 갱신
    plan_used_codes = set()                                # 이 plan 안에서 추천된 과목
    plan_used_names = set()                                # 같은 이름 다른 코드 중복 방지 (학칙 §9, #47)
    plan_completed_ids = set(context['completed_ids'])     # 사용자 이수 + plan 진행분

    user_regular_semester = regular_semester(user.semester)
    year, sem = context['first_year'], context['first_sem']
    regular_count = 0                                       # 정규학기만 카운트
    semesters = []

    while regular_count < context['remaining_semesters']:
        # 이 학기 후보 — 학기 슬롯 일치 + 미사용 + (같은 학과면) prereq 충족
        eligible = []
        for course in context['candidates']:
            if course.course_code in plan_used_codes:
                continue
            if course.name in plan_used_names:              # 같은 이름 다른 코드 중복 방지 (#47)
                continue
            if course.semester_open != sem:                 # 이번 학기에 안 열림
                continue
            prereq_ids = context['prereq_ids_by_course_id'].get(course.id, set())
            # 같은 학과 학생만 prereq 강제 (타과생은 5.3.1과 동일하게 자유)
            if user.major and course.major == user.major and prereq_ids:
                if not prereq_ids.issubset(plan_completed_ids):
                    continue
            eligible.append(course)

        # 잔여 카테고리 매 학기 갱신 — 추천 진행분이 차감된 상태. 키는 (category, liberal_subtype, core_area)
        short_cats = {key for key, rem in remaining_by_cat.items() if rem > 0}

        scored = []
        for course in eligible:
            base = calculate_recommendation_score(
                course,
                user_grade=user.grade,
                user_semester=user_regular_semester,
                user_major=user.major,
                user_interest_categories=context['interest_categories'],
                short_categories=short_cats,
                completed_course_ids=plan_completed_ids,
                course_prerequisite_ids=context['prereq_ids_by_course_id'].get(course.id, set()),
                course_tags=course.tags,
            )
            # 카테고리 가중치 — 1.0이면 영향 없음. 1.5면 해당 카테고리 강력 우선
            cat_w = category_weights.get(course.category, 1.0)
            extra = (cat_w - 1.0) * BONUS_MAJOR_REQUIRED        # 가산 기준값(25)에 비례
            # 관심사 가중치 — 매칭된 경우에만 추가 스케일
            if interest_weight != 1.0 and course.tags:
                if set(course.tags) & context['interest_categories']:
                    extra += (interest_weight - 1.0) * BONUS_INTEREST_MATCH
            scored.append((base + extra, course))

        # 점수 DESC → 카테고리 우선순위 → course_code (5.3.1과 동일 키)
        scored.sort(key=lambda x: (
            -x[0], CATEGORY_PRIORITY.get(x[1].category, 99), x[1].course_code,
        ))

        sem_courses = []
        sem_credits = 0

        def _commit(course):
            # 채움 phase 공용 — sem 상태 + plan 누적 + 카테고리 잔여 동기화
            sem_courses.append(course)
            plan_used_codes.add(course.course_code)
            plan_used_names.add(course.name)             # 같은 이름 다른 코드 후속 학기 제외
            plan_completed_ids.add(course.id)            # 다음 학기 prereq 검사용
            cat_key = (course.category, course.liberal_subtype, course.core_area)
            if cat_key in remaining_by_cat:
                remaining_by_cat[cat_key] = max(0, remaining_by_cat[cat_key] - course.credits)

        # Phase 1 — 전공선택 쿼터 우선 채움 (#112): 학기당 최소 6학점.
        # score-greedy(Phase 2)가 전공필수·교양 backlog로 18학점 다 먹어버리는 케이스에서
        # 전공선택이 0건이 되는 갭 보완. 잔여 0이면 short_cats에서 빠져 이 phase skip.
        major_elective_target = min(
            MAJOR_ELECTIVE_QUOTA_CREDITS,
            remaining_by_cat.get(KEY_MAJOR_ELECTIVE, 0),
        )
        if major_elective_target > 0:
            elec_credits = 0
            for _score, course in scored:
                if elec_credits >= major_elective_target:
                    break
                if course.category != '전공선택':
                    continue
                if sem_credits + course.credits > max_credits:
                    continue
                _commit(course)
                sem_credits += course.credits
                elec_credits += course.credits

        # Phase 2 — 학점 상한까지 score-greedy 채움. 전공선택 쿼터분은 이미 plan_used_codes
        # 안에 있어 자동 skip.
        for _score, course in scored:
            if course.course_code in plan_used_codes:
                continue
            if sem_credits + course.credits > max_credits:
                continue
            _commit(course)
            sem_credits += course.credits

        if sem_courses:
            semesters.append({
                'year': year, 'semester': sem,
                'courses': sem_courses,
            })

        # 정규학기만 카운트 — 계절학기는 부수
        if sem in (1, 2):
            regular_count += 1

        year, sem = _next_curriculum_slot(
            year, sem, include_summer=include_summer, include_winter=include_winter,
        )

    return semesters
