#!/usr/bin/env python3
"""Copy a consistent SQLite snapshot into an empty PostgreSQL schema."""
from __future__ import annotations

from datetime import datetime
import json
import os
import sqlite3

from sqlalchemy import Boolean, DateTime, JSON, create_engine, delete, func, text

from models import Article, HardwareProduct, PriceRecord, ScrapeLog, Source

SOURCE_DB = os.environ.get("SOURCE_DB", "/app/state/ai_news.db")
TARGET_URL = os.environ["DATABASE_URL"]
TABLES = [Source.__table__, HardwareProduct.__table__, Article.__table__, ScrapeLog.__table__, PriceRecord.__table__]


def convert(table, row: sqlite3.Row) -> dict:
    result = {}
    for column in table.columns:
        value = row[column.name]
        if value is None:
            result[column.name] = None
        elif isinstance(column.type, JSON):
            result[column.name] = json.loads(value) if isinstance(value, str) else value
        elif isinstance(column.type, DateTime):
            result[column.name] = datetime.fromisoformat(value) if isinstance(value, str) else value
        elif isinstance(column.type, Boolean):
            result[column.name] = bool(value)
        else:
            result[column.name] = value
    return result


def main() -> None:
    source = sqlite3.connect(f"file:{SOURCE_DB}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    target = create_engine(TARGET_URL, pool_pre_ping=True)

    expected = {table.name: source.execute(f'SELECT COUNT(*) FROM "{table.name}"').fetchone()[0] for table in TABLES}
    with target.begin() as connection:
        for table in reversed(TABLES):
            connection.execute(delete(table))
        for table in TABLES:
            cursor = source.execute(f'SELECT * FROM "{table.name}" ORDER BY id')
            while rows := cursor.fetchmany(500):
                connection.execute(table.insert(), [convert(table, row) for row in rows])
            connection.execute(
                text("SELECT setval(pg_get_serial_sequence(:table, 'id'), COALESCE((SELECT MAX(id) FROM " + table.name + "), 1), true)"),
                {"table": table.name},
            )

    with target.connect() as connection:
        actual = {table.name: connection.execute(func.count().select().select_from(table)).scalar_one() for table in TABLES}
    source.close()
    if actual != expected:
        raise RuntimeError(f"row count mismatch: sqlite={expected}, postgres={actual}")
    print("Migration verified: " + ", ".join(f"{name}={count}" for name, count in actual.items()))


if __name__ == "__main__":
    main()
