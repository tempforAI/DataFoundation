"""元数据库集成用例的夹具(P1-03):库与账号见 `tests/support/metadb.py`。"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from datafoundation.store import migrate
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run

_CLUSTERS: dict[str, MetaCluster] = {}
APP_VERSION = "0.1.0-test"


@pytest.fixture
def meta_cluster(live_dsn: Callable[[str], str]) -> MetaCluster:
    dsn = live_dsn("meta")
    if dsn not in _CLUSTERS:
        _CLUSTERS[dsn] = MetaCluster(dsn)
    return _CLUSTERS[dsn]


@pytest.fixture(params=["superuser_owner", "non_superuser_owner"])
def empty_db(request: pytest.FixtureRequest, meta_cluster: MetaCluster) -> Iterator[MetaDb]:
    """空库,两种属主各跑一遍(COMMON:迁移测试覆盖超级用户与非超级用户 df_owner)。"""
    owner = meta_cluster.superuser if request.param == "superuser_owner" else NS_OWNER
    with meta_cluster.database(owner) as db:
        yield db


@pytest.fixture
def ns_empty_db(meta_cluster: MetaCluster) -> Iterator[MetaDb]:
    with meta_cluster.database(NS_OWNER) as db:
        yield db


@pytest.fixture
def migrated_db(meta_cluster: MetaCluster) -> Iterator[MetaDb]:
    """已执行全部基线迁移的库(非超级用户属主,即最严格的形态)。"""
    with meta_cluster.database(NS_OWNER) as db:
        run(migrate.migrate(db.owner_secret, APP_VERSION))
        yield db
