"""디스코드 봇 인터랙션(답장 버튼 → 모달 → DB 저장) 테스트.

실행:  cd work/jaehun-study-web && python3 -m unittest discover -s tests -v
"""

import base64
import io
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
TINY_PNG_BYTES = base64.b64decode(TINY_PNG.split(";base64,", 1)[1])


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

    def read(self, size=-1):
        if size is None or size < 0:
            return self.payload
        return self.payload[:size]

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

        # Discord 모달 규칙: 입력 요소는 Label(type 18) 안에 들어간다.
        self.assertEqual(len(modal["components"]), 2)
        text_label = modal["components"][0]
        self.assertEqual(text_label["type"], 18)
        self.assertEqual(text_label["label"], "답변 내용")
        self.assertLessEqual(len(text_label["label"]), 45)
        self.assertLessEqual(len(text_label.get("description", "")), 100)
        text_input = text_label["component"]
        self.assertEqual(text_input["type"], 4)
        self.assertEqual(text_input["custom_id"], "answer_text")
        self.assertEqual(text_input["style"], 2)
        self.assertFalse(text_input["required"])
        self.assertEqual(text_input["max_length"], 1000)
        self.assertLessEqual(len(text_input["placeholder"]), 100)
        self.assertNotIn("label", text_input)

        photo_label = modal["components"][1]
        self.assertEqual(photo_label["type"], 18)
        self.assertIn("풀이 사진", photo_label["label"])
        self.assertLessEqual(len(photo_label.get("description", "")), 100)
        file_upload = photo_label["component"]
        self.assertEqual(file_upload["type"], 19)
        self.assertEqual(file_upload["custom_id"], "answer_photo")
        self.assertEqual(file_upload["file_types"], ["image"])
        self.assertFalse(file_upload["required"])
        self.assertEqual(file_upload["min_values"], 0)
        self.assertEqual(file_upload["max_values"], 1)
        self.assertNotIn("label", file_upload)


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

        res = self.post_interaction(self.label_submit_payload(qid, text=answer))
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 4)
        self.assertNotIn("flags", payload["data"])
        self.assertIn("✅ **형 답변 등록 완료!**", payload["data"]["content"])
        self.assertIn("가치", payload["data"]["content"])
        self.assertNotIn("🖼️", payload["data"]["content"])

        conn = board.get_db()
        try:
            board.init_db(conn)
            row = conn.execute(
                "SELECT answer_text, answer_photo, status, answered_at FROM help_questions WHERE id = ?",
                (qid,),
            ).fetchone()
            self.assertEqual(row["answer_text"], answer)
            self.assertEqual(row["answer_photo"], "")
            self.assertEqual(row["status"], "answered")
            self.assertTrue(row["answered_at"])

            board_data = board.read_board(conn)
        finally:
            conn.close()

        saved = next(q for q in board_data["help_questions"] if q["id"] == qid)
        self.assertEqual(saved["answer_text"], answer)
        self.assertEqual(saved["answer_photo"], "")
        self.assertEqual(saved["status"], "answered")

    # 4-1) 새 Label 형식과 예전 ActionRow 형식 모두에서 글·첨부를 꺼낸다
    def test_extract_modal_values_supports_label_and_action_row(self):
        label_components = [
            {"type": 18, "component": {"type": 4, "custom_id": "answer_text", "value": "새 형식"}},
            {"type": 18, "component": {"type": 19, "custom_id": "answer_photo", "values": ["att_1"]}},
        ]
        row_components = [
            {"type": 1, "components": [{"type": 4, "custom_id": "answer_text", "value": "예전 형식"}]},
            {"type": 1, "components": [{"type": 4, "custom_id": "other", "value": "x"}]},
        ]
        self.assertEqual(board.extract_modal_text(label_components, "answer_text"), "새 형식")
        self.assertEqual(board.extract_modal_attachment_ids(label_components, "answer_photo"), ["att_1"])
        self.assertEqual(board.extract_modal_attachment_ids(label_components, "answer_text"), [])
        self.assertEqual(board.extract_modal_text(row_components, "answer_text"), "예전 형식")
        self.assertEqual(board.extract_modal_text(label_components, "missing"), "")

    # 4-2) 모달에 글 + 풀이 사진(File Upload) → 첨부를 내려받아 data URL로 저장
    def test_modal_submit_with_photo_downloads_and_saves_answer_photo(self):
        task_id = make_task(title="수학 문제집 3쪽", subject="수학")
        qid = make_question(task_id, message="3번이 모르겠어요")
        att_id = "111111111111111111"
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["ua"] = req.get_header("User-agent")
            return FakeResponse(TINY_PNG_BYTES)

        with mock.patch.object(board.urllib.request, "urlopen", fake_urlopen):
            res = self.post_interaction(
                self.label_submit_payload(qid, text="이렇게 풀면 돼!", attachment_id=att_id)
            )

        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 4)
        self.assertNotIn("flags", payload["data"])
        self.assertIn("✅ **형 답변 등록 완료!**", payload["data"]["content"])
        self.assertIn("이렇게 풀면 돼!", payload["data"]["content"])
        self.assertIn("🖼️", payload["data"]["content"])
        self.assertEqual(captured["url"], self.attachment_url(att_id))
        self.assertIsNotNone(captured["timeout"])

        conn = board.get_db()
        try:
            board.init_db(conn)
            row = conn.execute(
                "SELECT answer_text, answer_photo, status FROM help_questions WHERE id = ?",
                (qid,),
            ).fetchone()
            board_data = board.read_board(conn)
        finally:
            conn.close()

        self.assertEqual(row["answer_text"], "이렇게 풀면 돼!")
        self.assertEqual(row["status"], "answered")
        self.assertTrue(row["answer_photo"].startswith("data:image/"))
        self.assertIn(";base64,", row["answer_photo"])
        self.assertLessEqual(len(row["answer_photo"]), board.PHOTO_DATA_MAX_LEN)
        # 저장된 data URL은 실제 이미지 바이트로 다시 읽힌다
        self.assertGreater(len(base64.b64decode(row["answer_photo"].split(";base64,", 1)[1])), 0)
        saved = next(q for q in board_data["help_questions"] if q["id"] == qid)
        self.assertEqual(saved["answer_photo"], row["answer_photo"])
        self.assertEqual(saved["answer_text"], "이렇게 풀면 돼!")

    # 4-3) 사진만 올리고 글은 비워도 저장된다
    def test_modal_submit_photo_only_saves_answer_photo(self):
        task_id = make_task()
        qid = make_question(task_id)
        att_id = "222222222222222222"

        with mock.patch.object(board.urllib.request, "urlopen", lambda *a, **k: FakeResponse(TINY_PNG_BYTES)):
            res = self.post_interaction(self.label_submit_payload(qid, text="", attachment_id=att_id))

        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 4)
        self.assertNotIn("flags", payload["data"])
        self.assertIn("풀이 사진으로 답했어요", payload["data"]["content"])
        self.assertIn("🖼️", payload["data"]["content"])

        conn = board.get_db()
        try:
            board.init_db(conn)
            row = conn.execute(
                "SELECT answer_text, answer_photo, status FROM help_questions WHERE id = ?",
                (qid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["answer_text"], "")
        self.assertEqual(row["status"], "answered")
        self.assertTrue(row["answer_photo"].startswith("data:image/"))

    # 4-4) 사진 내려받기 실패: 글도 없으면 저장하지 않고, 글이 있으면 글만 저장하고 안내한다
    def test_modal_submit_photo_download_failure_without_text_is_ephemeral(self):
        task_id = make_task()
        qid = make_question(task_id)
        att_id = "333333333333333333"

        with mock.patch.object(board.urllib.request, "urlopen", side_effect=OSError("network down")):
            res = self.post_interaction(self.label_submit_payload(qid, text="", attachment_id=att_id))

        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["data"]["flags"], 64)
        self.assertIn("불러오지 못했어요", payload["data"]["content"])

        conn = board.get_db()
        try:
            board.init_db(conn)
            row = conn.execute(
                "SELECT answer_text, answer_photo, status FROM help_questions WHERE id = ?",
                (qid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["answer_photo"], "")

    def test_modal_submit_photo_download_failure_with_text_saves_text_and_warns(self):
        task_id = make_task()
        qid = make_question(task_id)
        att_id = "444444444444444444"

        with mock.patch.object(board.urllib.request, "urlopen", side_effect=OSError("network down")):
            res = self.post_interaction(
                self.label_submit_payload(qid, text="사진 없이 글로 설명할게", attachment_id=att_id)
            )

        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["type"], 4)
        self.assertNotIn("flags", payload["data"])
        self.assertIn("사진 없이 글로 설명할게", payload["data"]["content"])
        self.assertIn("저장하지 못했어요", payload["data"]["content"])

        conn = board.get_db()
        try:
            board.init_db(conn)
            row = conn.execute(
                "SELECT answer_text, answer_photo, status FROM help_questions WHERE id = ?",
                (qid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["answer_text"], "사진 없이 글로 설명할게")
        self.assertEqual(row["answer_photo"], "")
        self.assertEqual(row["status"], "answered")

    def test_modal_submit_label_with_empty_text_and_no_photo_is_ephemeral(self):
        task_id = make_task()
        qid = make_question(task_id)
        res = self.post_interaction(self.label_submit_payload(qid, text="   "))
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["data"]["flags"], 64)
        self.assertIn("풀이 사진", payload["data"]["content"])

    # 4-5) 웹 관리자 답변에서도 풀이 사진을 저장하고, 백업·복원을 왕복한다
    def test_admin_answer_accepts_photo_and_backup_restore_round_trips_it(self):
        task_id = make_task()
        qid = make_question(task_id)
        res = self.client.post(
            f"/api/admin/questions/{qid}/answer",
            json={"answer_text": "", "answer_photo": TINY_PNG},
            headers=ADMIN_HEADERS,
        )
        self.assertEqual(res.status_code, 200, res.data)
        board_data = res.get_json()
        saved = next(q for q in board_data["help_questions"] if q["id"] == qid)
        self.assertEqual(saved["answer_text"], "")
        self.assertEqual(saved["answer_photo"], TINY_PNG)
        self.assertEqual(saved["status"], "answered")

        backup_res = self.client.get("/api/admin/backup", headers=ADMIN_HEADERS)
        self.assertEqual(backup_res.status_code, 200)
        backup = backup_res.get_json()["backup"]
        q_backup = next(q for q in backup["help_questions"] if q["id"] == qid)
        self.assertEqual(q_backup["answer_photo"], TINY_PNG)

        del_res = self.client.delete(f"/api/admin/questions/{qid}", headers=ADMIN_HEADERS)
        self.assertEqual(del_res.status_code, 200)
        restore_res = self.client.post("/api/admin/restore", json={"backup": backup}, headers=ADMIN_HEADERS)
        self.assertEqual(restore_res.status_code, 200, restore_res.data)
        restored = next(q for q in restore_res.get_json()["help_questions"] if q["id"] == qid)
        self.assertEqual(restored["answer_photo"], TINY_PNG)
        self.assertEqual(restored["answer_text"], "")
        self.assertEqual(restored["status"], "answered")

    def attachment_url(self, att_id):
        return (
            f"https://cdn.discordapp.com/ephemeral-attachments/1/2/{att_id}/solution.png"
            "?ex=1&is=1&hm=x"
        )

    def label_submit_payload(self, qid, text="", attachment_id=None):
        components = [
            {
                "type": 18,
                "id": 1,
                "component": {"type": 4, "id": 2, "custom_id": "answer_text", "value": text},
            },
            {
                "type": 18,
                "id": 3,
                "component": {
                    "type": 19,
                    "id": 4,
                    "custom_id": "answer_photo",
                    "values": [attachment_id] if attachment_id else [],
                },
            },
        ]
        data = {"custom_id": f"modal_q:{qid}", "components": components}
        if attachment_id:
            data["resolved"] = {
                "attachments": {
                    attachment_id: {
                        "id": attachment_id,
                        "filename": "solution.png",
                        "content_type": "image/png",
                        "size": len(TINY_PNG_BYTES),
                        "ephemeral": True,
                        "url": self.attachment_url(attachment_id),
                        "proxy_url": f"https://media.discordapp.net/ephemeral-attachments/1/2/{attachment_id}/solution.png",
                    }
                }
            }
        return {"type": 5, "data": data}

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


class ModalPhotoHelpersTest(unittest.TestCase):
    def test_download_rejects_non_image_content_type(self):
        called = []

        def fake_urlopen(*a, **k):
            called.append(1)
            return FakeResponse(TINY_PNG_BYTES)

        with mock.patch.object(board.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(
                board.download_discord_attachment(
                    {"url": "https://cdn.discordapp.com/x/note.txt", "content_type": "text/plain"}
                ),
                "",
            )
        self.assertEqual(called, [])
        self.assertEqual(board.download_discord_attachment(None), "")
        self.assertEqual(board.download_discord_attachment({"url": "http://insecure.example/x.png"}), "")

    def test_download_rejects_non_image_bytes(self):
        with mock.patch.object(board.urllib.request, "urlopen", lambda *a, **k: FakeResponse(b"not an image")):
            self.assertEqual(board.download_discord_attachment({"url": "https://cdn.discordapp.com/x.png"}), "")

    def test_download_rejects_oversized_attachment(self):
        big = b"x" * (board.DISCORD_ATTACHMENT_MAX_BYTES + 1)
        with mock.patch.object(board.urllib.request, "urlopen", lambda *a, **k: FakeResponse(big)):
            self.assertEqual(board.download_discord_attachment({"url": "https://cdn.discordapp.com/x.png"}), "")

    def test_optimize_keeps_small_image_and_enforces_limit(self):
        data_url = board.optimize_answer_photo(TINY_PNG_BYTES)
        self.assertTrue(data_url.startswith("data:image/"))
        self.assertIn(";base64,", data_url)
        self.assertLessEqual(len(data_url), board.PHOTO_DATA_MAX_LEN)
        # 휴대폰 카메라 크기 사진처럼 한도를 넘으면 빈 문자열을 돌려준다(저장 불가 처리)
        self.assertEqual(board.optimize_answer_photo(TINY_PNG_BYTES, max_data_len=10), "")
        self.assertEqual(board.optimize_answer_photo(b""), "")

    def test_optimize_resizes_large_photo_under_limit(self):
        try:
            from PIL import Image
        except Exception:
            self.skipTest("Pillow not installed")
        img = Image.frombytes("RGB", (1800, 1200), os.urandom(1800 * 1200 * 3))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        big_png = buf.getvalue()
        self.assertGreater(len(base64.b64encode(big_png)), board.PHOTO_DATA_MAX_LEN)

        data_url = board.optimize_answer_photo(big_png)
        self.assertTrue(data_url.startswith("data:image/jpeg;base64,"))
        self.assertLessEqual(len(data_url), board.PHOTO_DATA_MAX_LEN)
        out = Image.open(io.BytesIO(base64.b64decode(data_url.split(";base64,", 1)[1])))
        self.assertLessEqual(max(out.size), board.PHOTO_MAX_SIDE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
