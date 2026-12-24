"""Admin-only bridge. No shared configuration files between the operations and dashboard services."""
import os

from fastapi import HTTPException
import httpx

from .agent_config import MAX_TURN_SECONDS
from .public_transport import public_authority


async def forward(action="", body=None):
    url = os.environ.get("FINANCEDB_AGENT_ADMIN_URL", "http://127.0.0.1:8774").strip().rstrip("/")
    token = os.environ.get("FINANCEDB_AGENT_ADMIN_TOKEN", "").strip()
    if len(token) < 32 or not token.isascii() or not token.isprintable():
        raise HTTPException(503, "请在运营服务配置行情助手的内部管理令牌")
    if action and action not in {"save", "publish", "rollback", "test", "preview"}:
        raise HTTPException(404, "操作不存在")
    if body is not None and len(body) > 131072:
        raise HTTPException(413, "配置内容过长")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    try:
        public_authority(url, preview=True)  # plaintext only on loopback
        timeout = MAX_TURN_SECONDS + 10 if action in {"test", "preview"} else 6
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            response = await client.request("POST" if action else "GET",
                url + "/internal/agent" + ("/" + action if action else ""), headers=headers, content=body)
            result = response.json()
        if not isinstance(result, dict):
            raise ValueError
        if response.status_code == 200:
            return result
        if response.status_code in (403, 404, 409, 422, 429, 502) and isinstance(result.get("detail"), str):
            raise HTTPException(response.status_code, result["detail"])
    except (httpx.HTTPError, ValueError):
        pass
    raise HTTPException(503, "暂时无法连接行情助手，请检查助手服务和管理地址")
