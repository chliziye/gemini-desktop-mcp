# gemini-desktop-mcp

把官方 **Gemini Mac App** 包装成纯本地 `stdio` MCP 服务，供 Antigravity、千问办公、Cursor 或终端脚本以保守、可控的方式委派科研复核与深度分析任务（同时在 [`skills/agy/`](skills/agy/SKILL.md) 附带 Antigravity CLI 单次委派技能 `/agy`）。

> 仅在 macOS 本机运行，不监听网络端口；不含登录凭据、聊天历史或运行账本。只提交本次授权的脱敏文本，不自动上传本地文件。

![MCP 本地架构与 6 个工具全景](images/04-mcp-architecture.png)

---

## 快速上手（3 步）

![三步接入与日常用法预览](images/05-quickstart-preview.png)

**前提**：已打开并登录官方 Gemini Mac App（不最小化、输入框无草稿），并在「系统设置 → 隐私与安全性 → 辅助功能」为宿主应用开启权限。

### 第一步：一键初始化与自检

```bash
python3 manage.py setup
```

一条命令完成三件事：把运行时文件安全同步到 `~/Library/Application Support/GeminiDesktopMCP`（保留已有账本）、打印 MCP 配置片段、并做一次只读连通性与预算检查。

### 第二步：粘贴 MCP 配置到宿主

把上一步输出的 JSON 合并进 Antigravity / Cursor / Claude Desktop 的 `mcp_config.json` 并重载：

```json
{
  "mcpServers": {
    "gemini-desktop-mcp": {
      "command": "/usr/bin/python3",
      "args": [
        "-I",
        "-B",
        "/Users/<你的用户名>/Library/Application Support/GeminiDesktopMCP/server.py"
      ],
      "disabled": false
    }
  }
}
```

### 第三步：对话调用或终端直连

- **在聊天框里用**：先让 AI 调用 `gemini_health` 确认状态与预算，再用 `gemini_ask` 发题；需要补充提问时，用原 `task_id` 调一次 `gemini_continue`。
- **在终端里直接用**：

```bash
# 只读自检（权限、窗口、本地剩余次数）
python3 manage.py doctor

# 发送一次授权任务（自动生成安全 task_id / request_id）
python3 manage.py ask --send "复核合成数据 A=[10,11,9], B=[10,11,99]，以距中位数差>15标异常，返回裸 JSON。"

# 用返回的 task_id 在原会话追问一次
python3 manage.py continue --send <task_id> "比较剔除异常值前后的均值差，说明样本量局限。"

# 查询状态 / 回读最新结果（不发新消息）
python3 manage.py status <task_id>
python3 manage.py result <task_id>
```

---

## MCP 工具速查

| 工具 | 类型 | 参数 | 说明 |
| --- | --- | --- | --- |
| `gemini_health` | 只读 | 无 | 检查权限、App 与窗口状态，并直接附带本地冷却与 1h/24h 剩余次数 |
| `gemini_budget` | 只读 | 无 | 查看本机限流余量与熔断原因（非 Google 账户配额） |
| `gemini_status` | 只读 | `task_id` | 查询本地记录的最近一轮提交状态与轮数 |
| `gemini_result` | 只读 | `task_id` | 从原会话窗口回读最新回复，用于超时核实，绝不重发 |
| `gemini_ask` | 发送 | `task_id`, `request_id`, `prompt` | 新建会话发出首问（上限 32,000 字符） |
| `gemini_continue` | 发送 | `task_id`, `request_id`, `prompt` | 沿用原 `task_id` 与新 `request_id`，最多追问 1 次 |

所有异常与不可用状态均会自动返回静态 `hint` 排障指引（不含正文或窗口内容）。如需底层原始 JSON-stdin 协议调用，可直接使用 [`skills/gemini-desktop/client.py`](skills/gemini-desktop/client.py)。

---

## 科研复核流程与限流保护

![桌面端研究流程](images/02-workflow.png)

所有本机入口共用同一套 SQLite 账本：**全局串行、每次结束至少冷却 60 秒、滚动 1 小时 10 次、滚动 24 小时 30 次、每任务最多首问 + 1 次追问**。

![冷却与熔断恢复](images/03-recovery.png)

- **冷却或达限额（`blocked=false`）**：按 `retry_after_seconds` 等待，不要自动重试。
- **触发熔断（`blocked=true`）**：已暂停全部新发送。请先本人打开 Gemini Mac App 处理验证/提示并确认上一请求已结束，再在终端执行：

```bash
python3 manage.py resume
```

按提示输入 `RESUME` 并通过健康检查后解除暂停（不会返还已用次数或缩短冷却）。

---

## 附带技能与目录结构

![双入口对照](images/01-routes.png)

除主项目 `gemini-desktop-mcp` 外，仓库还附带 [`skills/agy/`](skills/agy/SKILL.md)（通过 Antigravity CLI 个人订阅执行一次性文本委派或查订阅余量；两条路线相互独立）。

```text
gemini-desktop-mcp/
├── manage.py                      # 统一入口：setup / doctor / install / config / resume / ask / continue
├── images/                        # 5 张架构、上手、流程与恢复预览图
└── skills/
    ├── gemini-desktop/
    │   ├── server.py              # 本地 stdio MCP 服务端（6 工具 + 预检聚合 + 静态 hint）
    │   ├── client.py              # 随包 MCP 客户端（兼容 stdin JSON 与 CLI 参数）
    │   ├── Bridge.swift           # macOS 辅助功能桥接
    │   ├── ledger.py              # SQLite 互斥、冷却、限流与熔断账本
    │   ├── resume.py              # 本机交互式人工恢复脚本
    │   └── SKILL.md               # Gemini 桌面协作技能规范
    └── agy/
        ├── guard.py               # Antigravity CLI 订阅守卫与用量回执
        └── SKILL.md               # /agy 单次委派技能规范
```
