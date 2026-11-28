# HR 内测部署

API、简历解析 Worker、简历 Outbox Worker 和邮件处理器是独立进程。它们共用业务数据库、Redis 和投递会话数据库。API 可运行多个实例，同一邮箱只需运行一个邮件处理器。

## 配置

使用 Python 3.13，在后端目录执行 `uv sync --locked`。首次部署且没有 `.env` 时，执行 `Copy-Item .env.example .env`（PowerShell）并填写实际值。已有 `.env` 时直接编辑该文件。API、邮件进程、Alembic 和账户初始化都会按代码位置读取后端根目录的 `.env`；系统环境变量不会覆盖或补充应用参数。修改后重启相应进程即可。

配置字段按模块放在 `settings/`：`common/` 管理应用地址、数据库、缓存、存储和共享模型连接，`user/` 管理登录认证与初始账号；`email/`、`dingtalk/`、`resume/`、`candidate/`、`assistant/` 分别管理对应业务配置。各模块只定义配置类，根目录 `config.py` 统一聚合并加载一次 `.env`；业务代码通过 `from settings import settings` 使用配置。`.env` 与 `.env.example` 按用途分组，注释只说明单位、边界及必要配置条件。

| 用途 | 后端 .env 参数 |
| --- | --- |
| PostgreSQL | `DB_HOST`、`DB_PORT`、`DB_USERNAME`、`DB_PASSWORD`。预先创建 `DB_NAME`（默认 `hr_system`）和 `DB_AGENT_NAME`（默认 `hr_system_agent`），授予应用相应的建表权限。 |
| Redis 及登录 | 本地使用 Docker 容器 `redis-local`，默认从宿主机连接 `127.0.0.1:6379`、数据库 `0`。通过 `REDIS_PASSWORD` 提供容器密码，使用 ACL 命名用户时同时设置 `REDIS_USERNAME`。两个进程共用 `JWT_SECRET_KEY`。 |
| 邮件 | 注册邀请填写 `MAIL_USERNAME`、`MAIL_PASSWORD`、`MAIL_FROM`；面试邮箱填写 `EMAIL_BOT_EMAIL`、`EMAIL_BOT_PASSWORD`。按邮箱服务配置 `MAIL_SERVER`、`EMAIL_BOT_IMAP_HOST`、`EMAIL_BOT_SMTP_HOST`，并启用 IMAP 和 SMTP。 |
| 简历识别 | 配置百炼的 `DASHSCOPE_API_KEY`、`RESUME_OCR_MODEL` 和 `RESUME_FIELD_MODEL`；OCR 先提取文字，再由结构化模型提取字段。 |
| Kafka 简历解析 | 使用 `SASL_PLAINTEXT` 与 `SCRAM-SHA-256`，配置 `KAFKA_BOOTSTRAP_SERVERS`、用户名密码、解析 Topic 和 Consumer Group。 |
| AI 评分建议与邮件协商 | `CANDIDATE_MODEL` 用于邮件协商，`CANDIDATE_SCORE_MODEL` 用于评分，两者互为备用；`CANDIDATE_SCORE_THRESHOLD` 默认 `5`，总分严格大于阈值时建议通过，最终初筛由 HR 确认。评分任务借用应用 HTTP 池，不创建邮件工作流或检查点池。单次请求超时使用 `CANDIDATE_MODEL_TIMEOUT`。 |
| 钉钉 | `DINGTALK_APP_KEY`、`DINGTALK_APP_SECRET`。`BACKEND_BASE_URL` 设为浏览器实际访问的 API 基址（含反代前缀），`FRONTEND_BASE_URL` 设为前端站点。钉钉回调为 API 基址下的 `/user/dingtalk/callback`。 |

前端只读取前端项目的 `.env`。默认 `VITE_API_BASE_URL=/api`，开发代理使用 `API_PROXY_TARGET=http://127.0.0.1:8000`。部署时让反向代理去掉 `/api` 前缀，例如将 `/api/media/...` 转发到后端 `/media/...`。简历通过此接口校验权限，原件保存到私有 OSS Bucket；多个 Web 实例共用相同 Bucket 和对象前缀。如果前端直接跨源访问，按 JSON 数组设置 `CORS_ORIGINS`。

钉钉绑定完成后，浏览器会直接返回前端个人设置页。同源根路径部署可将 `FRONTEND_BASE_URL` 留空；前后端分域或前端部署在子路径时，填写浏览器访问前端的完整基址并包含子路径。静态服务器须将前端基址下的 `/settings` 回退到 Vue 的 `index.html`，同时将 API 请求继续转发到后端。

## 本地 Redis

在宿主机执行 `docker start redis-local` 可启动已有容器，执行 `docker port redis-local 6379/tcp` 可核对端口映射。API 和邮件进程在启动时分别验证连接，各自复用一个连接池。当前容器使用 Redis 7.4，钉钉授权回调通过 `GETDEL` 一次性消费凭据。

在后端 `.env` 中填写 `REDIS_PASSWORD`。部署地址、端口和逻辑库由同一文件的 `REDIS_HOST`、`REDIS_PORT`、`REDIS_DB` 设置。后端也在 Docker 中运行时，应使用共享 Docker 网络上的容器名和内部端口。

邀请码、授权凭据和解析任务按业务有效期缓存；邮件游标由独立邮件进程按当前邮箱管理。

## 迁移与启动

1. 在后端目录执行 `uv run alembic upgrade head`。
2. 新库先设置 `HR_SEED_ADMIN_EMAIL` 和 `HR_SEED_ADMIN_PASSWORD`，再执行 `uv run python -m scripts.bootstrap.init_data`。口令至少 12 位。需要初始 HR 时同时设置 `HR_SEED_HR_EMAIL`、`HR_SEED_HR_PASSWORD`。管理员登录后可分配 HR 管辖部门。
3. 需要重置已有初始账户口令时，修改配置后执行 `uv run python -m scripts.bootstrap.init_data --rotate-existing`。重置前会校验邮箱和账户角色。
4. 在 Windows 启动 API 使用 `uv run uvicorn main:app --loop asyncio:SelectorEventLoop --port 8000`；Linux 使用 `uv run uvicorn main:app --port 8000`。另开终端分别运行 `uv run python -m workers.resume.publisher_worker`、`uv run python -m workers.resume.parser_worker`、`uv run python -m workers.candidate.publisher_worker`、`uv run python -m workers.candidate.scorer_worker` 和 `uv run python -m workers.interview.reply_worker`，并由服务管理器在异常退出时重启这些进程。
5. 在前端目录执行 `npm ci` 后，开发环境运行 `npm run dev`，部署构建运行 `npm run build`。

## 基础资料与账号管理

- 个人设置通过 `GET/PATCH /user/me` 查询和更新用户名、姓名、手机号。邮箱仍作为登录标识，资料接口不接受角色或邮箱变更。
- `POST /user/me/password` 校验当前密码后修改密码；新密码为 8–64 个字符。JWT 绑定当前密码版本，修改或重置密码后旧访问令牌与刷新令牌都会失效。
- JWT 的 `iss` 保存签发系统标识（`JWT_ISSUER`，默认 `hr-system`），`sub` 保存用户 ID，`token_type` 区分 `access` 和 `refresh`。签发和校验均检查签发者及用途。旧格式令牌在本次更新后失效，需要重新登录，无需数据库迁移；多实例部署应统一更新并保持 `JWT_ISSUER` 一致，之后修改该配置也会使旧令牌失效。
- 超级管理员可以编辑员工资料、调整所属部门、禁用或标记离职。仅无业务关联的普通账号可删除；本人、管理员和 HR 账号保留。
- 部门管理提供分页、新增、编辑和删除；有关联员工、职位或 HR 管辖记录时拒绝删除。
- 在职普通员工也可登录招聘系统。超级管理员在员工管理创建账号时设置密码，旧版仅有档案的员工可在该行开通账号。员工登录后在「个人设置 → 安全」绑定钉钉，完成绑定才可被指派为本部门岗位的面试官。
- 超级管理员可在「负责人管理」直接新建负责人账号、修改登录邮箱或重置密码。员工名册支持按姓名、用户名、邮箱、手机号及部门查询，按超级管理员、负责人、HR、普通员工分页展示。
- 有系统登录权限的人事部成员可查看员工、部门和 HR 名单，维护普通员工的用户名、姓名、手机号和所属部门。人事部负责人和超级管理员可在员工编辑页任免部门负责人，也可从「部门管理 → 管理负责人」进入对应部门。现任负责人跨部门调动同样需要任免权限。部门增删改、HR 授权和账号状态管理仍由超级管理员负责。
- 人事部通过部门记录上的 `is_personnel` 标识识别。升级时标记现有「人事部」，之后部门更名不影响授权。招聘 HR 角色及其管辖部门与人事部成员身份分别判断。
- 岗位记录创建人、默认面试官及首次发布人。所属部门当前在职的负责人可编辑本部门未发布需求并安排后续默认面试官，调岗或撤销角色后按新的部门授权生效；HR 维护管辖部门招聘信息和开放状态，已有面试的实际分配不随默认面试官调整。
- AI 评分只保存建议，不改变正式招聘状态。HR 确认初筛通过时选择邀请建议时间，系统提交确认人及时间后发送协商邀请；HR 也可明确标记初筛未通过。模型清单须由 HR 点击确认，聊天中的同意不会执行。
- 面试结果和评价只允许本次实际面试官填写，管理员可处理例外；HR 负责筛选、协调面试及跟进录用。招聘阶段采用明确流转，不允许从已投递直接跳到录用或面试结果。
- 候选人基础资料仅由授权 HR 或管理员更正；邮箱、职位与简历归属保持不变，避免破坏已发送面试邮件的回信关联。

迁移 `a4c12e7d9051` 新增职责及人工初筛确认字段，保留已有岗位、评分和实际面试记录。升级前停止 API 和邮件消费者，执行 `uv run alembic upgrade head` 后再重启。旧待执行清单会失效，原执行中清单标记为需核对。升级至最新版本后，仅需为历史岗位补齐默认面试官；旧自动初筛结果的确认人保持为空，须由 HR 明确复核后才能继续自动预约，不能从历史发布人或分数推断授权。

## 面试回信与故障核对

邮件进程使用 PostgreSQL 保证同一邮箱只有一个消费者。升级前先停止旧版邮件进程，在后端目录执行 `uv run alembic upgrade head`，再启动 `uv run python -m workers.interview.reply_worker`。在后端 `.env` 中设置 `EMAIL_REPLY_CONCURRENCY=4`，支持 1–32，重启邮件进程后生效。

IMAP 连接顺序读信，每批最多登记 20 封，提交到 `mail_replies` 后才推进现有 Redis 扫描游标。每份投递只有最早的未结案回信可以执行，不同投递共享配置的并发名额。空闲时每 15 秒检查一次，收到新信或有任务完成时唤醒调度。完成或跳过后清除收件记录中的正文，保留身份与状态用于去重。邮箱重建后，对具有相同 Message-ID、归属和内容的原信也会去重；没有 Message-ID 的邮件只能按邮箱 UID 有效期及 UID 识别。

进程重启后，尚未开始写操作的回信重新排队。发信、建日程或改变投递状态前会先标记 `acting`。此阶段中断的回信进入 `review`，避免重复发信；仅阻塞同一投递的后续回信。只读处理失败会间隔 15 秒重试，累计三次后也进入 `review`。

运维可先按记录编号查询需要核对的投递：

```sql
SELECT id, mailbox, validity, uid, application_id, attempts, error
FROM mail_replies WHERE status = 'review' ORDER BY id LIMIT 100;
```

用原始邮件、对应投递的邀约记录、发件箱和面试官日历核实结果。确认此前没有执行写操作且仍需处理时，将下面的 `:id` 绑定为该记录编号，执行第一条。确认已处理或已人工接手完成时执行第二条。只执行与核对结果相符的一条；无法确认时保留 `review`。

```sql
UPDATE mail_replies SET status = 'pending', attempts = 0, retry_at = NULL, error = NULL
WHERE id = :id AND status = 'review';

UPDATE mail_replies SET status = 'done', payload = NULL, error = NULL
WHERE id = :id AND status = 'review';
```

邮件进程报告 `AUTHENTICATIONFAILED` 时会退出（状态码 78）。先确认邮箱已开启 IMAP，核对后端 `.env` 中显式填写的 `EMAIL_BOT_EMAIL` 和 `EMAIL_BOT_PASSWORD`。QQ 邮箱使用第三方客户端授权码。更新后执行 `uv run python -m workers.interview.reply_worker`，日志出现“IMAP 收件箱已就绪”表示登录和选箱成功。部署时将退出码 78 排除在自动重启策略之外。

每份投递使用独立会话。系统保存邀请的面试官、时段、版本和 Message-ID。候选人保留主题直接回复“同意”时，系统从关联的已发邀请取得具体时间。候选人提出新时间时，先发送新版本再确认。无法关联到当前邀请的旧邮件由 HR 重新协商。处理器同时核对投递编号、发件邮箱和人工初筛确认记录。

如果日程服务或邮箱在提交后超时，按日志中的投递编号核对面试官日历、发件箱及 `interviews.automation_state`。人工处理前先暂停该投递的自动处理并确认没有在途请求。

面试安排处理状态由 `models/interview/model.py` 的 `InterviewSchedulingStatusEnum` 定义，ORM 字段为 `scheduling_status`，每个值均标注处理含义。为兼容已有数据、权限触发器及前端，数据库列和接口字段仍使用 `automation_state`；数据库列继续使用 `VARCHAR(32)` 并保存原有小写值，现有数据无需转换。助手清单的整体状态和单项执行状态分别由 `models/assistant/model.py` 的 `AssistantPlanStatus`、`AssistantActionStatus` 定义。ORM 写入会校验可选值，接口和 JSON 中仍返回字符串。

| 状态 | 核对方式 |
| --- | --- |
| `creating_calendar` | 核对相同面试官、时间和候选人的日程。确认没有创建时可将该记录标为 `calendar_failed` 再排期；已创建时保留原日程，在同一事务内将投递置为“待面试”、记录置为 `notify_pending`。 |
| `notify_pending` | 管辖 HR 或管理员在候选人详情点击「重发确认通知」，沿用已经创建的日程。 |
| `notify_uncertain`、超时的 `notifying` | 核对发件箱或联系候选人，在详情登记已送达或未送达。未送达的通知可重发。在途发送受 `INTERVIEW_NOTIFICATION_TIMEOUT` 和收尾时间保护。 |
| `cancel_pending`、`cancelling` | 拒面已登记，系统按原日历和事件编号取消预约。取消失败或进程中断后可在候选人详情重试，在途请求须等待收尾。 |
| `cancel_manual` | 旧预约缺少事件编号或面试官改绑了钉钉账号。HR 在原面试官日历取消或核实该场预约后，在详情登记结果。 |

Web 进程的简历上传、解析等请求任务使用 `RECRUITING_JOB_LIMIT` 限流，默认 4；名额用完时这些接口返回 503 和 `Retry-After`。内部候选人创建只校验权限并保存资料，不占用请求任务名额，也不会因评分繁忙而拒绝录入。公开投递仍受上传容量、文件大小及提交频率限制。

新投递、简历解析任务和评分任务在同一事务保存，接口提交成功即返回，不直接调用模型。候选人评分由独立 Kafka Worker 消费，评分只读取当前候选人资料和简历解析结果，不重复执行 OCR。评分 Worker 使用独立 HTTP 客户端和数据库会话，不占用 Web 进程生命周期资源。

评分消息由 PostgreSQL Outbox Worker 发布到 `candidate.score.requested.v1`，评分失败按 `KAFKA_CANDIDATE_SCORE_MAX_RETRIES` 重试，超限进入评分 DLQ。简历解析尚未完成时，评分任务延迟重试；候选人已离开待初筛阶段时标记为跳过。评分任务和当前评分结果均支持重复消息幂等处理。

本次调整复用现有评分字段和索引；简历解析新增任务与 Outbox 数据库迁移。部署前停止旧进程，执行 `uv run alembic upgrade head`，再启动 API、两个简历 Worker 和邮件进程。历史投递没有保存的最高学历继续留空。

简历只接收 Word（`.doc`、`.docx`）和 PDF。上传时在系统临时目录校验，Word 同步转换为 PDF，OSS 和数据库只保存 PDF 对象。解析任务写入 PostgreSQL Outbox，由独立 Worker 发布到 Kafka；解析 Worker 按页使用 PyMuPDF 提取文本层，仅对扫描页调用百炼 OCR，随后由 `RESUME_FIELD_MODEL` 结构化提取字段。Word 转换需安装 Microsoft Word 和 pywin32，或 LibreOffice；转换时限由 `DOCX_CONVERSION_TIMEOUT` 控制。

扫描页 OCR 使用 `RESUME_OCR_MODEL`，结构化字段使用 `RESUME_FIELD_MODEL`；两者分别受各自超时配置控制。解析失败会按 `KAFKA_RESUME_PARSE_MAX_RETRIES` 重试，超过次数发送到 DLQ。解析结果只保存当前版本，不自动回写候选人表。

后端离线回归使用 `uv run python -m unittest discover -s tests -t . -v`。

## 招聘助手（第一版）

安装依赖 `uv sync --locked` 后执行 `uv run alembic upgrade head`，再重启 API 和前端。迁移 `90d04f1b3c20` 仅新增 `assistant_conversations`、`assistant_action_plans` 两张表。HR 和管理员可从左侧「招聘助手」进入，创建对话后查询候选人、比较岗位匹配度、拟定面试安排。

助手由一个主 Agent 和候选人检索、匹配评估、面试协商三个专业 Agent 组成。专业 Agent 复用本进程模型与 HTTP 池，单轮使用独立上下文；模型名称、超时、并发数、工具预算、批量人数和确认单有效期均通过 `.env` 中的 `ASSISTANT_*` 配置。默认文本模型为 `qwen3.6-plus`，必须有工具调用权限及可用额度；简历识别仍由 `RESUME_OCR_MODEL` 控制。

三个子 Agent 分别放在独立目录，每个 `agent.py` 集中放提示词、工具绑定和 `run()` 入口，直接阅读一个文件即可了解该 Agent 的行为：

```text
agents/
├── assistant/
│   ├── agent.py              # 招聘主 Agent：调度三个专家
│   ├── runtime.py            # 当前对话的权限入口、预算和并发限制
│   └── memory.py             # 无工具的增量摘要与完整近期消息
├── interview_reply/
│   ├── agent.py              # 独立 Worker 的邮件协商 Agent
│   ├── runtime.py            # 每封回信重新注入的可信执行上下文
│   └── tools.py              # 仅邮件入口可用的本地执行工具
├── sub_agents/
│   ├── candidate_search/agent.py
│   ├── evaluation/agent.py
│   └── interview/agent.py
├── chat_models.py            # 共用 HTTP 池工厂与模型构造函数
├── observability.py          # 共用调用日志，不记录邮件或简历正文
└── mcp/
    ├── server.py             # 注册招聘对话的业务工具
    ├── client.py             # 会话管理与工具调用
    └── tools.py              # 从 MCP 定义生成 LangChain 工具
```

邮件与招聘对话属于同一 Agent 体系，但保留两个独立入口。`workers.interview.reply_worker` 直接调用 `workers/interview/agents/reply_agent.py` 的 `InterviewReplyAgent`，不经过招聘主 Agent。面试回信的收件、队列、Agent、工具、邮箱适配和排期服务均位于 `workers/interview/`，与招聘主流程保持独立。

HTTP 客户端由 API、邮件 Worker 各自创建和关闭，在所属事件循环内复用；共用 `create_agent_http_client` 和 `create_chat_model`，不跨进程共享实例。模型单次请求不重试，邮件主模型失败可尝试备用模型；只读任务失败由持久化队列最多尝试三次，已经开始写操作的异常转人工核对。运行日志记录 Agent 名、会话或投递 ID、耗时及异常类型，调用结束不等于业务成功。

邮件配置集中在 `.env` 的 `EMAIL_REPLY_*`：并发默认 4、HTTP 连接默认 8、检查点连接默认 4、每封回信整体超时默认 180 秒、图步数默认 16。摘要在 50,000 tokens 触发，保留最近 10,000 tokens，可分别通过 `EMAIL_REPLY_SUMMARY_TRIGGER_TOKENS` 和 `EMAIL_REPLY_SUMMARY_KEEP_TOKENS` 调整。容量按进程计算；启动方式保持 `uv run python -m workers.interview.reply_worker`。

邮件工具只使用收件入口重新验证后注入的投递、面试官和邀约，检查点只保存会话消息。模型参数不能指定执行对象；每次写操作仍检查队列令牌，并由面试服务复核业务状态。招聘对话只开放查询和准备清单，邮件执行工具不注册到 MCP，HR 在聊天中说“同意”或粘贴邮件不能授权自动预约。

候选人列表/详情接口和助手的 `get_candidates` 都返回相同的 `interview_progress`：正式投递状态、最近一次邀约尝试、预约与通知阶段、最新回信状态及待处理/处理中/待核对数量。查询先校验候选人范围，再按最多 100 笔投递批量读取既有表，不暴露邮件正文、令牌或内部错误。回信 `done` 只代表处理完成，预约结果仍以业务记录为准；旧回信的 `review` 不会被新回信掩盖。升级时执行下文的会话摘要迁移，再重启 API 和邮件 Worker。

目录中的 `__init__.py` 只说明用途，调用方直接导入 `agent.py` 中的具体类。子 Agent 直接调用 `create_agent` 和图的 `ainvoke`，共用工具与运行上下文保持单一实现。

招聘对话工具通过 MCP 的 `list_tools()` 获取名称、描述和 JSON Schema，统一转换为 LangChain 工具，各专家只选择允许调用的名称。首轮读取的固定目录及图按 `AssistantAgents` 实例生命周期复用，应用重启后重新生成；其中不保存操作者或 MCP 会话。每次执行仍由框架注入本轮上下文，经共享预算调用当前 MCP 会话，权限校验继续在业务后端完成。

最终结构化输出通过统一模型工厂创建。每个业务模型分别配置 `*_MODEL_PROVIDER`，可选 `dashscope`、`openai` 和 `anthropic`；评分调用只接收 Pydantic 结构，不读取厂商原始响应字段。供应商地址统一配置在 `.env` 的 `DASHSCOPE_BASE_URL`、`OPENAI_BASE_URL` 和 `ANTHROPIC_BASE_URL`，供应商的 JSON Schema、工具调用和凭据差异只存在于模型工厂，招聘评分服务和其他业务调用不感知供应商。

每个 Web 进程在应用启动时注册五个招聘工具，打开一个进程内 MCP 客户端，退出时关闭。并发回复共享协议会话。应用通过 MCP 请求元数据传递本轮回复令牌，服务端据此找到已绑定成员和聊天会话的业务后端。回复结束、超时或取消都会立即注销该令牌。MCP 读取超时跟随单轮提问预算 `ASSISTANT_TURN_TIMEOUT`，默认 240 秒。

执行清单时，服务按实际动作数计算总预算，公式为 `min(ASSISTANT_PLAN_MAX_TIMEOUT, ASSISTANT_PLAN_BASE_SECONDS + 动作数 × ASSISTANT_PLAN_SECONDS_PER_ACTION)`。默认固定预算 15 秒，每项 50 秒，上限 260 秒。每次领取前检查余额，低于一项预算时结束清单并将剩余项标为未执行。已领取的动作可使用剩余总预算，截止时仍无回执则需人工核对。会话和清单各自的租约均在对应执行截止后留出 30 秒收尾。调整服务端时限时，应为客户端和代理留出回传结果的时间，当前前端请求超时为 300 秒。

服务端仅暴露岗位查询、候选人搜索/详情、可约时段、准备清单五个业务工具。工具不能指定操作者、任意 SQL、Redis 键或执行清单。PostgreSQL 保存事实和清单；Redis 只缓存同轮、同操作者的忙闲结果，执行前重新查验。

候选人查询按投递创建时间倒序、ID 升序进行游标分页，默认每页 10 人，返回 `total`、`returned`、`has_more` 和 `next_cursor`。后续页使用原筛选条件和原样游标，每页重新校验权限；总数始终按完整筛选条件统计，不是已读取人数。游标绑定操作者、管辖范围和筛选条件；分页不是跨请求快照，新投递应刷新首查，状态或权限变化后可能需要重新查询。对话保存最近续查位置，用户可说“继续查看”，未读完时不会把部分页面当作全部排名。

`ASSISTANT_CANDIDATE_PAGE_SIZE` 控制每页默认数量及上限，`ASSISTANT_CANDIDATE_DETAIL_BATCH_SIZE` 控制单次详情批次，`ASSISTANT_MAX_CANDIDATE_CARDS` 单独控制每条回复保存的卡片数（默认 100）。仅使用当前分页和详情参数，不再接受旧的候选人数参数作为别名。分页不限制岗位候选人总数，单轮仍受工具次数和整体超时限制；大量候选人的全部评估不会自动转成后台评分任务。

`ASSISTANT_REPLY_MAX_CHARS` 统一限制流式正文、最终返回和保存的助手回复，代码默认 50,000 字符，配置示例设为 20,000 字符。工具调用前后的主模型公开正文连续保留，各次模型调用之间用空行分隔，共享整条回复的字符额度。完成后及刷新历史时保留相同内容，不输出专家内部交接、工具参数或推理块。字符上限不会提前终止模型生成，模型输出 Token 数仍由 `ASSISTANT_MAX_TOKENS` 控制。专家任务文本由 `ASSISTANT_TASK_MAX_CHARS` 限制，默认 10,000 字符，工具注册时将该限制写入参数 Schema。

`ASSISTANT_CANDIDATE_FIELD_MAX_CHARS` 和 `ASSISTANT_POSITION_REQUIREMENTS_MAX_CHARS` 分别限制每个履历字段（默认 3,000 字符）和单个岗位要求（默认 6,000 字符），工具结果通过 `content_truncated` 标明是否裁剪，不修改原始资料。`ASSISTANT_POSITION_SEARCH_LIMIT` 控制单次岗位检索数量，默认 20；`ASSISTANT_CONVERSATION_LIST_LIMIT` 控制最近会话列表数量，默认 50；`ASSISTANT_PLAN_LIST_LIMIT` 控制会话详情按创建时间升序读取的清单数量，默认 60。以上参数均在 `.env.example` 中列出，修改 `.env` 后重启 API 生效。

邮件 Worker 的 `EMAIL_REPLY_MAX_BODY_CHARS` 限制回信正文字数（默认 32,000 字符，超限不入队）；`EMAIL_REPLY_BATCH_SIZE` 限制每次读取并登记的邮件数量（默认 20）；`EMAIL_REPLY_UID_WINDOW` 限制单次扫描的 UID 编号区间（默认 1,000），不是邮件数量。登记成功后才推进游标，批次未读完时从最后登记的 UID 继续。修改后重启邮件 Worker 生效。

查询和分析不改正式评分。写操作必须在页面查看具体清单并点击「确认执行」，聊天里说“确认”不会执行。第一版支持：

- 发送面试协商邀请：仅发邮件，不占用时段；后续回复由独立邮件进程处理。
- HR 人工安排面试：创建钉钉日程、推进为待面试、发送确认邮件。
- 对待初筛或初筛未通过的投递，准备“确认初筛并发送面试邀请”清单，HR 核对后才执行；不再提供只推进通过状态的独立模型动作。

面试结果、录用和拒聘仍在候选人页面由有权限的人员操作。清单默认有效期为 30 分钟，最多 5 个动作，每份投递只占一个动作。修改方案应重新生成清单，旧待执行清单随之取消。执行前再次检查 HR 管辖范围、候选人状态、面试官和邮件快照；重复执行返回原结果，不重复执行。单项失败不会伪装为全部成功。

同一会话通过数据库租约避免并发覆盖，操作清单以行锁认领。程序硬中断或外部系统是否接收请求无法确定时，清单显示“需人工核对”，不自动重放。应核对钉钉、邮件和原面试执行状态后再处理。检查点或聊天记录不替代业务幂等。新投递后台仅生成评分建议，邮件进程只继续处理经过人工初筛确认后的面试回信。

离线测试覆盖模型替身、真实 MCP 调用、权限隔离、确认快照、重放和部分失败；不发送真实邮件或访问真实日历。`tests/manual/manual_assistant_postgres.py` 是显式运行的本地集成检查，使用唯一合成记录并在结束时清理，用于验证 PostgreSQL 行锁与跨服务实例的并发行为。

运行 `uv run python -m tests.manual.manual_postgres_concurrency` 可在配置的 PostgreSQL 上验证授权迁移、撤权与新建会话的两种先后顺序、会话与清单的加锁顺序、评分任务的并发领取，以及两个邮件进程的邮箱锁交接。测试使用合成邮箱和投递，在独立 schema 内建表，结束后删除该 schema。数据库账号需要创建 schema 的权限。

## 会话摘要与目录规范

招聘助手使用 LangChain 的 `SummarizationMiddleware` 压缩旧消息。历史达到 `ASSISTANT_SUMMARY_TRIGGER_TOKENS`（默认 16,000 个估算 token）时生成摘要，保留最近 `ASSISTANT_SUMMARY_KEEP_TOKENS`（默认 6,000 个估算 token）以内的完整消息。摘要复用招聘模型的 HTTP 池，输出上限为 `ASSISTANT_SUMMARY_MAX_TOKENS`（默认 2,000）。摘要请求和主助手共用单轮总超时。

LangGraph 的 `AsyncPostgresSaver` 按招聘会话保存短期记忆。会话表在权限、消息快照和运行租约复核通过后记录检查点版本。续聊从该版本补入新增的公开回复、服务端对象索引、执行回执和用户问题。页面读取本人未删除的完整聊天记录。成员角色、部门授权或投递可见范围变更时，数据库在同一事务内软删除受影响成员的旧会话并撤销回复租约。待执行清单自动取消，执行中的清单停止领取后续动作，已派发动作保留实际回执。工具调用及清单执行继续校验当前业务权限。模型工具的中间结果仅用于当轮。Web 和邮件进程分别持有自己的有界检查点池，共用建表锁，Web 池大小由 `ASSISTANT_CHECKPOINT_CONNECTIONS` 控制。

升级时先停止旧版 API 和后台写入进程，执行 `uv run alembic upgrade head`，再启动新版。迁移 `ce39d180a457` 替换旧摘要字段，已有会话首次续聊时从原文建立检查点。迁移 `8ad6f03b7c19` 安装权限变更触发器，并一次性核对旧会话。仍可确认授权的历史会保留，超出当前权限或无法确认引用范围的历史会软删除。降级不会恢复这些会话。

后端模块统一使用 snake_case；目录已经表达业务范围时，文件名不再重复业务前缀或 `_service`、`_util`。调用方直接引用新模块，不保留旧路径转发：

```text
services/
├── common/          # cache.py
├── dashboard/       # service.py
├── assistant/       # service.py、data.py
├── candidate/       # service.py、entry.py、screening.py、scoring.py、score_queue.py
├── interview/       # service.py、replies.py、progress.py、reply_queue.py
├── resume/          # service.py、extraction.py、preview.py
├── organization/    # departments.py、positions.py
├── user/            # accounts.py、auth.py
├── email/           # application.py、invitation.py
└── dingtalk/        # service.py
router/
├── assistant/       # routes.py
├── candidate/       # routes.py、scoring.py
├── dashboard/       # routes.py
├── dingtalk/        # routes.py
├── organization/    # departments.py
├── position/        # routes.py、careers.py
├── resume/          # routes.py、media.py、upload_form.py
└── user/            # routes.py
utils/
├── common/         # dates.py
├── documents/      # formats.py、pdf.py、word.py、conversion.py
├── email/          # imap.py、smtp.py、mailbox.py、parser.py
├── storage/        # oss.py
├── cache/          # redis.py
└── validation/     # candidate.py
```

`models/`、`repository/`、`schemas/`、`settings/`、`dependencies/`、`agents/` 和 `tasks/` 同样按模块分目录，通用能力放在 `common/`。单一业务入口使用 `model.py`、`repository.py`、`schema.py`、`config.py` 等职责名；同模块有多种职责时使用具体名称。包根目录只保留必要的初始化和配置汇总，不设置旧路径转发。

业务 SQL、分页、行锁和持久化操作放在对应的 `repository/` 模块。调用方管理事务，同一次业务操作中的多个仓储共享一个会话。服务层负责权限判断、状态流转和返回结果。

`scripts/` 按 `bootstrap/`、`email/`、`user/` 分类；`tests/` 按对应业务分组，人工集成检查放在 `tests/manual/`。完整离线测试在后端目录执行 `uv run python -m unittest discover -s tests -t . -v`。Alembic 保留框架要求的 `versions/` 目录。内部路径重命名不改变 HTTP 路径、业务字段或权限规则。

## OSS 文件存储

文件上传、预览下载及解析均使用阿里云 OSS，不再创建或读取项目 `upload` 目录。数据库 `ResumeModel.file_path` 仍只保存 UUID 文件名，实际对象键为 `OSS_OBJECT_PREFIX + 文件名`，无需新增表。

在后端 `.env` 填写以下五项后重启 API：

| 参数 | 填写内容 |
| --- | --- |
| `OSS_REGION` | Bucket 所属地域，例如 `cn-hangzhou`。 |
| `OSS_ENDPOINT` | 地域 Endpoint，例如 `https://oss-cn-hangzhou.aliyuncs.com`，不要填 Bucket 域名。 |
| `OSS_BUCKET_NAME` | 设为私有读写的 Bucket 名称。 |
| `OSS_ACCESS_KEY_ID` | 具有指定 Bucket/前缀对象读写及删除权限的 RAM 用户 AccessKey ID。 |
| `OSS_ACCESS_KEY_SECRET` | 对应 Secret，只保存在 `.env` 中。 |

`OSS_OBJECT_PREFIX` 默认 `resumes/`。连接、读取、整体传输超时及连接池容量、尝试次数也在 `.env` 中集中配置。SDK 使用显式凭据与 HTTP 配置，不从系统环境补值。配置缺失时 API 仍可启动，文件接口返回 503 并提示配置 OSS，不会回退到本地存储。

`utils/storage/oss_util.py` 管理进程内复用的异步 OSS 客户端，封装受限上传、读取、下载和删除。业务服务先校验临时文件、上传 UUID 对象，再用短事务登记。数据库提交前明确失败时补偿删除新对象；COMMIT 结果不明时保留原件并记录对象名，核对后再清理，避免删除已经入库的文件。

浏览器通过带身份认证的 `/media/{file_path}/preview` 统一预览 PDF，通过 `/media/{file_path}` 下载原件。后端先检查原件的部门/面试官/上传人权限，再生成或读取副本并流式代理 OSS 数据。Bucket 不公开，前端不持有永久链接，不需要配置 OSS CORS。返回流在完成、错误和客户端断开时关闭。

Word 副本名为 `原件文件名.preview.pdf`，与不可覆盖的 UUID 原件一一对应，不另建数据库表。副本不设有效期，删除原件时需要同时删除副本。每个 Web 进程合并同一文档的转换请求，并限制在途任务数量；多进程同时首次请求时可能重复生成相同副本。转换不调用 OCR，模型失败不影响查看已生成的预览。

`RESUME_PREVIEW_CONCURRENCY` 默认每进程 2 项，`RESUME_PREVIEW_TIMEOUT` 默认总计 120 秒，`RESUME_PREVIEW_MAX_BYTES` 默认限制副本为 40 MiB。容量用完时返回 429，页面可以手动重试；单个请求取消不终止共用转换，应用退出时先取消并收尾转换任务，再关闭存储连接。前端 `.env` 的 `VITE_RESUME_PREVIEW_TIMEOUT_MS` 默认 130000 毫秒，应略大于后端总时限。

原件上传/下载受 `RESUME_MAX_BYTES` 限制；转换和 OCR 的本地文件仅在系统临时目录中转，成功、失败和取消时均清理。Word 转换仍需 Microsoft Word 或 LibreOffice。姓名和邮箱在 OCR 回填与候选人创建时均校验；无法确认的识别值留空并显示核对提示，不从自我介绍中猜测姓名，也不拼接邮箱。

离线测试通过内存存储替身及真实 SDK 的模拟 HTTP 传输验证权限、大小限制、上传失败、数据库补偿、响应流与临时文件清理。

填好 `.env` 后，可显式运行 `uv run python -m tests.manual.manual_resume_oss` 验证真实上传、Word/PDF 页面预览、原件下载、权限及 OCR，并核对 Word 预览和 OCR 总共只转换一次。脚本只生成合成简历及临时测试人员，结束后删除记录的 OSS 对象、Redis 任务和数据库夹具；不会创建候选人投递或发送邮件。该检查会调用真实云服务，使用 `--formats docx` 可只重测 Word。Word 解析需要本机转换器，首次启动耗时可能高于后续调用。


## 代码规范与后台执行

Python 文件使用 snake_case，先按业务模块分目录，再按具体职责命名，不重复目录已表达的业务前缀，不添加纯转发模块。
使用现有环境执行 `uv run ruff check .` 和 `uv run ruff format --check .`；格式化使用 `uv run ruff format .`。历史数据库迁移不做批量格式化。

- `workers/candidate/publisher_worker.py`：发布候选人评分 Outbox 消息。
- `workers/candidate/scorer_worker.py`：独立消费评分 Kafka 消息，读取当前履历并生成评分建议。
- `services/candidate/scoring.py` 集中管理岗位匹配评分提示词和结构化输出。正常评分调用主模型一次；请求失败或评分未通过校验时，在本轮时限内尝试一次备用模型。
- `workers/resume/publisher_worker.py`：发布 PostgreSQL Outbox 中的 Kafka 简历任务。
- `workers/resume/parser_worker.py`：独立消费 Kafka，执行 PDF 文本提取、扫描页 OCR 和字段结构化，并负责重试及 DLQ。
- `workers/candidate/publisher_worker.py`：发布候选人评分 Outbox 消息。
- `workers/candidate/scorer_worker.py`：读取候选人与当前简历解析结果，执行结构化评分。
- 员工注册邀请由 `services/user/registration.py` 等待 SMTP 提交结果，`MAIL_TIMEOUT` 默认 30 秒；明确失败返回 502，提交结果不确定返回 504。SMTP 接受不等于最终送达，系统不自动重发。
- 面试回信仍通过 `uv run python -m workers.interview.reply_worker` 独立运行。

解析任务状态和当前结果保存在 PostgreSQL，不再使用 Redis 保存解析任务；重新解析会替换同一份简历的当前任务和结果，不保留历史版本。
