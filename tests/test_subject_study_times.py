"""과목별 공부 시간 저장 · 오늘 공부 총시간 테스트.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-subject-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Pin": os.environ["ADMIN_PIN"]}
SUBJ_A = "검증수학"
SUBJ_B = "검증영어"


class SubjectStudyTimeTest(unittest.TestCase):
    def setUp(self):
        self.client = board.app.test_client()
        # 앞선 테스트가 남긴 값과 섞이지 않게 검증용 과목만 비운다
        for subj in (SUBJ_A, SUBJ_B):
            self.client.post("/api/timer/subject_reset", json={"subject": subj})

    def save(self, subject, seconds, date=None):
        body = {"subject": subject, "seconds": seconds}
        if date:
            body["date"] = date
        res = self.client.post("/api/timer/subject_save", json=body)
        self.assertEqual(res.status_code, 200, res.data)
        return res.get_json()

    # 1) 과목 A 10초 → 과목 B 5초 → 다시 A: 각자 누적이 남고 총시간은 합계
    def test_switch_subjects_keeps_each_total_and_study_total(self):
        data = self.save(SUBJ_A, 10)
        self.assertEqual(data["subject_times"][SUBJ_A], 10)
        self.assertEqual(data["subject_total_sec"], 10)

        data = self.save(SUBJ_B, 5)
        self.assertEqual(data["subject_times"][SUBJ_A], 10)
        self.assertEqual(data["subject_times"][SUBJ_B], 5)
        self.assertEqual(data["subject_total_sec"], 15)
        self.assertEqual(data["study_total_sec"], data["focus_today_sec"] + 15)

        # A로 돌아와 7초 더 재면 10초에서 이어서 17초
        data = self.save(SUBJ_A, 7)
        self.assertEqual(data["subject_times"][SUBJ_A], 17)
        self.assertEqual(data["subject_times"][SUBJ_B], 5)
        self.assertEqual(data["subject_total_sec"], 22)
        self.assertEqual(data["study_total_sec"], data["focus_today_sec"] + 22)

    # 2) /api/state 에 새 필드가 내려온다
    def test_state_exposes_subject_fields(self):
        self.save(SUBJ_A, 12)
        res = self.client.get("/api/state")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        for field in ("subject_times", "subject_total_sec", "study_total_sec", "study_date", "focus_today_sec"):
            self.assertIn(field, data)
        self.assertEqual(data["study_date"], board.today_kst())
        self.assertEqual(data["study_total_sec"], data["subject_total_sec"] + data["focus_today_sec"])
        self.assertEqual(data["subject_times"][SUBJ_A], 12)
        self.assertIsInstance(data["subject_times"], dict)

    # 3) 잘못된 값은 거절하고, 0초는 아무것도 더하지 않는다
    def test_rejects_bad_values(self):
        self.assertEqual(
            self.client.post("/api/timer/subject_save", json={"subject": "", "seconds": 5}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/api/timer/subject_save", json={"subject": SUBJ_A, "seconds": -1}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/api/timer/subject_save", json={"subject": SUBJ_A, "seconds": 999999}).status_code, 400
        )
        data = self.save(SUBJ_A, 0)
        self.assertNotIn(SUBJ_A, data["subject_times"])

    # 4) 자정을 넘겨 도착한 '어제' 기록만 어제로 남고, 그 밖의 날짜는 오늘로 본다
    def test_date_is_today_except_yesterday(self):
        data = self.save(SUBJ_A, 3, date="2020-01-01")
        self.assertEqual(data["subject_times"][SUBJ_A], 3)

        self.save(SUBJ_A, 4, date=board.yesterday_kst())
        data = self.client.get("/api/state").get_json()
        self.assertEqual(data["subject_times"][SUBJ_A], 3)

        conn = board.get_db()
        try:
            row = conn.execute(
                "SELECT seconds FROM subject_study_times WHERE study_date = ? AND subject = ?",
                (board.yesterday_kst(), SUBJ_A),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(int(row["seconds"]), 4)
        finally:
            conn.close()

    # 5) 초기화(두 번 누르기)는 그 과목만 지운다
    def test_reset_clears_only_that_subject(self):
        self.save(SUBJ_A, 30)
        self.save(SUBJ_B, 20)
        data = self.client.post("/api/timer/subject_reset", json={"subject": SUBJ_A}).get_json()
        self.assertNotIn(SUBJ_A, data["subject_times"])
        self.assertEqual(data["subject_times"][SUBJ_B], 20)

    # 6) 뽀모도로 기록과 과목별 합계가 겹치지 않고 그대로 더해진다
    def test_study_total_adds_pomodoro_once(self):
        before = self.client.get("/api/state").get_json()
        self.save(SUBJ_A, 60)
        res = self.client.post("/api/focus", json={"seconds": 120})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["focus_today_sec"], before["focus_today_sec"] + 120)
        self.assertEqual(data["subject_total_sec"], before["subject_total_sec"] + 60)
        self.assertEqual(data["study_total_sec"], data["focus_today_sec"] + data["subject_total_sec"])

    # 7) 관리자 실시간 타이머 배너용 과목 정보가 저장된다
    def test_timer_sync_keeps_subject_fields(self):
        self.save(SUBJ_A, 25)
        # 이 테스트는 동기화 저장만 확인한다(디스코드 알림은 다른 테스트에서 따로 확인)
        with mock.patch.object(board, "notify_study_start", lambda *a, **k: False):
            res = self.client.post(
                "/api/timer/sync",
                json={
                    "running": True,
                    "is_stopwatch": True,
                    "label": f"{SUBJ_A} 과목 타이머",
                    "subject": SUBJ_A,
                    "subject_sec": 25,
                    "run_sec": 12,
                },
            )
        self.assertEqual(res.status_code, 200)
        lt = self.client.get("/api/state").get_json()["live_timer"]
        self.assertTrue(lt["running"])
        self.assertTrue(lt["is_stopwatch"])
        self.assertEqual(lt["subject"], SUBJ_A)
        self.assertEqual(lt["subject_sec"], 25)
        self.assertEqual(lt["run_sec"], 12)

    # 8) 백업에 새 테이블이 들어가고, 복원하면 그대로 되살아난다
    def test_backup_and_restore_roundtrip(self):
        self.save(SUBJ_A, 42)
        backup = self.client.get("/api/admin/backup", headers=ADMIN_HEADERS).get_json()["backup"]
        self.assertEqual(backup["version"], 3)
        rows = [r for r in backup["subject_study_times"] if r["subject"] == SUBJ_A]
        self.assertTrue(rows)
        self.assertEqual(int(rows[0]["seconds"]), 42)

        self.client.post("/api/timer/subject_reset", json={"subject": SUBJ_A})
        res = self.client.post("/api/admin/restore", json={"backup": backup}, headers=ADMIN_HEADERS)
        self.assertEqual(res.status_code, 200, res.data)
        data = res.get_json()
        self.assertEqual(data["subject_times"][SUBJ_A], 42)
        self.assertEqual(data["study_total_sec"], data["subject_total_sec"] + data["focus_today_sec"])

    # 9) 백업이 없던 옛 파일(version 2)도 복원된다
    def test_restore_old_backup_without_subject_table(self):
        backup = self.client.get("/api/admin/backup", headers=ADMIN_HEADERS).get_json()["backup"]
        backup.pop("subject_study_times", None)
        backup["version"] = 2
        res = self.client.post("/api/admin/restore", json={"backup": backup}, headers=ADMIN_HEADERS)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn("subject_times", res.get_json())

    # 10) 화면에 총시간·과목별 시간 자리가 실제로 있다
    def test_page_contains_study_total_markup(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        for marker in ("studyTotalText", "studyTotalBreakdown", "subjectRow", "api/timer/subject_save"):
            self.assertIn(marker, html)

    # 11) 할 일 완료만으로는 focus가 늘지 않는다(과목 타이머 시간만 집계).
    #     add_focus_sec를 명시로 보낸 예전 호출만 그 값만큼 더한다.
    def test_complete_task_adds_no_focus_by_default(self):
        res = self.client.post(
            "/api/tasks",
            json={"subject": SUBJ_A, "title": "완료 집중 검증", "question": "어땠어?"},
            headers=ADMIN_HEADERS,
        )
        self.assertEqual(res.status_code, 200, res.data)
        task_id = res.get_json()["tasks"][-1]["id"]
        before = self.client.get("/api/state").get_json()

        res = self.client.post(f"/api/tasks/{task_id}/complete", json={"memo": "다 했어요"})
        self.assertEqual(res.status_code, 200, res.data)
        after = res.get_json()
        done_task = next(t for t in after["tasks"] if t["id"] == task_id)
        self.assertTrue(done_task["done"])
        self.assertEqual(after["focus_today_sec"], before["focus_today_sec"])
        self.assertEqual(after["study_total_sec"], before["study_total_sec"])

        # 명시적으로 add_focus_sec를 보내면 그 값만큼만 늘어난다
        res = self.client.post(
            "/api/tasks",
            json={"subject": SUBJ_A, "title": "명시 집중 검증", "question": "어땠어?"},
            headers=ADMIN_HEADERS,
        )
        task2 = res.get_json()["tasks"][-1]["id"]
        res = self.client.post(
            f"/api/tasks/{task2}/complete", json={"memo": "다 했어요", "add_focus_sec": 45}
        )
        self.assertEqual(res.status_code, 200, res.data)
        data = res.get_json()
        self.assertEqual(data["focus_today_sec"], before["focus_today_sec"] + 45)
        self.assertEqual(data["study_total_sec"], data["subject_total_sec"] + data["focus_today_sec"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
