"""诺米一起听 —— 让 bot 进入网易云音乐「一起听」房间，和对方听同一首歌。

核心能力：
    1. 自动接受「一起听」邀请，进入对方的房间；
    2. 读出房间当前播放的歌曲、播放进度，并定位到当前唱的歌词；
    3. 把这些真实数据通过 LLM 工具交给大模型，让 bot 能"陪聊"；
    4. 换歌时主动发一条消息（可配置关掉）；
    5. 在房间里点歌 / 切下一首 / 退出房间，并定期发心跳保持房间连接。

依赖：
    需要一个可访问的网易云音乐 API 服务（本项目适配 api-enhanced / NeteaseCloudMusicApi
    兼容实现），并为其配置一个已登录的网易云账号 cookie。详见 README。

作者声明：
    「一起听」相关接口的调用思路参考了 zbqbbm/netease-listen-together-mcp 的
    VPS-HTTP 方案，API 服务使用 neteasecloudmusicapienhanced/api-enhanced。
    感谢这两个项目。
"""

import asyncio
import json
import os
import re
import time
import urllib.parse
from pathlib import Path

import aiohttp

from astrbot.api import logger
from astrbot.api import web as web_api
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.message.message_event_result import MessageChain

# LRC 歌词行：[mm:ss.xx]歌词内容
LRC_RE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")

# 邀请私信里 nativeUrl 中出现该关键字即认为是一起听邀请
INVITE_KEYWORD = "listenTogether"

# 同一条邀请最多尝试接受几次（失败即判定失效，等新邀请再来）
INVITE_MAX_TRIES = 2
# 两次拉私信的最小间隔（秒），避免 10 秒一刷触发风控
INVITE_POLL_GAP = 20

# 收到 491 后安静多久再自动重试（秒）。实测不是账号级封禁，
# 手动邀请照常能用，所以只做短暂退避，别升级成"封号"处理。
ACCEPT_COOLDOWN = 300

# 注册给 AstrBot 面板用的插件名（目录名）
PLUGIN_NAME = "astrbot_plugin_nomi_music"

# 构建标记：写进启动日志和点歌回复，用来确认"重载后到底跑的是哪份代码"
BUILD = "b-23:46"


@register(
    "astrbot_plugin_nomi_music",
    "shamate-tv",
    "诺米一起听",
    "1.1.2-alpha",
    "https://github.com/shamate-tv/astrbot_plugin_nomi_music",
)
class NomiMusic(Star):
    """一起听插件主体。

    生命周期：
        initialize() 启动后开一个后台协程按 poll_interval 轮询房间状态；
        terminate() 时取消协程并关闭 HTTP 会话。
    """

    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        cfg = config or {}

        # ---- 配置项 ----
        self.api_base = str(cfg.get("api_base") or "http://127.0.0.1:3100").rstrip("/")
        self.cookie_file = self._resolve_cookie_path(cfg.get("cookie_file"))
        self.poll_interval = max(5, int(cfg.get("poll_interval") or 10))
        self.active_poll_interval = max(5, int(cfg.get("active_poll_interval") or 8))
        self.auto_accept = bool(cfg.get("auto_accept", True))
        self.notify = bool(cfg.get("notify_on_song_change", True))
        self.notify_umo = str(cfg.get("notify_umo") or "")
        self.heartbeat = bool(cfg.get("heartbeat", True))
        self.heartbeat_interval = max(15, int(cfg.get("heartbeat_interval") or 30))

        # ---- 运行时状态 ----
        self.session = None  # aiohttp 会话
        self._task = None  # 后台轮询任务
        self._cookie_cache = ("", 0.0)
        self._my_uid = ""  # 自身账号 ID，用于过滤发给自己的私信
        self._nickname = ""  # 自身账号昵称（查到就缓存，给工具返回用）
        self._uid_at = 0.0

        self.in_room = False  # 是否已在房间里
        self.room_id = None
        self.room_users = []
        self.song_id = None  # 当前歌曲 ID
        self.song = None  # {name, artists, album, duration}
        self.lyric_lines = []  # [(毫秒时间戳, 歌词)]
        self.progress_ms = 0  # 进度快照
        self.progress_at = 0.0  # 快照时间（用于推算实时进度）
        self._prev_progress = -1  # 上一份快照的进度，用来判断"服务端进度有没有在动"
        self._progress_moving = False
        self._snap_at = 0.0  # 最近一次成功读到房间状态的时间
        self.play_status = ""
        self.client_seq = 0  # 房间播放命令序号
        self.playlist = []  # 房间歌单里的歌曲 ID
        self.last_umo = ""  # 最近一次交互的会话，用于主动推送
        self._song_cache = {}
        self._lyric_cache = {}
        self._name_cache = {}  # 歌曲 ID -> "歌名 - 歌手"
        self._notified_song = None
        self._playlist_key = ()

        # 邀请去重与限流
        self._invite_seen = {}  # key -> {"at": ts, "tries": n}
        self._invite_poll_at = 0.0
        self._accept_cooldown_until = 0.0  # 被 491 风控后暂停接受邀请的截止时间

        # 心跳与接口健康
        self._hb_at = 0.0
        self._last_ok_at = 0.0
        self._last_error = ""

    # ------------------------------------------------------------------
    # 配置与路径
    # ------------------------------------------------------------------
    def _resolve_cookie_path(self, raw_value) -> str:
        """解析 cookie 文件路径。

        兼容三种写法：
            1. 留空 -> 插件数据目录下的 cookie.txt（默认）；
            2. 相对路径 -> 相对 AstrBot 运行目录；
            3. 绝对路径 -> 原样使用。
        旧配置里可能残留 Linux 容器路径（/AstrBot/data/...），在 Windows 上
        直接读不到；这时优先复用老目录（plugin_data/nomi_music）里已有的
        cookie，免得为了换个路径还要重新登录一次。
        """
        raw = str(raw_value or "").strip()
        default = Path(self._default_cookie_path())
        # default 是 .../plugin_data/astrbot_plugin_nomi_music/cookie.txt，
        # 1.0.x 的老目录是同级目录 plugin_data/nomi_music
        legacy = default.parent.parent / "nomi_music" / "cookie.txt"

        if not raw:
            return str(legacy if legacy.exists() else default)
        if os.name == "nt" and raw.startswith("/"):
            pick = legacy if legacy.exists() else default
            logger.warning(
                f"[nomi_music] 配置里的 cookie_file 是 Linux 路径（{raw}），"
                f"在 Windows 上不可用，已改用 {pick}"
            )
            return str(pick)

        p = Path(raw)
        if not p.is_absolute():
            p = Path.cwd() / p
        return str(p)

    @staticmethod
    def _default_cookie_path() -> str:
        try:
            return str(StarTools.get_data_dir("astrbot_plugin_nomi_music") / "cookie.txt")
        except Exception:
            # AstrBot 之外（单测/导入检查）拿不到数据目录时给个兜底
            return str(
                (Path.cwd() / "data" / "plugin_data" / "astrbot_plugin_nomi_music" / "cookie.txt")
            )

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def initialize(self):
        """插件启用时调用：建会话、起轮询、注册面板接口。"""
        self.session = aiohttp.ClientSession()
        self._register_web_apis()
        self._task = asyncio.create_task(self._loop())
        logger.info(
            f"[nomi_music] 一起听插件已启动（api={self.api_base}，cookie={self.cookie_file}，{BUILD}）"
        )

    async def terminate(self):
        """插件停用时调用：清理协程与会话，避免任务泄漏。"""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self.session:
            await self.session.close()
        logger.info("[nomi_music] 一起听插件已停止")

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def _cookie(self) -> str:
        """读取并缓存网易云账号 cookie（最多缓存 60 秒）。"""
        now = time.time()
        if self._cookie_cache[0] and now - self._cookie_cache[1] < 60:
            return self._cookie_cache[0]
        ck = ""
        try:
            with open(self.cookie_file, encoding="utf-8") as f:
                ck = f.read().strip()
        except Exception as e:
            logger.warning(f"[nomi_music] 读取 cookie 失败（{self.cookie_file}）: {e}")
        self._cookie_cache = (ck, now)
        return ck

    async def _request(self, path: str, params: dict = None, form: dict = None) -> dict:
        """调用网易云 API 服务。

        所有失败都返回空 dict（并记下最后一次错误），绝不抛出，避免拖垮轮询。
        form 为 None 时走 GET，否则走 POST。
        """
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        q = dict(params or {})
        q["cookie"] = self._cookie()
        url = f"{self.api_base}/{path.lstrip('/')}"
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            if form is None:
                async with self.session.get(url, params=q, timeout=timeout) as resp:
                    data = await resp.json(content_type=None)
            else:
                async with self.session.post(
                    url, params=q, data=form, timeout=timeout
                ) as resp:
                    data = await resp.json(content_type=None)
            if not isinstance(data, dict):
                raise ValueError(f"返回不是 JSON 对象：{str(data)[:80]}")
            self._last_ok_at = time.time()
            self._last_error = ""
            return data
        except Exception as e:
            self._last_error = f"{path}: {e}"
            logger.warning(f"[nomi_music] 请求 {path} 失败: {e}")
            return {}

    async def _api(self, path: str, **params) -> dict:
        """GET 版调用。"""
        return await self._request(path, params=params)

    async def _post(self, path: str, **form) -> dict:
        """POST 版调用（一起听的命令类接口都是表单 POST）。"""
        return await self._request(path, form=form)

    async def _get_my_uid(self) -> str:
        """查询自身账号 ID，用于从私信里筛出给自己的消息。缓存 5 分钟。

        没有 cookie 时接口也可能吐出某个账号，这里先要求本地 cookie 里有
        MUSIC_U，避免拿别人的 uid 去匹配私信。
        """
        if self._my_uid and time.time() - self._uid_at < 300:
            return self._my_uid
        if "MUSIC_U=" not in self._cookie():
            logger.warning("[nomi_music] 没有可用的网易云 cookie，跳过账号查询")
            return ""
        d = await self._api("user/account")
        acct = (d or {}).get("account") or {}
        prof = (d or {}).get("profile") or {}
        uid = str(acct.get("id") or "")
        if uid:
            self._my_uid = uid
            self._uid_at = time.time()
            self._nickname = prof.get("nickname") or self._nickname
        return uid

    def _eff_progress_ms(self) -> int:
        """把进度快照按已经过的时间往前推。

        PLAY 时当然要推；STAY 时如果服务端进度确实在动（手机其实已经在放了），
        也继续推，否则歌词会一直卡在第一句。
        """
        p = self.progress_ms
        playing = self.play_status == "PLAY" or (
            self.play_status == "STAY" and self._progress_moving
        )
        if playing and self.progress_at:
            p += int((time.time() - self.progress_at) * 1000)
        if self.song and self.song.get("duration"):
            p = min(p, self.song["duration"] * 1000)
        return p

    def _cur_line(self):
        """返回（当前歌词, 下一句歌词）。"""
        p = self._eff_progress_ms()
        cur = nxt = None
        for ms, txt in self.lyric_lines:
            if ms <= p:
                cur = txt
            elif nxt is None:
                nxt = txt
                break
        return cur, nxt

    @staticmethod
    def _playlist_ids(data: dict) -> list:
        """从 sync/playlist/get 的返回里取出歌曲 ID 列表。

        displayList.result 里的元素历史上出现过两种形态：
        纯 ID（数字/字符串）或 {"songId": ...} 这样的对象，这里都兼容。
        """
        disp = ((data.get("playlist") or {}).get("displayList") or {}).get("result") or []
        out = []
        for x in disp:
            if isinstance(x, dict):
                sid = x.get("songId") or x.get("id") or x.get("songid")
                if sid:
                    out.append(str(sid))
            elif x:
                out.append(str(x))
        return out

    @staticmethod
    def _own_next_version(playlist: dict, my_uid: str) -> int:
        """计算自己这条列表版本号的下一个值。

        一起听的列表同步靠「每个用户持一个 version」，发命令时必须把自己那条
        加一，否则服务端收下 200、对方客户端却当成旧列表不刷新。
        """
        vers = playlist.get("version") or []
        if isinstance(vers, dict):
            vers = [vers]
        for v in vers:
            if str(v.get("userId")) == str(my_uid):
                try:
                    return int(v.get("version") or 0) + 1
                except (TypeError, ValueError):
                    return 1
        return 1

    def _play_status_text(self) -> str:
        """把房间的 playStatus 翻成人话。

        STAY 是真实存在的状态：刚切歌、手机还没真正开始播时服务端会先给 STAY，
        以前一律写成「暂停」，看起来像卡住了。
        """
        s = (self.play_status or "").upper()
        if not s:
            return "待读取"
        return {
            "PLAY": "播放中",
            "PAUSE": "暂停",
            "STAY": "待播放（刚切歌，手机还没开始播）",
        }.get(s, f"未知（{s}）")

    async def _ensure_names(self, sids: list):
        """批量补齐「歌曲 ID -> 歌名 - 歌手」，失败不影响主流程。"""
        missing = [s for s in sids if s and s not in self._name_cache][:10]
        if not missing:
            return
        d = await self._api("song/detail", ids=",".join(missing))
        for s in (d or {}).get("songs") or []:
            sid = str(s.get("id") or "")
            if not sid:
                continue
            artists = "/".join(
                a.get("name", "") for a in (s.get("ar") or s.get("artists") or [])
            )
            name = s.get("name") or "未知歌曲"
            self._name_cache[sid] = f"{name} - {artists}" if artists else name

    def _song_label(self, sid: str) -> str:
        return self._name_cache.get(str(sid)) or f"歌曲 {sid}"

    def _err(self, d) -> str:
        """把接口返回压成一句人话错误，方便直接回给用户。"""
        if isinstance(d, dict) and d.get("code") is not None:
            msg = d.get("message") or d.get("msg") or ""
            return f"code={d.get('code')} {msg}".strip()
        return self._last_error or "接口无返回"

    # ------------------------------------------------------------------
    # 后台轮询
    # ------------------------------------------------------------------
    async def _loop(self):
        """轮询主循环：任何一次异常都不终止循环。"""
        await asyncio.sleep(6)  # 等 AstrBot 起来再干活
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[nomi_music] 轮询异常: {e}")
            # 在房间里刷得更勤一点：切歌后状态变化快，等 10 秒才更新会显得很迟钝
            await asyncio.sleep(
                self.active_poll_interval if self.in_room else self.poll_interval
            )

    async def _tick(self):
        """一轮检查：不在房间就尝试收邀请，在房间里就刷新歌曲。"""
        st = await self._api("listentogether/status")
        # 只有明确 code=200 才算"问到了房间状态"；488/限流/网络错误一律保持现状。
        # 以前只挡了空返回，{"code":488} 这种会被当成"已离房"，把状态清掉。
        if not st or st.get("code") != 200:
            return
        data = st.get("data") or {}

        if not data.get("inRoom"):
            if self.in_room:
                logger.info("[nomi_music] 已离开房间或房间已失效")
            self._reset_room()
            if self.auto_accept:
                await self._try_accept()
            return

        room = data.get("roomInfo") or {}
        rid = room.get("roomId")
        if not rid:
            return
        if rid != self.room_id:
            self.room_id = rid
            self.in_room = True
            self._notified_song = None
            logger.info(f"[nomi_music] 进入房间 {rid}")
        self.room_users = [
            u.get("nickname") or str(u.get("userId"))
            for u in (room.get("roomUsers") or [])
        ]
        await self._refresh_playlist()
        # 刚切歌时服务端会先下发 STAY（手机还没真正开始播）：
        # 连着补读几次，抓到 PLAY 为止，别让「卡一下」持续到下一轮轮询。
        for _ in range(3):
            if self.play_status in ("PLAY", "PAUSE"):
                break
            await asyncio.sleep(1.0)
            await self._refresh_playlist()
        await self._heartbeat()

    def _reset_room(self):
        self.in_room = False
        self.room_id = None
        self.room_users = []
        self.song_id = None
        self.song = None
        self.lyric_lines = []
        self.playlist = []
        self._playlist_key = ()
        self.client_seq = 0
        self._hb_at = 0.0
        self._snap_at = 0.0
        self._progress_moving = False
        self._prev_progress = -1

    async def _snapshot(self, max_age: float = 1.0) -> bool:
        """回答用户前把房间状态刷到足够新。

        工具的返回值原来用的是轮询缓存，用户会看到"歌已经换了但 bot 还在说上一首"。
        这里按需补一次；失败（code 非 200）就隔 0.5 秒再试一次，别把旧值直接答出去。
        """
        if not (self.in_room and self.room_id):
            return False
        if time.time() - self._snap_at < max_age:
            return True
        before = self._snap_at
        await self._refresh_playlist()
        if self._snap_at == before:
            await asyncio.sleep(0.5)
            await self._refresh_playlist()
        return True

    async def _refresh_playlist(self):
        """拉取房间歌单与播放状态，发现换歌则触发一次处理。"""
        pl = await self._api("listentogether/sync/playlist/get", roomId=self.room_id)
        if not pl or pl.get("code") != 200:
            # 只认 code=200：488/限流别当成"房间没播放记录"
            return
        data = pl.get("data") or {}
        if not data:
            return
        cmd = data.get("playCommand") or {}

        sid = str(cmd.get("targetSongId") or "")
        new_progress = int(cmd.get("progress") or 0)
        new_status = str(cmd.get("playStatus") or "")
        # 换歌那一刻进度会归零，不参与"进度在不在动"的判断
        if sid == self.song_id:
            self._progress_moving = new_progress > self.progress_ms
        else:
            self._progress_moving = False
        self._prev_progress = self.progress_ms
        self.progress_ms = new_progress
        self.progress_at = time.time()
        self.play_status = new_status
        self.client_seq = int(cmd.get("clientSeq") or 0)
        self._snap_at = time.time()

        disp = self._playlist_ids(data)
        key = tuple(disp)
        if key != self._playlist_key:
            self._playlist_key = key
            self.playlist = disp
            # 歌单变化时批量补歌名，供 music_room 展示
            await self._ensure_names(disp[:10])

        if not sid:
            return
        if sid != self.song_id:
            self.song_id = sid
            await self._load_song(sid)
            await self._on_song_change()

    async def _load_song(self, sid: str):
        """拉取歌曲详情与歌词（按歌曲 ID 缓存，避免重复请求）。"""
        info = self._song_cache.get(sid)
        if not info:
            d = await self._api("song/detail", ids=sid)
            songs = (d or {}).get("songs") or []
            s = songs[0] if songs else {}
            info = {
                "name": s.get("name") or "未知歌曲",
                "artists": "/".join(
                    a.get("name", "") for a in (s.get("ar") or s.get("artists") or [])
                ),
                "album": ((s.get("al") or s.get("album")) or {}).get("name") or "",
                "duration": int((s.get("dt") or s.get("duration") or 0) / 1000),
            }
            self._song_cache[sid] = info
        self.song = info
        self._name_cache.setdefault(
            sid,
            f"{info['name']} - {info['artists']}" if info["artists"] else info["name"],
        )

        lines = self._lyric_cache.get(sid)
        if lines is None:
            d2 = await self._api("lyric", id=sid)
            raw = ((d2.get("lrc") or {}).get("lyric")) or ""
            lines = []
            for ln in raw.splitlines():
                m = LRC_RE.match(ln)
                if not m:
                    continue
                # [mm:ss.xx] -> 毫秒
                t = int(m.group(1)) * 60000 + int(float(m.group(2)) * 1000)
                txt = m.group(3).strip()
                if txt:
                    lines.append((t, txt))
            self._lyric_cache[sid] = lines
        self.lyric_lines = lines

    async def _on_song_change(self):
        """换歌回调：第一次进房间只记录，之后换歌才发通知。"""
        if not self.notify or not self.song:
            return
        if self._notified_song is None:
            self._notified_song = self.song_id
            return
        self._notified_song = self.song_id
        s = self.song
        await self._send(f"🎵 换歌了：**{s['name']}** — {s['artists']}")

    async def _heartbeat(self):
        """定期上报自己的播放位置，让房间把 bot 当成还活着的参与者。"""
        if not (self.heartbeat and self.in_room and self.room_id and self.song_id):
            return
        now = time.time()
        if now - self._hb_at < self.heartbeat_interval:
            return
        self._hb_at = now
        progress = self._eff_progress_ms()
        # 歌已经播完但状态还没变时，进度别无限往前跑
        if self.song and self.song.get("duration"):
            progress = min(progress, self.song["duration"] * 1000)
        await self._post(
            "listentogether/heatbeat",
            roomId=self.room_id,
            songId=self.song_id,
            playStatus=self.play_status or "PLAY",
            progress=progress,
        )

    # ------------------------------------------------------------------
    # 邀请处理
    # ------------------------------------------------------------------
    async def _find_invite(self):
        """从私信里找一起听邀请。

        邀请不是通过「一起听状态」接口下发的，而是作为一条私信到达收件箱，
        房间号与邀请人 ID 编码在该私信的 generalMsg.nativeUrl 里。

        Returns:
            (room_id, inviter_id, inviter_name, dedupe_key)，找不到返回 None。
        """
        my_id = await self._get_my_uid()
        if not my_id:
            return None
        d = await self._api("msg/private", limit=5)
        for m in (d or {}).get("msgs") or []:
            u = m.get("user") or {}
            if str(u.get("toUserId")) != my_id:
                continue  # 只看发给自己的私信
            try:
                # lastMsg 是「JSON 里套 JSON」：外层 {msgId, msg}，内层才是真正的消息体
                outer = json.loads(u.get("lastMsg") or "{}")
                inner = json.loads(outer.get("msg") or "{}")
            except Exception:
                continue
            gm = inner.get("generalMsg") or {}
            nu = urllib.parse.unquote(gm.get("nativeUrl") or "")
            if INVITE_KEYWORD not in nu:
                continue
            # nativeUrl 形如 orpheus://...?roomId=xxx&inviterId=yyy&inviterName=zzz
            q = urllib.parse.parse_qs(
                urllib.parse.urlparse(nu.split("url1=")[-1].split("&url2=")[0]).query
            )
            rid = (q.get("roomId") or [None])[0]
            iid = (q.get("inviterId") or [None])[0]
            iname = (q.get("inviterName") or [""])[0]
            if rid and iid:
                key = f"{outer.get('msgId') or ''}:{rid}:{iid}"
                return rid, iid, iname, key
        return None

    def _invite_allowed(self, key: str) -> bool:
        """同一条邀请限流：试够次数就判定失效，等新邀请（新 msgId）再来。

        注意：过期的邀请会一直躺在收件箱里，不能靠 TTL 反复重试，
        否则每 10 分钟又会去撞一次 488。
        """
        now = time.time()
        # 顺手清掉太老的记录（只用于回收内存，不影响判定）
        for k in [k for k, v in self._invite_seen.items() if now - v["at"] > 3600]:
            self._invite_seen.pop(k, None)

        rec = self._invite_seen.get(key)
        if not rec:
            self._invite_seen[key] = {"at": now, "tries": 1}
            return True
        if rec["tries"] >= INVITE_MAX_TRIES:
            return False
        rec["at"] = now
        rec["tries"] += 1
        return True

    async def _try_accept(self, force: bool = False) -> str:
        """找到邀请并接受，返回给用户看的提示语。

        force=True 时跳过节流（手动 /一起听 用），自动轮询走节流。
        """
        now = time.time()
        if now < self._accept_cooldown_until and not force:
            # 只有自动轮询才退避；手动 /一起听 一律照常尝试
            return ""
        if not force and now - self._invite_poll_at < INVITE_POLL_GAP:
            return ""
        self._invite_poll_at = now

        inv = await self._find_invite()
        if not inv:
            return ""
        rid, iid, iname, key = inv
        if not self._invite_allowed(key):
            return ""

        # 先问一句「房间还在不在」：过期邀请直接判死，省掉一次注定失败的 accept。
        # 接口异常（返回空）时不拦，继续按老路走下去。
        chk = await self._api("listentogether/room/check", roomId=rid)
        info = (chk or {}).get("data") or {}
        if info.get("joinable") is False:
            self._invite_seen[key] = {"at": time.time(), "tries": INVITE_MAX_TRIES}
            status = info.get("status") or "EXPIRED"
            if status == "FULL":
                # FULL = 房间里已经满员（通常就是自己已经在里面），不是邀请失效
                logger.info(f"[nomi_music] 房间已满（{status}），可能已经在房间里了")
                return "房间已经满了（可能我已经在里面了），直接用 /听歌状态 看看。"
            logger.info(f"[nomi_music] 邀请已失效（{status}），跳过 {rid}")
            return "这条一起听邀请已经失效了，让对方重新邀请一次吧。"

        self.room_id = rid
        r = await self._post("listentogether/accept", roomId=rid, inviterId=iid)
        code = (r or {}).get("code")
        if code == 200:
            self.in_room = True
            self._notified_song = None
            logger.info(f"[nomi_music] 已接受 {iname}({iid}) 的邀请，房间 {rid}")
            return f"已进入 {iname} 的一起听房间"
        if code == 491:
            # 实测不是账号级封禁（手动邀请照常可用），只做短暂退避：
            # 自动轮询 5 分钟内不再尝试，手动 /一起听 不受影响。
            self._accept_cooldown_until = time.time() + ACCEPT_COOLDOWN
            logger.warning(
                "[nomi_music] 接受邀请返回 491，自动重试暂停 %d 分钟"
                % (ACCEPT_COOLDOWN // 60)
            )
            return (
                "这次接受邀请被拒了（491）。可以自己手动点一下进房间，"
                f"或者我 {ACCEPT_COOLDOWN // 60} 分钟后再自动试。"
            )
        logger.warning(f"[nomi_music] 接受邀请失败: {r or self._last_error}")
        return ""

    # ------------------------------------------------------------------
    # 房间写入（点歌 / 下一首 / 离开）
    # ------------------------------------------------------------------
    async def _play_song(self, sid: str) -> str:
        """把一首歌加进房间歌单并切过去。

        顺序（照 VPS-HTTP 方案）：
            1. 先读一次房间状态，拿到当前歌、clientSeq、歌单和版本号；
            2. 目标不在歌单里就发 ADD（自己那条 version 必须 +1）；
            3. 等 2 秒让对方客户端同步列表，再发 GOTO 切歌。
        任何一步失败都把原因说清楚，不假装成功。
        """
        if not self.in_room or not self.room_id:
            return "当前不在一起听房间，先让对方邀请我。"
        sid = str(sid or "").strip()
        if not sid:
            return "没有有效的歌曲 ID。"

        my_uid = await self._get_my_uid()
        if not my_uid:
            return "读不到自己的网易云账号 ID，无法操作房间（先检查 cookie）。"

        st = await self._api("listentogether/sync/playlist/get", roomId=self.room_id)
        data = (st or {}).get("data") or {}
        if not data:
            return f"读不到房间歌单，操作取消（{self._err(st)}）。"

        cmd = data.get("playCommand") or {}
        former = str(cmd.get("targetSongId") or "")
        seq = int(cmd.get("clientSeq") or 0)
        disp = self._playlist_ids(data)
        playlist = data.get("playlist") or {}

        if sid == former:
            return f"现在就在放《{self._song_label(sid)}》，不用切。"

        # 关键：只有「列表内容真的变了」时，手机端才会重新同步并要求切歌。
        # 但服务端对加不进去的歌（需购买/版权限制）也会回 200 + result:true，
        # 版本号却不动 —— 所以必须回读确认这首歌真的进了列表。
        if sid not in disp:
            # 列表推送不稳（同一个房间改太多次后，服务端会静默丢弃），重试几次
            pushed = False
            for attempt in range(3):
                add = await self._push_list((disp if attempt == 0 else (disp + [sid])) + [])
                if (add or {}).get("code") != 200:
                    return f"加歌失败：{self._err(add)}"
                deadline = time.time() + 8.0
                after = []
                while time.time() < deadline:
                    await asyncio.sleep(1.5)
                    after = self._playlist_ids((await self._api(
                        "listentogether/sync/playlist/get", roomId=self.room_id
                    ) or {}).get("data") or {})
                    if sid in after:
                        pushed = True
                        break
                if pushed:
                    break
            if not pushed:
                return (
                    f"《{self._song_label(sid)}》加不进一起听歌单：网易云回了成功但列表没变，重试 3 次都不行。"
                    "这是房间状态被改乱了（短时间反复点歌/改列表），退出一起听重进一次就好。"
                )
        else:
            # 已在歌单里：不要再动列表！
            # 实测只要改了共享列表的顺序，手机端会重排并跳回列表第一首
            # （用户看到「切成功又跳第一首」）。这里只发 GOTO，失败就如实说。
            pass

        # 列表动过之后重新读一次 seq/当前歌，别用旧值发 GOTO
        now = await self._read_play_state()
        former = now.get("sid") or former
        seq = int(now.get("seq") or seq)

        # GOTO 也可能被静默丢弃，发两次（第二次用最新的 seq）
        state = {}
        for attempt in range(2):
            r = await self._post(
                "listentogether/play/command",
                roomId=self.room_id,
                commandType="GOTO",
                progress=0,
                playStatus="PLAY",
                formerSongId=former,
                targetSongId=sid,
                clientSeq=seq + 1 + attempt,
            )
            if (r or {}).get("code") != 200:
                return f"切歌失败：{self._err(r)}"
            state = await self._wait_until(sid, seconds=12.0 if attempt == 0 else 20.0)
            if state.get("sid") == sid:
                break
            fresh = await self._read_play_state()
            former = fresh.get("sid") or former
            seq = int(fresh.get("seq") or seq)
        if state.get("sid") == sid:
            # 目标歌已经在房间记录里 = 切成功了。进度是否在走只影响文案，不影响结论。
            await self._ensure_names([sid])
            self.song_id = sid
            self.play_status = "PLAY"
            self.progress_ms = state.get("progress", 0)
            self.progress_at = time.time()
            self.client_seq = state.get("seq", seq + 1)
            self._snap_at = time.time()
            self._playlist_key = ()  # 下一轮强制重读歌单
            if state.get("moved"):
                return f"已切到《{self._song_label(sid)}》"
            return (
                f"已切到《{self._song_label(sid)}》，"
                "但手机端进度还没开始走（可能那边暂停着，点一下播放就好）。"
            )

        now_sid = state.get("sid") or ""
        if now_sid and now_sid != sid:
            extra = "这首歌已经在歌单里了，直接在手机上从歌单里选它更快。" if sid in disp else ""
            return (
                f"切歌命令服务端收下了，但手机端没执行（房间还停在《{self._song_label(now_sid)}》）。"
                f"{extra}确认手机在播还不行，就退出一起听重新邀请。（{BUILD}）"
            )
        return (
            f"房间记录已经是《{self._song_label(sid)}》，但进度一直不动 —— "
            "手机端没真正开始播（房间同步看起来是断的，退出重进一起听再试）。"
        )

    async def _phone_is_playing(self) -> bool:
        """判断房间里那台手机是不是真的在播。

        注意：服务端的 progress 是跳着更新的，1～2 秒窗口里可能没变化，
        所以除了"进度在涨"，还要认「状态是 PLAY 且进度大于 0」。
        """
        first = await self._read_play_state()
        await asyncio.sleep(1.5)
        second = await self._read_play_state()
        if second.get("sid") != first.get("sid"):
            return True  # 正在换歌
        if second.get("progress", 0) > first.get("progress", 0):
            return True
        status = str(second.get("status") or "").upper()
        return status == "PLAY" and second.get("progress", 0) > 0

    async def _wait_until(self, sid: str, seconds: float = 20.0) -> dict:
        """轮询到目标歌真的开始播（进度在动），或者超时。

        Returns:
            {"sid": 最后一次读到的歌, "moved": 进度是否在增长, "progress": 最后一次进度, "seq": clientSeq}
        """
        deadline = time.time() + seconds
        first = await self._read_play_state()
        last = first
        while time.time() < deadline:
            await asyncio.sleep(1.0)
            cur = await self._read_play_state()
            if cur.get("sid") == sid:
                # 目标歌出现就算切成功；进度是否在走只是附加信息
                moved = cur.get("progress", 0) > first.get("progress", 0) or (
                    cur.get("seq", 0) > first.get("seq", 0)
                )
                return {**cur, "moved": moved}
            last = cur
        return {**last, "moved": False}

    async def _push_list(self, ids: list) -> dict:
        """把房间列表整份推上去。

        必须带上**完整**的版本数组（别人照抄服务端值、自己那条 +1）：
        只带自己一条时，服务端会把另一端当成「版本缺失」，手机端判定列表作废、
        不采信，后续 GOTO 一律不执行。本地 api-enhanced 的 versionJson 补丁就是为此。
        """
        my_uid = await self._get_my_uid()
        st = await self._api("listentogether/sync/playlist/get", roomId=self.room_id)
        data = (st or {}).get("data") or {}
        playlist = data.get("playlist") or {}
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
        return await self._post(
            "listentogether/sync/list/command",
            roomId=self.room_id,
            commandType="ADD",
            versionJson=json.dumps(full, ensure_ascii=False),
            randomList=joined,
            displayList=joined,
        )

    async def _read_play_state(self) -> dict:
        """读一次房间当前播放记录，给"切歌是否真的生效"做校验用。"""
        d = await self._api("listentogether/sync/playlist/get", roomId=self.room_id)
        cmd = ((d or {}).get("data") or {}).get("playCommand") or {}
        return {
            "sid": str(cmd.get("targetSongId") or ""),
            "progress": int(cmd.get("progress") or 0),
            "seq": int(cmd.get("clientSeq") or 0),
            "status": cmd.get("playStatus"),
        }

    async def _search_one(self, keyword: str):
        """按关键词搜一首歌，返回 (song_id, 描述)。

        取前 5 条，优先歌名与关键词完全一致的那条（只取 1 条很容易搜到
        翻唱/伴奏），没有精确匹配再退回第一条。
        """
        d = await self._api("search", keywords=keyword, limit=5, type=1)
        if not d:
            d = await self._api("cloudsearch", keywords=keyword, limit=5, type=1)
        songs = (((d or {}).get("result") or {}).get("songs")) or []
        if not songs:
            return None, ""

        want = keyword.strip().lower()
        s = next(
            (x for x in songs if str(x.get("name") or "").strip().lower() == want),
            songs[0],
        )
        sid = str(s.get("id") or "")
        artists = "/".join(
            a.get("name", "") for a in (s.get("ar") or s.get("artists") or [])
        )
        name = s.get("name") or "未知歌曲"
        if sid:
            self._name_cache[sid] = f"{name} - {artists}" if artists else name
        return sid, f"{name} - {artists}" if artists else name

    async def _next_song(self) -> str:
        """切到房间歌单里的下一首。"""
        if not self.in_room:
            return "当前不在一起听房间。"
        if not self.playlist or not self.song_id:
            return "还没读到房间歌单，等下一轮刷新再试。"
        if self.song_id not in self.playlist:
            return "当前歌不在歌单里，没法判断下一首。"
        i = self.playlist.index(self.song_id)
        if i + 1 >= len(self.playlist):
            return "已经是歌单最后一首了。"
        return await self._play_song(self.playlist[i + 1])

    async def _leave_room(self) -> str:
        """退出一起听房间。"""
        if not self.in_room or not self.room_id:
            return "当前不在一起听房间。"
        rid = self.room_id
        r = await self._post("listentogether/end", roomId=rid)
        if (r or {}).get("code") == 200:
            self._reset_room()
            return "已退出一起听房间。"
        return f"退出失败：{self._err(r)}"

    # ------------------------------------------------------------------
    # 主动发消息
    # ------------------------------------------------------------------
    async def _send(self, text: str) -> bool:
        """主动发送消息到指定会话（没配置就退化为最近一次说话的会话）。"""
        target = self.notify_umo or self.last_umo
        if not target:
            logger.info(f"[nomi_music] 暂无可发送的会话，跳过: {text}")
            return False
        try:
            return await self.context.send_message(target, MessageChain([Plain(text)]))
        except Exception as e:
            logger.warning(f"[nomi_music] 发送失败: {e}")
            return False

    # ------------------------------------------------------------------
    # 提供给大模型的工具
    # ------------------------------------------------------------------
    async def _account_hint(self) -> str:
        """给工具返回用的一行登录态。

        模型很容易把「没进房间」说成「没登录」，所以这里把两者分开写清楚。
        """
        if "MUSIC_U=" not in self._cookie():
            return "网易云账号：❌ 没有 cookie，需要先扫码登录"
        uid = await self._get_my_uid()
        if not uid:
            return "网易云账号：❌ cookie 可能已失效（接口没返回账号）"
        name = f"（{self._nickname}）" if self._nickname else ""
        return f"网易云账号：✅ 已登录{name}，uid {uid}"

    @filter.llm_tool("music_now")
    async def music_now(self, event: AstrMessageEvent):
        """查询对方此刻在网易云「一起听」房间里听的是哪首歌、放到第几秒、当前唱到哪一句歌词。
        当对方提到正在听歌、问你在听什么、想让你聊聊这首歌，或你想关心一下他听什么时，调用这个工具。
        返回值会区分「账号登录状态」和「房间连接状态」：没进房间不代表没登录。"""
        self.last_umo = event.unified_msg_origin
        await self._snapshot()
        if not self.in_room:
            acc = await self._account_hint()
            return (
                f"{acc}\n"
                "一起听房间：未连接（只是没进房间，不代表账号没登录）。\n"
                "想一起听的话，让对方在网易云 App 里邀请我一次。"
            )
        if not self.song:
            return "已连上一起听房间，但还没读到正在播放的歌曲。"
        s = self.song
        cur, nxt = self._cur_line()
        parts = [
            f"歌名：{s['name']}",
            f"歌手：{s['artists']}",
            f"专辑：{s['album']}",
            f"进度：{self._eff_progress_ms() / 1000:.0f} 秒 / 共 {s['duration']} 秒",
            f"播放状态：{self._play_status_text()}",
            f"一起听的人：{'、'.join(self.room_users) or '未知'}",
        ]
        if cur:
            parts.append(f"当前歌词：{cur}")
        if nxt:
            parts.append(f"下一句：{nxt}")
        return "\n".join(parts)

    @filter.llm_tool("music_room")
    async def music_room(self, event: AstrMessageEvent):
        """查看一起听房间的整体情况：房间成员、歌单有多少首、接下来几首是什么。"""
        self.last_umo = event.unified_msg_origin
        await self._snapshot()
        if not self.in_room:
            return "当前不在任何一起听房间（未连接不代表账号没登录；要看登录态用 /音乐状态）。"

        nxt = []
        pos = 0
        if self.song_id and self.song_id in self.playlist:
            pos = self.playlist.index(self.song_id) + 1
            nxt = self.playlist[pos : pos + 4]
        if nxt:
            await self._ensure_names(nxt)

        lines = [
            f"房间号：{self.room_id}",
            f"房间成员：{'、'.join(self.room_users) or '未知'}",
            f"歌单共 {len(self.playlist)} 首"
            + (f"（当前第 {pos} 首）" if pos else ""),
        ]
        if nxt:
            lines.append("接下来：")
            for i, sid in enumerate(nxt, 1):
                lines.append(f"{i}. {self._song_label(sid)}")
        else:
            lines.append("接下来：（到头了）")
        return "\n".join(lines)

    @filter.llm_tool("music_play")
    async def music_play(self, event: AstrMessageEvent, song: str):
        """在网易云「一起听」房间里点一首歌：加进房间歌单并切过去。
        当对方让你点歌、想换一首、或者你想主动换首歌听时调用。

        Args:
            song(string): 歌名，或「歌名 歌手」
        """
        self.last_umo = event.unified_msg_origin
        sid, label = await self._search_one(song)
        if not sid:
            return f"没搜到「{song}」，换个关键词试试。"
        msg = await self._play_song(sid)
        return f"{msg}（目标：{label}）".strip()

    # ------------------------------------------------------------------
    # 指令
    # ------------------------------------------------------------------
    @staticmethod
    def _arg(event: AstrMessageEvent, *names: str) -> str:
        """取出指令后面的参数（兼容带不带 /）。"""
        s = (event.message_str or "").strip()
        if s.startswith("/"):
            s = s[1:].strip()
        for n in names:
            n = n.lstrip("/")
            if s.startswith(n):
                return s[len(n) :].strip()
        parts = s.split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    @filter.command("一起听")
    async def cmd_join(self, event: AstrMessageEvent):
        """手动接受最近的一起听邀请。"""
        self.last_umo = event.unified_msg_origin
        msg = await self._try_accept(force=True)
        yield event.plain_result(
            msg or "没找到有效的一起听邀请，请先在网易云 App 里邀请你的 bot 账号。"
        )

    @filter.command("听歌状态")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看当前一起听状态。"""
        self.last_umo = event.unified_msg_origin
        await self._snapshot()
        if not self.in_room:
            yield event.plain_result("现在没在听歌诶，要不要拉我一起听？")
            return
        s = self.song or {}
        cur, _ = self._cur_line()
        txt = f"在听《{s.get('name', '?')}》— {s.get('artists', '?')}"
        if cur:
            txt += f"\n正唱到：{cur}"
        yield event.plain_result(txt)

    @filter.command("音乐状态")
    async def cmd_health(self, event: AstrMessageEvent):
        """检查网易云接口、cookie、账号和房间连接是否正常。"""
        self.last_umo = event.unified_msg_origin
        yield event.plain_result(await self._health_text())

    @filter.command("一起听点歌")
    async def cmd_request_song(self, event: AstrMessageEvent):
        """在房间里点一首歌：/一起听点歌 歌名

        命令名带「一起听」前缀，是因为唱歌插件已经占了 /点歌，
        AstrBot 里同名命令只会有一个生效。
        """
        self.last_umo = event.unified_msg_origin
        kw = self._arg(event, "一起听点歌")
        if not kw:
            yield event.plain_result("用法：/一起听点歌 歌名")
            return
        sid, label = await self._search_one(kw)
        if not sid:
            yield event.plain_result(f"没搜到「{kw}」。")
            return
        msg = await self._play_song(sid)
        yield event.plain_result(f"{msg}\n目标：{label}")

    @filter.command("下一首")
    async def cmd_next(self, event: AstrMessageEvent):
        """切到房间歌单的下一首。"""
        self.last_umo = event.unified_msg_origin
        yield event.plain_result(await self._next_song())

    @filter.command("一起听离开")
    async def cmd_leave(self, event: AstrMessageEvent):
        """退出一起听房间。"""
        self.last_umo = event.unified_msg_origin
        yield event.plain_result(await self._leave_room())

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------
    async def _health_text(self) -> str:
        """拼一份人话版自检报告，用来区分「接口挂了」「cookie 失效」「没在房间」。"""
        lines = [f"接口地址：{self.api_base}"]

        # 1. cookie 文件
        p = self.cookie_file
        if os.path.exists(p):
            st = os.stat(p)
            updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
            ck = self._cookie()
            has_u = "MUSIC_U=" in ck
            lines.append(f"cookie 文件：✅ {p}（{st.st_size} 字节，{updated}）")
            lines.append(f"MUSIC_U：{'✅ 有' if has_u else '❌ 缺（需要重新登录）'}")
        else:
            lines.append(f"cookie 文件：❌ 不存在 {p}")

        # 2. 接口 + 账号（强制刷新一次账号信息）
        # 注意：没有 cookie 时接口也可能返回某个账号（服务端匿名态），
        # 所以先看本地 cookie 有没有 MUSIC_U，再拿接口结果交叉确认。
        ck_ok = False
        if os.path.exists(p):
            ck_ok = "MUSIC_U=" in self._cookie()
        if not ck_ok:
            lines.append("账号：❌ 没有可用的 cookie（先按 README 扫码登录并写入 cookie 文件）")
        else:
            self._my_uid = ""
            d = await self._api("user/account")
            acct = (d or {}).get("account") or {}
            prof = (d or {}).get("profile") or {}
            if acct.get("id"):
                name = prof.get("nickname") or "?"
                lines.append(f"账号：✅ {name}（uid {acct.get('id')}）")
            else:
                reason = self._last_error or "接口返回里没有账号信息（cookie 可能已失效）"
                lines.append(f"账号：❌ {reason}")

        # 3. 房间
        if self.in_room:
            s = self.song or {}
            lines.append(
                f"房间：✅ 在房间里（{self.room_id}），"
                f"当前《{s.get('name', '?')}》— {s.get('artists', '?')}"
            )
        else:
            lines.append("房间：— 当前不在房间")

        # 4. 运行参数
        lines.append(
            f"参数：轮询 {self.poll_interval}s / 自动接受 {'开' if self.auto_accept else '关'} / "
            f"心跳 {'开' if self.heartbeat else '关'}（{self.heartbeat_interval}s）"
        )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 面板（WebUI 插件页）
    # ------------------------------------------------------------------
    def _register_web_apis(self):
        """把面板要用的接口挂到 /api/v1/plugins/extensions/<插件>/... 上。

        这些接口只有登录 WebUI 的人能调，二维码不会出现在 QQ 群里。
        """
        reg = getattr(self.context, "register_web_api", None)
        if not reg:
            logger.warning(
                "[nomi_music] 当前 AstrBot 不支持插件 Web API，扫码页不可用"
            )
            return
        routes = [
            (f"/{PLUGIN_NAME}/status", self.web_status, ["GET"], "一起听：当前状态"),
            (f"/{PLUGIN_NAME}/login/qr/start", self.web_qr_start, ["GET"], "扫码登录：取二维码"),
            (f"/{PLUGIN_NAME}/login/qr/check", self.web_qr_check, ["GET"], "扫码登录：轮询状态"),
            (f"/{PLUGIN_NAME}/login/qr/save", self.web_qr_save, ["POST"], "扫码登录：保存 cookie"),
        ]
        for route, handler, methods, desc in routes:
            try:
                reg(route, handler, methods, desc)
            except Exception as e:
                logger.warning(f"[nomi_music] 注册接口 {route} 失败: {e}")
        logger.info(f"[nomi_music] 面板接口已注册（{len(routes)} 个）")

    async def web_status(self):
        """面板用的结构化状态。"""
        p = self.cookie_file
        exists = os.path.exists(p)
        ck_ok = exists and "MUSIC_U=" in self._cookie()
        out = {
            "api_base": self.api_base,
            "cookie_file": p,
            "cookie_exists": exists,
            "cookie_updated": (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(os.stat(p).st_mtime))
                if exists
                else ""
            ),
            "has_music_u": ck_ok,
            "nickname": "",
            "uid": "",
            "account_error": "",
            "in_room": self.in_room,
            "room_id": self.room_id or "",
            "song": (self.song or {}).get("name", "") if self.in_room else "",
            "artists": (self.song or {}).get("artists", "") if self.in_room else "",
            "poll_interval": self.poll_interval,
            "heartbeat": self.heartbeat,
            "heartbeat_interval": self.heartbeat_interval,
        }
        if ck_ok:
            self._my_uid = ""
            d = await self._api("user/account")
            acct = (d or {}).get("account") or {}
            prof = (d or {}).get("profile") or {}
            if acct.get("id"):
                out["nickname"] = prof.get("nickname") or "?"
                out["uid"] = str(acct.get("id"))
                self._nickname = out["nickname"]
            else:
                out["account_error"] = self._account_error(d)
        return {"status": "ok", "data": out}

    async def web_qr_start(self):
        """取一张新二维码（unikey + base64 图）。"""
        try:
            k = await self._api("login/qr/key", timestamp=int(time.time() * 1000))
            unikey = ((k or {}).get("data") or {}).get("unikey") or ""
            if not unikey:
                return {"status": "error", "message": f"取二维码失败：{self._err(k)}"}
            q = await self._api(
                "login/qr/create",
                key=unikey,
                qrimg="true",
                platform="web",
                ua="pc",
            )
            data = (q or {}).get("data") or {}
            if not data.get("qrimg"):
                return {"status": "error", "message": f"生成二维码失败：{self._err(q)}"}
            return {
                "status": "ok",
                "data": {
                    "key": unikey,
                    "qrurl": data.get("qrurl") or "",
                    "qrimg": data.get("qrimg") or "",
                },
            }
        except Exception as e:
            logger.warning(f"[nomi_music] 面板取二维码出错: {e!r}")
            return {"status": "error", "message": f"取二维码出错：{e!r}"}

    async def web_qr_check(self):
        """轮询扫码状态；803 时把 cookie 一起返回给页面。"""
        try:
            key = str(web_api.request.query.get("key") or "").strip()
            if not key:
                return {"status": "error", "message": "缺少 key"}
            c = await self._api("login/qr/check", key=key)
            code = (c or {}).get("code")
            data = {"code": code, "message": (c or {}).get("message") or ""}
            if code == 803:
                ck = (c or {}).get("cookie") or ""
                if not ck:
                    return {
                        "status": "error",
                        "message": "登录成功了但响应里没有 cookie，把这次结果记下来排查",
                    }
                data["cookie"] = ck
            return {"status": "ok", "data": data}
        except Exception as e:
            logger.warning(f"[nomi_music] 面板轮询扫码出错: {e!r}")
            return {"status": "error", "message": f"轮询出错：{e!r}"}

    async def web_qr_save(self):
        """把扫码拿到的 cookie 写进文件并验证账号。"""
        try:
            body = await web_api.request.json()
        except Exception:
            body = {}
        ck = ""
        if isinstance(body, dict):
            ck = str(body.get("cookie") or "").strip()
        if not ck:
            return {"status": "error", "message": "没收到 cookie"}
        r = await self._save_cookie(ck)
        if r.get("ok"):
            return {"status": "ok", "data": r}
        return {"status": "error", "message": r.get("message") or "保存失败"}

    def _account_error(self, d) -> str:
        """账号接口的错误压成人话：code=200 却没账号 = cookie 无效。"""
        why = self._err(d)
        if str(why).startswith("code=200"):
            return "接口没返回账号信息（cookie 无效或已被风控）"
        return why

    async def _save_cookie(self, ck: str) -> dict:
        """写 cookie 文件 → 清缓存 → 用 /user/account 验证。"""
        if "MUSIC_U=" not in ck:
            return {"ok": False, "message": "cookie 里没有 MUSIC_U，拒绝保存"}
        try:
            Path(self.cookie_file).parent.mkdir(parents=True, exist_ok=True)
            with open(self.cookie_file, "w", encoding="utf-8") as f:
                f.write(ck)
        except Exception as e:
            return {"ok": False, "message": f"写文件失败：{e!r}"}

        self._cookie_cache = ("", 0.0)
        self._my_uid = ""
        d = await self._api("user/account")
        acct = (d or {}).get("account") or {}
        prof = (d or {}).get("profile") or {}
        if not acct.get("id"):
            return {
                "ok": False,
                "message": f"cookie 已保存，但验证失败：{self._account_error(d)}",
                "file": self.cookie_file,
            }
        logger.info(
            f"[nomi_music] 扫码登录成功：{prof.get('nickname')}（uid {acct.get('id')}）"
        )
        self._nickname = prof.get("nickname") or self._nickname
        return {
            "ok": True,
            "nickname": prof.get("nickname") or "?",
            "uid": str(acct.get("id")),
            "file": self.cookie_file,
        }
