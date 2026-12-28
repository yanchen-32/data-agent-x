"""独立练习。仅由 run.sh 在新建的临时数据库中执行。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import psycopg2


FINISH = Path(__file__).with_name("finish.sql").read_text(encoding="utf-8")


def connect():
    conn = psycopg2.connect(dbname="postgres", options="-c statement_timeout=10000")
    conn.set_session(isolation_level="READ COMMITTED")
    return conn


def attempt(cur, task_id, expected, target, result):
    cur.execute(FINISH, dict(task_id=task_id, expected=expected, target=target, result=result))
    return cur.fetchone()  # 仍在事务内。None 表示条件未命中。


def race(target, result, barrier):
    with closing(connect()) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT status, state_version FROM lab_tasks WHERE task_id = 1")
            status, version = cur.fetchone()
            assert (status, version) == ("running", 1)
            barrier.wait(timeout=10)  # 两个连接都已读到版本 1，随后才允许更新。
            row = attempt(cur, 1, version, target, result)
        return row  # 离开 with conn 后，提交已成功。


def main():
    with closing(connect()) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("SHOW server_version")
            print("PostgreSQL", cur.fetchone()[0])
            cur.execute("""
                CREATE TABLE lab_tasks (
                    task_id integer PRIMARY KEY,
                    status text NOT NULL CHECK (status IN ('running', 'completed', 'cancelled')),
                    state_version integer NOT NULL CHECK (state_version >= 1),
                    result_text text,
                    finished_at timestamptz,
                    CHECK ((status = 'running' AND result_text IS NULL AND finished_at IS NULL)
                        OR (status <> 'running' AND result_text IS NOT NULL AND finished_at IS NOT NULL))
                )
            """)
            cur.execute("INSERT INTO lab_tasks VALUES (1, 'running', 1), (2, 'running', 1)")

        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(race, target, text, barrier) for target, text in
                       [("completed", "结果已生成"), ("cancelled", "用户取消")]]
            outcomes = [worker.result() for worker in workers]
        assert outcomes.count(None) == 1
        winner = next(row for row in outcomes if row is not None)
        assert winner in (("completed", 2, "结果已生成"), ("cancelled", 2, "用户取消"))
        print("并发提交：完成与取消各尝试一次，命中 1 次，未命中 1 次。胜者", winner)

        with conn, conn.cursor() as cur:
            # 即使拿到最新版本也不能覆盖终态。
            assert attempt(cur, 1, 2, "completed", "试图覆盖") is None
            cur.execute("SELECT status, state_version, result_text FROM lab_tasks WHERE task_id = 1")
            assert cur.fetchone() == winner
            assert attempt(cur, 2, 0, "completed", "旧版本") is None
            assert attempt(cur, 2, 1, "running", "非法目标") is None
            assert attempt(cur, 999, 1, "completed", "不存在") is None
        print("已拒绝终态覆盖、过期版本、非法目标和不存在的任务。")

        with conn.cursor() as cur:
            draft = attempt(cur, 2, 1, "completed", "不应保留")
            assert draft == ("completed", 2, "不应保留")
        conn.rollback()
        with conn, conn.cursor() as cur:
            cur.execute("SELECT status, state_version, result_text, finished_at FROM lab_tasks WHERE task_id = 2")
            assert cur.fetchone() == ("running", 1, None, None)
            assert attempt(cur, 2, 1, "cancelled", "回滚后取消") == ("cancelled", 2, "回滚后取消")
        print("RETURNING 命中后回滚，任务仍为 running v1，随后取消提交成功。")


if __name__ == "__main__":
    main()
