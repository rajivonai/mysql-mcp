"""
MySQL diagnostic playbooks — named multi-step workflows that return markdown reports.
"""
from __future__ import annotations

import textwrap
from dataclasses import dataclass, field
from typing import Any

import pymysql


@dataclass
class PlaybookResult:
    playbook: str
    sections: list[dict[str, Any]] = field(default_factory=list)

    def add_section(self, title: str, content: str) -> None:
        self.sections.append({"title": title, "content": content})

    def to_markdown(self) -> str:
        lines = [f"# Playbook: {self.playbook}\n"]
        for s in self.sections:
            lines.append(f"## {s['title']}\n")
            lines.append(s["content"])
            lines.append("")
        return "\n".join(lines)


def _rows_to_md(rows: list[dict], max_rows: int = 10) -> str:
    if not rows:
        return "_No results._"
    headers = list(rows[0].keys())
    col_w = {h: max(len(str(h)), max(len(str(r.get(h, "") or "")) for r in rows[:max_rows])) for h in headers}
    sep  = "| " + " | ".join("-" * col_w[h] for h in headers) + " |"
    head = "| " + " | ".join(str(h).ljust(col_w[h]) for h in headers) + " |"
    body = "\n".join(
        "| " + " | ".join(str(r.get(h, "") or "").ljust(col_w[h]) for h in headers) + " |"
        for r in rows[:max_rows]
    )
    return f"{head}\n{sep}\n{body}"


def _q(conn: pymysql.Connection, sql: str, params: tuple = ()) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return list(cur.fetchall())


def _one(conn: pymysql.Connection, sql: str, params: tuple = ()) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def run_playbook(name: str, conn: pymysql.Connection, **kwargs: Any) -> PlaybookResult:
    registry = {
        "health": _playbook_health,
        "slow-query": _playbook_slow_query,
        "pre-deploy": _playbook_pre_deploy,
        "replica-lag": _playbook_replica_lag,
        "innodb": _playbook_innodb,
    }
    fn = registry.get(name)
    if fn is None:
        available = ", ".join(registry)
        raise ValueError(f"Unknown playbook '{name}'. Available: {available}")
    return fn(conn, **kwargs)


def _playbook_health(conn: pymysql.Connection, **_: Any) -> PlaybookResult:
    result = PlaybookResult(playbook="health")

    ver = _one(conn, "SELECT VERSION() AS v")
    result.add_section("MySQL Version", f"`{ver['v']}`" if ver else "_unknown_")

    # InnoDB buffer pool hit ratio
    hit_rows = _q(conn, """
        SELECT Variable_name, Variable_value
        FROM performance_schema.global_status
        WHERE Variable_name IN ('Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests')
    """)
    status = {r["Variable_name"]: int(r["Variable_value"] or 0) for r in hit_rows}
    reads    = status.get("Innodb_buffer_pool_reads", 0)
    requests = status.get("Innodb_buffer_pool_read_requests", 1)
    hit_pct  = round(100.0 * (1 - reads / max(requests, 1)), 2)
    result.add_section(
        "InnoDB Buffer Pool Hit Ratio",
        f"`{hit_pct}%`" + (" ✓ (>99% is healthy for OLTP)" if hit_pct > 99 else " ⚠ (low — increase innodb_buffer_pool_size or reduce working set)"),
    )

    # Connections
    rows = _q(conn, """
        SELECT command AS state, COUNT(*) AS sessions
        FROM information_schema.PROCESSLIST
        GROUP BY command ORDER BY sessions DESC
    """)
    mc = _one(conn, "SELECT @@max_connections AS v")
    result.add_section(
        f"Connections (max_connections = {mc['v'] if mc else '?'})",
        _rows_to_md(rows),
    )

    # Replication status
    for sql in ("SHOW REPLICA STATUS", "SHOW SLAVE STATUS"):
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                rep = cur.fetchone()
            break
        except Exception:
            rep = None

    if rep:
        io  = rep.get("Replica_IO_Running") or rep.get("Slave_IO_Running", "?")
        sql_t = rep.get("Replica_SQL_Running") or rep.get("Slave_SQL_Running", "?")
        lag = rep.get("Seconds_Behind_Source") or rep.get("Seconds_Behind_Master", "?")
        result.add_section(
            "Replication (this is a replica)",
            f"IO: **{io}** | SQL: **{sql_t}** | Lag: **{lag}s**",
        )
    else:
        result.add_section("Replication", "_No replica status — this appears to be a primary._")

    # Largest tables
    large = _q(conn, """
        SELECT TABLE_SCHEMA, TABLE_NAME,
               ROUND((DATA_LENGTH+INDEX_LENGTH)/1024/1024,1) AS total_mb,
               TABLE_ROWS
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA NOT IN ('mysql','sys','information_schema','performance_schema')
          AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY (DATA_LENGTH+INDEX_LENGTH) DESC LIMIT 5
    """)
    result.add_section("Largest Tables (top 5)", _rows_to_md(large))

    return result


def _playbook_slow_query(conn: pymysql.Connection, threshold_ms: float = 500, **_: Any) -> PlaybookResult:
    result = PlaybookResult(playbook="slow-query")

    # Check Performance Schema
    ps_on = _one(conn, "SELECT @@performance_schema AS v")
    if not ps_on or str(ps_on.get("v", "0")) == "0":
        result.add_section(
            "Performance Schema Not Available",
            textwrap.dedent("""
                `performance_schema` is OFF. Query-level analysis is unavailable.

                Enable in my.cnf:
                ```
                [mysqld]
                performance_schema = ON
                ```
                Then restart MySQL. On AWS RDS/Aurora this is ON by default.
            """).strip(),
        )
        return result

    threshold_s = threshold_ms / 1000.0
    rows = _q(conn, """
        SELECT LEFT(DIGEST_TEXT, 100) AS query_snippet,
               COUNT_STAR AS calls,
               ROUND(SUM_TIMER_WAIT/1e9, 0) AS total_ms,
               ROUND(AVG_TIMER_WAIT/1e9, 0) AS mean_ms,
               SUM_NO_INDEX_USED AS full_scans,
               SUM_NO_GOOD_INDEX_USED AS bad_index
        FROM performance_schema.events_statements_summary_by_digest
        WHERE AVG_TIMER_WAIT/1e9 >= %s AND COUNT_STAR > 5
        ORDER BY SUM_TIMER_WAIT DESC LIMIT 10
    """, (threshold_ms,))
    result.add_section(
        f"Queries with mean > {threshold_ms}ms (by total time)",
        _rows_to_md(rows) if rows else f"_No queries above {threshold_ms}ms threshold._",
    )

    # Currently running slow queries
    active = _q(conn, """
        SELECT ID, USER, HOST, DB, TIME, STATE, LEFT(INFO, 80) AS query
        FROM information_schema.PROCESSLIST
        WHERE COMMAND != 'Sleep' AND TIME > 1
        ORDER BY TIME DESC LIMIT 5
    """)
    result.add_section(
        "Currently Running Queries (>1s)",
        _rows_to_md(active) if active else "_No slow queries running right now._",
    )

    result.add_section(
        "Next Steps",
        textwrap.dedent("""
            For each slow query above:
            1. Run `EXPLAIN FORMAT=TREE <query>` or `EXPLAIN ANALYZE <query>` (MySQL 8.0.18+)
            2. Look for: `Full Table Scan`, high `rows_examined`, `Using temporary; Using filesort`
            3. Check `SHOW INDEX FROM <table>\\G` — are there useful indexes?
        """).strip(),
    )

    return result


def _playbook_pre_deploy(conn: pymysql.Connection, **_: Any) -> PlaybookResult:
    result = PlaybookResult(playbook="pre-deploy")

    # Replication lag
    for sql in ("SHOW REPLICA STATUS", "SHOW SLAVE STATUS"):
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                rep = cur.fetchone()
            break
        except Exception:
            rep = None

    if rep:
        lag = rep.get("Seconds_Behind_Source") or rep.get("Seconds_Behind_Master", "?")
        result.add_section("Replication Lag", f"Replica lag: **{lag}s**" + (" ✓" if str(lag) in ("0", "None") else " ⚠ — let replica catch up before deploying"))
    else:
        result.add_section("Replication Lag", "_Primary server — no replica lag to check._")

    # Connection headroom
    mc = _one(conn, "SELECT @@max_connections AS v")
    cur_conns = _one(conn, "SELECT COUNT(*) AS n FROM information_schema.PROCESSLIST")
    t = int(cur_conns["n"] if cur_conns else 0)
    m = int(mc["v"] if mc else 151)
    pct = round(100.0 * t / m, 1)
    result.add_section(
        "Connection Headroom",
        f"`{t}/{m}` connections in use ({pct}%)" + (" ✓" if pct < 75 else " ⚠ High — a deploy spike could exhaust connections"),
    )

    # Long-running transactions
    long_tx = _q(conn, """
        SELECT ID, USER, HOST, DB, TIME, STATE, LEFT(INFO, 80) AS query
        FROM information_schema.PROCESSLIST
        WHERE COMMAND != 'Sleep' AND TIME > 60
        ORDER BY TIME DESC LIMIT 10
    """)
    result.add_section(
        "Long-Running Queries (>1min) — will block ALTER TABLE",
        _rows_to_md(long_tx) if long_tx else "_None — safe to deploy._",
    )

    # InnoDB History List Length
    hll = _one(conn, """
        SELECT COUNT AS history_list_length
        FROM information_schema.INNODB_METRICS
        WHERE NAME = 'trx_rseg_history_len'
    """)
    hll_val = int(hll["history_list_length"] if hll else 0)
    result.add_section(
        "InnoDB History List Length (long transactions / MVCC debt)",
        f"`{hll_val}`" + (" ✓ (< 10k is healthy)" if hll_val < 10000 else " ⚠ High — long-running transactions holding undo log. Schema changes will be slow."),
    )

    result.add_section(
        "Pre-Deploy Checklist",
        textwrap.dedent("""
            - [ ] Replica lag < 10s on all replicas
            - [ ] Connection usage < 75%
            - [ ] No long-running transactions that block DDL
            - [ ] InnoDB History List Length < 10,000
            - [ ] Large table ALTERs use `pt-online-schema-change` or `gh-ost` (not plain ALTER)
            - [ ] Slow query log enabled to catch regressions post-deploy
        """).strip(),
    )

    return result


def _playbook_replica_lag(conn: pymysql.Connection, **_: Any) -> PlaybookResult:
    result = PlaybookResult(playbook="replica-lag")

    for sql in ("SHOW REPLICA STATUS", "SHOW SLAVE STATUS"):
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                rep = cur.fetchone()
            break
        except Exception:
            rep = None

    if rep is None or not rep:
        # Primary side — show connected replicas from processlist
        replicas = _q(conn, """
            SELECT ID, USER, HOST, TIME, STATE
            FROM information_schema.PROCESSLIST
            WHERE COMMAND = 'Binlog Dump' OR COMMAND = 'Binlog Dump GTID'
        """)
        result.add_section(
            "Connected Replicas (from primary's PROCESSLIST)",
            _rows_to_md(replicas) if replicas else "_No replica threads connected._",
        )
        result.add_section(
            "To check lag from primary",
            "Run `mysql-mcp playbook replica-lag` on the **replica server** for detailed lag metrics.",
        )
        return result

    io  = rep.get("Replica_IO_Running") or rep.get("Slave_IO_Running", "?")
    sql_t = rep.get("Replica_SQL_Running") or rep.get("Slave_SQL_Running", "?")
    lag = rep.get("Seconds_Behind_Source") or rep.get("Seconds_Behind_Master")
    last_err = rep.get("Last_Error") or ""
    auto_pos = rep.get("Auto_Position", 0)

    result.add_section(
        "Replica Thread Status",
        f"IO Thread: **{io}** | SQL Thread: **{sql_t}**" +
        (f"\nLast error: `{last_err}`" if last_err else ""),
    )
    result.add_section(
        "Replication Lag",
        f"`{lag}s`" + (" ✓" if str(lag) in ("0", "None") else " ⚠"),
    )
    result.add_section(
        "GTID Auto Position",
        f"`Auto_Position = {auto_pos}`" + (" ✓ (GTID mode)" if int(auto_pos or 0) else " — using binlog position (consider switching to GTID)"),
    )

    # Active queries on replica (can block SQL apply thread)
    active = _q(conn, """
        SELECT ID, USER, TIME, STATE, LEFT(INFO, 80) AS query
        FROM information_schema.PROCESSLIST
        WHERE COMMAND != 'Sleep' AND ID != CONNECTION_ID()
        ORDER BY TIME DESC LIMIT 5
    """)
    result.add_section(
        "Active Queries on Replica (long ones can block SQL thread)",
        _rows_to_md(active) if active else "_None._",
    )

    return result


def _playbook_innodb(conn: pymysql.Connection, **_: Any) -> PlaybookResult:
    result = PlaybookResult(playbook="innodb")

    # Buffer pool stats
    bp = _q(conn, """
        SELECT Variable_name, Variable_value
        FROM performance_schema.global_status
        WHERE Variable_name IN (
            'Innodb_buffer_pool_reads', 'Innodb_buffer_pool_read_requests',
            'Innodb_buffer_pool_pages_total', 'Innodb_buffer_pool_pages_free',
            'Innodb_buffer_pool_pages_dirty'
        )
    """)
    s = {r["Variable_name"]: int(r["Variable_value"] or 0) for r in bp}
    reads    = s.get("Innodb_buffer_pool_reads", 0)
    requests = s.get("Innodb_buffer_pool_read_requests", 1)
    total    = s.get("Innodb_buffer_pool_pages_total", 1)
    free     = s.get("Innodb_buffer_pool_pages_free", 0)
    dirty    = s.get("Innodb_buffer_pool_pages_dirty", 0)
    hit_pct  = round(100.0 * (1 - reads / max(requests, 1)), 2)
    fill_pct = round(100.0 * (total - free) / max(total, 1), 1)
    result.add_section(
        "InnoDB Buffer Pool",
        textwrap.dedent(f"""
            - Hit ratio: **{hit_pct}%** {"✓" if hit_pct > 99 else "⚠"}
            - Fill: **{fill_pct}%** ({total - free:,} / {total:,} pages used)
            - Dirty pages: **{dirty:,}**
        """).strip(),
    )

    # History List Length (MVCC)
    hll = _one(conn, """
        SELECT COUNT AS v FROM information_schema.INNODB_METRICS
        WHERE NAME = 'trx_rseg_history_len'
    """)
    hll_val = int(hll["v"] if hll else 0)
    result.add_section(
        "InnoDB History List Length (MVCC undo log)",
        f"`{hll_val}`" + (" ✓ (< 10k)" if hll_val < 10000 else " ⚠ High — long transactions or stalled purge thread"),
    )

    # Active transactions
    txns = _q(conn, """
        SELECT trx_id, trx_state, trx_started,
               TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS age_secs,
               trx_rows_locked, trx_rows_modified,
               LEFT(trx_query, 80) AS query
        FROM information_schema.INNODB_TRX
        ORDER BY trx_started LIMIT 10
    """)
    result.add_section("Active InnoDB Transactions", _rows_to_md(txns) if txns else "_No active transactions._")

    # Lock waits
    locks = _q(conn, """
        SELECT r.trx_id AS waiting_trx,
               r.trx_mysql_thread_id AS waiting_thread,
               b.trx_id AS blocking_trx,
               b.trx_mysql_thread_id AS blocking_thread,
               LEFT(b.trx_query, 80) AS blocking_query
        FROM information_schema.INNODB_TRX b
        JOIN information_schema.INNODB_TRX r
            ON r.trx_id != b.trx_id
        JOIN performance_schema.data_lock_waits dlw
            ON dlw.BLOCKING_ENGINE_TRANSACTION_ID = b.trx_id
            AND dlw.REQUESTING_ENGINE_TRANSACTION_ID = r.trx_id
        LIMIT 10
    """)
    result.add_section(
        "Lock Waits",
        _rows_to_md(locks) if locks else "_No lock waits._",
    )

    return result
