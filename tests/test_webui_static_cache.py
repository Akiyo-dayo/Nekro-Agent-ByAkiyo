"""WebUI 静态文件的缓存头：入口页每次回源确认，带哈希的资源长期缓存

换版后浏览器若沿用缓存里的旧入口页，引用的仍是旧版脚本，新功能的按钮点了没反应。
"""

from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from nekro_agent.routers.webui_static import (
    HASHED_ASSET_CACHE_CONTROL,
    REVALIDATE_CACHE_CONTROL,
    WebUIStaticFiles,
)


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    (tmp_path / "index.html").write_text("<html>new</html>", encoding="utf-8")
    (tmp_path / "favicon.ico").write_bytes(b"\x00\x01")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index-AbC123.js").write_text("console.log(1)", encoding="utf-8")
    nested = tmp_path / "docs" / "assets"
    nested.mkdir(parents=True)
    (nested / "page.js").write_text("x", encoding="utf-8")
    app = Starlette(routes=[Mount("/webui", WebUIStaticFiles(directory=str(tmp_path), html=True), name="webui")])
    return TestClient(app)


def test_entry_page_must_revalidate(client: TestClient) -> None:
    for path in ("/webui/", "/webui/index.html"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == REVALIDATE_CACHE_CONTROL


def test_not_modified_entry_page_keeps_header(client: TestClient) -> None:
    etag = client.get("/webui/").headers["etag"]
    response = client.get("/webui/", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.headers["cache-control"] == REVALIDATE_CACHE_CONTROL


def test_hashed_assets_are_cached_long(client: TestClient) -> None:
    response = client.get("/webui/assets/index-AbC123.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == HASHED_ASSET_CACHE_CONTROL


def test_unhashed_files_must_revalidate(client: TestClient) -> None:
    assert client.get("/webui/favicon.ico").headers["cache-control"] == REVALIDATE_CACHE_CONTROL
    # 只有顶层 assets/ 是构建产物的哈希目录
    assert client.get("/webui/docs/assets/page.js").headers["cache-control"] == REVALIDATE_CACHE_CONTROL


def test_missing_files_still_404(client: TestClient) -> None:
    assert client.get("/webui/missing.js").status_code == 404
