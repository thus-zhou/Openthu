# Openthu

**让 AI 助手在你自己的电脑上，用你自己的账号，安全地读取清华校园服务。**

Openthu 是一个本机运行的 MCP 服务和命令行工具。装好以后，Claude Code、Codex、Cursor 等 agent 可以替你查网络学堂作业、课表考试成绩、图书馆借阅与座位、体育场馆预约、校园卡与电费，或检索知网；所有凭据都加密留在本机，不经过任何第三方服务器。

> 这是独立社区项目，与清华大学官方无隶属关系。软件以 MIT 许可证开放，所有人下载、修改和分发；各校园服务仍以使用者本人的账号、资格和学校官方规则为准。

**版本状态：已发布 0.1.0 预览版；仓库当前打包 0.2.0，属于未发布候选。** 真实校园登录目前只支持 Windows（当前用户 DPAPI 加密）；Linux/macOS 可做开发与离线测试。

---

## 目录

- [能做什么](#能做什么)
- [隐私与安全设计](#隐私与安全设计)
- [快速开始（Windows 日常使用）](#快速开始windows-日常使用)
- [接入 agent](#接入-agent)
- [命令行](#命令行)
- [开发者入门](#开发者入门)
- [配置与路径](#配置与路径)
- [能力边界](#能力边界)
- [文档索引](#文档索引)

## 能做什么

| 领域 | 内容 | 方式 |
|---|---|---|
| 网络学堂 | 课程、公告、作业（未交/已交/已批）、课件下载、教学日历 | 只读 |
| 学业 | 课表、考试安排、成绩（成绩需本人明确要求） | 只读 |
| 图书馆 | 借阅、座位与研讨间预约查询；预约创建/取消 | 读 + 经确认的写 |
| 体育 | 场馆订单查询；预约创建/取消 | 读 + 经确认的写 |
| 校园生活 | 校内新闻、宿舍电费、校园网流量与在线设备、校园卡余额与流水、清华云盘 | 只读 |
| 待办与日程 | 跨服务汇总待办；统一日程、增量变化、ICS/Markdown/JSON 导出 | 只读 + 本地文件 |
| 学校模型 | 清华 DeepSeek（madmodel）对话 | 调用 |
| 任意页面 | 读取清华 HTTPS 页面（含经 WebVPN 的 HTTP 教务站）；以机构身份检索知网 | 只读 |

完整的登记操作、阻塞原因和真实验证程度见 [能力与验证状态](docs/CAPABILITIES.md) 与 [MCP 工具与登记操作](docs/TOOLS.md)（29 个工具）。

## 隐私与安全设计

Openthu 处理的是你的个人校园数据，设计上遵循以下原则：

- **凭据只在本机。** 统一认证密码与会话用 Windows 当前用户 DPAPI 加密（Linux 用外部密钥文件 + AES-256-GCM）。不上传、不同步、不交给 agent；agent 永远不需要、也不应向你索要密码。
- **密码只提交给学校。** 登录只向 `id.tsinghua.edu.cn` 提交凭据；二次认证（MFA）和滑块验证码始终交给你本人完成。
- **默认只读。** 预约、取消等写操作必须走「准备预览 → 你确认 → 执行 → 核对平台记录」四步，准备不等于提交，agent 不能自行授权。作业正式提交与校园卡充值、挂失、改密码等没有入口。
- **成绩需明确要求。** 成绩查询必须带 `user_requested_grades=true`，避免被顺带读取。
- **校外访问隔离。** 打开校外网站时使用不带清华 Cookie 的空白会话，所有连接经本机过滤代理，只允许公网 443 加密连接，无法借跳转访问本机或内网。
- **本地看板只绑定回环地址**（`127.0.0.1`），只提供只读接口。
- **仓库不含个人数据。** 测试全部使用合成数据；`python scripts/privacy_scan.py` 会在提交和发布前扫描秘密、用户目录、主机地址等。`.gitignore` 排除了状态目录、加密文件、Cookie 和凭据文件。

报告问题时请勿附上真实姓名、学号、电话、私人路径或完整认证 URL，详见 [隐私与安全](SECURITY.md)。

## 快速开始（Windows 日常使用）

需要 Python 3.12 或 3.13、Node.js 24、Git。

```powershell
git clone https://github.com/thus-zhou/Openthu.git
cd Openthu
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[browser]"
python scripts/dev.py setup-node
python -m playwright install chromium
python scripts/dev.py doctor
```

然后完成一次本人登录（按提示在官方页面完成二次认证）：

```powershell
openthu login
```

试一下：

```powershell
openthu query --service learn --operation courses
```

可选：保持会话不掉线。`openthu keepalive --relogin` 每次访问一遍信息门户和网络学堂，掉线时用本机已存凭据限次重登（遇到二次认证会停下等你处理）；`scripts/keepalive_task.ps1` 可把它注册为 Windows 计划任务。

## 接入 agent

Openthu 是 stdio MCP 服务，只需填一个启动命令，无需环境变量：

```json
{
  "mcpServers": {
    "openthu": {
      "command": "<仓库路径>\\.venv\\Scripts\\openthu-mcp.exe"
    }
  }
}
```

Claude Code 也可以直接添加：

```powershell
claude mcp add openthu --scope user -- "<仓库路径>\.venv\Scripts\openthu-mcp.exe"
```

同一台电脑上的所有 agent 共用同一份加密凭据和登录状态。Codex、DeepSeek Harness 等的写法见 [接入任意本机 agent](docs/CONNECT_AGENTS.md)。云端或纯网页版 agent 连不到你的电脑，无法接入。

## 命令行

`openthu` 保留原有 `services`、`discover`、`login`、`read`、`courses`、`model` 子命令，另有：

| 命令 | 作用 |
|---|---|
| `openthu describe [--service ID]` | 列出服务的登记操作、可用状态和阻塞原因 |
| `openthu health [--service ID]` | 本地能力健康，只读静态登记，不探测真实站点 |
| `openthu query --service ID --operation OP [--parameters JSON\|@file] [--cursor C] [--page-size N]` | 执行一个已登记的只读查询 |
| `openthu agenda [--start-date D] [--end-date D] [--export PATH] [--format ics\|markdown\|json]` | 统一日程；导出只写本地文件，须用绝对路径 |
| `openthu dashboard [--port N] [--check]` | 启动本地只读看板（`http://127.0.0.1:8765/`） |
| `openthu keepalive [--relogin] [--notify]` | 保持 info 与网络学堂会话 |

离线演示：`openthu services --query 图书馆` 只读随程序提供的服务目录，不需要登录。

迁移说明：原来的位置参数 `operation` 现在是子命令，全局参数写在子命令之后；成功输出新增顶层 `command` 字段；错误对象带 `category`、`retryable`、`automatic_replay_allowed`、`user_action`。旧调用如 `openthu read --url ...` 仍按原字段返回。

## 开发者入门

云端或 Linux 开发机可以完成全部离线开发与测试，不访问校园账户：

```sh
python -m venv .venv
. .venv/bin/activate          # PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pip install -e .
python scripts/dev.py setup-node
python -m playwright install chromium
python scripts/dev.py doctor  # 分类自检，输出已脱敏，可直接贴到 Issue
python scripts/dev.py check   # 诊断 + 隐私扫描 + 编译 + MCP 冒烟
python scripts/dev.py test    # 完整测试（请用它而不是裸 pytest）
```

安装 wheel/sdist 后用 `openthu-doctor` 自检。贡献流程见 [贡献指南](CONTRIBUTING.md)，架构与代码入口见 [完整开发交接](docs/HANDOVER.md)。

## 配置与路径

优先级：命令行参数 > `OPENTHU_*` 环境变量 > 本机 JSON 配置文件 > 安全默认值。秘密只能通过 `OPENTHU_SECRET_<NAME>` 环境变量读取，不进入配置文件。

- 配置文件：Windows `%APPDATA%\Openthu\config.json`，Linux `$XDG_CONFIG_HOME/openthu/config.json`；可用 `--config PATH` 指定，示例见 [`configs/openthu.example.json`](configs/openthu.example.json)。
- 状态目录默认在代码库之外（Windows `%LOCALAPPDATA%\TsinghuaAssistant`），不能指向源码、`.git` 或密钥目录。
- Linux 加密存储需要 `THU_SECURE_KEY_FILE`（`0600` 密钥文件，用 `thu_assistant.secure_store.create_key_file()` 创建）与 `THU_SECURE_DATA_DIR`，两者必须分开；缺少密钥时拒绝写入，不会退化为明文。

完整说明见 [安装与配置](docs/INSTALL.md) 与 [升级与回退](docs/UPGRADE.md)。

## 能力边界

- 「已实现」「已登记」「真实业务有证据」是三件不同的事；`PARTIAL`、`UNKNOWN`、`PENDING_PAYMENT`、`PENDING_APPROVAL` 都不是成功。
- 登录一个站点不代表所有服务都可用；页面可读、已登录、业务成功要分开看。
- 网络学堂作业提交没有已验证接口，目前阻塞；图书馆续借只能准备并移交官方页面。
- 知网只做检索与阅读摘要，不下载全文、不批量抓取。
- 校园邮箱（Coremail）需要独立密码，不在支持范围内。

## 文档索引

| 文档 | 内容 |
|---|---|
| [用户手册](docs/USER_GUIDE.md) | 安装、认证、查询、看板、日程、资料中心、图片输入与授权办理 |
| [接入任意本机 agent](docs/CONNECT_AGENTS.md) | 各 agent 的配置写法 |
| [能力与验证状态](docs/CAPABILITIES.md) | 每个登记操作的实现、环境、协议和真实证据 |
| [MCP 工具与登记操作](docs/TOOLS.md) | 29 个工具与旧别名 |
| [安装与配置](docs/INSTALL.md) | 诊断分类、配置优先级、构建 |
| [升级与回退](docs/UPGRADE.md) | 配置、密钥、会话与未决事务的迁移 |
| [完整开发交接](docs/HANDOVER.md) | 架构、接口契约、已知限制 |
| [维护与发布](docs/MAINTENANCE.md) | Release、问题管理、回滚 |
| [开发计划](docs/ROADMAP.md) · [更新记录](CHANGELOG.md) | 路线图与版本变化 |
| [隐私与安全](SECURITY.md) · [第三方许可](THIRD_PARTY.md) | 安全约定与第三方代码 |

Python 包名为 `openthu`；为兼容既有客户端保留 `thu_assistant`、`learn_assistant` 导入与原命令名，MCP 协议标识保留 `tsinghua-assistant`。

## 许可证

[MIT](LICENSE)
