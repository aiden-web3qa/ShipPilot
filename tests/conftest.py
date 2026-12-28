import pytest

from lab.cluster import temporary


@pytest.fixture(scope="session")
def env(tmp_path_factory):
    from lab.runtime import laboratory

    with temporary() as owner, laboratory(owner, tmp_path_factory.mktemp("simulation")) as kit:
        yield kit


@pytest.fixture(scope="session")
def http(env):
    import httpx

    from lab.server import serve

    with serve(env.app) as url, httpx.Client(base_url=url, trust_env=False, timeout=15) as client:
        yield client
