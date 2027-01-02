import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

pytest.register_assert_rewrite("rule_loading")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The time in the SDK, which passes when the test says so."""
    from rule_loading import use_clock

    return use_clock(monkeypatch)


@pytest.fixture(params=["sync", "async", "async cache"])
def calls(request: pytest.FixtureRequest) -> Iterator[Any]:
    """A way to call each of the two managers. A test that takes it runs on both, and on the async
    one also with a cache that has to be awaited."""
    from rule_loading import AsyncCacheCalls, AsyncCalls, SyncCalls

    made = {"sync": SyncCalls, "async": AsyncCalls, "async cache": AsyncCacheCalls}[request.param]()
    yield made
    made.close()


@pytest.fixture
def api_server() -> Iterator[Any]:
    from rule_loading import ApiServer

    server = ApiServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()
