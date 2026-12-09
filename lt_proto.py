"""一起听**原始协议**客户端（字段按 zbqbbm/netease-listen-together-mcp 的 VPS-HTTP 方案）。

为什么不直接打 music.163.com：
    这套接口要 eapi 加密，裸表单会被拒（返回非 JSON）。所以走本地 api-enhanced 的
    `/lt/raw` 转发路由：字段原样透传，加密/签名由 api-enhanced 的 request 层负责。

    这样既能用 MCP 文档里的 `commandInfo` + 完整 version 数组，
    又不被 api-enhanced 那几个封装模块的字段限制（它们用的是 playlistParam + 单条 version）。

请求统一 POST {base}/lt/raw：
    path     : /api/listen/together/...
    dataJson : 该接口要的表单，JSON 字符串
    cookie   : 账号 cookie
"""

from __future__ import annotations

import json

import aiohttp

from astrbot.api import logger

TAG = "[nomi_music]"

ACCEPT = "/api/listen/together/play/invitation/accept"
PLAYLIST = "/api/listen/together/sync/playlist/get"
LIST_CMD = "/api/listen/together/sync/list/command/report"
PLAY_CMD = "/api/listen/together/play/command/report"


class RawTogether:
    """一起听原始协议客户端（经本地转发路由）。"""

    def __init__(self, session: aiohttp.ClientSession, base_url: str, cookie: str):
        self.session = session
        self.base = base_url.rstrip("/")
        self.cookie = cookie

    async def call(self, path: str, data: dict, *, timeout: float = 20.0) -> dict:
        url = f"{self.base}/lt/raw"
        form = {
            "path": path,
            "dataJson": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            "cookie": self.cookie,
        }
        try:
            async with self.session.post(
                url, data=form, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as resp:
                body = await resp.json(content_type=None)
            if not isinstance(body, dict):
                raise ValueError(f"返回不是 JSON：{str(body)[:80]}")
            if body.get("code") != 200:
                logger.warning(
                    f"{TAG} {path.split('/')[-1]} 返回 code={body.get('code')} msg={body.get('message')}"
                )
            return body
        except Exception as e:  # noqa: BLE001
            logger.warning(f"{TAG} 原始协议调用 {path} 失败: {e}")
            return {}

    # ------------------------------------------------------------------
    async def accept(self, room_id: str, inviter_id: str) -> dict:
        # refer 必带：缺了它服务端会回 200 但不会真的把账号放进房间
        return await self.call(
            ACCEPT,
            {"refer": "inbox_invite", "roomId": str(room_id), "inviterId": str(inviter_id)},
        )

    async def playlist(self, room_id: str) -> dict:
        d = await self.call(PLAYLIST, {"roomId": str(room_id)})
        return d.get("data") or {}

    async def list_command(self, room_id: str, command: dict) -> dict:
        """上报列表命令。字段名是 `playlistParam`（不是 commandInfo），值是 JSON 字符串。"""
        return await self.call(
            LIST_CMD,
            {"roomId": str(room_id), "playlistParam": json.dumps(command, ensure_ascii=False)},
        )

    async def play_command(self, room_id: str, command: dict) -> dict:
        """上报播放命令，字段名是 `commandInfo`。"""
        return await self.call(
            PLAY_CMD,
            {"roomId": str(room_id), "commandInfo": json.dumps(command, ensure_ascii=False)},
        )
