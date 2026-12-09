# 一起听 · AstrBot 插件

让 AstrBot 里的 bot **真正进入网易云音乐的「一起听」房间** —— 你和它听的是同一首歌，它知道你听到哪一句，可以陪你聊歌词、聊歌手、聊当下；想换歌时也能让它点一首。

> ⚠️ **重要声明**：本插件调用的是网易云音乐的**非官方接口**，仅供个人学习与自用。
> 请**务必使用小号**，避免主号被风控。不保证长期可用，接口随时可能失效。

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| 🎧 真正进入房间 | 你在网易云 App 里拉它「一起听」，它会真的加入同一个房间 |
| 📖 知道你在听什么 | 歌名、歌手、专辑、播放进度、**当前唱到哪一句歌词** |
| 🎶 点歌 / 切歌 | `/一起听点歌 晴天` 加进房间歌单并切过去；`/下一首` 顺播 |
| 💓 心跳保活 | 定期上报播放位置，避免房间因为「没人动」而过期 |
| 🤖 交给大模型 | 提供 `music_now` / `music_room` / `music_play` 三个 LLM 工具 |
| 🔔 换歌提醒 | 切歌时主动发一条消息（可关闭） |
| 🩺 自检 | `/音乐状态` 一眼看出是接口挂了、cookie 失效、还是没进房间 |
| 🔑 面板扫码 | WebUI 插件页里直接扫码登录网易云账号 |

效果上，你可以直接问 bot：**「我现在在听什么？」**，它会用真实数据回答，而不是编造。

---

## 前置条件（这一步绕不开）

本插件**不自带**网易云接口实现，需要你自备两样东西：

1. **一个网易云 API 服务**（本项目适配 [`api-enhanced`](https://github.com/neteasecloudmusicapienhanced/api-enhanced)）
2. **一个网易云账号的 cookie**（建议专门注册一个小号）

### ① 部署网易云 API 服务

**方式 A：Docker（推荐）**

```bash
docker run -d --name netease-api --restart always \
  -p 3100:3000 -e PORT=3000 \
  neteasecloudmusicapienhanced/api-enhanced:latest
```

> 如果拉不到镜像，可以下载源码后用任意 Node 20 环境运行：
> ```bash
> curl -L -o api.tar.gz https://github.com/neteasecloudmusicapienhanced/api-enhanced/archive/refs/heads/main.tar.gz
> tar xzf api.tar.gz && mv api-enhanced-main /opt/netease-api
> docker run -d --name netease-api --restart always -p 3100:3000 \
>   -v /opt/netease-api:/app -w /app node:20-alpine \
>   sh -c "npm install --omit=dev --ignore-scripts && node app.js"
> ```

验证：浏览器打开 `http://<你的地址>:3100/search?keywords=test`，能返回 JSON 就成功了。

### ② 获取账号 cookie

**方式 A：WebUI 面板扫码（推荐）**

装好插件后打开 **WebUI → 插件 → 一起听 → 面板（扫码登录）**，点「扫码登录 / 更换账号」，
用手机网易云 App 扫页面上的二维码确认即可。登录成功后 cookie 会自动写进
`data/plugin_data/.../cookie.txt`，不用手抄、也不用去调 API。

> 二维码只出现在 WebUI 面板里（要登录 WebUI 才能打开），不会发到 QQ 群。
> 扫的是哪个号，bot 就变成哪个号 —— **用小号**。

**方式 B：命令行扫码 / 手动复制**

```bash
# 1. 取 unikey
curl "http://127.0.0.1:3100/login/qr/key?timestamp=$(date +%s%3N)"
# 2. 用返回的 unikey 生成二维码
curl "http://127.0.0.1:3100/login/qr/create?key=<unikey>&qrimg=true"
#    qrimg 是 base64 图片，用手机网易云 App（登录目标小号）扫码确认
# 3. 轮询结果，code=803 时返回登录成功（其中 cookie 字段就是你要的）
curl "http://127.0.0.1:3100/login/qr/check?key=<unikey>"
```

> API 服务自带一个现成的扫码页：`http://<你的地址>:3100/qrlogin.html`，也能直接用。

**备用：手动复制**

浏览器登录 `https://music.163.com` → `F12` → **Application → Cookies → music.163.com**，
找到 `MUSIC_U` 和 `__csrf` 两项，拼成：

```
MUSIC_U=xxxxxx; __csrf=yyyyyy
```

> ⚠️ `MUSIC_U` 是 HttpOnly cookie，**用 `document.cookie` 是取不到的**，必须从 DevTools 的 Cookies 表格里复制。

把 cookie 存成文件。**默认路径**是插件数据目录下的 `cookie.txt`：

```
data/plugin_data/astrbot_plugin_nomi_music/cookie.txt
```

如果老版本把它放在 `data/plugin_data/nomi_music/cookie.txt`，插件会自动沿用，无需改动。

### ③ 互相关注

「一起听」只能邀请好友：**你的账号和 bot 的网易云账号要互相关注**。

---

## 安装

1. AstrBot WebUI → 插件市场 → 搜索 `nomi_music`
2. 或者在 WebUI「插件管理 → 从链接安装」里填本仓库地址

---

## 配置

在 WebUI 的插件配置页填写：

| 配置项 | 说明 | 默认值 |
|---|---|---|
| `api_base` | 网易云 API 服务地址 | `http://127.0.0.1:3100` |
| `cookie_file` | cookie 文件路径（留空 = 插件数据目录下的 cookie.txt） | 空 |
| `poll_interval` | 不在房间时轮询邀请的间隔（秒） | `10` |
| `active_poll_interval` | 在房间里时的轮询间隔（秒），切歌后刷得更勤 | `5` |
| `auto_accept` | 收到邀请自动接受 | `true` |
| `notify_on_song_change` | 换歌时主动发消息 | `true` |
| `notify_umo` | 换歌提醒发到哪个会话（留空 = 最近一次跟 bot 说话的会话） | 空 |
| `heartbeat` | 在房间里定期发心跳保活 | `true` |
| `heartbeat_interval` | 心跳间隔（秒） | `20` |

---

## 使用

### 指令

```
/一起听        手动接受最近的一起听邀请
/听歌状态      查看当前在听什么
/音乐状态      自检：接口、cookie、账号、房间
/一起听点歌 歌名  加进房间歌单并切过去（不叫 /点歌：那个名字被唱歌插件占了）
/下一首        顺播歌单里的下一首
/一起听离开    退出房间
```

### 面板（WebUI 插件页）

**WebUI → 插件 → 一起听 → 面板**：看当前登录的网易云账号、房间状态，扫码换号。
接口挂在 `/api/v1/plugins/extensions/astrbot_plugin_nomi_music/` 下，只有登录 WebUI 才能访问。

### 自然语言

直接问 bot 就行，它会自己决定要不要调工具：

```
我现在在听什么？
帮我看看这歌到哪句了
房间里有几个人？
换首歌吧，来一首周杰伦
```

> 需要所用模型支持**函数调用（Function Calling）**。

### 让 bot「知道」自己在陪听

插件提供了数据，但**怎么说话取决于你的人格提示词**。建议在人格里加一段，例如：

```
【一起听】
当对方提到在听歌、问你在听什么、让你聊聊这首歌时，先用 music_now 查一下，
再照着真实内容聊——可以说说这句歌词、这个歌手、或者你自己当下的感受，
像戴着半边耳机的人那样随口聊。
重要：只有工具真的返回了内容，才能说"我在听/我看到"；没连上就直说，不许编造歌名和歌词。
```

---

## 已知限制

- **房间有效期约 30 分钟**，过期后需要重新邀请；开启 `auto_accept` 后重新邀请会自动进入，心跳只做保活，不能无限续命。
- **点歌 / 切歌的写法**（2.0.0 起）：目标不在歌单就先加歌（`playlistParam` + 完整版本数组），再发 `GOTO`，
  然后回读校验「目标歌是否出现在房间记录」。写操作都在 `lt_room.py` 的 `RoomOps` 里，每一步都写 AstrBot 日志。
- **写入是异步生效的**：加歌的生效延迟实测可达几十秒到一分多钟，切歌也要等手机端跟上。插件会等一会儿再判定；
  如果回「加不进」，多半只是还没生效，过十几秒再点一次通常就进去了。
- **手机端脱离房间时任何命令都不会执行**：表现为房间 `progress` 长时间不动、`clientSeq` 不推进。
  这时在手机上退出「一起听」重新邀请一次，插件会自己发现进度停滞并去找新邀请。
- 一起听的列表同步靠「每个用户持一个版本号」，插件会把自己那条 `version` 加一再发（完整数组），
  这是最容易踩坑的地方，改动相关代码时请保留这段逻辑。
- 调试提示：同一房间用不同 crypto 读到的是**不同快照**（weapi 实时、eapi 可能是滞留数据），
  以 api-enhanced 封装接口的结果为准。
- 非官方接口存在风控风险，`poll_interval` 不建议低于 10 秒。

---

## 常见问题

**Q：`/音乐状态` 显示「账号：❌」？**
先看它给的错误：`Connection refused` 是 API 服务没起；`接口返回里没有账号信息` 基本就是 cookie 失效，重新走一遍扫码流程替换 cookie 文件即可。

**Q：为什么是 `/一起听点歌` 而不是 `/点歌`？**
AstrBot 里同名命令只会有一个生效，唱歌类插件（如 `astrbot_plugin_deepseek_sing`）通常已经占用了 `/点歌`。所以本插件的命令统一带 `一起听` 前缀，避免互相抢。想改名字直接把 `main.py` 里 `@filter.command("一起听点歌")` 换成别的即可。

**Q：bot 说"没登录"，但 `/音乐状态` 显示账号是绿的？**
那是模型把「没进房间」说成了「没登录」。1.1.0 起 `music_now` 会分开报两件事：账号登录态 + 房间连接态，并且明确写「未连接不代表没登录」。如果仍出现，检查人格提示词里有没有让它自己判断登录状态。

**Q：bot 说"房间未连接"？**
房间过期了（约 30 分钟）。重新邀请一次；开了 `auto_accept` 的话它会自己进去。

**Q：换歌提醒没发出来？**
需要**先在 QQ 里跟 bot 说过一次话**（插件要记住会话地址），或者手动配置 `notify_umo`。

**Q：`/一起听点歌` 报「加不进一起听歌单」？**
先看回复里的 `code` / `status`：`code` 非 200 通常是房间已过期或版本冲突。若只是「回了成功但列表没变」，
多半是**生效延迟**（实测可达一分多钟）——过十几秒再点一次通常就行。仍不行就退出房间重新加入。

**Q：会不会封号？**
非官方接口存在风控风险，**请用小号**。

---

## 更新日志

见 [CHANGELOG.md](CHANGELOG.md)。

## 灵感来源与致谢
- 一起听接口的调用链路参考了 [zbqbbm/netease-listen-together-mcp](https://github.com/zbqbbm/netease-listen-together-mcp) 的 VPS-HTTP 方案，感谢原作者。
- API 服务使用 [neteasecloudmusicapienhanced/api-enhanced](https://github.com/neteasecloudmusicapienhanced/api-enhanced)。
- 插件基于 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 开发。

---

## License

MIT
