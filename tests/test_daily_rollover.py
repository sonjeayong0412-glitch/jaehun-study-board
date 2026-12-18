"""날짜 전환(자정 넘김) 테스트.

- 전날 완료한 할 일(done=1)은 오늘 미리 등록된 할 일이 있든 없든 항상 tasks에서 삭제한다
  (기록은 task_history에 그대로 남는다). 새 날에 등록한 할 일이 없으면 빈칸이 된다.
- 전날 미완료(done=0) 할 일은 그대로 오늘로 이월된다.
- 오늘 날짜로 미리 등록해 둔 할 일(target_date = 오늘)은 그대로 남는다.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-rollover-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402

DAY1 = "2026-12-17"
DAY2 = "2026-12-18"


def insert_task(conn, task_id, title, done, target_date):
    conn.execute(
        "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order, target_date, completion_mode, vocab_list) "
        "VALUES (?, ?, ?, ?, ?, '', '어땠어?', 0, 1, ?, 'question', '')",
        (task_id, "검증과목", title, 20, 1 if done else 0, target_date),
    )


class DailyRolloverTest(unittest.TestCase):
    def setUp(self):
        self._orig_db_path = board.DB_PATH
        self._orig_db_initialized = board._db_initialized
        self._orig_last_checked_date = board._last_checked_date
        tmpdir = tempfile.mkdtemp(prefix="jaehun-rollover-")
        board.DB_PATH = os.path.join(tmpdir, "study.db")
        board._db_initialized = False
        board._last_checked_date = None
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        board.DB_PATH = self._orig_db_path
        board._db_initialized = self._orig_db_initialized
        board._last_checked_date = self._orig_last_checked_date

    def _init_on(self, day, yesterday):
        with mock.patch.object(board, "today_kst", return_value=day), mock.patch.object(
            board, "yesterday_kst", return_value=yesterday
        ):
            conn = board.get_db()
            try:
                board.init_db(conn)
            finally:
                conn.close()

    def _prepare_day1(self, tasks, with_history=True):
        """DAY1 기준으로 보드를 초기화한 뒤, 원하는 tasks 상태로 바꿔 둔다."""
        self._init_on(DAY1, "2026-12-16")
        conn = board.get_db()
        try:
            conn.execute("DELETE FROM tasks")
            for task_id, title, done, target_date in tasks:
                insert_task(conn, task_id, title, done, target_date)
            if with_history:
                conn.execute(
                    "INSERT INTO task_history (record_date, task_id, subject, title, minutes, memo, question, completed_at, photo_data) "
                    "VALUES (?, ?, ?, ?, 20, '다 했어요', '어땠어?', ?, '')",
                    (DAY1, "done1", "검증과목", "어제 끝낸 할 일", f"{DAY1} 20:00"),
                )
            conn.execute("UPDATE meta SET value = ? WHERE key = 'last_active_date'", (DAY1,))
            conn.commit()
        finally:
            conn.close()
        board._db_initialized = True
        board._last_checked_date = DAY1

    def _tasks_by_id(self):
        conn = board.get_db()
        try:
            return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()}
        finally:
            conn.close()

    # 1) 오늘 미리 등록한 할 일이 없을 때: 어제 완료한 할 일은 오늘로 리셋되지 않고 삭제된다
    def test_completed_task_is_deleted_when_nothing_prescheduled(self):
        self._prepare_day1(
            [
                ("done1", "어제 끝낸 할 일", True, DAY1),
                ("todo1", "어제 못 끝낸 할 일", False, DAY1),
            ]
        )
        self._init_on(DAY2, DAY1)

        tasks = self._tasks_by_id()
        self.assertNotIn("done1", tasks)  # 오늘 할 일로 되살아나지 않는다
        self.assertIn("todo1", tasks)  # 미완료는 그대로 이월
        self.assertEqual(tasks["todo1"]["target_date"], DAY2)
        self.assertEqual(tasks["todo1"]["done"], 0)

        # 기록(task_history)은 남아 있다
        conn = board.get_db()
        try:
            hist = conn.execute(
                "SELECT * FROM task_history WHERE record_date = ? AND task_id = ?", (DAY1, "done1")
            ).fetchone()
            self.assertIsNotNone(hist)
        finally:
            conn.close()

    # 2) 오늘 미리 등록한 할 일이 있어도: 어제 완료한 할 일은 삭제되고, 예약 할 일·미완료 이월은 유지
    def test_completed_task_is_deleted_with_prescheduled_task(self):
        self._prepare_day1(
            [
                ("done1", "어제 끝낸 할 일", True, DAY1),
                ("todo1", "어제 못 끝낸 할 일", False, DAY1),
                ("pre1", "오늘 미리 등록한 할 일", False, DAY2),
            ]
        )
        self._init_on(DAY2, DAY1)

        tasks = self._tasks_by_id()
        self.assertNotIn("done1", tasks)
        self.assertIn("todo1", tasks)
        self.assertEqual(tasks["todo1"]["target_date"], DAY2)
        self.assertIn("pre1", tasks)
        self.assertEqual(tasks["pre1"]["target_date"], DAY2)

    # 3) 새 날에 아무것도 등록하지 않았고 어제 미완료도 없으면 할 일은 빈칸이다
    def test_new_day_is_empty_when_only_completed_tasks_existed(self):
        self._prepare_day1([("done1", "어제 끝낸 할 일", True, DAY1)], with_history=False)
        self._init_on(DAY2, DAY1)
        self.assertEqual(self._tasks_by_id(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
