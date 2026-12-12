"""학생 프로필의 학기 구분. 개설 강좌의 학기 코드와 별도로 사용한다."""
from django.db.models import IntegerChoices


class ProfileSemester(IntegerChoices):
    FIRST = 1, '1학기'
    SUMMER_BREAK = 2, '여름방학'
    SECOND = 3, '2학기'
    WINTER_BREAK = 4, '겨울방학'


def regular_semester(profile_semester):
    """재학 중인 정규학기 번호를 반환한다. 방학은 직전 정규학기에 속한다."""
    if profile_semester in (ProfileSemester.FIRST, ProfileSemester.SUMMER_BREAK):
        return 1
    if profile_semester in (ProfileSemester.SECOND, ProfileSemester.WINTER_BREAK):
        return 2
    return None
