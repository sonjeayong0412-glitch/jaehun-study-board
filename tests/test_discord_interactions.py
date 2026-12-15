"""디스코드 봇 인터랙션(답장 버튼 → 모달 → DB 저장) 테스트.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

from nacl.signing import SigningKey

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

SIGNING_KEY = SigningKey.generate()
PUBLIC_KEY_HEX = bytes(SIGNING_KEY.verify_key).hex()
TIMESTAMP = "1765843200"

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="jaehun-test-")
os.environ["DATABASE_URL"] = ""
os.environ["ADMIN_PIN"] = os.environ.get("ADMIN_PIN", "0409")
os.environ["DISCORD_PUBLIC_KEY"] = PUBLIC_KEY_HEX
os.environ["DISCORD_BOT_TOKEN"] = "test-bot-token"
os.environ["DISCORD_CHANNEL_ID"] = "123456789012345678"

import app as board  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Pin": os.environ["ADMIN_PIN"]}
TINY_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def sign(body_bytes, timestamp=TIMESTAMP, key=SIGNING_KEY):
    return key.sign(timestamp.encode("utf-8") + body_bytes).signature.hex()


def interaction_headers(body_bytes, timestamp=TIMESTAMP, signature=None):
    return {
        "X-Signature-Ed25519": signature if signature is not None else sign(body_bytes, timestamp),
        "X-Signature-Timestamp": timestamp,
        "Content-Type": "application/json",
    }


class FakeResponse:
    def __init__(self, payload=b"{}"):
        self.payload = payload

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_task(title="수학 문제집 2쪽 풀기", subject="수학"):
    client = board.app.test_client()
    res = client.post(
        "/api/tasks",
        json={"title": title, "subject": subject, "minutes": 20, "question": "어려웠던 번호는?"},
        headers=ADMIN_HEADERS,
    )
    assert res.status_code == 200, res.data
    return res.get_json()["tasks"][-1]["id"]


def make_question(task_id, message="이 문제 3번이 이해가 안 돼요"):
    client = board.app.test_client()
    res = client.post(f"/api/tasks/{task_id}/help", json={"message": message})
    assert res.status_code == 200, res.data
    return res.get_json()["question"]["id"]


class DiscordInteractionsTest(unittest.TestCase):
    def setUp(self):
        self.client = board.app.test_client()
        os.environ["DISCORD_PUBLIC_KEY"] = PUBLIC_KEY_HEX
        os.environ["DISCORD_BOT_TOKEN"] = "test-bot-token"
        os.environ["DISCORD_CHANNEL_ID"] = "123456789012345678"

    def post_interaction(self, payload, **kwargs):
        body = json.dumps(payload).encode("utf-8")
        return self.client.post(
            "/api/discord/interactions",
            data=body,
            headers=interaction_headers(body, **kwargs),
        )

    # 1) PING (디스코드 개발자 포털의 Endpoint URL 검증)
    def test_ping_returns_type_1(self):
        res = self.post_interaction({"type": 1})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"type": 1})

    # 2) 잘못된 서명 / 서명 없는 요청은 401
    def test_bad_signature_returns_401(self):
        body = json.dumps({"type": 1}).encode("utf-8")
        bad = "00" * 64
        res = self.client.post(
            "/api/discord/interactions",
            data=body,
            headers=interaction_headers(body, signature=bad),
        )
        self.assertEqual(res.status_code, 401)

    def test_missing_signature_returns_401(self):
        res = self.client.post(
            "/api/discord/interactions",
            data=json.dumps({"type": 1}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(res.status_code, 401)

    def test_tampered_body_returns_401(self):
        signed_body = json.dumps({"type": 1}).encode("utf-8")
        headers = interaction_headers(signed_body)
        res = self.client.post(
            "/api/discord/interactions",
            data=json.dumps({"type": 3}).encode("utf-8"),
            headers=headers,
        )
        self.assertEqual(res.status_code, 401)

    def test_missing_public_key_returns_401(self):
        with mock.patch.dict(os.environ, {"DISCORD_PUBLIC_KEY": ""}):
            res = self.post_interaction({"type": 1})
        self.assertEqual(res.status_code, 401)

    def test_unknown_interaction_type_returns_400(self):
        res = self.post_interaction({"type": 99})
        self.assertEqual(res.status_code, 400)

    # 3) 답장 버튼 클릭 → 답변 모달(type 9)
    def test_reply_button_opens_modal(self):
        task_id = make_task()
        qid = make_question(task_id)
        res = self.post_interaction(
            {
                "type": 3,
                "data": {
                    "custom_id": f"reply_q:{qid}",
                    "component_type": 2,
                },
            }
        )
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 9)
        modal = payload["data"]
        self.assertEqual(modal["custom_id"], f"modal_q:{qid}")
        self.assertLessEqual(len(modal["title"]), 45)
        self.assertEqual(modal["title"], "재훈이 질문에 답장하기")
        text_input = modal["components"][0]["components"][0]
        self.assertEqual(modal["components"][0]["type"], 1)
        self.assertEqual(text_input["type"], 4)
        self.assertEqual(text_input["custom_id"], "answer_text")
        self.assertEqual(text_input["style"], 2)
        self.assertTrue(text_input["required"])
        self.assertEqual(text_input["max_length"], 1000)

    def test_other_component_custom_id_is_ephemeral(self):
        res = self.post_interaction({"type": 3, "data": {"custom_id": "something_else"}})
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 4)
        self.assertEqual(payload["data"]["flags"], 64)

    # 4) 모달 제출 → DB 저장 + 보드(read_board) 반영
    def test_modal_submit_saves_answer_and_board_shows_it(self):
        task_id = make_task(title="영어 단어 10개 읽기", subject="영어")
        qid = make_question(task_id, message="단어 뜻이 헷갈려요")
        answer = "1번은 '가치'라는 뜻이야.\n2번은 형용사라서 -ly 붙은 부사와 구분해야 해."

        res = self.post_interaction(
            {
                "type": 5,
                "data": {
                    "custom_id": f"modal_q:{qid}",
                    "components": [
                        {
                            "type": 1,
                            "components": [
                                {"type": 4, "custom_id": "answer_text", "value": answer}
                            ],
                        }
                    ],
                },
            }
        )
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 4)
        self.assertNotIn("flags", payload["data"])
        self.assertIn("✅ **형 답변 등록 완료!**", payload["data"]["content"])
        self.assertIn("가치", payload["data"]["content"])

        conn = board.get_db()
        try:
            board.init_db(conn)
            row = conn.execute(
                "SELECT answer_text, status, answered_at FROM help_questions WHERE id = ?",
                (qid,),
            ).fetchone()
            self.assertEqual(row["answer_text"], answer)
            self.assertEqual(row["status"], "answered")
            self.assertTrue(row["answered_at"])

            board_data = board.read_board(conn)
        finally:
            conn.close()

        saved = next(q for q in board_data["help_questions"] if q["id"] == qid)
        self.assertEqual(saved["answer_text"], answer)
        self.assertEqual(saved["status"], "answered")

    def test_modal_submit_unknown_question_is_ephemeral(self):
        res = self.post_interaction(
            {
                "type": 5,
                "data": {
                    "custom_id": "modal_q:q_does_not_exist",
                    "components": [
                        {"type": 1, "components": [{"type": 4, "custom_id": "answer_text", "value": "x"}]}
                    ],
                },
            }
        )
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["data"]["flags"], 64)

    def test_modal_submit_empty_answer_is_ephemeral(self):
        task_id = make_task()
        qid = make_question(task_id)
        res = self.post_interaction(
            {
                "type": 5,
                "data": {
                    "custom_id": f"modal_q:{qid}",
                    "components": [
                        {"type": 1, "components": [{"type": 4, "custom_id": "answer_text", "value": "   "}]}
                    ],
                },
            }
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["data"]["flags"], 64)

    # 5) 질문 알림 메시지에 답장 버튼(custom_id)이 달린다
    def test_notify_new_question_attaches_reply_button(self):
        captured = {}

        def fake_send(content, photo_data_url="", components=None):
            captured["content"] = content
            captured["photo"] = photo_data_url
            captured["components"] = components
            return True, "ok"

        with mock.patch.object(board, "send_discord_bot_message", fake_send):
            ok, _ = board.notify_new_question(
                "🙋 재훈이 질문이 도착했어요.", "", "q_1234", "https://discord.com/api/webhooks/x"
            )
        self.assertTrue(ok)
        button = captured["components"][0]["components"][0]
        self.assertEqual(captured["components"][0]["type"], 1)
        self.assertEqual(button["type"], 2)
        self.assertEqual(button["style"], 1)
        self.assertEqual(button["label"], "💬 답장하기")
        self.assertEqual(button["custom_id"], "reply_q:q_1234")

    def test_help_endpoint_notifies_with_question_id(self):
        task_id = make_task()
        captured = {}

        def fake_notify(content, photo_data_url, qid, webhook_url=""):
            captured["content"] = content
            captured["qid"] = qid
            captured["photo"] = photo_data_url
            return True, "ok"

        with mock.patch.object(board, "notify_new_question", fake_notify):
            res = self.client.post(
                f"/api/tasks/{task_id}/help",
                json={"message": "이거 모르겠음", "photo_data": TINY_PNG},
            )
            time.sleep(0.1)

        self.assertEqual(res.status_code, 200)
        qid = res.get_json()["question"]["id"]
        self.assertEqual(captured["qid"], qid)
        self.assertIn("[수학]", captured["content"])
        self.assertTrue(captured["photo"].startswith("data:image/png;base64,"))

    # 6) 봇 전송 자체(JSON / multipart) 확인
    def test_bot_send_json_payload(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["data"] = req.data
            return FakeResponse()

        components = [
            {"type": 1, "components": [{"type": 2, "style": 1, "label": "💬 답장하기", "custom_id": "reply_q:q_9"}]}
        ]
        with mock.patch.object(board.urllib.request, "urlopen", fake_urlopen):
            ok, _ = board.send_discord_bot_message("테스트 질문", "", components)

        self.assertTrue(ok)
        self.assertEqual(
            captured["url"], "https://discord.com/api/v10/channels/123456789012345678/messages"
        )
        self.assertEqual(captured["headers"].get("Authorization"), "Bot test-bot-token")
        body = json.loads(captured["data"].decode("utf-8"))
        self.assertEqual(body["content"], "테스트 질문")
        self.assertEqual(body["components"][0]["components"][0]["custom_id"], "reply_q:q_9")

    def test_bot_send_multipart_with_photo(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["data"] = req.data
            return FakeResponse()

        with mock.patch.object(board.urllib.request, "urlopen", fake_urlopen):
            ok, _ = board.send_discord_bot_message("사진 질문", TINY_PNG, None)

        self.assertTrue(ok)
        self.assertIn("multipart/form-data", captured["headers"].get("content-type", ""))
        body = captured["data"]
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'name="files[0]"; filename="question.png"', body)
        self.assertIn("사진 질문".encode("utf-8"), body)

    # 7) 봇 전송 실패 → 웹훅 대체 전송
    def test_bot_failure_falls_back_to_webhook(self):
        webhook_calls = {}

        def fake_webhook(url, content, photo=""):
            webhook_calls["url"] = url
            webhook_calls["content"] = content
            return True, "ok"

        with mock.patch.object(board, "send_discord_bot_message", lambda *a, **k: (False, "boom")), \
             mock.patch.object(board, "send_discord_text", fake_webhook):
            ok, _ = board.notify_new_question("질문", "", "q_5", "https://discord.com/api/webhooks/y")

        self.assertTrue(ok)
        self.assertEqual(webhook_calls["url"], "https://discord.com/api/webhooks/y")

    def test_without_bot_env_uses_webhook(self):
        webhook_calls = {}

        def fake_webhook(url, content, photo=""):
            webhook_calls["url"] = url
            return True, "ok"

        with mock.patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "", "DISCORD_CHANNEL_ID": ""}), \
             mock.patch.object(board, "send_discord_text", fake_webhook):
            ok, _ = board.notify_new_question("질문", "", "q_6", "https://discord.com/api/webhooks/z")

        self.assertTrue(ok)
        self.assertEqual(webhook_calls["url"], "https://discord.com/api/webhooks/z")


if __name__ == "__main__":
    unittest.main(verbosity=2)
