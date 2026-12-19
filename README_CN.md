<p align="center">
  <img src="./assets/banner-cn.jpg" alt="MuseX — Muse 专属 X 只读技能" width="100%" />
</p>

<h1 align="center">MuseX</h1>

<p align="center">
  <strong>Muse 专属 X (Twitter) 免登录只读技能 · 零 API Key · 原生防注入</strong>
</p>

<p align="center">
  <a href="./README.md">English</a> &nbsp;·&nbsp; <strong>简体中文</strong>
  &nbsp;&nbsp;|&nbsp;&nbsp;
  <a href="https://x.com/SUOHA_AI"><img src="https://github.com/suoha888.png?size=40" width="18" height="18" align="absmiddle" alt="SUOHA_AI" /> <strong>梭哈.AI (@SUOHA_AI)</strong></a>
</p>

---

专为 **Muse（MiniMax Code）** 打造的 X（Twitter）只读工具与技能包：支持全量推文与 X 长文（X Article）还原、作者串文（Thread）、评论区翻页、账号时间线、7 源融合关键词搜索、趋势榜、中文热榜、高清媒体下载；当你配置凭据后，还可选启用 **Grok 问答并自动回溯引用原推**。

**只读链路全程免登录、零 API Key、零付费额度**。每一项能力均基于多个独立公开数据源做字段级并行合并——单个数据源失效只会轻微影响指标完整度，不会导致命令中断。

```bash
python3 -m xread status                        # 先检查各通道实时健康状态
python3 -m xread read https://x.com/jack/status/20
python3 -m xread search "AI agents" --count 20
python3 -m xread grok "what is X saying about the robotaxi rollout?" --posts 5
```

仅依赖 **Python 3.8+ 标准库**，零第三方依赖、无需编译、无需手动配置守护进程。
通过 `bin/xread` 调用时会自动复用轻量级本地 Unix Socket 常驻进程（`~/.xread/daemon.sock`），在多次 CLI 调用之间保持 L1 内存缓存与 TLS 长连接复用，闲置 10 分钟后自动退出（设置 `XREAD_NO_DAEMON=1` 可关闭）。

**v1.1.0 历史实测（2026-12-13）**（macOS 26.5，Python 3.9.6，无 Tor，普通住宅网络）。实测覆盖项、已知问题与修复记录详见 [`docs/INVENTORY.md`](docs/INVENTORY.md) 与 [`docs/VERIFICATION.md`](docs/VERIFICATION.md)。

---

## v1.2.0：免登录搜索专项升级

核心只读链路不要求 X 账号、Cookie、API Key 或付费回退；Grok 继续作为单独、显式选择的可选能力，不参与默认搜索。

```bash
python3 -m xread search "AI agents" --mode fast --count 10
python3 -m xread search "MiniMax Muse" --mode deep --since 24h --min-likes 10 --sort latest --json
python3 -m xread search "人工智能" --lang zh --min-views 1000 --fresh --json
python3 -m xread search "AI" --from OpenAI --exclude-replies --has-media --json
python3 -m xread watch "AI agents" --window 1h --count 20 --json
```

- 三档速度/覆盖模式：Fast 快速返回，Balanced 平衡，Deep 在预算内等待所有通道并尝试补全候选。
- 统一过滤：时间、作者、语言、点赞、浏览、转发、收藏、评论状态、媒体、精确短语。先过滤再截取结果，无法核实的字段不会假装满足条件。
- 结果明确区分找到内容、候选无匹配、上游不可用；不把搜索引擎索引称为完整实时 X 数据。
- 直接读帖补全的正文和指标优先于陈旧的索引数据，返回发现通道和证据分类。
- 下载安全加固：媒体域名白名单、禁止跳转到未知目标、禁止覆盖本地已有文件、限制解压及下载大小。
- 热度采样按时间窗口和通道签名区分；同窗口不重复计数，错误及数量达到上限的样本不进入基线。

详见 [验收标准与基准测试方法](docs/ACCEPTANCE_1_2.md)。

## 快速安装

### 在 Muse / MiniMax Code 中作为 Skill 安装

```bash
./install.sh                                   # 软链安装到 ~/.minimax/skills/MuseX
./install.sh --dir <project>/.minimax/skills   # 或按项目单独安装
```

安装后新开对话即可通过 `SKILL.md` 自动加载，技能名称为 **`MuseX`**。在 TUI 中输入 `/skills`（或查看对话中的 `<available_skills>`）可确认 `MuseX` 已生效。
在任意工作目录下均可通过 `~/.minimax/skills/MuseX/bin/musex <command>` 调用（兼容 `bin/xread` 或 `python3 ~/.minimax/skills/MuseX/xread/__main__.py <command>`）。
更多安装细节（含旧版 `~/workspace/custom-skills/` 目录结构）见 [`docs/MUSE.md`](docs/MUSE.md)。

### 作为 MCP Server 使用

```json
{"mcpServers": {"MuseX": {"command": "python3", "args": ["-m", "xread.mcp"],
                          "cwd": "/absolute/path/to/MuseX"}}}
```

内置 16 个 MCP 工具，与 CLI 共享同一套核心逻辑与安全隔离层，配置模板见 `mcp.example.json`。
（为保证已有脚本兼容性，底层 Python 模块名 `xread`、环境变量 `XREAD_*` 及 MCP 工具前缀 `xread_*` 维持不变。）

### 作为独立 CLI 使用

```bash
git clone https://github.com/suoha888/MuseX.git && cd MuseX
python3 -m xread status
```

## 核心命令一览

| 能力 | 命令 | 说明 |
|---|---|---|
| 单条推文 / 长文 | `read <url\|id> [--fast]` | 6 源并行融合（`--fast` 竞速直出）；自动从公开页补全 `note_tweet` 与 X Article 正文 |
| 作者串文 | `thread <url\|id>` | 自动上溯根推并向下展开作者自回复链，上下文祖先推文单独列示 |
| 评论区 | `replies <url\|id> --count 50` | 真实游标分页 + 页面会话 ID 补全；返回数量严格标注为 **下界（`floor`）** |
| 账号时间线 | `timeline <handle> --count 20` | 自动截断检测、gzip 抢救、Nitter 降级兜底与跨页去重 |
| 关键词搜索 | `search "<query>" --count 20` | 7 路搜索引擎融合 → RRF + 显式打分（支持 `--sort balanced\|top\|latest`、`--enrich`、`--explain`） |
| 趋势热词 | `trends [--region japan]` | 多源汇总，支持与历史快照对比（▲▼ NEW / 掉榜） |
| 中文热榜联动 | `hot [weibo\|zhihu\|bilibili-hot-search\|douyin\|toutiao\|baidu]` | 支持 `--to-search N`，一键把热榜前 N 条直接拿到 X 上搜讨论 |
| 关键词热度监测 | `watch <word...>` | 按通道签名分桶计算滚动基线 |
| 用户档案 / 关系 | `profile`, `followers`, `following`, `search-users` | FxEmbed 503 时 `search-users` 自动降级至 Nitter 搜索与精确 handle 查询 |
| 批量读取 | `batch urls.txt [--fast]` | Keep-Alive 连接池并发拉取 |
| 媒体下载 | `media <url\|id> --out DIR` | 优先原图/原视频（上限 80 MB）；无视频流地址时明确标注封面帧 |
| **Grok 通道** | `grok "<question>" --posts N` | 可选插件：支持 xAI Responses API（`x_search`）或个人 Grok 会话，详见 [`docs/GROK.md`](docs/GROK.md) |
| MCP 服务 | `mcp`（或 `python3 -m xread.mcp`） | stdio JSON-RPC，16 个工具 |
| 通道体检 | `status` | 探测所有数据源，输出解析成功率与熔断状态 |

全局参数：`--json`、`--budget SECONDS`、`--no-leg NAME`、`--no-source NAME`、`--concurrency N`、`--raw`（跳过安全防注入包裹，**切勿用于 Agent 输入**）。

## 核心设计亮点

- **字段级并集，而非“谁快信谁”**：正文最干净的源往往缺少浏览量，指标最全的源又可能截断长文。工具并行查询互补数据源，按字段合并并标注出处（`sources`）。
- **按相关性融合排序**：7 路搜索通过倒数排名融合（RRF）+ 文本匹配 + 时间衰减 + 互动对数综合打分，不受单一搜索源顺序绑架。
- **全链路 Prompt-Injection 安全隔离**：所有外部抓取文本均经过带进程级随机 `nonce` 的 `<untrusted nonce="…">` 标签隔离，动态加长代码块围栏并转义伪造标记，CLI、`--json`、MCP 与 Grok 输出全部生效。
- **失败即结构化诊断**：统一输出结构化诊断信封（错误类型、每次尝试耗时、可能原因、下一步排查建议），不抛裸 Traceback。
- **诚实标注覆盖率**：每次输出都附带 `coverage: complete | partial | floor`，绝不把受登录墙限制的评论区样本夸大为全量。
- **离线单元测试**：纯函数解析器，无网络依赖即可运行 `python3 -m unittest discover -s tests -v`。

## 可选通道与环境变量

| 环境变量 | 作用 |
|---|---|
| `XREAD_XAI_API_KEY` / `XAI_API_KEY` | 通过 xAI 官方 API 启用 Grok 通道（付费） |
| `XREAD_GROK_COOKIES` / `XREAD_GROK_COOKIE_FILE` | 通过你自己的 grok.com 登录会话启用 Grok 通道 |
| `XREAD_GROK_BACKEND` | 指定 `xai` 或 `session`（默认自动选择已配置项） |
| `XREAD_GROK_MODEL` | 自定义 Grok 模型名 |
| `XREAD_TOR` | SOCKS5 地址（默认 `127.0.0.1:9050`），**可选**；端口不可达时自动直连 |
| `XREAD_PROXY` / `HTTPS_PROXY` | 常规 HTTP/HTTPS 代理 |
| `XREAD_STATE` | 状态数据库路径（默认 `~/.xread/state.db`，存储缓存与通道健康记录） |
| `XREAD_NITTER_HOSTS` | 自定义 Nitter 实例列表 |
| `XREAD_SEARXNG_URL` | 本地 SearXNG 地址（默认探测 `127.0.0.1:8888`） |
| `XREAD_EXA` | 设为 `0` 关闭 Exa 搜索通道 |
| `XREAD_NO_DAEMON` | 设为 `1` 关闭 `bin/xread` 的本地常驻缓存进程 |
| `XREAD_DAEMON_IDLE` | 守护进程闲置自动退出秒数（默认 `600`） |

运行 `python3 -m xread status` 可随时查看当前环境下哪些通道在线。

## 边界与合规声明

- **纯公开只读**：从不登录 X 账号、不导入 X Cookie、不发推/点赞/关注。
- **不绕过安全限制**：不破解登录墙、不破解验证码或 PoW 验证、不抓取非公开内容、不做批量高频爬取。
- **绝不编造**：所有通道均不可达时直接如实报错停止，绝不虚构推文内容或作者数据。

## 开源协议与文档

MIT 协议，详见 [`LICENSE`](LICENSE)。本项目全部代码均从零独立编写，未引入任何第三方源码。

延伸文档：[设计说明](docs/DESIGN.md) ·
[通道清单与审计](docs/INVENTORY.md) ·
[实测验证日志](docs/VERIFICATION.md) ·
[Grok 通道指南](docs/GROK.md) ·
[Muse 安装指南](docs/MUSE.md)

<p align="center">
  <a href="https://x.com/SUOHA_AI"><img src="https://github.com/suoha888.png?size=40" width="18" height="18" align="absmiddle" alt="SUOHA_AI" /> <strong>梭哈.AI (@SUOHA_AI)</strong></a>
</p>
