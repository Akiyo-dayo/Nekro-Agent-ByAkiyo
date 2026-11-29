"""WebUI 静态文件：按文件种类给缓存头

前端构建产物里只有 `assets/` 下的文件名带内容哈希，换版后名字一定变，可以让浏览器长期缓存；
入口页 `index.html` 和其它不带哈希的文件（图标、robots.txt）名字永远不变。不给缓存头时浏览器按
Last-Modified 启发式缓存，升级之后还会拿旧的入口页，引用的仍是旧版脚本，新功能的按钮点了没反应。
这些文件一律 `no-cache`：每次都带 ETag 回源确认，没变只回 304，开销很小。
"""

import os
from typing import Union

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

HASHED_ASSETS_DIR = "assets"
HASHED_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
REVALIDATE_CACHE_CONTROL = "no-cache"


class WebUIStaticFiles(StaticFiles):
    """`/webui` 挂载用的静态文件服务：带哈希的资源长期缓存，其余每次回源确认"""

    def file_response(
        self,
        full_path: Union[str, "os.PathLike[str]"],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = self._cache_control_for(full_path)
        return response

    def _cache_control_for(self, full_path: Union[str, "os.PathLike[str]"]) -> str:
        if self.directory is not None:
            relative = os.path.relpath(os.fspath(full_path), os.fspath(self.directory))
            parts = relative.replace("\\", "/").split("/")
            if len(parts) > 1 and parts[0] == HASHED_ASSETS_DIR:
                return HASHED_ASSET_CACHE_CONTROL
        return REVALIDATE_CACHE_CONTROL
