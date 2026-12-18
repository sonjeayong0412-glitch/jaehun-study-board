"""금요일(눈높이 수업) 쉬는 날 테스트.

- 매주 금요일은 눈높이 수업이 있는 쉬는 날로 본다.
- 목요일에 공부한 기록은 금요일을 건너뛰고 토요일에 이어진다(날짜 전환·할 일 완료 모두).
- 금요일에 예외적으로 공부했으면 토요일에 그대로 +1 이어진다.
- 토요일을 거르고 일요일이 되면(금요일 말고 다른 날을 건너뜀) streak는 초기화된다.
- 주간 달력의 금요일 칸에는 off_day/off_note("눈높이 수업")가 내려가고,
  오늘 state에는 today_is_off_day가 내려간다.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-friday-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402

THU = "2026-12-17"
FRI = "2026-12-18"
SAT = "2026-12-19"
SUN = "2026-12-20"
MON = "2026-12-21"


def kst_dt(date_key, hour=12):
    y, m, d = (int(p) for p in date_key.split("-"))
    return datetime(y, m, d, hour, 0, 0, tzinfo=board.KST)


def prev_day(date_key):
    return (kst_dt(date_key).date() - timedelta(days=1)).strftime("%Y-%m-%d")


class FridayOffDayHelpersTest(unittest.TestCase):
    def test_friday_is_off_day(self):
        self.assertTrue(board.is_off_day_kst(FRI))
        self.assertFalse(board.is_off_day_kst(THU))
        self.assertFalse(board.is_off_day_kst(SAT))
        self.assertFalse(board.is_off_day_kst(""))

    def test_prev_study_day_skips_friday(self):
        self.assertEqual(board.prev_study_day_kst(SAT), THU)
        self.assertEqual(board.prev_study_day_kst(SUN), SAT)
        self.assertEqual(board.prev_study_day_kst(FRI), THU)

    def test_streak_continues_from(self):
        self.assertTrue(board.streak_continues_from(THU, SAT, FRI))  # 금요일 건너뛰고 목요일 → 토요일
        self.assertTrue(board.streak_continues_from(FRI, SAT, FRI))  # 금요일에 공부했으면 그대로 이어짐
        self.assertFalse(board.streak_continues_from(THU, SUN, SAT))  # 토요일을 건너뛰면 끊김
        self.assertTrue(board.streak_continues_from(FRI, FRI, THU))  # 오늘 이미 공부했으면 유지
        self.assertFalse(board.streak_continues_from(MON, FRI, THU))
        self.assertTrue(board.streak_continues_from(MON, MON, SUN))


class FridayOffDayBoardTest(unittest.TestCase):
    def setUp(self):
        self._orig_db_path = board.DB_PATH
        self._orig_db_initialized = board._db_initialized
        self._orig_last_checked_date = board._last_checked_date
        tmpdir = tempfile.mkdtemp(prefix="jaehun-friday-")
        board.DB_PATH = os.path.join(tmpdir, "study.db")
        board._db_initialized = False
        board._last_checked_date = None
        self.addCleanup(self._restore_globals)
        self.client = board.app.test_client()

    def _restore_globals(self):
        board.DB_PATH = self._orig_db_path
        board._db_initialized = self._orig_db_initialized
        board._last_checked_date = self._orig_last_checked_date

    def _init_on(self, day):
        with mock.patch.object(board, "today_kst", return_value=day), mock.patch.object(
            board, "yesterday_kst", return_value=prev_day(day)
        ), mock.patch.object(board, "now_kst", return_value=kst_dt(day)):
            conn = board.get_db()
            try:
                board.init_db(conn)
            finally:
                conn.close()

    def _prepare_streak(self, last_streak, streak_days, last_active):
        """마지막 공부일(last_streak)과 streak_days가 저장된 상태를 만든다."""
        conn = board.get_db()
        try:
            board.set_meta(conn, "streak_days", str(streak_days))
            board.set_meta(conn, "last_streak_date", last_streak)
            board.set_meta(conn, "last_active_date", last_active)
            conn.commit()
        finally:
            conn.close()

    def _meta(self, key):
        conn = board.get_db()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else ""
        finally:
            conn.close()

    def _add_task(self, task_id, target_date):
        conn = board.get_db()
        try:
            conn.execute(
                "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order, target_date, completion_mode, vocab_list) "
                "VALUES (?, '수학', '복습 문제 풀기', 20, 0, '', '어땠어?', 0, 1, ?, 'question', '')",
                (task_id, target_date),
            )
            conn.commit()
        finally:
            conn.close()

    def _complete(self, day, task_id):
        with mock.patch.object(board, "today_kst", return_value=day), mock.patch.object(
            board, "yesterday_kst", return_value=prev_day(day)
        ), mock.patch.object(board, "now_kst", return_value=kst_dt(day, 19)):
            res = self.client.post(f"/api/tasks/{task_id}/complete", json={"memo": "다 했어요"})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    # 1) 금요일 당일 날짜 전환: 어제(목요일) 공부 기록이 있으면 streak를 잃지 않는다
    def test_rollover_on_friday_keeps_streak(self):
        self._init_on(THU)
        self._prepare_streak(THU, 3, THU)
        board._last_checked_date = THU

        self._init_on(FRI)
        self.assertEqual(self._meta("streak_days"), "3")
        self.assertEqual(self._meta("last_streak_date"), THU)

    # 2) 금요일을 한 번도 열지 않고 토요일로 넘어가도 목요일 기록이 이어진다
    def test_rollover_friday_to_saturday_keeps_thursday_streak(self):
        self._init_on(THU)
        self._prepare_streak(THU, 3, THU)
        board._last_checked_date = THU

        self._init_on(SAT)
        self.assertEqual(self._meta("streak_days"), "3")

    # 3) 금요일 날짜 전환을 거친 뒤 토요일이 되어도 streak가 유지된다
    def test_rollover_thursday_to_friday_to_saturday_keeps_streak(self):
        self._init_on(THU)
        self._prepare_streak(THU, 3, THU)
        board._last_checked_date = THU

        self._init_on(FRI)
        self._init_on(SAT)
        self.assertEqual(self._meta("streak_days"), "3")

    # 4) 토요일에 할 일을 끝내면 목요일 기록에 이어 +1 (3 → 4)
    def test_complete_on_saturday_after_friday_off_day_continues_streak(self):
        self._init_on(THU)
        self._add_task("t1", THU)
        self._prepare_streak(THU, 3, THU)
        board._last_checked_date = THU

        state = self._complete(SAT, "t1")
        self.assertEqual(state["streak_days"], 4)
        self.assertEqual(self._meta("last_streak_date"), SAT)

    # 5) 금요일에 예외적으로 공부했으면(last_streak=금요일) 토요일에 당연히 +1
    def test_complete_on_saturday_after_friday_study_continues_streak(self):
        self._init_on(FRI)
        self._add_task("t1", FRI)
        self._prepare_streak(FRI, 4, FRI)
        board._last_checked_date = FRI

        state = self._complete(SAT, "t1")
        self.assertEqual(state["streak_days"], 5)
        self.assertEqual(self._meta("last_streak_date"), SAT)

    # 6) 금요일이 아니라 토요일을 건너뛰면(일요일 전환) streak는 초기화된다
    def test_rollover_to_sunday_without_saturday_resets_streak(self):
        self._init_on(THU)
        self._prepare_streak(THU, 3, THU)
        board._last_checked_date = THU

        self._init_on(SUN)
        self.assertEqual(self._meta("streak_days"), "0")

    # 7) 건너뛴 뒤(new day)에 처음 완료하면 1부터 다시 시작한다
    def test_complete_after_missed_saturday_restarts_at_one(self):
        self._init_on(THU)
        self._add_task("t1", THU)
        self._prepare_streak(THU, 3, THU)
        board._last_checked_date = THU

        state = self._complete(SUN, "t1")
        self.assertEqual(state["streak_days"], 1)
        self.assertEqual(self._meta("last_streak_date"), SUN)

    # 8) 평소처럼 어제 공부하고 오늘 완료하면 +1
    def test_complete_on_regular_day_continues_streak(self):
        self._init_on(SAT)
        self._add_task("t1", SAT)
        self._prepare_streak(SAT, 4, SAT)
        board._last_checked_date = SAT

        state = self._complete(SUN, "t1")
        self.assertEqual(state["streak_days"], 5)

    # 9) 주간 달력: 금요일 칸에만 off_day=True, off_note="눈높이 수업"
    def test_weekly_days_mark_friday_off_day(self):
        with mock.patch.object(board, "now_kst", return_value=kst_dt(FRI)):
            week = board.current_week_kst()
        self.assertEqual(len(week), 7)
        friday = week[4]
        self.assertEqual(friday["date"], FRI)
        self.assertEqual(friday["label"], "금")
        self.assertTrue(friday["off_day"])
        self.assertEqual(friday["off_note"], "눈높이 수업")
        for i, d in enumerate(week):
            if i == 4:
                continue
            self.assertFalse(d["off_day"], d)
            self.assertEqual(d["off_note"], "")

    # 10) /api/state: 금요일에는 today_is_off_day=True와 금요일 off_day가 내려간다
    def test_state_exposes_today_is_off_day_on_friday(self):
        self._init_on(THU)
        board._last_checked_date = THU
        with mock.patch.object(board, "today_kst", return_value=FRI), mock.patch.object(
            board, "yesterday_kst", return_value=THU
        ), mock.patch.object(board, "now_kst", return_value=kst_dt(FRI)):
            state = self.client.get("/api/state").get_json()
        self.assertTrue(state["today_is_off_day"])
        self.assertEqual(state["off_day_note"], "눈높이 수업")
        friday = next(d for d in state["weekly_days"] if d["label"] == "금")
        self.assertTrue(friday["off_day"])
        self.assertTrue(friday["is_today"])

        with mock.patch.object(board, "today_kst", return_value=SAT), mock.patch.object(
            board, "yesterday_kst", return_value=FRI
        ), mock.patch.object(board, "now_kst", return_value=kst_dt(SAT)):
            sat_state = self.client.get("/api/state").get_json()
        self.assertFalse(sat_state["today_is_off_day"])

    # 11) 화면: 금요일 빈 화면 안내와 달력 표시가 index.html에 들어 있다
    def test_html_has_friday_off_day_ui(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("today_is_off_day", html)
        self.assertIn("눈높이", html)
        self.assertIn("공부 보드는 쉬어가는 날이야", html)
        self.assertIn("weekly-day-note", html)
        self.assertNotIn("linear-gradient", html[html.index(".weekly-day"):html.index(".weekly-day") + 1200])


if __name__ == "__main__":
    unittest.main(verbosity=2)
