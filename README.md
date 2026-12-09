# 差旅 Agent

面向中文差旅的命令行 Agent。根据出行日期、预算、会议时间和住宿位置，结合 12306 余票、酒店房态、天气和市内接驳生成行程方案。`/confirm` 将选中的方案保存到本地。

业务代码集中在 [travel_agent.py](travel_agent.py)。`uv` 通过 [.python-version](.python-version) 默认选择 Python 3.12，从 [pyproject.toml](pyproject.toml) 读取依赖，并使用 [uv.lock](uv.lock) 中锁定的版本。

## 快速开始

### 模拟模式

安装 `uv` 后，在项目根目录运行下面的命令。Windows PowerShell 和 CMD 都适用。

```powershell
uv run --locked travel_agent.py --demo
```

启动时按提示输入用户名，直接回车使用 `local`。在 `>` 提示符后输入一段包含未来日期的差旅需求，例如「12月31日从杭州去广州，1月3日回来，帮我安排行程」。被问及住宿位置时，可以回复「住宿位置：广州会展中心」或「全市都可以」。模拟模式跳过 `.env` 并使用模拟数据。

### 正式模式

首次运行时，在项目根目录将 [.env.example](.env.example) 复制为 `.env`。如果已有 `.env`，直接编辑它。

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

在 `.env` 中填入自己的 DeepSeek 密钥。酒店和地图供应商配置见「[在线数据源](#在线数据源)」。

```dotenv
DEEPSEEK_API_KEY=你的真实密钥
```

```powershell
uv run --locked travel_agent.py
```

默认模型为 `deepseek-flash`。可在 `.env` 中设置 `DEEPSEEK_MODEL` 和 `DEEPSEEK_BASE_URL`。进程环境变量优先于文件中的同名值。可以使用 `--user 张三` 直接选择用户名。`doctor`、`--query`、`--source` 和 `--mcp` 可用于自动化，省略 `--user` 时使用 `local`。

## 使用

- 在输入提示符下可用 `/help` 查看命令，用 `/exit` 退出。也可直接输入「鄂州这几天天气怎么样」或「查看已确认行程」。
- 输入中文查询，或用 `/plan JSON` 直接创建铁路行程。日期采用 `YYYY-MM-DD`，日期时间按北京时间理解。常用字段为 `origin`、`destination`、`departure_date`、`return_date`、`origin_address`、`venue`、`arrival_by`、`return_after`、`travelers`、`rooms`、`budget_cny`、`hotel_limit_cny`、`check_in` 和 `check_out`。单程用 `round_trip: false`，无需住宿用 `lodging: false`。
- 需要住宿但缺少位置时，Agent 会追问会场全名、具体地址或附近的地铁站、地标，并保留已填写的信息。可以回复「住宿位置：虹桥火车站」或「全市都可以」。`/plan` 中，实际会场填 `venue`，住宿参考点填 `hotel_area`，接受全市查询可填 `hotel_area_flexible: true`。
- `/resume [工作流 ID]` 恢复查询，`/refresh [工作流 ID]` 刷新库存、报价和天气，`/confirm 工作流ID 序号` 保存选中的方案。`/history` 查看历史和偏好。
- 输入「上海天气」或 `/weather 上海` 看实况和未来几天的预报。查某天用 `/weather 上海 YYYY-MM-DD`，其中日期换成实际出行日。`/weather` 可以直接查，无需 DeepSeek。
- 天气支持中国大陆地级市和直辖市，可输入 `鄂州`、`鄂州市`、`湖北省鄂州市` 或 `鄂州，湖北`。查询区、县、县级市和乡镇时，填写其所属地级市或直辖市。
- 行程按门到门计算，包含出发地到车站、进站预留、车站到会场或酒店，以及返程接驳。可通过高德 MCP 核对路线，缺少实测路线时会标明估算。
- 住宿方案单独显示去程实际到达站至酒店的驾车用时、高德路线链接及预计到店时间。预计到店时间包含出站和适用的天气预留。高德查不到这段路线时会标明待核实。
- 行程显示出发地和目的地的天气。遇到雨雪、雾或大风，受影响的接驳段按每日预报加 15 或 30 分钟估算，并用调整后的门到门时间判断能否赶上会议及返程。预报未覆盖出行日期时，可在临近出发时刷新。
- 开会行程会确认首场会议的日期及时间。只给出会议天数时，会追问返程日期。费用比较使用同一口径的报价，住宿或接驳尚无价格时会标明总费用待核实。

## Agent 架构与行程算法

1. **意图路由。** 固定表达和正则优先识别明确的单项查询，例如「上海明天的天气」。命中后执行对应工具，由模型组织答复。组合、歧义及依赖上文的请求进入 DeepSeek 工具循环。归档中的 `origin: rule` 表示由本地规则选中了工具。
2. **工具循环与多轮补全。** `httpx.AsyncClient` 直接向 DeepSeek 的 `/chat/completions` 发送 OpenAI 兼容格式的请求。Pydantic 生成工具参数的 JSON Schema，并校验模型返回的 `tool_calls` 参数。程序执行工具，再把结果交回模型。`plan_trip` 将用户提供的字段合并到行程草稿，缺项时追问，字段齐备后启动行程工作流。
3. **查询和组合。** 工作流用 `asyncio` 并发查车票、酒店和天气，再为候选站点与酒店查询接驳。每个方向最多保留 4 个不同车次，住宿最多保留 5 家候选酒店。用 `itertools.product` 枚举去程、返程和酒店组合，依照预算、住宿上限和可核实的时间约束筛选，并按库存、报价完整度、门到门用时和住宿偏好给出方案。结果的比较范围由这批候选决定。
4. **结果复用与追踪。** MCP Python SDK 处理高德、RollingGo 等 MCP 连接。工作流把成功的查询写入 `journal.jsonl`，恢复时复用有效结果。Hooks 在工具调用前检查权限，在调用后保存完整结果并按设置显示终端预览。

## 本地记忆和工具记录

正式运行使用 `data/<用户名>/`，模拟运行使用 `data/demo/<用户名>/`。`--session` 可在同一用户名下切换会话，`--data-dir` 可设置数据根目录。`.env`、其他本地环境配置和 `data/` 由 `.gitignore` 忽略。公开的 `.env.example` 模板可以随代码提交。

| 内容 | 默认位置 |
|---|---|
| 长期记忆 | `data/<用户名>/memory/MEMORY.md` 为索引，`memory-*.md` 保存从对话提取的长期记忆，`preference-*.md` 保存明确设置的偏好 |
| 已确认行程 | `data/<用户名>/trips/<工作流ID>.json`，执行 `/confirm` 时创建 |
| 会话原文、待补字段 | `data/<用户名>/sessions/default/transcript.jsonl` 和 `state.json` |
| 当前上下文、摘要和快照 | `data/<用户名>/sessions/default/context.json`、`summary.json` 和 `transcripts/`。裁剪或摘要前，消息与工具结果引用会写进快照 |
| 工具调用参数和完整结果 | `data/<用户名>/sessions/default/tool-results/<ID>.json`，包括高德和 RollingGo 等 MCP 的实际工具调用 |
| 工作流查询缓存和方案 | `data/<用户名>/runs/<工作流ID>/journal.jsonl` 和 `output.json` |

正式对话结束后，DeepSeek 从近期对话提取长期偏好、可复用反馈、项目事实和参考资料。程序校验候选，过滤临时限制和重复记录。积累至少 10 条自动提取的记忆时，会尝试合并整理。下次进入工具循环时，DeepSeek 从索引选出最多 5 条相关记忆，选择失败时退回关键词匹配。

完整工具结果通过 `PostToolUse` 落盘。单条结果超过 30,000 字符时，给模型预览和 `result_id`，工具批次另有 200,000 字符预算。历史达到 50 条消息时归档中段，保留开头和近期消息。上下文超过 50,000 字符时，先缩短较早的工具结果和过长的预览，仍超限才请模型生成摘要。模型返回上下文超限时，系统会归档、摘要后重试一次，并保留本轮请求。可用 `/compact` 手动归档并生成摘要，完整工具结果可通过 `read_tool_result` 分段读取。

工具调用经 `PreToolUse` 检查。可以在 `agent.hooks` 上注册 `UserPromptSubmit`、`PreToolUse`、`PostToolUse` 和 `Stop` 回调，通过 `PreToolUse` 返回原因来阻止调用。

终端通过 `[MCP 差旅工具]`、`[MCP 高德]` 或 `[MCP RollingGo]` 等标签显示工具名、调用状态和耗时，模型根据结果用自然语言回答。MCP 归档记录包含 `origin: mcp`、服务名、调用参数和结果。默认关闭工具结果预览。用 `/tools preview` 或 `--tool-output preview` 开启预览，`/tool-result ID` 可预览指定归档，每条预览最多 500 字符。调用日志和自动预览写到标准错误，`--source` 的完整 JSON 写到标准输出，供脚本读取。

可以用中文让 Agent 列目录、读文件、创建文件或局部修改 UTF-8 文件，也可直接输入命令：

```text
/tool list_files {"path":"."}
/tool write_file {"path":"notes/上海行程.md","content":"# 上海差旅\n"}
/tool read_file {"path":"notes/上海行程.md"}
```

文件操作以脚本所在项目为根目录，可读取当前用户名目录中的差旅记录。凭据文件以及依赖、版本控制和本地运行配置目录不能通过工具读取。`data/` 记录由记忆和行程工具管理。`write_file` 默认新建文件，局部修改用 `edit_file`。终端工具归档和打印可能包含行程资料和读取的文件内容。

## 在线数据源

| 数据 | 配置 |
|---|---|
| 铁路 | 直接查 12306 官网余票及候选车次票价。无需额外凭据。 |
| 天气 | Open-Meteo 提供中国大陆地级市和直辖市实况及今天起最多 16 天的预报。公开接口供个人非商业用途，无需密钥。 [Open-Meteo 文档](https://open-meteo.com/en/docs) |
| 酒店（RollingGo） | 申请时在「入驻身份」选「开发者」，服务节点选「中国大陆」。登录合作伙伴后台，在「分销链接」查找 API Key。将 `ROLLINGGO_API_KEY=mcp_你的密钥` 填入同目录 `.env`。「个人」入口面向 Skill 安装。 [RollingGo 注册页](https://partner.rollinggo.cn/register) · [入驻身份说明](https://travelportal-partner-center.dida.com/register?lang=zh) · [官方接入说明](https://global.rollinggo.store/docs/mcp-docs/quick-start/) |
| 酒店 | `BOOKING_API_KEY`、`BOOKING_AFFILIATE_ID`。可设置 `BOOKING_CITY_IDS`，内容为城市名到 Booking.com 城市 ID 的 JSON 映射。提供会场和高德凭据时可按会场坐标查周边。 |
| 地图 | `AMAP_API_KEY` 或 `AMAP_MCP_URL`。 |
| 自有酒店 MCP | `TRAVEL_INVENTORY_MCP_URL`，可选 `TRAVEL_INVENTORY_MCP_TOKEN`。提供 `search_hotels`，按脚本中的 `Lodging` 输入模型与 `Hotel` 输出模型返回 `hotels` 数组。金额以人民币计，覆盖全部房间和入住日期。 |

### 高德地图和天气试查

- 高德开放平台进入「应用管理」，创建应用，添加 Key 时把服务平台选为「Web 服务」。将生成的 Key 填入 `AMAP_API_KEY`。脚本用该 Key 连接高德 MCP。 [高德控制台](https://console.amap.com/dev/key/app) · [高德创建 Key 指南](https://lbs.amap.com/api/mcp-server/create-project-and-key)

```dotenv
AMAP_API_KEY=你的高德Web服务Key
```

填写后可在 Windows PowerShell 中分别试查一次：

```powershell
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
@{city='上海'; day=(Get-Date).AddDays(1).ToString('yyyy-MM-dd')} | ConvertTo-Json -Compress | uv run --locked travel_agent.py --source get_weather --parameters -
@{city='上海'; origin='上海虹桥站'; destination='国家会展中心（上海）'} | ConvertTo-Json -Compress | uv run --locked travel_agent.py --source ground_route --parameters -
```

```cmd
uv run --locked travel_agent.py doctor
uv run --locked travel_agent.py --mcp
```

第一条检查 MCP 工具及配置。第二条以 stdio 方式提供 MCP Server，也可加 `--demo` 使用模拟数据。CLI 可用 `--source 工具名 --parameters JSON` 单独检查数据源。

酒店依次使用自有酒店 MCP、Booking.com、RollingGo。RollingGo 酒店查询通过房型详情计算全程含税价，只有首夜参考价时会标记为待核实。

## 开发与测试

在项目目录可通过 `uv` 运行回归测试。

```cmd
uv run --locked python -m unittest discover -s tests -v
```

## 参考来源

- Hooks、上下文压缩和长期记忆的设计参考 Learn Claude Code 的 `s04`、`s08` 和 `s09`。 [Learn Claude Code](https://github.com/shareAI-lab/learn-claude-code)
- 地级市和直辖市名单提取自 2025 年底的行政区划数据。上游数据集采用 CC0 1.0。 [行政区划数据集](https://github.com/yescallop/areacodes)
