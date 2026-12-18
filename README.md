# codex-bridge

一个 Agent Skill：将任务委托给本地 Codex CLI，并按「Antigravity 会话」进行 **1:1 隔离**，以异步方式获取结果。

## 功能特性

- **1:1 会话隔离**：按 `(--project, --session-key)` 绑定 Codex `thread_id`，不同对话互不串话；同一对话自动复用同一 Codex 会话。
- **自动传输选择**：活跃会话走 `codex queue` + rollout 文件监听（macOS 使用原生 kqueue，Windows / Linux 自动使用轮询）；空闲/新会话走 `codex exec` / `codex exec resume`。
- **按任务匹配结果**：排队时为每次委派加上唯一请求标记，只返回匹配该输入和 turn ID 的完成事件。macOS 用 kqueue 监听，其他平台用轮询。无法确认时返回 `timeout`，不把旧任务结果当成新结果；任务可能仍会执行，请先查看会话再考虑重试。
- **会话健康检查**：复用绑定会话前检查闲置时长（默认 24h）与 rollout 大小（默认 5MB），超限时返回确认提示，由用户决定新建或继续复用。
- **上下文交接（Handoff）**：新开会话时可附带上一会话的关键结论摘要，保持任务连续性。
- **会话管理**：支持列举当前/已委托/全部 Codex 会话、手动绑定/解绑、Fork 会话、删除指定会话。
- **多模式输出**：支持 `--json` 结构化输出，便于 Agent 解析。

## 环境要求

- macOS / Windows / Linux（macOS 使用原生 kqueue 监听，其他平台自动切换为轮询）
- Python 3.10+
- 已安装并登录 [Codex CLI](https://github.com/openai/codex)（`codex` 命令可用）

## 安装

### 安装 Codex CLI

如尚未安装 Codex CLI，先通过 npm 或 Homebrew 安装并登录：

```bash
# 方式一：npm
npm install -g @openai/codex

# 方式二：Homebrew（macOS）
brew install --cask codex
```

安装完成后登录：

```bash
codex login
```

### 手动安装

将仓库克隆到 Antigravity skill 目录：

```bash
git clone https://github.com/Wuxb02/codex-bridge.git ~/.gemini/config/skills/codex-bridge
```

### 给 AI 的安装命令

将以下提示直接发送给你的 AI Agent（如 Antigravity）即可自动完成安装：

```text
请帮我安装 codex-bridge skill：
1. 检查 `codex --version`，若未安装则执行 `npm install -g @openai/codex`（或 `brew install --cask codex`）并提醒我执行 `codex login`。
2. 执行 `mkdir -p ~/.gemini/config/skills && git clone https://github.com/Wuxb02/codex-bridge.git ~/.gemini/config/skills/codex-bridge`（若目录已存在则执行 `git -C ~/.gemini/config/skills/codex-bridge pull`）。
3. 确认 `~/.gemini/config/skills/codex-bridge/SKILL.md` 和 `scripts/codex_bridge.py` 存在且可执行。
4. 检查 `python3 --version` 与 `codex --version` 均可用。
```

## 使用方式

安装完成后，直接在对话中用自然语言触发即可，无需手动调用脚本。

### 委托任务给 Codex

```text
让 codex 帮我排查一下这个项目的登录接口为什么会返回 401
```

```text
帮我问一下 codex：这个模块的单元测试应该怎么补充？
```

### 会话管理

```text
查询一下当前项目通过 codex-bridge 委托过的会话列表
```

```text
列出当前对话关联的所有 Codex 会话
```

```text
这个任务跟之前的话题无关了，帮我给 codex 开一个新会话继续做
```

```text
把上一轮 codex 会话的结论整理成交接摘要，在新会话里继续修复这个 bug
```

```text
帮我 fork 一下当前的 codex 会话，然后继续在分支里探索这个方案
```

```text
删除 codex 会话 <UUID>
```

> 说明：Fork 与删除会话仅在用户明确要求时才会执行；会话闲置超过 24 小时或 rollout 超过 5MB 时，Agent 会先向你确认是新建会话还是继续复用。

## 目录结构

```text
codex-bridge/
├── SKILL.md              # Skill 定义与 Agent 使用规则
├── scripts/
│   └── codex_bridge.py   # 核心脚本（会话路由、kqueue 监听、绑定管理）
└── README.md
```
