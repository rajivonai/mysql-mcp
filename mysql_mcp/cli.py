from __future__ import annotations

import asyncio
import json
from typing import Optional

import typer
from rich.console import Console
from rich.syntax import Syntax

from . import __version__
from .db import ServerConfig

app = typer.Typer(
    name="mysql-mcp",
    help="MCP server for MySQL/MariaDB — Aurora IAM auth, playbooks, Claude Desktop config.",
    add_completion=False,
)
console = Console()


def _make_cfg(
    url: Optional[str],
    host: str,
    port: int,
    user: str,
    password: Optional[str],
    dbname: str,
    aurora_host: Optional[str],
    aurora_region: Optional[str],
    aurora_user: Optional[str],
    allow_writes: bool,
    allow_ddl: bool,
) -> ServerConfig:
    return ServerConfig(
        url=url, host=host, port=port, user=user, password=password, dbname=dbname,
        aurora_host=aurora_host, aurora_region=aurora_region, aurora_user=aurora_user,
        allow_writes=allow_writes, allow_ddl=allow_ddl,
    )


@app.command()
def serve(
    url: Optional[str] = typer.Option(None, "--url", "-u", envvar="MYSQL_MCP_URL", help="MySQL connection URL (mysql://user:pass@host:port/db)"),
    host: str = typer.Option("localhost", "--host", envvar="MYSQL_HOST"),
    port: int = typer.Option(3306, "--port", "-P", envvar="MYSQL_PORT"),
    user: str = typer.Option("root", "--user", envvar="MYSQL_USER"),
    password: Optional[str] = typer.Option(None, "--password", envvar="MYSQL_PASSWORD"),
    dbname: str = typer.Option("mysql", "--dbname", "-d", envvar="MYSQL_DATABASE"),
    aurora_host: Optional[str] = typer.Option(None, "--aurora-host", envvar="AURORA_HOST", help="Aurora cluster endpoint (enables IAM auth)"),
    aurora_region: Optional[str] = typer.Option(None, "--aurora-region", envvar="AWS_REGION", help="AWS region for IAM token"),
    aurora_user: Optional[str] = typer.Option(None, "--aurora-user", help="DB username for IAM auth"),
    allow_writes: bool = typer.Option(False, "--allow-writes", help="Allow INSERT/UPDATE/DELETE/REPLACE"),
    allow_ddl: bool = typer.Option(False, "--allow-ddl", help="Allow DDL statements (CREATE/ALTER/DROP)"),
) -> None:
    """Start the MCP server (communicates via stdio — use with Claude Desktop or Claude Code)."""
    from .server import serve as _serve

    cfg = _make_cfg(url, host, port, user, password, dbname,
                    aurora_host, aurora_region, aurora_user,
                    allow_writes, allow_ddl)

    console.print(f"[dim]mysql-mcp {__version__} starting on stdio...[/]", err=True)
    if aurora_host:
        console.print(f"[dim]Aurora IAM auth: {aurora_host} ({aurora_region})[/]", err=True)
    else:
        target = url or f"mysql://{user}@{host}:{port}/{dbname}"
        console.print(f"[dim]Target: {target}[/]", err=True)
    mode = "read-only"
    if allow_ddl:
        mode = "read-write-ddl"
    elif allow_writes:
        mode = "read-write"
    console.print(f"[dim]Access mode: {mode}[/]", err=True)

    asyncio.run(_serve(cfg))


@app.command()
def playbook(
    name: str = typer.Argument(help="Playbook name: health, slow-query, pre-deploy, replica-lag, innodb"),
    url: Optional[str] = typer.Option(None, "--url", "-u", envvar="MYSQL_MCP_URL"),
    host: str = typer.Option("localhost", "--host", envvar="MYSQL_HOST"),
    port: int = typer.Option(3306, "--port", "-P", envvar="MYSQL_PORT"),
    user: str = typer.Option("root", "--user", envvar="MYSQL_USER"),
    password: Optional[str] = typer.Option(None, "--password", envvar="MYSQL_PASSWORD"),
    dbname: str = typer.Option("mysql", "--dbname", "-d", envvar="MYSQL_DATABASE"),
    aurora_host: Optional[str] = typer.Option(None, "--aurora-host", envvar="AURORA_HOST"),
    aurora_region: Optional[str] = typer.Option(None, "--aurora-region", envvar="AWS_REGION"),
    aurora_user: Optional[str] = typer.Option(None, "--aurora-user"),
    threshold_ms: float = typer.Option(500, "--threshold-ms", help="For slow-query: minimum mean exec time in ms"),
) -> None:
    """Run a diagnostic playbook directly from the CLI (no MCP client needed)."""
    from .db import connect
    from .playbooks import run_playbook

    cfg = _make_cfg(url, host, port, user, password, dbname,
                    aurora_host, aurora_region, aurora_user, False, False)
    try:
        conn = connect(cfg)
    except Exception as exc:
        console.print(f"[red]Connection failed:[/] {exc}")
        raise typer.Exit(1)

    report = run_playbook(name, conn, threshold_ms=threshold_ms)
    console.print(report.to_markdown())


config_app = typer.Typer(help="Generate Claude Desktop / Claude Code config snippets.")
app.add_typer(config_app, name="config")


@config_app.command("desktop")
def config_desktop(
    url: Optional[str] = typer.Option(None, "--url"),
    aurora_host: Optional[str] = typer.Option(None, "--aurora-host"),
    aurora_region: str = typer.Option("us-east-1", "--aurora-region"),
    aurora_user: str = typer.Option("admin", "--aurora-user"),
    dbname: str = typer.Option("mydb", "--dbname"),
) -> None:
    """Print a Claude Desktop claude_desktop_config.json snippet."""
    if aurora_host:
        snippet = {
            "mcpServers": {
                "mysql": {
                    "command": "mysql-mcp",
                    "args": [
                        "serve",
                        "--aurora-host", aurora_host,
                        "--aurora-region", aurora_region,
                        "--aurora-user", aurora_user,
                        "--dbname", dbname,
                    ],
                }
            }
        }
    else:
        target = url or "mysql://root:password@localhost:3306/mydb"
        snippet = {
            "mcpServers": {
                "mysql": {
                    "command": "mysql-mcp",
                    "args": ["serve", "--url", target],
                }
            }
        }

    output = json.dumps(snippet, indent=2)
    console.print(Syntax(output, "json", theme="monokai"))
    console.print(
        "\n[dim]Paste the 'mcpServers' block into:[/]\n"
        "  ~/Library/Application Support/Claude/claude_desktop_config.json\n"
        "[dim]Then restart Claude Desktop.[/]"
    )


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version"),
) -> None:
    if version:
        console.print(f"mysql-mcp {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
