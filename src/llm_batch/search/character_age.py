"""Recognize a protagonist entry that ties a character to their own age."""

import re


CHARACTER_AGE_QUERY = re.compile(r'"([가-힣]{2,8})" "([1-9][0-9]{0,2})세" 웹소설')


def character_age_protagonist_pattern(character: str, age: str) -> re.Pattern[str]:
    # 제목의 별칭 뒤에는 나이 표기 전까지 해당 캐릭터의 메타데이터만 허용한다.
    return re.compile(
        rf"(?<![\w])(?:[가-힣])?{re.escape(character)}(?:\.(?:jpe?g|png|webp))?"
        r"(?:\s*[.。:：]\s*|(?:은|는|이|가)?\s+"
        r"|\s+[-–—]\s+(?:\[[가-힣A-Za-z0-9]{1,20}\]|[가-힣A-Za-z0-9]{1,20})\s+)"
        r"(?:본작|이\s*작품|이\s*소설)(?:의)?\s*주인공(?=\s|[.。]|$)"
        r"(?:\s*[.。]\s*(?:[가-힣]{1,12}(?:명|등급|별명|직업)(?:은|는)\s*[^.。\n]{1,35}"
        r"|[A-Za-z가-힣0-9]{1,4}\s*랭크\s*\d{1,3}위)){0,3}"
        r"\s*[.。]?\s*(?:(?:본작|작품|소설)(?:의)?\s*(?:시작|초반)\s*(?:시점)?(?:에서|의|에)?\s*"
        r"(?:나이는\s*)?|나이(?:는|가)?\s*[:：]?\s*)"
        rf"{re.escape(age)}\s*(?:세|살)(?=$|[^\w]|이다|임)",
        re.IGNORECASE,
    )
