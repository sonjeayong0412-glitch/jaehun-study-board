import json
import os
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from flask import Flask, jsonify, request, send_from_directory

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None
    RealDictCursor = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

KST = timezone(timedelta(hours=9))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "study.db")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")


def now_kst():
    return datetime.now(KST)


def today_kst():
    return now_kst().strftime("%Y-%m-%d")


def yesterday_kst():
    return (now_kst() - timedelta(days=1)).strftime("%Y-%m-%d")


def short_date_kst():
    now = now_kst()
    return f"{now.month}/{now.day}"


_pg_lock = threading.Lock()
_pg_conn = None
_db_initialized = False


class DBConn:
    def __init__(self):
        global _pg_conn
        if DATABASE_URL and psycopg2 is not None:
            self.is_pg = True
            with _pg_lock:
                if _pg_conn is None or _pg_conn.closed:
                    _pg_conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
                else:
                    try:
                        with _pg_conn.cursor() as cur:
                            cur.execute("SELECT 1")
                    except Exception:
                        try:
                            _pg_conn.close()
                        except Exception:
                            pass
                        _pg_conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
                self.conn = _pg_conn
        else:
            self.is_pg = False
            self.conn = sqlite3.connect(DB_PATH, timeout=10)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")

    def execute(self, sql, params=()):
        if self.is_pg:
            cur = self.conn.cursor()
            cur.execute(sql.replace("?", "%s"), params)
            return cur
        return self.conn.execute(sql, params)

    def executemany(self, sql, seq_of_params):
        if self.is_pg:
            cur = self.conn.cursor()
            cur.executemany(sql.replace("?", "%s"), seq_of_params)
            return cur
        return self.conn.executemany(sql, seq_of_params)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        if not self.is_pg:
            self.conn.close()


def get_db():
    return DBConn()


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


_last_checked_date = None


def init_db(conn):
    global _db_initialized, _last_checked_date
    t_key = today_kst()
    if _db_initialized and _last_checked_date == t_key:
        return

    if not _db_initialized:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                subject TEXT NOT NULL,
                title TEXT NOT NULL,
                minutes INTEGER NOT NULL DEFAULT 20,
                done INTEGER NOT NULL DEFAULT 0,
                memo TEXT NOT NULL DEFAULT '',
                question TEXT NOT NULL DEFAULT '',
                focus_added_sec INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stamps (
                slot INTEGER PRIMARY KEY,
                stamped_date TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.commit()

        if conn.is_pg:
            for col_sql in (
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS memo TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS question TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS focus_added_sec INTEGER NOT NULL DEFAULT 0",
            ):
                conn.execute(col_sql)
            conn.commit()
        else:
            for col_sql in (
                "ALTER TABLE tasks ADD COLUMN memo TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN question TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE tasks ADD COLUMN focus_added_sec INTEGER NOT NULL DEFAULT 0",
            ):
                try:
                    conn.execute(col_sql)
                    conn.commit()
                except sqlite3.OperationalError:
                    pass
        _db_initialized = True

    y_key = yesterday_kst()
    row = conn.execute("SELECT value FROM meta WHERE key = 'seeded_v1'").fetchone()
    if row is None:
        starter_tasks = [
            ("1", "수학", "수학 문제집 2쪽 풀기", 20, 0, "", "오늘 푼 문제 중 가장 어려웠던 번호나 개념은?", 0, 1),
            ("2", "영어", "영어 단어 10개 소리 내어 읽기", 15, 0, "", "오늘 외운 영어 단어 1개와 뜻을 적어줘!", 0, 2),
            ("3", "독서", "책 20분 읽기", 20, 0, "", "오늘 읽은 내용 중 가장 기억에 남는 장면은?", 0, 3),
        ]
        conn.executemany(
            "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
            starter_tasks,
        )
        set_meta(conn, "cheer_msg", "재훈아 오늘도 화이팅! 다 끝내면 형이 도장 꾹 찍어 줄게 👍")
        set_meta(conn, "reward_goal", "도장 50개 모으면: 멋진 선물 & 특별 외식!")
        set_meta(conn, "boards_done", "0")
        set_meta(conn, "streak_days", "0")
        set_meta(conn, "last_streak_date", "")
        set_meta(conn, "bonus_requested", "0")
        set_meta(conn, "today_stamp_awarded", "0")
        set_meta(conn, "last_active_date", t_key)
        set_meta(conn, "seeded_v1", "1")
        conn.commit()
    else:
        last_row = conn.execute("SELECT value FROM meta WHERE key = 'last_active_date'").fetchone()
        if last_row is None:
            set_meta(conn, "last_active_date", t_key)
            conn.commit()
        elif last_row["value"] != t_key:
            conn.execute("UPDATE tasks SET done = 0, memo = '', focus_added_sec = 0")
            streak_row = conn.execute("SELECT value FROM meta WHERE key = 'last_streak_date'").fetchone()
            last_streak = streak_row["value"] if streak_row else ""
            if last_streak not in (t_key, y_key):
                set_meta(conn, "streak_days", "0")
            set_meta(conn, "today_stamp_awarded", "0")
            set_meta(conn, "last_active_date", t_key)
            conn.commit()
    _last_checked_date = t_key


def add_one_stamp(conn):
    existing = {r["slot"] for r in conn.execute("SELECT slot FROM stamps").fetchall()}
    target = next((i for i in range(1, 51) if i not in existing), None)
    if target is None:
        return {"stamped_slot": None, "board_completed": None}

    conn.execute("INSERT INTO stamps (slot, stamped_date) VALUES (?, ?)", (target, short_date_kst()))
    board_completed = None

    if target == 50:
        row = conn.execute("SELECT value FROM meta WHERE key = 'boards_done'").fetchone()
        boards = int(row["value"] if row else 0) + 1
        set_meta(conn, "boards_done", str(boards))
        conn.execute("DELETE FROM stamps")
        board_completed = boards

    return {
        "stamped_slot": target,
        "board_completed": board_completed,
    }


def read_board(conn):
    tasks = [
        {
            "id": r["id"],
            "subject": r["subject"],
            "title": r["title"],
            "minutes": r["minutes"],
            "done": bool(r["done"]),
            "memo": r["memo"] or "",
            "question": r["question"] or "",
            "order": r["sort_order"],
        }
        for r in conn.execute(
            "SELECT id, subject, title, minutes, done, memo, question, sort_order FROM tasks ORDER BY sort_order ASC, id ASC"
        ).fetchall()
    ]
    stamps = {}
    for r in conn.execute("SELECT slot, stamped_date FROM stamps ORDER BY slot ASC").fetchall():
        stamps[str(r["slot"])] = {"date": r["stamped_date"]}

    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}
    t_key = today_kst()
    focus_sec = int(meta.get(f"focus_sec_{t_key}", "0") or "0")

    return {
        "tasks": tasks,
        "stamps": stamps,
        "cheer_msg": meta.get("cheer_msg", "재훈아 오늘도 화이팅! 다 끝내면 형이 도장 꾹 찍어 줄게 👍"),
        "reward_goal": meta.get("reward_goal", "도장 50개 모으면: 멋진 선물 & 특별 외식!"),
        "boards_done": int(meta.get("boards_done", "0") or "0"),
        "streak_days": int(meta.get("streak_days", "0") or "0"),
        "bonus_requested": meta.get("bonus_requested", "0") == "1",
        "today_stamp_awarded": meta.get("today_stamp_awarded", "0") == "1",
        "focus_today_sec": focus_sec,
        "focus_date": t_key,
    }


def send_discord_webhook(webhook_url, tasks, completed_task=None):
    if not webhook_url or not webhook_url.startswith("http"):
        return False, "웹훅 URL이 올바르지 않아요."
    done_count = sum(1 for t in tasks if t["done"])
    total_count = len(tasks)
    if total_count > 0 and done_count == total_count:
        lines = [f"🎉 재훈이가 오늘 할 일을 모두 완료했습니다! ({done_count}/{total_count}) 답변을 확인하고 칭찬 도장을 찍어주세요.\n"]
        for t in tasks:
            memo_text = t["memo"] or "(답변 없음)"
            lines.append(f"- **[{t['subject']}] {t['title']}**: {memo_text}")
    elif completed_task is not None:
        memo_text = completed_task.get("memo") or "(답변 없음)"
        lines = [
            f"✅ 재훈이가 할 일을 완료했어요! ({done_count}/{total_count})",
            f"- **[{completed_task['subject']}] {completed_task['title']}**",
            f"📝 답변: {memo_text}",
        ]
    else:
        return False, "보낼 내용이 없어요."
    payload = json.dumps({"content": "\n".join(lines)[:1900]}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "JaehunStudyBoard/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5):
            return True, "ok"
    except Exception as e:
        return False, str(e)


def require_admin():
    pin = request.headers.get("X-Admin-Pin", "")
    if pin != ADMIN_PIN:
        return jsonify(ok=False, error="형 전용 관리자 비밀번호가 필요해요."), 403
    return None


@app.get("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/api/load")
def api_load():
    conn = get_db()
    try:
        init_db(conn)
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.get("/api/state")
def api_state():
    conn = get_db()
    try:
        init_db(conn)
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/admin/verify")
def api_admin_verify():
    body = request.get_json(silent=True) or {}
    pin = str(body.get("pin", "")).strip()
    if pin != ADMIN_PIN:
        return jsonify(ok=False, error="비밀번호가 틀렸어요."), 403
    return jsonify(ok=True)


@app.get("/api/admin/settings")
def api_admin_get_settings():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        rows = conn.execute("SELECT key, value FROM meta WHERE key IN ('discord_webhook', 'brother_phone')").fetchall()
        meta = {r["key"]: r["value"] for r in rows}
        return jsonify(
            ok=True,
            discord_webhook=meta.get("discord_webhook", ""),
            brother_phone=meta.get("brother_phone", ""),
        )
    finally:
        conn.close()


@app.post("/api/admin/settings")
def api_admin_save_settings():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    webhook = str(body.get("discord_webhook", "")).strip()[:300]
    phone = str(body.get("brother_phone", "")).strip()[:30]
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "discord_webhook", webhook)
        set_meta(conn, "brother_phone", phone)
        conn.commit()
        return jsonify(ok=True, discord_webhook=webhook, brother_phone=phone)
    finally:
        conn.close()


@app.post("/api/admin/test_webhook")
def api_admin_test_webhook():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
        webhook = wh_row["value"] if wh_row else ""
        if not webhook:
            return jsonify(ok=False, error="디스코드 웹훅 URL을 먼저 저장해 주세요!"), 400
        payload = json.dumps({"content": "✅ [테스트] 재훈이 공부 보드와 디스코드 알림이 정상 연결되었습니다!"}).encode("utf-8")
        req = urllib.request.Request(
            webhook,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "JaehunStudyBoard/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                return jsonify(ok=True)
        except Exception as e:
            return jsonify(ok=False, error=f"전송 실패: {e}"), 502
    finally:
        conn.close()


@app.post("/api/tasks")
def api_add_task():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()[:60]
    if not title:
        return jsonify(ok=False, error="할 일 내용을 입력해 주세요."), 400
    subject = str(body.get("subject", "기타")).strip() or "기타"
    minutes = max(1, min(180, int(body.get("minutes", 20) or 20)))
    question = str(body.get("question", "")).strip()[:100]
    task_id = str(int(time.time() * 1000))

    conn = get_db()
    try:
        init_db(conn)
        max_row = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM tasks").fetchone()
        max_order = int(max_row["m"] if max_row else 0)
        conn.execute(
            "INSERT INTO tasks (id, subject, title, minutes, done, memo, question, focus_added_sec, sort_order) VALUES (?, ?, ?, ?, 0, '', ?, 0, ?)",
            (task_id, subject, title, minutes, question, max_order + 1),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.put("/api/tasks/<task_id>")
def api_edit_task(task_id):
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()[:60]
    if not title:
        return jsonify(ok=False, error="할 일 내용을 입력해 주세요."), 400
    subject = str(body.get("subject", "기타")).strip() or "기타"
    minutes = max(1, min(180, int(body.get("minutes", 20) or 20)))
    question = str(body.get("question", "")).strip()[:100]

    conn = get_db()
    try:
        init_db(conn)
        conn.execute(
            "UPDATE tasks SET subject = ?, title = ?, minutes = ?, question = ? WHERE id = ?",
            (subject, title, minutes, question, task_id),
        )
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/tasks/<task_id>/complete")
def api_complete_task(task_id):
    body = request.get_json(silent=True) or {}
    memo = str(body.get("memo", "")).strip()[:120]
    if not memo:
        return jsonify(ok=False, error="답변을 꼭 적어 주세요!"), 400

    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT id, minutes, done FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="할 일을 찾지 못했어요."), 404

        if not row["done"]:
            add_sec = body.get("add_focus_sec")
            if add_sec is None:
                add_sec = int(row["minutes"] or 20) * 60
            else:
                add_sec = max(0, min(14400, int(add_sec)))

            conn.execute(
                "UPDATE tasks SET done = 1, memo = ?, focus_added_sec = ? WHERE id = ?",
                (memo, add_sec, task_id),
            )

            t_key = today_kst()
            y_key = yesterday_kst()

            if add_sec > 0:
                meta_key = f"focus_sec_{t_key}"
                prev_row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
                prev = int(prev_row["value"] if prev_row else 0)
                set_meta(conn, meta_key, str(prev + add_sec))

            last_streak_row = conn.execute("SELECT value FROM meta WHERE key = 'last_streak_date'").fetchone()
            last_streak = last_streak_row["value"] if last_streak_row else ""
            if last_streak != t_key:
                streak_row = conn.execute("SELECT value FROM meta WHERE key = 'streak_days'").fetchone()
                cur_streak = int(streak_row["value"] if streak_row else 0)
                new_streak = (cur_streak + 1) if last_streak == y_key else 1
                set_meta(conn, "streak_days", str(new_streak))
                set_meta(conn, "last_streak_date", t_key)

            conn.commit()

            all_rows = conn.execute(
                "SELECT id, subject, title, done, memo FROM tasks ORDER BY sort_order ASC, id ASC"
            ).fetchall()
            wh_row = conn.execute("SELECT value FROM meta WHERE key = 'discord_webhook'").fetchone()
            if wh_row and wh_row["value"]:
                wh_url = wh_row["value"]
                tasks_copy = [dict(r) for r in all_rows]
                completed_copy = next((t for t in tasks_copy if t["id"] == task_id), None)
                threading.Thread(
                    target=send_discord_webhook,
                    args=(wh_url, tasks_copy, completed_copy),
                    daemon=True,
                ).start()

        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/tasks/<task_id>/uncomplete")
def api_uncomplete_task(task_id):
    conn = get_db()
    try:
        init_db(conn)
        awarded_row = conn.execute("SELECT value FROM meta WHERE key = 'today_stamp_awarded'").fetchone()
        if awarded_row and awarded_row["value"] == "1":
            return jsonify(ok=False, error="형이 오늘의 도장을 이미 지급해서 완료를 취소할 수 없어요!"), 403

        row = conn.execute("SELECT done, focus_added_sec FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return jsonify(ok=False, error="할 일을 찾지 못했어요."), 404

        if row["done"]:
            deduct = int(row["focus_added_sec"] or 0)
            conn.execute("UPDATE tasks SET done = 0, memo = '', focus_added_sec = 0 WHERE id = ?", (task_id,))
            if deduct > 0:
                meta_key = f"focus_sec_{today_kst()}"
                prev_row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
                prev = int(prev_row["value"] if prev_row else 0)
                set_meta(conn, meta_key, str(max(0, prev - deduct)))
            conn.commit()

        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.delete("/api/tasks/<task_id>")
def api_delete_task(task_id):
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/tasks/reset")
def api_reset_tasks():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        conn.execute("UPDATE tasks SET done = 0, memo = '', focus_added_sec = 0")
        set_meta(conn, "today_stamp_awarded", "0")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/cheer")
def api_cheer():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    msg = str(body.get("cheer_msg", "")).strip()[:80]
    if not msg:
        return jsonify(ok=False, error="응원 한마디를 입력해 주세요."), 400
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "cheer_msg", msg)
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/reward")
def api_reward():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    goal = str(body.get("reward_goal", "")).strip()[:60]
    if not goal:
        return jsonify(ok=False, error="보상 목표를 입력해 주세요."), 400
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "reward_goal", goal)
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/stamps/award_today")
def api_award_today():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "today_stamp_awarded", "1")
        stamp_res = add_one_stamp(conn)
        conn.commit()
        data = read_board(conn)
        data.update(stamp_res)
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/bonus/request")
def api_bonus_request():
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "bonus_requested", "1")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/bonus/approve")
def api_bonus_approve():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "bonus_requested", "0")
        stamp_res = add_one_stamp(conn)
        conn.commit()
        data = read_board(conn)
        data.update(stamp_res)
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/bonus/reject")
def api_bonus_reject():
    err = require_admin()
    if err:
        return err
    conn = get_db()
    try:
        init_db(conn)
        set_meta(conn, "bonus_requested", "0")
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


@app.post("/api/stamps/adjust")
def api_stamps_adjust():
    err = require_admin()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        init_db(conn)
        cnt_row = conn.execute("SELECT COUNT(*) AS c FROM stamps").fetchone()
        current_count = int(cnt_row["c"] if cnt_row else 0)
        if "count" in body:
            target_count = max(0, min(50, int(body["count"])))
        else:
            delta = int(body.get("delta", 0))
            target_count = max(0, min(50, current_count + delta))

        conn.execute("DELETE FROM stamps")
        d_str = short_date_kst()
        board_completed = None

        if target_count == 50:
            row = conn.execute("SELECT value FROM meta WHERE key = 'boards_done'").fetchone()
            boards = int(row["value"] if row else 0) + 1
            set_meta(conn, "boards_done", str(boards))
            board_completed = boards
        else:
            for i in range(1, target_count + 1):
                conn.execute("INSERT INTO stamps (slot, stamped_date) VALUES (?, ?)", (i, d_str))

        conn.commit()
        data = read_board(conn)
        data["board_completed"] = board_completed
        return jsonify(data)
    finally:
        conn.close()


@app.post("/api/focus")
def api_focus():
    body = request.get_json(silent=True) or {}
    add_sec = int(body.get("seconds", 0) or 0)
    if add_sec <= 0 or add_sec > 14400:
        return jsonify(ok=False, error="기록할 시간이 올바르지 않아요."), 400
    t_key = today_kst()
    meta_key = f"focus_sec_{t_key}"
    conn = get_db()
    try:
        init_db(conn)
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (meta_key,)).fetchone()
        prev = int(row["value"] if row else 0)
        set_meta(conn, meta_key, str(prev + add_sec))
        conn.commit()
        return jsonify(read_board(conn))
    finally:
        conn.close()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
