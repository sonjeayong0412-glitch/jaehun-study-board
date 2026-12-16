"""화면 빌드 번호(?build)와 타이머 카드·관리자 배너 계산 통일 회귀 테스트.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import os
import re
import sys
import tempfile
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-build-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Pin": os.environ["ADMIN_PIN"]}


class BuildVersionTest(unittest.TestCase):
    def setUp(self):
        self.client = board.app.test_client()

    # 1) HTML(관리자·아이 화면 둘 다)에 지금 index.html 빌드 번호가 박히고, /api/state의 build와 같다
    def test_html_meta_build_matches_state_build(self):
        state = self.client.get("/api/state").get_json()
        build = state.get("build")
        self.assertTrue(build and build.startswith("idx-"), build)
        light = self.client.get("/api/state?light=1").get_json()
        self.assertEqual(light.get("build"), build)

        for url in ("/", "/?admin=true"):
            html = self.client.get(url).get_data(as_text=True)
            m = re.search(r'<meta name="board-build" content="([^"]+)"', html)
            self.assertIsNotNone(m, url)
            self.assertEqual(m.group(1), build, url)
        self.assertNotIn("board-build", "")

    # 2) index.html이 바뀌면(mtime) 빌드 번호와 ETag가 함께 바뀐다
    def test_build_tracks_index_mtime(self):
        html, mtime = board._index_html()
        self.assertEqual(board._page_build(), f"idx-{int(mtime)}")

    # 3) 카드와 배너가 같은 "지금 이 과목의 서버 초" 함수(liveSubjectSecFor)를 쓰고,
    #    한 1초 틱에서 같은 nowMs로 둘 다 계산한다(예전처럼 카드만 낡은 subject_times로 떨어지지 않게)
    def test_card_and_banner_share_live_seconds(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("function liveSubjectSecFor(subj, nowMs)", html)
        disp = html[html.index("function subjectDisplaySec("):]
        disp = disp[:disp.index("\n      }")]
        self.assertIn("liveSubjectSecFor(subj, nowMs)", disp)
        self.assertNotIn("liveTimerInfo(", disp)
        tick = html[html.index("function tickLiveTimers()"):]
        tick = tick[:tick.index("setInterval(tickLiveTimers")]
        self.assertIn("const nowMs = Date.now();", tick)
        self.assertIn("updateTimerUI(nowMs)", tick)
        self.assertIn("renderAdminLiveTimer(nowMs)", tick)

    # 4) 오래 열어 둔 화면이 옛 계산으로 남지 않게 build가 다르면 새로 불러온다
    def test_page_reloads_when_server_build_changes(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('meta[name="board-build"]', html)
        self.assertIn("data.build !== PAGE_BUILD", html)
        self.assertIn("location.reload()", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
