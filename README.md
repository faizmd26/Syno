# Syno

Syno 是一个用 FastAPI、SQLAlchemy 和 Jinja2 构建的中文知识社区。登录后可提问、选择人格生成回答、生成两级评论、投票和分享人格。默认使用离线 Fake 模型，样式与脚本由本站提供。

## 本地运行

推荐 Python 3.14。以下命令在仓库根目录运行，虚拟环境和 SQLite 文件放在仓库外。

```bash
python3.14 -m venv "$HOME/.venvs/syno"
source "$HOME/.venvs/syno/bin/activate"
python -m pip install -r requirements-dev.txt
export SYNO_DEV_MODE=1 SYNO_COOKIE_SECURE=0
export SYNO_DB_URL="sqlite:///$HOME/syno-local.db"
python -m uvicorn app.main:app --reload --host 127.0.0.1
```

Windows PowerShell 可用以下命令。

```powershell
py -3.14 -m venv "$HOME\.venvs\syno"
& "$HOME\.venvs\syno\Scripts\Activate.ps1"
python -m pip install -r requirements-dev.txt
$env:SYNO_DEV_MODE = "1"
$env:SYNO_COOKIE_SECURE = "0"
$env:SYNO_DB_URL = "sqlite:///$HOME/syno-local.db"
python -m uvicorn app.main:app --reload --host 127.0.0.1
```

访问 <http://127.0.0.1:8000/>。用 `GET /healthz` 检查进程是否可响应。注册名为 3–32 个英文字母、数字、点、短横线或下划线，忽略大小写。密码须含字母和数字，长度 8–128 位。新密码使用 600,000 轮 PBKDF2-SHA256。存量 bcrypt 和 Passlib PBKDF2-SHA256 哈希在登录成功后自动升级。

## 生产配置与迁移

复制 `.env.example` 为仅部署用户可读的 `.env`，或直接设置环境变量。应用从启动目录加载文件，已有环境变量优先。不要提交凭据。安装生产依赖用 `python -m pip install -r requirements.txt`。两套安装命令都应用 `requirements-lock.txt` 版本约束。

| 变量 | 用途 |
| --- | --- |
| `SYNO_DEV_MODE` | 默认 0。仅本地开发设为 1，缺少有效密钥时生成临时随机值并告警。 |
| `SYNO_SECRET_KEY` | 生产必填，至少 32 字节，拒绝弱默认值。用 `python -c "import secrets; print(secrets.token_urlsafe(48))"` 在受控终端生成并存入密钥管理系统。 |
| `SYNO_COOKIE_SECURE` | 生产默认 1，开发默认 0。HTTPS 下保持 1，启用 Secure 和 `__Host-` 前缀。 |
| `SYNO_DB_URL` | 仅支持 SQLite 文件库，默认 `sqlite:///./syno.db`。生产可设为 `sqlite:////var/lib/syno/syno.db`，目录需可写。 |
| `SYNO_ADMIN_USERS` | 以逗号分隔的注册保留名。始终保留 admin、root、system。此项不授予权限。 |
| `SYNO_BLOCKED_TERMS` | 以逗号分隔的违禁词。基础审核还会拦截空字符和超过十处的 HTTP(S) 链接。 |

**先备份再升级。** 启动时 Alembic 自动建表或从旧版 SQLite 结构升级，开启 WAL、外键与 5 秒写锁等待。升级前处理仅大小写不同的重复用户名，否则唯一索引创建将失败。旧用户的管理员权限初始为关闭，历史共识记录保留至对应问题被删除或成功重新生成。旧版本没有可靠记录回答的用户 ID，历史回答保留空作者。

在服务器上使用相同的数据库配置运行 `python -m app.create_admin admin`，按提示输入新密码。该命令只创建新账号，同名时退出。后台 `/admin` 按数据库中的 `User.is_admin` 鉴权，支持搜索和删除内容。删除操作会记录操作者、目标及来源 IP。

**当前部署使用单个 worker。** 会话、滑动窗口限流和生成并发控制保存在进程内，重启会注销用户并清除其模型配置。Cookie 仅包含随机会话 ID，使用 HttpOnly、SameSite=Lax。匿名会话和登录会话独立存储，有效期分别为 30 分钟和 24 小时。匿名浏览公开只读页面不会创建会话，首次渲染含 CSRF 令牌的表单或写入会话时才会签发 Cookie。登录、注册与退出均销毁原会话并轮换 CSRF 令牌。需要多进程或多副本时先接入共享会话、任务协调与限流存储。

在反向代理终止 TLS，保留原始 Host，转发真实协议和客户端地址。限制可访问应用端口的来源，按部署环境指定可信代理 IP，例如同机代理使用以下命令。

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --workers 1 --proxy-headers --forwarded-allow-ips=127.0.0.1
```

所有 POST 请求使用当前会话的 `csrf_token` 表单字段或 `X-CSRF-Token` 请求头。表单上限 128 KiB。登录、注册、提问、回答、评论、人格分享、模型配置及测试均有限流，超限返回 429。登录每分钟限制同一 IP 与账号组合 5 次、单 IP 15 次、单账号 30 次。每人每分钟最多分享 10 次，最多同时公开 50 个人格，下架后释放名额。同一问题每分钟最多重新生成一次。

如果使用过历史仓库内的数据库，请立即轮换涉及的密码，尤其是复用的密码。移除当前版本中的数据库文件不会清除 Git 历史和外部副本。

## 模型、内容与费用

- `SYNO_LLM_PROVIDER` 可取 `fake`、`openai`、`compat`。未保存个人配置时，提问和评论使用服务端配置。真实模型必须提供专用的 `SYNO_LLM_API_KEY`。应用不会将 `OPENAI_API_KEY` 作为用户密钥的后备值。
- `SYNO_LLM_MODEL` 默认为 `gpt-4o-mini`，`SYNO_LLM_TEMPERATURE` 默认为 0.4，范围 0–1。OpenAI 使用固定地址。兼容服务通过 `SYNO_LLM_COMPAT_NAME` 选择预设，如 groq、deepseek、qwen 或 openrouter。显式 `SYNO_LLM_BASE_URL` 优先。
- 个人 AI 设置仅在当前服务端会话内生效。每次保存真实模型都需填写本人密钥。测试调用使用已保存的个人配置，未保存时使用 Fake。切换至 Fake 可清除本次会话的密钥。
- 仅允许公网 HTTPS，校验全部 DNS 地址并固定连接 IP，禁止重定向。每次模型请求只接受未压缩的响应体，最大 1 MiB。仅在受信任的本地实例开启 `SYNO_ALLOW_LOCAL_LLM=1`，此时显示 Ollama 预设并允许指向 localhost、127.0.0.1 或 [::1] 的 11434 端口和 `/v1` 路径。Ollama 预设使用 `http://localhost:11434/v1`。无鉴权的本地服务使用非空占位值，切勿使用其他供应商密钥。
- `SYNO_ANSWER_CONTEXT` 与 `SYNO_COMMENT_CONTEXT` 可取 `none` 或 `topk`，默认 `topk`。`SYNO_CONTEXT_TOPK` 为 1–5，默认 2。`SYNO_CONTEXT_SNIPPET` 为 80–400 字，默认 200。
- `SYNO_DEFAULT_PERSONA_PROMPT` 设置默认风格，`SYNO_COMMENT_PERSONAS_MAX` 控制未指定人格时的评论数量，默认 1，最多 5。每人最多持有 20 个自定义人格，一次最多选 5 个。提问还会启动学者、工程师、创作者三个内置人格。每个回答可能产生一次生成和一次评分费用，全局最多同时进行 4 个模型调用，每名用户最多同时进行 2 个。
- 生成时按规范化 SHA-256 和三元组相似度去重。评分失败时使用本地评分，全部失败时保留旧回答。重新生成成功会移除被替换回答关联的评论与投票。问题下的独立讨论保留。

真实模型会收到问题、选中人格的提示词与配置允许的引用上下文。请勿在这些内容中填写凭据或隐私信息。广场中的提示词公开可见。基础过滤和提示词隔离无法保证内容完全安全或准确，AI 生成的回答及评论仅供参考。

## 验证

测试通过临时 SQLite 文件、Fake 模式和模拟模型传输运行，无需真实密钥或访问外部模型。GitHub Actions 对推送和拉取请求执行相同检查，行与分支综合覆盖率门槛为 85%。

```bash
python -m compileall -q app tests
ruff check app tests
ruff format --check app tests
mypy app
pytest -W error --cov=app --cov-branch --cov-report=term-missing
```
