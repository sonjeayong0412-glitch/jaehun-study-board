"""속도 개선(가벼운 상태·캐시·gzip)과 공부 시작 디스코드 알림 테스트.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import gzip
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-speed-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Pin": os.environ["ADMIN_PIN"]}
TINY_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class SpeedTest(unittest.TestCase):
    def setUp(self):
        self.client = board.app.test_client()

    def add_task(self, subject, title, minutes=20):
        res = self.client.post(
            "/api/tasks",
            json={"title": title, "subject": subject, "minutes": minutes, "question": "어땠어?"},
            headers=ADMIN_HEADERS,
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res.get_json()["tasks"][-1]["id"]

    # 1) ?light=1 은 사진 원문을 빼고 has_photo 같은 표시만 내려준다
    def test_light_state_strips_photos_and_marks_flags(self):
        task_id = self.add_task("속도수학", "사진 있는 과제")
        res = self.client.post(
            f"/api/tasks/{task_id}/complete",
            json={"memo": "다 풀었어요", "photo_data": TINY_PNG},
        )
        self.assertEqual(res.status_code, 200, res.data)

        full = self.client.get("/api/state").get_json()
        full_task = next(t for t in full["tasks"] if t["id"] == task_id)
        self.assertTrue(full_task["photo_data"].startswith("data:image/png"))

        light = self.client.get("/api/state?light=1").get_json()
        light_task = next(t for t in light["tasks"] if t["id"] == task_id)
        self.assertEqual(light_task["photo_data"], "")
        self.assertTrue(light_task["has_photo"])
        # 나머지 내용은 그대로다
        self.assertEqual(light_task["title"], full_task["title"])
        self.assertEqual(light_task["done"], True)
        self.assertEqual(light_task["memo"], "다 풀었어요")

        # 질문 사진 · 답변 사진도 light에서는 원문을 뺀다
        qres = self.client.post(
            f"/api/tasks/{task_id}/help", json={"message": "이거 모르겠어요", "photo_data": TINY_PNG}
        )
        qid = qres.get_json()["question"]["id"]
        self.client.post(
            f"/api/admin/questions/{qid}/answer",
            json={"answer_text": "이렇게 풀어", "answer_photo": TINY_PNG},
            headers=ADMIN_HEADERS,
        )
        light2 = self.client.get("/api/state?light=1").get_json()
        lq = next(q for q in light2["help_questions"] if q["id"] == qid)
        self.assertEqual(lq["question_photo"], "")
        self.assertEqual(lq["answer_photo"], "")
        self.assertTrue(lq["has_question_photo"])
        self.assertTrue(lq["has_answer_photo"])
        full2 = self.client.get("/api/state").get_json()
        fq = next(q for q in full2["help_questions"] if q["id"] == qid)
        self.assertTrue(fq["answer_photo"].startswith("data:image/png"))
        self.assertNotIn("has_photo", full_task)

    # 2) 정적 자산 캐시 · HTML ETag 304 · API no-store
    def test_cache_headers_and_etag(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        etag = r.headers.get("ETag")
        self.assertTrue(etag)
        self.assertIn("no-cache", r.headers.get("Cache-Control", ""))

        r304 = self.client.get("/", headers={"If-None-Match": etag})
        self.assertEqual(r304.status_code, 304)

        admin = self.client.get("/?admin=true")
        self.assertIn("재훈이 공부 관리", admin.get_data(as_text=True))
        self.assertTrue(admin.headers.get("ETag"))

        st = self.client.get("/api/state")
        self.assertEqual(st.headers.get("Cache-Control"), "no-store")

        ping = self.client.get("/ping")
        self.assertEqual(ping.get_data(as_text=True), "pong")
        self.assertEqual(ping.headers.get("Cache-Control"), "no-store")

        icon = self.client.get("/icon-192.png")
        self.assertIn("max-age=604800", icon.headers.get("Cache-Control", ""))

    # 3) gzip으로 HTML·JSON을 줄여 보낸다
    def test_gzip_for_html_and_json(self):
        self.add_task("속도영어", "상태를 크게 만드는 과제 하나")
        self.add_task("속도영어", "상태를 크게 만드는 과제 둘")
        raw = self.client.get("/api/state")
        self.assertGreater(len(raw.data), 600)

        gz_json = self.client.get("/api/state", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(gz_json.headers.get("Content-Encoding"), "gzip")
        self.assertLess(len(gz_json.data), len(raw.data))
        self.assertEqual(json.loads(gzip.decompress(gz_json.data)), raw.get_json())

        gz_html = self.client.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(gz_html.headers.get("Content-Encoding"), "gzip")
        self.assertIn("재훈이 공부 보드", gzip.decompress(gz_html.data).decode("utf-8"))
        self.assertIn("Accept-Encoding", gz_html.headers.get("Vary", ""))

        # gzip을 받지 않는 쪽에는 원문 그대로
        plain = self.client.get("/")
        self.assertNotIn("Content-Encoding", plain.headers)


class StudyStartNotifyTest(unittest.TestCase):
    def setUp(self):
        self.client = board.app.test_client()

    def sync(self, subject, running=True, is_stopwatch=True, is_break=False):
        res = self.client.post(
            "/api/timer/sync",
            json={
                "running": running,
                "is_stopwatch": is_stopwatch,
                "subject": subject,
                "label": f"{subject} 과목 타이머",
                "subject_sec": 10,
                "run_sec": 3,
                "is_break": is_break,
            },
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res.get_json()

    # 4) 시작 전환 때만, 같은 과목은 쿨다운, 다른 과목은 새로 알린다
    def test_start_transition_notifies_once_with_cooldown(self):
        calls = []

        def fake_send(content, photo_data_url="", components=None):
            calls.append(content)
            return True, "ok"

        subj_a = "알림수학"
        subj_b = "알림영어"
        with mock.patch.object(board, "send_discord_bot_message", fake_send), \
             mock.patch.object(board, "discord_bot_configured", lambda: True), \
             mock.patch.object(board, "STUDY_START_GLOBAL_GAP_SEC", 0):
            # 멈춰 있을 때는 알리지 않는다
            self.assertFalse(self.sync(subj_a, running=False)["notified"])
            self.assertEqual(calls, [])

            # 처음 시작 → 알림
            self.assertTrue(self.sync(subj_a, running=True)["notified"])
            self.assertEqual(calls, [f"📚 재훈이가 [{subj_a}] 공부를 시작했어요!"])

            # 달리는 중 20초마다 오는 동기화 → 알림 없음
            self.assertFalse(self.sync(subj_a, running=True)["notified"])
            self.assertEqual(len(calls), 1)

            # 멈췄다가 같은 과목 재시작(5분 안) → 쿨다운에 막힌다
            self.assertFalse(self.sync(subj_a, running=False)["notified"])
            self.assertFalse(self.sync(subj_a, running=True)["notified"])
            self.assertEqual(len(calls), 1)

            # 다른 과목으로 바뀌면 새로 시작한 것 → 알림
            self.assertTrue(self.sync(subj_b, running=True)["notified"])
            self.assertEqual(calls[-1], f"📚 재훈이가 [{subj_b}] 공부를 시작했어요!")
            self.assertEqual(len(calls), 2)

            # 쉬는 시간 · 과목 없는 뽀모도로는 알리지 않는다
            self.assertFalse(self.sync("", running=True, is_stopwatch=False)["notified"])
            self.assertFalse(self.sync("알림국어", running=True, is_break=True)["notified"])

        # live_timer에 방금 상태가 저장돼 있다
        lt = self.client.get("/api/state").get_json()["live_timer"]
        self.assertEqual(lt["running"], True)
        self.assertTrue(lt["updated_at"])

    # 5) 봇이 없으면 저장된 웹훅으로 보낸다
    def test_falls_back_to_webhook_when_bot_missing(self):
        self.client.post(
            "/api/admin/settings",
            json={"discord_webhook": "https://discord.com/api/webhooks/test/x", "brother_phone": ""},
            headers=ADMIN_HEADERS,
        )
        calls = []

        def fake_webhook(url, content, photo_data_url=""):
            calls.append((url, content))
            return True, "ok"

        with mock.patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "", "DISCORD_CHANNEL_ID": ""}), \
             mock.patch.object(board, "send_discord_text", fake_webhook), \
             mock.patch.object(board, "STUDY_START_GLOBAL_GAP_SEC", 0):
            self.assertTrue(self.sync("알림웹훅과목", running=True)["notified"])
        self.assertEqual(calls, [("https://discord.com/api/webhooks/test/x", "📚 재훈이가 [알림웹훅과목] 공부를 시작했어요!")])
        # 다음 테스트에 영향 없게 웹훅은 지운다
        self.client.post(
            "/api/admin/settings", json={"discord_webhook": "", "brother_phone": ""}, headers=ADMIN_HEADERS
        )

    # 6) 디스코드 전송이 터져도 타이머 동기화는 200으로 성공한다
    def test_notify_failure_does_not_break_sync(self):
        with mock.patch.object(board, "discord_bot_configured", lambda: True), \
             mock.patch.object(board, "send_discord_bot_message", side_effect=RuntimeError("boom")), \
             mock.patch.object(board, "STUDY_START_GLOBAL_GAP_SEC", 0):
            res = self.sync("알림오류과목", running=True)
        self.assertEqual(res, {"ok": True, "notified": False})

    # 7) 관리자 화면에서 누른 시작은 notify:false → live_timer는 저장하되 시작 알림은 보내지 않는다
    def test_notify_false_saves_live_timer_without_notifying(self):
        calls = []

        def fake_send(content, photo_data_url="", components=None):
            calls.append(content)
            return True, "ok"

        subj = "관리자시작과목"
        with mock.patch.object(board, "send_discord_bot_message", fake_send), \
             mock.patch.object(board, "discord_bot_configured", lambda: True), \
             mock.patch.object(board, "STUDY_START_GLOBAL_GAP_SEC", 0):
            self.client.post("/api/timer/sync", json={"running": False, "subject": subj, "is_stopwatch": True})
            res = self.client.post(
                "/api/timer/sync",
                json={
                    "running": True,
                    "is_stopwatch": True,
                    "subject": subj,
                    "label": f"{subj} 과목 타이머",
                    "subject_sec": 10,
                    "run_sec": 0,
                    "is_break": False,
                    "notify": False,
                },
            )
            self.assertEqual(res.status_code, 200, res.data)
            self.assertFalse(res.get_json()["notified"])
            self.assertEqual(calls, [])
            # 이어서 notify 없이(기본값) 다른 과목을 시작하면 원래대로 알린다
            self.assertTrue(self.sync("알림기본과목", running=True)["notified"])
            self.assertEqual(len(calls), 1)

        lt = self.client.get("/api/state").get_json()["live_timer"]
        self.assertEqual(lt["subject"], "알림기본과목")
        self.assertTrue(lt["running"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
