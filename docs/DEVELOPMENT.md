# 开发说明

[返回首页](../README.md)

## 目录

| 路径 | 内容 |
| --- | --- |
| `StartWork.py` | 入口：默认本机网页版，`--serve` 服务器模式 |
| `web/` | 网页版：`server.py` 接口、任务队列和事件推送（`Studia`）；`platforms.py` 平台登记表和每个平台账号的状态（`PLATFORMS`、`Platform`）；`icve.py` 把 MOOC、资源库、职教云合成「智慧职教」一个平台：一份登录、一张课表，课程按来源（行里的 `_site`）走各站的代码；`courses.py` 课程、试卷、学习单元和得分的读取与缓存（`app.courses`）；`login.py` 登录和退出（`app.login`）；`exam_entry.py` 智慧树考试入场：验证码、定位扫码（`app.exam_entry`）；`qa.py` 智慧树问答区（`app.qa`）；`preferences.py` 设置页：模型、并发、答题节奏（`app.preferences`）；`errors.py` 两边共用的错误类型；`hosting.py` 服务器模式（多用户、加密存储、管理接口）；`replay.py` 适配上报存下的题目和资源节点用现在的代码离线解析；`sandbox.py` 回放任务的假平台：真实的答题、学习代码在上面跑，答案和学习记录只记在内存里，不发请求；`accounts.py` 账号和邀请码（SQLite）；`static/` 前端，原生 JS/CSS，没有构建步骤：`studia.js` 是入口，页面的各部分是 `static/app/` 里的 ES module（`api.js` 请求和状态、`motion.js` 换页和动效、`views.js` 各页面、`admin.js` 管理后台……） |
| `mooc/` | 智慧职教 MOOC / AI 优课：接口、学习、交卷协议、试卷解析（`paper.py`）、浏览器登录（`oauth_login.py`）、AI 答题流程（`answer.py`）、题目整理（`questions.py`）、并发答题（`parallel.py`）、答案记忆的题目识别（`memory.py`） |
| `zyk/` | 智慧职教资源库：接口、学习、答题，见 `docs/ZYK.md` |
| `zjy/` | 智慧职教职教云（校内课）：接口、学习、答题，见 `docs/ZJY.md` |
| `zhs/` | 智慧树：扫码登录、接口加密、学习、答题、答案记忆的题目识别（`memory.py`）、滑块验证、问答区（`qa.py`） |
| `cx/` | 超星学习通的扫码登录、Cookie 会话、课程和任务卡片目录、串行任务点学习、章节测验，以及独立作业列表和手动草稿操作 |
| `ai/` | 调模型的客户端（`client.py`），两个平台的 AI 答题都用它 |
| `core/` | 公共代码：日志（`log.py`）、本机设置（`settings.py`）、模型配置和内置供应商（`ai_config.py`）、答案记忆的存取（`answer_memory.py`）、HTML 转纯文本（`text.py`）、请求客户端、进度事件、任务开放时间和成绩字段 |
| `tools/` | 排查用的小脚本 |
| `tests/` | 离线测试，不连平台、不调 AI |
| `docs/EXAM_PROTOCOL.md` | MOOC 交卷接口的字段和编码 |
| `docs/ZYK.md`、`docs/ZJY.md` | 资源库、职教云的接口和约定 |

所有命令都在仓库根目录执行。

## 测试

```bash
uv run python -m unittest discover -s tests
```

CI 在 Python 3.9 和 3.12 上跑测试，再构建 Docker 镜像做一次首次设置的冒烟测试；main 更新后发布镜像到 `ghcr.io/yijunjie07/studia`。

只改前端时不用起后端：在 `web/static` 下运行 `python3 -m http.server 8790`，打开 `http://127.0.0.1:8790/?mock`，接口由 `mock.js` 返回假数据。

## 约定

- **依赖只往下走**：`core` ← `ai` ← `mooc` / `zhs` / `zyk` / `zjy` / `cx` ← `web` ← `tools`。平台目录互不引用，下层不引用网页；多个平台都要用的东西放进 `core/`。`tests/test_layering.py` 会检查。
- **登录只走平台已有的入口**：智慧职教用 `mooc/oauth_login.py`，智慧树用 `web/login.py` 扫码。新功能从 `store.session(平台)` 取登录，不要另开浏览器抓 Cookie。
- **平台写入不自动重发**：交卷、学习记录、发帖的结果不确定时，停下来让人去平台核对，不重试。唯一的补交是 MOOC 学习记录：平台确认收到、回查却没标记完成，而且平台存的时长或章节和提交的不一致时，按平台的值补交一次（`mooc/main.py` 的 `_resend_unfinished`）。
- **401/403 不等于掉线**：删登录前先用 `signed_in()` 问一次平台。
- **业务代码不直接 print / input**：用 logging 写日志，用 `on_progress(ProgressEvent)` 报进度，界面自己订阅。
- **自动学习的部分完成**：任务正常结束后，仍有未知、跳过或回查未确认的任务点时，`web/server.py` 将任务记为 `partial`（部分完成），摘要给出待处理数量和第一项名称。该状态保留适配上报。已完成的单元、交给答题的测验和智慧职教已处理成功的未知文件按正常结果计。暂停后继续以最后一次读取为准。
- **前端模块**：模块加载时（函数外面）只读 `app/base.js` 里的东西，别的模块那时可能还没执行；要在加载时用别的模块的函数，那个函数写成 `function` 声明。整页的点击监听在 `studia.js` 里按顺序注册（`data-confirm` 的两次确认要排在最前面）。服务器给 `?v=<build>` 的脚本里的 import 加上同一个 build，所以模块之间只用 `./x.js` 这样的相对路径。
- **网页只转发自己认识的日志**：`web/server.py` 的 `_EventLogHandler.PREFIXES` 按日志器名过滤（`zhs.`、`mooc.`、`zyk.`、`zjy.`、`cx.`、`core.log`、`core.answer_memory`、`ai.`），新加的平台目录要加进去，任务日志才会出现在网页上。
- 版本号写在 `pyproject.toml`，改了要同步 `uv.lock`。

## 小工具

```bash
uv run python -m tools.list_structure 课程名关键词   # 导出 MOOC 课程目录到 exports/structure/
uv run python -m tools.oauth_probe                   # 打开一次智慧职教浏览器登录，看能不能登上
uv run python tools/zhs_captcha_probe.py             # 扫码后逐个接口记录智慧树验证码在哪里出现
uv run python -m tools.save_fixture 题目.json         # 后台适配上报「下载题目」的整卷存成测试，修好后整卷回放
```
