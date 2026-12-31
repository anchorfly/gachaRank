# 新二游接入模板

## 已知的新游

在 [launch_watch.json](launch_watch.json) 数组里增加一项即可。下面是正在跟踪的《无限大》。日期采用北京时间，最早检查时间按[官网公布的发行日](https://www.anantagame.com/en/index.html)及[商店公布的时间](https://store.playstation.com/en-ie/concept/10009022/)设置。日期到达后仍须确认正式上架。

```json
{
  "name": "无限大",
  "aliases": [
    "ANANTA",
    "無限大",
    "무한대"
  ],
  "not_before": "2027-01-15T10:00:00+08:00",
  "regions": {
    "cn": [
      "6761252217",
      "com.netease.ananta"
    ],
    "jp": [
      "6776533126",
      "com.netease.anantana"
    ],
    "kr": [
      "6776533126",
      "com.netease.anantana"
    ],
    "tw": [
      "6780335064",
      "com.heartcore.ananta.tw"
    ],
    "us": [
      "6776533126",
      "com.netease.anantana"
    ]
  },
  "calendars": {}
}
```

- `name` 是榜单显示名。`aliases` 仅填写同一款游戏的正式别名，用于精确匹配卡池目录。
- `regions` 以国服 `cn` 为主键，每个地区的两个值依次是 App Store 编号和包名。仅填写已确认的地区。到 [Apple 查询接口](https://itunes.apple.com/lookup?id=6761252217&country=cn) 核对 `trackId`、`bundleId`、`trackName`、`primaryGenreId` 和 `releaseDate`。预约也会返回编号，不能据此判断已开服。
- `not_before` 必须带时区。国服收录之后，日服、韩服、台服、美服各自检查，晚开的地区以后补进来。
- `calendars` 为空时持续匹配 [BannerHistory 中文目录](https://bannerhistory.app/zh)。已确认特殊别名时可手动填入来源，例如《重返未来：1999》使用 `{"cn":"re1999-cn","default":"re1999"}`。这里只填网址中 `-pickup-history` 之前的短名，不填任意网址。指定来源会代替自动匹配。仅在区服共用同一套日程时使用 `all`，它不能和分服配置混用。
- 只有角色招募记录可确认、已到开池时间且头像可用，才启用 UP。默认收录新角色，纯复刻、预测日期和商城外观不作新角色池。没有卡池的游戏继续展示版本日期。不同结构的官网、Wiki 需要另写解析规则。

## 未提前登记的新游

云端从北京时间 2026 年 12 月 31 日起关注最近 30 天上线、进入国区苹果游戏免费榜、畅销榜、角色扮演免费榜或策略免费榜前 100 的游戏。只收录有二次元和游戏玩法证据的条目。较弱的画风描述还要有同名的可验证角色池。过滤重复、退榜、测试服、云游戏和非游戏应用。没有登榜、简介证据不足、仅在海外上线或商店返回不完整时可能漏收。已知新游应提前登记。

未登记游戏的海外区仅自动匹配与国区编号和包名都相同的条目。不同编号需要补入预约名单，系统不会按相似名称猜测。已收录条目不会因短期下架、接口失败、榜单滑落而删除。首轮尚未通过排名检查的未登记游戏，需要下次仍在发现范围内才能重试。

## 自动任务与核对

1. [新游扫描](https://github.com/anchorfly/gachaRank/actions/workflows/discover-games.yml) 计划每两小时的第 17 分钟运行一次，GitHub 队列可能延迟。也可在工作流页面手动运行。扫描仅读取公开资料，排名检查单独使用已有的源站凭据。
2. 对新地区校验畅销榜、小时和年度曲线，国区额外核对图标及三个月曲线。只提交有变化的 `auto_games.json`。原有游戏名单和手工卡池不自动改写。
3. 有变动时触发云端刷新和完整快照构建。Render 更新后，在 [主站数据](https://gacharank.onrender.com/api/data) 的对应地区核对 `appid`。查看 [任务状态](https://gacharank.onrender.com/live/status) 的 `complete`、`count`、`expected_count` 和 `pickups`。
4. 已接入的日程沿用每三小时巡检、图片按内容更新、到期隐藏及历史恢复。临时失败保留已确认记录，首次还没有记录时不显示虚构的 UP。
5. 本地运行 `python discover_games.py` 只预览。运行 `python -m unittest tests.test_launches` 用模拟数据检查预约、分区上线、同名过滤、卡池补入及重启恢复。正式目录由工作流维护。
