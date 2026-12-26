"""Phase-one database source configuration; no credentials in config or repr."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography import x509
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from datafoundation.config import Secret

Kind = Literal["postgresql", "mysql", "sqlserver"]
Mode = Literal["single", "saas"]
Host = Annotated[str, StringConstraints(min_length=1, max_length=253)]
Text63 = Annotated[str, StringConstraints(min_length=1, max_length=63)]
Text128 = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Glob = Annotated[str, StringConstraints(min_length=1, max_length=253)]
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.I)


class SourceValidationError(ValueError):
    """Safe error code only; never echo submitted fields."""

    def __init__(self, code: str = "validation_failed") -> None:
        super().__init__(code)
        self.code = code


def normalize_host(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 253 or value != value.strip():
        raise SourceValidationError()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    # Reject ambiguous numeric hostname forms such as 127.1 or 0x7f000001.
    name = value.removesuffix(".").lower()
    if not all(_HOST_LABEL.fullmatch(label) for label in name.split(".")):
        raise SourceValidationError()
    if re.fullmatch(r"[0-9.]+", name) or name.startswith("0x"):
        raise SourceValidationError()
    return name


class _BaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    host: Host
    port: int = Field(ge=1, le=65535)
    connect_timeout_seconds: int = Field(default=10, ge=1, le=30)
    include_tables: tuple[Glob, ...] = Field(default=(), max_length=50)
    exclude_tables: tuple[Glob, ...] = Field(default=(), max_length=50)

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        return normalize_host(value)

    @field_validator("include_tables", "exclude_tables", mode="before")
    @classmethod
    def _tuple(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class PostgresConfig(_BaseConfig):
    port: int = Field(default=5432, ge=1, le=65535)
    database: Text63
    username: Text63
    schemas: tuple[Text63, ...] = Field(default=("public",), min_length=1, max_length=20)
    sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"]
    sslrootcert_pem: str | None = Field(default=None, max_length=65536)

    @field_validator("schemas", mode="before")
    @classmethod
    def _schemas(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class MySQLConfig(_BaseConfig):
    port: int = Field(default=3306, ge=1, le=65535)
    database: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    username: Text128
    ssl_mode: Literal["disabled", "preferred", "required", "verify_ca", "verify_identity"]
    ssl_ca_pem: str | None = Field(default=None, max_length=65536)
    source_time_zone: str = Field(default="", max_length=64)
    tinyint1_as_boolean: bool = True


class SQLServerConfig(_BaseConfig):
    port: int = Field(default=1433, ge=1, le=65535)
    database: Text128
    username: Text128
    instance_name: str = Field(default="", max_length=128)
    encrypt: bool = True
    trust_server_certificate: bool = False
    ca_pem: str | None = Field(default=None, max_length=65536)


DatabaseConfig = PostgresConfig | MySQLConfig | SQLServerConfig


_CERTIFICATE_BLOCK = re.compile(
    rb"-----BEGIN CERTIFICATE-----[ \t]*\r?\n[A-Za-z0-9+/=\r\n \t]+-----END CERTIFICATE-----"
)


def parse_ca_certificates(value: str) -> tuple[x509.Certificate, ...]:
    """Reject mixed PEM (including a private key) before storing non-secret config."""
    try:
        encoded = value.encode("ascii")
        if not 1 <= len(encoded) <= 65536:
            raise SourceValidationError()
        remaining = encoded.strip(b" \t\r\n")
        certs: list[x509.Certificate] = []
        while remaining:
            match = _CERTIFICATE_BLOCK.match(remaining)
            if match is None or len(certs) >= 64:
                raise SourceValidationError()
            certs.append(x509.load_pem_x509_certificate(match.group(0)))
            remaining = remaining[match.end() :].lstrip(b" \t\r\n")
        if not certs:
            raise SourceValidationError()
        return tuple(certs)
    except (UnicodeError, ValueError, TypeError) as exc:
        if isinstance(exc, SourceValidationError):
            raise
        raise SourceValidationError() from None


def _check_ca(value: str | None) -> None:
    if value is not None:
        parse_ca_certificates(value)


def parse_database_config(kind: Kind, mode: Mode, raw: Mapping[str, object]) -> DatabaseConfig:
    """Validate typed, immutable non-secret config; no driver/network side effect."""
    if mode not in ("single", "saas"):
        raise SourceValidationError()
    values = dict(raw)
    try:
        if kind == "postgresql":
            values.setdefault("sslmode", "require" if mode == "saas" else "prefer")
            pg = PostgresConfig.model_validate(values)
            if mode == "saas" and pg.sslmode in ("disable", "allow", "prefer"):
                raise SourceValidationError()
            if len(set(pg.schemas)) != len(pg.schemas):
                raise SourceValidationError()
            _check_ca(pg.sslrootcert_pem)
            return pg
        if kind == "mysql":
            values.setdefault("ssl_mode", "required" if mode == "saas" else "preferred")
            mysql = MySQLConfig.model_validate(values)
            if mode == "saas" and mysql.ssl_mode in ("disabled", "preferred"):
                raise SourceValidationError()
            _check_ca(mysql.ssl_ca_pem)
            if mysql.source_time_zone:
                if not re.fullmatch(
                    r"[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00", mysql.source_time_zone
                ):
                    try:
                        ZoneInfo(mysql.source_time_zone)
                    except (ZoneInfoNotFoundError, ValueError):
                        raise SourceValidationError() from None
            return mysql
        if kind == "sqlserver":
            sql = SQLServerConfig.model_validate(values)
            if mode == "saas" and (
                sql.instance_name or not sql.encrypt or sql.trust_server_certificate
            ):
                raise SourceValidationError()
            _check_ca(sql.ca_pem)
            return sql
        raise SourceValidationError("source_type_unsupported")
    except (ValidationError, UnicodeError, ValueError) as exc:
        if isinstance(exc, SourceValidationError):
            raise
        raise SourceValidationError() from None


def database_password(raw: Mapping[str, object]) -> Secret:
    if set(raw) != {"password"}:
        raise SourceValidationError("credential_missing")
    value = raw["password"]
    if not isinstance(value, str) or not value or len(value) > 512:
        raise SourceValidationError("credential_missing")
    return Secret(value)


_RESERVED = frozenset(
    {
        "raw",
        "dwd",
        "dws",
        "ads",
        "zens",
        "result",
        "lake",
        "main",
        "temp",
        "system",
        "memory",
        "information_schema",
        "pg_catalog",
        "df",
    }
)


@dataclass(frozen=True)
class DatabaseSource:
    key: str
    name: str
    kind: Kind
    config: DatabaseConfig
    description: str = ""
    allow_actions: bool = False
    max_concurrency: int = 4
    query_timeout_seconds: int = 30

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", self.key)
            or self.key in _RESERVED
            or self.key.startswith(("src_", "_df"))
            or self.name != self.name.strip()
            or not 1 <= len(self.name) <= 50
            or len(self.description) > 500
            or type(self.allow_actions) is not bool
            or type(self.max_concurrency) is not int
            or not 1 <= self.max_concurrency <= 16
            or type(self.query_timeout_seconds) is not int
            or not 1 <= self.query_timeout_seconds <= 300
            or (self.kind == "postgresql" and not isinstance(self.config, PostgresConfig))
            or (self.kind == "mysql" and not isinstance(self.config, MySQLConfig))
            or (self.kind == "sqlserver" and not isinstance(self.config, SQLServerConfig))
            or self.kind not in ("postgresql", "mysql", "sqlserver")
        ):
            raise SourceValidationError()
