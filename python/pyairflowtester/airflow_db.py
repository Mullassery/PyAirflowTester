"""Read-only access to an Airflow metadata database.

SQLite is read with the standard library. PostgreSQL and MySQL need the
``postgres`` or ``mysql`` extra. Nothing is ever written: SQLite files are
opened read-only, and servers are asked for a read-only transaction with a
time limit on each query.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import sqlite3
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import quote, unquote, urlsplit

QUERY_SECONDS = 60
_ENV = ("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", "AIRFLOW__CORE__SQL_ALCHEMY_CONN")


class AirflowConnectionError(RuntimeError):
    """The metadata database could not be found, opened or understood."""


def masked(url: str) -> str:
    """The URL without its password, for showing to people."""
    return re.sub(r"(://[^:/@]*):.*@", r"\1:***@", url)


def find_database(airflow_home: Optional[str] = None, airflow_db: Optional[str] = None) -> str:
    """The database URL: as given, from ``airflow_home``, or as Airflow itself would find it."""
    if airflow_db:
        return airflow_db
    if not airflow_home:
        for name in _ENV:
            if os.environ.get(name):
                return os.environ[name]
    home = Path(airflow_home or os.environ.get("AIRFLOW_HOME") or "~/airflow").expanduser()
    config = home / "airflow.cfg"
    if config.is_file():
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read(config, encoding="utf-8")
        except (configparser.Error, OSError, UnicodeDecodeError) as exc:
            raise AirflowConnectionError(f"{config}: {exc}") from exc
        for section in ("database", "core"):
            if parser.get(section, "sql_alchemy_conn", fallback=""):
                return parser.get(section, "sql_alchemy_conn")
        for section in ("database", "core"):
            for suffix in ("cmd", "secret"):
                if parser.get(section, f"sql_alchemy_conn_{suffix}", fallback=""):
                    raise AirflowConnectionError(
                        f"{config} takes the connection from sql_alchemy_conn_{suffix}, which is "
                        f"not run or read here. Set {_ENV[0]} or pass --airflow-db."
                    )
    if (home / "airflow.db").is_file():
        return f"sqlite:///{(home / 'airflow.db').resolve()}"
    raise AirflowConnectionError(
        f"No Airflow metadata database found: {home} has no airflow.cfg with a connection and no "
        f"airflow.db. Pass --airflow-db or --airflow-home, or set {_ENV[0]}."
    )


def when(value: "datetime | str | None") -> Optional[datetime]:
    """A database timestamp as an aware UTC datetime. Airflow stores UTC throughout."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class MetadataDB:
    """One open connection. Use ``MetadataDB.open`` and close it when done."""

    def __init__(self, connection: Any, url: str, dialect: str) -> None:
        self._connection = connection
        self.url = masked(url)
        self.dialect = dialect
        self.tables = self._tables()
        missing = {"dag_run", "task_instance", "serialized_dag"} - self.tables
        if missing:
            self.close()
            raise AirflowConnectionError(
                f"{self.url} is not an Airflow metadata database (2.0 or later), or it was never "
                f"set up with 'airflow db migrate': no {', '.join(sorted(missing))} table."
            )

    @classmethod
    def open(cls, url: str) -> "MetadataDB":
        if url.startswith("sqlite"):
            return cls(_open_sqlite(url), url, "sqlite")
        return cls(*_open_server(url))

    def close(self) -> None:
        self._connection.close()

    def rows(self, sql: str, **params: Any) -> List[Dict[str, Any]]:
        """Run one query with ``:name`` parameters."""
        if self.dialect == "sqlite":
            bound = {k: _sqlite_time(v) for k, v in params.items()}
            try:
                return [dict(r) for r in self._connection.execute(sql, bound)]
            except sqlite3.Error as exc:
                raise AirflowConnectionError(f"{self.url}: {exc}") from exc
        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError

        if self.dialect == "mysql":  # stores UTC without saying so
            params = {
                k: v.replace(tzinfo=None) if isinstance(v, datetime) else v
                for k, v in params.items()
            }
        try:
            return [dict(r) for r in self._connection.execute(text(sql), params).mappings()]
        except SQLAlchemyError as exc:
            raise AirflowConnectionError(f"{self.url}: {_reason(exc)}") from exc

    def _tables(self) -> "set[str]":
        if self.dialect == "sqlite":
            return {r["name"] for r in self.rows("SELECT name FROM sqlite_master")}
        from sqlalchemy import inspect

        return set(inspect(self._connection).get_table_names())

    def dag_data(self, dag_id: str) -> Mapping[str, Any]:
        """The newest definition the scheduler stored for this DAG, or ``{}``."""
        found = self.rows(
            "SELECT data, data_compressed FROM serialized_dag WHERE dag_id = :dag_id "
            "ORDER BY last_updated DESC LIMIT 1",
            dag_id=dag_id,
        )
        return _definition(found[0]) if found else {}


def _definition(row: Mapping[str, Any]) -> Mapping[str, Any]:
    data = row["data"]
    if data is None and row["data_compressed"] is not None:
        data = zlib.decompress(row["data_compressed"])
    if isinstance(data, (str, bytes)):
        data = json.loads(data)
    dag = (data or {}).get("dag")
    return dag if isinstance(dag, dict) else {}


def _sqlite_time(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    return value


def _reason(exc: Exception) -> str:
    """What went wrong, without the SQL and parameters SQLAlchemy appends."""
    text = str(getattr(exc, "orig", None) or exc).strip()
    return masked(text.splitlines()[0]) if text else type(exc).__name__


def _open_sqlite(url: str) -> sqlite3.Connection:
    path = Path(unquote(re.sub(r"^sqlite(\+\w+)?:///", "", url).split("?")[0]))
    if not path.is_file():
        raise AirflowConnectionError(f"{path}: no such SQLite database")
    base = "file:" + quote(str(path.resolve()))
    modes = ["mode=ro"]
    log = Path(f"{path}-wal")
    if not log.exists() or log.stat().st_size == 0:
        # Airflow 3 keeps a write-ahead log. When nothing has the file open, it
        # cannot be read "mode=ro" from a place we may not write to. With no
        # log there is also nothing that could change under us.
        modes.append("immutable=1")
    error: Optional[sqlite3.Error] = None
    for mode in modes:
        connection = sqlite3.connect(f"{base}?{mode}", uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return connection
        except sqlite3.Error as exc:
            connection.close()
            error = exc
    raise AirflowConnectionError(f"{path}: {error}")


def _open_server(url: str) -> "tuple[Any, str, str]":
    kind = urlsplit(url).scheme.split("+")[0]
    if kind in ("postgres", "postgresql"):
        kind, extra, drivers = "postgresql", "postgres", ("psycopg2", "psycopg")
    elif kind in ("mysql", "mariadb"):
        kind, extra, drivers = "mysql", "mysql", ("mysqldb", "pymysql")
    else:
        raise AirflowConnectionError(
            f"{masked(url)}: expected a sqlite://, postgresql:// or mysql:// address"
        )
    need = f'needs optional dependencies: pip install "pyairflowtester[{extra}]"'
    try:
        from sqlalchemy import create_engine, text
        from sqlalchemy.exc import ArgumentError, NoSuchModuleError, SQLAlchemyError
        from sqlalchemy.pool import NullPool
    except ImportError as exc:
        raise AirflowConnectionError(f"Reading {masked(url)} {need}") from exc

    rest = url.split("://", 1)[1]
    engine = None
    for driver in drivers:  # whichever is installed, not only the one Airflow uses
        try:
            engine = create_engine(f"{kind}+{driver}://{rest}", poolclass=NullPool)
            break
        except (ImportError, NoSuchModuleError):
            continue
        except (ArgumentError, ValueError) as exc:
            raise AirflowConnectionError(f"{masked(url)}: not a valid address") from exc
    if engine is None:
        raise AirflowConnectionError(f"Reading {masked(url)} {need}")
    if kind == "postgresql":
        setup = [
            "SET TRANSACTION READ ONLY",
            f"SET LOCAL statement_timeout = {QUERY_SECONDS * 1000}",
        ]
    else:
        setup = ["SET SESSION TRANSACTION READ ONLY"]
    try:
        connection = engine.connect()
        for statement in setup:
            connection.execute(text(statement))
        if kind == "mysql":
            connection.commit() if hasattr(connection, "commit") else None
    except SQLAlchemyError as exc:
        raise AirflowConnectionError(f"{masked(url)}: {_reason(exc)}") from exc
    return connection, url, kind
