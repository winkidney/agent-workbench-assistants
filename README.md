# Agent Workbench 助手合集

一组给 [Agent Workbench](https://github.com/winkidney/agent-workbench) 用的助手：每个助手是一个文件夹，里面有它的做法（`AGENTS.md`）、设置（`assistant.toml`）、脚本（`tools/`，每个都有测试）和技能（`.agents/skills/`）。它们由 Claude Code 或 Codex 运行，按计划自动检查，遇到要你决定的事就停下来问你。

这里只有助手的定义，不含任何人的账号、邮件、数据或记录：每个助手第一次用时会一步步问你要什么，再开始工作。

| 文件夹 | 助手 | 做什么 |
|---|---|---|
| `main` | Moss | 个人助理：一个持续的对话，记住重要的事，帮你建提醒、建新助手、维护 wiki |
| `mail` | 邮件助手 | 只读获取 IMAP 邮箱的新邮件，你预览、批准后整理，逐封问你怎么处理；回复经你逐字审阅后才发出 |
| `code-reviewer` | Code Reviewer | 找出 GitHub 上等你 review 的 PR，经你同意后审查，批准后才发布意见 |
| `calendar` | 日程助手 | 查询和添加日程（Google 日历、CalDAV、iCal），早上报告当天安排，开始前提醒 |
| `bilibili` | BILIBILI 运营助手 | 投稿包装、每日运营报告、评论整理和回复草稿、选题；面向游戏开发、AI 等方向，可在设置里改 |
| `release-watch` | 版本追踪 | 关注 GitHub 项目的新版本，有新版本时告诉你 |
| `site-watch` | 站点巡检 | 定时检查网站能否访问、证书是否快到期 |

## 开始使用

1. 安装 [Agent Workbench](https://github.com/winkidney/agent-workbench)，以及 Claude Code 或 Codex（至少一个，已登录）。
2. 把这个仓库克隆到 `~/assistants`（workbench 设置助手时的默认文件夹）：

   ```sh
   git clone https://github.com/winkidney/agent-workbench-assistants.git ~/assistants
   cd ~/assistants && git remote remove origin   # 之后的提交只留在你这里
   ```

   想备份到自己的 GitHub，就新建一个**私有**仓库并 `git remote add origin <你的仓库>`：助手的记录和状态会进这个仓库。
3. 打开 workbench，按提示设置助手（**Set up**）：**Folder** 保持 `~/assistants`，选你用的 agent 和语言。仓库里已有的助手原样保留，workbench 只补上缺少的共享文件。
4. 在侧栏点开一个助手，按 **Set up** 开始设置：它会问你需要什么（邮箱、要关注的仓库、日历……），密码和令牌用下面的命令自己保存，不会进对话。设置完成后，它的定时任务（routine）才会打开。

用不到的助手可以在它的设置里关掉，或者直接删掉文件夹。

## 密码和令牌

各助手的密码、应用专用密码和令牌都存在 `~/.config/assistant/secrets/`（只有你能读），不进这个仓库。保存一个：

```sh
uv run ~/assistants/shared/tools/secret.py set <名字>
```

助手会告诉你该用什么名字。仓库的 pre-commit 检查和 `.gitignore` 也会挡住误提交的凭据。

## 改成你自己的

- 每个助手的做法写在它的 `AGENTS.md` 里，改了就生效；`assistant.toml` 里的名字、描述、图标和定时任务改完后，在 Moss 的菜单里点 **Reload assistants**。
- 想要新的助手，直接跟 Moss 说："帮我做一个周报助手"。
- 脚本在各自的 `tools/` 下，测试：`cd <助手> && python3 -m unittest discover -s tools`。
