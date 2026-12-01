# Studia 轻量模块化观测与诊断层设计

日期：2026-12-01  
状态：待审阅确认

## 1. 背景与目标（Why）

Studia 覆盖智慧树（共享课 / 智慧课程）与职教云 MOOC / AI 优课，线上课程与题型数量庞大，不可能在上线前把每门课跑完。实际运维闭环是：

> 线上成员触发未见过的课程节点、题型或平台协议变更 → 管理员在后台「适配上报」查看并复制诊断 → 本地直接依据诊断写修复与离线单测 → 部署验证。

当前代码中，日志、脱敏、字段摘要、适配发现、审计与日志导出分散在 5 处、4 套独立实现里（`core/log.py`、`core/issue_check.py`、`zhs/api.py`、`mooc/exam_api.py`、`web/hosting.py`），导致这个闭环存在四个明显断点：

1. **缺少嵌套结构快照**：`summarize_fields` 只展开一层且只列 `extra_keys`，看不到 `questionChildrens`、`questionDatas`、`resourcesDetail` 等嵌套结构的项数、字段与枚举值，排障时往往需要再去翻平台前端脚本。
2. **题目/节点证据未结构化进 `finding`**：单题失败细节只写在文本日志里，`core/issue_check.py` 对日志行做 260 字符截断；同时 `_fingerprint` 只用 `(code, kind)`，同一门课不同失败原因或偶发 `HTTP 503` 会混成一条待处理记录。
3. **共享课单卷预检只报第一道异常题**：共享课试卷已在内存，遇到第 67 题未知题型立即中止，同一份卷上第 68 题若还有另一种未知题型要等下一次部署后才会暴露。
4. **上游失败、AI 答题状态与日志留存缺乏统一收口**：ZHS / MOOC / AI 各自写失败日志且缺少耗时与单卷 AI 汇总；`audit.log` 与 `export_logs` 耦合在 1500+ 行的 `web/hosting.py` 中；按天切分的 `studia-log_*.log` 缺少过期自动清理。

---

## 2. 目标、非目标与反目标

### 目标（Goals）
- **一条诊断即可复现修复**：未适配题目、学习资源或异常响应自动产出脱敏的 2–3 层结构快照并附着在结构化 `finding` 中，后台卡片与「复制诊断」Markdown 无损展示。
- **高信噪比适配队列**：准确区分「真未适配 / 协议异常」与「偶发 503 / 网络波动 / 验证码风控 / 登录失效 / AI 供应商错误」，避免非适配故障污染「适配上报」。
- **深模块与高内聚**：在 `core/observability/` 收口全部脱敏、快照、诊断证据、上游失败与任务汇总、日志轮转清理、审计与导出；业务模块只通过极小接口调用。
- **零外部依赖、向后兼容**：仅用 Python 标准库与现有依赖，兼容现有 `core/log.py` / `core/issue_check.py` 导入及数据库里已存在的旧版 `issue_reports.payload_json` 记录。

### 非目标（Non-Goals）
- 不引入 Prometheus、Grafana、Loki、ELK、OpenTelemetry 或任何外部监控/日志服务。
- 不在后台「日志」页新增在线全文搜索或实时流式日志浏览器（保持「适配上报直看 + 复制诊断 + 按时段导出 `.log`」）。
- 不落盘正常成功请求的响应体，仅在失败、未适配、审计动作与单卷/任务汇总时记录。

### 反目标（Anti-Goals）
- **绝不泄露敏感信息**：Cookie、Bearer Token、API Key、`secretStr`、密码、手机号、学号、邮箱、含查询串的长签名 URL 绝不能出现在任何快照、日志或诊断 Markdown 中。
- **绝不因观测代码影响主流程**：任何观测、快照、写盘或日志清理异常都必须内部吞掉（降级为 debug），绝不能导致答题中断、交卷状态误判或引发重试。
- **不给管理后台堆砌视觉噪声**：遵循项目界面克制原则，后台卡片只在存在结构化证据时以紧凑代码块呈现，旧记录无该字段时不展示空区域。

---

## 3. 约束条件

- 运行环境：Python 3.9 与 3.12（CI 双版本），无构建步骤的原生前端（`web/static/studia.js` + `studia.css`）。
- 兼容现有 `core/log.py`（`Logger`、`redact`、`summarize_fields`、`DailyFileHandler`、`line_context`）与 `core/issue_check.py`（`make_finding`、`build_issue_check`、`format_issue_markdown`、`summarize_issue_gaps`）所有公开符号，不破坏既有调用方与 1100+ 离线单测。
- `web/server.py` 的 `_EventLogHandler.PREFIXES` 需继续正确捕获来自 `zhs.`、`mooc.`、`ai.`、`core.` 的任务线程日志，不能因日志器迁移丢失前端实时日志。
- 管理端 `/api/admin/logs` 接口路径、查询参数（`kind`、`from`、`to`）与 92 天/20MB 导出上限保持不变。

---

## 4. 模块设计：`core/observability/`

采用**深模块**划分：4 个内部职责单一的文件，对外通过 `core/observability/__init__.py` 暴露精简入口。

```
core/observability/
├── __init__.py    # 统一对外接口导出
├── redact.py      # 统一脱敏 + 多层结构快照 snapshot() + 兼容 summarize_fields()
├── findings.py    # 错误分类、结构化 finding/evidence、精细指纹、Markdown 渲染、缺口聚合
├── events.py      # record_upstream_failure() / record_paper_summary() 统一观测入口
└── storage.py     # 带过期清理的 DailyFileHandler、Logger、AuditLog、export_logs()
```

`core/log.py` 与 `core/issue_check.py` 保留为薄兼容层，直接转调 `core/observability/`，现有导入无需一次性全量改写。

---

### 4.1 `redact.py`：统一脱敏、类型轮廓与结构快照

将脱敏与结构提取明确分为 **3 个层次**，分别对应不同风险面，避免“全局正则误伤平台 ID/接口路径”与“接口失败日志意外打印值”：

#### 层 1：全局纯文本 `redact(message)`（供 `RedactFilter` 与 `_clean_text`）
只匹配无歧义的敏感模式，**不破坏运行日志中的平台数字 ID 与接口路径**（如 `saveDatabaseIntervalTimeV2`、`shared-1000011214`、`lessonId=...`）：
- `Bearer <...>` 及 `token/cookie/password/api_key/secret/authorization` 键值凭据；
- 邮箱地址；
- 中国大陆 11 位手机号（`(?<!\d)1[3-9]\d{9}(?!\d)`）；
- URL 查询串中的敏感参数值（`token=`、`ticket=`、`pwd=`、`secretStr=` 等）。

#### 层 2：非受信上游文案 `clean_message(text, limit=200)` 与只报类型 `type_shape(payload)`（供 `record_upstream_failure`）
沿用 `zhs/api.py` 既有的严格“绝不打印未知接口响应值”策略，并推广到 MOOC 与 AI：
- `clean_message`：将 `email | \d{7,} | [A-Za-z0-9+/=_-]{16,}` 替换为 `***`（保持 `tests/test_zhs_api.py::FailureDiagnosticsTest` 全部安全断言不变）。
- `type_shape(payload)`：仅输出字段名与值类型（对 `data` / `rt` 向下展开一层，如 `code(int), message(str), data(dict: token(str))`），绝不输出任意响应字段的值。

#### 层 3：键感知嵌套快照 `snapshot(data, *, max_depth=3, max_keys=20, max_text=60, max_items=2)`（专供适配 `evidence`）
用于未适配题目、学习资源节点、课程/试卷结构的诊断快照，转为紧凑、确定性（key 排序稳定）、可直接当离线测试夹具的脱敏 JSON 对象：
- **敏感键名**（不区分大小写正则）：`token|cookie|password|passwd|secret|authorization|api_?key|ticket|session|phone|mobile|email|idcard|student_?no|uuid` → 命中时值直接替换为 `"[hidden]"`（嵌套对象不再展开）。
- **加密/平台令牌键**：`eid` 仅输出形态占位如 `"str(len=24)"`，避免不同用户的加密串进入公开诊断。
- **标量值策略**：
  - `None` / `bool` / `int` / `float`：保留白名单元数据键（`id`、`courseId`、`examId`、`questionId`、`lessonId`、`videoId`、`recruitId`、`classId`、`knowledgeId`、`typeId`、`code`、`status`、`score`、`totalScore`、`videoSec`、`questionScore`、`answerNum`、`sort`、`SortOrder` 等）与短整型/枚举值；非白名单键上的 `≥ 7` 位数字脱敏为 `"[num]"`；
  - `str`：先去 HTML 标签并折叠空白（复用 `clean_html_text`），对题干/名称/提示类文本做层 1 脱敏并截断至 `max_text` 字符；非文本白名单键上命中长高熵串（长度 ≥ 24 且无空白的 base64/token 串）替换为 `"[token]"`；若字符串本身是嵌套 JSON 数组/对象（如 MOOC 的 `dataJson`），尝试解析后按 `depth-1` 递归快照。
- **字典**：最多取 `max_keys` 个非 `_` 私有键（优先保留结构关键键：`id`、`typeId`、`typeName`、`questionType`、`questionTypeName`、`name`、`title`、`content`、`code`、`status`、`msg`、`message`、`resourcesType`、`resourcesDistributeType`、`fileType`、`cellType`、`categoryName`、`questionChildrens`、`questionOptions`、`optionVos`、`questionDatas`、`listenData`、`dataJson`、`dataArr`），超出数量附带 `"_more_keys": N`。
- **列表**：
  - 空列表输出 `[]`（明确区分空与非空）；
  - 非空列表输出 `{"_list": len(val), "sample": [...]}`，最多采 `max_items` 个**不同形状或不同题型/类型**的样本（例如 `questionChildrens` 同时含单选 `1` 和多选 `2` 时两者都会被采到）。
- **深度到达 `max_depth`**：dict 输出 `"{keys:N}"`，list 输出 `"[len=N]"`。
- **总体积硬上限**：序列化为紧凑 JSON 时限制不超过 `1200` 字符（超限时逐层收窄深度/样本数，兜底截断）。

同时保留 `summarize_fields(...)` 作为单行简短摘要（供普通文本日志使用），内部复用同一份敏感键规则与 `redact()`。

---

### 4.2 `findings.py`：错误分类、结构化证据与精准指纹

#### 错误分类（Failure Class）
定义 6 个标准类别常量（供 `web/server.py` 与各平台 runner 统一判定）：

| 类别 | 含义 | 是否自动进「适配上报」 |
| --- | --- | --- |
| `adaptation` | 未知题型、未知学习资源/课程类型、未知试卷/节点结构、不支持的附件/子题、`状态未知`/`时间未知` | **是** |
| `protocol` | 平台拒绝保存/交卷且非风控/非资格原因、提交返回 200 但回查确认未交卷、响应格式异常、未识别的 `DO_EXAM_REFUSED` | **是** |
| `transient` | 上游 HTTP 5xx、连接超时、断连、429 限流（含 `submit()` 期间因传输异常导致的 `submission_unknown`） | **否**（用户端仍显示对应状态并记运行日志） |
| `risk` | 滑块/图片验证码、定位扫码、人脸识别、登录失效、学习时长上限、`lock=2` 身份验证、`DO_EXAM_REFUSED="3"` 验证码过期 | **否**（任务转 `waiting` 或提示用户验证，记运行日志） |
| `eligibility` | 正常排期与资格限制：`已截止`、`未开始`、`次数用完`/`无剩余次数`/`无重做次数`、`已满分`、`已提交`、`lock=3` 禁止考试、`DO_EXAM_REFUSED="4"`（试卷已交）/`"7"`（作答时间已用完） | **否**（正常业务拦截，记运行日志） |
| `ai` | AI 鉴权失败、模型不支持、AI 返回畸形（`AIError`） | **否**（记运行日志与模型健康状态） |

**向后兼容与边界规则（设计决策）**：
- `submit()` 产生 `status="submission_unknown"` 时分两类：由网络超时/5xx 触发的标为 `failure_class="transient"`（用户端仍严格显示「提交结果未知，未重试」，但不污染「适配上报」）；由 HTTP 200 后回查确认失败（如 MOOC `verify_submitted() == False` 或 ZHS `statu` 异常）触发的标为 `failure_class="protocol"`（自动进「适配上报」）。
- `TaskUnavailableError`（`core/task_capabilities.py`）与 ZHS `_unavailable` / `DO_EXAM_REFUSED` 区分「未适配/未知状态（`adaptation`/`protocol`）」与「常规排期/资格限制（`eligibility`/`risk`）」。
- `ZHSAnswerRunner.run_paper()` 不再把 `PlatformUnavailable` 吞成无类别的 `status="error"`，而是显式携带 `failure_class="transient"`。
- 若旧调用方或既有离线单测（如 `tests/test_issue_reports.py` 的 stub）返回的 `result` **未携带 `failure_class`**，`web/server.py` 保持原有默认行为（`skipped`/`error`/`submission_unknown` 仍记入 `finding`），确保零破坏升级；仅当显式给出非适配类别（`transient`/`risk`/`eligibility`/`ai`）时才抑制自动入库。

#### `finding` 结构扩展（向后兼容）
`make_finding(...)` 新增可选参数：
- `reason_key: str = ""`：机器可读的归一化原因键（如 `"qtype:9"`、`"qtype:9.child:4"`、`"attachment"`、`"resource:7"`、`"http_shape"`、`"save_rejected"`），用于指纹去重与缺口聚合。
- `evidence: dict | None = None`：结构化脱敏证据，统一字段集合：
  - `stage`：发生阶段（`catalog` / `open` / `parse_question` / `save_answer` / `submit` / `study_unit` / `activity`）
  - `question_no`（可选，如 `"67"` 或 `"67.2"`）
  - `type_id` / `type_name`（可选，如 `9` / `"阅读理解（选择）/完型填空"`）
  - `title`（可选，去 HTML 后前 80 字）
  - `endpoint` / `http_status` / `biz_code`（可选，接口级异常时填写）
  - `snapshot`（由 `redact.snapshot()` 生成的紧凑脱敏结构对象，大小受限于 1200 字符）

兼容性保证：
- 原有 `code`、`bucket`、`label`、`name`、`kind`、`detail`、`fields` 全部保留；
- 旧数据库记录没有 `evidence` / `reason_key` 时，前后端均安全忽略，正常渲染。

#### 精细指纹 `_fingerprint`
将 `_fingerprint` 的签名项从 `(code, kind)` 升级为 `(code, kind, reason_key)`：
- 有 `reason_key` 时，同一门课的 `qtype:9` 与 `qtype:10` 或 `save_rejected` 拆分为独立待修条目，不会互相掩盖；
- `reason_key` 为空时退化为 `(code, kind)`，完全兼容旧条目。
- 缺口聚合 `summarize_issue_gaps` 同步按 `(platform, code, kind, reason_key)` 分组（有 `reason_key` 时拼入展示标签或字段），管理员一眼看出“全站有多少人卡在智慧树题型 10”。

#### 共享课试卷全量预检
`ZHSAnswerRunner._prepare_shared_sheet()` 改为**扫完全部顶层题目**（全部在内存中，耗时毫秒级）：
- 遇到解析失败不立即 `return`，而是收集所有失败条目；
- 同一种 `(reason_key)` 在单份试卷中最多保留 1 条代表性 `evidence`（附带出现题号列表，如 `第 67、68 题`），整份试卷最多记录 5 条不同失败类型；
- 扫描完毕若有任意失败，仍在**发起任何 AI 请求之前**直接以 `status="error"` 中止，并返回全部 `findings` 供 `web/server.py` 一次性入库。
- 效果：一份 68 题试卷若第 67 题是题型 9、第 68 题是题型 10，一次运行就能把两种题型的完整结构快照全部拿到。

#### Markdown 与后台渲染（克制展示）
- `core/observability/findings.py` 的 `format_issue_markdown()` 与前端 `web/static/studia.js` 的 `formatIssueMarkdown()` 保持输出一致：当 `item.evidence` 存在时，在「字段」下追加精简的「证据」与 `json` 结构快照代码块（单行/紧凑缩进）。
- 后台 `reportDetail()`（`web/static/studia.js`）：若 `it.evidence` 存在，在 `issue_item` 内展示一行紧凑摘要（阶段 / 题型 / 题干）和可折叠或限高的等宽 `snapshot` 区块（不改全局动画/布局规则，沿用 `--text-3` 与现有 `.issue_fields` 样式体系）。

---

### 4.3 `events.py`：统一上游失败与任务汇总埋点

提供两个极小接口供 `zhs/`、`mooc/`、`ai/` 调用：

1. **`record_upstream_failure(log, *, platform, method, url, status=None, biz_code=None, message=None, payload=None, elapsed_ms=None, captcha=False, captcha_type=None, level=logging.WARNING)`**
   - 统一提取 `endpoint = netloc + path`（绝不带 query）；
   - 严格沿用现有单行顺序与脱敏策略：`<platform>接口失败：<METHOD> <endpoint> · HTTP <status|无响应> [· 业务码 <code>] [· 提示：<clean_message>] [· 验证类型：<type>] [· 响应字段：<type_shape>] [· 耗时 <N>ms]`；
   - `elapsed_ms` 固定放在末尾，既补充接口耗时，又不破坏 `tests/test_zhs_api.py::FailureDiagnosticsTest` 的既有相邻字段断言与“绝不打印失败接口响应值”的安全约定；
   - 替换 `zhs/api.py` 内的 `_log_failure` / `_shape` / `_clean` / `_endpoint`，同时接入 `mooc/exam_api.py`、`mooc/api.py` 及 `ai/client.py`（AI 失败记供应商名、模型名、HTTP 状态码、耗时，绝不记 API Key 或请求体）。

2. **`record_paper_summary(log, *, platform, course, paper, status, total, reused=0, ai_ok=0, ai_retries=0, guessed=0, elapsed_s=0.0, message="")`**
   - 每份试卷结束时在 `ZHSAnswerRunner` 与 `ai/runner.py` 各记一条 `INFO` 摘要（例如：`智慧树 · 课程「...」· 期末考试 · 汇总：submitted · 共 68 题（记忆复用 12 / AI 56 / 重试 2 / 兜底 0）· 耗时 18.4s`）。
   - 不增加逐题噪声，一眼看清模型稳定性和记忆命中率。

---

### 4.4 `storage.py`：日志留存、审计与导出收口

将运行态文件存储与导出从 `core/log.py` 和 `web/hosting.py` 统一迁入 `core/observability/storage.py`：

1. **`DailyFileHandler`（增加留存清理）**
   - 保持按天切换 `./studia-log_YYYY-MM-DD.log`；
   - 默认保留 **14 天**（支持通过环境变量 `STUDIA_LOG_RETENTION_DAYS` 覆盖，设为 `0` 表示关闭自动清理）；
   - 仅在初始化或跨天切文件时扫描同目录，**严格只删除匹配 `^(?:studia|icve-ai-assistant)-log_(\d{4}-\d{2}-\d{2})\.log$` 且日期早于截止日的旧文件**，失败静默忽略。
2. **`AuditLog` 与 `export_logs`**
   - 将 `web/hosting.py` 中的 `audit()` 与 `export_logs()`（含 `LOG_TIME`、`EXPORT_LIMIT = 20MB`）迁入 `storage.py`，`web/hosting.py` 改为薄委托（同时保留 `web.hosting.export_logs` 兼容导出以免现有测试断开）。
   - `audit.log` 增加温和体积保护：单文件超过 `10MB` 时滚动归档为 `audit.log.1`（保留 1 份历史，导出时一并按时间范围读取），避免托管服务器长期运行后单文件无限膨胀。

---

## 5. 各层接入点一览

| 模块 | 改动角色（适配器） |
| --- | --- |
| `core/observability/*` | 新增核心深模块（`redact.py`、`findings.py`、`events.py`、`storage.py`、`__init__.py`） |
| `core/log.py` / `core/issue_check.py` | 薄兼容层，转发至 `core/observability/`，保留全部公开符号 |
| `zhs/api.py` | 删除私有 `_log_failure` / `_shape` / `_clean` / `_SENSITIVE`，改调 `record_upstream_failure` 并记录请求耗时 |
| `zhs/answer.py` | 共享课全量预检、结构化 `evidence` & `reason_key`、`failure_class` 标记、接入 `record_paper_summary` |
| `zhs/main.py` / `mooc/main.py` | 未知学习节点/资源失败时附带 `snapshot()` 证据与 `reason_key` |
| `mooc/exam_api.py` / `mooc/api.py` | 失败响应统一走 `record_upstream_failure` 并带耗时 |
| `ai/client.py` / `ai/runner.py` | AI 失败走 `record_upstream_failure`；MOOC 单题失败产出结构化 `evidence` & `reason_key`；单卷结束记 `record_paper_summary` |
| `web/server.py` | 按 `failure_class` 决定是否生成适配 `finding`；透传 runner 返回的细分 `findings`（含 `evidence`） |
| `web/hosting.py` | 审计与导出委托 `core/observability/storage.py`，瘦身 |
| `web/static/studia.js` | `formatIssueMarkdown` 与 `reportDetail` 展示结构化 `evidence` 与紧凑 `snapshot` |

---

## 6. 明确由设计方做出的默认决策（供你审阅核对）

以下细节你未单独指定，本设计按项目定位做了合理默认，如不符合预期可直接调整：

1. **日志保留期默认 14 天**（可通过 `STUDIA_LOG_RETENTION_DAYS` 调整，`0` 关闭自动清理）；`audit.log` 达 10MB 滚动保留 1 份备份。
2. **结构快照 `snapshot()` 上限**：默认深度 3 层、每层最多 20 键、列表最多采 2 个不同类型样本、文本预览 60 字、单条快照总长 ≤ 1200 字符。
3. **`eid` 脱敏策略**：快照中将 `eid` 视为平台加密令牌，仅保留长度/非空形态（如 `"str(len=24)"`），避免泄漏账号绑定密文。
4. **单份共享课试卷预检上限**：同一种 `reason_key` 合并记录题号列表，单份试卷最多收集 5 种不同未适配原因。
5. **非适配故障分流**：`PlatformUnavailable`（5xx/超时，含 `submit()` 传输超时导致的 `submission_unknown`）、`RequestRateLimited`、`CaptchaRequired`、`AuthenticationExpired`、`AIError` 以及常规排期/资格拦截（`已截止`/`未开始`/`次数用完`/`已满分`/`已提交`/`禁止考试`）均不自动进入「适配上报」，仍完整保留在运行日志和用户任务状态中；HTTP 200 后回查未确认交卷仍归 `protocol` 自动上报。
6. **上游失败日志维持“只报类型不报值”**：`record_upstream_failure` 使用 `type_shape()` + `clean_message()`（`***` 脱敏），且 `耗时 Xms` 置于末尾；多层值快照 `snapshot()` 仅用于题目/学习资源等适配 `evidence`，兼顾排障信息量与既有安全断言。
7. **脱敏分层**：全局纯文本 `redact()` 不误伤平台数字 ID 和接口路径名；严格 `\d{7,}` / 高熵串脱敏仅作用于非受信上游错误文案与 `snapshot()` 的非白名单键。

## 7. 留给实现阶段（Builder）决定的细节

- 具体的内部辅助函数拆分、测试夹具组织与阶段提交粒度（建议按 4 个独立可测阶段实现：① `core/observability/` 核心模块与兼容层 → ② ZHS/MOOC/AI 埋点与快照证据接入 → ③ 共享课全量预检与 `failure_class` 分流 → ④ `web/hosting.py` 收口 + 前端卡片/Markdown 展示）。
- 前端快照区块的折叠交互与最小 CSS 细节（遵循现有 `studia.css` 变量与对比度约束）。

## 8. 验收标准

- 模拟智慧树未知题型（含嵌套 `questionChildrens` 与 `questionDatas`）、MOOC 未知题型/资源节点时，后台「适配上报」与「复制诊断」Markdown 均直接展示完整的脱敏结构快照，无需翻原始 `.log` 文件。
- 模拟智慧树单份 68 题试卷同时含两种未知题型（如第 67 题与第 68 题）时，一次运行在发起任何 AI 请求前即中止，并一次性上报两种题型的结构快照。
- 模拟上游 HTTP 503、验证码、AI 401 失败时，运行日志清晰记录接口/耗时/状态码/响应结构，且不污染「适配上报」待修列表。
- 历史数据库中的旧版 `issue_reports` 记录读取、渲染与复制完全兼容；全量测试套件（含新增单测）在 Python 3.9 与 3.12 下全部通过。
