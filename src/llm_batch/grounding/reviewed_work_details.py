"""Reviewed title surfaces and corroboration for the official-detail recall path."""

from dataclasses import dataclass
import re

from .image_title_conflict import (
    image_ocr_source_title_visible,
    unresolved_ocr_alias_conflict_authority_blocked,
)


@dataclass(frozen=True)
class ReviewedWorkDetail:
    surface: str
    title: str
    author: str
    url: str
    headline_cue: str
    body_cues: tuple[str, ...] = ()
    comment_cue: str = ""
    needs_image: bool = False
    discussion_type: str = "review"
    relation_source: str = ""
    surface_in_body: bool = False
    image_surface: str = ""
    image_cues: tuple[str, ...] = ()
    reviewed_ocr_variants: tuple[str, ...] = ()
    reviewed_image_characters: tuple[str, ...] = ()

    @property
    def anchor_type(self):
        if self.image_surface:
            return "image"
        return "title_exact" if self.surface == self.title else "title_alias"


REVIEWED_WORK_DETAILS = (
    ReviewedWorkDetail(
        "빌환", "빌어먹을 환생", "목마", "https://www.munpia.com/novel/detail/222360",
        r"표지\s*(?:변경|바뀌|바꼈|교체)",
        (r"(?<![가-힣])시엘(?:이랑|과|도|은|이|을)?(?![가-힣])",
         r"(?<![가-힣])세냐(?:랑|가|도|는|를)?(?![가-힣])"),
        needs_image=True, discussion_type="general",
        relation_source="https://ebook-product.kyobobook.co.kr/dig/epd/ebook/E000005249521",
    ),
    ReviewedWorkDetail(
        "괴담동", "괴담 동아리", "오직재미", "https://page.kakao.com/content/54701995/",
        r"(?:\d+\s*)?연참", (r"(?<![가-힣])오직재미(?![가-힣])",),
    ),
    ReviewedWorkDetail(
        "이티알", "이세계 TRPG 게임마스터", "1_394", "https://novelpia.com/novel/242412",
        r"이번\s*화.{0,42}(?:좋았|좋다|재밌|재미|따뜻|말랑)",
        discussion_type="review",
    ),
    ReviewedWorkDetail(
        "악당영애 교정", "아카데미 악당영애 교정하기", "울캐시", "https://novelpia.com/novel/264382",
        r"하렘(?:임|이|인가|인지|\s*[?])",
        (r"여주", r"떠나|떠날"),
        discussion_type="general",
    ),
    ReviewedWorkDetail(
        "마왕의 게임", "마왕의 게임", "니콜로",
        "https://series.naver.com/novel/detail.series?productNo=1878629",
        r"마왕의\s*게임", (r"(?:중도\s*)?하차",), r"(?<![a-zA-Z])RTS(?![a-zA-Z])",
    ),
    ReviewedWorkDetail(
        "마좋좋좋", "마법 좋아좋아좋아", "두유하이볼", "https://novelpia.com/novel/326040",
        r"결말|엔딩",
    ),
    ReviewedWorkDetail(
        "세종파딱", "세종의 종신재상이 되었다", "연재약장수", "https://novelpia.com/novel/383609",
        r"(?=.*고증)(?=.*(?:노피아|노벨피아))(?=.*(?:1\s*위|대상|공모전))",
        discussion_type="general", relation_source="https://novelpia.com/event/2025_contest_awards",
    ),
    ReviewedWorkDetail(
        "갤질의사", "댓글 보는 천재 의사", "렛츠두딧스", "https://novelpia.com/novel/372180",
        r"괜히\s*봤", (r"다\s*봤",),
    ),
    ReviewedWorkDetail(
        "갤질의사", "댓글 보는 천재 의사", "렛츠두딧스", "https://novelpia.com/novel/372180",
        r"\S", (r"보기\s*시작", r"마지막\s*화"),
        surface_in_body=True,
    ),
    ReviewedWorkDetail(
        "말랑길", "말랑한 길드장님", "saya", "https://novelpia.com/novel/350139",
        r"(?=.*묵혀)(?=.*봐야)",
        relation_source="https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=12314107",
    ),
    ReviewedWorkDetail(
        "생각다들림", "니들 생각 다 들린다", "유4", "https://novelpia.com/novel/384318",
        r"롤\s*나올", (r"소설로\s*봐야",),
    ),
    ReviewedWorkDetail(
        "전능뇌", "전능의 뇌를 얻었다", "몽쉐르", "https://www.munpia.com/novel/detail/499327",
        r"히로인", (r"수정이",),
    ),
    ReviewedWorkDetail(
        "마조도사", "마조 도사는 패배하지 않는다", "칸메이살랑꼬리",
        "https://novelpia.com/novel/282501", r"(?i)(?=.*\bts\s*\))(?=.*걸레물)",
        (r"주인공",),
    ),
    ReviewedWorkDetail(
        "전1시", "전지적 1인칭 시점", "고속도루", "https://novelpia.com/novel/49942",
        r"(?=.*부유성)(?=.*읽었)", (r"제국\s*에피소드",),
    ),
    ReviewedWorkDetail(
        "회무침", "무한 회귀자인데 썰 푼다", "신노아",
        "https://series.naver.com/novel/detail.series?productNo=13951855",
        r"(?=.*유지원)(?=.*무녀)(?=.*에피)", comment_cue=r"유지원.*(?:에피|캐릭터)",
    ),
    ReviewedWorkDetail(
        "회귀썰", "무한 회귀자인데 썰 푼다", "신노아",
        "https://series.naver.com/novel/detail.series?productNo=13951855",
        r"어케\s*되|어떻게\s*(?:되|돼)", (r"중력",),
        comment_cue=r"(?=.*당서린)(?=.*(?:고요리|너도하))", discussion_type="general",
    ),
    ReviewedWorkDetail(
        "헌살법", "A급 헌터가 살아가는 법", "검미성",
        "https://www.munpia.com/novel/detail/418893",
        r"(?=.*정신\s*공격)(?=.*베[히헤]모스)", surface_in_body=True,
        relation_source="https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=9934624",
    ),
    ReviewedWorkDetail(
        "죽깨수", "죽었다 깨어도 수선", "돌마늘", "https://novelpia.com/novel/233173",
        r"(?=.*세계관)(?=.*선계)", comment_cue=r"수도자|멜서스\s*트랩", discussion_type="general",
    ),
    ReviewedWorkDetail(
        "황녀집착호위", "황녀들이 집착하는 호위기사가 되었다", "사제락",
        "https://novelpia.com/novel/217039",
        r"(?=.*완결)(?=.*히로인)(?=.*황녀\s*3)", discussion_type="general",
    ),
    ReviewedWorkDetail(
        "바별", "바람과 별무리", "whitebean", "https://www.munpia.com/novel/detail/9694",
        r"외우|아는\s*사람", (r"덴슬로우", r"군법회의"), discussion_type="general",
        relation_source="https://www.munpia.com/communities/novels-recommend/posts/1040312",
    ),
    ReviewedWorkDetail(
        "전튜버", "전 버튜버가 하고 싶은데요", "플라나리아햄버거",
        "https://novelpia.com/novel/275975", r"박정우",
        (r"주서연", r"(?:MMA\s*데뷔|맥그리거)", r"엔딩"), surface_in_body=True,
    ),
    ReviewedWorkDetail(
        "게이살", "아카데미 플레이어를 죽였다", "사람살려.",
        "https://www.munpia.com/novel/detail/265428",
        r"(?=.*명장면)(?=.*아리샤\s*영역\s*전개)", (r"장면",), comment_cue=r"미르암",
    ),
    ReviewedWorkDetail(
        "전1독시", "전지적 독자 시점", "싱숑",
        "https://series.naver.com/novel/detail.series?productNo=3400123",
        r"^전1독시\s+회사설은\s+드리프트\s+당했다.{0,16}이해되는데\s*$",
        (r"표지", r"봤으면서.{0,18}당했다고"), comment_cue=r"형내미꼴|연재\s*초기",
        discussion_type="general",
    ),
    ReviewedWorkDetail(
        "헌터대장장이", "헌터들이 집착하는 유일 대장장이가 되었다", "오직꾸레",
        "https://novelpia.com/novel/380288", r"^중요\s*[)）]\s*장삐들아\s+급함[.!?]*$",
        (r"^헌터\s*대장장이\s+볼\s*만함\s*[?？](?:\s*-\s*dc\s+official\s+App)?\s*$",),
        comment_cue=r"(?=.*대장장이\s+아니고\s+가챠)(?=.*몸\s*파는\s*용가리\s*보다)",
        surface_in_body=True, discussion_type="general",
        relation_source="https://novelpia.com/viewer/4934163",
    ),
    ReviewedWorkDetail(
        "이종족 아내들", "섞일 수 없는 이종족 아내들", "이만두",
        "https://novelpia.com/novel/193562",
        r"^\s*이종족\s*아내들\s*<<\s*(?:ㄹㅇ\s*)?갈\s*수록\s*불쾌해져서\s*안\s*봄[.!?]*\s*$",
        (r"다\s*이어지", r"행복", r"보기\s*싫[었엇]"),
        comment_cue=r"후피집.{0,12}볼\s*이유가?\s*없",
        relation_source="https://novelpia.com/arena/32/view_3322835/",
    ),
    ReviewedWorkDetail(
        "어셔·베르시아", "성녀님, 천박하세요!", "papapa",
        "https://novelpia.com/novel/314912", r"^\s*(?:ts\)\s*)?(?:진짜\s+)?papapa\s+(?:미친|미쳤)",
        (r"내연녀",), comment_cue=r"(?s)남동생.{0,16}몸.{0,30}여동생.{0,20}성녀.{0,10}영혼",
        needs_image=True, image_surface="quoted_text_screenshot",
        image_cues=(r"내연녀", r"남동생", r"여동생"),
        reviewed_image_characters=("어셔", "베르시아"),
        relation_source="https://novelpia.com/viewer/4003364",
    ),
    ReviewedWorkDetail(
        "분양심법", "무한 회귀자인데 썰 푼다", "신노아",
        "https://series.naver.com/novel/detail.series?productNo=13951855", r"심법",
        (r"분양\s*심법",), discussion_type="general",
        image_surface="quoted_text_screenshot", image_cues=(r"분양\s*심법", r"\d+\s*화"),
        reviewed_ocr_variants=("무한 회귀자인데 썰 풀다",),
    ),
    ReviewedWorkDetail(
        "아이돌 최면", "최면조교 어플로 걸그룹 따먹기", "렐루야",
        "https://novelpia.com/novel/293828", r"추천\s*(?:할게|함|해봄)",
        (r"매니저", r"아이돌\s*최면", r"태그.*일부근친"),
        image_surface="official_detail_page", image_cues=(r"노벨피아", r"일부근친"),
    ),
)

_OUTSIDE_SCOPE = re.compile(
    r"(?<![a-z])vs(?![a-z])|동명|비교|추천\s*(?:해\s*줘|받|좀)|"
    r"(?:같은|비슷한)\s*(?:작품|소설)|웹툰|만화판|애니판|게임판|팬아트|패러디|"
    r"(?:갤러리|게시판)\s*(?:운영|관리)|차단|완장",
    re.I,
)
_PARTICLES = r"(?:이랑|이나|하고|에선|에서는|에서|으로|에게|은|는|이|가|을|를|도|의|에|만|임)?"


def _literal_surface(surface, text):
    return re.search(
        r"(?<![0-9A-Za-z가-힣])" + r"\s*".join(map(re.escape, surface.split()))
        + _PARTICLES + r"(?![0-9A-Za-z가-힣])", text,
    )


def _matches_image_work(rule, image_items):
    accepted_titles = {rule.title, *rule.reviewed_ocr_variants}
    explicit_items = [
        item for item in image_items
        if isinstance(item, dict) and item.get("explicit_work_title") and item.get("title_role") == "work_title"
    ]
    if not explicit_items or any(item["explicit_work_title"] not in accepted_titles for item in explicit_items):
        return False
    return any(
        item.get("promotion_eligible") is True
        and not unresolved_ocr_alias_conflict_authority_blocked(item)
        and item.get("evidence_type") == "explicit_text"
        and item.get("focus_role") == "work_anchor"
        and item.get("surface_type") == rule.image_surface
        and item.get("explicit_author_name") == rule.author
        and image_ocr_source_title_visible(item["explicit_work_title"], ocr)
        and _literal_surface(rule.author, ocr)
        and all(re.search(cue, ocr) for cue in rule.image_cues)
        for item in explicit_items
        if isinstance(ocr := item.get("ocr_text"), str)
    )


def _matches_reviewed_image_excerpt(rule, image_items):
    """Bind a reviewed scene using literal names from a single screenshot."""
    items = [item for item in image_items if isinstance(item, dict)]
    if len(items) != 1:
        return False
    item = items[0]
    ocr = item.get("ocr_text")
    return (
        item.get("surface_type") == rule.image_surface
        and item.get("explicit_work_title") in (None, "", rule.title)
        and item.get("explicit_author_name") in (None, "", rule.author)
        and not unresolved_ocr_alias_conflict_authority_blocked(item)
        and isinstance(ocr, str)
        and all(_literal_surface(character, ocr) for character in rule.reviewed_image_characters)
        and all(re.search(cue, ocr) for cue in rule.image_cues)
    )


def match_reviewed_work(headline, body, comments, *, has_image, image_items=()):
    """Require an authored title surface plus a work-specific discussion cue."""
    if _OUTSIDE_SCOPE.search(f"{headline}\n{body}"):
        return None
    matches = [
        rule for rule in REVIEWED_WORK_DETAILS
        if (
            _matches_reviewed_image_excerpt(rule, image_items) if rule.reviewed_image_characters
            else _matches_image_work(rule, image_items) if rule.image_surface
            else _literal_surface(rule.surface, body if rule.surface_in_body else headline)
        )
        and re.search(rule.headline_cue, headline, re.I)
        and all(re.search(cue, body, re.I) for cue in rule.body_cues)
        and (not rule.comment_cue or re.search(rule.comment_cue, comments, re.I))
        and (not rule.needs_image or has_image)
    ]
    work_keys = {(rule.title, rule.author, rule.url) for rule in matches}
    return matches[0] if len(work_keys) == 1 else None


def rendered_kakao_novel(text, rule):
    """Read the same work heading, byline, category and chapter list together."""
    if not re.fullmatch(r"https://page\.kakao\.com/content/[1-9][0-9]*/", rule.url):
        return False
    heading = re.escape(rule.title) + r"\s*" + re.escape(rule.author)
    return bool(re.search(
        rf"(?m)^{heading}[ \t]*\r?\n\s*웹소설[^\r\n]*\r?\n(?s:.{{0,600}})"
        rf"{re.escape(rule.title)}\s+1화(?:\s|$)",
        text,
    ))
