"""Database connection helpers for mysql-mcp."""
from __future__ import annotations

from dataclasses import dataclass

import pymysql
import pymysql.cursors


@dataclass
class ServerConfig:
    url: str | None = None
    host: str = "localhost"
    port: int = 3306
    user: str = "root"
    password: str | None = None
    dbname: str = "mysql"
    # Aurora IAM
    aurora_host: str | None = None
    aurora_region: str | None = None
    aurora_user: str | None = None
    # Access control
    allow_writes: bool = False
    allow_ddl: bool = False


def connect(cfg: ServerConfig) -> pymysql.Connection:
    if cfg.aurora_host:
        from .aurora import build_aurora_conn_kwargs
        kwargs = build_aurora_conn_kwargs(
            host=cfg.aurora_host,
            port=cfg.port,
            region=cfg.aurora_region or "us-east-1",
            user=cfg.aurora_user or cfg.user,
            dbname=cfg.dbname,
        )
    elif cfg.url:
        import re
        m = re.match(r"mysql://([^:]+):([^@]+)@([^:/]+):?(\d+)?/(\S+)", cfg.url)
        if not m:
            raise ValueError(f"Invalid MySQL URL: {cfg.url}")
        kwargs = dict(host=m.group(3), port=int(m.group(4) or 3306),
                      user=m.group(1), password=m.group(2), database=m.group(5))
    else:
        kwargs = {"host": cfg.host, "port": cfg.port, "user": cfg.user, "database": cfg.dbname}
        if cfg.password:
            kwargs["password"] = cfg.password

    return pymysql.connect(cursorclass=pymysql.cursors.DictCursor, autocommit=True, **kwargs)


def is_write_statement(sql: str) -> bool:
    first = sql.strip().upper().split()[0] if sql.strip() else ""
    return first in {"INSERT", "UPDATE", "DELETE", "REPLACE"}


def is_ddl_statement(sql: str) -> bool:
    first = sql.strip().upper().split()[0] if sql.strip() else ""
    return first in {"CREATE", "ALTER", "DROP", "TRUNCATE", "RENAME"}


def check_access(sql: str, cfg: ServerConfig) -> None:
    if is_ddl_statement(sql) and not cfg.allow_ddl:
        raise ValueError(
            "DDL statements are not allowed in read-only mode. "
            "Start mysql-mcp with --allow-ddl to enable."
        )
    if is_write_statement(sql) and not cfg.allow_writes:
        raise ValueError(
            "Write statements (INSERT/UPDATE/DELETE/REPLACE) are not allowed in read-only mode. "
            "Start mysql-mcp with --allow-writes to enable."
        )
