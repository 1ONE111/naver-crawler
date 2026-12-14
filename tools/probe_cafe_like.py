"""카페 게시글 좋아요 · 글 정보 API 검증 (GitHub Actions 'Diagnose' 워크플로에서 실행).

    python tools/probe_cafe_like.py <카페 게시글 URL> ...

1) 글 정보 API: 조회 · 댓글 · 좋아요 관련 키
2) 좋아요 API 후보 주소 (한 글씩): 상태 코드와 응답 앞부분
3) 묶음 조회 (여러 글을 한 번에)
4) 비정상 요청 (없는 글 번호 · 잘못된 형식)의 응답 모양
5) 창을 띄운 크롬(xvfb)에서 글 화면이 뜨는지, 페이지가 부르는 좋아요 주소
"""

import json
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from naver_crawler.config import Settings  # noqa: E402
from naver_crawler.crawlers import TASK_BY_ID, Context  # noqa: E402
from naver_crawler.engine import Engine  # noqa: E402
from naver_crawler.http import DEFAULT_UA  # noqa: E402
from naver_crawler.parsing import find_key, load_json_loose, parse_cafe_url, walk_dicts  # noqa: E402
from naver_crawler.selectors import load_selectors  # noqa: E402

GATE = "https://apis.naver.com/cafe-web/cafe2/CafeGateInfo.json?cluburl={slug}"
ARTICLE = "https://apis.naver.com/cafe-web/cafe-articleapi/v2.1/cafes/{club}/articles/{aid}?query=&useCafeId=true&requestFrom=A"
LIKE_HOSTS = ["https://route-like.naver.com", "https://cafe.like.naver.com", "https://common.like.naver.com"]
LIKE_PATH = "/v1/search/contents?suppress_response_codes=true&q={q}&isDuplication=true"
REF = "https://cafe.naver.com/"


def headless_check(urls: list[str]) -> None:
    """창 숨김 크롬: 기본 UA vs 일반 크롬 UA (PROBE_CHROME_BIN 이 있으면 그 크롬)."""
    import os

    binary = os.environ.get("PROBE_CHROME_BIN") or None
    base_args = os.environ.get("NAVER_CRAWLER_CHROME_ARGS", "")
    for label, ua in (("기본 UA", None), ("일반 크롬 UA", "auto")):
        print(f"\n=== 창 숨김 + {label} ===")
        os.environ["NAVER_CRAWLER_CHROME_ARGS"] = base_args
        settings = Settings(headless=True, keep_login=False, request_delay=0.5, page_timeout=15,
                            save_debug_html=False, chrome_binary=binary,
                            chromedriver_path=os.environ.get("PROBE_DRIVER_BIN") or "")
        engine = Engine(settings, lambda msg: print(f"  log: {msg}"))
        try:
            drv = engine.browser.driver()
            real = drv.execute_script("return navigator.userAgent")
            if ua == "auto":
                drv.execute_cdp_cmd("Network.setUserAgentOverride", {"userAgent": real.replace("HeadlessChrome", "Chrome")})
            print("  navigator.userAgent =", drv.execute_script("return navigator.userAgent"))
            print("  userAgentData.brands =", drv.execute_script(
                "return navigator.userAgentData ? navigator.userAgentData.brands.map(b => b.brand + ' ' + b.version).join(', ') : '-'"))
            results = {}
            items = list(enumerate(urls))
            engine.run(TASK_BY_ID["cafe_article"], items, threading.Event(), on_result=lambda k, r: results.__setitem__(k, r))
            for i, u in items:
                r = results.get(i)
                print(f"- {u}: {r.status if r else '-'} {r.values if r else ''} {r.message if r else ''}")
        finally:
            engine.shutdown()


def get(s: requests.Session, url: str, referer: str = REF) -> tuple[int | None, str, float]:
    t = time.monotonic()
    try:
        r = s.get(url, headers={"Referer": referer}, timeout=15)
        r.encoding = r.encoding or "utf-8"
        return r.status_code, r.text, time.monotonic() - t
    except requests.RequestException as exc:
        return None, f"ERROR {exc}", time.monotonic() - t


def like_q(pairs: list[tuple[str, str]], fmt: str) -> str:
    return quote("|".join(fmt.format(club=c, aid=a) for c, a in pairs), safe="")


def summarize_like(data) -> list[str]:
    out = []
    for d in walk_dicts(data):
        if "contentsId" in d or "reactions" in d:
            reactions = d.get("reactions")
            total = sum((r.get("count") or 0) for r in reactions if isinstance(r, dict)) if isinstance(reactions, list) else None
            out.append(f"contentsId={d.get('contentsId')} serviceId={d.get('serviceId')} isDisplay={d.get('isDisplay')} "
                       f"reactions={'없음' if reactions is None else len(reactions)} 합계={total}")
    return out


def main(urls: list[str]) -> None:
    s = requests.Session()
    s.headers.update({"User-Agent": DEFAULT_UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    pairs: list[tuple[str, str, str]] = []  # (url, club, aid)

    print("=== 1) 글 정보 API ===")
    for url in urls:
        ref = parse_cafe_url(url)
        st, text, _ = get(s, GATE.format(slug=ref.slug))
        club = find_key(load_json_loose(text), ["cafeId", "clubId"]) if st == 200 else None
        if not club:
            print(f"- {url}: 카페 ID 못 찾음 (gate {st})")
            continue
        st, text, sec = get(s, ARTICLE.format(club=club, aid=ref.article_id))
        data = load_json_loose(text)
        keys = {}
        for d in walk_dicts(data) if data is not None else []:
            for k, v in d.items():
                if (k in ("readCount", "commentCount", "errorCode", "reason") or "like" in k.lower()
                        or "sympathy" in k.lower()) and k not in keys and not isinstance(v, (dict, list)):
                    keys[k] = v
        print(f"- {url}: club={club} {st} {sec:.1f}초 {json.dumps(keys, ensure_ascii=False)[:300]}")
        if st == 200:
            pairs.append((url, str(club), ref.article_id))
        time.sleep(0.5)

    if not pairs:
        return
    print("\n=== 2) 좋아요 API 후보 (첫 3개 글) ===")
    formats = ["CAFE[{club}_{aid}]", "CAFE[{aid}]", "CAFE[{club}-{aid}]"]
    working: tuple[str, str] | None = None
    for host in LIKE_HOSTS:
        for fmt in formats:
            for url, club, aid in pairs[:3]:
                q = like_q([(club, aid)], fmt)
                st, text, sec = get(s, host + LIKE_PATH.format(q=q), url)
                data = load_json_loose(text)
                summ = summarize_like(data) if data is not None else []
                print(f"- {host} {fmt} {aid}: {st} {sec:.1f}초 {summ or text[:200]!r}")
                if st == 200 and any(f"_{aid}" in x or f"={aid} " in x for x in summ) and working is None:
                    working = (host, fmt)
                time.sleep(0.3)
    print(f"\n동작하는 조합: {working}")
    if working is None:
        browser_probe(pairs[:3])
        return
    host, fmt = working

    print("\n=== 2b) 전체 글 한 개씩 ===")
    single: dict[str, int | None] = {}
    for url, club, aid in pairs:
        st, text, sec = get(s, host + LIKE_PATH.format(q=like_q([(club, aid)], fmt)), url)
        summ = summarize_like(load_json_loose(text))
        print(f"- {url}: {st} {sec:.1f}초 {summ}")
        time.sleep(0.3)

    print("\n=== 3) 묶음 조회 ===")
    for size in (5, 10, len(pairs)):
        chunk = pairs[:size]
        st, text, sec = get(s, host + LIKE_PATH.format(q=like_q([(c, a) for _u, c, a in chunk], fmt)))
        summ = summarize_like(load_json_loose(text))
        print(f"- {size}개 한 번에: {st} {sec:.1f}초 항목 {len(summ)}개")
        for line in summ:
            print(f"      {line}")
        time.sleep(0.5)

    print("\n=== 4) 비정상 요청 ===")
    _u, club, aid = pairs[0]
    cases = {
        "없는 글 번호": like_q([(club, "999999999")], fmt),
        "없는 카페 ID": like_q([("1", aid)], fmt),
        "형식 틀림": quote("CAFE[]", safe=""),
        "서비스 이름 틀림": quote(f"CAFEX[{club}_{aid}]", safe=""),
        "빈 질의": "",
    }
    for name, q in cases.items():
        st, text, sec = get(s, host + LIKE_PATH.format(q=q))
        print(f"- {name}: {st} {text[:300]!r}")
        time.sleep(0.3)
    st, text, _ = get(s, host + LIKE_PATH.replace("suppress_response_codes=true&", "").format(q=like_q([(club, '999999999')], fmt)))
    print(f"- 없는 글 번호 (suppress 끔): {st} {text[:300]!r}")

    browser_probe(pairs[:3])


def browser_probe(pairs: list[tuple[str, str, str]]) -> None:
    print("\n=== 5) 창을 띄운 크롬 (xvfb, 로그인 안 함) ===")
    settings = Settings(headless=False, keep_login=False, request_delay=0.5, page_timeout=15, save_debug_html=False)
    engine = Engine(settings, lambda msg: print(f"  log: {msg}"))
    try:
        ctx = Context(engine.browser, engine.http, settings, load_selectors(), threading.Event(), lambda m: None)
        sel = load_selectors()["cafe_article"]
        for url, _club, _aid in pairs:
            page = ctx.page()
            t = time.monotonic()
            page.open(url, sel.get("frames", ["cafe_main"]))
            shown = page.wait_until(lambda: len(page.body_text()) > 50, timeout=15)
            time.sleep(3)
            page.enter_frame()
            body = page.body_text()
            print(f"- {url}: 화면 {'뜸' if shown else '안 뜸'} ({time.monotonic() - t:.1f}초) 본문 {len(body)}자")
            print(f"      {body[:200]!r}")
            for resp in page.captured_json():
                if "like" in resp.url.lower():
                    print(f"      [좋아요 응답] {resp.url[:220]}")
                    print("         " + "; ".join(summarize_like(resp.data))[:300])
        results = {}
        engine.run(TASK_BY_ID["cafe_article"], [(i, u) for i, (u, _c, _a) in enumerate(pairs)], threading.Event(),
                   on_result=lambda k, r: results.__setitem__(k, r))
        for i, (u, _c, _a) in enumerate(pairs):
            r = results.get(i)
            print(f"- 크롤러 {u}: {r.status if r else '-'} {r.values if r else ''} {r.message if r else ''}")
    finally:
        engine.shutdown()




def probe2(urls: list[str]) -> None:
    """2차: 올바른 contentsId(카페ID_카페주소_글번호), 카페 ID 못 찾은 카페, 창 숨김 + 일반 UA."""
    import os

    s = requests.Session()
    s.headers.update({"User-Agent": DEFAULT_UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    rows = []
    print("=== A) 카페 정보(gate) 응답 ===")
    for url in urls:
        ref = parse_cafe_url(url)
        st, text, _ = get(s, GATE.format(slug=ref.slug))
        data = load_json_loose(text)
        club = find_key(data, ["cafeId", "clubId", "clubid"]) if data is not None else None
        if not club:
            print(f"- {url}: {st} {text[:400]!r}")
            continue
        rows.append((url, str(club), ref.slug, ref.article_id))

    def q(items, fmt):
        return quote("|".join(fmt.format(club=c, slug=sl, aid=a) for _u, c, sl, a in items), safe="")

    host = "https://route-like.naver.com"
    print("\n=== B) 한 개씩: 카페ID_카페주소_글번호 ===")
    for row in rows:
        st, text, sec = get(s, host + LIKE_PATH.format(q=q([row], "CAFE[{club}_{slug}_{aid}]")), row[0])
        print(f"- {row[0]}: {st} {sec:.1f}초 {summarize_like(load_json_loose(text))}")
        time.sleep(0.3)
    print("\n=== C) 묶음 (전체 한 번에) ===")
    st, text, sec = get(s, host + LIKE_PATH.format(q=q(rows, "CAFE[{club}_{slug}_{aid}]")))
    for line in summarize_like(load_json_loose(text)):
        print(f"      {line}")
    print(f"  {st} {sec:.1f}초")
    print("\n=== D) 잘못된 카페주소 / 대문자 ===")
    r0 = rows[0]
    for name, fmt in (("카페주소 틀림", "CAFE[{club}_wrongslug_{aid}]"), ("대문자", "CAFE[{club}_" + r0[2].upper() + "_{aid}]")):
        st, text, _ = get(s, host + LIKE_PATH.format(q=q([r0], fmt)))
        print(f"- {name}: {summarize_like(load_json_loose(text))}")

    print("\n=== E) 창 숨김 크롬 + 일반 UA ===")
    os.environ["NAVER_CRAWLER_CHROME_ARGS"] = os.environ.get("NAVER_CRAWLER_CHROME_ARGS", "") + f' "--user-agent={DEFAULT_UA}"'
    settings = Settings(headless=True, keep_login=False, request_delay=0.5, page_timeout=15, save_debug_html=False)
    engine = Engine(settings, lambda msg: print(f"  log: {msg}"))
    try:
        ctx = Context(engine.browser, engine.http, settings, load_selectors(), threading.Event(), lambda m: None)
        page = ctx.page()
        page.open(rows[0][0], ["cafe_main"])
        print("  navigator.userAgent =", page.driver.execute_script("return navigator.userAgent"))
        shown = page.wait_until(lambda: len(page.body_text()) > 50, timeout=15)
        print(f"  화면 {'뜸' if shown else '안 뜸'} 본문 {len(page.body_text())}자")
        results = {}
        items = [(i, r[0]) for i, r in enumerate(rows[:3])]
        engine.run(TASK_BY_ID["cafe_article"], items, threading.Event(), on_result=lambda k, r: results.__setitem__(k, r))
        for i, u in items:
            r = results.get(i)
            print(f"- 크롤러 {u}: {r.status if r else '-'} {r.values if r else ''} {r.message if r else ''}")
    finally:
        engine.shutdown()


if __name__ == "__main__":
    _urls = [a for a in sys.argv[1:] if a.startswith("http")]
    if "likeprobe3" in sys.argv:
        headless_check(_urls)
    elif "likeprobe2" in sys.argv:
        probe2(_urls)
    else:
        main(_urls)
