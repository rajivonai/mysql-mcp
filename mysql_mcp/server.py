"""MCP server implementation for mysql-mcp."""
from __future__ import annotations

import json
import logging
from typing import Any

import pymysql
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .db import ServerConfig, check_access, connect
from .playbooks import run_playbook

logger = logging.getLogger(__name__)


def _rows_to_json(rows: list[dict]) -> str:
    return json.dumps([dict(r) for r in rows], indent=2, default=str)


def build_server(cfg: ServerConfig) -> Server:
    server = Server("mysql-mcp")
    conn: pymysql.Connection | None = None

    def get_conn() -> pymysql.Connection:
        nonlocal conn
        try:
            if conn is None:
                conn = connect(cfg)
            else:
                conn.ping(reconnect=True)
        except Exception:
            conn = connect(cfg)
        return conn

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name="query",
                description=(
                    "Execute a SQL query against the connected MySQL database. "
                    "Read-only by default. Returns results as JSON."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string", "description": "SQL statement to execute"},
                        "params": {
                            "type": "array",
                            "items": {},
                            "description": "Optional query parameters (%s placeholders)",
                        },
                    },
                    "required": ["sql"],
                },
            ),
            Tool(
                name="explain",
                description=(
                    "Run EXPLAIN ANALYZE on a query and return the execution plan. "
                    "Use this to diagnose slow queries. Requires MySQL 8.0.18+. "
                    "For older MySQL, falls back to EXPLAIN FORMAT=JSON."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string", "description": "SQL SELECT query to explain"},
                    },
                    "required": ["sql"],
                },
            ),
            Tool(
                name="schema",
                description=(
                    "Describe the schema of a table or list tables in the database. "
                    "Returns columns, types, indexes, and constraints."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "table": {
                            "type": "string",
                            "description": "Table name (db.table or just table). Omit to list all tables.",
                        },
                        "database": {
                            "type": "string",
                            "description": "Database/schema name. Defaults to current database.",
                        },
                    },
                },
            ),
            Tool(
                name="health_check",
                description=(
                    "Run a comprehensive health check on the MySQL instance. "
                    "Checks: InnoDB buffer pool hit ratio, connection usage, "
                    "replication status, and largest tables."
                ),
                inputSchema={"type": "object", "properties": {}},
            ),
            Tool(
                name="playbook",
                description=(
                    "Execute a named diagnostic playbook — a structured multi-step workflow. "
                    "Available playbooks: health, slow-query, pre-deploy, replica-lag, innodb. "
                    "Returns a markdown report."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "enum": ["health", "slow-query", "pre-deploy", "replica-lag", "innodb"],
                            "description": "Playbook to run",
                        },
                        "threshold_ms": {
                            "type": "number",
                            "description": "For slow-query: minimum mean execution time in ms. Default 500.",
                        },
                    },
                    "required": ["name"],
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        c = get_conn()

        try:
            if name == "query":
                sql = arguments["sql"]
                params = tuple(arguments.get("params") or [])
                check_access(sql, cfg)
                with c.cursor() as cur:
                    cur.execute(sql, params)
                    rows = list(cur.fetchall())
                return [TextContent(type="text", text=_rows_to_json(rows))]

            elif name == "explain":
                sql = arguments["sql"]
                try:
                    with c.cursor() as cur:
                        cur.execute(f"EXPLAIN ANALYZE {sql}")
                        rows = list(cur.fetchall())
                    plan = "\n".join(str(list(r.values())[0]) for r in rows)
                except Exception:
                    with c.cursor() as cur:
                        cur.execute(f"EXPLAIN FORMAT=JSON {sql}")
                        row = cur.fetchone()
                    plan = json.dumps(row, indent=2, default=str) if row else "No plan returned."
                return [TextContent(type="text", text=f"```\n{plan}\n```")]

            elif name == "schema":
                table = arguments.get("table")
                db = arguments.get("database")
                if table:
                    parts = table.split(".", 1)
                    schema = parts[0] if len(parts) == 2 else (db or cfg.dbname)
                    tname = parts[-1]
                    with c.cursor() as cur:
                        cur.execute("""
                            SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA, COLUMN_KEY
                            FROM information_schema.COLUMNS
                            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                            ORDER BY ORDINAL_POSITION
                        """, (schema, tname))
                        cols = list(cur.fetchall())
                        cur.execute("""
                            SELECT INDEX_NAME, GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) AS columns,
                                   NON_UNIQUE, INDEX_TYPE
                            FROM information_schema.STATISTICS
                            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                            GROUP BY INDEX_NAME, NON_UNIQUE, INDEX_TYPE
                        """, (schema, tname))
                        idxs = list(cur.fetchall())
                    out = f"**Columns for {schema}.{tname}:**\n{_rows_to_json(cols)}\n\n**Indexes:**\n{_rows_to_json(idxs)}"
                else:
                    target_db = db or cfg.dbname
                    with c.cursor() as cur:
                        cur.execute("""
                            SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE,
                                   ROUND((DATA_LENGTH+INDEX_LENGTH)/1024/1024,1) AS size_mb,
                                   TABLE_ROWS
                            FROM information_schema.TABLES
                            WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
                            ORDER BY (DATA_LENGTH+INDEX_LENGTH) DESC LIMIT 50
                        """, (target_db,))
                        tables = list(cur.fetchall())
                    out = _rows_to_json(tables)
                return [TextContent(type="text", text=out)]

            elif name == "health_check":
                from .playbooks import _playbook_health
                report = _playbook_health(c)
                return [TextContent(type="text", text=report.to_markdown())]

            elif name == "playbook":
                pb_name = arguments["name"]
                kwargs = {k: v for k, v in arguments.items() if k != "name"}
                report = run_playbook(pb_name, c, **kwargs)
                return [TextContent(type="text", text=report.to_markdown())]

            else:
                return [TextContent(type="text", text=f"Unknown tool: {name}")]

        except Exception as exc:
            logger.error("Tool %s failed: %s", name, exc)
            return [TextContent(type="text", text=f"Error: {exc}")]

    return server


async def serve(cfg: ServerConfig) -> None:
    server = build_server(cfg)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )
