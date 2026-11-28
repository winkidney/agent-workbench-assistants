# Agent Workbench 助手目录

一个给 [Agent Workbench](https://github.com/winkidney/agent-workbench) 用的助手目录（catalog）：每个文件夹是一个助手的定义——做法（`AGENTS.md`）、设置和定时任务（`assistant.toml`）、脚本（`tools/`，每个都有测试）、技能（`.agents/skills/`）和配置模板（`config.example.toml`）。Claude Code 和 Codex 都能运行它们（同一份做法和技能，两边各自读取）。

这里只有定义，没有任何人的账号、邮件、数据或记录：装上后，助手第一次用时会一步步问你要什么。

| 文件夹 | 助手 | 做什么 |
|---|---|---|
| `mail` | 邮件助手 | 只读获取 IMAP 邮箱的新邮件，你预览、批准后整理，逐封问你怎么处理；回复经你逐字审阅后才发出 |
| `code-reviewer` | Code Reviewer | 找出 GitHub 上等你 review 的 PR，经你同意后审查，批准后才发布意见 |
| `calendar` | 日程助手 | 查询和添加日程（Google 日历、CalDAV、iCal），早上报告当天安排，开始前提醒 |
| `bilibili` | BILIBILI 运营助手 | 投稿包装、每日运营报告、评论整理和回复草稿、选题；方向在设置时填写 |
| `release-watch` | 版本追踪 | 关注 GitHub 项目的新版本，有新版本时告诉你 |
| `site-watch` | 站点巡检 | 定时检查网站能否访问、证书是否快到期 |

## 安装

1. 安装 [Agent Workbench](https://github.com/winkidney/agent-workbench)，以及 Claude Code 或 Codex（至少一个，已登录），并按提示设置好助手（Moss 会随 workbench 一起装上）。
2. 打开 **Settings → Assistants → Add from a catalog**，点 **Browse**：这个目录是默认的。挑一个助手，选好文件夹名和 agent，点 **Install**。
3. 在侧栏点开它，按 **Set up**：它会问你需要什么（邮箱、要关注的仓库、日历……）。密码和令牌用 `uv run ~/assistants/shared/tools/secret.py set <名字>` 自己保存，不会进对话。设置完成后它的定时任务才会打开。

装好的助手：
- **定义来自这个目录**，有新版本时 workbench 会提示，你点了才更新；你改过的文件会问你用新版还是保留你的。
- **你的东西只在你的仓库**：`settings.toml`（你的选择）、`config.toml`、`state/`、`log.md` 和各种记录。没改过的定义文件不会进你的仓库，换电脑时 workbench 按 `assistants.lock.toml` 从这里装回来。

## 分享你自己的助手

任何 git 仓库都可以是助手目录：顶层每个带 `assistant.toml` 的文件夹就是一个助手。把它的地址加到 **Catalogs…** 里，朋友就能从你的目录安装。助手里哪些算定义、哪些算数据，见 Agent Workbench 的 ADR 0031。
