"""수집 작업 정의.

각 항목은 여러 방법을 순서대로 시도한다.
  1) 화면 요소(선택자)            - 원래 프로그램과 같은 방식
  2) 페이지가 내부적으로 받은 JSON - 화면 구조가 바뀌어도 잘 안 깨짐
  3) 네이버 API 직접 호출          - 브라우저 로그인 쿠키 공유
  4) 본문 텍스트 정규식            - 최후 수단
"""

from __future__ import annotations

import datetime as dt
from html import unescape
import re
import threading
from urllib.parse import urlparse
from dataclasses import dataclass, field
from typing import Any, Callable

from selenium.common.exceptions import WebDriverException

from naver_crawler.browser import BrowserManager, CapturedResponse, Page
from naver_crawler.config import Settings, debug_dir
from naver_crawler.http import NaverHttp
from naver_crawler.parsing import (
    BlogRef,
    CafeRef,
    club_id_from_html,
    find_dict,
    find_key,
    load_json_loose,
    parse_blog_url,
    parse_cafe_url,
    parse_count,
    parse_visitor_counts,
    regex_count,
    strip_suffixes,
    walk_dicts,
)

CAFE_TITLE_SUFFIXES = [": 네이버 카페", ":네이버 카페", "- 네이버 카페", "네이버 카페"]
BLOG_TITLE_SUFFIXES = [": 네이버 블로그", ":네이버 블로그", "- 네이버 블로그", "네이버 블로그"]
KIN_TITLE_SUFFIXES = [": 지식iN", ":지식iN", "- 지식iN", " : 네이버 지식iN"]

STATUS_OK = "완료"
STATUS_PARTIAL = "일부 누락"
STATUS_FAIL = "실패"
STATUS_WAIT = "대기"
STATUS_RUNNING = "수집 중"
STATUS_CANCELLED = "중지됨"
STATUS_NO_WIDGET = "위젯없음"     # 방문자 위젯을 꺼둔 블로그. 엑셀 본 시트에서 자동 제외
STATUS_DELETED = "게시글 삭제"   # 삭제됐거나 없는 글. 숫자는 비워 두고 다시 수집하지 않는다
EXCLUDED_STATUSES = (STATUS_NO_WIDGET,)


@dataclass(frozen=True)
class Column:
    key: str
    header: str
    kind: str = "text"      # text | int
    width: int = 14         # 엑셀 기본 열 너비
    required: bool = False  # 빠지면 '일부 누락' 처리


@dataclass
class RowResult:
    values: dict[str, Any] = field(default_factory=dict)
    status: str = STATUS_WAIT
    message: str = ""


@dataclass(frozen=True)
class TaskSpec:
    id: str
    title: str
    description: str
    placeholder: str
    columns: tuple[Column, ...]
    run: Callable[["Context", str], RowResult]
    notes: tuple[str, ...] = ()  # 엑셀 표 아래 '*' 주석
    sort_desc: str | None = None  # 이 열 기준 내림차순 정렬 (엑셀 · 수집 완료 후 표)
    fast: Callable[["Context", str], RowResult] | None = None  # 크롬 없이 되는 빠른 수집 (동시 처리)


class Context:
    """한 번의 수집 작업 동안 공유되는 자원."""

    def __init__(
        self,
        browser: BrowserManager,
        http: NaverHttp,
        settings: Settings,
        selectors: dict,
        stop: threading.Event,
        log: Callable[[str], None] = lambda msg: None,
    ):
        self.browser = browser
        self._base_http = http
        self._local = threading.local()  # 동시 처리 때 스레드마다 요청 세션을 따로 쓴다
        self.settings = settings
        self.selectors = selectors
        self.stop = stop
        self.log = log
        self._cookies_synced = False
        self.club_ids: dict[str, str] = {}  # 카페 주소 -> 카페 ID (같은 카페 글을 여러 개 넣을 때 한 번만 찾게)
        self.blocked_cafes: dict[str, str] = {}  # 카페 주소 -> 네이버가 접근을 막은 카페 안내 문구

    @property
    def http(self) -> NaverHttp:
        if threading.current_thread() is threading.main_thread() or not hasattr(self._base_http, "clone"):
            return self._base_http
        local = getattr(self._local, "http", None)
        if local is None:
            local = self._local.http = self._base_http.clone()
        return local

    def page(self) -> Page:
        return Page(self.browser.driver(), self.stop, self.settings.page_timeout)

    def api_json(self, url: str, referer: str):
        if not self._cookies_synced and self.browser.is_running():
            self.http.load_cookies(self.browser.naver_cookies())
            self._cookies_synced = True
        return self.http.get_json(url, referer)

    def expand(self, url: str, allow_browser: bool = True) -> str:
        """naver.me 단축 링크면 실제 주소로 바꾼다 (요청 → 안 되면 브라우저로)."""
        if not urlparse(url).netloc.lower().endswith("naver.me"):
            return url
        final = self.http.resolve(url)
        if not final and allow_browser:
            page = self.page()
            page.open(url, [])
            page.wait_until(lambda: "naver.me" not in page.driver.current_url, timeout=8)
            final = page.driver.current_url
        if final and final != url:
            self.log(f"단축 링크 → {final}")
            return final
        return url

    def api_fetch(self, url: str, referer: str) -> tuple[int | None, str]:
        if not self._cookies_synced and self.browser.is_running():
            self.http.load_cookies(self.browser.naver_cookies())
            self._cookies_synced = True
        fetch = getattr(self.http, "fetch", None)
        if fetch is None:  # 테스트용 가짜 HTTP
            text = self.http.get_text(url, referer)
            return (200, text) if text is not None else (None, "")
        return fetch(url, referer)

    def api_text(self, url: str, referer: str):
        if not self._cookies_synced and self.browser.is_running():
            self.http.load_cookies(self.browser.naver_cookies())
            self._cookies_synced = True
        return self.http.get_text(url, referer)


def finish(task: TaskSpec, values: dict, ctx: Context | None = None, page: Page | None = None, note: str = "") -> RowResult:
    required = [c for c in task.columns if c.required]
    missing = [c.header for c in required if values.get(c.key) in (None, "")]
    if required and len(missing) == len(required):
        status = STATUS_FAIL
        message = note or "값을 찾지 못했습니다 (로그인이 필요한 글이거나 화면 구조가 바뀌었을 수 있음)"
    elif missing:
        status = STATUS_PARTIAL
        message = "누락: " + ", ".join(missing) + (f" · {note}" if note else "")
    else:
        status = STATUS_OK
        message = note
    if status != STATUS_OK and ctx and page and ctx.settings.save_debug_html:
        saved = page.save_debug(debug_dir(), task.id)
        if saved:
            message += f" [HTML 저장: {saved.name}]"
    return RowResult(values, status, message)


def merge_results(task: TaskSpec, first: RowResult, second: RowResult) -> RowResult:
    """빠른 수집 결과(first)의 값을 우선하고, 빈 칸만 크롬 결과(second)로 채운다."""
    if second.status == STATUS_CANCELLED:
        return second
    values = dict(second.values)
    values.update({k: v for k, v in first.values.items() if v not in (None, "")})
    if STATUS_NO_WIDGET in (first.status, second.status) and values.get("avg") in (None, ""):
        return RowResult(values, STATUS_NO_WIDGET, first.message if first.status == STATUS_NO_WIDGET else second.message)
    merged = finish(task, values)
    if merged.status != STATUS_OK and second.message and second.message not in merged.message:
        merged.message = f"{merged.message} · {second.message}" if merged.message else second.message
    return merged


def _first(*values):
    for v in values:
        if v not in (None, ""):
            return v
    return None


VIEW_LABELS = ["조회수", "조회"]
COMMENT_LABELS = ["댓글수", "댓글"]
LIKE_LABELS = ["좋아요", "공감"]
MEMBER_LABELS = ["멤버수", "회원수", "멤버", "회원"]


def _count(text: str | None, labels: list[str]) -> int | None:
    """'작성일 2024.10.07 조회수 123' 처럼 숫자가 여러 개면 라벨 옆 숫자를 우선한다."""
    return _first(regex_count(text, labels), parse_count(text))


def _format_ts(value) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        num = float(value)
        if num > 1e12:
            num /= 1000
        try:
            # 화면 표기와 같은 형식 · 한국 시간 (PC 시간대와 무관하게)
            return dt.datetime.fromtimestamp(num, KST).strftime("%Y.%m.%d. %H:%M")
        except (OverflowError, OSError, ValueError):
            return None
    return str(value)


# ================================================================ 카페 공통


def _pick_cafe_dict(responses: list[CapturedResponse], ref: CafeRef, need: str) -> dict | None:
    candidates = []
    for resp in responses:
        for d in walk_dicts(resp.data):
            if need in d:
                candidates.append(d)
    for d in candidates:
        ids = {str(d.get(k)) for k in ("cafeId", "clubId", "clubid", "id") if d.get(k) is not None}
        urls = {str(d.get(k)).lower() for k in ("cafeUrl", "clubUrl", "url", "cluburl") if d.get(k)}
        if (ref.club_id and ref.club_id in ids) or (ref.slug and ref.slug.lower() in urls):
            return d
    return candidates[0] if len(candidates) == 1 else None


BLOCKED_CAFE_NOTE = "접근 제한 카페 (네이버가 이용을 막은 카페)"


def _blocked_cafe_reply(data: Any) -> bool:
    """카페 정보 응답이 '이 카페는 접근하실 수 없습니다' (네이버 운영원칙으로 제한된 카페, 오류 코드 0003)."""
    for d in walk_dicts(data):
        err = d.get("error")
        if isinstance(err, dict) and (str(err.get("code")) == "0003" or "접근하실 수 없습니다" in str(err.get("msg", ""))):
            return True
    return False


def _cafe_api_info(ctx: Context, ref: CafeRef) -> dict | None:
    urls = []
    if ref.slug:
        urls.append(f"https://apis.naver.com/cafe-web/cafe2/CafeGateInfo.json?cluburl={ref.slug}")
    if ref.club_id:
        urls.append(f"https://apis.naver.com/cafe-web/cafe2/CafeGateInfo.json?clubid={ref.club_id}")
    for url in urls:
        data = ctx.api_json(url, "https://cafe.naver.com/")
        if data is None:
            continue
        if _blocked_cafe_reply(data):
            blocked = getattr(ctx, "blocked_cafes", None)
            if blocked is not None:
                blocked[(ref.slug or ref.club_id or "").lower()] = BLOCKED_CAFE_NOTE
            return None
        found = _pick_cafe_dict([CapturedResponse(url, data)], ref, "cafeId") or _pick_cafe_dict(
            [CapturedResponse(url, data)], ref, "memberCount"
        )
        if found:
            return found
    return None


def resolve_club_id(ctx: Context, ref: CafeRef, page: Page | None = None) -> str | None:
    if ref.club_id:
        return ref.club_id
    if page is not None:
        d = _pick_cafe_dict(page.captured_json(), ref, "cafeId")
        if d and d.get("cafeId"):
            return str(d["cafeId"])
        found = club_id_from_html(page.all_sources())
        if found:
            return found
    info = _cafe_api_info(ctx, ref)
    if info:
        return str(_first(info.get("cafeId"), info.get("clubId"), info.get("clubid")) or "") or None
    return None


# ================================================================ 1. 카페 정보


def crawl_cafe_info(ctx: Context, url: str) -> RowResult:
    task = TASK_BY_ID["cafe_info"]
    sel = ctx.selectors["cafe_info"]
    ref = parse_cafe_url(url)
    if _cafe_blocked(ctx, ref):
        return RowResult({}, STATUS_FAIL, BLOCKED_CAFE_NOTE)
    page = ctx.page()
    page.open(url, sel.get("frames", []))

    def from_json():
        return _pick_cafe_dict(page.captured_json(), ref, "memberCount")

    page.wait_until(lambda: page.text(sel["members"]) is not None or from_json() is not None)

    note = ""
    raw_members = page.text(sel["members"])
    members = _count(raw_members, MEMBER_LABELS)
    # '275,752 [자물쇠]비공개' 는 멤버 목록만 비공개라 숫자는 그대로 쓴다. 숫자가 없을 때만 회원수 비공개
    if raw_members and "비공개" in raw_members and members is None:
        note = "회원수 비공개 카페"
    name = page.text(sel["name"])

    info = from_json()
    if info:
        members = _first(members, parse_count(info.get("memberCount")))
        name = _first(name, info.get("cafeName"), info.get("clubName"), info.get("name"))
    club_id = resolve_club_id(ctx, ref, page)
    if (members is None and not note) or not name:
        api = _cafe_api_info(ctx, CafeRef(ref.slug, club_id))
        if api:
            members = _first(members, parse_count(api.get("memberCount")))
            name = _first(name, api.get("cafeName"), api.get("clubName"))
    if members is None and not note:
        members = regex_count(page.body_text(), MEMBER_LABELS)
    name = _first(name, strip_suffixes(page.top_title(), CAFE_TITLE_SUFFIXES))
    return finish(task, {"name": name, "members": members, "club_id": club_id}, ctx, page, note)


# ================================================================ 2. 카페 게시글


def _cafe_like_count(data: Any, article_id: str) -> int | None:
    """네이버 좋아요 응답(route-like.naver.com)에서 이 글의 좋아요 수. 댓글 좋아요(CAFE-COMMENT)는 건너뛴다."""
    for d in walk_dicts(data):
        reactions = d.get("reactions")
        if d.get("serviceId") != "CAFE" or not isinstance(reactions, list):
            continue
        if not str(d.get("contentsId", "")).endswith(f"_{article_id}"):
            continue
        return sum(parse_count(r.get("count")) or 0 for r in reactions if isinstance(r, dict))
    return None


CAFE_ARTICLE_API = ("https://apis.naver.com/cafe-web/cafe-articleapi/v2.1/cafes/{club_id}/articles/{aid}"
                    "?query=&useCafeId=true&requestFrom=A")
DELETED_NOTE = "삭제되었거나 존재하지 않는 게시글"


def _is_deleted_reply(data: Any) -> bool:
    """글 정보 API 오류 응답이 '삭제되었거나 존재하지 않는 게시글' 인지 (errorCode 4003)."""
    reason = str(find_key(data, ["reason", "msg"]) or "")
    return str(find_key(data, ["errorCode", "code"]) or "") == "4003" or "삭제되었거나" in reason


def _cafe_club_id_quick(ctx: Context, ref: CafeRef) -> str | None:
    """크롬 없이 카페 ID (주소에 없으면 카페 정보 API, 결과는 작업 동안 기억)."""
    if ref.club_id or not ref.slug:
        return ref.club_id
    key = ref.slug.lower()
    if key not in ctx.club_ids:
        info = _cafe_api_info(ctx, ref)
        ctx.club_ids[key] = str(_first(info.get("cafeId"), info.get("clubId"), info.get("clubid")) or "") if info else ""
    return ctx.club_ids[key] or None


def _cafe_blocked(ctx: Context, ref: CafeRef) -> bool:
    """크롬을 열기 전에 네이버가 접근을 막은 카페인지 확인 (카페 정보 API, 카페마다 한 번만)."""
    key = (ref.slug or ref.club_id or "").lower()
    if not key:
        return False
    if key not in ctx.blocked_cafes:
        if ref.slug and not ref.club_id:
            _cafe_club_id_quick(ctx, ref)  # 카페 ID 도 같이 기억 (요청 한 번)
        else:
            _cafe_api_info(ctx, ref)
        ctx.blocked_cafes.setdefault(key, "")
    return bool(ctx.blocked_cafes[key])


def _cafe_article_api(ctx: Context, club_id: str, aid: str) -> tuple[bool, Any]:
    """(삭제된 글인지, 글 정보 JSON). 요청이 안 되면 (False, None)."""
    status, text = ctx.api_fetch(CAFE_ARTICLE_API.format(club_id=club_id, aid=aid), "https://cafe.naver.com/")
    data = load_json_loose(text)
    if status != 200:
        return (data is not None and _is_deleted_reply(data)), None
    return False, data


def crawl_cafe_article(ctx: Context, url: str) -> RowResult:
    task = TASK_BY_ID["cafe_article"]
    sel = ctx.selectors["cafe_article"]
    ref = parse_cafe_url(url)
    aid = ref.article_id
    # 삭제된 글을 크롬으로 열면 카페 메인으로 넘어가 메인 화면의 엉뚱한 숫자가 잡힌다 → 먼저 글 정보 API 로 확인
    club_id = _cafe_club_id_quick(ctx, ref) if aid else None
    if _cafe_blocked(ctx, ref):
        return RowResult({}, STATUS_FAIL, BLOCKED_CAFE_NOTE)
    if club_id and _cafe_article_api(ctx, club_id, aid)[0]:
        return RowResult({}, STATUS_DELETED, DELETED_NOTE)
    page = ctx.page()
    page.open(url, sel.get("frames", ["cafe_main"]))

    def on_article() -> bool:
        """글 화면에 머물러 있는지 (삭제 · 권한 없음이면 카페 메인이나 로그인 화면으로 넘어간다)."""
        return not aid or aid in page.driver.current_url

    def gone() -> bool:
        """페이지가 받은 글 정보 응답이 '삭제되었거나 존재하지 않는 게시글'."""
        return bool(aid) and any(
            re.search(rf"/articles/{aid}(?:$|[?#])", r.url) and _is_deleted_reply(r.data)
            for r in page.captured_json(lambda u: f"/articles/{aid}" in u)
        )

    def from_json() -> dict | None:
        """이 글의 정보 응답. 옆 글 · 인기글 목록 응답(…/articles/번호/siblings 등)은 건너뛴다."""
        if not aid:
            return None
        for resp in page.captured_json():
            d = find_dict(resp.data, {"articleId": aid}, ["readCount"]) or find_dict(resp.data, {"id": aid}, ["readCount"])
            if d is None and re.search(rf"/articles/{aid}(?:$|[?#])", resp.url):
                d = find_dict(resp.data, {}, ["readCount"])
            if d:
                return d
        return None

    def likes_from_json() -> int | None:
        if not aid:
            return None
        for resp in page.captured_json(lambda u: "like.naver.com" in u):
            found = _cafe_like_count(resp.data, aid)
            if found is not None:
                return found
        return None

    page.wait_until(lambda: page.text(sel["views"], need_digit=True) is not None or from_json() is not None
                    or gone() or not on_article())
    if gone():
        return RowResult({}, STATUS_DELETED, DELETED_NOTE)
    stayed = on_article()
    # 새 카페 화면은 댓글 · 좋아요 칸을 0 으로 먼저 그려 두고 나중에 채운다.
    # 그래서 글 정보 · 좋아요 응답을 잠깐 기다렸다가 그 숫자를 쓰고, 화면 숫자는 응답이 없을 때만 쓴다.
    if stayed and aid and page.wait_until(lambda: from_json() is not None, timeout=min(6, ctx.settings.page_timeout)):
        page.wait_until(lambda: likes_from_json() is not None, timeout=min(4, ctx.settings.page_timeout))
    # 좋아요 숫자는 늦게 붙으므로 잠깐 더 기다린다 (구 화면)
    if stayed:
        page.wait_until(lambda: page.text(sel["likes"], need_digit=True) is not None, timeout=4)

    values = {
        "title": page.text(sel["title"]),
        "views": _count(page.text(sel["views"], need_digit=True), VIEW_LABELS),
        "comments": _count(page.text(sel["comments"], need_digit=True), COMMENT_LABELS),
        "likes": _count(page.text(sel["likes"], need_digit=True), LIKE_LABELS),
        "date": page.text(sel["date"], need_digit=True),
        "nickname": page.text(sel.get("nickname", [])),
    }

    def merge(d: dict | None) -> bool:
        """글 정보(JSON)를 합친다. 조회 · 댓글 · 좋아요 숫자는 화면보다 JSON 을 믿는다."""
        if not d:
            return False
        writer = d.get("writer") if isinstance(d.get("writer"), dict) else {}
        values["nickname"] = _first(
            values["nickname"], writer.get("nick"), writer.get("nickname"), writer.get("nickName"),
            d.get("writerNickname"), d.get("nickname"),
        )
        values["title"] = _first(values["title"], d.get("subject"), d.get("title"))
        values["views"] = _first(parse_count(d.get("readCount")), values["views"])
        values["comments"] = _first(parse_count(d.get("commentCount")), values["comments"])
        values["likes"] = _first(
            parse_count(_first(d.get("likeItCount"), d.get("likeCount"), d.get("sympathyCount"))), values["likes"]
        )
        values["date"] = _first(values["date"], _format_ts(_first(d.get("writeDateTimestamp"), d.get("writeDate"))))
        return True

    if not stayed:
        # 다른 화면(카페 메인 · 로그인)으로 넘어갔으면 그 화면의 숫자 · 제목은 이 글 것이 아니다
        values.update(dict.fromkeys(values))
    merged = merge(from_json())
    values["likes"] = _first(likes_from_json(), values["likes"])
    if not merged and aid:
        # 응답을 못 잡았으면 글 정보 API 를 직접 부른다 (로그인 없이도 공개 글은 숫자가 나온다)
        club_id = club_id or resolve_club_id(ctx, ref, page)
        if club_id:
            deleted, data = _cafe_article_api(ctx, club_id, aid)
            if deleted:
                return RowResult({}, STATUS_DELETED, DELETED_NOTE)
            if data is not None:
                merged = merge(find_dict(data, {"id": aid}, ["readCount"]) or find_dict(data, {}, ["readCount"]))
                if values["likes"] is None:
                    values["likes"] = parse_count(find_key(data, ["likeItCount", "likeCount"]))

    if not stayed:
        note = "" if merged else "글 화면이 열리지 않았습니다 (가입 · 로그인이 필요하거나 삭제된 글일 수 있음)"
        return finish(task, values, ctx, page, note)
    if any(values[k] is None for k in ("views", "comments", "likes")):
        body = page.body_text()
        values["views"] = _first(values["views"], regex_count(body, VIEW_LABELS))
        values["comments"] = _first(values["comments"], regex_count(body, COMMENT_LABELS))
        values["likes"] = _first(values["likes"], regex_count(body, ["좋아요"]))
    values["title"] = _first(values["title"], strip_suffixes(page.top_title(), CAFE_TITLE_SUFFIXES))
    return finish(task, values, ctx, page)


# ================================================================ 3. 카페 N페이지 평균 조회수


def extract_read_counts(data: Any) -> list[int]:
    """게시글 목록 JSON 에서 공지를 뺀 readCount 목록을 꺼낸다 (가장 긴 목록 기준)."""
    best: list[int] = []
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            counts = []
            for el in item:
                if not isinstance(el, dict):
                    continue
                body = el.get("item") if isinstance(el.get("item"), dict) else el
                kind = str(el.get("type", "") or body.get("type", "")).upper()
                if "NOTICE" in kind or body.get("isNotice") is True or body.get("notice") is True:
                    continue
                if "readCount" in body:
                    count = parse_count(body.get("readCount"))
                    if count is not None:
                        counts.append(count)
            if len(counts) > len(best):
                best = counts
            stack.extend(item)
    return best


def crawl_cafe_avg(ctx: Context, url: str) -> RowResult:
    task = TASK_BY_ID["cafe_avg"]
    sel = ctx.selectors["cafe_list"]
    page_no = max(1, int(ctx.settings.avg_page))
    per = max(1, int(ctx.settings.avg_per_page))
    ref = parse_cafe_url(url)
    values: dict[str, Any] = {"avg": None, "samples": None, "page": page_no, "club_id": None}
    page: Page | None = None
    note = ""
    if _cafe_blocked(ctx, ref):
        return RowResult({}, STATUS_FAIL, BLOCKED_CAFE_NOTE)

    club_id = ref.club_id
    if not club_id:
        page = ctx.page()
        page.open(url, [])
        page.wait_until(lambda: club_id_from_html(page.all_sources()) is not None, timeout=min(10, ctx.settings.page_timeout))
        club_id = resolve_club_id(ctx, ref, page)
    if not club_id:
        return RowResult(values, STATUS_FAIL, "카페 ID 를 찾지 못했습니다. 카페 메인 주소가 맞는지 확인하세요.")
    values["club_id"] = club_id

    counts: list[int] = []
    page = page or ctx.page()  # 로그인 쿠키를 API 호출에 쓰기 위해 먼저 띄운다
    # (1) 페이지 번호가 명시되는 목록 API
    for api in (
        f"https://apis.naver.com/cafe-web/cafe2/ArticleListV2dot1.json?search.clubid={club_id}"
        f"&search.queryType=lastArticle&search.page={page_no}&search.perPage={per}&search.boardtype=L&ad=false",
        f"https://apis.naver.com/cafe-web/cafe-boardlist-api/v1/cafes/{club_id}/menus/0/articles"
        f"?page={page_no}&pageSize={per}&sortBy=TIME&viewType=L",
    ):
        data = ctx.api_json(api, f"https://cafe.naver.com/f-e/cafes/{club_id}/menus/0")
        counts = extract_read_counts(data) if data is not None else []
        if counts:
            break

    # (2) 브라우저로 목록 화면을 열어 확인
    if not counts:
        page_marks = (f"page={page_no}&", f"page={page_no}", f"page%3D{page_no}")
        for list_url in (
            f"https://cafe.naver.com/f-e/cafes/{club_id}/menus/0?viewType=L&page={page_no}&size={per}",
            f"https://cafe.naver.com/ArticleList.nhn?search.clubid={club_id}&search.boardtype=L"
            f"&search.page={page_no}&userDisplay={per}",
        ):
            page.open(list_url, sel.get("frames", ["cafe_main"]))

            def page_json() -> list[int]:
                for resp in page.captured_json(lambda u: any(m in u for m in page_marks)):
                    found = extract_read_counts(resp.data)
                    if found:
                        return found
                return []

            page.wait_until(lambda: bool(page.list_view_texts(sel["rows"], sel["view_cell"])) or bool(page_json()))
            counts = page_json()
            if not counts:
                current = page.text(
                    [".prev-next a.on", "[aria-current='page']", "[aria-pressed='true']", "[class*='Pagination'] [class*='active']"],
                    need_digit=True,
                )
                if current and parse_count(current) not in (None, page_no):
                    continue  # 다른 페이지가 열렸으므로 믿을 수 없음
                counts = [c for c in (parse_count(t) for t in page.list_view_texts(sel["rows"], sel["view_cell"])) if c is not None]
                if counts and not current:
                    note = "페이지 번호 확인 불가"
            if counts:
                break

    if not counts:
        return finish(task, values, ctx, page, "게시글 목록을 읽지 못했습니다 (가입/로그인이 필요한 카페일 수 있음)")
    counts = counts[:per]
    values["avg"] = int(sum(counts) / len(counts))
    values["samples"] = len(counts)
    return finish(task, values, ctx, page, note)


# ================================================================ 4. 블로그 정보


VISITOR_WIDGET_URL = "https://blog.naver.com/NVisitorgp4Ajax.nhn?blogId={blog_id}"


def visitor_widget(ctx: Context, blog_id: str) -> tuple[str, list[tuple[str, int]]]:
    """블로그 방문자 위젯 데이터. ('ok' | 'hidden' | 'error', [(날짜, 방문자수)…]).

    위젯을 꺼둔 블로그는 네이버가 204(빈 응답)를 준다 → 'hidden'.
    """
    status, text = ctx.api_fetch(VISITOR_WIDGET_URL.format(blog_id=blog_id), f"https://blog.naver.com/{blog_id}")
    counts = parse_visitor_counts(text)
    if counts:
        return "ok", counts
    if status == 204 or (status == 200 and "visitorcnts" in text.lower()):
        return "hidden", []
    return "error", []


def _visitor_counts(ctx: Context, blog_id: str, page: Page | None) -> list[tuple[str, int]]:
    """방문자 위젯이 꺼진 블로그는 빈 목록을 돌려준다 (예외로 전체 작업이 멈추지 않게)."""
    url = f"https://blog.naver.com/NVisitorgp4Ajax.nhn?blogId={blog_id}"
    counts = parse_visitor_counts(ctx.api_text(url, f"https://blog.naver.com/{blog_id}"))
    if not counts and page is not None:
        try:
            page.open(url, [])
            counts = parse_visitor_counts(page.source())
        except WebDriverException:
            counts = []
    return counts


MOBILE_BLOG_APIS = (
    "https://m.blog.naver.com/rego/BlogInfo.naver?blogId={blog_id}",
    "https://m.blog.naver.com/api/blogs/{blog_id}",
)
_HTML_KEYS = {
    "nickname": re.compile(r'"nickName"\s*:\s*"([^"]+)"'),
    "name": re.compile(r'"blogName"\s*:\s*"([^"]+)"'),
}


class _BlogApi:
    """모바일 블로그 정보 API 응답 (필요할 때 한 번만 요청)."""

    def __init__(self, ctx: Context, blog_id: str):
        self.ctx, self.blog_id = ctx, blog_id
        self._data: list | None = None

    def data(self) -> list:
        if self._data is None:
            self._data = []
            for api in MOBILE_BLOG_APIS:
                found = self.ctx.api_json(api.format(blog_id=self.blog_id), f"https://m.blog.naver.com/{self.blog_id}")
                if found is not None:
                    self._data.append(found)
        return self._data

    def find(self, keys: list[str]):
        for data in self.data():
            value = find_key(data, keys)
            if value not in (None, ""):
                return value
        return None


def _blog_profile_api(ctx: Context, blog_id: str) -> tuple[str | None, str | None]:
    """(블로그명, 닉네임) - 화면에서 못 찾았을 때 모바일 API 로."""
    api = _BlogApi(ctx, blog_id)
    return api.find(["blogName"]), api.find(["nickName", "nickname"])


def crawl_blog_info_fast(ctx: Context, url: str) -> RowResult:
    """크롬 없이: 방문자 위젯(5일) + 모바일 블로그 정보(닉네임 · 블로그명)."""
    task = TASK_BY_ID["blog_info"]
    ref = parse_blog_url(url)
    if not ref.blog_id:
        return RowResult({}, STATUS_FAIL, "주소에서 블로그 ID 를 찾지 못했습니다.")
    blog_id = ref.blog_id
    api = _BlogApi(ctx, blog_id)
    nickname = api.find(["nickName", "nickname"])
    name = api.find(["blogName"])
    if not nickname or not name:
        status, html = ctx.api_fetch(f"https://m.blog.naver.com/{blog_id}", f"https://m.blog.naver.com/{blog_id}")
        if status == 200 and html:
            found = {k: (m.group(1) if (m := rx.search(html)) else None) for k, rx in _HTML_KEYS.items()}
            nickname = _first(nickname, found["nickname"])
            name = _first(name, found["name"])

    state, counts = visitor_widget(ctx, blog_id)
    counts = counts[-5:]  # 최근 5일 (오늘 포함)
    values = {
        "name": name,
        "nickname": nickname,
        "avg": int(sum(c for _, c in counts) / len(counts)) if counts else None,
    }
    if state == "hidden" and (name or nickname):
        return RowResult(values, STATUS_NO_WIDGET, "방문자 위젯이 없는 블로그 (엑셀 저장 시 자동 제외)")
    return finish(task, values, note="방문자 위젯 응답 없음" if state == "error" else "")


def crawl_blog_info(ctx: Context, url: str) -> RowResult:
    task = TASK_BY_ID["blog_info"]
    sel = ctx.selectors["blog_info"]
    ref: BlogRef = parse_blog_url(url)
    if not ref.blog_id:
        return RowResult({}, STATUS_FAIL, "주소에서 블로그 ID 를 찾지 못했습니다.")
    blog_id = ref.blog_id
    api = _BlogApi(ctx, blog_id)
    page = ctx.page()
    page.open(f"https://blog.naver.com/{blog_id}", sel.get("frames", ["mainFrame"]))
    # 프로필 위젯이 없는 블로그도 있으므로 오래 붙잡지 않는다
    page.wait_until(lambda: page.text(sel["nickname"]) is not None, timeout=min(8, ctx.settings.page_timeout))

    # 아이디가 바뀌었거나 없어진 블로그는 PC 주소가 다른 페이지로 넘어간다 → 그 화면 값은 믿지 않는다
    nickname = api.find(["nickName", "nickname"])
    name = api.find(["blogName"])
    if blog_id.lower() in page.driver.current_url.lower():
        nickname = _first(nickname, page.text(sel["nickname"]))
        name = _first(name, strip_suffixes(page.top_title(), BLOG_TITLE_SUFFIXES), page.text(sel["name"]))
    else:
        ctx.log(f"{blog_id}: PC 블로그 주소가 다른 페이지로 넘어가 화면 값은 쓰지 않습니다")

    counts = _visitor_counts(ctx, blog_id, page)[-5:]  # 최근 5일
    values = {
        "name": name,
        "nickname": nickname,
        "avg": int(sum(c for _, c in counts) / len(counts)) if counts else None,
    }
    if not counts and (name or nickname):
        return RowResult(values, STATUS_NO_WIDGET, "방문자 위젯이 없는 블로그 (엑셀 저장 시 자동 제외)")
    return finish(task, values, ctx, page)


# ================================================================ 5. 블로그 포스팅


LIKE_API = "https://blog.like.naver.com/v1/search/contents?suppress_response_codes=true&q=BLOG%5B{cid}%5D&isDuplication=true"
COMMENT_API = (
    "https://apis.naver.com/commentBox/cbox/web_naver_list_jsonp.json?ticket=blog&templateId=default&pool=blogid"
    "&lang=ko&country=&objectId={blog_no}_201_{log_no}&pageSize=1&indexSize=10&groupId={blog_no}"
    "&listType=OBJECT&pageType=default&_callback=cb"
)
LIKE_LAYER = ".u_likeit_layer"  # 반응 고르기 팝업: 공감이 불러와지기 전부터 '0' 이 들어 있어 읽으면 안 된다
_M_COMMENT = re.compile(r'commentCount="(\d+)"')                          # 모바일 글: commentCount="3"
_PC_COMMENT = re.compile(r'id="commentCount"[^>]*>\s*([\d,]*)\s*<')      # PC 글: <em id="commentCount"> 3 </em>
_OG_TITLE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]*)"')
_DATE_RES = [
    re.compile(r'class="[^"]*se_publishDate[^"]*"[^>]*>\s*([^<]+?)\s*<'),                  # PC 글
    re.compile(r'class="[^"]*blog_date[^"]*"[^>]*>\s*(?:<span[^>]*>\s*)?([^<]+?)\s*<'),    # 모바일 글
]
_ABS_DATE = re.compile(r"\d{4}\.\s*\d{1,2}\.\s*\d{1,2}")
_ADD_DATE = re.compile(r'addDate="(\d{12,13})"')  # 모바일 글: 작성 시각 (밀리초)
KST = dt.timezone(dt.timedelta(hours=9))


def _like_count_from(data: Any, cid: str | None) -> int | None:
    """공감 API 응답에서 그 글의 공감 수 (반응 종류 합계). 글 항목은 있는데 반응이 없으면 0."""
    for d in walk_dicts(data):
        reactions = d.get("reactions")
        if not isinstance(reactions, list):
            continue
        if cid and d.get("contentsId") not in (None, cid):
            continue
        return sum(parse_count(r.get("count")) or 0 for r in reactions if isinstance(r, dict))
    return None


def _comment_count_from_html(html: str) -> int | None:
    """댓글 칸이 있는데 숫자가 비어 있으면 댓글 0개다."""
    m = _M_COMMENT.search(html)
    if m:
        return int(m.group(1))
    m = _PC_COMMENT.search(html)
    if m:
        return parse_count(m.group(1)) if m.group(1) else 0
    return None


def _post_title_from_html(html: str) -> str | None:
    m = _OG_TITLE.search(html)
    return strip_suffixes(unescape(m.group(1)), BLOG_TITLE_SUFFIXES) if m else None


def _post_date_from_html(html: str) -> str | None:
    """'2026. 10. 2. 14:00' 형식. 화면 글자가 '3시간 전' 이면 작성 시각(addDate)으로 만든다."""
    for rx in _DATE_RES:
        m = rx.search(html)
        if m and _ABS_DATE.search(m.group(1)):
            return unescape(m.group(1)).strip()
    m = _ADD_DATE.search(html)
    if m:
        t = dt.datetime.fromtimestamp(int(m.group(1)) / 1000, KST)
        return f"{t.year}. {t.month}. {t.day}. {t.hour}:{t.minute:02d}"
    return None


def _like_api(ctx: Context, blog_id: str, log_no: str) -> int | None:
    cid = f"{blog_id}_{log_no}"
    data = ctx.api_json(LIKE_API.format(cid=cid), f"https://blog.naver.com/{blog_id}/{log_no}")
    return _like_count_from(data, cid) if data is not None else None


def _comment_api(ctx: Context, blog_id: str, log_no: str, api: "_BlogApi") -> int | None:
    blog_no = api.find(["blogNo"])
    if not blog_no:
        return None
    data = ctx.api_json(COMMENT_API.format(blog_no=blog_no, log_no=log_no),
                        f"https://blog.naver.com/PostView.naver?blogId={blog_id}&logNo={log_no}")
    count = find_key(data, ["count"]) if data is not None else None
    if isinstance(count, dict):
        return parse_count(_first(count.get("exposeCount"), count.get("total"), count.get("comment")))
    return None


def crawl_blog_post_fast(ctx: Context, url: str) -> RowResult:
    """크롬 없이: 공감 API + 모바일/PC 글 페이지 글자(댓글 수 · 제목 · 작성일) + 블로그 정보(닉네임)."""
    task = TASK_BY_ID["blog_post"]
    ref = parse_blog_url(url)
    if not (ref.blog_id and ref.log_no):
        return RowResult({}, STATUS_FAIL, "주소에서 블로그 ID 와 글 번호를 찾지 못했습니다.")
    blog_id, log_no = ref.blog_id, ref.log_no
    api = _BlogApi(ctx, blog_id)
    values = {
        "title": None,
        "nickname": api.find(["nickName", "nickname"]),
        "likes": _like_api(ctx, blog_id, log_no),
        "comments": None,
        "date": None,
    }
    for page_url in (f"https://m.blog.naver.com/{blog_id}/{log_no}",
                     f"https://blog.naver.com/PostView.naver?blogId={blog_id}&logNo={log_no}"):
        if values["comments"] is not None and values["title"] and values["date"]:
            break
        status, html = ctx.api_fetch(page_url, f"https://blog.naver.com/{blog_id}")
        if status != 200 or not html:
            continue
        values["comments"] = _first(values["comments"], _comment_count_from_html(html))
        values["title"] = _first(values["title"], _post_title_from_html(html))
        values["date"] = _first(values["date"], _post_date_from_html(html))
    if values["comments"] is None:
        values["comments"] = _comment_api(ctx, blog_id, log_no, api)
    return finish(task, values)


def crawl_blog_post(ctx: Context, url: str) -> RowResult:
    """크롬으로 글을 열어서 읽는다 (빠른 수집에서 빈 값이 남았을 때)."""
    task = TASK_BY_ID["blog_post"]
    sel = ctx.selectors["blog_post"]
    ref = parse_blog_url(url)
    target = url
    if ref.blog_id and ref.log_no:
        target = f"https://blog.naver.com/PostView.naver?blogId={ref.blog_id}&logNo={ref.log_no}"
    cid = f"{ref.blog_id}_{ref.log_no}" if ref.blog_id and ref.log_no else None

    page = ctx.page()
    page.open(target, sel.get("frames", ["mainFrame"]))
    page.wait_until(lambda: page.text(sel["title"]) is not None or page.count(sel["comments"]) > 0)

    values = {
        "title": page.text(sel["title"]),
        "likes": None,
        "comments": _count(page.text(sel["comments"], need_digit=True), COMMENT_LABELS),
        "date": page.text(sel["date"], need_digit=True),
        "nickname": page.text(sel.get("nickname", [])),
    }
    if values["comments"] is None and page.count(sel["comments"]) > 0:
        values["comments"] = 0  # 댓글 칸은 있는데 숫자가 없음 = 댓글 0개

    # 공감: (1) 네이버 공감 API  (2) 페이지가 받아온 공감 응답  (3) 하트 옆 숫자 (숨은 반응 팝업의 0 은 제외)
    if ref.blog_id and ref.log_no:
        values["likes"] = _like_api(ctx, ref.blog_id, ref.log_no)
    if values["likes"] is None:
        def from_page() -> int | None:
            for resp in page.captured_json(lambda u: "like.naver.com" in u):
                found = _like_count_from(resp.data, cid)
                if found is not None:
                    return found
            return _count(page.text(sel["likes"], need_digit=True, exclude=LIKE_LAYER), LIKE_LABELS)

        page.wait_until(lambda: from_page() is not None, timeout=min(10, ctx.settings.page_timeout))
        values["likes"] = from_page()

    if values["nickname"] is None:
        for resp in page.captured_json():
            values["nickname"] = _first(values["nickname"], find_key(resp.data, ["nickName", "nickname"]))
    if values["nickname"] is None and ref.blog_id:
        values["nickname"] = _blog_profile_api(ctx, ref.blog_id)[1]
    if values["comments"] is None and ref.blog_id and ref.log_no:
        values["comments"] = _comment_api(ctx, ref.blog_id, ref.log_no, _BlogApi(ctx, ref.blog_id))
    values["title"] = _first(values["title"], strip_suffixes(page.top_title(), BLOG_TITLE_SUFFIXES))
    return finish(task, values, ctx, page)


# ================================================================ 6. 지식iN


KIN_TITLE_ICON = ".endTitleSection .iconQuestion"  # 새 화면: 제목 앞 아이콘 안에 숨은 글자 '질문'


def crawl_kin(ctx: Context, url: str) -> RowResult:
    task = TASK_BY_ID["kin"]
    sel = ctx.selectors["kin"]
    page = ctx.page()
    page.open(url, sel.get("frames", []))

    def views_now() -> int | None:
        found = _count(page.text(sel["views"], need_digit=True, contains=["조회"]), VIEW_LABELS)
        return found if found is not None else regex_count(page.body_text(), VIEW_LABELS)

    # 화면 요소를 못 찾아도 본문에 '조회수 N' 이 보이면 바로 넘어간다 (시간 초과까지 기다리지 않게)
    page.wait_until(lambda: views_now() is not None)
    views = views_now()
    title = page.text(sel["title"])
    if title and title.startswith("질문") and page.count([KIN_TITLE_ICON]) > 0:
        title = title[len("질문"):].strip() or None
    title = _first(title, strip_suffixes(page.top_title(), KIN_TITLE_SUFFIXES))
    return finish(task, {"title": title, "views": views}, ctx, page)


# ================================================================ 작업 목록

TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "cafe_info",
        "카페 정보",
        "카페 주소를 넣으면 카페명과 회원수를 가져옵니다.",
        "https://cafe.naver.com/카페주소\n한 줄에 하나씩 입력",
        (
            Column("name", "카페명", width=26, required=True),
            Column("members", "회원수", "int", width=12, required=True),
            Column("club_id", "카페 ID", width=12),
        ),
        crawl_cafe_info,
    ),
    TaskSpec(
        "cafe_article",
        "카페 게시글",
        "게시글 주소로 작성자 닉네임 · 조회수 · 댓글수 · 좋아요를 가져옵니다.",
        "https://cafe.naver.com/카페주소/글번호\n한 줄에 하나씩 입력",
        (
            Column("title", "제목", width=36),
            Column("nickname", "닉네임", width=14),
            Column("views", "조회수", "int", width=11, required=True),
            Column("comments", "댓글수", "int", width=11, required=True),
            Column("likes", "좋아요", "int", width=11, required=True),
            Column("date", "작성일", width=15),
        ),
        crawl_cafe_article,
    ),
    TaskSpec(
        "cafe_avg",
        "카페 평균 조회수",
        "전체글보기 N페이지(기본 10페이지 · 15개) 글들의 평균 조회수를 계산합니다.",
        "https://cafe.naver.com/카페주소\n한 줄에 하나씩 입력",
        (
            Column("avg", "평균 조회수", "int", width=14, required=True),
            Column("samples", "표본 글 수", "int", width=11),
            Column("page", "페이지", "int", width=9),
            Column("club_id", "카페 ID", width=12),
        ),
        crawl_cafe_avg,
        ("* 평균 조회수: 전체글보기 해당 페이지 글(공지 제외)의 조회수 평균",),
    ),
    TaskSpec(
        "blog_info",
        "블로그 정보",
        "블로그 주소로 닉네임 · 블로그명 · 일방문자수(5일 평균)를 가져옵니다. 방문자 많은 순 정렬.",
        "https://blog.naver.com/블로그아이디\n한 줄에 하나씩 입력",
        (
            Column("nickname", "닉네임", width=16, required=True),
            Column("name", "블로그명", width=26, required=True),
            Column("url", "블로그링크", width=34),
            Column("avg", "일방문자수(5일 평균)", "int", width=14, required=True),
        ),
        crawl_blog_info,
        (
            "* 일방문자수(5일 평균): 네이버 블로그 방문자 위젯 기준 최근 5일 평균 (오늘 포함), 많은 순 정렬",
        ),
        sort_desc="avg",
        fast=crawl_blog_info_fast,
    ),
    TaskSpec(
        "blog_post",
        "블로그 포스팅",
        "포스팅 주소로 작성자 닉네임 · 공감수 · 댓글수를 가져옵니다.",
        "https://blog.naver.com/블로그아이디/글번호\n한 줄에 하나씩 입력",
        (
            Column("title", "제목", width=36),
            Column("nickname", "닉네임", width=14),
            Column("likes", "공감수", "int", width=11, required=True),
            Column("comments", "댓글수", "int", width=11, required=True),
            Column("date", "작성일", width=15),
        ),
        crawl_blog_post,
        fast=crawl_blog_post_fast,
    ),
    TaskSpec(
        "kin",
        "지식iN",
        "지식iN 질문 주소로 조회수를 가져옵니다.",
        "https://kin.naver.com/qna/detail.naver?d1id=…&docId=…\n한 줄에 하나씩 입력",
        (
            Column("title", "제목", width=40),
            Column("views", "조회수", "int", width=11, required=True),
        ),
        crawl_kin,
    ),
)

TASK_BY_ID: dict[str, TaskSpec] = {t.id: t for t in TASKS}
