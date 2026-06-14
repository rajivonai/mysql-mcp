"""Aurora MySQL IAM authentication token generator."""
from __future__ import annotations


def get_iam_token(host: str, port: int, region: str, user: str) -> str:
    """
    Generate a short-lived (15-min) IAM auth token for Aurora MySQL.

    Prerequisites:
    - The DB cluster must have IAM DB authentication enabled.
    - The calling IAM role/user needs rds-db:connect permission.
    - The DB user must be created with: CREATE USER myuser IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
    """
    try:
        import boto3
    except ImportError:
        raise RuntimeError(
            "boto3 is required for Aurora IAM auth. Install with: pip install boto3"
        )

    client = boto3.client("rds", region_name=region)
    token = client.generate_db_auth_token(
        DBHostname=host,
        Port=port,
        DBUsername=user,
        Region=region,
    )
    return token


def build_aurora_conn_kwargs(host: str, port: int, region: str, user: str, dbname: str) -> dict:
    """Return PyMySQL connect() kwargs with IAM token as password (SSL required)."""
    token = get_iam_token(host, port, region, user)
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": token,
        "database": dbname,
        "ssl": {"ca": "/etc/ssl/certs/ca-certificates.crt"},
    }
