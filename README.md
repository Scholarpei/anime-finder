<h1 align="center">Anime Finder</h1>

<p align="center">
  <strong>选一版合适的片源，配一套对得上时间轴的中文字幕。</strong>
</p>

<p align="center">
  <a href="#推荐示例">推荐示例</a> ·
  <a href="#安装">安装</a> ·
  <a href="#命令行">命令行</a> ·
  <a href="references/groups.md">调整评分</a> ·
  <a href="references/sites.md">数据源与补查</a>
</p>

---

把中文、日文或英文番名交给 Anime Finder。它会先认清作品和季度，再分别挑出 **3 个视频版本** 和 **3 套字幕方案**。已经有片源时，告诉它压制组和版本，就能单独找外挂。

> 同一个压制组的旧版带中字，新版却可能只剩英文字幕。Anime Finder 会核对当前发布的说明和文件清单，再去字幕帖里找主包、字体与单集修正。

## 推荐示例

> 2013 年的《Love Live!》第一季想看简中，偏向 VCB 新版，字幕怎么配？

选 **VCB 新版合集，另配千夏简中**。新版移除了旧版中文字幕。第一季共 13 集，212.2 GiB 是两季与剧场版的整包体积。

**视频**

| 视频版本 | 体积 | 随包字幕组 | 语言与形式 |
| :--- | ---: | :--- | :--- |
| **VCB 新版** · HEVC 10bit | 212.2 GiB | 无中字 | 需另配 |
| eldon · BD Remux | 82.2 GiB | 中字未确认 | 建议另配 |
| VCB 旧版 · HEVC 10bit | 32.1 GiB | LoveEcho! × 白月 | 简繁 ASS 外挂 |

**字幕**

| 字幕组 | 语言 | 适配依据 | 附件识别名 |
| :--- | :--- | :--- | :--- |
| **千夏** +2 | 简中 | 旧版 VCB | `…Airota-chs.rar` |
| 澄空 +1 × 华盟 | 中文 | 第一季 BDRip | `[CASO&SumiSora]…[BDRip].7z` |
| 论坛双语重制 | 中日 | 第一季，片源未注明 | `LoveLive!S1μs.zip` |

这三套字幕在新版 VCB 上都需要试轴。先用千夏版检查第一集片头和片尾，对得上再批量应用。

<sub>示例取自公开发布记录。实际查询会附发布页、字幕帖和可用的画面对比链接。候选不足时按实列出。</sub>

## 安装

查询脚本使用 **Python 3.12 标准库**。准备好 Python 和 Git，即可从仓库根目录运行。

```sh
git clone https://github.com/Scholarpei/anime-finder.git
cd anime-finder
```

**作为 Agent Skill 使用**　将整个 `anime-finder` 目录放入客户端的技能目录，保留 [SKILL.md](SKILL.md)、`scripts/` 和 `references/` 的相对位置。客户端加载技能后，用自然语言选择查询范围。

| 想做什么 | 可以这样问 |
| :--- | :--- |
| 视频和字幕一起选 | 帮我比较《相合之物》的 BD 版本，想看简中。 |
| 已有视频，只配字幕 | 我有《孤独摇滚！》的 VCB 版，只找简中外挂和修正包。 |
| 只比较视频 | 只看片源，比较画质和体积，优先 1080p。 |
| 追更 | 这部番哪些组在更？给我最新集数和订阅地址。 |

默认使用对照表。想快速决定，可以在问题后加「极简」取一个首选，或加「双选」看两种选择的取舍。

## 命令行

脚本输出 UTF-8 JSON，方便在终端核对来源或接入其他工具。上面的中文推荐表由 Agent 根据查询结果与 [选择规则](SKILL.md) 生成。

**Windows · PowerShell**

```powershell
& ./scripts/af.cmd run --title '相合之物' --year 2022 --brief
```

**macOS / Linux · Bash**

```bash
PYTHON_BASIC_REPL=1 python3 scripts/query.py run --title '相合之物' --year 2022 --brief
```

| 常用参数 | 用途 |
| :--- | :--- |
| `--mode full` | 默认模式，同时查视频、字幕和可用的画面对比 |
| `--mode video` | 比较片源，保留随包字幕信息 |
| `--mode subs` | 主查 Acgrip 和蜜柑，适合给已有片源配字幕 |
| `--year 2022` · `--type MOVIE` | 按需指定年份或作品类型 |
| `--brief` | 只显示候选和核验摘要 |
| `--save-json result.json` | 同时保存标准结果到新文件，便于后续展开 |

<details>
<summary><strong>同名作品、完整字幕帖和单站重试</strong></summary>

当 `status` 为 `ask` 时，从 `candidates` 核对标题、年份与集数，再用对应的 ID 查询。以下命令从仓库根目录运行。

```powershell
# 按作品 ID 查询
& ./scripts/af.cmd run --bgm-id 333664 --anilist-id 132532 --brief

# 按公开分页读取字幕帖，查看回复中的修正与附件
& ./scripts/af.cmd detail --site acgrip --id 9665 --all-pages

# 只重查一个站点
& ./scripts/af.cmd search --sites mikan --aliases '相合之物' 'Deaimon'
```

若某个来源超时，检查 `sites` 和 `errors`。脚本会保留其他来源的结果。更多参数见 [数据源与补查](references/sites.md)。

</details>

## 推荐依据

- **认准版本**　Bangumi 与 AniList 提供别名、年份、季度和关联作品。Nyaa 与蜜柑提供发布说明、文件规格和合集范围。
- **独立查字幕**　区分内封、硬字幕与随包外挂。Acgrip 的回帖和附件按楼层对应，同一套字幕的简繁版和单集修正合并展示。
- **对比画面**　保留 SeaDex 的 Comparison 入口。字幕评分和视频发布组的优先级可在 [groups.md](references/groups.md) 调整，下一次查询生效。

查询使用公开页面和接口，无需提供论坛登录信息。脚本只读取元数据，字幕时间轴需结合实际视频确认。

<p align="center"><a href="LICENSE">MIT License</a></p>
