# 二游畅销榜

从 GitHub 下载源码后，先按下方步骤配置环境和数据源。已有 Windows 本地启动器的用户也可双击 `启动二游流水榜.bat`。终端会打印实际监听的本机地址。再次启动时会复用相同模式下的实例。

## 环境

使用 Python 3.11 或 3.12。实时更新和完整静态构建还需要 Node.js、项目原有的数据源脚本及其依赖文件。迁移到另一台电脑后，在项目目录运行以下 PowerShell 命令创建独立环境。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

凭据从环境变量 `QIMAI_COOKIE` 或项目目录下的 `cookie.txt` 读取。请勿将凭据写入代码、静态站点或发布包。

## 本地使用

| 用途 | PowerShell 命令 |
| --- | --- |
| 打开榜单 | `.\.venv\Scripts\python.exe serve.py` |
| 只看已有快照，关闭联网刷新 | `.\.venv\Scripts\python.exe serve.py --offline` |
| 启动本地测试服务 | `.\.venv\Scripts\python.exe serve.py --offline --no-browser` |
| 同步静态页面和图片，保留原始数据 | `.\.venv\Scripts\python.exe static_build.py --frontend-only` |
| 从数据源完整构建到独立输出目录 | `.\.venv\Scripts\python.exe static_build.py dist_preview` |
| 预览静态站点 | `.\.venv\Scripts\python.exe -m http.server 8787 --bind 127.0.0.1 --directory dist_static` |

本地服务默认从 8788 端口开始寻找空闲端口。设置 `PORT` 会让普通服务按云端模式监听所有网卡。离线模式始终绑定本机。按 Ctrl+C 关闭当前服务。

榜单优先使用 `live_cache.json` 和 `dist_static/data.json` 中较新的有效快照。两者收录的游戏数量可能不同。页面按北京时间显示榜单抓取时间，历史图表以各自趋势文件的日期为准。缺少小时文件时，离线页面会提示无数据。完整构建才会从数据源生成小时记录。

## 云端 UP 池

主站、备用站和自用榜单随榜单轮询核对卡池版本。只有日程变化时才读取 `/api/pickups`，其中包含时间线和到期时间，不含头像文件。页面会在可见时按分钟检查到期和北京时间跨日，手选的小时区间保持不变，“最近三天”随日期移动。备份恢复时按分服独立校验，较旧的备份只补缺失日期。

“上次核对”表示该地区最近一次完整探测与当前榜单数值一致，不改变排名或曲线时间。没有对应的成功探测时，页面仍显示实际快照时间。

Render 在后台每 3 小时核对一次卡池，失败的分服保留原记录，半小时后重试。网页访问不会触发抓取。GitHub Pages 构建时合并上次备份和主站数据，过期时独立抓取，生成含新增头像的 `pickups.json`。Render 重启时从备份恢复，再按来源的历史列表补缺。该流程不使用七麦凭据。

| 已接入范围 | 公开来源 | 收录范围 |
| --- | --- | --- |
| ホロライブ麻雀 日服 | [Pamyun](https://pamyun.com/holo-mahjong/gacha/) | 指定角色的常规池、生日池和限定池，各自独立到期 |
| ホロライブドリームス 日服 | [SPICA](https://spica.wiki/holodori/gachas) 和[官网头像](https://hololive-dreams.com/) | 主推角色池，按日期切换，不重复计算自选池 |
| 赛马娘 日服、韩服、美服 | [GameTora](https://gametora.com/umamusume/gacha) | 新登场的培育角色，排除支援卡和纯复刻。美服按公告 UTC 日期 |
| 明日方舟 国服 | [PRTS](https://prts.wiki/w/卡池一览) | 仅显示新池的六星角色，排除复刻、联合行动及常驻轮换，空档期显示“暂无新池” |
| 蔚蓝档案 日服 | [Schale DB](https://schaledb.com/) | 当前招募的 UP 角色，已抓取的各期会保留。来源只列当期，持续中断跨过整期时无法回溯 |
| 原神、崩坏：星穹铁道 | BWIKI [祈愿](https://wiki.biligame.com/ys/往期祈愿)、[跃迁](https://wiki.biligame.com/sr/历史跃迁) | 各自的卡池计时器提供首次 UP 的五星角色、日期和头像，按角色和版本核对历史表的起止时间 |
| 绝区零 | [绝区零 Wiki](https://yuanaruru.com/zzz-wiki/zh-cn/banners/) 和 [AstraVoy](https://astravoy.net/zh-Hans/zzz/signal-search/history) | 对照 S 级代理人首发日期与调频记录，再按代理人匹配头像。读取或解析失败时改查 [BWIKI](https://wiki.biligame.com/zzz/往期调频) |
| 鸣潮 | WuWa Tracker [时间线](https://wuwatracker.com/zh-CN/timeline)和[共鸣者](https://wuwatracker.com/zh-CN/characters) | 按五星角色匹配中文名、头像和时间。排除 4.0 之前已登场的角色和后续已记录的复刻。跨过整个展示期可能漏记 |

以上四款沿用各地区和云游戏共用的时间线（`/all`），按北京时间判断，海外服可能存在时差。只标注首发角色，纯复刻期间可能没有当期 UP。仅写“版本更新后”或写维护开始时间的首期按当天 11 时起检查，实际开服可能提前或推迟。已结束的池保留在趋势图中。每轮各读取两张公开表，发现新角色才单独下载头像。

已有 UP 记录的 19 款游戏共维护 30 条时间线。国服与国际服分开记录时使用各自的开池日，`default` 是未单列地区共同使用的国际服日程。赛马娘的默认日程跟随日服。新增范围如下。

| 游戏 | 公开来源和收录规则 |
| --- | --- |
| 明日方舟 国际服、少女前线2：追放和重返未来：1999 国服及国际服、蓝色星原：旅谣、白银之城 | [Banner History](https://bannerhistory.app/zh) 的新角色池。明日方舟仅取新活动池 |
| 明日方舟：终末地 | [卡池历史](https://bannerhistory.app/zh/endfield-pickup-history) 的首发和复刻角色池，缺少截止时间时按日期和角色核对 [Endfield Tools](https://endfieldtools.dev/banners/) |
| 异环 | [国服日程](https://gachage.win/zh/nte/banners/) 和[国际服卡池](https://bannerhistory.app/zh/nte-pickup-history)，国服仅提供日期时按北京时间 11 时起、6 时止 |
| 胜利女神：妮姬 | [国服公告](https://nikke.qq.com/news-list.html) 的新 SSR 特殊或限时招募及[国际服首发](https://bannerhistory.app/zh/nikke-pickup-history)。当期仅显示该服最新开池日仍在招募的角色，同日多名共同显示，往期保留在趋势与日期选择器 |
| 蔚蓝档案 国服、国际服 | [国服公告](https://bluearchive-cn.com/) 的全新三星招募，仅注明维护结束后时按 14 时起。[Schale DB](https://schaledb.com/) 提供头像和国际服当期招募 |
| 闪耀！优俊少女 国服、战双帕弥什、碧蓝航线 | BWIKI 的[简中已实装角色池](https://wiki.biligame.com/umamusume/简中卡池)、[战双当期角色计时器](https://wiki.biligame.com/zspms/首页)和[港区改建公告](https://wiki.biligame.com/blhx/首页)中明确列出建造概率的海上传奇舰船 |
| 崩坏3 国服、国际服 | [国服](https://www.bh3.com/)新 S 级角色或协同者及补给公告，按版本关联[国际服](https://honkaiimpact3.hoyoverse.com/)更新公告，图片取自公告缩略图。未找到截止时间时标“最近UP”，不标为当期 |

查看 `/live/status` 的 `pickups`。每个游戏和分服的 `checked` 为上次成功核对的 Unix 秒数，0 表示尚未成功。`latest` 为最近开池日，可能早于核对日期。数据源晚发、停止更新或缺少匹配头像时，榜单也会滞后。只提供当前活动的来源无法补回中断期间已结束的整期。没有 UP 时间线的其他游戏仍使用版本公告。

新增来源时在 `pickup_sources.py` 注册游戏和分服并解析真实开池日、角色、头像和到期时间，在 `up_timeline.json` 与 `pickup_seed.json` 中保留经核对的基线，添加离线回归测试。云端仅追加基线最后日期之后的记录。新增头像须核对来源域名。

## 新二游自动收录

[新游接入模板与验收方法](NEW_GAMES.md) 以《无限大》为例。云端按两小时周期扫描预约名单与苹果游戏榜，确认正式可用且排名、趋势接口就绪后再收录。新游戏与旧目录合并，卡池来源单独核对。

## 修改与验证

- 修改根目录 `index.html` 和 `up_timeline.json`，再同步静态页面。服务端会在启动后首次访问时生成并缓存页面，修改后重启本地服务。
- 静态站点通过 HTTP 访问，发布目录仅使用 `dist_static` 或指定的构建输出目录。完整构建先在临时目录运行，成功后逐个替换趋势文件，最后替换榜单。
- `refresh_once.py`、`refresh_daemon.py` 和 `cloud_refresh_loop.py` 用于实际构建和上传，离线测试不需要运行这些脚本。

运行离线 Python 测试。外部数据和上传响应均使用模拟数据。

```powershell
.\.venv\Scripts\python.exe -W error -m unittest discover -v
```

浏览器检查需要 Node.js 和 Chromium 系浏览器。首次配置时运行 `npm install` 安装测试依赖。脚本会查找 Windows 常用安装位置的 Chrome 或 Edge，也可将环境变量 `CHROME_BIN` 设为浏览器可执行文件路径。先启动本地测试服务或静态预览，然后在另一终端运行对应命令。测试只允许本机地址，使用独立浏览器上下文，小时曲线使用模拟点位。

```powershell
node tests/browser.cjs http://127.0.0.1:8788/
node tests/browser.cjs http://127.0.0.1:8787/
```
