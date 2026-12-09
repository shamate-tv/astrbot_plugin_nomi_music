"""一起听房间的写操作（点歌/切歌）—— 按 MCP 的原始 HTTP 协议实现。

四步固定流程（每一步都打 AstrBot 日志）：
    1. 读房间状态（原始协议 /sync/playlist/get）
    2. 目标不在歌单 → 追加（列表内容真变，手机端才会重新同步）
    3. 上报 GOTO（/play/command/report，commandInfo）
    4. 回读校验：目标歌出现在 playCommand 里就算成功（异步，最多等 20 秒）

接口字段严格按 zbqbbm/netease-listen-together-mcp 的 VPS-HTTP 文档：
    commandInfo = {commandType, version:[{userId,version}...], anchorSongId,
                   anchorPosition, randomList, displayList}
    playCommand = {commandType, progress, playStatus, formerSongId, targetSongId, clientSeq}
"""

from __future__ import annotations

import asyncio
import json
import time

from astrbot.api import logger

try:  # AstrBot 里按包加载
    from .lt_proto import RawTogether
except ImportError:  # 单独自测
    from lt_proto import RawTogether

TAG = "[nomi_music]"

# 列表推送后等它出现的上限（秒）
LIST_WAIT = 20.0
# 加歌最多重试几次（服务端会静默丢弃）
LIST_TRIES = 3
# GOTO 最多发几次
GOTO_TRIES = 2


class RoomOps:
    """一起听房间的写操作（原始协议）。"""

    def __init__(self, plugin):
        self.p = plugin

    # ------------------------------------------------------------------
    def _raw(self) -> RawTogether:
        return RawTogether(self.p.session, self.p.api_base, self.p._cookie())

    async def read_state(self) -> dict:
        """读一次房间当前播放记录。"""
        data = await self._raw().playlist(self.p.room_id)
        cmd = data.get("playCommand") or {}
        return {
            "sid": str(cmd.get("targetSongId") or ""),
            "progress": int(cmd.get("progress") or 0),
            "seq": int(cmd.get("clientSeq") or 0),
            "status": cmd.get("playStatus"),
        }

    async def _playlist(self) -> tuple:
        """返回 (歌曲 ID 列表, playlist 原始对象)。"""
        data = await self._raw().playlist(self.p.room_id)
        return self.p._playlist_ids(data), (data.get("playlist") or {})

    async def is_stalled(self) -> bool:
        """房间进度是不是停住了（手机只在本机放、没往房间上报）。

        判据：连续三次读取，progress 和 seq 都没变化，且进度不为 0。
        （进度为 0 是刚切歌的正常状态，不算停滞。）
        """
        a = await self.read_state()
        await asyncio.sleep(2.0)
        b = await self.read_state()
        await asyncio.sleep(2.0)
        c = await self.read_state()
        frozen = (
            a["progress"] == b["progress"] == c["progress"]
            and a["seq"] == b["seq"] == c["seq"]
        )
        return frozen and c["progress"] > 0

    async def accept(self, room_id: str, inviter_id: str) -> dict:
        """接受邀请（原始协议）。"""
        r = await self._raw().accept(room_id, inviter_id)
        logger.info(f"{TAG} 原始协议 accept：code={r.get('code')} msg={r.get('message')}")
        return r

    # ------------------------------------------------------------------
    async def add_song(self, sid: str, state: dict, playlist: dict) -> dict:
        """按 MCP 文档的 ADD 语义：一条命令只加目标歌，锚在当前歌之后。

        文档里的字段是 commandInfo={commandType, version, playMode,
        anchorSongId, anchorPosition, randomList, displayList}，
        其中 randomList/displayList 只放**目标歌**，不是整份列表。
        """
        my_uid = await self.p._get_my_uid()
        disp = self.p._playlist_ids({"playlist": playlist})
        cur = state.get("sid") or ""
        try:
            idx = disp.index(cur)
        except ValueError:
            idx = 0

        vers = playlist.get("version") or []
        if isinstance(vers, dict):
            vers = [vers]
        full = []
        for v in vers:
            raw_uid = str(v.get("userId") or "")
            try:
                uid = int(raw_uid)
            except (TypeError, ValueError):
                uid = raw_uid
            try:
                ver = int(v.get("version") or 0)
            except (TypeError, ValueError):
                ver = 0
            full.append(
                {"userId": uid, "version": ver + 1 if str(raw_uid) == str(my_uid) else ver}
            )
        if not any(str(x["userId"]) == str(my_uid) for x in full):
            try:
                full.append({"userId": int(my_uid), "version": 1})
            except (TypeError, ValueError):
                full.append({"userId": my_uid, "version": 1})

        command = {
            "commandType": "ADD",
            "version": full,
            "playMode": playlist.get("playMode") or "ORDER_LOOP",
            "anchorSongId": cur,
            "anchorPosition": idx,
            "randomList": [str(sid)],
            "displayList": [str(sid)],
        }
        logger.info(
            f"{TAG} ADD：目标={sid} 锚点={cur}@{idx} version={json.dumps(full, ensure_ascii=False)}"
        )
        # 走 api-enhanced 封装（它负责加密与 playlistParam 包装）；
        # versionJson 是我们给本地模块打的补丁，用来传完整版本数组。
        return await self.p._post(
            "listentogether/sync/list/command",
            roomId=self.p.room_id,
            commandType="ADD",
            versionJson=json.dumps(full, ensure_ascii=False),
            anchorSongId=cur,
            anchorPosition=idx,
            randomList=str(sid),
            displayList=str(sid),
        )

    async def ensure_in_list(self, sid: str, ids: list) -> bool:
        """确保目标歌在列表里；不在就 ADD（带重试 + 回读确认）。"""
        if sid in ids:
            logger.info(f"{TAG} 目标已在歌单（{len(ids)} 首），不动列表")
            return True

        state = await self.read_state()
        _, playlist = await self._playlist()
        for attempt in range(1, LIST_TRIES + 1):
            r = await self.add_song(sid, state, playlist)
            code = (r or {}).get("code")
            logger.info(f"{TAG} 加歌第 {attempt}/{LIST_TRIES} 次：code={code}")

            deadline = time.time() + LIST_WAIT
            after = []
            while time.time() < deadline:
                await asyncio.sleep(1.5)
                after, _ = await self._playlist()
                if sid in after:
                    logger.info(f"{TAG} 列表确认：第 {attempt} 次后进去了（{len(after)} 首）")
                    return True
            logger.info(
                f"{TAG} 列表确认：第 {attempt} 次后仍未出现（{len(after)} 首，服务端静默丢弃）"
            )
        return False

    # ------------------------------------------------------------------
    async def wait_for_song(self, sid: str, seconds: float = 20.0) -> dict:
        """轮询到目标歌出现在播放记录里，或超时。"""
        first = await self.read_state()
        last = first
        deadline = time.time() + seconds
        while time.time() < deadline:
            await asyncio.sleep(1.0)
            cur = await self.read_state()
            if cur["sid"] == sid:
                moved = cur["progress"] > first["progress"] or cur["seq"] > first["seq"]
                return {**cur, "moved": moved}
            last = cur
        return {**last, "moved": False}

    async def goto(self, sid: str) -> dict:
        """上报 GOTO（带重试），返回最后一次读取到的状态。"""
        state = await self.read_state()
        former, seq = state["sid"], state["seq"]
        for attempt in range(1, GOTO_TRIES + 1):
            command = {
                "commandType": "GOTO",
                "progress": 0,
                "playStatus": "PLAY",
                "formerSongId": former,
                "targetSongId": str(sid),
                "clientSeq": seq + 1,
            }
            r = await self.p._post(
                "listentogether/play/command",
                roomId=self.p.room_id,
                commandType="GOTO",
                progress=0,
                playStatus="PLAY",
                formerSongId=former,
                targetSongId=str(sid),
                clientSeq=seq + 1,
            )
            code = (r or {}).get("code")
            logger.info(
                f"{TAG} GOTO 第 {attempt}/{GOTO_TRIES} 次：former={former} seq={seq + 1} "
                f"→ code={code} result={((r or {}).get('data') or {}).get('result')}"
            )
            if code != 200:
                return {"sid": former, "seq": seq, "progress": 0, "moved": False,
                        "error": f"code={code}"}
            state = await self.wait_for_song(sid, seconds=12.0 if attempt == 1 else 20.0)
            logger.info(
                f"{TAG} GOTO 校验：当前={state['sid']} seq={state['seq']} "
                f"progress={state['progress']} moved={state['moved']}"
            )
            if state["sid"] == sid:
                return state
            fresh = await self.read_state()
            former, seq = fresh["sid"], fresh["seq"]
        return state

    # ------------------------------------------------------------------
    async def play_song(self, sid: str) -> str:
        """把歌加进歌单并切过去，返回给用户看的一句话。"""
        p = self.p
        if not p.in_room or not p.room_id:
            return "当前不在一起听房间，先让对方邀请我。"
        sid = str(sid or "").strip()
        if not sid:
            return "没有有效的歌曲 ID。"
        if not await p._get_my_uid():
            return "读不到自己的网易云账号 ID，无法操作房间（先检查 cookie）。"

        ids, _ = await self._playlist()
        state = await self.read_state()
        label = p._song_label(sid)
        logger.info(
            f"{TAG} 点歌开始：《{label}》({sid}) | 房间={p.room_id} | 列表 {len(ids)} 首"
            f" | 已在列表={sid in ids} | 当前={state['sid']} seq={state['seq']}"
        )

        if sid == state["sid"]:
            return f"现在就在放《{label}》，不用切。"

        if state["progress"] > 0 and await self.is_stalled():
            logger.warning(
                f"{TAG} 房间进度停滞：progress={state['progress']} seq={state['seq']}，命令不会被处理"
            )
            return (
                f"房间的播放进度已经停住不动了（卡在 {state['progress'] // 1000} 秒），"
                "说明手机端只在本机播放、没在房间里同步 —— 这种状态下网易云不会执行切歌。"
                "请退出一起听、重新邀请一次，我进房后再点。"
            )

        # 加歌确认不了也照发 GOTO：ADD 的生效延迟实测能到一分多钟，
        # 光等列表变化会误报失败（歌其实已经进去了）。以最终切没切为准。
        confirmed = await self.ensure_in_list(sid, ids)
        if not confirmed:
            logger.warning(f"{TAG} 列表里还看不到目标，仍尝试发 GOTO（ADD 可能延迟生效）")

        result = await self.goto(sid)
        if result.get("error"):
            return f"切歌失败：{result['error']}"

        if result["sid"] == sid:
            await p._ensure_names([sid])
            p.song_id = sid
            p.play_status = "PLAY"
            p.progress_ms = result["progress"]
            p.progress_at = time.time()
            p.client_seq = result["seq"]
            p._snap_at = time.time()
            p._playlist_key = ()
            if result.get("moved"):
                return f"已切到《{label}》"
            return f"已切到《{label}》，但手机端进度还没开始走（可能那边暂停着，点一下播放就好）。"

        now = result["sid"] or ""
        if now and now != sid:
            extra = "这首歌已经在歌单里了，直接在手机上从歌单里选它更快。" if sid in ids else ""
            return (
                f"切歌命令服务端收下了，但手机端没执行（房间还停在《{p._song_label(now)}》）。"
                f"{extra}确认手机在播还不行，就退出一起听重新邀请。"
            )
        return f"房间记录已经是《{label}》，但手机端没开始播（退出重进一起听再试）。"
