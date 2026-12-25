"""用假 Docker 验证 L2 闸门的测试资源所有权、环境传递与失败清理。"""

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
set -eu
case "$1" in
    ps|network|volume)
        if [[ "${FAKE_QUERY_FAIL:-}" == "$1" ]] ||
            [[ -f "$MOCK_STATE" && "${FAKE_CLEANUP_QUERY_FAIL:-}" == "$1" ]]; then
            exit 9
        fi
        if [[ "${FAKE_EXISTING:-}" == "$1" ]]; then
            printf '%s\n' "preexisting"
        elif [[ "$1" == ps && -f "$MOCK_STATE" ]]; then
            printf '%s\n' "0123456789ab"
        fi
        exit 0
        ;;
    inspect)
        if [[ "${FAKE_FOREIGN_CONTAINER:-}" == 1 ]]; then
            printf '%s\n' "/another/checkout/docker-compose.yml"
        else
            cat "$MOCK_STATE"
        fi
        exit 0
        ;;
    compose)
        shift
        while (( $# )); do
            case "$1" in
                --project-name) project="$2"; shift 2 ;;
                --env-file) shift 2 ;;
                -f) config="$2"; shift 2 ;;
                up)
                    printf 'up %s\n' "$project" >>"$MOCK_LOG"
                    printf '%s' "$config" >"$MOCK_STATE"
                    exit "${FAKE_UP_EXIT:-0}"
                    ;;
                port)
                    printf 'port %s\n' "$2" >>"$MOCK_LOG"
                    case "$2" in
                        meta-pg) port=15432 ;;
                        src-pg16) port=25432 ;;
                        src-pg12) port=35432 ;;
                        src-mysql) port=13306 ;;
                        src-mssql) port=11433 ;;
                        *) exit 9 ;;
                    esac
                    echo "127.0.0.1:$port"
                    exit 0
                    ;;
                down)
                    printf 'down %s\n' "$project" >>"$MOCK_LOG"
                    rm -f "$MOCK_STATE"
                    exit 0
                    ;;
                *) exit 9 ;;
            esac
        done
        ;;
esac
exit 9
"""

FAKE_PYTEST = r"""#!/usr/bin/env bash
set -eu
[[ "$*" == "-q -p no:cacheprovider -m live tests/live" ]]
[[ "$DF_TEST_META_PG_URL" == postgresql://df_test:*@127.0.0.1:15432/df_test ]]
[[ "$DF_TEST_SRC_PG16_URL" == postgresql://df_test:*@127.0.0.1:25432/df_test ]]
[[ "$DF_TEST_SRC_PG12_URL" == postgresql://df_test:*@127.0.0.1:35432/df_test ]]
[[ "$DF_TEST_SRC_MYSQL_URL" == mysql://df_test:*@127.0.0.1:13306/df_test ]]
[[ "$DF_TEST_SRC_MSSQL_URL" == mssql://sa:*@127.0.0.1:11433/master ]]
[[ -f "$DF_TEST_TLS_CA" && -f "$DF_TEST_TLS_WRONG_CA" ]]
[[ "$DF_TEST_TLS_CA" != "$DF_TEST_TLS_WRONG_CA" ]]
printf 'pytest\n' >>"$MOCK_LOG"
echo 'DF-PYTEST-SUMMARY passed=1 failed=0 skipped=0 errors=0 xfailed=0 xpassed=0 gate=1'
"""

GATE_DRIVER = r"""
DF_GATE_SOURCE_ONLY=1 source "$GATE"
MODE=test
prepare
run_l2 all
summary
"""


class TestGateDepsOwnership(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("gate.sh", "test-deps.sh"):
            shutil.copy2(REPO / "scripts" / name, scripts / name)
        deploy = self.root / "deploy"
        deploy.mkdir()
        shutil.copyfile(
            REPO / "deploy" / "docker-compose.test-deps.yml",
            deploy / "docker-compose.test-deps.yml",
        )
        self.user_files = (deploy / ".test-deps.env", deploy / ".test-deps.urls")
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake = fake_bin / "docker"
        fake.write_text(FAKE_DOCKER, encoding="utf-8")
        fake.chmod(0o700)
        venv = self.root / "server" / ".venv" / "bin"
        venv.mkdir(parents=True)
        for name, body in (
            ("python", "#!/usr/bin/env bash\nexit 0\n"),
            ("pytest", FAKE_PYTEST),
        ):
            file = venv / name
            file.write_text(body, encoding="utf-8")
            file.chmod(0o700)
        self.log = self.root / "docker.log"
        self.out = self.root / ".gate-out"
        self.state = self.root / "docker.state"
        self.env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GATE": str(scripts / "gate.sh"),
            "MOCK_LOG": str(self.log),
            "MOCK_STATE": str(self.state),
        }
        for key in (
            "DF_TEST_DEPS_PROJECT",
            "DF_GATE_KEEP_DEPS",
            "FAKE_EXISTING",
            "FAKE_QUERY_FAIL",
            "FAKE_UP_EXIT",
            "FAKE_CLEANUP_QUERY_FAIL",
            "FAKE_FOREIGN_CONTAINER",
        ):
            self.env.pop(key, None)

    def run_gate(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", GATE_DRIVER],
            cwd=self.root,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def dirs(self) -> list[Path]:
        return list(self.out.glob("test-deps.*"))

    def assert_no_docker_changes(self) -> None:
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.dirs(), [])

    def test_partial_start_failure_cleans_new_project(self) -> None:
        done = self.run_gate(FAKE_UP_EXIT="9")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertRegex(calls[0], r"^up df-gate-[0-9a-f]{24}$")
        self.assertEqual(calls[1], calls[0].replace("up ", "down ", 1))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.dirs(), [])

    def test_success_consumes_isolated_urls_and_cleans_only_own_project(self) -> None:
        # 模拟另一轮留下的固定名称文件:本轮不得读取、覆写或删除。
        for file in self.user_files:
            file.write_text("preexisting", encoding="utf-8")
        done = self.run_gate()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 8)
        self.assertEqual(calls[-2], "pytest")
        self.assertRegex(calls[0], r"^up df-gate-[0-9a-f]{24}$")
        self.assertEqual(calls[-1], calls[0].replace("up ", "down ", 1))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.dirs(), [])
        for file in self.user_files:
            self.assertEqual(file.read_text(encoding="utf-8"), "preexisting")

    def test_existing_resource_rejects_before_starting(self) -> None:
        for resource in ("ps", "network", "volume"):
            with self.subTest(resource=resource):
                done = self.run_gate(FAKE_EXISTING=resource)
                self.assertNotEqual(done.returncode, 0)
                self.assert_no_docker_changes()

    def test_query_failure_rejects_before_starting(self) -> None:
        for resource in ("ps", "network", "volume"):
            with self.subTest(resource=resource):
                done = self.run_gate(FAKE_QUERY_FAIL=resource)
                self.assertNotEqual(done.returncode, 0)
                self.assert_no_docker_changes()

    def test_explicit_project_is_not_taken_over(self) -> None:
        done = self.run_gate(DF_TEST_DEPS_PROJECT="manually-started")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("请 unset", done.stdout)
        self.assert_no_docker_changes()

    def test_keep_deps_retains_new_private_directory_and_prints_cleanup(self) -> None:
        done = self.run_gate(DF_GATE_KEEP_DEPS="1")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(any(call.startswith("down ") for call in self.calls()))
        project_dir = self.dirs()[0]
        self.assertEqual(stat.S_IMODE(project_dir.stat().st_mode), 0o700)
        for name in (".test-deps.env", ".test-deps.urls"):
            file = project_dir / "deploy" / name
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertIn("人工核对后清理命令", done.stdout)
        self.assertIn(str(project_dir), done.stdout)
        self.assertNotIn("postgresql://", done.stdout)

    def test_keep_deps_retains_partial_start(self) -> None:
        done = self.run_gate(DF_GATE_KEEP_DEPS="1", FAKE_UP_EXIT="9")
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(any(call.startswith("down ") for call in self.calls()))
        self.assertTrue(self.state.exists())
        self.assertEqual(len(self.dirs()), 1)
        self.assertIn("人工核对后清理命令", done.stdout)

    def test_uncertain_cleanup_ownership_keeps_resources(self) -> None:
        done = self.run_gate(FAKE_FOREIGN_CONTAINER="1")
        self.assertIn("不能证明测试依赖仍归本轮所有", done.stdout)
        self.assertNotIn("人工核对后清理命令", done.stdout)
        self.assertFalse(any(call.startswith("down ") for call in self.calls()))
        self.assertTrue(self.state.exists())
        self.assertEqual(len(self.dirs()), 1)

    def test_cleanup_query_failure_keeps_resources(self) -> None:
        done = self.run_gate(FAKE_CLEANUP_QUERY_FAIL="network")
        self.assertIn("不能证明测试依赖仍归本轮所有", done.stdout)
        self.assertFalse(any(call.startswith("down ") for call in self.calls()))
        self.assertTrue(self.state.exists())
        self.assertEqual(len(self.dirs()), 1)


if __name__ == "__main__":
    unittest.main()
