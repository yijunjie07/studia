<h1 align="center">Studia</h1>

<p align="center"><strong>智慧职教、智慧树与学习通的课程自动化与 AI 答题工具</strong></p>
<p align="center">Course automation and AI assistance for ICVE, Zhihuishu and Chaoxing</p>

<p align="center">
  <a href="#部署"><img src="https://img.shields.io/static/v1?label=Python&amp;message=3.12&amp;color=3776AB&amp;style=for-the-badge&amp;logo=python&amp;logoColor=white" alt="Python: 3.12"></a>
  <a href="#能做什么"><img src="https://img.shields.io/static/v1?label=JavaScript&amp;message=Web%20UI&amp;color=F7DF1E&amp;style=for-the-badge&amp;logo=javascript&amp;logoColor=white" alt="JavaScript: Web UI"></a>
  <a href="#docker推荐"><img src="https://img.shields.io/static/v1?label=Docker&amp;message=AMD64%20/%20ARM64&amp;color=2496ED&amp;style=for-the-badge&amp;logo=docker&amp;logoColor=white" alt="Docker: AMD64 / ARM64"></a>
</p>

<p align="center">
  <a href="docs/DEVELOPMENT.md">开发说明</a> · <a href="docs/EXAM_PROTOCOL.md">接口说明</a> · <a href="https://github.com/yijunjie07/studia/issues">问题反馈</a>
</p>

<p align="center">
  <strong><a href="#能做什么">功能介绍</a> · <a href="#部署">部署安装</a> · <a href="#ai-模型">AI 模型</a> · <a href="#注意">使用须知</a></strong>
</p>

---

本机打开网页使用，也可部署成多人服务，各账号的数据分别保存。

## 能做什么

| 平台 | 自动学习 | AI 答题 | 其他 |
| --- | --- | --- | --- |
| 智慧职教 · MOOC / AI 优课（`ai.icve.com.cn`） | 学完全部资源，参与主题讨论、提交课程评价 | 作业、考试、测验 | 一次登录，三站的课程在同一个列表里 |
| 智慧职教 · 资源库（`zyk.icve.com.cn`） | 文档、课件、音频和视频 | 作业、考试、测验 | 同上 |
| 智慧职教 · 职教云校内课（`zjy2.icve.com.cn`） | 文档、课件、音频和视频 | 题库组卷的作业、测验；考试只列出 | 同上 |
| 智慧树（`zhihuishu.com`） | 共享课播视频（弹题自动答）、智慧课程完成知识点资源 | 共享课作业和考试、智慧课程作业和考试 | 每日复习、问答区自动回答和提问。校内翻转课在智慧树播放，Studia 可同步视频进度 |
| 学习通（`chaoxing.com`） | 视频/音频、文档、阅读、图书任务点 | 章节测验 | 随堂测验可查看状态和时间。独立作业可查看列表和已有草稿。整份可识别的纯文字选择、判断题草稿支持手动修改、暂存和确认交卷（实验性） |

- 学习任务显示「部分完成」时，摘要会列出待人工处理的数量和首项名称。
- 学习通独立作业的已有草稿可预览阅读材料、子题、共用选项和连线题分组。阅读子题能匹配到本人的暂存答案时，会显示选项字母或「对」「错」。内嵌公式以 LaTeX 文本显示。含复杂题或公式图片的草稿整份只读，作答和交卷请回学习通。首次作答、考试和互动任务也在学习通处理。草稿功能已通过离线样本测试，实课待验证。
- AI 答不出、题型不支持时，整份卷子不交，记下是哪题、什么原因。
- 平台公布过的标准答案会记下来，同一门课的其他卷子、其他人再遇到直接用。不同课程之间不共享。
- 服务器模式有账号、邀请码和管理后台，可以给任务排队、调顺序、导出日志。平台登录和 API Key 加密存放。

## 部署

### Docker（推荐）

```bash
mkdir studia && cd studia
curl -fsSLO https://raw.githubusercontent.com/yijunjie07/studia/main/docker-compose.yml
STUDIA_PUBLIC_URL=http://服务器IP:8080 docker compose up -d
docker compose logs studia   # 找到「设置码」
```

1. 浏览器打开 `STUDIA_PUBLIC_URL`，第一次进入要创建管理员：填日志里的设置码、用户名和密码。设置码每次启动都会换，管理员建好后作废。
2. 用管理员登录后，从左下角头像进「管理后台 → 邀请码」，生成邀请码发给别人注册。注册方式在「站点 → 注册」里改：可以关闭注册，或改成不要邀请码、要验证邮箱。
3. 在「管理后台 → 站点 → 邮件服务」填 SMTP，保存前会先登录测试。以 QQ 邮箱为例：服务器 `smtp.qq.com`、SSL、端口 465，账号填邮箱地址，密码填邮箱设置里生成的 SMTP 授权码。配好后用户打开网页会被提示绑定邮箱，修改密码和忘记密码都通过发到邮箱的链接完成，链接地址用的是 `STUDIA_PUBLIC_URL`。

`STUDIA_PUBLIC_URL` 必须和浏览器地址栏完全一致，包括协议、域名或 IP、端口，否则网页会拒绝访问，MOOC 登录也跳不回来。这些变量可以写在同目录的 `.env` 里：

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `STUDIA_PUBLIC_URL` | `http://localhost:8080` | 浏览器访问的地址 |
| `STUDIA_TRUST_PROXY` | `0` | 放在 Nginx、Caddy 等反向代理后面时设为 `1` |
| `STUDIA_SECRET_KEY` | 空 | 主密钥，不填就在数据卷里生成 `secret.key` |
| `TZ` | `Asia/Shanghai` | 日志时区 |

**更新**：`docker compose pull && docker compose up -d`。数据和登录都会保留；正在跑的学习任务重启后会接着学，AI 答题不会自动重跑。镜像跟着 main 自动构建（`ghcr.io/yijunjie07/studia`，支持 amd64 和 arm64），想固定版本就把 `latest` 换成提交的 SHA。

**数据**：都在 Docker 卷 `studia-data` 里。`studia.db` 存账号和共享的答案记忆，`users/` 下是每个人的登录、模型和答题报告，`secret.key` 是主密钥。备份时先 `docker compose stop`，再备份这个卷。

- **主密钥丢了，加密的数据就解不开**，所有人都要重新登录平台、重填 API Key。把 `secret.key` 另外存一份，或者用 `python StartWork.py --serve --gen-key` 生成一个写进 `.env`。
- 智慧树不接受境外网络访问，服务器要放在国内，或者让 `zhihuishu.com` 走国内线路。
- 国内拉 `ghcr.io` 可能很慢，可以给 Docker 配镜像加速。
- 开放到公网时，前面加一层 HTTPS 反向代理，`STUDIA_PUBLIC_URL` 改成 `https://你的域名`，再设 `STUDIA_TRUST_PROXY=1`，并把 compose 里的端口改成 `"127.0.0.1:8080:8080"`，只让反向代理连进来（否则有人可以绕过代理直连，伪造来源 IP 躲开登录限流）。

### 不用 Docker

```bash
python StartWork.py --serve --data ~/.studia-hosted --port 8080 --public-url http://127.0.0.1:8080
```

设置码会打印在命令行输出里。全部选项见 `python StartWork.py --serve --help`。

### 只在自己电脑上用

装好 [Git](https://git-scm.com/downloads) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)，然后：

```bash
git clone https://github.com/yijunjie07/studia.git
cd studia
uv sync --locked --python 3.12
uv run playwright install --only-shell chromium   # 智慧树验证码和问答区要用
uv run StartWork.py
```

浏览器会自动打开网页，只有本机能访问。更新：`git pull --ff-only && uv sync --locked`。

本机模式的配置在 `~/.config/studia/settings.json`（Windows 在 `%LOCALAPPDATA%\studia\`），里面的登录令牌和 Key **没有加密**，不要分享。

## AI 模型

代码里不再附带共享 API Key。设置环境变量 `STUDIA_DEFAULT_API_KEY` 后会出现一个内置的默认供应商；服务器模式下管理员也可以在后台配置全站默认模型。想用自己的服务，在设置里添加模型，填接口地址（如 `https://服务商地址/v1`）、模型名和 API Key。支持 OpenAI 兼容的 Chat Completions 和 Responses 接口，会自动识别。

智慧树智慧课程的作业图片题和章节测试公式图片题需要能看图的模型。章节测试只读取智慧树题库的公式 PNG，图片缺失或模型无法作答时会提示人工处理。发给 AI 的是题目、选项和对应图片（智慧树验证码会发截图），不带平台登录信息。

## 注意

- 不保证答案正确，也不保证满足课程的全部要求。
- 打开试卷可能会在平台上开始计时。
- 交卷结果不确定时不会自动重交，请到平台核对。

## 许可与来源

本项目未附带开源许可证，保留所有权利。代码仅供个人学习、自用与技术研究参考，按现状提供，不提供任何明示或暗示的担保；不授权用于商业用途或未经许可的二次分发。

部分早期代码源自 [11273/mooc-work-answer](https://github.com/11273/mooc-work-answer)（含 tooplick 的题目导出贡献），上游未声明许可证，这也是本项目不对整仓授予开源许可的原因之一；涉及再分发前请确认相关授权。

测试样本 `tests/fixtures/cx-secret-font.ttf` 由 Adobe 思源黑体 CN Normal 1.004 提取字形生成，遵循 [SIL Open Font License 1.1](https://openfontlicense.org)。

## 友情链接

- [LINUX DO](https://linux.do) - 真诚、友善、团结、专业，共建你我引以为荣之社区
