"""공부 통계 API · 세션 기록 · 통계 탭 테스트.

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

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-stats-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Pin": os.environ["ADMIN_PIN"]}
TODAY = datetime(2026, 12, 18, 19, 0, 0, tzinfo=board.KST)  # 금요일(눈높이 수업)


def kst_dt(date_key, hour=12, minute=0, second=0):
    y, m, d = (int(p) for p in date_key.split("-"))
    return datetime(y, m, d, hour, minute, second, tzinfo=board.KST)


class StatsApiTest(unittest.TestCase):
    def setUp(self):
        self._orig_db_path = board.DB_PATH
        self._orig_db_initialized = board._db_initialized
        self._orig_last_checked_date = board._last_checked_date
        tmpdir = tempfile.mkdtemp(prefix="jaehun-stats-")
        board.DB_PATH = os.path.join(tmpdir, "study.db")
        board._db_initialized = False
        board._last_checked_date = None
        self.addCleanup(self._restore_globals)
        self.current_now = TODAY
        self._now_patch = mock.patch.object(board, "now_kst", side_effect=lambda: self.current_now)
        self._now_patch.start()
        self.addCleanup(self._now_patch.stop)
        self.client = board.app.test_client()
        conn = board.get_db()
        try:
            board.init_db(conn)
        finally:
            conn.close()

    def _restore_globals(self):
        board.DB_PATH = self._orig_db_path
        board._db_initialized = self._orig_db_initialized
        board._last_checked_date = self._orig_last_checked_date

    # ── 도우미 ──
    def _exec(self, sql, params=()):
        conn = board.get_db()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _rows(self, sql, params=()):
        conn = board.get_db()
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def _meta(self, key):
        rows = self._rows("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else ""

    def seed_subject(self, date_key, subject, seconds):
        self._exec(
            "INSERT INTO subject_study_times (study_date, subject, seconds, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(study_date, subject) DO UPDATE SET seconds = excluded.seconds",
            (date_key, subject, int(seconds), f"{date_key} 12:00:00"),
        )

    def seed_award(self, date_key):
        self._exec(
            "INSERT INTO daily_awards (award_date) VALUES (?) ON CONFLICT(award_date) DO NOTHING",
            (date_key,),
        )

    def seed_focus(self, date_key, seconds):
        conn = board.get_db()
        try:
            board.set_meta(conn, f"focus_sec_{date_key}", str(int(seconds)))
            conn.commit()
        finally:
            conn.close()

    def seed_history(self, date_key, subject, minutes, task_id):
        self._exec(
            "INSERT INTO task_history (record_date, task_id, subject, title, minutes, memo, question, completed_at, photo_data) "
            "VALUES (?, ?, ?, ?, ?, '', '', '12:00', '')",
            (date_key, task_id, subject, f"{subject} 할 일", int(minutes)),
        )

    def seed_session(self, sid, date_key, subject, started_at, ended_at, seconds):
        self._exec(
            "INSERT INTO study_sessions (id, study_date, subject, started_at, ended_at, seconds, task_id) "
            "VALUES (?, ?, ?, ?, ?, ?, '')",
            (sid, date_key, subject, started_at, ended_at, int(seconds)),
        )

    def stats(self, period):
        res = self.client.get(f"/api/stats?period={period}")
        self.assertEqual(res.status_code, 200, res.data)
        return res.get_json()

    def sync(self, subject, running, session_started_at_ms=0, is_break=False):
        with mock.patch.object(board, "notify_study_start", lambda *a, **k: False):
            res = self.client.post(
                "/api/timer/sync",
                json={
                    "running": running,
                    "is_stopwatch": True,
                    "is_break": is_break,
                    "subject": subject,
                    "label": f"{subject} 과목 타이머",
                    "subject_sec": 0,
                    "run_sec": 0,
                    "session_started_at_ms": session_started_at_ms,
                },
            )
        self.assertEqual(res.status_code, 200, res.data)
        return res.get_json()

    def save_subject(self, subject, seconds):
        res = self.client.post("/api/timer/subject_save", json={"subject": subject, "seconds": seconds})
        self.assertEqual(res.status_code, 200, res.data)
        return res.get_json()

    # 1) 기간별 범위·길이·합계·평균·도장·쉬는 날
    def test_period_ranges_totals_and_calendar_flags(self):
        self.seed_subject("2026-11-10", "수학", 100)   # 28일 밖
        self.seed_subject("2026-12-05", "수학", 60)    # 이번 주 밖, 이번 달·28일 안
        self.seed_subject("2026-12-15", "영어", 120)
        self.seed_subject("2026-12-17", "수학", 180)
        self.seed_award("2026-12-15")
        self.seed_award("2026-12-17")

        week = self.stats("week")
        self.assertEqual(week["range"], {"start": "2026-12-14", "end": "2026-12-20"})
        self.assertEqual(week["period"], "week")
        self.assertEqual(len(week["calendar_days"]), 7)
        self.assertEqual(week["calendar_days"][0]["date"], "2026-12-14")
        self.assertEqual(week["total_sec"], 300)
        self.assertEqual(week["studied_days_count"], 2)
        self.assertEqual(week["daily_avg_sec"], 150)
        self.assertEqual(week["awarded_days_count"], 2)
        for key in (
            "total_sec", "daily_avg_sec", "studied_days_count", "calendar_days",
            "subject_breakdown", "daily_subject_bars", "cumulative_series", "session_patterns",
        ):
            self.assertIn(key, week, key)

        days = {d["date"]: d for d in week["calendar_days"]}
        self.assertTrue(days["2026-12-15"]["awarded"])
        self.assertFalse(days["2026-12-16"]["awarded"])
        self.assertTrue(days["2026-12-17"]["studied"])
        self.assertFalse(days["2026-12-18"]["studied"])
        # 금요일은 눈높이 수업 쉬는 날
        self.assertTrue(days["2026-12-18"]["off_day"])
        self.assertEqual(days["2026-12-18"]["off_note"], "눈높이 수업")
        self.assertTrue(days["2026-12-18"]["is_today"])
        self.assertTrue(days["2026-12-19"]["is_future"])
        self.assertFalse(days["2026-12-17"]["off_day"])

        month = self.stats("month")
        self.assertEqual(month["range"], {"start": "2026-12-01", "end": "2026-12-31"})
        self.assertEqual(len(month["calendar_days"]), 31)
        self.assertEqual(month["total_sec"], 360)
        self.assertEqual(month["studied_days_count"], 3)

        recent = self.stats("28d")
        self.assertEqual(recent["range"], {"start": "2026-11-21", "end": "2026-12-18"})
        self.assertEqual(len(recent["calendar_days"]), 28)
        self.assertEqual(recent["total_sec"], 360)   # 11/10 기록은 빠진다
        self.assertEqual(recent["studied_days_count"], 3)
        self.assertEqual(recent["calendar_days"][-1]["date"], "2026-12-18")

        res = self.client.get("/api/stats?period=year")
        self.assertEqual(res.status_code, 400)

    # 2) 과목 비율(내림차순) · 일별 스택 · 누적 추이
    def test_subject_breakdown_bars_and_cumulative(self):
        self.seed_subject("2026-12-16", "수학", 100)
        self.seed_subject("2026-12-16", "영어", 200)
        self.seed_subject("2026-12-17", "수학", 200)
        self.seed_subject("2026-12-17", "독서", 50)

        data = self.stats("week")
        self.assertEqual(data["total_sec"], 550)
        breakdown = data["subject_breakdown"]
        self.assertEqual([b["subject"] for b in breakdown], ["수학", "영어", "독서"])
        self.assertEqual([b["seconds"] for b in breakdown], [300, 200, 50])
        self.assertAlmostEqual(breakdown[0]["pct"], 54.5, places=1)
        self.assertAlmostEqual(sum(b["pct"] for b in breakdown), 100.0, delta=0.2)

        bars = {b["date"]: b for b in data["daily_subject_bars"]}
        self.assertEqual(len(data["daily_subject_bars"]), 7)
        self.assertEqual(bars["2026-12-16"]["total_sec"], 300)
        self.assertEqual(bars["2026-12-16"]["subjects"], {"수학": 100, "영어": 200})
        self.assertEqual(bars["2026-12-17"]["subjects"], {"수학": 200, "독서": 50})
        self.assertEqual(bars["2026-12-18"]["total_sec"], 0)

        series = data["cumulative_series"]
        self.assertEqual(len(series), 7)
        self.assertEqual(series[-1]["cumulative_sec"], 550)
        cumulatives = [p["cumulative_sec"] for p in series]
        self.assertEqual(cumulatives, sorted(cumulatives))   # 누적은 줄지 않는다
        self.assertEqual(series[-1]["cumulative_subjects"]["수학"], 300)
        self.assertEqual(series[-1]["cumulative_subjects"]["영어"], 200)
        self.assertEqual(series[-1]["cumulative_subjects"]["독서"], 50)

    # 3) 옛 focus_sec_* 기록(12/15)을 남은 할 일 과목 비율로 나눠 반영한다
    def test_legacy_focus_seconds_are_reflected(self):
        self.seed_focus("2026-12-15", 5494)
        self.seed_history("2026-12-15", "수학", 40, "h1")
        self.seed_history("2026-12-15", "영어", 20, "h2")
        self.seed_history("2026-12-15", "눈높이", 30, "h3")
        # 과목 기록이 전혀 없는 옛 날 (할 일 기록 없음) → 기타
        self.seed_focus("2026-12-16", 100)
        # 과목 기록 + focus 가 함께 있는 날 → 각각 그대로 더한다
        self.seed_subject("2026-12-17", "수학", 60)
        self.seed_focus("2026-12-17", 40)

        data = self.stats("week")
        days = {d["date"]: d for d in data["calendar_days"]}
        self.assertEqual(days["2026-12-15"]["total_sec"], 5494)
        self.assertTrue(days["2026-12-15"]["estimated"])
        self.assertEqual(sum(days["2026-12-15"]["subjects"].values()), 5494)
        self.assertEqual(days["2026-12-15"]["subjects"]["수학"], 2442)
        self.assertEqual(days["2026-12-15"]["subjects"]["영어"], 1221)
        self.assertEqual(days["2026-12-15"]["subjects"]["눈높이"], 1831)

        self.assertEqual(days["2026-12-16"]["subjects"], {"기타": 100})
        self.assertTrue(days["2026-12-16"]["estimated"])
        self.assertEqual(days["2026-12-17"]["total_sec"], 100)
        self.assertEqual(days["2026-12-17"]["subjects"], {"수학": 60, "기타": 40})

        self.assertEqual(data["total_sec"], 5494 + 100 + 100)
        self.assertEqual(sum(b["seconds"] for b in data["subject_breakdown"]), data["total_sec"])
        self.assertEqual(data["subject_breakdown"][0]["subject"], "수학")  # 2442+60

    # 4) 타이머 시작 → 유지(저장) → 정지: study_sessions에 시작·종료·시간이 남는다
    def test_study_session_recorded_on_start_heartbeat_and_stop(self):
        self.current_now = kst_dt("2026-12-18", 18, 0)
        start_ms = int(self.current_now.timestamp() * 1000)
        self.sync("수학", True, session_started_at_ms=start_ms)

        rows = self._rows("SELECT * FROM study_sessions ORDER BY started_at ASC")
        self.assertEqual(len(rows), 1)
        session_id = rows[0]["id"]
        self.assertEqual(rows[0]["subject"], "수학")
        self.assertEqual(rows[0]["study_date"], "2026-12-18")
        self.assertTrue(rows[0]["started_at"].startswith("2026-12-18T18:00:00"))
        self.assertEqual(self._meta("active_study_session"), session_id)

        # 20분 뒤 과목 시간 저장(20초마다 오는 저장) → 세션 종료 시각도 늘어난다
        self.current_now = kst_dt("2026-12-18", 18, 20)
        self.save_subject("수학", 1200)
        row = self._rows("SELECT * FROM study_sessions WHERE id = ?", (session_id,))[0]
        self.assertEqual(row["seconds"], 1200)
        self.assertTrue(row["ended_at"].startswith("2026-12-18T18:20:00"))

        # 30분 뒤 동기화(같은 세션 유지)
        self.current_now = kst_dt("2026-12-18", 18, 30)
        self.sync("수학", True, session_started_at_ms=start_ms)
        row = self._rows("SELECT * FROM study_sessions WHERE id = ?", (session_id,))[0]
        self.assertEqual(row["seconds"], 1800)
        self.assertTrue(row["ended_at"].startswith("2026-12-18T18:30:00"))

        # 18:45 정지 → 세션이 닫히고 시간이 확정된다
        self.current_now = kst_dt("2026-12-18", 18, 45)
        self.sync("수학", False)
        rows = self._rows("SELECT * FROM study_sessions ORDER BY started_at ASC")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seconds"], 2700)
        self.assertTrue(rows[0]["ended_at"].startswith("2026-12-18T18:45:00"))
        self.assertEqual(self._meta("active_study_session"), "")

        # 이미 멈춘 상태에서 다시 정지 동기화가 와도 세션이 새로 생기지 않는다
        self.sync("수학", False)
        self.assertEqual(len(self._rows("SELECT * FROM study_sessions")), 1)

        # 다른 과목으로 바꾸면 이전 세션은 그 시점에 끝나고 새 세션이 시작된다
        self.current_now = kst_dt("2026-12-18", 19, 0)
        self.sync("수학", True, session_started_at_ms=int(self.current_now.timestamp() * 1000))
        self.current_now = kst_dt("2026-12-18", 19, 10)
        self.sync("영어", True, session_started_at_ms=int(self.current_now.timestamp() * 1000))
        rows = self._rows("SELECT * FROM study_sessions ORDER BY started_at ASC")
        self.assertEqual([r["subject"] for r in rows], ["수학", "수학", "영어"])
        self.assertEqual(rows[1]["seconds"], 600)
        self.assertTrue(rows[1]["ended_at"].startswith("2026-12-18T19:10:00"))
        self.assertEqual(rows[2]["seconds"], 0)
        self.assertEqual(self._meta("active_study_session"), rows[2]["id"])
        self.current_now = kst_dt("2026-12-18", 19, 15)
        self.save_subject("영어", 300)

        # 통계의 세션 패턴에도 오늘 세션이 보인다
        data = self.stats("week")
        self.assertTrue(data["has_sessions"])
        self.assertEqual(data["session_count"], 3)
        day = [p for p in data["session_patterns"] if p["date"] == "2026-12-18"][0]
        self.assertEqual(day["first_start"], "18:00")
        self.assertEqual(day["last_end"], "19:15")
        self.assertEqual(day["sessions"][0]["start"], "18:00")
        self.assertEqual(day["sessions"][0]["end"], "18:45")
        self.assertEqual(day["sessions"][0]["start_min"], 18 * 60)
        self.assertEqual(day["sessions"][0]["end_min"], 18 * 60 + 45)
        self.assertEqual(day["sessions"][2]["subject"], "영어")
        self.assertEqual(day["sessions"][2]["seconds"], 300)

    # 5) 초기화는 오늘 그 과목의 시간과 세션을 함께 지운다
    def test_subject_reset_clears_today_sessions_and_time(self):
        self.current_now = kst_dt("2026-12-18", 10, 0)
        self.sync("수학", True, session_started_at_ms=int(self.current_now.timestamp() * 1000))
        self.current_now = kst_dt("2026-12-18", 10, 10)
        self.save_subject("수학", 600)
        self.sync("수학", False)
        self.current_now = kst_dt("2026-12-18", 10, 20)
        self.sync("영어", True, session_started_at_ms=int(self.current_now.timestamp() * 1000))
        self.current_now = kst_dt("2026-12-18", 10, 25)
        self.save_subject("영어", 300)
        self.sync("영어", False)

        res = self.client.post("/api/timer/subject_reset", json={"subject": "수학"})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self._rows("SELECT * FROM subject_study_times WHERE study_date = '2026-12-18' AND subject = '수학'"), [])
        self.assertEqual(self._rows("SELECT * FROM study_sessions WHERE study_date = '2026-12-18' AND subject = '수학'"), [])
        self.assertEqual(len(self._rows("SELECT * FROM study_sessions WHERE subject = '영어'")), 1)

        # 초기화한 과목이 달리고 있었으면 진행 중 세션 표시도 지운다
        self.current_now = kst_dt("2026-12-18", 11, 0)
        self.sync("수학", True, session_started_at_ms=int(self.current_now.timestamp() * 1000))
        self.client.post("/api/timer/subject_reset", json={"subject": "수학"})
        self.assertEqual(self._meta("active_study_session"), "")

    # 6) 할 일 완료: 같은 과목 타이머 세션은 완료 시점에서 끊어 기록하고, 다른 과목은 그대로 둔다
    def test_task_complete_finalizes_matching_session(self):
        res = self.client.post(
            "/api/tasks",
            json={"subject": "수학", "title": "문제집 풀기", "question": "어땠어?"},
            headers=ADMIN_HEADERS,
        )
        self.assertEqual(res.status_code, 200, res.data)
        math_task = res.get_json()["tasks"][-1]["id"]
        res = self.client.post(
            "/api/tasks",
            json={"subject": "영어", "title": "단어 외우기", "question": "어땠어?"},
            headers=ADMIN_HEADERS,
        )
        eng_task = res.get_json()["tasks"][-1]["id"]

        self.current_now = kst_dt("2026-12-18", 17, 0)
        self.sync("수학", True, session_started_at_ms=int(self.current_now.timestamp() * 1000))
        self.current_now = kst_dt("2026-12-18", 17, 30)
        res = self.client.post(f"/api/tasks/{eng_task}/complete", json={"memo": "다 함"})
        self.assertEqual(res.status_code, 200, res.data)
        # 다른 과목 완료로는 수학 세션이 닫히지 않는다
        self.assertNotEqual(self._meta("active_study_session"), "")

        res = self.client.post(f"/api/tasks/{math_task}/complete", json={"memo": "다 함"})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self._meta("active_study_session"), "")
        rows = self._rows("SELECT * FROM study_sessions WHERE subject = '수학'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seconds"], 1800)
        self.assertTrue(rows[0]["ended_at"].startswith("2026-12-18T17:30:00"))

        self.sync("수학", False)
        self.assertEqual(len(self._rows("SELECT * FROM study_sessions WHERE subject = '수학'")), 1)

    # 7) 세션이 없으면 has_sessions=false, 있으면 날짜별 시작·종료 패턴을 내려준다
    def test_session_patterns_empty_and_filled(self):
        data = self.stats("week")
        self.assertFalse(data["has_sessions"])
        self.assertEqual(data["session_count"], 0)
        self.assertEqual(data["session_patterns"], [])

        self.seed_session(
            "ss1", "2026-12-17", "수학",
            "2026-12-17T19:00:00+09:00", "2026-12-17T19:30:00+09:00", 1800,
        )
        self.seed_session(
            "ss2", "2026-12-17", "영어",
            "2026-12-17T20:00:00+09:00", "2026-12-17T20:15:00+09:00", 900,
        )
        # 기간 밖 세션은 이번 주 통계에 들어오지 않는다
        self.seed_session(
            "ss3", "2026-12-10", "독서",
            "2026-12-10T20:00:00+09:00", "2026-12-10T20:30:00+09:00", 1800,
        )

        data = self.stats("week")
        self.assertTrue(data["has_sessions"])
        self.assertEqual(data["session_count"], 2)
        self.assertEqual(len(data["session_patterns"]), 1)
        day = data["session_patterns"][0]
        self.assertEqual(day["date"], "2026-12-17")
        self.assertEqual(day["weekday"], "목")
        self.assertEqual(day["first_start"], "19:00")
        self.assertEqual(day["last_end"], "20:15")
        self.assertEqual(day["total_sec"], 2700)
        self.assertEqual([s["subject"] for s in day["sessions"]], ["수학", "영어"])
        self.assertEqual(day["sessions"][0]["start_min"], 19 * 60)
        self.assertEqual(day["sessions"][0]["end_min"], 19 * 60 + 30)
        self.assertEqual(day["sessions"][1]["start_min"], 20 * 60)
        self.assertEqual(day["sessions"][1]["end_min"], 20 * 60 + 15)

        # 이번 달·28일에는 12/10 세션도 들어온다
        month = self.stats("month")
        self.assertEqual(month["session_count"], 3)

    # 8) 통계 조회가 오늘의 과목별 시간(subject_times)을 바꾸지 않는다
    def test_stats_does_not_touch_existing_subject_times(self):
        self.seed_subject("2026-12-18", "수학", 120)
        before = self._rows("SELECT * FROM subject_study_times ORDER BY study_date, subject")
        self.stats("week")
        self.stats("month")
        self.stats("28d")
        after = self._rows("SELECT * FROM subject_study_times ORDER BY study_date, subject")
        self.assertEqual(before, after)
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["subject_times"]["수학"], 120)

    # 9) 백업·복원에 study_sessions가 들어가고 옛 백업(키 없음)도 복원된다
    def test_backup_roundtrip_includes_study_sessions(self):
        self.seed_session(
            "bk1", "2026-12-17", "수학",
            "2026-12-17T19:00:00+09:00", "2026-12-17T19:20:00+09:00", 1200,
        )
        backup = self.client.get("/api/admin/backup", headers=ADMIN_HEADERS).get_json()["backup"]
        self.assertIn("study_sessions", backup)
        self.assertEqual(len(backup["study_sessions"]), 1)
        self.assertEqual(backup["study_sessions"][0]["id"], "bk1")

        self._exec("DELETE FROM study_sessions")
        res = self.client.post("/api/admin/restore", json={"backup": backup}, headers=ADMIN_HEADERS)
        self.assertEqual(res.status_code, 200, res.data)
        rows = self._rows("SELECT * FROM study_sessions")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seconds"], 1200)

        old_backup = dict(backup)
        old_backup.pop("study_sessions")
        res = self.client.post("/api/admin/restore", json={"backup": old_backup}, headers=ADMIN_HEADERS)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self._rows("SELECT * FROM study_sessions"), [])

    # 10) 화면(아이·관리자 둘 다)에 통계 탭·기간 전환·카드·기록 안내가 있다
    def test_html_has_stats_tab_for_kid_and_admin(self):
        for url in ("/", "/?admin=true"):
            html = self.client.get(url).get_data(as_text=True)
            self.assertIn('id="secStats"', html, url)
            self.assertIn('data-target="secStats"', html, url)
            self.assertIn(">통계<", html, url)
            # 기존 4개 + 통계 = 기본 독 버튼 5개 (관리 버튼은 따로 숨겨져 있다)
            self.assertEqual(html.count('type="button" data-target="sec'), 5, url)
            self.assertIn('data-period="week"', html, url)
            self.assertIn('data-period="month"', html, url)
            self.assertIn('data-period="28d"', html, url)
            self.assertIn(">주간<", html, url)
            self.assertIn(">월간<", html, url)
            self.assertIn(">지난 28일<", html, url)
            self.assertIn("오늘부터 타이머를 켜면 시작·종료 시각이 기록돼요", html, url)
            self.assertIn("api/stats?period=", html, url)
            self.assertIn("renderStatsCalendar", html, url)
            self.assertIn("buildStatsDonut", html, url)
            self.assertIn("buildStatsBarsSvg", html, url)
            self.assertIn("buildStatsCumulativeSvg", html, url)
            self.assertIn("renderStatsSessions", html, url)
            self.assertIn("session_started_at_ms", html, url)


if __name__ == "__main__":
    unittest.main(verbosity=2)
