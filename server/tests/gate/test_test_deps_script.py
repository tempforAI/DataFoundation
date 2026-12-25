"""不用真实 Docker,验证测试依赖脚本不会向闸门发布无效连接串。"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

FAKE_DOCKER = r"""#!/usr/bin/env bash
while (( $# )); do
    case "$1" in
        up|down) exit 0 ;;
        port)
            if [[ "$2" == "${FAKE_PORT_SERVICE:-}" ]]; then
                if [[ "${FAKE_PORT_EXIT:-0}" != 0 ]]; then
                    exit "$FAKE_PORT_EXIT"
                fi
                printf '%s\n' "${FAKE_PORT_VALUE:-}"
                exit 0
            fi
            case "$2" in
                meta-pg) echo "127.0.0.1:15432" ;;
                src-pg16) echo "127.0.0.1:25432" ;;
                src-pg12) echo "127.0.0.1:35432" ;;
                src-mysql) echo "127.0.0.1:13306" ;;
                src-mssql) echo "127.0.0.1:11433" ;;
                *) exit 9 ;;
            esac
            exit 0 ;;
    esac
    shift
done
exit 9
"""


class TestTestDepsScript(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        shutil.copyfile(REPO / "scripts" / "test-deps.sh", scripts / "test-deps.sh")
        (self.root / "deploy").mkdir()
        self.urls = self.root / "deploy" / ".test-deps.urls"
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake = fake_bin / "docker"
        fake.write_text(FAKE_DOCKER, encoding="utf-8")
        fake.chmod(0o700)
        self.env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
        for key in ("FAKE_PORT_SERVICE", "FAKE_PORT_EXIT", "FAKE_PORT_VALUE"):
            self.env.pop(key, None)

    def run_script(self, action: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.root / "scripts" / "test-deps.sh"), action],
            cwd=self.root,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_no_urls(self, done: subprocess.CompletedProcess[str]) -> None:
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("已就绪", done.stdout)
        self.assertFalse(self.urls.exists())
        self.assertNotEqual(self.run_script("env").returncode, 0)

    def test_port_command_failure_fails_up(self) -> None:
        # 最后一个端口失败:前四条 URL 也不得发布。
        done = self.run_script("up", FAKE_PORT_SERVICE="src-mssql", FAKE_PORT_EXIT="9")
        self.assert_no_urls(done)

    def test_invalid_mapping_fails_up(self) -> None:
        for value in (
            "",
            "127.0.0.1:0",
            "127.0.0.1:65536",
            "127.0.0.1:x",
            "0.0.0.0:5432",
        ):
            with self.subTest(value=value):
                done = self.run_script("up", FAKE_PORT_SERVICE="src-pg16", FAKE_PORT_VALUE=value)
                self.assert_no_urls(done)

    def test_success_publishes_all_ports_with_private_permissions(self) -> None:
        done = self.run_script("up")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("已就绪", done.stdout)
        self.assertEqual(stat.S_IMODE(self.urls.stat().st_mode), 0o600)
        entries = self.urls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(entries), 7)
        for line, port in zip(entries[:5], (15432, 25432, 35432, 13306, 11433), strict=True):
            self.assertIn(f"@127.0.0.1:{port}/", line)
        self.assertEqual(self.run_script("env").returncode, 0)
        tls = self.root / "deploy" / ".test-deps-tls"
        self.assertEqual(stat.S_IMODE(tls.stat().st_mode), 0o700)
        self.assertEqual(
            set(p.name for p in tls.iterdir()),
            {".owner", "ca.pem", "wrong-ca.pem", "server.crt", "server.key"},
        )
        for path in tls.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(
            entries[5:],
            [
                f"export DF_TEST_TLS_CA={tls}/ca.pem",
                f"export DF_TEST_TLS_WRONG_CA={tls}/wrong-ca.pem",
            ],
        )
        for ca, expected in (("ca.pem", True), ("wrong-ca.pem", False)):
            verified = subprocess.run(
                [
                    "openssl",
                    "verify",
                    "-verify_hostname",
                    "df-source.test.invalid",
                    "-CAfile",
                    str(tls / ca),
                    str(tls / "server.crt"),
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(verified.returncode == 0, expected)
        self.assertNotEqual(
            self.run_script("down", DF_TEST_DEPS_PROJECT="foreign-project").returncode,
            0,
        )
        self.assertTrue(tls.exists())
        self.assertEqual(self.run_script("down").returncode, 0)
        self.assertFalse(tls.exists())
        self.assertFalse(self.urls.exists())

    def test_failed_restart_removes_old_urls(self) -> None:
        self.assertEqual(self.run_script("up").returncode, 0)
        self.assertTrue(self.urls.exists())
        self.assert_no_urls(self.run_script("up", FAKE_PORT_SERVICE="meta-pg", FAKE_PORT_EXIT="9"))


if __name__ == "__main__":
    unittest.main()
