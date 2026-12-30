"""调查专用的一次性连接。驱动只在发送阶段进入裁决区，等结果时允许并发取消。"""

from contextlib import contextmanager
from dataclasses import dataclass
from select import select
from threading import Event
from time import monotonic

from .runtime_accounting import Stopped


def connect_runtime(target):
    import psycopg2

    return psycopg2.connect(user=target.role, async_=True)


class StatementTimeout(TimeoutError):
    """本次业务查询或连接到界。"""


@dataclass(frozen=True)
class SqlReservation:
    call_id: str
    timeout_ms: int


class ReadSession:
    """一次调查的应用库只读连接。检索与最终核验均可在等待目录时中断。"""

    sent_call = None

    def __init__(self):
        self.cancelled = Event()
        self.connection = None
        self.closed = False

    def cancel(self):
        self.cancelled.set()
        conn = self.connection
        if conn is not None and not conn.closed:
            conn.cancel()

    def close(self):
        self.connection = None
        self.closed = True

    def checkpoint(self):
        if self.cancelled.is_set():
            raise Stopped()

    @contextmanager
    def reading(self, cur, seconds):
        from psycopg2.errors import QueryCanceled

        self.connection = cur.connection
        try:
            self.checkpoint()
            limit = max(1, int(min(10, seconds) * 1000))
            cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(limit),))
            self.checkpoint()
            yield
            self.checkpoint()
        except QueryCanceled as exc:
            self.checkpoint()
            raise StatementTimeout("应用库读取超时") from exc
        finally:
            self.connection = None


class RuntimeSession:
    """每次只读调查独占一个连接。其他线程只能通知中断，不能在其上执行 SQL。"""

    def __init__(self, connection, send):
        if not getattr(connection, "async_", False):
            connection.close()
            raise ValueError("受管调查需要支持非阻塞发送的业务连接")
        self.connection = connection
        self.send = send
        self.cancelled = Event()
        self.sent_call = None

    @property
    def closed(self):
        return self.connection.closed

    def close(self):
        self.connection.close()

    def cancel(self):
        # 等待中的工作线程负责发出 libpq 取消请求，避免旧连接的信号触及后继调查。
        self.cancelled.set()

    def wait(self, deadline, *, connecting=False):
        from psycopg2 import errors, extensions

        conn = self.connection
        while True:
            remaining = deadline - monotonic()
            if self.cancelled.is_set() or remaining <= 0:
                if not connecting and conn.isexecuting():
                    conn.cancel()
                raise StatementTimeout("业务查询已中断或到期")
            try:
                state = conn.poll()
            except errors.QueryCanceled as exc:
                raise StatementTimeout("业务查询已中断或到期") from exc
            if state == extensions.POLL_OK:
                return
            if state not in (extensions.POLL_READ, extensions.POLL_WRITE):
                raise ConnectionError("业务连接状态异常")
            readers = [conn] if state == extensions.POLL_READ else []
            writers = [conn] if state == extensions.POLL_WRITE else []
            select(readers, writers, [], min(0.05, remaining))

    @contextmanager
    def readonly_cursor(self):
        self.wait(monotonic() + 5, connecting=True)
        with self.connection.cursor() as raw:
            cursor = RuntimeCursor(self, raw)
            cursor.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:
                yield cursor
            finally:
                # 只读事务总是丢弃。取消或连接状态不明时直接关闭，禁止继续向该连接发语句。
                if not self.cancelled.is_set() and not self.closed and not self.connection.isexecuting():
                    raw.execute("ROLLBACK")
                    self.wait(monotonic() + 2)


class RuntimeCursor:
    def __init__(self, session, raw, reservation=None):
        self.session = session
        self.raw = raw
        self.reservation = reservation

    def for_call(self, reservation):
        # 设置超时属于准备动作。设置成功后，实际业务 SQL 仍需单独通过发送裁决。
        self.execute("SELECT set_config('statement_timeout', %s, true)", (str(reservation.timeout_ms),))
        return RuntimeCursor(self.session, self.raw, reservation)

    def execute(self, statement, parameters=None):
        def begin():
            # 异步 psycopg2 execute 提交查询后即返回，结果由 poll 驱动。
            self.raw.execute(statement, parameters)

        deadline = self.session.send(self.session, self.reservation, begin)
        self.session.wait(deadline)

    def __getattr__(self, name):
        return getattr(self.raw, name)
