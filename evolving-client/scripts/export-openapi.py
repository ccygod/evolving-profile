"""从 API 代码导出 OpenAPI 规范（不连数据库、不联网），供 `npm run generate` 重新生成客户端。

用法（在仓库根目录）：
  env -u EVOLVING_PROFILE_API_DATABASE_URL PYTHONPATH=api <python> evolving-client/scripts/export-openapi.py evolving-client/openapi/evolving-profile-api.json

规范化：新版 pydantic 把二进制上传字段写成 {"type":"string","contentMediaType":"application/octet-stream"}，
openapi-ts 0.88 会把它当成普通字符串（文件上传的类型就错成 string[]）；这里改回 {"type":"string","format":"binary"}。
"""
import json
import sys
from unittest.mock import MagicMock

from evolving_profile_api.api.http import create_app


def normalize(node):
    if isinstance(node, dict):
        if node.get("type") == "string" and node.get("contentMediaType") == "application/octet-stream":
            node.pop("contentMediaType")
            node["format"] = "binary"
        for value in node.values():
            normalize(value)
    elif isinstance(node, list):
        for value in node:
            normalize(value)
    return node


def main(out):
    spec = normalize(create_app(MagicMock(), initialize_memory=False).openapi())
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(spec, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"{len(spec['paths'])} paths -> {out}")


if __name__ == "__main__":
    main(sys.argv[1])
