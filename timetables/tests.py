from datetime import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APITestCase

from courses.models import (
    Course,
    CourseOffering,
    CourseSchedule,
    TIMETABLE_SLOT_BITS_PER_DAY,
)
from timetables.models import UserPreference
from timetables.services.pipeline import (
    PREFERENCE_FIELDS,
    get_or_create_preference,
    merge_prefs,
    recommend_timetables,
)

User = get_user_model()
from timetables.services.combining import (
    generate_combinations,
    group_offerings_by_course,
)
from timetables.codes import Reason
from timetables.services.filtering import (
    expand_to_offerings,
    filter_offerings_by_prefs,
    passes_prefs_hard_filter,
)
from timetables.services.diversity import (
    JACCARD_THRESHOLD,
    jaccard,
    select_diverse_top,
)
from timetables.services.scoring import (
    BONUS_BACKLOG_COVER,
    BONUS_LUNCH_BREAK,
    BONUS_NO_MORNING,
    BONUS_OFF_DAY,
    PENALTY_CREDIT_LOW,
    days_without_class,
    has_evening,
    has_lunch_break,
    has_morning,
    score_combination,
)
from timetables.utils.conflict import (
    has_any_conflict,
    is_compatible,
    merge_bitmaps,
)


def _make_course(**overrides):
    defaults = dict(
        course_code='CSE_T001',
        name='시간표테스트과목',
        college='ICT융합대학',
        department='컴퓨터정보통신공학부',
        major='컴퓨터공학전공',
        category='전공필수',
        credits=3,
        year_open=1,
        semester_open=1,
    )
    defaults.update(overrides)
    return Course.objects.create(**defaults)


def _make_offering(course, section_no='01', year=2026, semester=1):
    return CourseOffering.objects.create(
        course=course,
        year=year,
        semester=semester,
        section_no=section_no,
    )


def _add_schedule(offering, day, start, end):
    return CourseSchedule.objects.create(
        course=offering.course,
        offering=offering,
        day_of_week=day,
        start_time=start,
        end_time=end,
    )


def _make_user(email='student@mju.ac.kr', **overrides):
    defaults = dict(
        password='testpass123',
        name='홍길동',
        grade=2,
        semester=2,
        admission_year=2024,
        graduation_year=2027,
        graduation_month=8,
        major='컴퓨터공학전공',
        is_email_verified=True,
        is_onboarding_completed=True,
    )
    defaults.update(overrides)
    return User.objects.create_user(email=email, **defaults)


# CourseOffering.time_bitmap (#97 5.3.6) 정확성 + combination-level helper 검증
class ConflictDetectionTests(TestCase):
    def test_단일_schedule_bitmap_정확(self):
        c = _make_course(course_code='CSE_T001')
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 50))  # 월 slot 2~5
        bits = o.time_bitmap
        # 월(day 0) slot 2,3,4,5 점유 → bit (0*32+2 ~ 0*32+5) 4개 set
        for slot in range(2, 6):
            self.assertNotEqual(bits & (1 << (0 * TIMETABLE_SLOT_BITS_PER_DAY + slot)), 0,
                                msg=f'slot {slot} 점유 비트 누락')
        # 점유 외 비트(slot 1, 6)는 0
        self.assertEqual(bits & (1 << (0 * TIMETABLE_SLOT_BITS_PER_DAY + 1)), 0)
        self.assertEqual(bits & (1 << (0 * TIMETABLE_SLOT_BITS_PER_DAY + 6)), 0)

    def test_여러_schedule_같은_offering_OR_합성(self):
        c = _make_course(course_code='CSE_T002')
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 0))  # 월 slot 2~3
        _add_schedule(o, '수', time(10, 0), time(11, 0))  # 수 slot 2~3
        bits = o.time_bitmap
        # 월(0) slot 2,3 + 수(2) slot 2,3 set
        self.assertNotEqual(bits & (1 << (0 * TIMETABLE_SLOT_BITS_PER_DAY + 2)), 0)
        self.assertNotEqual(bits & (1 << (2 * TIMETABLE_SLOT_BITS_PER_DAY + 2)), 0)
        # 화(1), 목(3) 비트는 0
        self.assertEqual(bits & (1 << (1 * TIMETABLE_SLOT_BITS_PER_DAY + 2)), 0)
        self.assertEqual(bits & (1 << (3 * TIMETABLE_SLOT_BITS_PER_DAY + 2)), 0)

    def test_75분_강의_보수적_ceil(self):
        """09:00-10:15 75분 강의 → 09:00-09:30, 09:30-10:00, 10:00-10:30 (3 slot) 점유."""
        c = _make_course(course_code='CSE_T003')
        o = _make_offering(c)
        _add_schedule(o, '화', time(9, 0), time(10, 15))
        bits = o.time_bitmap
        for slot in range(0, 3):
            self.assertNotEqual(bits & (1 << (1 * TIMETABLE_SLOT_BITS_PER_DAY + slot)), 0,
                                msg=f'화 slot {slot} 점유 비트 누락 (75분 보수적)')
        # 화 slot 3(10:30~)은 비점유
        self.assertEqual(bits & (1 << (1 * TIMETABLE_SLOT_BITS_PER_DAY + 3)), 0)

    def test_다른_요일_같은_시간_충돌_없음(self):
        c1 = _make_course(course_code='CSE_T010')
        c2 = _make_course(course_code='CSE_T011')
        o1 = _make_offering(c1)
        o2 = _make_offering(c2, section_no='02')
        _add_schedule(o1, '월', time(10, 0), time(11, 50))
        _add_schedule(o2, '화', time(10, 0), time(11, 50))
        self.assertTrue(is_compatible(o1.time_bitmap, o2.time_bitmap))

    def test_같은_요일_다른_시간_충돌_없음(self):
        c1 = _make_course(course_code='CSE_T020')
        c2 = _make_course(course_code='CSE_T021')
        o1 = _make_offering(c1)
        o2 = _make_offering(c2, section_no='02')
        _add_schedule(o1, '월', time(9, 0), time(10, 0))    # slot 0~1
        _add_schedule(o2, '월', time(10, 0), time(11, 0))   # slot 2~3 (인접, 안 겹침)
        self.assertTrue(is_compatible(o1.time_bitmap, o2.time_bitmap))

    def test_같은_요일_같은_시간_충돌(self):
        c1 = _make_course(course_code='CSE_T030')
        c2 = _make_course(course_code='CSE_T031')
        o1 = _make_offering(c1)
        o2 = _make_offering(c2, section_no='02')
        _add_schedule(o1, '월', time(10, 0), time(11, 50))
        _add_schedule(o2, '월', time(10, 0), time(11, 50))
        self.assertFalse(is_compatible(o1.time_bitmap, o2.time_bitmap))

    def test_부분_겹침_충돌(self):
        c1 = _make_course(course_code='CSE_T040')
        c2 = _make_course(course_code='CSE_T041')
        o1 = _make_offering(c1)
        o2 = _make_offering(c2, section_no='02')
        _add_schedule(o1, '월', time(10, 0), time(11, 50))   # slot 2~5
        _add_schedule(o2, '월', time(11, 0), time(12, 50))   # slot 4~7 (slot 4,5 겹침)
        self.assertFalse(is_compatible(o1.time_bitmap, o2.time_bitmap))

    def test_30분_경계_정확(self):
        """11:00 종료 vs 11:00 시작은 슬롯 경계 정확히 안 겹쳐야 함."""
        c1 = _make_course(course_code='CSE_T050')
        c2 = _make_course(course_code='CSE_T051')
        o1 = _make_offering(c1)
        o2 = _make_offering(c2, section_no='02')
        _add_schedule(o1, '월', time(10, 0), time(11, 0))   # slot 2~3
        _add_schedule(o2, '월', time(11, 0), time(12, 0))   # slot 4~5
        self.assertTrue(is_compatible(o1.time_bitmap, o2.time_bitmap))

    def test_has_any_conflict_3개_중_충돌(self):
        c = _make_course(course_code='CSE_T060')
        oA = _make_offering(_make_course(course_code='A'), section_no='A')
        oB = _make_offering(_make_course(course_code='B'), section_no='B')
        oC = _make_offering(_make_course(course_code='C'), section_no='C')
        _add_schedule(oA, '월', time(10, 0), time(11, 0))
        _add_schedule(oB, '화', time(10, 0), time(11, 0))
        _add_schedule(oC, '월', time(10, 30), time(11, 30))  # oA와 겹침
        bitmaps = [oA.time_bitmap, oB.time_bitmap, oC.time_bitmap]
        self.assertTrue(has_any_conflict(bitmaps))

    def test_has_any_conflict_충돌_없음(self):
        oA = _make_offering(_make_course(course_code='A'), section_no='A')
        oB = _make_offering(_make_course(course_code='B'), section_no='B')
        oC = _make_offering(_make_course(course_code='C'), section_no='C')
        _add_schedule(oA, '월', time(10, 0), time(11, 0))
        _add_schedule(oB, '화', time(10, 0), time(11, 0))
        _add_schedule(oC, '수', time(10, 0), time(11, 0))
        bitmaps = [oA.time_bitmap, oB.time_bitmap, oC.time_bitmap]
        self.assertFalse(has_any_conflict(bitmaps))

    def test_merge_bitmaps_N개_정확(self):
        oA = _make_offering(_make_course(course_code='A'), section_no='A')
        oB = _make_offering(_make_course(course_code='B'), section_no='B')
        _add_schedule(oA, '월', time(10, 0), time(11, 0))
        _add_schedule(oB, '화', time(10, 0), time(11, 0))
        merged = merge_bitmaps([oA.time_bitmap, oB.time_bitmap])
        self.assertEqual(merged, oA.time_bitmap | oB.time_bitmap)

    def test_DFS_백트래킹_XOR_정확(self):
        """OR로 push한 비트를 XOR로 pop하면 원래 상태 복귀."""
        oA = _make_offering(_make_course(course_code='A'), section_no='A')
        oB = _make_offering(_make_course(course_code='B'), section_no='B')
        _add_schedule(oA, '월', time(10, 0), time(11, 0))
        _add_schedule(oB, '화', time(10, 0), time(11, 0))
        acc = 0
        acc |= oA.time_bitmap  # push A
        acc |= oB.time_bitmap  # push B
        acc ^= oB.time_bitmap  # pop B
        self.assertEqual(acc, oA.time_bitmap)
        acc ^= oA.time_bitmap  # pop A
        self.assertEqual(acc, 0)

    def test_모르는_요일_skip(self):
        """토/일은 DAY_IDX 매핑에 없어 무시 (실제로는 DAY_CHOICES가 막아주지만 방어)."""
        c = _make_course(course_code='CSE_T070')
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 0))
        # 정상 schedule만 반영됨
        self.assertNotEqual(o.time_bitmap, 0)


# STEP 3 (분반 확장) + STEP 4 (prefs hard filter) 검증
class PipelineFilterTests(TestCase):
    def test_expand_to_offerings_여러_분반(self):
        c = _make_course(course_code='F001')
        o1 = _make_offering(c, section_no='01')
        o2 = _make_offering(c, section_no='02')
        result = expand_to_offerings([c], 2026, 1)
        self.assertEqual({o.id for o in result}, {o1.id, o2.id})

    def test_expand_to_offerings_학기_불일치_제외(self):
        c = _make_course(course_code='F002')
        target = _make_offering(c, section_no='01', year=2026, semester=1)
        _make_offering(c, section_no='02', year=2026, semester=2)   # 다른 학기
        _make_offering(c, section_no='03', year=2025, semester=1)   # 다른 연도
        result = expand_to_offerings([c], 2026, 1)
        self.assertEqual([o.id for o in result], [target.id])

    def test_expand_to_offerings_빈_입력(self):
        self.assertEqual(expand_to_offerings([], 2026, 1), [])

    def test_prefs_기본값_모두_통과(self):
        c = _make_course(course_code='F010')
        o = _make_offering(c)
        _add_schedule(o, '월', time(9, 0), time(10, 50))   # 1교시 시작
        # 모든 prefs default(false) → 통과
        self.assertTrue(passes_prefs_hard_filter(o, {}))

    def test_no_morning_1교시_제외(self):
        c = _make_course(course_code='F011')
        o = _make_offering(c)
        _add_schedule(o, '월', time(9, 0), time(10, 0))   # 09:00 시작 = 1교시
        self.assertFalse(passes_prefs_hard_filter(o, {'no_morning': True}))

    def test_no_morning_10시_시작은_통과(self):
        """경계: 10:00 정각 시작은 1교시 아님 → 통과."""
        c = _make_course(course_code='F012')
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 0))
        self.assertTrue(passes_prefs_hard_filter(o, {'no_morning': True}))

    def test_no_evening_18시_시작_제외(self):
        c = _make_course(course_code='F013')
        o = _make_offering(c)
        _add_schedule(o, '월', time(18, 0), time(19, 50))
        self.assertFalse(passes_prefs_hard_filter(o, {'no_evening': True}))

    def test_no_evening_17시30분_시작은_통과(self):
        """경계: 17:30 시작은 야간 아님 → 통과."""
        c = _make_course(course_code='F014')
        o = _make_offering(c)
        _add_schedule(o, '월', time(17, 30), time(19, 20))
        self.assertTrue(passes_prefs_hard_filter(o, {'no_evening': True}))

    def test_banned_days_요일_매칭_제외(self):
        c = _make_course(course_code='F015')
        o = _make_offering(c)
        _add_schedule(o, '금', time(10, 0), time(11, 50))
        self.assertFalse(passes_prefs_hard_filter(o, {'banned_days': ['금']}))

    def test_banned_days_요일_미매칭_통과(self):
        c = _make_course(course_code='F016')
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 50))
        self.assertTrue(passes_prefs_hard_filter(o, {'banned_days': ['금']}))

    def test_복합_prefs_하나라도_위반시_제외(self):
        """월수 10-11시 강의 + no_morning false + banned=['수'] → 수 요일 매칭으로 제외."""
        c = _make_course(course_code='F017')
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 0))
        _add_schedule(o, '수', time(10, 0), time(11, 0))
        self.assertFalse(passes_prefs_hard_filter(o, {'banned_days': ['수']}))

    def test_filter_offerings_by_prefs_배치(self):
        c1 = _make_course(course_code='F020')
        c2 = _make_course(course_code='F021')
        c3 = _make_course(course_code='F022')
        good = _make_offering(c1, section_no='F100')
        bad_morning = _make_offering(c2, section_no='F101')
        bad_banned = _make_offering(c3, section_no='F102')
        _add_schedule(good, '월', time(10, 0), time(11, 0))
        _add_schedule(bad_morning, '월', time(9, 0), time(10, 0))    # 1교시
        _add_schedule(bad_banned, '금', time(10, 0), time(11, 0))    # banned 요일
        prefs = {'no_morning': True, 'banned_days': ['금']}
        result = filter_offerings_by_prefs([good, bad_morning, bad_banned], prefs)
        self.assertEqual([o.id for o in result], [good.id])


# STEP 5 (DFS 조합 생성) 검증
class CombinationGenerationTests(TestCase):
    def test_빈_후보_빈_결과(self):
        self.assertEqual(list(generate_combinations([], max_credits=18)), [])

    def test_단일_후보_한_조합(self):
        c = _make_course(course_code='G001', credits=3)
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 0))
        result = list(generate_combinations([o], max_credits=18))
        self.assertEqual(result, [(o,)])

    def test_충돌없는_2개_3개_non_empty_조합(self):
        """2개 후보 → DFS가 {a}, {b}, {a,b} 세 non-empty 조합 yield."""
        c1 = _make_course(course_code='G010', credits=3)
        c2 = _make_course(course_code='G011', credits=3)
        o1 = _make_offering(c1, section_no='G10')
        o2 = _make_offering(c2, section_no='G11')
        _add_schedule(o1, '월', time(10, 0), time(11, 0))
        _add_schedule(o2, '화', time(10, 0), time(11, 0))
        combos = list(generate_combinations([o1, o2], max_credits=18))
        sets = {frozenset(c) for c in combos}
        self.assertEqual(sets, {
            frozenset({o1}),
            frozenset({o2}),
            frozenset({o1, o2}),
        })

    def test_충돌_2개_각각만_조합(self):
        c1 = _make_course(course_code='G020', credits=3)
        c2 = _make_course(course_code='G021', credits=3)
        o1 = _make_offering(c1, section_no='G20')
        o2 = _make_offering(c2, section_no='G21')
        _add_schedule(o1, '월', time(10, 0), time(11, 0))
        _add_schedule(o2, '월', time(10, 30), time(11, 30))   # 겹침
        combos = list(generate_combinations([o1, o2], max_credits=18))
        sets = {frozenset(c) for c in combos}
        # {o1, o2} 조합은 절대 X
        self.assertNotIn(frozenset({o1, o2}), sets)
        self.assertEqual(sets, {frozenset({o1}), frozenset({o2})})

    def test_같은_course_두_분반_OR_차단(self):
        """같은 Course 분반 2개는 어떤 조합에도 동시 등장 X."""
        c = _make_course(course_code='G030', credits=3)
        o_a = _make_offering(c, section_no='G30A')
        o_b = _make_offering(c, section_no='G30B')
        _add_schedule(o_a, '월', time(10, 0), time(11, 0))
        _add_schedule(o_b, '화', time(10, 0), time(11, 0))   # 시간 안 겹쳐도 같은 course
        combos = list(generate_combinations([o_a, o_b], max_credits=18))
        for combo in combos:
            self.assertFalse(
                {o_a, o_b}.issubset(set(combo)),
                msg=f'같은 course 분반 둘 동시 선택됨: {combo}',
            )
        # {o_a}, {o_b} 둘 다 가능
        sets = {frozenset(c) for c in combos}
        self.assertEqual(sets, {frozenset({o_a}), frozenset({o_b})})

    def test_max_credits_가지치기(self):
        """4과목(각 3학점) 후보, max=9 → 4과목 조합 절대 X."""
        offerings = []
        for i in range(4):
            c = _make_course(course_code=f'G04{i}', credits=3)
            o = _make_offering(c, section_no=f'G04{i}')
            _add_schedule(o, '월', time(9 + i, 0), time(9 + i, 50))
            offerings.append(o)
        combos = list(generate_combinations(offerings, max_credits=9))
        # 최대 3과목 = 9학점까지만
        max_size = max(len(c) for c in combos)
        self.assertEqual(max_size, 3)
        # 모든 조합 학점 합 ≤ 9
        for combo in combos:
            self.assertLessEqual(sum(o.course.credits for o in combo), 9)

    def test_min_credits_미달_조합도_yield(self):
        """min_credits soft (DFS는 안 거름, 점수 단계에서 패널티) — #97 결정."""
        c = _make_course(course_code='G050', credits=3)
        o = _make_offering(c)
        _add_schedule(o, '월', time(10, 0), time(11, 0))
        combos = list(generate_combinations([o], max_credits=18))
        # 3학점짜리 단일 조합이 그대로 yield됨 (min 무관)
        self.assertEqual(combos, [(o,)])

    def test_group_offerings_by_course_묶음(self):
        c1 = _make_course(course_code='G060')
        c2 = _make_course(course_code='G061')
        a1 = _make_offering(c1, section_no='G60A')
        a2 = _make_offering(c1, section_no='G60B')
        b1 = _make_offering(c2, section_no='G61A')
        groups = group_offerings_by_course([a1, a2, b1])
        self.assertEqual(len(groups), 2)
        # 같은 course의 분반은 한 그룹
        for g in groups:
            ids = {o.course_id for o in g}
            self.assertEqual(len(ids), 1)


# STEP 6 (combination 점수 + reason_codes 발급) 검증
class CombinationScoringTests(TestCase):
    def _combo_one(self, *, code='S001', credits=3, day='월', start=time(10, 0), end=time(11, 0),
                   category='전공필수', tags=None):
        c = _make_course(course_code=code, credits=credits, category=category, tags=tags or [])
        o = _make_offering(c, section_no=code[:6])
        _add_schedule(o, day, start, end)
        return o

    def test_빈_prefs_과목점수합만(self):
        o = self._combo_one(code='S001')
        score, reasons, meta = score_combination(
            (o,), course_scores={o.course_id: 50}, prefs={},
        )
        # 과목 점수 50 + 1교시 없음(10시 시작) 가산 + min_credits 미달 패널티 (3 < 15)
        # 1교시 없음 -> +10 NO_MORNING + reason
        # 18시 이후 없음 -> +5 NO_EVENING + reason
        # credits 3 < min 15 -> -15 + CREDITS_BELOW_TARGET
        self.assertEqual(score, 50 + 10 + 5 - 15)
        codes = [r['code'] for r in reasons]
        self.assertIn(Reason.NO_MORNING_SATISFIED, codes)
        self.assertIn(Reason.NO_EVENING_SATISFIED, codes)
        self.assertIn(Reason.CREDITS_BELOW_TARGET, codes)
        self.assertEqual(meta['credits'], 3)

    def test_prefer_off_days_매칭_가산(self):
        # 월수 강의 → 화목금 공강. prefer_off_days=['금'] 매칭.
        o = self._combo_one(code='S010', day='월')
        prefs = {'prefer_off_days': ['금'], 'no_morning': True, 'no_evening': True, 'min_credits': 0}
        score, reasons, _ = score_combination(
            (o,), {o.course_id: 0}, prefs,
        )
        # 금 공강 가산 +15, no_morning/no_evening 명시되어 점수 가산 없음 (reason만)
        self.assertEqual(score, BONUS_OFF_DAY)
        codes = [r['code'] for r in reasons]
        self.assertIn(Reason.OFF_DAY_SATISFIED, codes)
        # 충족 요일 meta 확인
        off_day_meta = next(r for r in reasons if r['code'] == Reason.OFF_DAY_SATISFIED)['meta']
        self.assertEqual(off_day_meta['days'], ['금'])

    def test_no_morning_미명시_결과_좋으면_가산(self):
        """사용자가 no_morning 안 켰어도 결과적으로 1교시 없으면 안내성 가산."""
        o = self._combo_one(code='S020', start=time(10, 0))   # 1교시 아님
        prefs = {'min_credits': 0}   # no_morning 미명시
        score, reasons, _ = score_combination((o,), {o.course_id: 0}, prefs)
        # +BONUS_NO_MORNING +BONUS_NO_EVENING
        self.assertEqual(score, BONUS_NO_MORNING + 5)
        self.assertIn(Reason.NO_MORNING_SATISFIED, [r['code'] for r in reasons])

    def test_no_morning_명시시_가산X_reason만(self):
        o = self._combo_one(code='S021', start=time(10, 0))
        prefs = {'no_morning': True, 'min_credits': 0}
        score, reasons, _ = score_combination((o,), {o.course_id: 0}, prefs)
        # 명시했으니 가산 X, reason만 (no_evening은 미명시라 가산됨)
        self.assertEqual(score, 5)  # no_evening 가산만
        self.assertIn(Reason.NO_MORNING_SATISFIED, [r['code'] for r in reasons])

    def test_lunch_break_명시_충족시_가산(self):
        # 월 09:00-10:00 강의 → 12-14시 빈 → lunch_break 충족
        o = self._combo_one(code='S030', start=time(9, 0), end=time(10, 0))
        prefs = {'lunch_break': True, 'min_credits': 0}
        score, reasons, _ = score_combination((o,), {o.course_id: 0}, prefs)
        codes = [r['code'] for r in reasons]
        self.assertIn(Reason.LUNCH_BREAK_SATISFIED, codes)
        self.assertGreaterEqual(score, BONUS_LUNCH_BREAK)   # 다른 가산 더해질 수 있음

    def test_short_categories_cover_가산(self):
        o1 = self._combo_one(code='S040', category='전공필수')
        o2 = self._combo_one(code='S041', category='공통교양', day='화')
        short = {'전공필수', '공통교양'}
        score, reasons, _ = score_combination(
            (o1, o2), {o1.course_id: 0, o2.course_id: 0},
            prefs={'min_credits': 0}, short_categories=short,
        )
        codes = [r['code'] for r in reasons]
        self.assertIn(Reason.COVERS_SHORT_CATEGORIES, codes)
        cover_meta = next(r for r in reasons if r['code'] == Reason.COVERS_SHORT_CATEGORIES)['meta']
        self.assertEqual(set(cover_meta['categories']), short)
        self.assertGreaterEqual(score, BONUS_BACKLOG_COVER)

    def test_short_categories_부분_cover시_가산_X(self):
        o = self._combo_one(code='S050', category='전공필수')
        short = {'전공필수', '공통교양'}   # 공통교양 안 들음 → 부분 cover
        score, reasons, _ = score_combination(
            (o,), {o.course_id: 0}, prefs={'min_credits': 0}, short_categories=short,
        )
        codes = [r['code'] for r in reasons]
        self.assertNotIn(Reason.COVERS_SHORT_CATEGORIES, codes)

    def test_credits_범위_안_reason_가산X(self):
        # 15학점 = min, max=18 → 범위 안 (가산 없음, reason만)
        os = [self._combo_one(code=f'S06{i}', credits=3, day='월', start=time(9 + i * 2, 0),
                              end=time(9 + i * 2 + 1, 0)) for i in range(5)]
        prefs = {'min_credits': 15, 'max_credits': 18}
        scores = {o.course_id: 0 for o in os}
        score, reasons, meta = score_combination(tuple(os), scores, prefs)
        codes = [r['code'] for r in reasons]
        self.assertIn(Reason.CREDITS_IN_TARGET_RANGE, codes)
        self.assertNotIn(Reason.CREDITS_BELOW_TARGET, codes)
        self.assertEqual(meta['credits'], 15)

    def test_credits_미달_penalty(self):
        o = self._combo_one(code='S070', credits=3)
        prefs = {'min_credits': 15, 'max_credits': 18}
        score, reasons, _ = score_combination((o,), {o.course_id: 100}, prefs)
        # 100 + NO_MORNING + NO_EVENING - PENALTY_CREDIT_LOW
        self.assertEqual(score, 100 + 10 + 5 - PENALTY_CREDIT_LOW)
        self.assertIn(Reason.CREDITS_BELOW_TARGET, [r['code'] for r in reasons])

    def test_interest_매칭_reason(self):
        o = self._combo_one(code='S080', tags=['보안', 'AI'])
        prefs = {'min_credits': 0}
        score, reasons, _ = score_combination(
            (o,), {o.course_id: 0}, prefs,
            user_interest_categories={'보안', '데이터분석'},
        )
        codes = [r['code'] for r in reasons]
        self.assertIn(Reason.MATCHES_INTEREST_AREAS, codes)
        meta = next(r for r in reasons if r['code'] == Reason.MATCHES_INTEREST_AREAS)['meta']
        self.assertEqual(meta['count'], 1)
        self.assertEqual(meta['areas'], ['보안'])

    def test_has_lunch_break_helper_충족(self):
        """월 09:00-10:00 강의 후 12-14 전부 비어있음 → True."""
        o = self._combo_one(code='S090', start=time(9, 0), end=time(10, 0))
        self.assertTrue(has_lunch_break(o.time_bitmap))

    def test_has_lunch_break_helper_미충족(self):
        """월 12-14시 가득 차면 False."""
        o = self._combo_one(code='S091', start=time(12, 0), end=time(14, 0))
        self.assertFalse(has_lunch_break(o.time_bitmap))

    def test_has_morning_has_evening_helper(self):
        morning = self._combo_one(code='S100', start=time(9, 0), end=time(10, 0))
        evening = self._combo_one(code='S101', day='화', start=time(18, 0), end=time(19, 50))
        midday = self._combo_one(code='S102', day='수', start=time(14, 0), end=time(15, 0))
        self.assertTrue(has_morning(morning.time_bitmap))
        self.assertFalse(has_morning(midday.time_bitmap))
        self.assertTrue(has_evening(evening.time_bitmap))
        self.assertFalse(has_evening(midday.time_bitmap))
        self.assertIn('금', days_without_class(morning.time_bitmap))


# STEP 7 (Jaccard 다양성 dedup) 검증
class DiversityTests(TestCase):
    def test_jaccard_빈_빈(self):
        self.assertEqual(jaccard(set(), set()), 0.0)

    def test_jaccard_동일_집합(self):
        self.assertEqual(jaccard({1, 2, 3}, {1, 2, 3}), 1.0)

    def test_jaccard_disjoint(self):
        self.assertEqual(jaccard({1, 2}, {3, 4}), 0.0)

    def test_jaccard_부분_겹침(self):
        # |A∩B|=2, |A∪B|=4 → 0.5
        self.assertEqual(jaccard({1, 2, 3}, {2, 3, 4}), 0.5)

    def test_jaccard_6과목_1과목만_다름_위협_초과(self):
        a = set(range(1, 7))     # {1..6}
        b = {1, 2, 3, 4, 5, 7}   # 5개 동일, 1개 다름
        # |A∩B|=5, |A∪B|=7 → 5/7 ≈ 0.714 (임계값 0.7 이상)
        self.assertAlmostEqual(jaccard(a, b), 5/7, places=4)
        self.assertGreaterEqual(jaccard(a, b), JACCARD_THRESHOLD)

    def test_select_diverse_top_빈_입력(self):
        self.assertEqual(select_diverse_top([]), [])

    def test_select_diverse_top_단일(self):
        c = _make_course(course_code='D001')
        o = _make_offering(c, section_no='D001')
        result = select_diverse_top([(100, (o,))])
        self.assertEqual(result, [(100, (o,))])

    def test_select_diverse_top_모두_다른_조합_3개_선택(self):
        offerings = []
        for i in range(9):
            c = _make_course(course_code=f'D01{i}')
            o = _make_offering(c, section_no=f'D01{i}')
            offerings.append(o)
        # 3 조합, 서로 겹침 없음 (각 3개씩)
        combos = [
            (100, (offerings[0], offerings[1], offerings[2])),
            (90,  (offerings[3], offerings[4], offerings[5])),
            (80,  (offerings[6], offerings[7], offerings[8])),
        ]
        result = select_diverse_top(combos, n=3)
        self.assertEqual(len(result), 3)
        self.assertEqual([r[0] for r in result], [100, 90, 80])

    def test_select_diverse_top_5_6_동일_중복_제외(self):
        # 6개 offering, A=처음6 vs B=처음5+다른1 → jaccard=5/7≈0.714 ≥ 0.7
        offerings = []
        for i in range(7):
            c = _make_course(course_code=f'D02{i}')
            o = _make_offering(c, section_no=f'D02{i}')
            offerings.append(o)
        combos = [
            (100, tuple(offerings[:6])),                       # A
            (90,  tuple(list(offerings[:5]) + [offerings[6]])),# B — A와 유사도 0.714
            (80,  tuple(offerings[1:7])),                      # C — A와 유사도 5/7=0.714, B와 4/8=0.5
        ]
        result = select_diverse_top(combos, n=3)
        # A 선택, B 제외 (유사도 0.714 ≥ 0.7), C는 A와 0.714 ≥ 0.7 → 제외
        # 결과: A 하나만
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], 100)

    def test_select_diverse_top_2_4_다름_둘_다_선택(self):
        # |A∩B|=2, |A∪B|=4 → 0.5 < 0.7 → 별개
        offerings = []
        for i in range(4):
            c = _make_course(course_code=f'D03{i}')
            o = _make_offering(c, section_no=f'D03{i}')
            offerings.append(o)
        combos = [
            (100, (offerings[0], offerings[1], offerings[2])),
            (90,  (offerings[1], offerings[2], offerings[3])),   # 2개 공통
        ]
        result = select_diverse_top(combos, n=3)
        self.assertEqual(len(result), 2)
        self.assertEqual([r[0] for r in result], [100, 90])

    def test_select_diverse_top_n_제한(self):
        offerings = []
        for i in range(6):
            c = _make_course(course_code=f'D04{i}')
            o = _make_offering(c, section_no=f'D04{i}')
            offerings.append(o)
        combos = [
            (100, (offerings[0],)),
            (90,  (offerings[1],)),
            (80,  (offerings[2],)),
            (70,  (offerings[3],)),
        ]
        result = select_diverse_top(combos, n=2)
        self.assertEqual(len(result), 2)
        self.assertEqual([r[0] for r in result], [100, 90])

    def test_select_diverse_top_점수_DESC_정렬_가정_우선_채택(self):
        """caller가 정렬해서 넘긴 순서대로 처리됨 — 1번 항상 채택."""
        c1 = _make_course(course_code='D050')
        c2 = _make_course(course_code='D051')
        o1 = _make_offering(c1, section_no='D050')
        o2 = _make_offering(c2, section_no='D051')
        combos = [(100, (o1,)), (90, (o2,))]
        result = select_diverse_top(combos, n=3)
        # 두 조합 다 disjoint이라 둘 다 선택, 첫째 = 100
        self.assertEqual(result[0][0], 100)


# 파이프라인 오케스트레이터 (7-step 연결 + merge_prefs + get_or_create + fallback note) 검증
class PipelineTests(TestCase):
    def test_merge_prefs_payload_override(self):
        user = _make_user(email='m1@mju.ac.kr')
        pref = UserPreference.objects.create(
            user=user, max_credits=18, min_credits=15,
            prefer_off_days=['금'], no_morning=False,
        )
        # payload에 max_credits만 → 나머지는 DB값 유지
        merged = merge_prefs({'max_credits': 21}, pref)
        self.assertEqual(merged['max_credits'], 21)        # override
        self.assertEqual(merged['min_credits'], 15)        # DB 유지
        self.assertEqual(merged['prefer_off_days'], ['금'])  # DB 유지
        self.assertEqual(merged['no_morning'], False)      # DB 유지

    def test_merge_prefs_빈배열_명시_override(self):
        user = _make_user(email='m2@mju.ac.kr')
        pref = UserPreference.objects.create(user=user, prefer_off_days=['금'])
        # payload에 빈 배열 → 명시적 비활성 override
        merged = merge_prefs({'prefer_off_days': []}, pref)
        self.assertEqual(merged['prefer_off_days'], [])

    def test_merge_prefs_false_명시_override(self):
        user = _make_user(email='m3@mju.ac.kr')
        pref = UserPreference.objects.create(user=user, no_morning=True)
        merged = merge_prefs({'no_morning': False}, pref)
        self.assertEqual(merged['no_morning'], False)

    def test_get_or_create_preference_lazy_생성(self):
        user = _make_user(email='m4@mju.ac.kr')
        # 사전 row 없음
        self.assertFalse(UserPreference.objects.filter(user=user).exists())
        pref = get_or_create_preference(user)
        # 생성 + default 값
        self.assertTrue(UserPreference.objects.filter(user=user).exists())
        self.assertEqual(pref.max_credits, 18)
        self.assertEqual(pref.min_credits, 15)
        self.assertEqual(pref.prefer_off_days, [])
        self.assertFalse(pref.no_morning)

    def test_recommend_timetables_빈_후보_insufficient(self):
        """Course 자체 없음 → STEP 1·2에서 빈 결과 → INSUFFICIENT_CANDIDATES."""
        user = _make_user(email='m5@mju.ac.kr')
        result = recommend_timetables(user, year=2026, semester=1, payload={})
        self.assertEqual(result['plans'], [])
        self.assertEqual(result['note'], 'insufficient_candidates')

    def test_앞_다섯_분반이_금지_요일이면_여섯번째_분반_추천(self):
        user = _make_user()
        course = _make_course()
        for section in range(1, 6):
            offering = _make_offering(course, section_no=f'{section:02d}')
            _add_schedule(offering, '월', time(10), time(11))
        eligible = _make_offering(course, section_no='06')
        _add_schedule(eligible, '목', time(10), time(11))

        result = recommend_timetables(user, year=2026, semester=1, payload={'banned_days': ['월']})

        self.assertEqual([plan['offerings'] for plan in result['plans']], [[eligible]])

    def test_recommend_timetables_smoke_응답_구조(self):
        """최소 fixture로 1+ plan 반환 + 응답 키 구조 검증."""
        user = _make_user(email='m6@mju.ac.kr')
        # 3 Course × 3 학점 = 9, 시간 안 겹침
        for i in range(3):
            c = _make_course(course_code=f'P00{i}', credits=3)
            o = _make_offering(c, section_no=f'P00{i}')
            _add_schedule(o, ['월', '화', '수'][i], time(10, 0), time(11, 0))
        result = recommend_timetables(
            user, year=2026, semester=1,
            payload={'min_credits': 0},   # 학점 미달 패널티 회피
        )
        self.assertIn('plans', result)
        self.assertIn('note', result)
        if result['plans']:
            plan = result['plans'][0]
            for key in ('score', 'total_credits', 'credits_by_category', 'offerings', 'reason_codes'):
                self.assertIn(key, plan)
            # offerings는 CourseOffering 인스턴스 리스트
            self.assertTrue(all(isinstance(o, CourseOffering) for o in plan['offerings']))

    def test_분반_조회_순서가_달라도_제한된_탐색에서_최고점_시간표_추천(self):
        user = _make_user()
        offerings = []
        for i, category in enumerate(['전공선택', '전공필수', '공통교양', '전공선택']):
            course = _make_course(course_code=f'P{i}', category=category)
            offering = _make_offering(course, section_no=f'0{i}')
            _add_schedule(offering, '월', time(10 + i), time(11 + i))
            offerings.append(offering)

        # 3학점 과목 4개, 최대 6학점이므로 전체 시간표는 단일 4개 + 두 과목 조합 6개.
        prefs = {'max_credits': 6, 'min_credits': 6}
        best = recommend_timetables(user, 2026, 1, prefs)['plans'][0]
        self.assertCountEqual(best['offerings'], [offerings[1], offerings[2]])

        for order in (offerings, offerings[::-1]):
            with (
                self.subTest(first=order[0].section_no),
                patch('timetables.services.pipeline.expand_to_offerings', return_value=order),
                patch('timetables.services.pipeline.MAX_RAW_COMBOS', 2),
            ):
                result = recommend_timetables(user, 2026, 1, prefs)
                self.assertLessEqual(len(result['plans']), 2)
                self.assertEqual(result['plans'][0]['score'], best['score'])
                self.assertCountEqual(result['plans'][0]['offerings'], best['offerings'])

    def test_PREFERENCE_FIELDS_7개(self):
        """결정 3 — 7필드 유지 가드레일."""
        self.assertEqual(len(PREFERENCE_FIELDS), 7)
        self.assertIn('prefer_off_days', PREFERENCE_FIELDS)
        self.assertIn('max_credits', PREFERENCE_FIELDS)
        self.assertIn('lunch_break', PREFERENCE_FIELDS)


# POST /timetables/recommend/ + UserPreference CRUD 통합
class TimetableRecommendAPITests(APITestCase):
    url = '/api/v1/timetables/recommend/'

    def setUp(self):
        self.user = _make_user(email='api1@mju.ac.kr')

    def test_인증_없음_401(self):
        res = self.client.post(self.url, {}, format='json')
        self.assertEqual(res.status_code, 401)

    def test_year_semester_누락_400_MISSING_YEAR_SEMESTER(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.post(self.url, {}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['note'], 'MISSING_YEAR_SEMESTER')
        self.assertEqual(res.data['plans'], [])

    def test_year만_있음_semester_누락_400(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.post(self.url, {'year': 2026}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['note'], 'MISSING_YEAR_SEMESTER')

    def test_정상_요청_빈_후보_insufficient_candidates(self):
        """Course 없음 → 200 + plans=[] + note=insufficient_candidates."""
        self.client.force_authenticate(user=self.user)
        res = self.client.post(self.url, {'year': 2026, 'semester': 1}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['plans'], [])
        self.assertEqual(res.data['note'], 'insufficient_candidates')

    def test_smoke_정상_응답_구조(self):
        # 3 Course × 3학점 = 9, 시간 안 겹침
        for i in range(3):
            c = _make_course(course_code=f'API{i:03d}', credits=3)
            o = _make_offering(c, section_no=f'API{i:03d}')
            _add_schedule(o, ['월', '화', '수'][i], time(10, 0), time(11, 0))
        self.client.force_authenticate(user=self.user)
        res = self.client.post(
            self.url,
            {'year': 2026, 'semester': 1, 'min_credits': 0},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn('plans', res.data)
        self.assertIn('note', res.data)
        if res.data['plans']:
            plan = res.data['plans'][0]
            for key in ('score', 'total_credits', 'credits_by_category', 'offerings', 'reason_codes'):
                self.assertIn(key, plan)
            for off in plan['offerings']:
                for key in ('id', 'course_code', 'course_name', 'category', 'credit', 'section_no', 'schedules'):
                    self.assertIn(key, off)

    def test_payload_override_max_credits_적용(self):
        """payload max_credits=6 → 4과목 × 3학점 후보여도 결과는 2과목 이하."""
        for i in range(4):
            c = _make_course(course_code=f'OV{i:03d}', credits=3)
            o = _make_offering(c, section_no=f'OV{i:03d}')
            _add_schedule(o, ['월', '화', '수', '목'][i], time(10, 0), time(11, 0))
        self.client.force_authenticate(user=self.user)
        res = self.client.post(
            self.url,
            {'year': 2026, 'semester': 1, 'max_credits': 6, 'min_credits': 0},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        for plan in res.data['plans']:
            self.assertLessEqual(plan['total_credits'], 6)


class UserPreferenceViewTests(APITestCase):
    url = '/api/v1/timetables/preference/'

    def setUp(self):
        self.user = _make_user(email='pref@mju.ac.kr')

    def test_GET_인증_없음_401(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 401)

    def test_GET_첫_조회_default_값_lazy_생성(self):
        """row 없을 때도 GET이 default 값으로 만들어 반환."""
        self.assertFalse(UserPreference.objects.filter(user=self.user).exists())
        self.client.force_authenticate(user=self.user)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['max_credits'], 18)
        self.assertEqual(res.data['min_credits'], 15)
        self.assertEqual(res.data['prefer_off_days'], [])
        self.assertEqual(res.data['no_morning'], False)
        # row 생성 확인
        self.assertTrue(UserPreference.objects.filter(user=self.user).exists())

    def test_PUT_필드_갱신(self):
        self.client.force_authenticate(user=self.user)
        body = {
            'prefer_off_days': ['금'], 'banned_days': [],
            'no_morning': True, 'no_evening': False, 'lunch_break': True,
            'max_credits': 21, 'min_credits': 18,
        }
        res = self.client.put(self.url, body, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['max_credits'], 21)
        self.assertEqual(res.data['prefer_off_days'], ['금'])

        # GET으로 재확인
        get_res = self.client.get(self.url)
        self.assertEqual(get_res.data['max_credits'], 21)
        self.assertEqual(get_res.data['no_morning'], True)

    def test_PATCH_부분_갱신(self):
        self.client.force_authenticate(user=self.user)
        # 먼저 lazy create
        self.client.get(self.url)
        # PATCH로 한 필드만
        res = self.client.patch(self.url, {'max_credits': 12}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['max_credits'], 12)
        # 다른 필드는 default 유지
        self.assertEqual(res.data['min_credits'], 15)
