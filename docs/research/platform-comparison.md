# Studia 与三平台开源项目对比

截至 2026-12-29，Studia 与同类项目的功能差距集中在学习通。智慧树的校内翻转课已经有只读目录，智慧职教校内课的课件异常处理已通过离线回归测试。对照三平台覆盖、多人托管和问题回放，在本次核查的项目中，尚未找到三项都领先 Studia 的项目。

对比基于当前工作树和各项目的公开源码、发行记录、问题反馈及自动化测试。功能覆盖按具体入口判断，区分章节测验、独立作业和考试。本次未用同一账号、同一课程做实测，线上成功率仍待验证。

| 比较维度 | 优先参考 | 与 Studia 的主要差异 |
| --- | --- | --- |
| 学习通 | [chaoxing-gui](https://github.com/RRRRUDDDD/chaoxing-gui)、[uxuescript](https://github.com/unraous/uxuescript) | 独立作业、闯关章节、人工复核和不同考试页面 |
| 智慧树 | [pjm314159/zhs](https://github.com/pjm314159/zhs)、[fuckZHS](https://github.com/VermiIIi0n/fuckZHS) | 多覆盖 Hike 校内翻转课 |
| 智慧职教 | [ICVE Toolkit Android](https://github.com/Ne0x-ai/icve-toolkit-android) | 遇到限流时，参考项目减少并发量，Studia 延长同一登录下的写入间隔 |
| 三平台网页适配 | [OCS](https://github.com/ocsjs/ocsjs) | 覆盖多代页面，新版职教云仍有兼容限制 |
| 多人服务与桌面发行 | [University Helper](https://github.com/sweetcornna/university-helper) | 每位用户有独立数据库，同时提供桌面安装包，覆盖学习通和智慧树 |

## 学习通

Studia 在 2026-12-10 合入学习通。现有音视频、文档、阅读、图书和章节测验，独立作业支持查看已有草稿和手动处理部分题型。随堂测验按活动编号去重，仅展示名称、状态和时间，作答需回到学习通。直播、投票、问卷和要求回帖的讨论也需要用户在学习通处理。[接入记录](https://github.com/yijunjie07/studia/pull/186) · [随堂测验对照源码](https://github.com/RRRRUDDDD/chaoxing-gui/blob/2edf5632c205962b0e3465fba59443203f7d2931/api/homework.py#L1545-L1643)

独立作业的草稿预览参考了 chaoxing-gui 的题型识别和 uxuescript 的材料边界、子题层级与连线分组。Studia 保留每道大题的原始顺序，按组展示纯文字内容，含复杂题的草稿整份只读。公开样本用于离线核对页面结构。[题型识别](https://github.com/RRRRUDDDD/chaoxing-gui/blob/2edf5632c205962b0e3465fba59443203f7d2931/api/decode.py#L1455-L1511) · [材料与子题](https://github.com/unraous/uxuescript/blob/928f7802bb125af832e2facd60f26f7ad0f817cf/injected/chaoxing/questions/folio.js#L33-L138) · [连线分组](https://github.com/unraous/uxuescript/blob/928f7802bb125af832e2facd60f26f7ad0f817cf/injected/chaoxing/selectors.js#L58-L64)

- **RRRRUDDDD/chaoxing-gui** 是独立作业和闯关课最直接的参考。v1.6.0 支持作业列表分页、暂存、人工核验、按顺序处理闯关章节、直播和资料下载。[功能表](https://github.com/RRRRUDDDD/chaoxing-gui/blob/v1.6.0/README.md#L22-L33) · [作业列表](https://github.com/RRRRUDDDD/chaoxing-gui/blob/v1.6.0/api/homework.py#L233-L345) · [暂存](https://github.com/RRRRUDDDD/chaoxing-gui/blob/v1.6.0/api/homework.py#L632) · [CI](https://github.com/RRRRUDDDD/chaoxing-gui/actions/runs/52216354461)
- **unraous/uxuescript** 的 v2.6.1 支持独立作业和考试中的连线题，区分整卷预览和逐题页面。逐题模式要求允许回看，不支持单题或分组限时。独立作业和考试均由用户检查后手动提交。[支持边界](https://github.com/unraous/uxuescript/blob/v2.6.1/README.md#L48-L79) · [CI](https://github.com/unraous/uxuescript/actions/runs/51263568190)
- **Samueli924/chaoxing** 适合对照已关闭任务点的处理。用户可以配置重试前置任务、询问后跳过或直接跳过，适合区分前置任务尚未完成和当前课程暂时关闭的场景。Studia 原接入调查也已参考这个项目。[配置说明](https://github.com/Samueli924/chaoxing/blob/f4c9b3979b/README.md#L118-L124) · [Studia 接入调查](https://github.com/yijunjie07/studia/blob/8461391/docs/CHAOXING.md#L13-L23)

## 智慧树

**fuckZHS 对应智慧树（知到）。** Studia 的课表当前读取共享课、AI 智慧课程和 Hike 校内翻转课。共享课和 AI 智慧课程都有作业和考试支持，Hike 课目前展示只读目录。共享课还按考核占比决定是否显示每日复习和互动问答。

两个参考项目对翻转课空子列表的处理有差异。Studia 遇到 `childList=[]` 时，只展示有明确视频类型或文件信息的资源，过滤空章节。此分支已通过离线测试，实际课程中的出现频率待核对。[fuckZHS 目录判断](https://github.com/VermiIIi0n/fuckZHS/blob/04cbbb8bebcf80f13e7589286bb95be2b6ed3a9d/fucker.py#L958-L968) · [zhs 目录判断](https://github.com/pjm314159/zhs/blob/v0.2.1/src/zhs/hike/video.py#L62-L81) · [Studia 测试](../../tests/test_zhs_hike.py)

- **VermiIIi0n/fuckZHS** 的主分支覆盖共享课、Hike 和 AI 智慧课程。最近正式版 v2.6.1 发布于 2023-10-27，主分支已有后续功能，核心文件 `fucker.py` 最近一次修改为 2024-12-27。2026 年仍有智慧课程识别失败和任务中断的开放反馈，具体影响范围未知。它在课型覆盖上领先，当前稳定性无法仅凭项目历史判断。[项目](https://github.com/VermiIIi0n/fuckZHS) · [Hike](https://github.com/VermiIIi0n/fuckZHS/blob/04cbbb8bebcf80f13e7589286bb95be2b6ed3a9d/fucker.py#L855-L948) · [AI 课程入口](https://github.com/VermiIIi0n/fuckZHS/blob/04cbbb8bebcf80f13e7589286bb95be2b6ed3a9d/main.py#L227-L275) · [发行版](https://github.com/VermiIIi0n/fuckZHS/releases/tag/v2.6.1) · [核心文件历史](https://github.com/VermiIIi0n/fuckZHS/commits/master/fucker.py) · [反馈 #155](https://github.com/VermiIIi0n/fuckZHS/issues/155) · [反馈 #173](https://github.com/VermiIIi0n/fuckZHS/issues/173)
- **pjm314159/zhs** 更适合作为近期维护的 Python 参考。2026-12-21 发布的 v0.2.1 覆盖上述三类课程，文档单独列出共享课与 AI 课程的作业、AI 课程考试。CI 检查代码格式和类型，并在 Python 3.13、3.15 运行测试和统计覆盖率。[功能表](https://github.com/pjm314159/zhs/blob/v0.2.1/README.md#L13-L25) · [Hike 模块](https://github.com/pjm314159/zhs/tree/v0.2.1/src/zhs/hike) · [发布记录](https://github.com/pjm314159/zhs/releases/tag/v0.2.1) · [测试配置](https://github.com/pjm314159/zhs/blob/v0.2.1/.github/workflows/ci.yml#L13-L58) · [CI](https://github.com/pjm314159/zhs/actions/runs/50771911611)
- **CXRunfree/Autovisor** 的 3.18.4 支持共享课、翻转课和融合共享课。融合共享课的目录展开和进度回读适合用来核对这一课型的展示差异。[发行版](https://github.com/CXRunfree/Autovisor/releases/tag/3.18.4) · [课型说明](https://github.com/CXRunfree/Autovisor/blob/3.18.4/README.md#L10-L43) · [融合课改动](https://github.com/CXRunfree/Autovisor/pull/158)

## 智慧职教

对照 MOOC / AI 优课、资源库、职教云校内课三站和多人托管能力，所查项目中尚未找到整体领先的同类工具。Studia 将三站合并到同一登录和课表，校内课题库考试的实测覆盖仍有限。

- **Ne0x-ai/icve-toolkit-android** 的客户端覆盖三个站点。2026-12-25 发布的 v2.15.2 既预先过滤已知的不可学习资源，也能在运行中识别平台明确返回的“资源类型无法学习”，继续处理后续课件。它还解析服务端要求的等待时间，遇到限流会减小并发量，并有跨课程限流和不可学习资源的回归测试。[站点](https://github.com/Ne0x-ai/icve-toolkit-android/blob/v2.15.2/app/src/main/python/zjy_client.py#L65-L67) · [发布记录](https://github.com/Ne0x-ai/icve-toolkit-android/releases/tag/v2.15.2) · [资源判定与限流处理](https://github.com/Ne0x-ai/icve-toolkit-android/blob/v2.15.2/app/src/main/python/speed_course.py#L73-L160) · [目录过滤](https://github.com/Ne0x-ai/icve-toolkit-android/blob/v2.15.2/app/src/main/python/speed_course.py#L266-L280) · [跳过课件](https://github.com/Ne0x-ai/icve-toolkit-android/blob/v2.15.2/app/src/main/python/speed_course.py#L465-L475) · [测试](https://github.com/Ne0x-ai/icve-toolkit-android/blob/v2.15.2/tests/test_backend_bugs.py#L802-L965)
  - Studia 参考了上述目录过滤、课件拒绝判定与限流恢复逻辑。目录和详情中明确标为 `other`、`其他`、`其它` 的课件会跳过。对业务码 500，只有资源类型拒绝的完整提示才触发跳过，避免把临时故障或权限问题当成正常结果。同一登录下各课程共用写入间隔，限流后立即延长，连续 5 次成功后逐步恢复。这些场景已用模拟响应验证。[支持说明](../ZJY.md) · [课件规则](../../zjy/rules.py) · [限流逻辑](../../zjy/api.py) · [回归测试](../../tests/test_zjy.py)
- **11273/mooc-work-answer** 是 Studia 的早期上游。v3.3.4 提供 Windows、macOS 和 Linux 成品及校验文件，支持 Markdown、Word 题目导出。其新版菜单尚未接入旧版 AI 答题流程，职教云另有独立项目。[来源](https://github.com/yijunjie07/studia/blob/8461391/README.md#L110) · [发行包](https://github.com/11273/mooc-work-answer/releases/tag/v3.3.4) · [功能表](https://github.com/11273/mooc-work-answer/blob/v3.3.4/README.md#L14-L37) · [导出选项](https://github.com/11273/mooc-work-answer/blob/v3.3.4/StartWork.py#L75-L96)
- **OCS 5.11.2** 有 AI 优课和资源库适配，但检测到新版职教云学习页后会切回旧版。评估新版校内课兼容性时要单独看这个限制。[AI 优课](https://github.com/ocsjs/ocsjs/blob/5.11.2/packages/scripts/src/projects/icve.ts#L443-L450) · [职教云与资源库](https://github.com/ocsjs/ocsjs/blob/5.11.2/packages/scripts/src/projects/zjy.ts#L67-L109)

## 跨平台产品

- **OCS** 适合对照浏览器里的页面覆盖。2026-12-28 发布的 5.11.2 包含学习通独立作业、考试整卷预览，以及智慧树校内翻转课、新智慧学习和 AI 课程页面。结合上面的职教云限制，评估兼容性需要细化到具体站点和页面版本。[发行版](https://github.com/ocsjs/ocsjs/releases/tag/5.11.2) · [学习通](https://github.com/ocsjs/ocsjs/blob/5.11.2/packages/scripts/src/projects/cx.ts#L486-L501) · [智慧树校内课与新智慧学习](https://github.com/ocsjs/ocsjs/blob/5.11.2/packages/scripts/src/projects/zhs.ts#L1607-L1724) · [AI 课程](https://github.com/ocsjs/ocsjs/blob/5.11.2/packages/scripts/src/projects/zhs.ts#L2012-L2019)
- **Online Course Assistant** 的 Windows 版覆盖三个平台，允许按课程地址绑定不同账号，安排智慧树每日计划，也能对低置信度的 AI 答案再次复核。需要逐门提供课程地址，职教云 `study/v2` 等页面需要用户手动处理。[桌面功能](https://github.com/LLL-svg-jpg/Online-Course-Assistant/blob/v1.1.7/README.md#L17-L34) · [适用范围](https://github.com/LLL-svg-jpg/Online-Course-Assistant/blob/v1.1.7/README.md#L40-L54)
- **University Helper** 的服务端与 Studia 的多人托管模式接近，支持学习通和智慧树。它为每个用户建立独立的 PostgreSQL 数据库，并提供单用户 Windows、macOS 和 Linux 桌面版。对照这类产品时，用户数据隔离和部署体验比单个课程功能更能反映差别。[托管与隔离](https://github.com/sweetcornna/university-helper/blob/v1.7.0/README.zh-CN.md#L193-L201) · [桌面与服务端部署](https://github.com/sweetcornna/university-helper/blob/v1.7.0/README.zh-CN.md#L18-L46)
