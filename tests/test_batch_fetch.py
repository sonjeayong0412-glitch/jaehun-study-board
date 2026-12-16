"""PostgreSQL 묶음 조회(batch_fetch) 경로 테스트.

Neon까지 왕복을 줄이려고 여러 SELECT를 한 번에 보내는 부분을, 실제 DB 없이
psycopg2와 비슷하게 동작하는 가짜 연결로 확인한다.
"""

import os
import sys
import tempfile
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="jaehun-pgbatch-"))
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("ADMIN_PIN", "0409")

import app as board  # noqa: E402


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._sets = []
        self._idx = 0

    def mogrify(self, sql, params=None):
        # 진짜 psycopg2처럼 값은 SQL 안에 인용해 넣는다는 것만 흉내 낸다
        text = sql
        for p in (params or ()):
            text = text.replace("%s", repr(p), 1)
        return text.encode("utf-8")

    def execute(self, sql, params=None):
        self.conn.executed.append(sql)
        if self.conn.raise_on_multi and ";\n" in sql:
            raise RuntimeError("server closed the connection unexpectedly")
        self._sets = self.conn.results
        self._idx = 0
        self.description = [("x",)] if self._sets else None

    def fetchall(self):
        return self._sets[self._idx]

    def nextset(self):
        self._idx += 1
        if self._idx >= len(self._sets):
            self.description = None
            return None
        self.description = [("x",)]
        return True

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    is_pg = True

    def __init__(self, results=None, single_results=None, raise_on_multi=False):
        self.results = results or []
        self.single_results = single_results or {}
        self.raise_on_multi = raise_on_multi
        self.executed = []
        self.rolled_back = False

    def cursor(self):
        return FakeCursor(self)

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return FakeResult(self.single_results.get(sql, []))

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def conn_batch(conn, queries):
    """DBConn.batch_fetch를 가짜 연결에 그대로 태운다."""
    db = board.DBConn.__new__(board.DBConn)  # __init__ 없이 메서드만 사용
    db.is_pg = True
    db.conn = conn
    return board.DBConn.batch_fetch(db, queries)


class BatchFetchTest(unittest.TestCase):
    def test_multiple_queries_are_one_round_trip_and_keep_order(self):
        conn = FakeConn(results=[[{"a": 1}, {"a": 2}], [{"b": 3}], []])
        queries = [
            ("SELECT a FROM t WHERE d = ?", ("2026-12-16",)),
            ("SELECT b FROM u", ()),
            ("SELECT c FROM v LIMIT 30", ()),
        ]
        out = conn_batch(conn, queries)
        self.assertEqual(len(conn.executed), 1)  # 왕복 1번
        self.assertIn("'2026-12-16'", conn.executed[0])
        self.assertEqual(out[0], [{"a": 1}, {"a": 2}])
        self.assertEqual(out[1], [{"b": 3}])
        self.assertEqual(out[2], [])

    def test_fallback_reads_one_by_one_when_batch_fails(self):
        q1 = "SELECT a FROM t"
        q2 = "SELECT b FROM u"
        conn = FakeConn(
            results=[[{"a": 1}]],
            single_results={q1: [{"a": 1}], q2: [{"b": 2}]},
            raise_on_multi=True,
        )
        out = conn_batch(conn, [(q1, ()), (q2, ())])
        self.assertTrue(conn.rolled_back)
        self.assertEqual(out, [[{"a": 1}], [{"b": 2}]])
        # 묶어 보낸 1번 + 하나씩 읽은 2번
        self.assertEqual(len(conn.executed), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
