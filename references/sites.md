# 数据源与补查

日常查询从 `run --brief` 开始。先看 `sites`、`errors` 和每个详情中的 `error`。站点的 `returned` 是筛选后保留的条数，`shown` 是摘要展示的条数。需要更多条目时，读取保存的标准结果或针对该站补查。

下列命令省略了启动器，运行方式见 [README](../README.md#命令行)。

## 作品识别

| 来源 | 提供的信息 | 使用方法 |
|---|---|---|
| [Bangumi](https://bgm.tv/) | 中文名、日文名、别名、首播日期与关联作品 | `resolve --title "番名"` 会同时查询两站 |
| [AniList](https://anilist.co/) | 罗马音、英文名、季度、集数、放送状态 | 用 `anilist_id` 查 SeaDex，核对原作和续作 |

同名作品先确认年份、季数与类型。选定后使用 `run --bgm-id 333664 --anilist-id 132532 --brief`，缺少一个 ID 时省略对应参数。仅一站可用时留意 `status`、`format` 等字段可能缺失。

## 视频与画面

- [Nyaa](https://nyaa.si/) 优先尝试英文名和罗马音。搜索先按做种数获取合集，再按日期补近期发布。对入选版本用 `detail --site nyaa --id <id>` 核实。
- `subtitle_notes` 从整篇发布说明提取字幕信息，尤其要看新版重压和旧版移除字幕的说明。`file_types` 统计文件列表中的扩展名。出现 `.sc.ass`、`.chs.ass` 表示有简中外挂，`.tc.ass`、`.cht.ass` 表示有繁中外挂。只列出 MKV 时还需查内封说明。
- VCB-Studio 在同一作品上可能有单独发布、联名、补种和重压等多个版本。对照条目 ID、发布日期、正片范围和字幕文件。需要查看项目说明时给出 [官网入口](https://vcb-s.com/)。
- [SeaDex](https://seadex.moe/) 用 `seadex --anilist-id <id>` 查询。保留 `comparison` 链接供目测，核对 `incomplete` 和 `notes`。中文翻译质量与画面对比分开判断。

## 蜜柑与追更

[蜜柑计划](https://mikanani.me/) 先查 RSS，必要时回退到 HTML。检索标题常包含组名、简繁、内封方式和集号。作品 ID 与单集 ID 用途不同。

- `mikan-home --aliases "番名"` 查询本季作品的 `bangumi_id`。若返回全量列表或多个相似名称，先核对季数。
- `mikan-bangumi --id <bangumi_id> --group "组名"` 获取指定发布组的逐集页面和 RSS。按标题确认最新集，简繁双发、修正重发会增加发布数。

## Acgrip 字幕帖

[Acgrip](https://bbs.acgrip.com/) 的集中分享帖可能同时包含多个字幕组、修订版和字体。独立搜索用 `search --sites acgrip --aliases "中文名" "日文名" "罗马音"`，脚本按顺序最多查 3 个别名。

`run` 先读取入选帖的第一页。出现多页、`message_truncated` 或 `more_attachments` 时，用 `detail --site acgrip --id <tid> --all-pages` 读取公开楼层。

| 字段 | 核对内容 |
|---|---|
| `message`、`links` | 首帖说明、更新日期、字体及外链 |
| `replies`、`comments` | 回帖、点评里的调轴说明和修正 |
| `attachments` | 附件名、大小、所在页及楼层 `pid` |
| `pages_read`、`pages_total` | 已读取页数与总页数 |
| `access_note`、`errors` | 访问条件、未读页或网络错误 |

提供稳定的帖子或楼层链接。附件直链可能过期。字幕修订要核对来源、覆盖集数和目标片源，区分完整主包与单集补丁。适配依据仅来自标题时注明需试轴。

## 缺口与网络

视频主站查空后用 `search --sites dmhy,acg_rip --aliases "番名" "罗马音"`。字幕缺口单独处理，换用尚未尝试的标题别名或季数写法。某个站点失败时，用 `--sites` 只重查该站。

默认先直连，失败后尝试系统或环境代理，最后尝试显式传入的 `--proxy` 地址。`--proxy-mode never` 只直连，`--proxy-mode always` 配合 `--proxy` 使用。诊断请求时将 `--verbose` 放在子命令前，日志写入标准错误。
