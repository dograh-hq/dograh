"""SQLAlchemy timings without exporting SQL, parameters or connection strings."""

from time import perf_counter

from opentelemetry.metrics import Meter, Observation
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import AsyncAdaptedQueuePool

SECONDS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60)


class MeasuredPool(AsyncAdaptedQueuePool):
    """checkout fires *after* waiting. Time the entire acquisition instead."""

    metrics = None

    def connect(self):
        metrics = self.metrics
        if metrics is None:
            return super().connect()
        start = perf_counter()
        outcome = "error"
        try:
            connection = super().connect()
            outcome = "ok"
            return connection
        except PoolTimeout:
            outcome = "timeout"
            raise
        finally:
            metrics.record("acquire", start, outcome)


class DatabaseMetrics:
    def __init__(self, engine, meter: Meter):
        self.engine = engine.sync_engine
        self.duration = meter.create_histogram(
            "app_db_duration",
            unit="s",
            explicit_bucket_boundaries_advisory=SECONDS,
            description="Pool acquisition (includes pre-ping), physical connect, query and transaction time before commit or rollback",
        )
        # Expose zeroes before the first failure so increase() sees isolated errors.
        self.failures = meter.create_counter("app_db_failures")
        for op, outcome in (
            ("acquire", "timeout"),
            ("acquire", "error"),
            ("query", "error"),
            ("transaction", "error"),
        ):
            self.failures.add(0, {"operation": op, "outcome": outcome})
        self.listeners = [
            ("do_connect", self.connect_start),
            ("connect", self.connected),
            ("before_cursor_execute", self.query_start),
            ("after_cursor_execute", self.query_end),
            ("handle_error", self.error),
            ("begin", self.begin),
            ("rollback", self.end),
            ("commit", self.end),
        ]
        for name, callback in self.listeners:
            event.listen(self.engine, name, callback)
        if isinstance(self.engine.pool, MeasuredPool):
            self.engine.pool.metrics = self
            meter.create_observable_gauge(
                "app_db_pool_connections", callbacks=[self.pool_state]
            )

    def close(self):
        if isinstance(self.engine.pool, MeasuredPool):
            self.engine.pool.metrics = None
        for name, callback in self.listeners:
            event.remove(self.engine, name, callback)
        self.listeners.clear()

    def pool_state(self, _options):
        pool = self.engine.pool
        yield Observation(pool.size(), {"state": "size"})
        yield Observation(pool.checkedout(), {"state": "checked_out"})
        yield Observation(max(0, pool.overflow()), {"state": "overflow"})

    def record(self, operation, start, outcome="ok"):
        if start is not None:
            if outcome in ("error", "timeout"):
                self.failures.add(1, {"operation": operation, "outcome": outcome})
            self.duration.record(
                perf_counter() - start, {"operation": operation, "outcome": outcome}
            )

    def connect_start(self, dialect, record, args, kwargs):
        record.info["metrics_connect"] = perf_counter()

    def connected(self, dbapi_connection, record):
        self.record("connect", record.info.pop("metrics_connect", None))

    def query_start(self, conn, cursor, statement, parameters, context, many):
        context._metrics_started = perf_counter()

    def query_end(self, conn, cursor, statement, parameters, context, many):
        self.record("query", getattr(context, "_metrics_started", None))

    def error(self, context):
        # DBAPI commit/rollback failures have no cursor execution context.
        conn = context.connection
        if context.execution_context is None and getattr(
            conn, "_metrics_finishing", False
        ):
            conn._metrics_finishing = False
            self.failures.add(1, {"operation": "transaction", "outcome": "error"})
            return
        self.record(
            "query",
            getattr(context.execution_context, "_metrics_started", None),
            "error",
        )

    def begin(self, conn):
        conn._metrics_finishing = False
        conn.info["metrics_transaction"] = perf_counter()

    def end(self, conn):
        conn._metrics_finishing = True
        if not conn.invalidated and not conn.closed:
            self.record(
                "transaction_before_finish",
                conn.info.pop("metrics_transaction", None),
                "ended",
            )
