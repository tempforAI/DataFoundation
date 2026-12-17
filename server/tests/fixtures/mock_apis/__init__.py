"""接口模拟服务(17 §5.5)。

`fixture.AuthPagingFixture`:认证与分页夹具(06:C-20–C-24);`systems`:三个模拟系统(《10》§5.1)。
"""

from tests.fixtures.mock_apis.fixture import AuthPagingFixture
from tests.fixtures.mock_apis.systems import (
    SYSTEMS,
    EamSystem,
    ErpSystem,
    MesSystem,
    MockSystem,
    build,
)

__all__ = [
    "SYSTEMS",
    "AuthPagingFixture",
    "EamSystem",
    "ErpSystem",
    "MesSystem",
    "MockSystem",
    "build",
]
