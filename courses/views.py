from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from .schemas import CurriculumRecommendResponseSerializer
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Course, CourseOffering
from .serializers import (
    CompletionStatusSerializer,
    CourseListSerializer,
    CourseOfferingListSerializer,
    CurriculumPlanSerializer,
    NextSemesterRecommendationSerializer,
)
from .serializers import (
    CareerRoadmapSerializer,
    ExchangeGuideSerializer,
    RecommendationSectionsSerializer,
    StudyTipsSerializer,
)
from .exchange_guide import build_exchange_guide
from .study_tips import build_study_tips
from .services import (
    build_career_roadmap_sections,
    build_completion_status,
    build_next_semester_sections,
    generate_curriculum_plans,
    recommend_next_semester_courses,
)


# 과목 검색
@extend_schema(
    parameters=[
        OpenApiParameter(
            'q', OpenApiTypes.STR, OpenApiParameter.QUERY,
            description='과목명 또는 학수번호 부분 일치 검색',
        ),
        OpenApiParameter(
            'college', OpenApiTypes.STR, OpenApiParameter.QUERY,
            description='대학명 정확 일치 (예: 반도체·ICT대학)',
        ),
        OpenApiParameter(
            'department', OpenApiTypes.STR, OpenApiParameter.QUERY,
            description='학부명 정확 일치 (예: 컴퓨터정보통신공학부)',
        ),
        OpenApiParameter(
            'major', OpenApiTypes.STR, OpenApiParameter.QUERY,
            description='전공명 정확 일치',
        ),
        OpenApiParameter(
            'category', OpenApiTypes.STR, OpenApiParameter.QUERY,
            description='이수 구분 정확 일치 (전공필수/전공선택/공통교양/핵심교양/학문기초교양/일반교양/자유선택)',
        ),
        OpenApiParameter(
            'credits', OpenApiTypes.INT, OpenApiParameter.QUERY,
            description='학점 수 정확 일치',
        ),
        OpenApiParameter(
            'year_open', OpenApiTypes.INT, OpenApiParameter.QUERY,
            description='권장 수강 학년 (1~4, 0=전학년)',
        ),
        OpenApiParameter(
            'semester_open', OpenApiTypes.INT, OpenApiParameter.QUERY,
            description='권장 수강 학기 (1/2/3/4 — spec 5.3.2 매핑)',
        ),
    ]
)
class CourseSearchView(ListAPIView):
    """GET /api/v1/courses/ - 과목 검색 (페이지네이션 적용)"""
    permission_classes = [IsAuthenticated]
    serializer_class = CourseListSerializer

    def get_queryset(self):
        # course_code는 유니크 PK 역할이라 페이지 간 순서 안정성 확보용 정렬 키
        queryset = Course.objects.prefetch_related('schedules', 'prerequisites').order_by('course_code')

        params = self.request.query_params
        q = params.get('q')
        college = params.get('college')
        department = params.get('department')
        major = params.get('major')
        category = params.get('category')
        credits = params.get('credits')
        year_open = params.get('year_open')
        semester_open = params.get('semester_open')

        if q:
            queryset = queryset.filter(
                Q(name__icontains=q) | Q(course_code__icontains=q)
            )
        if college:
            queryset = queryset.filter(college=college)
        if department:
            queryset = queryset.filter(department=department)
        if major:
            queryset = queryset.filter(major=major)
        if category:
            queryset = queryset.filter(category=category)
        if credits:
            queryset = queryset.filter(credits=int(credits))
        if year_open:
            queryset = queryset.filter(year_open=int(year_open))
        if semester_open:
            queryset = queryset.filter(semester_open=int(semester_open))

        return queryset


@extend_schema(
    parameters=[
        OpenApiParameter(
            'query', OpenApiTypes.STR, OpenApiParameter.QUERY,
            description='강의명·과목코드·교수명 부분 일치 검색',
        ),
        OpenApiParameter(
            'year', OpenApiTypes.INT, OpenApiParameter.QUERY,
            description='개설 연도 정확 일치 (예: 2026). 미지정 시 전체',
        ),
        OpenApiParameter(
            'semester', OpenApiTypes.INT, OpenApiParameter.QUERY,
            description='개설 학기 정확 일치 (1/2/3/4). 미지정 시 전체',
        ),
    ]
)
class CourseOfferingSearchView(ListAPIView):
    """GET /api/v1/courses/offerings/ — 분반 단위 강의 검색 (#149).

    한 카드 = 한 offering. 응답의 `id` 값을 그대로
    `POST /api/v1/accounts/current-courses/`의 `offering_id`로 보내면
    서버가 CurrentCourse의 7개 평문 필드를 자동 hydrate.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = CourseOfferingListSerializer

    def get_queryset(self):
        qs = (
            CourseOffering.objects
            .select_related('course')
            .prefetch_related('schedules')
        )
        params = self.request.query_params
        query = (params.get('query') or '').strip()
        year = params.get('year')
        semester = params.get('semester')
        if year:
            qs = qs.filter(year=int(year))
        if semester:
            qs = qs.filter(semester=int(semester))
        if query:
            qs = qs.filter(
                Q(course__name__icontains=query)
                | Q(course__course_code__icontains=query)
                | Q(professor__icontains=query)
            )
        return qs.order_by('-year', '-semester', 'course__course_code', 'section_no')


# 이수현황
class CompletionStatusView(APIView):
    """GET /api/v1/courses/status/ - 이수현황 분석"""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary='졸업요건 대비 이수현황 조회',
        description=(
            '전체 이수학점은 `total_completed`를 사용합니다. '
            '다른 분류의 초과학점은 자유선택 요건에도 인정되므로 분류별 이수학점의 합은 전체 이수학점과 다를 수 있습니다.\n\n'
            '예를 들어 졸업요건이 130학점이고 전공필수 과목만 45학점 이수한 경우, '
            '전공필수 요건이 42학점이면 전공필수에는 45학점, 자유선택에는 3학점이 표시됩니다. '
            '이때 `total_completed`는 45이고 `total_remaining`은 85입니다.'
        ),
        responses={200: CompletionStatusSerializer},
    )
    def get(self, request):
        # 집계 로직은 services.build_completion_status로 추출 — chat tool과 공유 (#브리핑).
        data = build_completion_status(request.user)
        serializer = CompletionStatusSerializer(data)
        return Response(serializer.data)


# 졸업까지 진척도 (spec 5.3.5)
# 다음학기 추천
class NextSemesterRecommendView(APIView):
    """
    GET /api/v1/courses/recommend/next/ - 다음학기 수강과목 추천 (spec 5.3.1, #36)

    spec 5.3.1 규칙 기반 점수 알고리즘으로 정렬된 단일 리스트 응답.
    Hard Filter(이수/수강 중 + 학기 Offering 매칭)는 services에서 처리,
    Soft Constraint는 점수에 반영.

    쿼리 파라미터 (선택):
      year     — 추천 대상 연도 (예: 2026)
      semester — 추천 대상 학기 (1/2/3/4)
      미지정 시 사용자의 현재 학기 기반 자동 결정 (services 참조).
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                'year', OpenApiTypes.INT, OpenApiParameter.QUERY,
                description='추천 대상 연도 (예: 2026). 미지정 시 사용자 현재 학기 기반 자동.',
            ),
            OpenApiParameter(
                'semester', OpenApiTypes.INT, OpenApiParameter.QUERY,
                description='추천 대상 학기 (1/2/3/4). 미지정 시 자동. spec 5.3.2 매핑.',
                enum=[1, 2, 3, 4],
            ),
        ],
        responses={200: NextSemesterRecommendationSerializer(many=True), 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        target_year, target_semester = self._parse_term(request)
        if isinstance(target_year, Response):
            return target_year  # 검증 에러 응답 그대로 반환

        # services 레이어에서 점수 계산 + 정렬까지 마친 (score, Course) 튜플 리스트
        results = recommend_next_semester_courses(
            request.user,
            target_year=target_year,
            target_semester=target_semester,
        )

        # 응답 dict 변환 — services가 target term offerings(+schedules) prefetch 완료 (#111).
        items = [
            {
                'score': score,
                'course_code': course.course_code,
                'name': course.name,
                'category': course.category,
                'credits': course.credits,
                'offerings': _offerings_payload(course, target_year, target_semester),
                'core_area': course.core_area,  # 핵심·공통교양 4영역 식별자 (#113)
            }
            for score, course in results
        ]

        serializer = NextSemesterRecommendationSerializer(items, many=True)
        return Response(serializer.data)

    @staticmethod
    def _parse_term(request):
        """?year=&semester= 파싱. 미지정은 (None, None) — services에서 자동 결정.

        잘못된 형식은 (400 Response, None) 반환. semester는 1/2/3/4만 허용.
        """
        year_raw = request.query_params.get('year')
        sem_raw = request.query_params.get('semester')
        try:
            year = int(year_raw) if year_raw not in (None, '') else None
            sem = int(sem_raw) if sem_raw not in (None, '') else None
        except ValueError:
            return Response(
                {'detail': 'year/semester는 정수여야 합니다.'},
                status=status.HTTP_400_BAD_REQUEST,
            ), None
        if sem is not None and sem not in (1, 2, 3, 4):
            return Response(
                {'detail': 'semester는 1/2/3/4 중 하나여야 합니다.'},
                status=status.HTTP_400_BAD_REQUEST,
            ), None
        return year, sem


class NextSemesterSectionsView(APIView):
    """GET /api/v1/courses/recommend/next/sections/ — 수강신청 테마 상세 2섹션 추천 (#164).

    spec 5.3.1 추천 엔진 위에 Figma 테마 상세(160-1144) ③ '수강 과목 권장 사항'을 위한
    2섹션 조합 응답. 챗 tool(get_next_semester_courses)과 같은 풀에서 뽑아 추천이 어긋나지 않음.

    응답:
      {
        "target_year": int, "target_semester": int,
        "interest_courses": [ {RecommendedCourse}, ... ],  # 관심분야 추천 (관심사 키워드 ↔ 과목명)
        "linked_courses":   [ {RecommendedCourse}, ... ]   # 지난학기 맞춤형 (후수과목 우선)
      }

    쿼리 파라미터 (선택): year / semester — 미지정 시 현재 학기 기반 자동 (NextSemesterRecommendView와 동일).
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                'year', OpenApiTypes.INT, OpenApiParameter.QUERY,
                description='추천 대상 연도. 미지정 시 자동.',
            ),
            OpenApiParameter(
                'semester', OpenApiTypes.INT, OpenApiParameter.QUERY,
                description='추천 대상 학기 (1/2/3/4). 미지정 시 자동.',
                enum=[1, 2, 3, 4],
            ),
        ],
        responses={200: RecommendationSectionsSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        # 학기 파싱은 다음학기 추천 뷰와 동일 규칙 재사용 (400 검증 포함)
        target_year, target_semester = NextSemesterRecommendView._parse_term(request)
        if isinstance(target_year, Response):
            return target_year  # 검증 에러 그대로 반환

        sections = build_next_semester_sections(
            request.user,
            target_year=target_year,
            target_semester=target_semester,
        )
        # interest/linked는 Course 인스턴스 리스트 — RecommendedCourseSerializer가
        # offerings(target 학기 prefetch분)·core_area를 직렬화.
        serializer = RecommendationSectionsSerializer(sections)
        return Response(serializer.data)


class CareerRoadmapView(APIView):
    """GET /api/v1/courses/recommend/career/roadmap/ — 취업·진로 로드맵 테마 상세 (#171).

    Figma 221-5848 '나의 취업·진로 로드맵'. 대부분 진로 도메인 지식(LLM 영역)이라
    career_roadmap.py 직무별 템플릿으로 채우되, 계산 가능한 두 조각만 grounded:
      ② 전공 기초 status (졸업요건) / ③ STEP 5 학기 전략 (5.3.1 추천).

    응답: {target_job, note, target_year, target_semester, advice, readiness, roadmap, quick_questions}.
    직무 미입력/미지원 시 note 머신 코드(NO_CAREER_GOAL / UNSUPPORTED_CAREER_GOAL) + 빈 값.

    쿼리 파라미터 (선택): year / semester — STEP 5 추천 대상 학기. 미지정 시 자동.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                'year', OpenApiTypes.INT, OpenApiParameter.QUERY,
                description='STEP 5 추천 대상 연도. 미지정 시 자동.',
            ),
            OpenApiParameter(
                'semester', OpenApiTypes.INT, OpenApiParameter.QUERY,
                description='STEP 5 추천 대상 학기 (1/2/3/4). 미지정 시 자동.',
                enum=[1, 2, 3, 4],
            ),
        ],
        responses={200: CareerRoadmapSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        # 학기 파싱은 다음학기 추천 뷰와 동일 규칙 재사용 (400 검증 포함)
        target_year, target_semester = NextSemesterRecommendView._parse_term(request)
        if isinstance(target_year, Response):
            return target_year  # 검증 에러 그대로 반환

        data = build_career_roadmap_sections(
            request.user,
            target_year=target_year,
            target_semester=target_semester,
        )
        # roadmap[].courses 는 Course 인스턴스 리스트 — RecommendedCourseSerializer가
        # target 학기 prefetch된 offerings·core_area를 직렬화.
        serializer = CareerRoadmapSerializer(data)
        return Response(serializer.data)


class ExchangeGuideView(APIView):
    """GET /api/v1/courses/exchange-guide/ — 교환학생·해외 인턴십 가이드 테마 상세 (spec 5.3.9, #180).

    Figma 221-6066. #171 로드맵의 형제 화면이나 개인화 축이 다름 — target_job이 아니라
    학년·학기(메인) + 관심사(보조). 받쳐줄 추천 엔진 없는 진로 판단 콘텐츠라 전부 규칙 기반
    템플릿(LLM 없음). 학년·학기는 온보딩 필수값이라 쿼리 파라미터·미입력 분기 없음.

    응답: {advice, necessity, evaluation, current_recommendation, quick_questions}.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ExchangeGuideSerializer})
    def get(self, request):
        data = build_exchange_guide(request.user)
        return Response(ExchangeGuideSerializer(data).data)


class StudyTipsView(APIView):
    """GET /api/v1/courses/study-tips/ — 학업 스트레스 & 시간관리 꿀팁 테마 상세 (#190).

    Figma 119-1036 "학업 스트레스 & 시간관리 꿀팁" 카드 진입 화면. 받쳐줄 추천 엔진도,
    개인화 축도 없는 보편 조언 콘텐츠라 정적 상수를 그대로 내보낸다 (LLM·요청별 분기 없음).
    인증만 요구하고 사용자 신호는 쓰지 않음.

    응답: {advice, sections, quick_questions}.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: StudyTipsSerializer})
    def get(self, request):
        data = build_study_tips()
        return Response(StudyTipsSerializer(data).data)


# 카테고리 → 응답 키 매핑 (spec 5.3.2 4키 분리, #25)
#   일반선택은 4키 밖이라 추천 결과에서 제외됨 (이슈 #25 명시)
# 5.3.2 응답 7키 분리 — 학칙 7분류 1:1 매핑 (#47 Phase 3).
# 학생이 영역 구분 직접 볼 수 있도록 7키 각각으로 분리.
_CATEGORY_TO_KEY = {
    '전공필수': 'major_required',
    '전공선택': 'major_elective',
    '공통교양': 'liberal_common',
    '핵심교양': 'liberal_core',
    '학문기초교양': 'liberal_foundation',
    '일반교양': 'liberal_general',
    '자유선택': 'free_elective',
}


def _offerings_payload(course, year, semester):
    """course의 분반 중 (year, semester) 매칭분만 추출 → 응답 dict (#111).

    services가 이미 prefetch한 course.offerings를 그대로 사용. 미래 학기 등
    DB에 offering이 없는 경우 빈 배열을 반환 (프론트는 시간 정보 없는 추천으로 처리).
    """
    return [
        {
            'id': off.id,
            'section_no': off.section_no,
            'professor': off.professor,
            'is_online': off.is_online,   # 사이버강의면 schedules 빈 배열, 시간영역 "사이버강의" (#222)
            'schedules': [
                {
                    'day_of_week': s.day_of_week,
                    'start_time': s.start_time,
                    'end_time': s.end_time,
                    'room': s.room,
                }
                for s in off.schedules.all()
            ],
        }
        for off in course.offerings.all()
        if off.year == year and off.semester == semester
    ]


def _serialize_course(course, year, semester):
    return {
        'course_code': course.course_code,
        'name': course.name,
        'category': course.category,
        'credits': course.credits,
        'offerings': _offerings_payload(course, year, semester),
        'core_area': course.core_area,  # 핵심·공통교양 4영역 식별자 (#113)
    }


def _split_semester_by_category(semester):
    """학기 dict의 courses 리스트를 학칙 7키로 분리 (#47 Phase 3).

    빈 카테고리도 키 유지 (빈 배열) — 프론트가 키 존재 체크 안 해도 됨.
    매핑에 없는 카테고리(있다면 카테고리 자체 결함)는 응답에서 누락 + 로그 X (silent).
    """
    year, sem = semester['year'], semester['semester']
    buckets = {key: [] for key in _CATEGORY_TO_KEY.values()}
    for course in semester['courses']:
        key = _CATEGORY_TO_KEY.get(course.category)
        if key:
            buckets[key].append(_serialize_course(course, year, sem))
    return {
        'year': year,
        'semester': sem,
        **buckets,
    }


# 졸업까지 전체 커리큘럼 추천
class CurriculumRecommendView(APIView):
    """POST /api/v1/courses/recommend/curriculum/ - 전체 커리큘럼 추천 (spec 5.3.2, #25)

    Body (모두 옵셔널, 없으면 합리적 기본값):
      - max_credits        : int, 학기당 학점 상한 베이스 (기본 18)
      - category_weights   : {카테고리: float}, 카테고리 가중치 배수 (기본 모두 1.0)
      - interest_weight    : float, 관심사 매칭 가중치 배수 (기본 1.0)
      - include_summer     : bool, 추천 기간의 정규학기 사이에 하계(semester_open=3) 포함. 8월 졸업 직전 하계는 제외 (기본 false)
      - include_winter     : bool, 동계 계절학기(semester_open=4) 포함 (기본 false)
      - num_plans          : int, 변형 plan 개수 2~5 (기본 3)

    응답:
      {
        "plans": [
          {
            "plan_number": int, "max_credits": int,
            "semesters": [
              {
                "year": int, "semester": int,         # semester: 1/2/3/4
                "major_required": [...], "major_elective": [...],
                "liberal_common": [...], "liberal_core": [...],
                "liberal_foundation": [...], "liberal_general": [...],
                "free_elective": [...]
              }, ...
            ]
          }, ...
        ],
        "note": "insufficient_data"   # fallback 발생 시에만 포함 (머신 코드, LLM이 사용자 표현 결정)
      }
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=OpenApiTypes.OBJECT,
        responses={200: CurriculumRecommendResponseSerializer},
    )
    def post(self, request):
        body = request.data or {}

        plans = generate_curriculum_plans(
            request.user,
            max_credits=int(body.get('max_credits') or 18),
            category_weights=body.get('category_weights') or {},
            interest_weight=float(body.get('interest_weight') or 1.0),
            include_summer=bool(body.get('include_summer', False)),
            include_winter=bool(body.get('include_winter', False)),
            num_plans=int(body.get('num_plans') or 3),
        )

        # 학기별 4 카테고리 분리
        payload = [
            {
                'plan_number': p['plan_number'],
                'max_credits': p['max_credits'],
                'semesters': [_split_semester_by_category(s) for s in p['semesters']],
            }
            for p in plans
        ]
        serializer = CurriculumPlanSerializer(payload, many=True)

        response = {'plans': serializer.data}
        # Fallback — spec은 최소 2안이지만, 데이터 부족 시 복제 X.
        # note는 머신 코드로 — 사용자 표현은 LLM/프론트가 결정 (#25)
        if len(plans) < 2:
            response['note'] = 'insufficient_data'
        return Response(response)
