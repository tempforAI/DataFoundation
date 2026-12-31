#!/usr/bin/env python3
"""Generate a deployment env once, without exposing secrets (14 §2.6)."""

from __future__ import annotations

import argparse
import base64
import getpass
import ipaddress
import os
import re
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = Path(__file__).with_name("env-example.template").read_text(encoding="utf-8")


def origin(value: str, *, https_only: bool = False, loopback_http: bool = False) -> str:
    try:
        p = urlsplit(value)
        if p.scheme not in ("http", "https") or not p.hostname or p.path or p.query or p.fragment:
            raise ValueError
        if (
            p.username is not None
            or p.password is not None
            or value.endswith("/")
            or any(c.isspace() for c in value)
        ):
            raise ValueError
        _ = p.port
        if p.scheme == "http" and (https_only or loopback_http):
            if https_only:
                raise ValueError
            host = p.hostname
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = host == "localhost"
            if not local:
                raise ValueError
    except ValueError:
        raise ValueError("地址须为合法 HTTP(S) origin；按部署形态使用 HTTPS") from None
    return value


def dsn(value: str) -> str:
    try:
        p = urlsplit(value)
        if (
            p.scheme not in ("postgresql", "postgres")
            or not p.hostname
            or not p.username
            or not p.path.strip("/")
        ):
            raise ValueError
        if p.hostname == "postgres" or any(c.isspace() for c in value):
            raise ValueError
        _ = p.port
    except ValueError:
        raise ValueError("元数据库连接串无效或指向主程序数据库服务") from None
    return value


def ask(label: str, default: str = "", *, hidden: bool = False) -> str:
    if hidden:
        return getpass.getpass(label + "：").strip() or default
    suffix = f" [{default}]" if default else ""
    return input(label + suffix + "：").strip() or default


def random_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def output_once(path: Path, data: str) -> None:
    """Atomic creation, never overwrite existing data or follow existing symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".df-env-", dir=path.parent)
    tmp = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def render(values: dict[str, str]) -> str:
    lines = []
    seen = set()
    for line in TEMPLATE.splitlines():
        m = re.match(r"^#? ?([A-Z][A-Z0-9_]*)=", line)
        if m and m.group(1) in values:
            key = m.group(1)
            lines.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in values.items() if key not in seen)
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="一次性初始化独立数据基座部署配置")
    ap.add_argument("--example", action="store_true")
    ap.add_argument("--non-interactive", action="store_true")
    ap.add_argument("--mode", choices=("single", "saas"))
    ap.add_argument("--tier", choices=("1", "2", "3"))
    ap.add_argument("--public-url")
    ap.add_argument("--callback-url")
    ap.add_argument("--zens-url")
    ap.add_argument("--zens-web-url")
    ap.add_argument("--pairing-code")
    ap.add_argument("--no-worker", action="store_true")
    ap.add_argument("--external-pg", action="store_true")
    ap.add_argument("--db-url")
    ap.add_argument("--db-admin-url")
    ap.add_argument("--data-dir")
    ap.add_argument("--domain")
    ap.add_argument("--relay-url")
    ap.add_argument("--output", type=Path, default=ROOT / "deploy" / ".env")
    a = ap.parse_args()
    if a.example:
        print(TEMPLATE, end="")
        return 0
    try:
        if a.output.exists() or a.output.is_symlink():
            raise ValueError("配置已存在；改配置请直接编辑，主密钥轮换见《14》§4.8")
        if not a.non_interactive:
            a.mode = a.mode or ask("模式 single/saas", "single")
            a.tier = a.tier or ask("档位 1/2/3", "1")
            if a.tier == "1" and not a.no_worker:
                a.no_worker = ask("需要上传文件(worker)? y/n", "y") == "n"
            a.public_url = a.public_url or ask("数据基座浏览器地址")
            a.callback_url = a.callback_url or ask("主程序回调地址", a.public_url)
            a.zens_url = a.zens_url or ask("主程序服务地址")
            a.zens_web_url = a.zens_web_url or ask("主程序浏览器地址", a.zens_url)
            a.pairing_code = a.pairing_code or ask("配对码（可空）", hidden=True)
            if not a.external_pg:
                a.external_pg = ask("使用已有 PostgreSQL? y/n", "n") == "y"
            if a.external_pg:
                a.db_url = a.db_url or ask("运行期连接串", hidden=True)
                a.db_admin_url = a.db_admin_url or ask("迁移账号连接串", hidden=True)
            if a.tier in ("2", "3"):
                a.data_dir = a.data_dir or ask("独立数据盘绝对路径（空为命名卷）")
            a.domain = a.domain or ask("自带 HTTPS 域名（可空）")
            if a.tier == "3":
                a.relay_url = a.relay_url or ask("中继公网地址（可空）")
        if (
            a.mode not in ("single", "saas")
            or a.tier not in ("1", "2", "3")
            or not a.public_url
            or not a.zens_url
        ):
            raise ValueError("必须指定 mode、tier、public-url、zens-url")
        if a.no_worker and a.tier != "1":
            raise ValueError("档 2/3 必须启用 worker")
        pub = origin(a.public_url, https_only=a.mode == "saas")
        callback = origin(a.callback_url or pub, https_only=a.mode == "saas")
        zens = origin(a.zens_url, loopback_http=True)
        zens_web = origin(a.zens_web_url or zens)
        if a.pairing_code and not re.fullmatch(r"zp1_[a-z2-7]{32}", a.pairing_code):
            raise ValueError("配对码格式无效")
        if a.external_pg and (not a.db_url or not a.db_admin_url):
            raise ValueError("外部元数据库必须提供独立运行期与迁移连接串")
        if not a.external_pg and (a.db_url or a.db_admin_url):
            raise ValueError("自带元数据库与外部连接串不能混用")
        if a.data_dir:
            data_dir = Path(a.data_dir)
            if not data_dir.is_absolute() or not data_dir.is_dir() or any(data_dir.iterdir()):
                raise ValueError("数据盘须为已存在的空绝对目录")
        if a.domain and not re.fullmatch(
            r"(?=.{1,253}$)[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", a.domain
        ):
            raise ValueError("域名无效")
        if a.relay_url and (a.tier != "3" or not origin(a.relay_url, https_only=True)):
            raise ValueError("中继只用于档3")
        profiles = ([] if a.external_pg else ["pg"]) + ([] if a.no_worker else ["worker"])
        vals = {
            "COMPOSE_PROFILES": ",".join(profiles),
            "DF_DEPLOY_MODE": a.mode,
            "DF_TIER": a.tier,
            "DF_PUBLIC_URL": pub,
            "DF_CALLBACK_URL": callback,
            "DF_ZENS_URL": zens,
            "DF_ZENS_WEB_URL": zens_web,
            "DF_JOBS_EMBEDDED": "true" if a.no_worker else "false",
            "DF_MASTER_KEY": random_key(),
            "DF_BACKUP_KEY": random_key(),
            "DF_PG_OWNER_PASSWORD": secrets.token_hex(24),
            "DF_PG_APP_PASSWORD": secrets.token_hex(24),
        }
        if a.tier == "1" and not a.no_worker:
            vals.update(
                DF_WORKER_MEM_LIMIT="1g",
                DF_WORKER_CPUS="1.0",
                DF_WORKER_CONCURRENCY="1",
            )
        if a.external_pg:
            vals.update(DF_DB_URL=dsn(a.db_url), DF_DB_ADMIN_URL=dsn(a.db_admin_url))
        if a.pairing_code:
            vals["DF_PAIRING_CODE"] = a.pairing_code
        if a.data_dir:
            vals["DF_DATA_HOST_DIR"] = a.data_dir
        if a.domain:
            vals["DF_DOMAIN"] = a.domain
        if a.tier == "3":
            vals["DF_RELAY_INTERNAL_KEY"] = random_key()
        if a.relay_url:
            vals.update(
                DF_RELAY_PUBLIC_URL=a.relay_url,
                DF_RELAY_TLS_CERT_FILE="/etc/df/certs/relay.crt",
                DF_RELAY_TLS_KEY_FILE="/etc/df/certs/relay.key",
            )
        # Reject Compose interpolation and line injection in operator values.
        if any(any(c in value for c in "\r\n\0$") for value in vals.values()):
            raise ValueError("变量不能含换行、NUL 或 Compose 插值字符")
        output_once(a.output, render(vals))
    except (ValueError, OSError, EOFError) as exc:
        # Do not echo arbitrary OS error or operator-supplied values (may contain credentials).
        print(
            str(exc)
            if isinstance(exc, ValueError)
            else "初始化失败；文件不存在、权限不足或配置已存在",
            file=__import__("sys").stderr,
        )
        return 1
    print("配置已生成（权限 600）；生成的密钥与口令不会显示。")
    print("请离线保存 DF_MASTER_KEY、DF_BACKUP_KEY，与备份分开。")
    print(
        "下一步：构建/加载已验证镜像，再运行 "
        "docker compose -f deploy/docker-compose.yml up -d --wait。"
    )
    print("主程序侧按《14》§4 生成配对码与允许的范围；配对成功后删除配对码。")
    if pub.startswith("http://"):
        print("警告：HTTP 仅限单租户内网试用，生产须 HTTPS。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
