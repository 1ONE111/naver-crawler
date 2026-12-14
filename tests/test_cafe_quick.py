"""카페: 크롬을 열기 전 확인 (접근 제한 카페), 작성일 시간대."""

import threading

from naver_crawler.config import Settings
from naver_crawler.crawlers import BLOCKED_CAFE_NOTE, TASK_BY_ID, _format_ts
from naver_crawler.engine import Engine
from tests.fake_naver import FakeHttp

GATE = "https://apis.naver.com/cafe-web/cafe2/CafeGateInfo.json?cluburl="
# 실제 네이버 응답 모양 (2026-12, 운영원칙으로 이용이 제한된 카페)
BLOCKED = ('\r\n{ \r\n\t"message" : {\r\n\t\t"status" : "500",\r\n\t\t"error" : {\r\n\t\t\t"code" : "0003",\r\n'
           '\t\t\t"msg" : "이 카페는 접근하실 수 없습니다. 이 카페는 네이버 이용약관 및 운영원칙에서 제한하고 있는 목적으로 '
           '개설되었거나 제한 대상이 되는 활동이 확인되어 이용이 제한되었습니다."\r\n\t\t}\r\n\t}\r\n}')


def run(task_id, urls, responses):
    eng = Engine(Settings(headless=True, keep_login=False, request_delay=0))
    eng.http = FakeHttp(responses)
    results = {}
    eng.run(TASK_BY_ID[task_id], list(enumerate(urls)), threading.Event(),
            on_result=lambda k, r: results.__setitem__(k, r))
    return eng, [results[i] for i in range(len(urls))]


def test_blocked_cafe_article_fails_fast_without_chrome():
    eng, res = run("cafe_article", ["https://cafe.naver.com/badcafe/1", "https://cafe.naver.com/badcafe/2"],
                   {GATE + "badcafe": BLOCKED})
    for r in res:
        assert r.status == "실패"
        assert r.message == BLOCKED_CAFE_NOTE
    assert not eng.browser.is_running()  # 크롬을 띄우지 않았다
    assert eng.http.calls.count(GATE + "badcafe") == 1  # 같은 카페는 한 번만 확인


def test_blocked_cafe_info_and_avg_fail_fast():
    for task in ("cafe_info", "cafe_avg"):
        eng, (r,) = run(task, ["https://cafe.naver.com/badcafe"], {GATE + "badcafe": BLOCKED})
        assert (r.status, r.message) == ("실패", BLOCKED_CAFE_NOTE), task
        assert not eng.browser.is_running()


def test_format_ts_is_korean_time_in_screen_format():
    # 1795503480000 = 2026-11-24 06:58 UTC = 15:58 한국 시간 (화면 표기 '2026.11.24. 15:58')
    assert _format_ts(1795503480000) == "2026.11.24. 15:58"
    assert _format_ts("1795503480") == "2026.11.24. 15:58"
