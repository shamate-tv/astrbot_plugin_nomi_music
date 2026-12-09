"""一起听的**写操作**（点歌/切歌）单独成一层。

为什么单独拆出来：
    这部分是"跟服务端博弈"的逻辑（列表必须真变、版本要带全、GOTO 会被丢弃、
    生效是异步的），历史上改一轮错一轮，混在 main.py 里很难看清边界。
    这里把「读状态 → 推列表（带重试）→ GOTO（带重试）→ 回读校验」固定成四步，
    每一步都往 AstrBot 日志里打一行，出问题直接看日志就能定位。

约定：
    - 只依赖插件实例提供的 _api / _post / _playlist_ids / _song_label / _get_my_uid
      以及房间状态字段，不直接碰网络会话。
    - 日志统一带 [nomi_music] 前缀，走 astrbot.api.logger，和 AstrBot 全局日志同步。
"""

from __future__ import annotations

import asyncio
import json
import time

from astrbot.api import logger

TAG = "[nomi_music]"

# 列表推送后等它出现的上限（秒）
LIST_WAIT = 8.0
# 加歌最多重试几次（服务端会静默丢弃）
LIST_TRIES = 3
# GOTO 最多发几次
GOTO_TRIES = 2


class RoomOps:
    """一起听房间的写操作。"""

    def __init__(self, plugin):
        self.p = plugin

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------
    async def read_state(self) -> dict:
        """读一次房间当前播放记录。"""
        d = await self.p._api(
            "listentogether/sync/playlist/get", roomId=self.p.room_id
        )
        cmd = ((d or {}).get("data") or {}).get("playCommand") or {}
        return {
            "sid": str(cmd.get("targetSongId") or ""),
            "progress": int(cmd.get("progress") or 0),
            "seq": int(cmd.get("clientSeq") or 0),
            "status": cmd.get("playStatus"),
        }

    async def _playlist(self) -> tuple:
        """返回 (歌曲 ID 列表, playlist 原始对象)。"""
        d = await self.p._api(
            "listentogether/sync/playlist/get", roomId=self.p.room_id
        )
        data = (d or {}).get("data") or {}
        return self.p._playlist_ids(data), (data.get("playlist") or {})

    async def phone_is_playing(self) -> bool:
        """房间那台手机是不是真的在播（仅用于日志/文案，不作为闸门）。"""
        first = await self.read_state()
        await asyncio.sleep(1.5)
        second = await self.read_state()
        if second["sid"] != first["sid"]:
            return True
        if second["progress"] > first["progress"]:
            return True
        return str(second.get("status") or "").upper() == "PLAY" and second["progress"] > 0

    # ------------------------------------------------------------------
    # 写：列表
    # ------------------------------------------------------------------
    async def push_list(self, ids: list) -> dict:
        """整份列表推上去，带**完整版本数组**（自己那条 +1，别人照抄）。

        只带自己一条时，服务端会把另一端当「版本缺失」，手机端判定列表作废、
        不采信，之后的 GOTO 一律不执行 —— 这是本地 api-enhanced 打 versionJson 补丁的原因。
        """
        my_uid = await self.p._get_my_uid()
        _, playlist = await self._playlist()
        if not playlist:
            return {}

        vers = playlist.get("version") or []
        if isinstance(vers, dict):
            vers = [vers]
        full = []
        for v in vers:
            uid = str(v.get("userId") or "")
            try:
                ver = int(v.get("version") or 0)
            except (TypeError, ValueError):
                ver = 0
            full.append({"userId": uid, "version": ver + 1 if uid == str(my_uid) else ver})
        if not any(str(x["userId"]) == str(my_uid) for x in full):
            full.append({"userId": str(my_uid), "version": 1})

        joined = ",".join(str(i) for i in ids)
        logger.info(
            f"{TAG} 推送列表：{len(ids)} 首，version={json.dumps(full, ensure_ascii=False)}"
        )
        return await self.p._post(
            "listentogether/sync/list/command",
            roomId=self.p.room_id,
            commandType="ADD",
            versionJson=json.dumps(full, ensure_ascii=False),
            randomList=joined,
            displayList=joined,
        )

    async def ensure_in_list(self, sid: str, ids: list) -> bool:
        """确保目标歌在列表里；不在就追加（带重试 + 回读确认）。"""
        if sid in ids:
            logger.info(f"{TAG} 目标已在歌单（{len(ids)} 首），不动列表")
            return True

        for attempt in range(1, LIST_TRIES + 1):
            push_ids = (ids if attempt == 1 else ids + [sid]) + [sid]
            r = await self.push_list(push_ids)
            code = (r or {}).get("code")
            result = ((r or {}).get("data") or {}).get("result")
            logger.info(
                f"{TAG} 加歌第 {attempt}/{LIST_TRIES} 次：code={code} result={result}"
            )
            if code != 200:
                logger.warning(f"{TAG} 加歌接口失败：{self.p._err(r)}")
                return False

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
    # 写：播放命令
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
        """发 GOTO（带重试），返回最后一次读取到的状态。"""
        state = await self.read_state()
        former = state["sid"]
        seq = state["seq"]
        for attempt in range(1, GOTO_TRIES + 1):
            r = await self.p._post(
                "listentogether/play/command",
                roomId=self.p.room_id,
                commandType="GOTO",
                progress=0,
                playStatus="PLAY",
                formerSongId=former,
                targetSongId=sid,
                clientSeq=seq + 1,
            )
            code = (r or {}).get("code")
            logger.info(
                f"{TAG} GOTO 第 {attempt}/{GOTO_TRIES} 次：former={former} "
                f"seq={seq + 1} → code={code} result={((r or {}).get('data') or {}).get('result')}"
            )
            if code != 200:
                return {"sid": former, "seq": seq, "progress": 0, "moved": False, "error": self.p._err(r)}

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
    # 对外：点歌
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

        if not await self.ensure_in_list(sid, ids):
            return (
                f"《{label}》加不进一起听歌单：网易云回了成功但列表没变，重试 {LIST_TRIES} 次都不行。"
                "这是房间状态被改乱了（短时间反复点歌/改列表），退出一起听重进一次就好。"
            )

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
