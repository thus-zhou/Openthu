# 把 Openthu 接到任意本机 agent

Openthu 是一个本机运行的 MCP 服务（stdio）。能启动本机 MCP 服务的 agent 都能接入，例如 Claude Code、Codex、Cursor、DeepSeek Harness。云端或纯网页版的 agent 连不到你的电脑，接不了。

## 前提

在这台电脑上装好 Openthu（见 [README](../README.md) 的快速开始），并完成过一次登录：

```powershell
openthu login
```

账号凭据加密保存在当前 Windows 用户下。同一台电脑上的所有 agent 共用这份凭据和登录状态，不必逐个登录，也不要把密码交给任何 agent。

## 只需要一个命令

接入时只填启动命令，不需要环境变量和参数：

```text
<仓库路径>\.venv\Scripts\openthu-mcp.exe
```

找出本机的实际路径：

```powershell
(Get-Command openthu-mcp).Source
```

（先激活仓库的虚拟环境；或直接拼出 `<仓库路径>\.venv\Scripts\openthu-mcp.exe`。）

服务会自己找到 Python、Node.js 和仓库里的辅助文件。只有 Node.js 装在少见的位置时，才需要加环境变量 `THU_NODE=<node.exe 的完整路径>`。

## 常见 agent 的写法

### 通用 JSON（Claude Code、Cursor、Cline 等）

```json
{
  "mcpServers": {
    "openthu": {
      "command": "<仓库路径>\\.venv\\Scripts\\openthu-mcp.exe"
    }
  }
}
```

Claude Code 也可以用命令添加：

```powershell
claude mcp add openthu --scope user -- "<仓库路径>\.venv\Scripts\openthu-mcp.exe"
```

### Codex（`~/.codex/config.toml`）

```toml
[mcp_servers.openthu]
command = '<仓库路径>\.venv\Scripts\openthu-mcp.exe'
```

### DeepSeek Harness（`~/.dsh/profiles/desktop/cordis.patch.yml`）

在文件里已有的 `- insert:` 列表下加一项；没有这个列表就新建一个。新的一项必须放在 `insert` 里，否则会被当成修改已有项而跳过：

```yaml
- insert:
    - id: mcp-openthu
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: "openthu"
        transport: "stdio"
        command: '<仓库路径>\.venv\Scripts\openthu-mcp.exe'
        args: []
        env:
          PYTHONUTF8: "1"
```

改完重启 DeepSeek Harness。工具会以 `mcp__openthu__<工具名>` 出现。

## 接好后怎么用

直接用自然语言提要求，例如：

- “帮我登录清华” → agent 调用 `login`
- “我这学期的课表” → `query_service(service_id="academics", operation="timetable")`
- “网络学堂还有哪些作业没交” → `get_todos`
- “在知网查一下水资源与全球变化的论文” → `browser_open(service_id="cnki")`，会弹出浏览器窗口

服务在握手时会把用法和规则告诉 agent，没装 Skill 的 agent 也知道先查登录状态、写操作要先预览。

## 需要你自己处理的情况

- 返回 `TWO_FACTOR_REQUIRED`：在弹出的页面或手机上完成学校的二次认证。
- 滑块验证码：在弹出的浏览器窗口里自己拖动。
- 预约、取消、提交等操作：agent 只会生成预览，确认后才执行。

## 排查

```powershell
openthu-doctor
```

它检查 Python、Node.js、浏览器和登录状态。agent 里看不到工具时，先确认上面的命令路径能在 PowerShell 里直接运行。
