"""样例主程序桩(17 §5.1):按《03》实现扩展会调用的主程序接口,并能作为调用方主动调扩展。

进程内用法:`ZensStub(...)` + `stub.load(default_seed())`,再 `stub.handle(Request.build(...))`;
独立运行:`python -m tests.stubs.zens_stub --api-port 8790 --control-port 8791`(见 README)。
桩只存在于 `server/tests/` 下,不得进入生产装配路径(17 §5.3,由架构守卫 `test-facility` 检查)。
"""

from tests.stubs.zens_stub.app import StubConfig, ZensStub
from tests.stubs.zens_stub.http import Request, Response
from tests.stubs.zens_stub.seeds import default_seed, ids

__all__ = ["Request", "Response", "StubConfig", "ZensStub", "default_seed", "ids"]
