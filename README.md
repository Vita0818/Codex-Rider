# Codex-Rider

一个面向 **Antigravity** 与 **Claude Desktop / Claude Code** 的双平台本地插件，实现 **「Gemini / Claude 骑 GPT」** 协同工作流：

- **对人说人话（Gemini in Antigravity / Claude in Claude Desktop）**：负责日常沟通、澄清模糊想法、方案权衡、整理硬核任务单、以及把结果翻译成清晰的人话汇报。
- **对 GPT 说机器语（Codex CLI on ChatGPT Pro）**：负责高强度重活——大仓库只读排查、代码编写与重构、测试调试循环、深度代码审查，并在同一条线程里持续微调。
- **共享守护进程 + 实时监督与中途纠偏（v0.3+）**：默认直连本机共享 `codex app-server --managed-daemon`（RFC 6455 WebSocket over `AF_UNIX`），运行中的会话**实时出现在终端 `codex agents` 控制台**，随时可围观/接管；同时支持在 Antigravity 中直接用 `steer`（`turn/steer` 中途纠偏）和 `interrupt`（`turn/interrupt` 立刻刹停）实时干预，并用 `open`（`codex://threads/<id>`）直达桌面端。
- **锁文件守卫 & 项目兄弟会话对齐命名**：`resume` 前自动检测 `~/.codex/thread-writer-locks/<id>.lock`；若原会话被 ChatGPT 桌面端锁定，直接报错（退出码 `42`）并询问用户退出桌面端或允许另开新会话，绝不擅自新开线程。在项目目录下新建会话时，可通过 `siblings` 或 `--codex-name`（省略 `--title` 自动启用）自动参考同项目兄弟会话的命名方式给新会话命名。
- **桌面端 & iOS 远程控制无缝联动**：原生以交互源（`source = vscode`）写入 `~/.codex` 并自动用 `thread/name/set` 命名；**不传 `--cwd` 时默认按桌面端习惯在 `~/Documents/Codex/YYYY-MM-DD/<slug>` 下建立无项目自由对话**（iOS 远程控制不会将其归进文件夹），同时支持 `threads --from-desktop` 接管桌面端现有线程。
- **一键开关**：打包为原生 Antigravity 插件，想切回纯 Gemini 时在插件页一键关闭即可，不污染全局配置与项目 Git 仓库。

## 目录结构

```text
Codex-Rider/
├── plugin.json                             # Antigravity 插件清单
├── .claude-plugin/
│   ├── plugin.json                         # Claude Code / Claude Desktop 插件清单
│   └── marketplace.json                    # Claude 插件市场索引（支持直接从 GitHub 安装）
├── hooks/
│   ├── hooks.json                          # Claude SessionStart 钩子（自动注入分工协议，Antigravity 不加载）
│   └── session_start.py                    # 将 rules/AGENTS.md 动态适配后注入 Claude 会话
├── assets/logo.svg                         # 插件图标
├── rules/
│   └── AGENTS.md                           # 常驻分工协议（Antigravity 原生加载，Claude 由 SessionStart 注入）
└── skills/
    └── codex-bridge/
        ├── SKILL.md                        # Codex CLI 操控手册（按需加载）
        └── scripts/
            └── codex_bridge.py             # 桥接脚本（直连共享守护进程、管线程、锁守卫、兄弟命名）
```

## 默认模型分档（全系默认 `max`，自动路由仅用 Sol / Terra / Luna）

| 档位 (`--tier`) | 默认模型 | 上下文 | 默认推理 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| `easy` / `luna` | `gpt-6-luna` | 272K | `max` | 单文件小改、轻量脚本、简单排查与配置调整 |
| `standard` / `sol` *(默认主力)* | `gpt-6.2-sol` | 500K | `max` | 常规及复杂开发、多文件改动、大型仓库通读、排错重构、Code Review（可将合适子任务外包给 `Terra` / `Luna` 子代理） |
| `visual` / `terra` | `gpt-6.1-terra` | 500K | `max` | 带截图（`-i`）的 UI / 排版诊断与多模态任务 |
| `astra` *(仅明确指定时使用)* | `gpt-6.2-astra` | 272K | `max` | **不会自动选用**，仅在用户明确要求 Astra 时通过 `--tier astra` 指定 |
| `config` | 继承 `~/.codex/config.toml` | — | 继承 | 完全跟随你本机 Codex 默认设置 |

> 如需自定义各档位映射，可在 `~/.gemini/antigravity/codex-bridge/config.json` 中覆盖（无需修改源码）：
>
> ```json
> {
>   "default_effort": "max",
>   "tiers": {
>     "easy": "gpt-6-luna",
>     "standard": "gpt-6.2-sol",
>     "visual": "gpt-6.1-terra",
>     "astra": "gpt-6.2-astra"
>   }
> }
> ```

## 安装与开发联动

前提：本机已安装 Codex CLI（独立版、daemon 版或 ChatGPT 桌面端内置版均可），且已完成 `codex login`。

### Antigravity

将仓库软链到 Antigravity 全局插件目录即可热加载：

```bash
ln -s /path/to/Codex-Rider ~/.gemini/config/plugins/codex-rider
```

### Claude Desktop（Code 标签页） / Claude Code

**方式 A：本地源码软链（推荐开发与双端同步，与 Antigravity 共用同一份源码，自动以 `codex-rider@skills-dir` 加载）**

```bash
ln -s /path/to/Codex-Rider ~/.claude/skills/codex-rider
claude plugin list
```

**方式 B：从 GitHub 市场安装**

```bash
claude plugin marketplace add Vita0818/Codex-Rider
claude plugin install codex-rider@codex-rider
```

> 随时可用 `claude plugin disable codex-rider@skills-dir` / `enable` 开关插件。注：依赖本机 Bash 与 `~/.codex` 共享守护进程的能力在 Claude 桌面端的 **Code (`</>`)** 模式与终端 `claude` 下完整生效。

验证环境：

```bash
python3 /path/to/Codex-Rider/skills/codex-bridge/scripts/codex_bridge.py doctor
```

## 常用桥接命令

```bash
BRIDGE="$HOME/.gemini/config/plugins/codex-rider/skills/codex-bridge/scripts/codex_bridge.py"

# 1. 无项目 / 自由对话联网调研（不传 --cwd，自动落在 ~/Documents/Codex/YYYY-MM-DD/<slug>）
python3 "$BRIDGE" start --sandbox read-only --search --title "对标 Qwen4-35B-A3B 跑分" --label "qwen4-benchmark" --prompt "..."

# 2. 指定项目仓库编码（默认 standard / max / workspace-write）
python3 "$BRIDGE" start --cwd /path/to/repo --title "调整阅读页行宽与段距" --label "fix-spacing" <<'EOF'
Goal: ...
Constraints: ...
Verification: ...
EOF

# 3. 同一线程继续微调
python3 "$BRIDGE" resume --cwd /path/to/repo --prompt "行宽可以，段距稍微收紧一点"

# 4. 独立只读 Code Review（默认 standard / gpt-6.2-sol / max）
python3 "$BRIDGE" review --cwd /path/to/repo --uncommitted

# 5. 实时查看共享守护进程上正在跑的线程 & 中途转向/刹停
python3 "$BRIDGE" active
python3 "$BRIDGE" steer --thread <thread_id_or_prefix> --message "方向微调：不要改字号，只收紧段距"
python3 "$BRIDGE" interrupt --thread <thread_id_or_prefix>
python3 "$BRIDGE" open --thread <thread_id_or_prefix>

# 6. 查看同项目兄弟会话命名风格 / 重命名已有线程的侧边栏标题
python3 "$BRIDGE" siblings --cwd /path/to/repo
python3 "$BRIDGE" rename --thread <thread_id_or_prefix> --title "新的简洁标题"

# 7. 查看桥接线程或 ChatGPT 桌面端现有线程
python3 "$BRIDGE" threads
python3 "$BRIDGE" threads --from-desktop --limit 10
```

## 状态与日志存放

所有运行状态与完整日志均存放在 `~/.gemini/antigravity/codex-bridge/`（**绝不污染目标项目仓库**）：

- `state.json`：按工作目录记录的活跃 `thread_id` 与元数据
- `runs/*.jsonl`：完整 Codex JSONL 事件流归档
- `runs/*.last.md`：每轮 Codex 的完整最终回复

## License

MIT
