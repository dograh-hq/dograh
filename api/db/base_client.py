import json
from typing import Any, Dict, List

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.constants import DATABASE_URL
from api.db.metrics import DatabaseMetrics, MeasuredPool


def _strip_nul(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strip_nul(v) for v in value]
    return value


def json_serializer(value: Any) -> str:
    """Serialize JSON/JSONB bind values without NUL characters.

    Postgres stores ``\\u0000`` in a ``json`` column but then rejects it in
    every ``->``/``->>`` on that row, so one LLM reply with a NUL breaks any
    scan that touches the row; ``jsonb`` rejects the write outright.
    """
    encoded = json.dumps(value)
    # json.dumps always escapes NUL as \\u0000; skip the walk for clean values.
    if "\\u0000" not in encoded:
        return encoded
    return json.dumps(_strip_nul(value))


class BaseDBClient:
    def instrument_database(self, meter) -> DatabaseMetrics:
        """Attach process-local observers. Close the handle before shutting down the meter."""
        return DatabaseMetrics(self.engine, meter)

    def __init__(self):
        self.engine = create_async_engine(
            DATABASE_URL,
            poolclass=MeasuredPool,
            pool_pre_ping=True,
            json_serializer=json_serializer,
        )
        self.async_session = async_sessionmaker(bind=self.engine)

    async def execute_raw_query(
        self, query: str, params: Dict[str, Any] = None
    ) -> List[Dict[str, Any]]:
        """
        Execute a raw SQL query and return results as a list of dictionaries.

        Args:
            query: The SQL query to execute
            params: Optional dictionary of query parameters

        Returns:
            List of dictionaries containing the query results
        """
        async with self.async_session() as session:
            result = await session.execute(text(query), params or {})
            rows = result.fetchall()
            if rows:
                # Convert rows to dictionaries
                columns = result.keys()
                return [dict(zip(columns, row)) for row in rows]
            return []
