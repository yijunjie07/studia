# 超星学习通（Chaoxing）接入调查与设计

> 本文是调查记录 + 接入设计。**M0 只读发现与 M1 任务点自动学习已落地**（视频/音频、文档、阅读、图书），答题仍关闭。
> 下述协议仍主要来自公开参考实现，尚未用真实账号验证；尤其视频 `enc`、风控响应和完成回查必须在真实环境复核。
>
> 标记约定：
> - **【参考】**：七个公开参考项目里实际这么写的（附文件名），未在真实账号上验证；
> - **【建议】**：Studia 应该怎么做（保守、可回查、不误报成功）；
> - **【待验证】**：没有真实账号就无法确定，实现前必须先验证。
>
> 参考项目含 GPL-3.0 代码。本文只记录接口地址、参数名、字段名、算法名、常量与流程，不复制其实现代码；后续实现须自行编写。

参考项目（调查时位于 `/tmp/cx-ref/`）：

| 代号 | 目录 | 语言 / 许可证 | 特点 |
| --- | --- | --- | --- |
| A | `Samueli924_chaoxing` | Python / GPL-3.0 | 最完整：登录、课程、章节、任务点、视频、阅读、章节测验、记录回查、验证码、字体解密 |
| B | `liuyunfz_chaoxing_tool` | Python / GPL-3.0 | 另一代实现：DES 登录、章节/任务点、文档/图书/直播、统计与进度接口 |
| C | `ocsjs_ocsjs/packages/scripts` | TypeScript / MIT | 浏览器脚本：页面路由、题型映射、字体位图解密、倍速与提交按钮 |
| D | `notnotype_xxt` | Python | 题库导出，不自动答题；`examAnswerId` 动态获取 |
| E | `RRRRUDDDD_chaoxing-gui` | Python / GPL-3.0 | 扫码登录最完整：登录页取参、createqr、状态码语义、会话归属、确认后校验（用户补充） |
| F | `MeTerminator_ChaoYuHelper` | Python / GPL-3.0 | 扫码登录走 `refreshQRCode`；web 登录 AES 与 A 一致（用户补充） |
| G | `AneryCoft_course_helper` | Dart / GPL-3.0 | Flutter 客户端：扫码登录走 `refreshQRCode`、3 秒轮询、过期自动刷新（用户补充） |

## 结论先行

1. 材料足够设计一个保守的超星接入，但没有任何协议细节能在没有真实账号的情况下定稿：登录加密、视频 `enc`、任务完成回查、作业字段、题型编号、扫码登录、实时风控，全部只有参考实现，没有当前平台的事实。
2. 首期范围是「只读发现」，随后才是「有限学习」（视频 1 倍速、文档、阅读，写后回查）；章节测验与考试后置，保存与提交分离，不自动重做。
3. 必须停下让人处理：验证码 / 滑块 / 人脸识别 / 视频内题目 / 直播 / 签到 / 未知任务类型 / 任何写入结果未确认。
4. 协议存在代际冲突：登录加密 AES vs DES、课程列表 POST vs GET、任务卡片 URL 与 `num` 语义、题型编号两套映射、`personid` 仅在 F/G 的 `gas/clazzperson` 里有用法（取值 `cpi`）。逐条在 §10「分歧与裁决」给出处理决定，实现时不得任选一套就当事实。
5. 最容易误报成功的三处（参考实现都踩了）：阅读/文档只看 HTTP 200；作业保存（`pyFlag=1`）被当成任务完成；提交后读不到成绩详情按成功处理。Studia 一律记 `skipped_unit` / `unverified_unit` 并停下。
6. **登录推荐：首选扫码登录（`login="qr"`，复用智慧树那套 qr 流程），账号密码作后备，不推荐 Cookie 导入**（成员是学生，不会从开发者工具复制 Cookie）。扫码接口有用户补充的三个参考实现佐证（§2.4），状态语义以 E 为准、待真实账号验证。

## 1. 域名、Cookie、会话与公共参数

### 1.1 域名分工

| 域名 | 用途 | 出处 |
| --- | --- | --- |
| `passport2.chaoxing.com` | 账号密码登录 `POST /fanyalogin`；扫码登录 `GET /login`、`POST /refreshQRCode`、`GET /createqr`、`POST /getauthstatus/v2`（§2.4）；账户信息 `GET /mooc/accountManage`（`id="messageName"` 的 value 是真实姓名） | A `api/base.py`、E `api/qr_login.py`、F `auth.py`、G `login.dart` |
| `mooc2-ans.chaoxing.com` | 课程列表、章节页 `GET /mooc2-ans/mycourse/studentcourse` | A `api/base.py`、B `classis/Course` |
| `mooc1.chaoxing.com` | 任务卡片、视频状态与进度上报、阅读/文档、章节测验、作业记录与提交 | A `api/base.py` |
| `mobilelearn.chaoxing.com` | 随堂测验列表与状态 | [chaoxing-gui 活动读取](https://github.com/RRRRUDDDD/chaoxing-gui/blob/2edf5632c205962b0e3465fba59443203f7d2931/api/homework.py#L1545-L1643) |
| `mooc1-1.chaoxing.com` / `mooc1-2.chaoxing.com` | 媒体状态、阅读/文档/图书的另一主机；播放器 Referer 主机 | B `classis/Media/*`、A `api/base.py` |
| `stat2-ans.chaoxing.com` | 课程统计与进度（`/study-data/index`、`/stat2/task/s/index`、`/stat2/task/s/progress/detail`） | B `classis/Course` |
| `zhibo.chaoxing.com` | 直播计时 `/saveTimePc` | B `classis/Media/Live.py`，首期不支持 |
| `exm-mayuan-ans.chaoxing.com` | 自测 `/selftest/start-test`、`/exam/phone/look-detail` | D `main.py`，首期不支持 |
| `detect.chaoxing.com` | 监控心跳 `/api/monitor` | A `api/base.py`，注释写明目的是「佐证访问行为的真人属性」，**Studia 不用** |
| `fystat-ans.chaoxing.com` | 学习次数计次 `/log/setlog…` | A `api/base.py`、B `classis/Course`，**Studia 不刷** |
| `cdn.ocsjs.com` | 第三方字体参考表 `font_ref_cx.bin` | C `utils/font-decrypt/*`，**Studia 不依赖** |

C 在浏览器里匹配的页面路径（只说明功能在哪类页面上，不是服务端协议）：`/knowledge/cards`、`/readsvr/book/mooc`、`/mooc2/work/dowork`、`/mooc2/exam/preview`、`/work/view`、`/page/active/stuActiveList`、`/page/quiz/stu/answerQuestion2`；另有路由线索 `work/getAllWork`、`work/doHomeWorkNew`、`exam-ans/exam/test/reVersionTestStartNew`（C `projects/cx.ts:610-611、657-659、809`）。

`mooc1` / `mooc1-1` / `mooc1-2` / `mooc-ans` / `mooc2-ans` 是同一套后端的多入口，参考项目混用（课程列表走 `mooc2-ans`，视频走 `mooc1`，作业走 `mooc1` 的 `mooc-ans/...`）。接入时把主机与路径前缀做成常量表，不要散落在代码里。

### 1.2 Cookie 与会话

**【参考】**（A `api/base.py`、B `classis/User/__init__.py`）：

- 关键 Cookie：`_uid`（优先）、`UID`（兜底）、`fid`（缺省 `1024`，A 的 `get_fid()`）。取不到 `_uid`/`UID` 时 A 直接抛错。
- A 的 Cookie 落盘是 `k=v;` 文本，读写有全局锁；B 从登录响应 Cookie 取 `_uid`，也支持从 Cookie 字符串正则 `_uid=(\d+);` 提取。
- A 的 `_validate_cookie_session`（`api/base.py:451-480`，已核实）：① 没有 `_uid` → 失效；② 用干净 session `POST courselistdata`（表单 `courseType=1&courseFolderId=0&query=&superstarClass=0`）；③ 网络异常 → 失效；④ 非 200 → 失效；⑤ 正文含 `passport2.chaoxing.com` 或（忽略大小写）含 `login` → 失效。

**【建议】**：

- 会话载体沿用 Studia 的 `access_token` 抽象（`core/settings.py::save_session` 只存 `client.access_token`）。超星没有 token，把 Cookie jar 序列化成字符串即可（智慧树 `ZHSApi.access_token` 同款做法，但不要假设格式相同）。
- `CxApi(access_token=...)` 恢复失败或会话不可用时在构造期抛 `AuthenticationExpired`，否则页面会一直显示一个读不到课程的登录（`web/server.py::client()` 的注释明确写了这一点）。
- 失效判定用三态（`web/server.py::signed_in()` 的 `True` / `False` / `None`）：网络异常归「说不清」，不归失效；`login` 子串匹配太宽（正常课程页也可能出现），改用明确信号（重定向到 passport2 登录页、出现登录表单）；单个业务请求的 401/403 不是登录失效的证据（限流、无权访问课程也会这样），不清会话。
- 探活与课程列表读取合并成一次请求：能读到课程列表即会话有效，不必单独探活。
- 任何登录路径确认后都必须先做一次最小课程读取验证再替换客户端：扫码在 `finish_qr_login()` 里验证（§2.4），浏览器导入沿用 `web/login.py::_connect_browser()` 的既有做法（先 `my_course_list(page_size=9999, strict=True)` 成功才替换并保存会话）。

### 1.3 公共参数来源

| 参数 | 来源 | 状态 |
| --- | --- | --- |
| `courseid` / `courseId` | 课程列表 HTML 的 `input.courseId` value（A `api/decode.py`、B `classis/User`） | 【参考】 |
| `clazzid` / `clazzId` | 课程列表 `input.clazzId`；卡片 `defaults.clazzId` 也有 | 【参考】 |
| `cpi` | 课程条目链接查询串 `cpi=(.*?)&`；卡片 `defaults.cpi`；B 缺失时从课程 URL 解析 | 【参考】 |
| `uid` / `userid` | Cookie `_uid` → `UID`；视频上报与直播用 `defaults.userid` | 【参考】 |
| `fid` | Cookie `fid`，缺省 `1024`；登录表单另有 `fid=-1`（A）/ `fid=314`（B） | 【参考】 |
| `knowledgeid` / `chapterId` | 章节节点 `id` 的 `cur<数字>`；卡片 `defaults.knowledgeid`（A 的文档任务改从 `otherInfo` 正则 `nodeId_(.*?)-` 取，`defaults` 更可靠） | 【参考】 |
| `personid` | **用户补充的 F/G 给出用法**：`GET mooc1-api.chaoxing.com/gas/clazzperson` 传 `personid = cpi`（F `courses.py:44-55`、G `course.dart:41-52`）；原四个参考项目零匹配 | 【待验证】是否为其他接口的通用参数，用到处再验证 |
| `ktoken` / `mtEnc` / `defenc` / `cardid` / `qnenc` | 卡片 `defaults`（A `api/decode.py::_extract_job_info`） | 【参考】 |
| `reportTimeInterval` | 卡片 `defaults`，缺省 60（A `api/decode.py:211`，已核实） | 【参考】，平台自己给的进度上报间隔，应优先遵守 |
| `reportUrl` | 卡片 `defaults`（B `classis/Media/Video.py`） | 【参考】 |
| `jobid` | 卡片 `jobid` → `property._jobid` → `property.workid`（A `api/decode.py:377-390`，已核实） | 【参考】，见 §4.2 兼容点 |
| `jtoken` | 卡片 `jtoken`，阅读/文档/图书完成接口用 | 【参考】 |
| `enc`（作业） | 卡片 `enc`，平台给的，不是自己算的 | 【参考】 |
| `enc`（视频） | 本地 MD5 计算，见 §4.4 | 【待验证】 |
| `objectId` / `objectid` | 卡片 `objectId`；文档用 `property.objectid` | 【参考】 |
| `otherInfo` | 卡片 `otherInfo`；A 会截断到第一个 `&` 之前 | 截断后 `-rt_` 段可能丢，勿照抄 |
| `mid` / `aid` | 卡片 `mid` / `aid`；A 的视频把 `mid` 当必填，缺失静默跳过 | 静默跳过是隐患 |
| `playTime` | 卡片 `playTime`，毫秒，续播起点 | 【参考】 |
| `rt` | `property.rt` → `otherInfo` 里 `-rt_([1d])`（`d`→`0.9`，否则 `1`）→ 兜底依次试 `0.9`、`1` | 【参考】 |
| `workId` | `jobid` 去 `work-` 前缀；回查时 A 的兜底顺序是 `questions.workId` → `workRelationId` → `jobid.replace("work-","")`（`api/base.py:1297-1301`，已核实） | 【参考】 |
| `workAnswerId` | 作业题目页表单隐藏字段，提交后回查要用 | 【参考】 |
| `times` | `record-list` 解析出的「第 N 次」 | 【参考】 |
| `jobEnc` / `pEnc` | `stat2-ans…/study-data/index` 页面里 `jobEnc = '…';` | 【参考】 |
| `examId` / `examAnswerId` | 自测开始页动态返回；`301964` 只是 D 的旧兜底常量 | 禁止硬编码 |

作业表单里班级字段名是 `classId`（不是 `clazzId`）、课程字段是 `courseId`；同一实体在不同接口里大小写与拼写不同，映射表要分开维护。

## 2. 登录

### 2.1 账号密码登录【参考，已核实双方源码】

`POST https://passport2.chaoxing.com/fanyalogin`，`application/x-www-form-urlencoded`。

| 参数 | A（`api/base.py:409-433`） | B（`classis/User/__init__.py:36-44`） |
| --- | --- | --- |
| `fid` | `-1` | `314` |
| `uname` | **AES 加密后的用户名** | **明文用户名**（只有密码加密） |
| `password` | AES 加密后的密码 | DES 加密后的密码 |
| `refer` | `https%3A%2F%2Fi.chaoxing.com`（已 URL 编码） | `http%253A%252F%252Fi.mooc.chaoxing.com`（双重编码，且是另一个域名） |
| `t` | `true` | `true` |
| `forbidotherlogin` | `0` | — |
| `validate` | `""`（验证码字段，留空表示不提交） | — |
| `doubleFactorLogin` | `0` | — |
| `independentId` | `0` | — |

成功判据：A 是响应 JSON `status == True`，失败取 `msg2`；B 还要看能否拿到 `_uid` 与 `name`。失败常见原因（密码错、短信二次验证、滑块/图形码）具体落在哪个键【待验证】。`fanyalogin` 不做签名、不需要 nonce。

### 2.2 登录加密：两套冲突实现（已核实源码）

| 项目 | 算法 | 密钥 / IV | 填充 | 输出 |
| --- | --- | --- | --- | --- |
| A `api/cipher.py:32-45` + `api/config.py:3` | AES-CBC | key 与 IV 都是 `GlobalConst.AESKey = "u2oh6Vu^HWe4_AES"`（16 字节） | PKCS#7 | Base64 |
| F `app/crypto.py:14`（`WEB_KEY`）、web 分支 `auth.py` | AES-CBC | 同上 `"u2oh6Vu^HWe4_AES"`，`uname` 与 `password` 都加密、`fid=-1` | — | — |
| G `lib/utils/encrypt.dart:21`（`webLoginKey`）、`loginWeb` | AES-CBC | 同上，`uname` 与 `password` 都加密、`fid=-1` | — | — |
| B `utils.py:126-129` | DES（CBC） | key 同时作为 IV，调用处传 `"u2oh6Vu^"`（8 字节） | PKCS#5（`pyDes.PAD_PKCS5`） | hex（`binascii.b2a_hex`） |

五份 web 登录实现里四份用同一 AES 密钥（且都加密用户名），B 的 DES（用户名明文、`fid=314`）很可能是旧代际；但**当前平台用哪一套仍无法确定**。不得把两套都试一遍当「容错」——那等于用错误凭据反复打登录接口。真实验证前不要把任何常量写进代码。

### 2.3 验证码、滑块、二次验证

- 验证码接口【参考】：取图 `/processVerifyPng.ac`、提交 `/html/processVerify.ac`（A `api/captcha.py`）。A 用 OCR 识别并重试，**Studia 不采用**。
- 触发点【参考】：视频进度上报返回 403，或响应文本含「验证码」 / `validate`（A `video_progress_log`，注释「上报进度极其容易卡验证码，限制 2s 一次」）。
- 人脸识别【参考】（C `projects/cx.ts`）：旧版 `#fcqrimg` 的 `src` 非空；新版 `.chapterVideoFaceMaskDiv` 且 `display !== 'none'`。只能作提示线索。
- **【建议】** 图形码、滑块、短信、人脸、二次验证一律停下交用户处理（`CaptchaRequired` / `risk` finding），不识别、不猜、不重试；绝不用识别结果去重发写入请求。
- 扫码确认后平台可能返回双因素拦截 `containTwoFactorLogin`【参考，E `api/qr_login.py`】：E 把它当终态错误「该账号已开启双因素验证」。Studia 同样停下交人，不绕过（§2.4）。

### 2.4 扫码登录【参考，用户补充 E / F / G 三家实现，已核实源码；状态语义待真实账号验证】

三家独立实现都走 `passport2.chaoxing.com` 的 `createqr`（拿二维码）+ `getauthstatus`（轮询地址是 `/getauthstatus/v2`），流程一致：

**① 取 uuid / enc（两路来源，分歧见 §10.1 裁决 13）**

- F / G：`POST https://passport2.chaoxing.com/refreshQRCode`，无表单，响应 JSON 直接带 `uuid` 与 `enc`（F `auth.py::qr_start`；G `login.dart::getQRCodeData`，页面 `_updateQRInfo` 取 `qrData['uuid']` / `qrData['enc']`）。
- E：先 `GET https://passport2.chaoxing.com/login?fid=&newversion=true&refer=https%3A%2F%2Fi.chaoxing.com`，从返回 HTML 的隐藏 `input` 取 `uuid`、`enc`、`doubleFactorLogin`（缺省 `0`）、`forbidotherlogin`（缺省 `0`）（E `api/qr_login.py::create_session`）。

**② 二维码图片**：`GET https://passport2.chaoxing.com/createqr?uuid=<uuid>&fid=-1`，直接返回图片字节（E 检测到 jpeg/png/gif/webp 都出现过）；F/G 的地址多一个 `type=3`（F 拼 `createqr?uuid=…&fid=-1&type=3`，G 的 API 注释同、页面实现却不带），带不带是否影响出图【待验证】。E 另要求 `Referer` 为登录页。

**③ 轮询状态**：`POST https://passport2.chaoxing.com/getauthstatus/v2`，表单 `enc`、`uuid`、`doubleFactorLogin`、`forbidotherlogin`（F/G 硬编码 `"0"`；E 用登录页隐藏字段的值），带 `Referer`（登录页）与 `X-Requested-With: XMLHttpRequest`（E）。响应 JSON：`status == true` 表示已确认；中间态看 `type`，完整语义只有 E 给出（G 旁证 `type == '2'` 是过期，F 不解释）：

| type | 含义 | 响应里的其他字段 | 出处 |
| --- | --- | --- | --- |
| `3` | 等待扫码 | `mes` | E |
| `4` | 已扫码，待手机确认 | `nickname`、`uid` | E |
| `2` | 二维码已过期 / 失效（`mes` 含「失效」「过期」也按此处理） | `mes` | E、G（G 见 2 自动重新取码） |
| `6` | 已在手机上取消 | `mes` | E |
| `7` | 扫码登录失败 | `mes` | E |
| 其他 | 未知，按等待继续轮询 | `mes` | E 的兜底 |

轮询节奏：G 每 3 秒一次；Studia 不自己定节奏——页面轮询加 `_qr_watch`（每 2 秒，`web/login.py`）就是节奏。

**④ 确认后怎么拿到登录态**：登录 Cookie 直接落在**发起轮询的那个会话**里。E 明确注释：超星把每个二维码（uuid/enc）绑定到 `passport2` 登录页发的那份会话 Cookie（「服务端会话归属校验」），确认后从同一 cookie jar 取 `_uid` / `UID`，再 `POST courselistdata` 验证会话可用；F/G 同样依赖各自 HTTP 客户端的 cookie jar。→ Studia 实现：`login_qr()`、`login_qr_status()`、`finish_qr_login()` 必须用同一个 client 实例的同一个会话（`Login.start()` 本来就是每个登录页新建一个 client，天然满足）。

**⑤ 过期与刷新**：平台过期通过轮询 `type=2` 体现（G 收到后自动重新 `refreshQRCode`）；E 自己的 180 秒（`QR_SESSION_TTL_SECONDS`）是它服务端会话仓库的 TTL，不是平台过期时长。平台的真实过期时长【待验证】，Studia 不自设——交给 `web/login.py` 的 `status=2` 自动刷新（上限 `QR_REFRESHES = 5` 次，超过提示「二维码多次过期」）。

**⑥ 双因素**：`status == true` 且 `containTwoFactorLogin` 为真时（E），扫码确认了也拿不到可用登录态；按「停下交人」处理，在 `finish_qr_login()` 里抛中文错误说明。

**【建议】 Studia 的扫码主流程**：GET 登录页（建立会话）→ `POST refreshQRCode` 拿 uuid/enc（失败再回退解析登录页隐藏字段）→ `GET createqr` 拿图片 → 同一会话轮询 `getauthstatus/v2` → 确认后同一会话校验并序列化 Cookie。三家实现的共同点（同域 passport2、同一批参数名、`status`/`type` 两键）已足够搭框架；状态语义与 `type=3` 参数按 §10.1 裁决 13–16 落地，真实账号把等待 / 已扫 / 确认 / 取消 / 过期各状态走一遍再定稿。与 `web/login.py` 的对接（cx 客户端要提供哪几个方法、返回什么）见 §10.2。

### 2.5 三种登录方式比较与推荐

| 方式 | 优点 | 代价 / 风险 | 结论 |
| --- | --- | --- | --- |
| **扫码登录**（`login = "qr"`） | E/F/G 三家参考实现佐证接口真实存在；不碰账号密码与 AES/DES 分歧；验证码 / 滑块 / 双因素都在用户手机上完成；复用智慧树那套 qr 页面与轮询框架 | `type` 状态语义、`type=3` 参数、会话亲和是否强制仍待真实账号验证；要求用户装学习通 APP 并扫码 | **首选，首期就做** |
| 账号密码（`fanyalogin`） | 无需手机在场，可无人值守恢复会话 | 加密协议未定论（四份 AES vs 一份 DES）；失败与风控语义未知；凭据要脱敏 | **后备**，真实验证加密与失败语义后再做 |
| 浏览器 Cookie 导入 | 不碰登录协议 | **不推荐**：成员是学生，不会从开发者工具复制 Cookie；本文保留作技术兜底记录，不进界面 | 不做 |

凭据与 Cookie 不进日志、报告和 fixture（`core/observability/redact.py` 已覆盖 password / token / cookie / 账号 / 手机号 / 邮箱 / 学号 / 真实姓名等敏感键与高熵值）。会话失效按 §1.2 三态语义处理。

## 3. 课程列表、可学状态与进度

### 3.1 课程列表【参考】

- A：`POST https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata`，表单 `{"courseType": 1, "courseFolderId": 0, "query": "", "superstarClass": 0}`，带 Referer `https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction?moocDomain=https://mooc1-1.chaoxing.com/mooc-ans`（A 注释该接口会「突然抽风」，怀疑 Referer）。返回 HTML，解析出 `id`、`info`、`roleid`、`clazzId`、`courseId`、`cpi`、标题、教师；带 `not-open-tip` 的课程视为未开课跳过。
- B：`GET https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courses/list?...`，同样解析 `courseId` / `clazzId` / 标题 / 教师 / `not-open-tip`，课程对象带 `ifOpen`，「已结课或锁定」的课程跳过。

**【建议】** `CxApi.my_course_list(page_size=9999, strict=True)` 返回 `{"rows": [...]}`（`web/courses.py::Courses.list` 对非智慧树平台就是这么调的，`rows` 不是 list 会抛 `PlatformUnavailable`）。读取失败必须抛错，不能返回空列表（否则页面显示「没有课程」）。每行至少 `courseName`、进度与唯一 id；同一 `courseId` 可能有多个 `clazzId`（不同班级），`web/platforms.py::_course_id` 要给超星加复合 id 分支（`courseId` + `clazzId`），否则撞车。

### 3.2 章节结构【参考】

`GET https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse?courseid=…&clazzid=…&cpi=…&ut=s`（B 另带 `t=<时间戳>`）。

- A `api/decode.py::decode_course_point`：`cur<id>` / `bntHoverTips` 结构 → `id`、`title`、`jobCount`、`has_finished`、`need_unlock`。
- B `classis/Course/__init__.py`：根 `//div[@class='fanyaChapterWhite']`，单元 `./div[2]/div[@class='chapter_td']/div[@class='chapter_unit']`，条目递归 `li`；`knowledge_id` 从 `./div/@onclick` 按 `'` 切分取第 4 段；`job_count` 取 `catalog_task` 里 `input/@value`。

B 的两个细节：取不到 `knowledge_id` ⇒ 章节锁定（`available=False`），比「页面上有没有解锁字样」更结构化；章节页头部有「已完成 / 总数」文本，但 B 自己的 `mission_all` 恒为 0，**该算法是参考实现自身的 bug，不照抄**。

### 3.3 可学状态判断

| 判断 | 信号 | 可靠性 |
| --- | --- | --- |
| 未开课（课程级） | 课程列表 `not-open-tip` | 【参考】，待验证 |
| 结课 / 锁定（课程级） | B 的 `ifOpen`；A 也跳过 | 【参考】，字段来源待验证 |
| 章节未开放 | 卡片页含「章节未开放」 → `notOpen` | 【参考】 |
| 章节锁定 | 取不到 `knowledge_id` | 【参考】 |
| 章节已完成 | `has_finished` 仅作辅助；A 明确不依赖它判断作业完成 | 以任务点证据为准 |
| 单任务点已完成 | 卡片 `isPassed`；作业另有 `record-list` | 【参考】 |

空任务列表 ≠ 全部完成：必须先确认卡片确实读成功（§4.1）。

### 3.4 进度来源【参考】（B `classis/Course`，全部只读）

| 接口 | 用途 |
| --- | --- |
| `GET stat2-ans.chaoxing.com/study-data/index?courseid=&clazzid=&cpi=&ut=s&t=` | 取页面里的 `jobEnc`（后续接口的 `pEnc`） |
| `GET …/stat2/task/s/index?courseid=&cpi=&clazzid=&ut=s&pEnc=` | 累计观看时长 / 总时长 |
| `GET …/stat2/task/s/progress/detail?clazzid=&courseid=&cpi=&ut=s&pEnc=&page=1&pageSize=16&status=0` | 未完成任务点列表 `data.results[].list[]`（含 `type`、`chapterId`） |
| `POST …/stat2/study-pv/chart` | 学习次数（`total`）——读可以，主动刷它属于伪造，不做 |

**【建议】** 进度优先用章节页 + 统计页只读数据；`pEnc` / `jobEnc` 语义与分页上限【待验证】；读不到时进度显示未知，不显示 0%。目录与单元走 `web/courses.py` 缓存（`CACHE_TTL = 600`，需用户先去平台操作的列表用 `WAITING_TTL = 30`），任务改了平台状态必须 `app.courses.forget`（bump `platform.epoch`），否则写入前的旧状态（如 0 分）会被缓存 10 分钟。

## 4. 章节任务点与学习写入

### 4.1 任务卡片读取【参考】

| 项目 | URL | 分页 |
| --- | --- | --- |
| A | `GET https://mooc1.chaoxing.com/mooc-ans/knowledge/cards`，参数 `clazzid`、`courseid`、`knowledgeid`、`ut=s`、`cpi`、`v=2025-0424-1038-3`、`mooc2=1`、`num` | `num` 从 `0` 到 `6` 逐个试并直接拼接（A 注释承认可从 `studentstudyAjax` 拿卡片数） |
| B | `GET https://mooc1.chaoxing.com/knowledge/cards`（无 `/mooc-ans` 前缀，`v=20160407-1`） | 先 `GET /mycourse/studentstudyAjax?...` 取 `//input[@id='cardcount']/@value` 作页数，再按页取 |

卡片数据从页面里的 `mArg` JSON 提取（`attachments` 任务点数组 + `defaults` 公共参数）。A 先把整页空格全删掉再正则 `mArg=\{(.*?)\};`；B 正则 `mArg = ({[\s\S]*)}catch` 再去尾。两种都脆弱。

**必须避开的两个读取陷阱**：① A 在 HTTP 非 200 时返回 `[], {}`——读取失败被当成「没有任务点」，章节会被误判完成；② A 把 `num=0..6` 的结果相加不去重——任务点重复。

**【建议】** 卡片读取失败（网络异常、非 200、JSON 解析失败、结构缺字段）一律抛错停止（沿用 `mooc/main.py::course_units()` 的原则：读失败要报错，不能把课程画成空）；页数优先 `studentstudyAjax` 的 `cardcount`（验证可用后），否则按 `num` 递增 + 按任务点唯一键去重 + 连续重复页即停（参考 `mooc/exam_api.py::catalog` 的「分页重复就停止」）；`mArg` 解析要容忍空格与 `catch` 尾，解析失败按读取失败处理，不 fallback 成空列表。

### 4.2 任务类型识别【参考】

| 类型 | 识别依据 | 关键字段 |
| --- | --- | --- |
| 视频 | `type == "video"` | `jobid`、`objectId`、`mid`、`playTime`(ms)、`otherInfo`、`property.rt`、`attDuration`、`attDurationEnc`、`videoFaceCaptureEnc` |
| 音频 | `type == "video"` 且 `property.module == "insertaudio"`（B）；A 是视频失败后再试 `Audio` | 同上，`dtype=Audio` |
| 文档 | `type == "document"` | `jobid`、`jtoken`、`otherInfo`、`property.objectid` |
| 阅读 | `type == "read"` 且不是 `property.read`（A `_process_read_task`） | `jobid`、`jtoken`、`property.id`、`property.title` |
| 图书 | `property` 含 `bookname`（B 不看 `type`） | `jobid`、`jtoken` |
| 章节测验 / 作业 | `type == "workid"` | `jobid`、`enc`（平台给的） |
| 直播 | `type` / `property.type` / `property.resourceType` 含 `live` / `livestream`，或 `property` 有 `liveId` / `streamName` / `vdoid` | 首期不支持 |

**必须保留的兼容点**（附归因）：

1. **作业卡片可能没有顶层 `job` 字段**，作业 ID 藏在 `property._jobid`（形如 `work-<workid>`）。A `api/decode.py::_process_work_task`（377-390 行，已核实）取值顺序 `card.jobid` → `property._jobid` → `property.workid`；A `tests/test_work_card_parse.py` 用真实卡片验证过「缺 `job` 仍保留任务、顶层 `jobid` 优先、`isPassed` 卡片仍被跳过」。**漏掉它会导致「章节标为完成但作业从未提交」。** B 对 `media.get("job") is None` 直接 `continue`，等于丢掉这类卡片。
2. 无 `job` 的其他类型被 A 静默丢弃（只处理 `workid` 与 `read` 两种），既不记录也不报警。
3. 视频缺 `mid` 被 A 静默跳过（捕获 `KeyError` 只打日志）。
4. `otherInfo` 被 A 截断到第一个 `&`，`-rt_` 等后续段可能读不到。
5. C 在 iframe 的 `data` 属性里找 `jobid` / `_jobid` 再与顶层 `attachments` 匹配；带音频的 PPT 可能要处理两层 iframe——这是浏览器 DOM 行为，服务端解析不能假设相同 DOM，但字段兼容点一致。
6. 已通过（`isPassed`）的任务点在解析阶段就被过滤，解析结果天然只含未完成项。

**【建议】** 类型识别必须显式处理未知：未知类型记 `unknown_type` finding（附脱敏字段摘要，走 `core.log.summarize_fields`），非任务点记 `skipped_unit`；既不静默跳过，也不误报完成。`property` 必须参与判断（图书只能靠 `property.bookname` 识别）。

### 4.3 各类型完成接口与成功判据【参考】

| 任务 | 接口 | A 的判据 | B 的判据 |
| --- | --- | --- | --- |
| 视频 | `ananas/status/{objectId}` → `mooc-ans/multimedia/log/a/{cpi}/{dtoken}` | 200 且 `json["isPassed"]` | 同左（另一套 `get_url()`） |
| 文档 | `GET …/ananas/job/document?jobid=&knowledgeid=&courseid=&clazzid=&jtoken=&_dc=` | **只看 HTTP 200** | `json["status"]` 为真（主机 `mooc1-2`） |
| 阅读 | `GET …/ananas/job/readv2?jobid=&knowledgeid=&courseid=&clazzid=&jtoken=[&_dc=]` | **只看 HTTP 200**，仅记 `msg`（注释「仅完成任务点，并不增长时长」） | `json["status"]` 为真 |
| 图书 | `GET …/ananas/job?jobid=&knowledgeid=&courseid=&clazzid=&jtoken=&_dc=` | 未实现 | `json["status"]` 为真 |
| 直播 | `zhibo…/saveTimePc?streamName=&vdoid=&userId=&isStart=0&t=&courseId=`；信息 `ananas/live/liveinfo?…` | 独立模块 | 文本恰为 `@success` |

**【建议】** 成功判据取最强组合：显式业务字段（`status` / `isPassed`）**加**写后回查（重读卡片看 `isPassed`，或读平台记录）。HTTP 200 与普通 `msg` 都不算成功。主机差异（`mooc1` / `mooc1-1` / `mooc1-2`）与播放器 Referer（`ananas/modules/{video,pdf,innerbook,live}/index.html?v=…`）【待验证】。写入不自动重试（`core/api_client.py`：writes are never repeated），读取才有限重试（`READ_PAUSES = (0.5, 1.5)`）。

### 4.4 视频进度上报与 `enc`【参考，A `api/base.py`，已核实】

1. 状态：`GET https://mooc1.chaoxing.com/ananas/status/{objectId}?k={fid}&flag=normal`（B 用 `mooc1-1` 并加 `_dc`）。要求 `status == "success"`，取 `dtoken`、`crc`、`key`、`duration`。A 的 `_refresh_video_status` 在非 200 / JSON 解析失败 / 状态非 success 时返回 `None`。
2. 上报：`GET https://mooc1.chaoxing.com/mooc-ans/multimedia/log/a/{cpi}/{dtoken}`，参数在查询串。
3. 参数（`api/base.py:684-700`，已核实）：`clazzId`、`playingTime`、`duration`、`clipTime`（`0_{duration}`）、`objectId`、`otherInfo`、`courseId`、`jobid`、`userid`、`isdrag`、`view=pc`、`enc`、`dtype`（`Video` / `Audio`）；可选 `videoFaceCaptureEnc`、`attDuration`、`attDurationEnc`；每次请求再补 `rt` 与 `_t`。
4. **`enc` 参考公式**（`get_enc`，`api/base.py:656-660`，已核实，MD5 十六进制）：

   ```
   md5("[{clazzId}][{userid}][{jobid}][{objectId}][{playingTime * 1000}][d_yHJ!$pdA~5][{duration * 1000}][0_{duration}]")
   ```

   B 的 `Video.get_url()` 也用 MD5 但字段来源不同（`defaults.reportUrl` / `userid` 等）。**【待验证】** 公式是否仍有效、时间取整方式（整数还是浮点）、常量是否已变；只能当参考，不能当当前平台事实。
5. `rt`：`property.rt` → `otherInfo` 正则 → 兜底依次试 `0.9`、`1`，取第一个 HTTP 200。
6. `isdrag`：A 默认 `3`，「瞬间完成」首枪用 `4`（`api/base.py:887`）；B 的等时长循环初始 `3`、正常进度 `0`、收尾 `4`。
7. 成功判据：200 → `json["isPassed"]`；403 → 失败跳过；其他状态码 → 失败。
8. 间隔：A 的视频日志限速器 2 秒一次加最多 2 秒随机；模拟播放两次上报间隔 `uniform(30, 90)` 秒**视频时间**；卡片 `reportTimeInterval` 缺省 60；B 每 **59.8 秒真实时间**报一次（首枪 `playingTime=0, isdrag=3`，之后 `i*60+59, isdrag=0`，收尾 `duration, isdrag=4`，出处 `functions/set_time/deal_time.py::run_video`）。
9. 403 处理：A 最多重试 2 次，刷新 Cookie / 状态，仍不行就重新登录再继续；遇验证码 OCR 后**重发**——**Studia 一律不采用重发**。

### 4.5 「提速」做法与结论

| 做法 | 出处 | Studia 结论 |
| --- | --- | --- |
| 首枪 `playingTime=duration, isdrag=4` 碰运气「瞬间完成」 | A `study_video` | **不用**。等于拖进度条到结尾，平台是否认可、是否清空记录都未验证 |
| 视频时间按倍速推进而不真等 | A `study_video` | **不用**，只 1 倍速（`rt` 也只用 `0.9` / `1`） |
| `rateHack()` 屏蔽播放器倍速限制 | C `projects/cx.ts` | **不用**，属于规避平台限制 |
| C 自己的警告：高倍速「记录可能清空或回退」，建议 1–2 倍速 | C | 与 1 倍速结论一致 |
| 伪造 `detect…/api/monitor` 心跳、`studentstudyAjax` + `setlog` 计次 | A `increase_chapter_learning_count` | **不用** |
| 自动识别验证码 | A `api/captcha.py` | **不用** |
| 视频内题目随机作答 | C | **不用**，停下交人 |

### 4.6 学习状态机【建议】

```
读卡片（失败即抛错）
  → 预检：类型已知？字段齐全（jobid / objectId / jtoken / mid）？平台状态可读？
      否 → unknown_type / skipped_unit finding，停止该单元
  → 读媒体状态（视频）：status == success 且 duration / dtoken 可用？否 → 停止该单元（不写）
  → 一次性写入（不自动重试）
      视频：1 倍速、按 defaults.reportTimeInterval（缺省 ≥60s）节奏、isdrag=3 起 / 0 进度 / 4 收尾
      文档 / 阅读 / 图书：单个完成接口
  → 写后回查：重读卡片看 isPassed；视频看上报响应 isPassed
      明确成功 → success
      明确业务拒绝 → PlatformRefusal / error，停止，不重发
      说不清（超时、断连、响应不可解析、403 / 验证码 / 人脸）→ unverified_unit，停止，交人
```

- 单元 id 用 `"<knowledgeid>:<type>:<jobid>"`，唯一且非空（`core/study.py::unique_resources` 按 `id` 去重，`id=None` 的节点会被直接丢掉），原始 id 另存字段。
- `handle_resource` 只能返回 `success` / `skipped` / `error` / `cancelled`（`core/study.py::observe` 用 `counts[status] += 1`，其他值会 `KeyError`）。
- 认证失效 / 限流要抛出（`AuthenticationExpired` / `RequestRateLimited`），吞掉会让任务以「已学完」结束。
- 视频写入串行；Studia 侧 worker 数仍受 `core/concurrency.py::validate_workers()` 的 1–8 约束，默认 1。

## 5. 章节测验、作业与考试

### 5.1 测验、作业与考试入口【参考】

| 场景 | 入口 |
| --- | --- |
| 章节任务点测验 | 卡片 `type=workid` → `GET https://mooc1.chaoxing.com/mooc-ans/api/work`（A）→ `POST …/mooc-ans/work/addStudentWorkNew`（A `api/base.py:1208`） |
| 独立作业 | 从课程的作业页签读取列表。已有草稿可按需预览，符合条件的表单支持人工暂存、确认提交和回查 |
| 随堂测验 | 只读 `GET /v2/apis/active/student/activelist` 中的 `activeType=42`，按活动编号去重。仅对进行中的活动通过 `GET /v2/apis/quiz/quizDetail2` 核对状态 |
| 考试 | C 的页面路由线索 `exam-ans/exam/test/reVersionTestStartNew`、`/mooc2/exam/preview`、`/work/view`；D 的自测走 `exm-mayuan-ans…/selftest/start-test` |

开考类请求本身有副作用。批量答题只选择章节任务点测验。独立作业通过单独的操作入口处理。

随堂测验仅展示名称、状态和平台给出的时间。详情中的个人作答字段只用于识别“已保存”，以参与记录 `pptUserAttend.status=3` 识别“已提交”。“已结束”仅表示活动关闭。详情读取失败时可刷新列表重新核对。上述状态通过离线样本验证，实课待核对。

#### 独立作业的列表与已有草稿

桌面端从 `/visit/stucoursemiddle` 打开作业页签，核对课程、班级和选课编号后，允许一次到 `/mooc2-ans/mycourse/stu` 的官方跳转。从该页提取作业入口参数，读取 `/mooc-ans/mooc2/work/list`。章节页 `studentcourse` 可能缺少作业入口。实号已验证课程入口和空列表，以下草稿操作通过离线样本验证。[对照实现](https://github.com/RRRRUDDDD/chaoxing-gui/blob/main/api/homework.py)

1. 仅在用户点击「预览草稿」时重新核对暂存状态和作答编号，并读取 `dowork`。阅读理解按大题展示材料和子题。共用选项只列一次，连线题按左右两组分别列出。含复杂题或公式图片的草稿整份只读。
   - 题干包含标题和答题区之间的可见段落。普通选择题的显示字母与表单选项编号冲突时，隐藏该题的暂存答案，整份草稿转为只读。共用选项只从独立的选项区域读取，连线题允许左右列分属两个答题区。[题干边界](https://github.com/unraous/uxuescript/blob/928f7802bb125af832e2facd60f26f7ad0f817cf/injected/chaoxing/questions/folio.js#L30-L49)
   - 阅读子题按唯一的 `itemid` 对应大题暂存记录，校验子题类型与选项后显示本人的单选、多选或判断答案。编号重复、题型冲突或无法匹配时，省略该答案，需回学习通核对。[作业记录格式](https://github.com/RRRRUDDDD/chaoxing-gui/blob/2edf5632c205962b0e3465fba59443203f7d2931/api/homework.py#L690-L712)
   - 公式图片从 `img.ans-latex-moudle` 的 `data` 读取内嵌 LaTeX，按纯文本显示。遇到普通图片、公式编码无效或题目结构不完整时，预览会提示回学习通查看。[公式字段](https://github.com/unraous/uxuescript/blob/928f7802bb125af832e2facd60f26f7ad0f817cf/injected/chaoxing/questions/extract.js#L29-L55)
2. 只有整份为纯文字单选、多选或判断题、题数和表单字段都能核对时，才允许编辑。每个登录会话为每份作业保留一个有效版本，15 分钟后过期。保存或提交前重新读题，比较作答编号、题号、完整题干、选项和已存答案。一次操作消费一个版本。
3. 手动暂存使用原表单的 `addStudentWorkNewWeb` 接口，查询参数和表单都带 `pyFlag=1`。回查答案一致后返回新版本。仅在答案已全部暂存、用户二次确认后才交卷，此时两处 `pyFlag` 都为空。两种操作都带 `saveStatus=1`。交卷成功以作业列表回查为准。超时、跳转或验证码会停止操作，需在平台核对结果。

### 5.2 章节测验入口【参考，A `api/base.py::study_work`】

`GET https://mooc1.chaoxing.com/mooc-ans/api/work`，参数：`api=1`、`workId`（`jobid` 去 `work-` 前缀）、`jobid` / `originJobId`（卡片 `jobid`）、`needRedirect=true`、`skipHeader=true`、`knowledgeid`（`defaults.knowledgeid`）、`ktoken`、`cpi`、`ut=s`、`clazzId`、`courseid`、`type=""`、`enc`（**卡片给的**）、`mooc2=1`。

读取行为：最多 3 次、间隔 1 秒（`PermissionError` 不重试）；响应含「教师未创建完成该测验」时抛 `PermissionError`；只有 200 且解析出非空题目才算读到。

**反面参考**：A 把「教师未创建完成该测验」和「读不到题目」都当成功返回。Studia 记 `TaskUnavailableError`（failure class `eligibility` / `adaptation`）+ finding，**不能算完成**。

### 5.3 题目页解析【参考，A `api/decode.py::decode_questions_info`】

- 表单：所有带 `name` 且名字不含 `answer` 的 `input` 原样保留（`workId`、`workAnswerId`、`cpi`、`knowledgeid`、`courseId`、`classId`、`pyFlag` 等隐藏字段都靠这一步）。
- 题目：`form` 下所有 `div.singleQuesId`；题目 ID 取 `div` 的 `data` 属性，题型代码取 `div.TiMu` 的 `data` 属性，题干取 `div.Zy_TItle`（文本 + 内联 `<img src>`，去掉 `\r\t\n`），选项取 `ul > li` 的 `aria-label` 或文本。
- 每题生成 `answer{id}` 与 `answertype{id}`；`answerwqbid` = 全部题目 id 用 `,` 连接**并以 `,` 结尾**。
- 题数来源 `questionCount` 仅供参考，实际以 `.TiMu` 表单为准；每题还可能有 `fullscore`、已有 `answer` 等字段，选项字母和选项值可以分离，不能假定选项值就是 A/B/C。

**两个坑**：① A 对选项 `q_options.sort()` 再拼接（`api/decode.py:478-480`，已核实）——原始顺序与选项字母的对应关系被丢掉，Studia 必须**保留原始顺序**并把顺序/字母一起记进证据；② A 跳过所有名字含 `answer` 的字段再按题重建，`answerwqbid` 这类含 `answer` 的字段可能被漏建或重建错，真实表单字段集合【待验证】。

C 的补充：作业页非预览模式有多个干扰的 `type` input，取名字匹配 `type\d+` 的那个；填空答案写进 `textarea` 或 iframe 的 body 再点 `[onclick*=saveQuestion]` 单题保存。服务端解析同样不能「只取第一个 type 字段」。

### 5.4 题型编号：两套冲突映射

| 来源 | 映射 |
| --- | --- |
| A `api/decode.py:494-501`（已核实） | `0`=单选、`1`=多选、`2`=填空、`3`=判断、`4`=简答，其他 unknown |
| C `projects/cx.ts::getQuestionType` | `0`=single、`1`=multiple、`3`=judgement、`2/4/5/6/7/8/9/10`=completion、`11`=line、`14`=fill、`15`=reader、`20`=common_options |
| Studia `mooc/questions.py` | `1`=单选、`2`=多选、`3`=判断、`4`=填空、`5`=主观填空、`6`=问答（MOOC 自己的编号空间，不可复用） |

冲突点：`4` 在 A 是简答、在 C 是填空；`5`–`20` 在 A 全未知；三份调查资料对 C 映射的转述也不完全一致，更说明必须以真实页面为准。

**【建议】** 首期只支持两套映射的**交集**（`0` 单选、`1` 多选、`3` 判断），其余一律 `unknown_type` 并停下；每种题型都要在真实页面上验证「编号 → 题型 → 答案格式」三者一致后再放开；`11/14/15/20` 是复合题，必须保留父子题结构，没完整解析就标待适配，不能拆散后静默丢子题；`cx/questions.py` 自己维护映射表，禁止复用 `mooc/questions.py` 的编号。

### 5.5 字体加密 `cxsecret`【参考】

题目页可能出现 `.font-cxsecret`，`style#cxSecretStyle` 的 `@font-face` 里放 Base64 TTF。不能把密文交给 AI，也不能只替换可见 DOM 就认为题目已解密。两套方案：

- A `api/font_decoder.py` + `api/cxsecret_font.py`：fontTools 读 `glyf` / `cmap` / `head` 等表，按字形**轮廓坐标 + flag 最低位**生成哈希，与参考中文字体建 `uniXXXX → hash` 映射，再处理康熙部首替换；初始化失败只记 warning 并继续把密文当明文用（反面参考）。
- C `utils/font-decrypt/{bitmap,decryptor,index,ref-table,types,worker}.ts`：固定 480×480 画布、字号 360、基线 384；16×16 粗筛 + 24×24 精排位图最近邻；参考表来自第三方 `cdn.ocsjs.com/resources/font/font_ref_cx.bin`，在 worker 里跑。

**Studia 的做法（2026-12-13，`cx/font.py`）**：位图比对，参考图自己生成。

- **字体来源**：思源黑体 CN Normal **1.004**。依据：A 那张已在真实页面上用过的哈希表，字集与 1.004 的 cmap 完全吻合（表里的字 100% 在 1.004 里），2.0 新增的 169 个码位一个都不在表里。逐字节一致的 TrueType 源文件拿不到（A 的哈希用 fontTools 自己把 OTF 转 TTF 复现不出来），所以不比哈希，比形状。
- **参考图**：`tools/build_cx_font_table.py` 用 Adobe 发布的 1.004 OTF（SIL OFL 1.1，sha256 `8f954efe…`）把 U+4E00–U+9FFF 的 20945 个字画成 16×16 灰度图，存在 `cx/cxsecret_ref.npz`（2.5 MB，只有图，没有字体）。页上的加密字形用同一段代码画（按 em 框定位，不按字形自身外框缩放），逐个找最像的字。
- **认字规则**：最像的每像素均方差 ≤ 0.0015，且比第二像的小至少 0.0010，才认；否则这个码位算认不出，含它的题 `FONT_ERROR` 停下，其余题照常作答，整卷因此 needs_review、不交。只替换落在汉字区的码位。
- **离线试验（2026-12-13）**：1.004 全部 20945 字转成 TrueType（fontTools cu2qu，误差 1.0 和 3.0）再随机换码位：全部认对，0 错；换成 2.005 的字形：一半认对、一半拒认，0 错；换成另一套黑体（华文黑体 Heiti SC）：全部拒认，0 错。两个不同字之间最近的是 晝/畫（0.0026），转 TrueType 的误差最大 0.0008。
- **选项**：真实页面的 `aria-label` 是「C 选项文字选择」（字母 + 空格，结尾带读屏用的「选择」），而且可能不按字母顺序排（形势与政策列成 C、D、A、B）。字母就是要交的答案值；每个选项都带互不相同的字母时按字母排好，AI 的 A 就是平台的 A。
- **还没验证**：真实页面上的字体（上报只存题目，不存字体）。认不出时日志会写「学习通章节测验字体加密：N/M 题读不出（认不出的字：…）」。

**【建议】** 解密要覆盖题干、选项、子题、已有答案和回读结果，保留图片/公式 HTML 与未知字符。映射为空 / 命中率过低 / 低置信度时**硬失败**：产 finding 并停止该题该卷。不依赖第三方 CDN 参考表（可用性、合规、离线回放都是问题）；实现自己写，且能在 `web/replay.py` 里离线回放。字体只用于还原用户本来可见的题目，不是提交权限的绕过。

### 5.6 答案格式与归一化【参考，A `api/base.py`】

- 判断题真值集合：`TRUE`、`T`、`1`、`对`、`正确`、`√`、`是`、`YES`、`Y`；假值：`FALSE`、`F`、`0`、`错`、`错误`、`×`、`X`、`否`、`NO`、`N`、`不对`、`不正确`。C 在页面上渲染成 `√` / `×`（`True`/`False`/`對`/`錯` 也映射），说明不同页面形态不止一种。
- `normalize_answer_text`：去空白 → 大写 → 判断集合归一 `TRUE`/`FALSE` → 纯 `[A-Z0-9]+` 原样 → 否则去开头字母编号与常见标点。
- 去编号只对长度 > 1 的字符串生效（防止误删单字符答案）；异体字统一（`⻛/⻔/⻋/⻢` → `风/门/车/马`）；多选按特定字符切分，切不出告警返回 `None`。

**【建议】** 保留原始值 + 归一化值 + 映射证据三份；多选切分避免把单字符答案切碎，切分规则按真实页面验证；跨格式差异（字母 vs 选项全文）不靠「满分兜底」判正确性。

### 5.7 保存与提交【参考，A `api/base.py:1206-1243`，已核实】

- 地址：`POST https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNew`，`Content-Type: application/x-www-form-urlencoded; charset=UTF-8`，带 `X-Requested-With: XMLHttpRequest`、`Origin: https://mooc1.chaoxing.com`。
- 表单 = 解析出的全部非答案字段 + 每题 `answer{id}`、`answertype{id}`（`answerwqbid` 已重建）。
- **`pyFlag` 语义**：`"1"` = 只保存不提交；`""` = 提交。
- 成功判据：200 且 `json["status"]` 为真，失败取 `msg`。
- A 按题库配置 / 覆盖率决定 `pyFlag`，且**保存成功直接返回 SUCCESS**（`pyFlag == "1"` 时）——保存 ≠ 任务点完成，反面参考。
- C 的浏览器路径（页面行为，不是成功证据）：提交 `btnBlueSubmit()` → 等 3 秒 → `submitCheckTimes()` → 关弹窗；保存先覆盖 `alert` 再 `noSubmit()`；提交后没有回查。

**另一套说法（仅见于调查资料，四个参考项目里搜不到源码佐证）**：`tempSave=1&type=1` 暂存、最终提交逐题 `enc<题号>`（明文答案 MD5）、`type=0`、`work/answerValidate` 查 `SubmitCount`/`RemainCount`、`work/GetWorkInfo` 回读、`Status` 字段语义等——`tempSave` / `answerValidate` / `GetWorkInfo` 在四个项目里零匹配，这套描述**整体标【待验证】，不进设计**（见 §10 裁决 6）。

**【建议】** 保存与提交分离：`pyFlag="1"` 只表示草稿已存，UI 显示「未提交」；首期默认只保存，提交需用户显式确认；是否提交由用户意图决定，不由答案覆盖率决定；一次性写入不重试；平台明确业务码拒绝 → `PlatformRefusal`（`core/exam_errors.py`），先确认这一轮仍是草稿才可能允许后续重试，否则保持「结果未知」；不自动重做（A 的 `work_redo_enabled` 默认 False、`work_max_retries=3` 仅作记录）。

### 5.8 提交后确认【参考，A `api/base.py::_check_work_result`，已核实】

1. `GET …/mooc-ans/work/record-list`，参数 `courseId`、`classId`、`workId`、`workAnswerId`、`cpi`、`api=1`、`mooc2=1`、`ut=s`；最多 5 次、间隔 1.5 秒（提交后服务端异步生成记录）。
2. 解析「第 N 次 / 分数」，取 `max(times)` 与对应分数（次数与成绩数不匹配时告警并按 0 处理）。
3. `GET …/mooc-ans/work/record-detail`，参数在 1 的基础上加 `times`、`isdisplaytable=0`、`firstHeader=2`、`isWork=false`、`workSystem=0`、`archive=false`。
4. 逐题解析我的答案 / 正确答案并归一化比对；解析失配的题只计 unknown，**不判错**。
5. 兜底重访题目页：含 `answerwqbid` → 推断仍可编辑（A 注明「页面状态推断，未核对实际成绩」）；同时含「正确答案」与「我的答案」→ 当已提交详情页解析，取 `本次成绩<i>([\d.]+)</i>分`。
6. **反面参考**：读不到成绩详情（`None`）时 A 返回成功（「避免误判失败」）。

**【建议】** 提交后必须回查 `record-list` → `record-detail`（读取可有限重试）；**回查不到 ≠ 成功**，记 `paper_unknown` / `unverified_unit` 并停下让人核对；页面状态推断只作辅助信号，不能单独当结论。

### 5.9 考试与自测

- C 的页面路径提示考试有整卷预览与独立新页面两种形态（§5.1）。
- D 自测：`exm-mayuan-ans.chaoxing.com/selftest/start-test`（参数 `courseId`、`classId`、`cpi`、`dirid`、`protocol_v=1`），从开始页取 `examId` 并**动态保存 `examAnswerId`**（旧兜底常量 `301964` 不硬编码）；答案页 `/exam/phone/look-detail`。D 拿不到 `examId` 直接报错退出、答案缺失记 `missing_answer`、映射歧义记 `ambiguous_answer_mapping`——不把「没答案」当成功。
- 最短交卷时间：参考项目未涉及。Studia 的 `mooc/answer.py::wait_min_submit()` / `SUBMIT_MARGIN = 15` 是 MOOC 的机制，**不能外推**；若真实页面有类似限制，按平台字段实现，并保持「被拒后先确认仍是草稿」的语义。

**【建议】** 考试放最后阶段；自测首期不支持；`examAnswerId` 禁止硬编码，缺失就停。

### 5.10 答案记忆

`core/answer_memory.py` 只负责存取，题目身份 `key()` 与 `ordered()` 由各平台子类决定；`mooc/memory.py` 只从已提交记录学习标准答案，指纹含 scope、题型、标题、上下文、排序后的选项文本与空位数。

**【建议】** 首期不启用超星答案记忆（`record-detail` 能否稳定给标准答案、字体解密影响、canonicalization、错误答案保留策略全未验证）。日后启用必须新建 `cx/memory.py`：独立 key / scope / 表 / 规范化，禁止复用 `mooc_key`；只从平台明确揭示标准答案且解析未失配的记录学习。

### 5.11 答题状态机【建议】

```
读列表 → 读记录 → 判可用性
  → 读试卷（读不到 / 无题目 / 平台说未创建完成 → TaskUnavailableError + finding，停止）
  → 题型未知 / 字体解密失败 / 选项结构异常 → unknown_type，停止该卷（不交）
  → AI 生成答案 → 组装表单（保留全部非答案字段 + answer{id}/answertype{id}/answerwqbid）
  → 保存（pyFlag="1"，一次性写入）→ 回查草稿存在
  → 提交（仅用户确认后，pyFlag=""，一次性写入）
  → 回查 record-list → record-detail
      明确已交 → submitted；明确仍是草稿 → 可按用户意图再走一轮（不自动）；
      说不清 → paper_unknown，停止，不重发
```

平台题目 ID 必填；选项原始顺序保留；媒体检测沿用 `mooc/questions.py::contains_media()` 思路并覆盖字体密文、iframe、图片题；报告锁、恢复、预检、答案复用、人工补答、未知提交状态处理复用 `AnswerRunner`（§7.5），超星只提供 API 适配。

## 6. 风控与停止条件

### 6.1 观察到的触发点【参考】

| 现象 | 出处 | 说明 |
| --- | --- | --- |
| 视频上报 403 | A `video_progress_log` | A 刷新 Cookie 甚至重新登录后重试，Studia 不重发 |
| 响应含「验证码」 / `validate` | 同上 | 「上报进度极其容易卡验证码」 |
| 人脸 | C | `#fcqrimg` / `.chapterVideoFaceMaskDiv`，只能作提示线索 |
| 视频内题目 | C | 随机作答或忽略，Studia 不用 |
| 高倍速记录清空 / 回退 | C 警告 | 1 倍速 |
| 监控心跳 / 计次 | A、B | 伪造行为，不做 |
| 多端登录 / 二次验证 | A 登录参数 `forbidotherlogin` / `doubleFactorLogin` | 存在开关，具体风控语义待验证 |
| 扫码确认后的双因素拦截 | E `api/qr_login.py`：确认响应 `containTwoFactorLogin` 为真 | 停下交人，不绕过（§2.4 ⑥） |
| 章节未开放 / 结课 / 锁定 | A、B | 平台直接拒绝或跳过 |
| 签到 | A `api/process.py::sign_succeeded` | 返回文本要**完整匹配**，避免 `unsuccessful` 含 `success` 子串误判 |
| 直播 | A、B | 独立计时接口，首期不支持 |

### 6.2 明确不做的事

1. 不识别、不猜、不自动通过验证码 / 滑块 / 人脸 / 二次验证。
2. 不伪造监控心跳、不刷学习次数、不调用「伪装浏览行为」接口。
3. 不屏蔽倍速限制、不超 1 倍速、不「瞬间完成」。
4. 不自动重发任何写入请求；不用 OCR 结果重发进度。
5. 不按答案覆盖率决定是否交卷；不自动重做；不自动开考。
6. 不使用第三方字体 CDN；不照抄 GPL 代码。
7. 不把读取失败当「没有任务」、保存成功当「任务完成」、回查不到当「提交成功」。
8. 锁章、闯关、关闭任务点、考试环境检查交用户或停止，不多次尝试撞开。

### 6.3 停止条件与异常分类【建议】

| 情况 | 动作 | 现有机制 |
| --- | --- | --- |
| 验证码 / 滑块 / 人脸 / 视频内题目 | 停止该单元，提示去平台处理 | `CaptchaRequired`（答题侧 `web/server.py` 转 409）/ `risk` finding |
| 直播 / 签到 | 标暂不支持 | `skipped_unit` + 说明 |
| 未知任务类型 / 题型 | 停止该单元 | `unknown_type`（`adaptation`） |
| 卡片 / 章节 / 记录读取失败 | 抛错停止，不画成空 | 平台异常 |
| 写入被业务码明确拒绝 | 不重发 | `PlatformRefusal` |
| 写入结果未知（超时 / 断连 / 不可解析） | 回查一次；仍说不清则停 | `unverified_unit` / `paper_unknown` |
| 403 / 限流 | 停，不重试写入，不换域名继续 | `RequestRateLimited` / `ExamServiceError` |
| 登录失效（经重复验证确认） | 停止任务，提示重新登录 | `AuthenticationExpired` → `lapse(platform)` |
| 单个业务请求 401/403 | 不清会话 | `signed_in()` 返回 `None` |
| 任务不可用（未创建 / 未开放 / 结课 / 锁定） | 跳过并说明 | `TaskUnavailableError`（`eligibility`） |
| AI 失败 | 停止该题 / 该卷 | `AIServiceError` |
| 服务端明确故障 | 停止队列 | `ExamServiceError` |

频率原则【建议】：课程、章节、卡片顺序执行；学习写入不并发，读取才允许小并发；保存请求也可能覆盖答案，不能随意重放。

## 7. 接入方案草稿（`cx/`）

### 7.1 文件划分

依赖方向保持 `core ← ai ← cx ← web ← tools`（`tests/test_layering.py` 同步加 `cx`）。

| 文件 | 职责 | 样板 |
| --- | --- | --- |
| `cx/api.py` | `CxApi`：Cookie 会话与 `access_token` 序列化、课程列表、章节、任务卡片、媒体状态、学习写入、作业与记录读取、`signed_in` 三态 | `mooc/api.py`、`zhs/api.py` |
| `cx/decode.py` | HTML → 结构：课程列表、章节、`mArg` 卡片、作业表单与题目；解析失败抛错 | A `api/decode.py` 的职责（自己实现） |
| `cx/rules.py` | 任务类型规则与完成规则；未知类型显式失败 | `mooc/rules.py`、`zyk/rules.py` |
| `cx/main.py` | `CxHandler`、`course_units()`、findings 收集（锁保护） | `mooc/main.py` |
| `cx/exam_api.py` | `CxExamAPI`：`AnswerRunner` 所需的目录/记录/试卷/提交/验证适配 | `zyk/exam_api.py` |
| `cx/questions.py` | 超星自己的题型映射、选项原始顺序、媒体检测、字体解密、答案格式 | `mooc/questions.py`（只借鉴思路） |
| `cx/memory.py` | 答案记忆，**首期不实现** | `mooc/memory.py` |

`core/` 不改，复用 `core/study.py`、`core/reporting.py`、`core/exam_errors.py`、`core/api_client.py`、`core/concurrency.py`、`core/task_capabilities.py`。各阶段具体要动哪些文件、新增哪些函数、离线测试怎么写，见 §10.3 的阶段表。

### 7.2 平台登记与周边修改

`web/platforms.py` 的 `PLATFORMS` 增加：

```
"cx": {
    "name": "超星学习通", "short": "超星",
    "login": "qr",              # 扫码首选（§2.4）；账号密码作后备；Cookie 导入不做
    "api": CxApi, "handler": CxHandler, "units": cx_units,
    "answer": False,             # 首期 False，答题后置
    "review": False, "needs_ai": False,
}
```

只加 `PLATFORMS` 不够，还要改：

- `_course_id`：`pid == "cx"` 用 `courseId + clazzId` 复合 id（现有顺序 `courseId → id → courseInfoId → openId → courseName` 会撞车）。
- `course_features` / `_task_key`：超星任务是任务点而非试卷，MOOC/ZYK 的 `category` / `paper_exam_id` 逻辑不适用，加独立分支。
- `_LOGIN_LABEL`：超星用扫码标签（智慧树已有的 `qr` 一类）。
- `web/login.py`：无需为超星新增流程——`login="qr"` 直接走现有扫码路径（`Login.start()` / `_qr_check` / `_qr_watch`），cx 客户端按 §10.2 的契约实现 `login_qr` / `login_qr_status` / `finish_qr_login` / `shared_exam_sso` / `close` 即可；`_needs_login()` 保持「只在明确失效或无可用登录时才重登」。
- `web/server.py`：`client(platform)` 构造 `CxApi(access_token=...)`；`drop()` 清 `rows` / `entries` / `cache` / `score_reads` 并 bump epoch；`save_sessions()` 写回 Cookie。

### 7.3 课程目录（`web/courses.py`）

- 行字段 `courseName` / `studySpeed` / 复合 id；进度未知不填 0%。
- `_read_tasks` 新增 `_cx_catalog()`：章节 → 卡片两层读取，可小并发读、写不并发。
- `_task_id` 新增超星分支（`knowledgeid:type:jobid`）。
- `completion_status` 映射 `submitted` / `draft` / `not_started` / `unknown` / `read_failed`；「任务点已通过」与「作业已提交」是两件事，不混成一个状态。
- `task_availability`：未知时间/状态/暂不支持 → `adaptation`；次数、截止、已提交 → `eligibility`；验证要求 → `risk`。
- 缓存 `CACHE_TTL = 600` / `WAITING_TTL = 30`；写入前后 `forget`（`?mock` 的 `/api/state` 是 mock.js 里同一份 platforms 对象，测这类流程要深拷贝）。

### 7.4 `run_resources` 与 `Reporter`

- 入口 `run_resources(handler, handler.resources(), course_name)`；单元提供唯一非空 `id` 与 `name`，可选 `fileType`。
- `handle_resource(client, node, reporter, cancel_event)` 返回 `success` / `skipped` / `error` / `cancelled`；认证失效与限流抛出。
- 单 worker 用协调者 client，多 worker 用 `clone()`（只复制认证状态与 session 配置，不触发登录）。
- `Reporter` 事件：`begin`、`add_total`、`detail`、`resources`、`unit`、`result`、`questions`、`activity`（超星首期不需要 activity）。`Reporter.emit()` 捕获回调异常只写 debug——不要把「事件没被消费」当失败。
- handler 由 `spec["handler"].__new__` + `__init__` 构造，`blocked` 与 findings 在 `finally` 里取，收尾逻辑要能被这种构造方式安全执行（`CLAUDE.md`「任务收尾读 `on_run` 要用 `getattr`」的教训）。

### 7.5 `cx/exam_api.py` → 复用 `AnswerRunner`（不另写 runner）

| 能力 | 超星实现要点 |
| --- | --- |
| `user_id` | Cookie `_uid` → `UID`，取不到抛错，不猜 |
| `catalog()` | 卡片 `workid` → `workId`；分页重复即停；读失败抛错 |
| `records()` | `record-list` / `record-detail`，读取有限重试 |
| `paper()` | `/mooc-ans/api/work` 题目页；结构校验自己写，`mooc/paper.py` 的兼容层是 MOOC 的，不能套 |
| `heartbeat()` | **no-op 并写明原因**：没有已验证的超星考试心跳接口，凭空造写入会污染平台 |
| `submit()` | `addStudentWorkNew`，一次性写入不自动重试；`pyFlag` 区分保存 / 提交 |
| `verify_submitted()` | 提交后 `record-list` → `record-detail` 有限重试；确认不到返回 False，让 runner 走「未确认」分支 |

状态机与现有实现对齐：已有未知提交先 `recheck_unknown()` + `records()` 核对，确认仍是草稿才可能重新提交（`mooc/answer.py` 的既有语义）；已有报告读不出来要报错，不能当「没有报告」；异常分类不能仅凭 HTTP 状态：明确业务拒绝 → `PlatformRefusal`，认证 / 限流 / 传输失败 → `ExamServiceError`，任务不可用 → `TaskUnavailableError`，AI 失败 → `AIServiceError`。

### 7.6 findings、unit 与 parser 登记

- finding 用 `core/observability/findings.py::make_finding(...)`；多线程下锁追加（参考 `mooc/main.py::_record_finding`）。`evidence` 只放白名单键并过脱敏；上限 `MAX_FINDINGS = 30`、`MAX_LOGS = 25`、`MAX_FIXTURES = 5`。
- 学习单元证据参考 `mooc/main.py::_study_unit_evidence()`：`stage="study_unit"`、`type_name`、`title`、`snapshot`；可回放时加 `{"parser": "cx.unit", "data": node}`。
- failure class 只有 `adaptation` / `protocol` 自动进「适配上报」。

建议的 finding code：

| code | 何时产生 | failure class |
| --- | --- | --- |
| `unknown_type` | 任务 / 题型无法识别 | `adaptation` |
| `font_decrypt_failed` | 字体映射为空或命中率过低 | `adaptation` |
| `skipped_unit` | 非任务点 / 暂不支持（直播、签到） | `adaptation`（或 `eligibility`） |
| `unverified_unit` | 写入结果未确认 | `protocol` |
| `paper_unknown` | 提交后回查不到 | `protocol` |
| `paper_skipped` | 任务不可用 | `eligibility` |
| `paper_error` | 读取或提交被平台拒绝 | `protocol` / `transient` |
| `resource_error` | 单元学习失败 | `transient` |
| `empty_units` | 课程没有可学单元 | `adaptation` |
| `unsupported_course` | 课程级不支持 | `eligibility` |
| `captcha_required` / `face_required` | 需要人处理 | `risk` |

登记点（都要改）：`core/observability/findings.py` 的 `PLATFORM_NAMES` 加超星、`FIXTURE_PARSERS` 加**独立**的超星题目 parser；`core/observability/runs.py` 的 `UNIT_PARSERS` 加 `cx.unit`（现为 `("mooc.unit", "zhs.ai_unit", "zhs.course")`，`MAX_UNITS = 5000`）。

### 7.7 会话、脱敏、回放与 sandbox

- **会话**：`CxApi.access_token` 是 Cookie jar 的序列化串；恢复失败构造期抛 `AuthenticationExpired`；三态失效判定；登录恢复后做最小课程读取验证。
- **脱敏**：复用 `core/observability/redact.py` 三层脱敏。fixture、snapshot、unit 证据、题目证据**必须先脱敏再落盘**——Cookie、`enc`/`dtoken`/`jtoken`、姓名、手机号、邮箱、学号、签名都不能进报告或 `tests/fixtures/`。
- **回放与 sandbox**（必须独立 parser，不能复用 MOOC/ZYK）：
  - `web/sandbox.py::ANSWER_PARSERS` 加 `"cx.work": ("cx",)`；`STUDY_PARSERS` 加 `"cx.unit": ("cx",)`。
  - `web/replay.py` 按.parser 分发，未知 parser 抛 `ValueError("unknown parser %r")`——新增超星分支。
  - `web/server.py::start_replay()` 用 sandbox stand-in；回放课程 id 形如 `replay-<report_id>`，找不到 sandbox 时 `Courses.units` 返回空，**绝不回退真实平台**；还在跑的回放 sandbox 不能被裁掉。
  - stand-in 只实现真实 runner 会调用的接口；保存 / 交卷 / 学习记录进内存，其他调用抛 `AttributeError`——不模拟真实网络副作用。
  - 本机预览跑回放要 `NO_PROXY='*'`（系统代理会截走发给本机假接口的请求）；结果只记 `replay_ok` / `replay_failed` 事件，不归档上报、不进 runs、不做重跑验证；有 findings 就算没跑完。
- **时间线 / 上报**：`run` 来自 `core/observability/runs.build_run`；托管模式 `Studia.on_run(check, run)` → `Hub.record_run`，收尾读 `on_run` 用 `getattr`；用户操作走 `Studia.on_event` → `Hub.record_event`，`kind` 只用约定取值。

### 7.8 里程碑总览

| 阶段 | 内容 | 验收标准 | 明确不做 |
| --- | --- | --- | --- |
| **M0 扫码登录 + 只读发现** | 扫码登录（§2.4 流程、§10.2 客户端契约）、会话恢复与失效三态、课程列表、章节、任务卡片、进度、单元展示 | 真实账号扫码能登录并恢复会话，稳定读出课程/章节/任务点；读取失败报错而不是显示空；除登录外零写入 | 任何写入、答题、AI |
| **M1 学习写入** | 视频（1 倍速、平台间隔、写后回查）、文档、阅读、图书 | 每个任务点写后能确认 `isPassed`；未确认停在 `unverified_unit`；不重发写入 | 倍速、瞬间完成、心跳、计次、验证码、人脸、直播、签到 |
| **M2 章节测验** | 题目解析（含字体）、答案生成、**保存优先**、提交需确认、提交后回查 | 保存 ≠ 完成；提交后能区分「已交 / 仍是草稿 / 说不清」；不自动重做 | 自动交卷、覆盖率驱动交卷、答案记忆 |
| **M3 考试与回放** | 考试目录与试卷、独立 parser 的回放 / sandbox、findings 上报闭环 | 回放能复现解析失败与平台拒绝；未知 parser 明确报错 | 硬编码 `examAnswerId`、自测 |
| **M4 答案记忆（可选）** | 独立 `cx/memory.py` | 只从平台明确揭示的标准答案学习；独立 key / scope / 表 | 复用 `mooc_key`、从解析失配的题学习 |
| **永不** | 验证码 / 滑块 / 人脸自动通过、倍速规避、监控心跳、计次伪造、写入重发、自动重做、第三方字体 CDN、照抄 GPL 代码 | — | — |

各阶段的文件、函数、接口约定与离线测试细化在 §10.3。

## 8. 没有真实账号无法确定的事项

| # | 事项 | 为什么现在定不了 | 怎么验证 |
| --- | --- | --- | --- |
| 1 | 扫码登录在**当前平台的实际行为**（uuid/enc 两路来源哪路可用、`type` 状态码语义、`createqr` 是否必须带 `type=3`、真实过期时长、会话亲和是否强制、双因素 `containTwoFactorLogin` 的表现） | 接口已由 E/F/G 三家实现证实，但中间态语义只有 E 完整解释，三家都没在本平台之外验证过 | 真实账号把等待 / 已扫 / 确认 / 取消 / 过期各状态走一遍并抓包；确认后才能按 §10.2 契约定稿 |
| 2 | **当前账号密码登录协议**（AES / 旧 DES / 其他；`uname` 是否加密；`fid` / `refer` 取值） | 两套参考实现互相冲突（已核实） | 真实账号试登录，比对请求体编码与响应；未验证前不写常量 |
| 3 | 登录失败 / 验证码 / 滑块 / 二次验证的**触发条件与响应形态** | 只有参考实现的推测 | 真实账号故意输错、换 IP / 换设备观察 |
| 4 | **`personid`** 是否为通用必填参数 | F/G 只在 `gas/clazzperson` 里用，且取值就是 `cpi`（已核实）；其他接口是否也要【待验证】 | 遇到要求 `personid` 的接口时按 `cpi` 试，真实抓包确认 |
| 5 | `uid` / `fid` / `cpi` / `clazzid` / `courseid` 的**准确来源与必需 Cookie** | 只能从参考实现反推 | 真实课程页 + 卡片页对照 |
| 6 | 课程列表接口（`courselistdata` POST vs `courses/list` GET）、Referer 是否必需 | 两套并存，且 A 注明接口「抽风」 | 两种都试，确认哪个稳定 |
| 7 | **结课 / 锁定 / 未开课**的可靠字段 | 只有 `not-open-tip`、`ifOpen` 等推测 | 找一门已结课与一门未开课的课对照 |
| 8 | 章节 `has_finished`、`jobCount`、`need_unlock` 的语义与可靠性 | 只有参考解析 | 对照真实章节页与任务点实际状态 |
| 9 | 任务卡片：URL 前缀、`num` 语义、页数来源（`cardcount`）、`mArg` 提取健壮性 | 两套实现不同 | 真实章节逐页对照，验证去重 |
| 10 | 无 `job` 的 `workid` / 阅读卡片在**当前页面**是否仍存在 | 只有 A 的回归测试与旧卡片 | 真实课程里找这类卡片 |
| 11 | 视频 **`enc` 精确拼法**（公式、常量、参数类型、时间取整） | 只有 A 的 `get_enc` 与 B 的另一套 MD5 | 真实播放器上报一次，比对平台是否接受 |
| 12 | 视频**上报间隔**（`reportTimeInterval` 是否真给）、**倍速上限**（`rt` 取值）、完成回查 | 参考实现各不相同（2s / 30–90s / 59.8s） | 真实视频跑一轮，观察是否触发验证码 |
| 13 | 文档 / 阅读 / 图书的**正式完成接口与成功响应**（`status`？`msg`？主机？） | 参考实现判据不一致 | 真实任务点写一次并回查 `isPassed` |
| 14 | 作业 / 考试**列表与入口**、题目页结构、表单字段集合 | 只有章节测验一条路径；C 的 `getAllWork` / `doHomeWorkNew` 只是页面路由 | 真实作业与考试页 |
| 15 | **题型编号**与答案格式（两套映射冲突） | A 与 C 互相冲突 | 每种题型在真实页面上验证「编号 → 题型 → 答案格式」 |
| 16 | `cxsecret` **字体代际**与两套解密方案是否适用 | 字集推断为思源黑体 CN Normal 1.004（§5.5），Studia 按位图还原 | 真实加密页面比对解密结果 |
| 17 | `addStudentWorkNew` 的**字段兼容性**、`pyFlag` 的准确取值与响应语义；调查资料里 `tempSave` / 逐题 `enc<题号>` 那套是否真实存在 | 前者只有 A 的用法；后者四个项目零匹配 | 真实作业先保存再提交，抓包核对表单 |
| 18 | 提交后 `record-list` / `record-detail` 的**字段与异步延迟** | 只有 A 的重试参数 | 真实提交后观察记录生成时间 |
| 19 | 是否存在**最短交卷时间**类限制 | 参考项目未涉及 | 真实考试尝试提前交卷 |
| 20 | 记录页能否**稳定提供标准答案**（决定答案记忆是否可行） | 只有 MOOC 的先例 | 真实已批改记录 |
| 21 | 统计 / 进度接口（`stat2-ans`）的 `jobEnc` / `pEnc` 语义与可用性 | 只有 B 的用法 | 真实课程页对照 |
| 22 | **实时风控**触发条件（多端登录、人脸、验证码、学习次数、频率） | 只能从代码注释与开关反推 | 真实环境观察；保守设计下尽量不触发 |
| 23 | 自测 `examId` / `examAnswerId` 的当前形态 | 只有 D 的旧实现 | 真实自测开始页 |
| 24 | 主机差异（`mooc1` / `mooc1-1` / `mooc1-2`）与 Referer 要求 | 参考实现不一致 | 真实请求对照 |

### 8.0 真实账号验证记录

**2026-12-10，一个没有课程的真实账号（只读）：**
- 扫码登录走通：`passport2.chaoxing.com/login` 必须用**电脑浏览器的 User-Agent** 访问。用手机 UA 会被 302 到 `/mlogin`，那个页面没有二维码。登录页里 `uuid` / `enc` 是空的 hidden input，由 `refreshQRCode` 给出；`createqr` 返回 PNG；`getauthstatus/v2` 在没扫码时返回 `{"status": false, "type": "3", "mes": "未登录"}`。扫码确认后换登录状态成功，存下的 cookie 重建会话后 `signed_in()` 为真。
- 课程列表 `mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata` 能读；没有课程时返回带 `null-data` 和「暂无课程」的页面，`decode_course_list` 判为空列表。
- 同一账号加了两门课后（只读）：课程行要用课程自己的 `cpi`（课程项里的 `<input class="curPersonId">`，也在课程链接的 `cpi=` 里），用账号 uid 去读章节页会被 302 到登录页。章节页的章节在 `<div class="chapter_item" id="cur<knowledgeid>" title="<章节名>">` 上，任务点数在 `<input class="knowledgeJobCount">`，旁边「N个待完成任务点」是提示不是名字。任务卡片翻页翻过最后一页时，页面里是没渲染的 `mArg = $mArg;`，按空页处理。两门课 65 个章节读出的任务卡片数（38、94）和章节页写的任务点数完全一致，类型只有视频和文档。
- 实际学习（同一账号，2026-12-10）：
  - 视频状态 `/ananas/status/<objectId>` 和进度上报 `multimedia/log` 必须带播放器页面当 Referer（`/ananas/modules/video/index.html`，音频用 `audio/index_new.html`），不带直接 403。带上后进度上报返回 `{"isPassed":false,"videoTimeLimit":false,"hasJobLimit":false}`，卡片上的 `playTime` 跟着涨，说明 `enc` 被接受。平台记的是最大播放位置，报一个更小的位置不会倒退。
  - 卡片里未完成的任务点带 `"job": true`，完成后这个键消失、`jobid` 还在；文档卡片完成前后都没有 `isPassed`，看过一部分的视频才有 `isPassed: false`。完成判断按「有 jobid 且没有 job:true，或 isPassed 为 true」。
  - 文档完成 `/ananas/job/document` 返回 `{"msg":"添加考核点成功","status":true}`，马上回查卡片就是已完成。
  - 进度上报偶尔断连接（这台 Mac 走本机代理 127.0.0.1:1082，断得比较勤），丢一次心跳不影响：下一次带更靠后的位置继续报，连续 3 次说不清才放弃这个视频。
  - 两门课都没有章节测验、作业、考试（作业页「暂无作业」，考试页「暂无考试」）。
- **2026-12-12，成员账号的「形势与政策」（服务器上的诊断报告，没有直接访问）：**
  - 打开章节测验之前就用空的 `workAnswerId` 去读 `record-list`，平台回的页面既不是记录列表也没有「暂无记录」，整份测验在打开前就停了。`record-list` 只回答一次作答：`workAnswerId` 来自打开后的作答页表单（两个参考项目都这样传，RRRRUDDDD 没有它就不读基线）。现在打开前不读；任务列表的状态看卡片自己的任务点标记（`job: true` = 未作答，没了 = 已完成）。
  - 记录列表按参考项目读的结构解析：`span.viewNum`「第N次」+ `span.viewScore`「N分」。RRRRUDDDD 实测（2026-10-04）打开作答页时平台就建一条 0 分记录，交卷后原地改这一条的分数、序号不变，所以交卷确认改成「打开后的基线里恰好一条记录新出现或分数变了」，再看 `record-detail`。认不出的记录页只在日志里记路径、标题、长度和 class 名，不记页面文字。
  - 已交过的测验打开后是成绩页（有「我的答案」、没有 `answerwqbid`），直接跳过，不再当作答页解析。
  - 章节正文里插的图片是 `property.module = "insertimage"` 的卡片：有 `jobid`，但没有 `type`、没有 `job`，不是任务点。章节测验卡片的名字在 `property.title`，不在 `property.name`。
  - 以上记录页结构和交卷确认仍未在真实账号上验证。
- **2026-12-13，成员账号的「形势与政策」「毛概」（服务器上的诊断报告）：**
  - 两门课的章节测验都是字体加密，每页码位对应不同（「宪」在一页是「第」，另一页是「会」），连「忆」这种常用字也被拿来画别的字（毛概里画的是「因」）。乱码字和从题面推出的原字整理成了 `tests/test_cx_font.py` 的测试字体。
  - 打开作答页后读 `record-list` 基线，平台回了一个标题「提交失败」的提示框页面（class `AlertCon02`），原因看不到；现在日志会带上提示框里的字（数字打码）。
  - 讨论是 `property.module = "insertbbs"` 的卡片，同样没有 `type`：`property.isJob` 为 false 的是正文里的话题，不是任务点；`job: true` 的是要回帖的任务点。学习通的回帖还没做（参考项目都没有实现，协议要真实账号验证），先记为跳过（「讨论任务点要自己去回帖」），回过帖（`job` 键消失）就算完成。
- **还没验证**：视频播到结尾后平台是否回 `isPassed: true`（最短的视频 111 秒，在「知识论寻绎」的「9 科学知识-何朝安.mp4」，适合先试）；章节测验、作业、考试。

## 9. 参考项目信息出处

### 9.1 超星参考项目

| 主题 | 参考文件 |
| --- | --- |
| 登录（表单参数、成功判据、Cookie 校验、`uid`/`fid`、视频上报、作业提交与回查、答案归一化、计次与心跳） | `Samueli924_chaoxing/api/base.py` |
| 课程 / 章节 / 任务卡片 / 题目 / 表单解析（`mArg`、无 `job` 兼容、题型映射、选项排序） | `Samueli924_chaoxing/api/decode.py` |
| 登录加密（AES-CBC + PKCS#7 + Base64） | `Samueli924_chaoxing/api/cipher.py`、`Samueli924_chaoxing/api/config.py` |
| Cookie 文件与锁 | `Samueli924_chaoxing/api/cookies.py` |
| 字体解密（轮廓哈希） | `Samueli924_chaoxing/api/cxsecret_font.py`、`Samueli924_chaoxing/api/font_decoder.py` |
| 验证码（**不采用**） | `Samueli924_chaoxing/api/captcha.py` |
| 签到成功判据（完整匹配） | `Samueli924_chaoxing/api/process.py` |
| 直播（首期不支持） | `Samueli924_chaoxing/api/live.py`、`api/live_process.py` |
| 章节流程、任务分发、答题轮次 | `Samueli924_chaoxing/main.py` |
| 无 `job` 的 `workid` 卡片回归测试 | `Samueli924_chaoxing/tests/test_work_card_parse.py` |
| 作业完成 / 回查测试 | `Samueli924_chaoxing/tests/test_work_check.py` |
| 登录（DES）、课程列表 | `liuyunfz_chaoxing_tool/classis/User/__init__.py`、`liuyunfz_chaoxing_tool/utils.py` |
| 扫码登录（登录页取参、createqr、getauthstatus/v2、type 状态码、会话归属、确认后校验） | `RRRRUDDDD_chaoxing-gui/api/qr_login.py` |
| 扫码登录（refreshQRCode 取 uuid/enc、type=3 出图）；web AES 登录 | `MeTerminator_ChaoYuHelper/app/providers/chaoxing/auth.py`、`MeTerminator_ChaoYuHelper/app/crypto.py` |
| 扫码登录（refreshQRCode、3 秒轮询、type=2 过期自动刷新；Dart） | `AneryCoft_course_helper/lib/api/login.dart`、`AneryCoft_course_helper/lib/pages/login.dart`、`AneryCoft_course_helper/lib/utils/encrypt.dart` |
| 章节解析、统计与进度接口 | `liuyunfz_chaoxing_tool/classis/Course/__init__.py` |
| 课程级跳过（结课 / 锁定）与任务分发 | `liuyunfz_chaoxing_tool/functions/deal_mission/deal_course.py` |
| 视频等时长循环（≈59.8s） | `liuyunfz_chaoxing_tool/functions/set_time/deal_time.py` |
| 媒体基类与各类型完成接口 | `liuyunfz_chaoxing_tool/classis/Media/__init__.py`、`Video.py`、`Document.py`、`Read.py`、`Book.py`、`Live.py` |
| 页面路由、任务搜索、题型映射、倍速警告、`rateHack`（**不采用**）、提交 / 保存按钮 | `ocsjs_ocsjs/packages/scripts/src/projects/cx.ts` |
| 字体位图解密 | `ocsjs_ocsjs/packages/scripts/src/utils/font-decrypt/*.ts` |
| 自测入口、`examAnswerId`、缺失答案不报成功 | `notnotype_xxt/main.py`、`notnotype_xxt/tests/test_course_parameters.py` |

### 9.2 Studia 侧接入点

| 主题 | Studia 文件 |
| --- | --- |
| 平台登记、`_course_id`、`_task_key`、登录标签 | `web/platforms.py` |
| 登录流程（browser / qr）、客户端替换与会话保存 | `web/login.py` |
| 课程目录、任务可用性、完成状态、缓存 | `web/courses.py` |
| 任务启动、异常分类、回放入口、会话与缓存清理 | `web/server.py` |
| sandbox stand-in 与 parser 映射 | `web/sandbox.py` |
| 回放分发（未知 parser 报错） | `web/replay.py` |
| 会话保存 | `core/settings.py` |
| `run_resources` 契约与单元去重 | `core/study.py` |
| 进度事件与渲染容错 | `core/reporting.py` |
| 读取重试 / 写入不重试 / `clone()` | `core/api_client.py` |
| 答案记忆抽象 | `core/answer_memory.py` |
| 并发校验 | `core/concurrency.py` |
| 任务可用性分类 | `core/task_capabilities.py` |
| 考试异常分类 | `core/exam_errors.py` |
| findings / parser 登记 | `core/observability/findings.py`、`core/observability/runs.py` |
| 三层脱敏 | `core/observability/redact.py` |
| handler / 单元 / findings 样板 | `mooc/main.py` |
| `AnswerRunner` 状态机、未知提交回查 | `mooc/answer.py` |
| 题目归一化、选项顺序、媒体检测 | `mooc/questions.py` |
| 并行读取样板 | `mooc/parallel.py` |
| 考试 API 适配样板 | `mooc/exam_api.py`、`zyk/exam_api.py` |
| 客户端样板（`access_token`、用户 ID） | `mooc/api.py`、`zhs/api.py` |
| 分层依赖测试 | `tests/test_layering.py` |

## 10. 分歧与裁决

三份调查资料（DeepSeek / Kimi / MiniMax）在多数事实上一致，以下逐条列出分歧、回查源码的结果与裁决。凡标「已核实」的都是本次对着 `/tmp/cx-ref/` 源码确认过的；其余保持【待验证】。

### 10.1 协议分歧与裁决

| # | 分歧 | 双方说法 | 回查结果 | 裁决 |
| --- | --- | --- | --- | --- |
| 1 | **登录加密** | 一派 AES-CBC、用户名和密码都加密、`fid=-1`；一派 DES、只有密码加密（用户名明文）、`fid=314` | 已核实：A `api/cipher.py:32-45` + `api/config.py:3`（key=IV=`u2oh6Vu^HWe4_AES`，PKCS#7，Base64）；B `utils.py:126-129`（key=IV=`u2oh6Vu^`，PKCS#5，hex）+ `classis/User/__init__.py:41`（`uname` 用明文 `username` 直接 format 进表单）；`refer` 一个是 `i.chaoxing.com` 单次编码、一个是 `i.mooc.chaoxing.com` 双重编码 | 两套都只是「参考实现事实」。Studia 不实现账号密码登录，待真实账号抓包定论后再做；不写任何常量进代码，**绝不两套都试** |
| 2 | **课程列表接口** | `POST /mooc2-ans/visit/courselistdata`（表单 courseType 等）vs `GET …/visit/courses/list` | 两套在 A、B 里都真实存在（A `api/base.py`、B `classis/User`），是不同代际或不同入口 | 以 A 的 POST 为主参考（较新、参数齐全）；B 的 GET 作候选。真实验证后只保留一个；读失败抛错不当空列表。两者都要带 `Referer` 的说法【待验证】 |
| 3 | **任务卡片 URL 与分页** | `GET /mooc-ans/knowledge/cards` + `num=0..6` 拼接 vs `GET /knowledge/cards`（无前缀）+ 先查 `studentstudyAjax` 的 `cardcount` | 两套都存在（A / B）。`v` 参数值不同（`2025-0424-1038-3` vs `20160407-1`），说明是不同代际 | 页数优先 `cardcount`（验证可用后）；否则 `num` 递增 + 唯一键去重 + 连续重复页即停。A 的「非 200 返回空列表」和「结果相加不去重」是反面参考，禁止照抄 |
| 4 | **文档 / 阅读成功判据** | 只看 HTTP 200（A）vs `json["status"]` 为真（B，主机还是 `mooc1-2`） | 双方都如实转述了自己的源码，分歧是真实的代际差异 | 取最强判据：显式业务字段（`status` / `isPassed`）**加**写后回查；HTTP 200 与普通 `msg` 不算成功。主机差异【待验证】 |
| 5 | **视频 `enc` 公式** | A：`md5("[clazzId][userid][jobid][objectId][playingTime*1000][d_yHJ!$pdA~5][duration*1000][0_duration]")`；B：另一套 MD5、字段来源不同 | 已核实 A `api/base.py:656-660`；B 的 `Video.get_url()` 确实用了不同的字段来源 | 记 A 公式为「待验证参考」；首期实现以「平台接受、`isPassed` 为真」为唯一判据，公式无效就停下报告，不硬编码当事实 |
| 6 | **作业提交协议** | A：`POST /mooc-ans/work/addStudentWorkNew`，表单原样保留 + `answer{id}`/`answertype{id}`，`pyFlag` 区分保存/提交；另一份资料说 `tempSave=1&type=1` 暂存、逐题 `enc<题号>`（明文 MD5）、`work/answerValidate` 查剩余次数、`work/GetWorkInfo` 回读 | 已全量搜索：`tempSave` / `answerValidate` / `GetWorkInfo` / `work-answer-work` 在四个参考项目里**零匹配**；A 的 `addStudentWorkNew` 在 `api/base.py:1208`（带 `/mooc-ans` 前缀），另一份资料写的无前缀路径无源码佐证 | 只把 A 的路径（§5.7）写进设计；`tempSave` / 逐题 `enc` 那套**整体标【待验证】，不进设计**，等真实抓包再定 |
| 7 | **题型编号** | A：`0`单选 `1`多选 `2`填空 `3`判断 `4`简答；C：`0`single `1`multiple `3`judgement、`2/4/5-10`completion、`11`line `14`fill `15`reader `20`common_options | 已核实双方（A `api/decode.py:494-501`；C `projects/cx.ts::getQuestionType`）。冲突真实存在：`4` 一边是简答一边是填空 | 首期只支持交集 `0`/`1`/`3`；其余 `unknown_type` 停下。三份资料对 C 的转述还不一致（一份把 `2` 记成简答、`4` 记成填空），一律以真实页面验证为准 |
| 8 | **作业卡片无 `job` 字段** | A：`jobid` → `property._jobid` → `property.workid` 兜底；B：`job is None` 直接丢 | 已核实 A `api/decode.py:377-390` 与 A 的回归测试 `tests/test_work_card_parse.py` | 采用 A 的兜底链（合规重写）；B 的做法会造成「章节完成但作业从未提交」，禁止 |
| 9 | **`personid`** | 一份资料把它列入公共参数表，原四个参考项目零匹配 | **用户补充的 F/G 给出来源**：`GET mooc1-api.chaoxing.com/gas/clazzperson` 传 `personid = cpi`（F `app/providers/chaoxing/courses.py:44-55`；G `lib/api/course.dart:41-52`，取班级加入时间） | 至少在 `gas/clazzperson` 场景 `personid` 就是课程的 `cpi`；是否为其他接口的通用必填参数仍【待验证】，仍不凭空带上，用到处再按 §1.3 补验证记录 |
| 10 | **扫码登录** | 一份资料给出 `getQrCode` / `qrLogin` 的猜测路径 | 原四个参考项目零实现，猜测路径无任何抓包佐证；用户补充的 E/F/G 三个项目证实真实接口是 `createqr` + `getauthstatus/v2`（§2.4） | 不写猜测路径；按 §2.4 流程与 §10.2 契约实现，分歧细节见裁决 13–16，真实账号验证后定稿 |
| 11 | **提交后确认** | A：`record-list` → `record-detail`，读不到成绩返回成功；B/C：无此环节 | 已核实 A `api/base.py:1284` 起的实现（5 次 × 1.5s） | 采用 A 的回查链，但**读不到 ≠ 成功**，记 `paper_unknown` 停下（修掉 A 的反面行为） |
| 12 | **最短交卷时间** | 一份资料认为可能存在、一份未提 | 参考项目均无此机制 | 不外推 MOOC 的 `wait_min_submit()`；真实考试页出现类似字段时再按平台实现 |
| 13 | **扫码 uuid/enc 来源** | E：GET 登录页，从隐藏 `input` 取 `uuid`/`enc`/`doubleFactorLogin`/`forbidotherlogin`；F/G：POST `refreshQRCode` 直接返回 uuid/enc | 已核实三家源码（E `qr_login.py::create_session`；F `auth.py::qr_start`；G `login.dart::getQRCodeData` + `pages/login.dart::_updateQRInfo`） | 主用 `refreshQRCode`（两家独立一致、不用解析 HTML），登录页解析作后备；这是只读取参，可以逐个试，真实验证后固定一种 |
| 14 | **createqr 是否带 `type=3`** | F 带；G 的 API 注释带、页面实现不带；E 不带 | 三家图片 URL 都带 `uuid` 与 `fid=-1`，分歧只在 `type=3` | 【待验证】：先按带 `type=3` 出图，拿不到图片再退到不带；出图失败是硬失败，不拿空图冒充二维码 |
| 15 | **轮询状态码语义** | 只有 E 完整解释 `type`（3 等待 / 4 已扫 / 2 过期 / 6 取消 / 7 错误，`status=true` 确认）；G 只处理 `status` 与 `type=2`；F 只看 `status` | 已核实三家源码；G 的 3 秒轮询与「见 2 自动刷新」旁证 2=过期 | 采用 E 的映射并翻译成 Studia 状态码（§10.2 契约表）；未知 type 按等待继续轮询；真实账号逐状态验证后定稿 |
| 16 | **会话归属与确认后 Cookie** | E 强调 uuid/enc 绑定登录页会话（「服务端会话归属校验」），确认后从同一 cookie jar 取 `_uid`；F/G 靠各自 HTTP 客户端 jar、未显式讨论 | E 的 180 秒（`QR_SESSION_TTL_SECONDS`）是它自己会话仓库的 TTL，不是平台过期时长 | Studia 全链路同一会话（login_qr / login_qr_status / finish_qr_login 同一 client）；过期以 `type=2` 为准由 `web/login.py` 自动刷新；双因素 `containTwoFactorLogin` 在 finish 抛错 |

### 10.2 登录方式裁决（三选一的推荐）

比较见 §2.5，结论：

1. **扫码登录是首期方式**（`web/platforms.py` 里 `login="qr"`）：E/F/G 三家独立实现证明 `createqr` + `getauthstatus/v2` 真实存在，不碰账号密码与 AES/DES 分歧，验证码 / 滑块 / 双因素都在用户手机上完成，且 Studia 的 qr 页面与轮询框架（`web/login.py`）现成。风险集中在状态语义与参数细节，全部列入 §8 #1 的真实验证清单。
2. **账号密码登录（`fanyalogin`）作后备**：价值在无人值守恢复会话，但加密协议（四份 AES vs 一份 DES）、失败语义未定。落地前置条件：真实账号抓包确认加密与失败响应；凭据走脱敏（`core/observability/redact.py`），`validate` 只在用户自己提供验证码时填写。
3. **不推荐浏览器 Cookie 导入**：成员是学生，不会从开发者工具复制 Cookie；本文保留其技术要点作兜底记录，不做界面。
4. **回退顺序**：扫码为主；会话失效时提示重新扫码；账号密码在验证完成后作为可选入口加入，不改变主路径。

**cx 客户端要提供什么，才能直接接上 `web/login.py` 的 `_qr_check`**（已核实 `web/login.py:40-200`、`zhs/api.py:405-431` 的现有约定）：

| 成员 | 返回 / 行为 | 对接点 |
| --- | --- | --- |
| `CxApi()` 无参构造可用 | 实例自带独立 HTTP 会话 | `Login.start()` 每个登录页各建一个 client（`platform.spec["api"]()`），天然满足会话亲和（§2.4 ④） |
| `login_qr()` → `(qr_token, image_bytes)` | 内部取 uuid/enc（`refreshQRCode` 主、登录页后备）→ `GET createqr` 拿图片字节；实例记住 uuid/enc；`qr_token` 直接用平台 uuid；失败抛异常 | `Login.start()` 把 `image_bytes` 交给 `web/platforms.py::_data_url` 转 data URL（识别 png/gif/jpeg）；过期自动刷新（`status=2`）时会对同一 client 再调一次，须重新取新 uuid/enc |
| `login_qr_status(qr_token)` → `dict`，含 `"status": int` | POST `getauthstatus/v2`（同一会话），把平台响应**翻译**成 Studia 状态码（下表）；网络异常抛 `PlatformUnavailable`（页面显示等待，不判死） | `_qr_check()` 按 status 分发：`-1` 等待扫码、`0` 已扫待确认、`1` 确认、`2` 过期自动刷新、`3` 手机取消；其他值按等待 |
| `finish_qr_login(once_password)` | 忽略 `once_password`（超星没有一次性密码，登录 Cookie 直接落在轮询会话里）；POST `courselistdata` 验证会话；从 cookie jar 取 `_uid`/`UID`，缺失或验证失败抛异常；成功则 `self.access_token = <cookie jar 序列化>`；`containTwoFactorLogin` 为真时抛中文错误 | `_qr_check()` 在 `status==1` 时调用；抛错页面显示「扫码已确认，但登录没完成（…）」；成功后该 client 成为 `platform.client`，`app.drop(platform)` + `save_session(platform.id, client)` |
| `shared_exam_sso()` | no-op（超星首期没有考试 SSO） | `_qr_check()` 登录成功后会对所有 qr 平台起 `_exam_sso` 线程调它；没有这个方法会每次登录记一条 AttributeError 警告 |
| `close()` | 关闭会话 | 淘汰旧二维码（`QR_TABS=3`）、取消、退出登录时调用 |
| `access_token` 属性 | Cookie jar 序列化串 | `core/settings.py::save_session` 存它 |

平台响应 → Studia 状态码的翻译表（`login_qr_status` 内部）：

| 平台响应 | Studia `status` | 说明 |
| --- | --- | --- |
| `status == true` | `1` | 已确认；含 `containTwoFactorLogin` 时也返回 1，由 `finish_qr_login` 抛错说明 |
| `type == "3"` | `-1` | 等待扫码 |
| `type == "4"` | `0` | 已扫码待确认（响应带 `nickname`/`uid`，可用于日志，注意脱敏） |
| `type == "2"` 或 `mes` 含「失效」「过期」 | `2` | 过期 → 自动重取二维码 |
| `type == "6"` 或 `mes` 含「取消」 | `3` | 手机取消 |
| `type == "7"` / 其他未知 | `2` | 按过期刷新处理；连续失败由 `QR_REFRESHES = 5` 兜住（真实验证后如需独立错误态再改 `web/login.py`，本任务范围外） |

`_qr_watch` 每 2 秒在服务端兜底轮询（`QR_WATCH = 15 * 60`），页面不轮询也能完成登录；这些常量与智慧树共用，超星不另设。

### 10.3 各阶段实施细化（修改文件 / 新增函数 / 接口约定 / 离线测试）

以下函数名是建议签名，实现时可调整；「离线测试」全部不联网。

**M0 扫码登录 + 只读发现**

- 新增 `cx/__init__.py`、`cx/api.py`、`cx/decode.py`、`cx/rules.py`、`cx/main.py`：
  - `CxApi(access_token=None)`：Cookie jar ↔ `access_token` 串；`my_course_list(page_size, strict)` → `{"rows": [...]}`；`chapters(course, clazz, cpi)`；`cards(course, knowledge)`；`signed_in()` 三态。
  - 扫码（§10.2 契约）：`login_qr()`、`login_qr_status()`、`finish_qr_login()`、`shared_exam_sso()` no-op、`close()`。
  - `decode.py`：`decode_course_list(html)`、`decode_chapters(html)`、`decode_cards(html)`（`mArg` 容错解析 + 去重 + 缺字段不静默）。
  - `CxHandler.resources()` 产出 `"<knowledgeid>:<type>:<jobid>"` 单元；未知类型记 `unknown_type` finding。
- 修改：`web/platforms.py`（`login="qr"` 登记 + `_course_id` 复合 id 分支 + `_task_key` 分支 + `_LOGIN_LABEL`）、`web/server.py`（`client()` 构造、`drop()`、`save_sessions()`）、`web/courses.py`（`_cx_catalog()`、`_task_id`、`completion_status`）、`core/observability/findings.py`（`PLATFORM_NAMES`）、`core/observability/runs.py`（`UNIT_PARSERS` 加 `cx.unit`）、`tests/test_layering.py`。`web/login.py` 不改（复用 qr 路径）。
- 接口约定：读失败一律抛 `PlatformUnavailable` / `AuthenticationExpired`；`signed_in()` 返回 `True`/`False`/`None`；所有读取走 `core/api_client.py` 的 `READ_PAUSES`；扫码轮询网络异常只抛 `PlatformUnavailable`，不判死。
- 离线测试：`tests/cx/test_qr_login.py`（平台 JSON → Studia 状态码映射全表；login_qr / status / finish 用同一 session；finish 无 `_uid` 抛错、双因素抛错；过期后 `login_qr()` 重取新 uuid；`login_qr()` 返回图片字节与 token）、`tests/cx/test_decode_courses.py`（HTML fixture → 课程行，`not-open-tip` 跳过）、`tests/cx/test_decode_cards.py`（`mArg` 容忍空格/`catch` 尾、`num` 重复页去重、无 `job` 的 `workid` 卡片保留）、`tests/cx/test_session.py`（Cookie 三态：无 `_uid` 失效、网络异常 `None`、`login` 子串不误判）、`tests/cx/test_units.py`（单元 id 唯一非空、未知类型产出 finding）。

**M1 学习写入**

- `cx/api.py` 增：`video_status(object_id, fid)`、`video_progress(course, job, dtoken, playing_time, dtype, isdrag, rt)`（含 §4.4 参数表与 `enc` 待验证公式）、`complete_document/read/book(job, knowledge, jtoken)`。
- `cx/rules.py`：`handle_video`（1 倍速节奏、`reportTimeInterval`、`isdrag=3/0/4`、写后回查 `isPassed`）、`handle_document/read/book`（`status` 判据 + 回查）；`clone()` 只复制认证状态。
- 接口约定：写入不自动重试；结果说不清 → `unverified_unit` 并继续后续单元；403/验证码/人脸/操作异常 → 停止整个任务并交人；视频串行。
- **M1 落地状态**：`web/platforms.py` 已登记 `CxHandler`；复用 `core/study.run_resources` 与 `Reporter`。已完成任务点不写入并上报 `done`，未知/不支持类型分别记 `unknown_type` / `skipped_unit`。写后平台未确认记 `unverified_unit`，不自动重发。`web/server.py` 将学习写入验证码/风控异常映射为「等你操作」。
- 离线测试落在平铺的 `tests/test_cx_study.py`、`tests/test_cx_study_web.py`：参数与 `enc`、假时钟节奏、`isdrag`、回查、超时不重发、HTTP 200 + `status:false`、风控停止，以及真实 `Studia._run_job` 的 finding / `issue_check` 链路和 Node 执行真实 `course.js`。
- **待真实验证**：当前 `enc` 是否仍有效、平台实际回查字段、视频 403 与业务拒绝的完整响应形态；离线通过不代表这些协议已验证。
- 离线测试：`tests/cx/test_video_report.py`（参数组装、`enc` 公式按 §4.4 原文锁定、`isdrag` 序列）、`tests/cx/test_write_guard.py`（不重发：模拟超时后不再发第二次请求）、`tests/cx/test_complete_judgement.py`（HTTP 200 + `status:false` 不算成功）。

**M2 章节测验（代码与离线测试已实现，真实账号协议仍待验证）**

- 新增 `cx/exam_api.py`（§7.5 的 `AnswerRunner` 适配）、`cx/questions.py`（题型映射 `0/1/3`、选项原始顺序、字体解密硬失败、判断题多形态归一化）。
- `web/platforms.py` 登记答题能力，`web/courses.py` 将章节卡片 `type=workid` 和独立作业合并显示。`web/server.py::_answer()` 通过 `CxExamAPI` 将章节测验接入共享 `AnswerRunner`。独立作业通过 §5.1 的手动入口操作。
- 接口约定：`paper()` 读 `/mooc-ans/api/work`；保存与提交分别使用 `pyFlag="1"` / `""`，每次只发一个写入 POST；保存成功后自动提交才允许最终交卷；最终写入超时后只读回查，绝不自动重发。
- `workAnswerId` 是本轮表单身份，必须保留并用于回查匹配；多选按选项提交值去重排序后无分隔拼接，判断题写小写 `true` / `false`。原始题干 HTML 与纯文本同时保留，供媒体检测、上报和回放使用。
- 保存返回 `saved`，不表示任务点完成；提交须由 `record-list` 中本轮 `workAnswerId` 的已提交状态、新作答次数和 `record-detail` 的「我的答案 / 正确答案」共同确认。回查区分 `submitted` / `draft` / 无法确认；登录页、未知记录页和缺少本轮记录都不能当成已交或空记录，无法确认保持 `submission_unknown`。
- 当前 `workAnswerId` 为草稿时，`paper()` 保持本轮可继续作答；历史 attempt 已提交不能覆盖当前草稿。章节作业没有已验证的平台考试心跳，`heartbeat()` 安全 no-op，`AttemptClock` 的本地截止时间与 `wait_min_submit()` 保护仍由共享 runner 执行。
- 章节测验只进入答题任务，不再作为学习单元、学习跳过 finding 或学习成功/失败结果；课程格子的单元 ID 与学习进度 key 统一为卡片 `jobid`。离线回放把这类 `cx.unit` 按 MOOC 的 `answered` 语义交给答题，不判定学习通过/失败。
- 同一客户端内学习与答题共享一次章节/卡片读取；`Courses.forget()` 同时清理这份目录和网页列表缓存，避免写入后继续读到旧状态。目录读取仍走 `CxApi._read()` 的 `READ_PAUSES`。
- 课程/章节/试卷读取遇到跳转 `passport2` 登录页时抛已确认的 `AuthenticationExpired`，`signed_in()` 仍保留 `True` / `False` / `None` 三态；`CxCaptchaRequired` 在课程读接口和 HTTP 入口统一映射为 409 中文提示。
- 非自动交卷也会把 AI 答案保存为学习通草稿；检测到 `.font-cxsecret` 时先按 §5.5 还原，认不出字的题 finding 为 `font_decrypt_failed`，这份卷不交（2026-12-13 起；之前整卷直接停）。
- 原始整卷捕获 parser 为 `cx.work`；`web/replay.py` 和 `core/observability/findings.py::FIXTURE_PARSERS` 已接入，未知题型、选项结构异常只上报，不猜答。首期不启用 MOOC 答案记忆。
- 离线测试：`tests/test_cx_questions.py`、`tests/test_cx_exam_api.py`、`tests/test_cx_font_replay.py`、`tests/test_cx_answer_web.py`、`tests/test_cx_m2_fixes.py`；脱敏 fixture 位于 `tests/fixtures/adaptation/cx-work-*.json`。假客户端与假 AI 经真实 `Studia._answer` 验证保存 / 自动交卷路径，全程不联网。
- **待实课验证**　题型编号、选项值及字母、隐藏表单字段、保存与提交响应、记录页文案、草稿回查和可重做语义。字体还原见 §5.5。

**M3 回放（已落地）**

- 修改：`web/sandbox.py`（`ANSWER_PARSERS["cx.work"]`、`STUDY_PARSERS["cx.unit"]`，新增 `CxExams` / `CxCourse` 两个内存假平台）、`web/replay.py`（`replay_unit` 的 `cx.unit` 分支）、`web/server.py`（`start_replay` / `_study_replay` 的学习通分流）。`web/hosting.py::report_checks` 与 `Courses.units` 的 sandbox 规则是通用的，无需改动。
- 回放答题：存下的 `cx.work` 整卷题交给 `CxExams`（`CxExamAPI` 形状：`register` / `records` / `paper` / `submit` / `verify_submitted`），跑真实 `AnswerRunner`；每份卷一个未交尝试、无时限，交卷只写内存。读不懂的题由 runner 记 finding，整卷 `needs_review`，回放记 `replay_failed`。
- 回放学习：存下的 `cx.unit` 卡片组成一章假课程，`CxCourse`（`CxApi` 形状：`chapters` / `cards_for` / `video_status` / `video_progress` / `complete_*` / `unit_passed`）跑真实 `CxHandler`。视频状态只留 1 秒未播，真实上报循环第一轮即到达时长，**不等真实倍速**；完成回查读的是被写入标记的卡片。未知类型卡片仍记 finding，回放失败。
- 离线判定：`replay_unit({"parser": "cx.unit"})` 用 `cx/rules.py::card_state` 判断——`unknown` 与 `skipped`（直播等有意跳过）都算未修好；`unverified_unit`（卡片读得懂、平台没确认写入）不做离线判定，留给下一次真实运行。
- 结果只记 `replay_ok` / `replay_failed`，不归档上报、不进 runs；`replay-` 课程找不到 sandbox 时 `Courses.units` 返回空，绝不回退真实平台。
- 离线测试：`tests/test_cx_replay.py`（真实 `start_replay` 全流程、零网络请求断言、托管 check 分类）。
- **未验证假设**：沙箱只保证真实 runner / handler 的代码路径被走到，真实平台的视频时长、进度回查与完成确认语义仍须真实账号核对。

**M4 答案记忆（可选）**

- 新增 `cx/memory.py`：`cx_key()`（scope + 题型 + 标题 + 排序后选项文本）、独立 `TABLE`；只学解析未失配且平台揭示标准答案的记录。

### 10.4 待真实账号验证的统一流程

每个验证项（§8 #1–#24）验证后在本文对应小节补一条「已验证：<日期>，结论」；与参考实现冲突时更新裁决表，而不是在代码里兼容两套。读接口遇到未知结构时记 finding 并附脱敏快照（`tools.save_fixture`），脱敏后才进 `tests/fixtures/`。

## 11. 文档状态

- 本文基于三份调查资料的合并去重、**七个**公开参考项目的源码回查（分歧点均已核实并注明行号；扫码登录部分依据用户补充的 RRRRUDDDD_chaoxing-gui / MeTerminator_ChaoYuHelper / AneryCoft_course_helper 三个项目，均为 GPL-3.0）与 Studia 仓库阅读写成；**没有真实超星账号**，未联网验证任何接口。
- 本文保留调查与设计记录；M0/M1 的实现与落地状态见 §10.3，协议参考与待验证标记不因代码落地而自动变成已验证。
- 所有「参考实现」都可能是旧代际；凡与当前平台不一致之处，以真实账号验证为准。真实验证时按 §8 补记录，并更新裁决表，不在代码里盲目兼容两套。
