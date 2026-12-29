# 智慧职教资源库（`zyk`）支持说明

本模块为 Studia 新增 **智慧职教专业教学资源库（`zyk.icve.com.cn`，平台 ID：`zyk`）** 的自动学习与 AI 答题支持，遵循仓库分层约定（`core ← ai ← zyk ← web ← tools`）。

## 1. 模块结构

| 文件 | 职责 |
| --- | --- |
| `zyk/api.py` | `ZykApi` 客户端：课程列表、三级目录递归（`level=1/2/3`）、AES-128-ECB + PKCS7 加密学习记录上报（`/teacher/studyRecord`） |
| `zyk/rules.py` | 资源类型规则（视频、文档/PPT/PDF、音频等）及学习计数策略 |
| `zyk/main.py` | `ZykHandler` 自动学习流程与 `course_units()` 课程单元进度展示 |
| `zyk/exam_api.py` | `ZykExamAPI`：作业/测验/考试目录、试卷拉取、`typeName` 题型归一化、作答记录读取与提交 |
| `core/exam_errors.py` | 从 `mooc/exam_api.py` 抽离的公共考试异常（`ExamError`、`ExamServiceError`、`TaskUnavailableError`），避免跨平台双向依赖 |
| `tests/test_zyk.py` | `zyk` 加密、目录遍历、题型映射与上报逻辑单元测试 |

## 2. 关键接口约定

- **学习记录加密**：`PUT /prod-api/teacher/studyRecord` 与交卷接口使用 AES-128-ECB + PKCS7 + Base64 加密载荷；新增学习记录时 `id` 需传 `null` 并携带 `studentId`。
- **目录展开**：`GET /teacher/courseContent/studyList` 按 `level=1`（模块）、`level=2`（章节/子节点）、`level=3`（文件夹）展开学习单元。
- **答题与交卷**：
  - 试卷拉取优先请求 `/teacher/exam/paper`，回退 `/teacher/homeworkExam/paper`；
  - 将 `typeName="判断题"` 统一归一化为 `typeId=3`，仅在明确不限时（`duration` 字段为 `None`/`0` 且无其他限时字段）时将 `surplusSecond=0` 归一化为 `None`；
  - 作业无 `taskExamRecord` 时为每次作答生成独立的临时 `task_id`，提交前记录已有作答记录快照并严格按新记录校验交卷结果；
  - 测验（`categoryId=3`）按资源库网页的作答入口分流。首次作答走 `jobTest` 的 `/teacher/homeworkExam/add`，续答真实草稿走 `keepTest` 的 `/teacher/exam/record`。作业和考试走 `/teacher/homeworkExam/add`；
  - 取卷时若全部题目分值均为 0，跳过并停止自动交卷，仅记录原因。交卷后若已批阅总分为 0，逐题详情不足时暂停队列并提示核对。仅当本次作答回读完整、有正分值题判对或逐题实得分为正，且复核同一记录仍为已批阅零分时，才自动上报成绩异常；
  - 手动刷新试卷列表时，对列表与唯一已批阅记录均为 0 分的试卷，只读核对逐题详情。页面显示平台原始总分。
- **职教云统一登录**：MOOC 与资源库共用「职教云登录」，登录一次自动接入。资源库现在是「智慧职教」平台里的一站，和 MOOC、职教云共用一次登录和一张课表（`web/icve.py`）；旧的 `zyk` 链接自动转过去。

## 3. 本 PR 一并包含的通用修复

- **MOOC 课程讨论与新资源类型**
  - `mooc/rules.py`：新增 `"studytask": _METADATA`，兼容新版课程中的 `studyTask` 学习单元。
  - `mooc/activities.py`：讨论文本生成优先调用 `ai.guess()`，空正文仅含图片时明确提示不拒答，并对 `AIResponseError` / 空文本响应增加重试。
- **MP3 时长解析**（`core/util.py`）：`get_mp3_duration()` 补充 `MPEG-2.5` 码率表与 `slot_factor=72` 计算，并增加 `sample_rate is None` 防护。
