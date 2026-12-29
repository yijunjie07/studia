# 职教云校内课（`zjy`）支持说明

[返回开发说明](DEVELOPMENT.md)

职教云（`zjy2.icve.com.cn`）是「智慧职教」平台里的一站，和 MOOC、资源库共用一次登录和一张课表（`web/icve.py`）。登录是三站一体的：登录时有一站没登上就算没登录；任何一站过期，整个平台重新登录。某一站只是暂时打不开时不算过期，其余两站照常用。下面的接口 2026-12-25 在真实账号上核对过，标了「未实测」的除外。

## 能做什么

| 内容 | 支持 |
| --- | --- |
| 课件：视频、音频、文档、图片、链接、知识点讲解 | 自动学习，学完回查一次，没到 100% 记为失败 |
| 题库组卷的作业、测验 | AI 答题（取卷、交卷未实测） |
| 题库组卷的考试 | AI 作答并交卷（未实测）。打开就开始计时，所以不能「仅生成答案」，也不会自动勾选 |
| 重做 | 看平台给的剩余次数。老师退回的标「退回重做」；已交但还有次数的标「可重做」，不自动勾选；次数用完的不能选 |
| 虚拟仿真 | 按文件本身算，多数就是视频 |
| 压缩包 | 显示「压缩包请在平台下载」，自动学习时跳过 |
| 其他资源（`other`、`其他`、`其它`） | 目录中提示「其他资源请在平台查看」，自动学习时跳过（离线验证） |
| 定时开放的章节 | 没到时间先跳过，格子上写开放时间 |
| 登分、附件、数字教材、文档作业和考试 | 只列出 |
| 没有课件的课，包括快速课（`isCriteria=0`） | 课表上写「没有课件」，不算 0%，只能答题 |
| 课堂讨论，课件的评价、问答、笔记、纠错 | 不支持 |

## 接口

根地址 `https://zjy2.icve.com.cn/prod-api`，登录票据换令牌用 `/auth/passLogin?token=`。

- **账号**：`/system/user/getInfo` 的 `data` 是 `null`，账号在外层 `user`。
- **空课表**：返回 `rows: null, total: 0`，表示没有课，不是读取失败。
- **学习记录**：`POST /spoc/studyRecord`，请求体 `{"param": …}`。`param` 是记录 JSON 经 AES-128-ECB + PKCS7 + Base64，密钥取令牌 MD5 的前 16 位；Base64 里的 `+` 要写成 `%2B`，否则答「参数解析失败」。
  - 进度按 `actualNum / totalNum` 算；学习时长每次上报最多计 5 秒。
  - 知识点讲解按附件逐个上报，多带 `resourceId` 和 `resourceTotalNum`。所有附件共用一个总量，详情中有明确不支持的附件时跳过整组。
  - **不可学习的课件（离线验证）**。首次写入和限流回查都核对详情里的类型。读取详情或保存记录时，若 HTTP 200、业务码 500 且平台明确提示「该资源类型无法学习」等类型拒绝，记录跳过原因，继续下一项，免报「未适配资源类型」。全部跳过时，任务摘要显示「本次课件全部跳过」。普通服务错误、权限问题和暂时无法学习仍按原错误处理。
  - **限流与恢复（离线验证）**。同一登录的课程共用写入间隔。遇到限流立即把间隔拉长至原来的 1.5 倍，最高为基础间隔的 4 倍。连续 5 次写入成功后，间隔缩短半个基础间隔，直至恢复。写入失败会重新计数。
  - **冷却与回查**。HTTP 429（含 `Retry-After` 或明确时长）、业务码 429 给出有效等待时间，或业务码 500 明确提示「操作过于频繁，请稍等1分钟后再试」时，取平台要求与新间隔中较长的时间。等待期间可以暂停或停止。冷却后回查，已完成就跳过，进度明确且仍需写入时只补发被拒绝的步骤一次。限流未给出有效时长、回查进度不明、补发仍受限或短期反复限流时停止任务。超时、断网等结果不明的写入不重发。
- **时长和页数**：优先用课件字段，再读 `https://urc.icve.com.cn/stage-api/{url}/status` 的 `args.duration`、`args.page_count`。若 PPTX 仍无页数，只从 `file.icve.com.cn` 的 `ossOriUrl` 读文件尾部（最多 1 MiB），用 ZIP 目录统计 `ppt/slides/slide数字.xml`，不解压、不带登录信息。仍读不到就报错，不猜。
- **作业取卷**：`GET /spoc/exam/paper`（`id`、`classId`、`groupId`、`device=1`），直接返回试卷对象。随机出题（`questionSettingMethod=2`）取卷用 `/spoc/exam/info` 的 `groupId`，交卷优先用本次取卷返回的 `groupId`，不能拿 `classGroupId` 代替。
- **作业交卷**：`POST /spoc/exam/record`，请求体是 `btoa(encodeURIComponent(JSON))`，题号从 0 起。2026-12-27 对照官网 `/study/v2/` 的 `b775` 和 `/spocjobTest`（`chunk-ed2f8f7e`）：带 `log-equipment: 3`，`device` 和选项 `SortOrder` 是字符串，`userId`、`updateBy`、`updateTime` 留空。作答记录由平台在交卷时生成，本地临时 ID 不发出去，交卷后按唯一新增的已交记录确认。
- **交卷未确认**：业务码 500 不自动重发。对 `For input string: "null"` 的首次作业，用户下次发起任务时，只有平台记录为空、详情明确 `allSubmitCount=0`、无草稿、仍开放且有次数才能重新取卷。随机卷可能换题，不直接重发上次的答案。
- **考试**（官网 `/spoctest` 页，`chunk-4dd0f475`）：
  1. `POST /spoc/exam/loadExamPaper`（`device`、`id`、`resitId`、`classId`）取卷。平台同时建好作答记录、开始计时，并给出设备签名 `signId`；没交的考试再取一次会接着做。没有计时的考试可能不带记录，要用 `/spoc/exam/record/saveInfo` 补建。
  2. 每 10 秒 `POST /spoc/exam/record/updateExamTime`。只有「已交卷」「另一台设备」「接口传参异常」才停。
  3. 交卷同作业的接口和编码，但要带记录 `id` 和签名 `sid`，题号从 1 起，每题带 `typeId`。
- **剩余次数**：`GET /spoc/exam/info`（`id`、`classId`）的 `answerCount`；`frequency` 大于 10 是不限次数。官网只在 `examStatus` 为 2（进行中）且还有次数时给「开始作答」。
- **定时开放**：`controlType`、`topicControlType`、`cellControlType` 为 2 时，看对应的 `…FixedPublishTime`，取最晚的。
- **成绩组成**：`GET /spoc/scoreWeight/getScoreWeight`（`classId`、`courseInfoId`）。课件分里除了进度，还可能有评价、问答、笔记、纠错；老师没设时为空。
- **列表**：`status` 1、2 是已交，**-1 是老师退回重做**（MOOC 的 -1 是未开始），3 是历史记录，4 是无效。`examStatus` 2 进行中，3 已结束。考试结束后平台仍会列出，要自己按 `endTime` 判断。
- 官网学习端的脚本要从 `/study/v2/` 下当前路由指向的文件里读；同名页面有旧版（`/test`、`/awaitexam`），流程不一样。

## 代码

| 文件 | 内容 |
| --- | --- |
| `zjy/api.py` | 课程、目录、课件详情、学习记录 |
| `zjy/rules.py` | 课件类型怎么算学完 |
| `zjy/main.py` | 自动学习和课程单元 |
| `zjy/exam_api.py` | 作业、测验的列表、取卷、交卷、回查 |
| `tests/test_zjy.py` | 离线测试，样本是编的 |
