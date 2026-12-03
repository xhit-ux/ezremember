# ezremember

ezremember 是供个人与多个 Agent 使用的通用记忆中枢。原始证据、记忆版本和上下文可以独立记录。项目、主题、时间、参与者和 Git 提交是可选关联。

## 启动

需要 Docker Compose。创建本地 `.env`，为下面两项分别设置随机值，然后启动服务。访问令牌至少 24 个字节。

```dotenv
EZREMEMBER_DB_PASSWORD=<随机密码>
EZREMEMBER_TOKEN=<随机令牌>
```

```sh
docker compose up --build -d
```

HTTP 接口默认使用 `http://127.0.0.1:8400/api/`，MCP 使用 `http://127.0.0.1:8400/mcp/`。健康检查为 `GET /health`。将令牌设为 Agent 进程的 `EZREMEMBER_TOKEN`，HTTP 和 MCP 请求需带 `Authorization: Bearer <令牌>`。新数据目录从空记忆库开始。运行 `docker compose down` 可停止服务并删除项目容器和网络，再次启动时继续使用持久目录中的数据。

Compose 使用 Ollama 在 CPU 上运行 `qwen3-embedding:0.6b`，由独立的 `indexer` 生成 512 维向量。首次启动需要下载约 639 MB 权重。模型保存在数据根目录的 `models/ollama`，后续启动验证本地清单和权重摘要。Ollama 只接入 Compose 内部网络，配置为单并发、4 个 CPU 核的配额及 4 GiB 内存上限。

用令牌访问 `GET /health/embedding` 可执行真实的单条和批量推理检查，并查看索引状态。日常通过 PostgreSQL 查询索引进度，避免重复执行模型检查。

```sh
docker compose exec hub ezremember index status
docker compose exec hub ezremember index rebuild
```

已有库启动后自动为历史版本补建索引。重建期间继续使用当前索引，在新索引完整后切换。Ollama 临时停止期间可以提交记忆，索引任务会在服务可用后继续。摘要或向量格式出现错误时，查看索引报告，核对模型文件后执行重建。

本机命令使用 Python 3.12 和 `uv sync` 安装。运行 `uv run ezremember --help` 查看命令，或用 `uv tool install .` 安装后直接运行 `ezremember`。自定义数据根目录可设置 `EZREMEMBER_DATA_DIR`，默认在工作区的 `.ezremember/data`。

## 接入 Agent

将本仓库的 `skills/ezremember` 安装到各 Agent 自己的 Skill 目录。习惯在会话启动时加载全局指令的用户，可以加一条“每轮结束之前执行 ezremember Skill 的记忆检查”。在各 Agent 中登记同一个 MCP URL。

### Codex

```toml
[mcp_servers.ezremember]
url = "http://127.0.0.1:8400/mcp/"
bearer_token_env_var = "EZREMEMBER_TOKEN"
```

在支持原生 Hooks 的 Codex 配置中，把以下条目合并进 `hooks.json` 的现有 `hooks`。需要能从 Hook 进程的 PATH 调用 `ezremember`，也可以填写可执行文件的绝对路径。

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "ezremember hook --agent codex"}]}
    ],
    "Stop": [
      {"hooks": [{"type": "command", "command": "ezremember hook --agent codex"}]}
    ]
  }
}
```

### Claude Code

```sh
claude mcp add --transport http ezremember http://127.0.0.1:8400/mcp/ --header 'Authorization: Bearer <令牌>'
```

将上例中 `Stop` 条目的命令改为 `ezremember hook --agent claude-code`，合并到 Claude Code 的设置 JSON。该 Hook 从 Claude Code 提供的原生记录中取得最后一条用户消息 UUID，最多请求补交一次收据。缺少转录位置时返回未核验提示。

### OpenCode

```json
{
  "mcp": {
    "ezremember": {
      "type": "remote",
      "url": "http://127.0.0.1:8400/mcp/",
      "headers": {"Authorization": "Bearer {env:EZREMEMBER_TOKEN}"}
    }
  }
}
```

OpenCode 可按 Skill 执行逐轮检查。安装了能够提供原生轮次标识的客户端适配器后，可直接使用 MCP 的 `receipt` 核验。

## 最常用的操作

API、MCP 和 CLI 使用同一数据结构。HTTP 直接发送 JSON 对象，MCP 将对象放在 `request` 中。使用 `ezremember call <操作> <JSON文件>` 可以从命令行调用，省略路径时读取标准输入。

- `branch` 创建或接续一个由调用者保留稳定 `key` 的记忆分支。
- `evidence` 保存正文或附件，`source` 和 `locator` 一起标识原始位置。二进制文件可以用 `ezremember attach` 上传。
- `turn` 接收分支 ID、客户端、会话、轮次和若干引用证据的条目。空 `items` 表示已检查无新增。同一键的相同提交返回原收据。
- `merge` 接收所选版本 ID，提交到主记忆。日常对话或其他场景可以直接操作个人主记忆。修订使用 `memory_id` 和 `expected_revision`，并附上新的依据。
- `abandon` 依据用户原话结束一次尝试，并记录可供后续查询的经验。工作状态随所属尝试进入历史。
- `search` 从正文、上下文标签和决定键检索。默认 `retrieval: auto` 在完整标签或决定键精确命中时直接使用文本检索，其余查询结合文本与语义。可显式指定 `lexical`、`semantic` 或 `hybrid`，也可继续提供 `embedding: {model, values}`。响应包含实际检索方式、待处理索引状态与降级原因。模型不可用时，混合查询返回文本结果，显式语义查询返回 HTTP 503。
- 当前查询通过 `results` 返回已发布和当前分支的适用版本，通过 `related_unmerged` 返回其他分支的相关线索。已有正式决定时，同一决定的未合并版本也作为线索提供。两组共用范围、时间、条数和正文预算。历史查询使用 `mode: history`，扩大范围使用 `broader: true`。
- `list_memories` 按收录时间浏览版本。支持 `scope`、全部指定的 `contexts`、`branch`、`status`、`published` 以及 `recorded_from` 至 `recorded_before` 的时间区间。起始时间包含在内，结束时间不包含。将返回的 `next_cursor` 用作下一次查询的 `cursor`。
- `retract` 接收轮次标识、分支、`memory_id`、`expected_revision`、理由和证据 ID，提交撤回版本并返回收据。合并撤回版本后，旧结论退出主记忆的当前查询。历史正文和证据仍可读取。
- `docker compose exec hub ezremember storage status` 查看数据库、向量表、索引和证据文件的容量。
- `read_evidence` 按 ID 分段读取正文。二进制附件使用 `binary: true`。

`ezremember` 使用 PostgreSQL 作为自身的项目规范。需要在共享记忆中登记该规范时，把用户的要求作为证据写入 `scope=project:ezremember`、`decision_key=storage.primary_database`，再合并到主记忆。其他项目可以使用自己的范围和决定。

## 整理现有历史

在新会话里加载 Skill 并提供备份目录。相对路径与文件摘要来自清单。

```sh
ezremember manifest <历史目录> --verify
ezremember history <历史目录> <相对文件路径> --limit 10
ezremember history <历史目录> .codex/thread_history_1.sqlite --table thread_items --limit 10
```

Agent 沿 `next_cursor` 接续，用普通的证据、提交和合并工具写入。条目的原作者、原时间与本次整理者分别保存。验收可以核对清单与实际提交，并从一条整理结果打开原始证据。[历史整理说明](skills/ezremember/references/history.md)

## 备份和恢复

```sh
docker compose exec hub ezremember backup /data/export
```

通过宿主机挂载目录复制完整的 `memory/export`。在目标设备的数据目录中准备 `memory/export`，启动空 PostgreSQL 实例后运行一次恢复，再启动服务。

```sh
docker compose up -d --wait postgres
docker compose run --rm hub ezremember restore /data/export
docker compose up -d
```

备份记录原始对象的校验值，并包含 PostgreSQL 一致性快照。恢复要求目标数据库为空，使用相同版本的 PostgreSQL 与扩展。更换数据根目录后，证据仍使用稳定 ID 读取。

### 离线迁移

源机器创建上述备份后，从工作区运行下面的命令。使用与启动 Compose 时相同的设置。离线包包含数据库、证据、模型和 Compose 配置所引用的本地镜像，请使用私有目录传输。

```sh
uv run ezremember bundle export <数据根目录> <数据根目录>/memory/export <离线包目录>
```

目标机器使用同一平台的 Docker，从相同版本的工作区运行下面的命令。预先在 `.env` 设置密码、令牌及指向目标数据目录的 `EZREMEMBER_DATA_DIR`。保留安装所需的 Python 及 `ezremember` CLI。

```sh
ezremember bundle load <离线包目录> <目标数据目录>
docker compose --env-file .env --env-file <目标数据目录>/images.env up -d --pull never --wait postgres
docker compose --env-file .env --env-file <目标数据目录>/images.env run --rm --pull never hub ezremember restore /data/export
docker compose --env-file .env --env-file <目标数据目录>/images.env up -d --no-build --pull never
```

加载时校验数据库、证据、模型和镜像摘要。恢复后的向量可直接使用。需要重新生成时执行 `ezremember index rebuild`。

## 验证

运行 `uv run pytest`。将 `EZREMEMBER_TEST_DSN` 指向允许创建隔离数据库的 PostgreSQL 实例后，可执行并发、备份恢复和 MCP 网络调用测试。设置 `EZREMEMBER_TEST_HUB` 和 `EZREMEMBER_TOKEN` 可验证隔离 Compose 服务的真实语义检索。设置 `EZREMEMBER_TEST_LEGACY` 可在本机核对归档并测试读取。

在隔离 Compose 项目上运行 `uv run python tests/benchmark_embedding.py --project <项目名>`，可以测量检索命中率、响应时间、Qwen Token 用量和推理容器内存峰值。基准会向测试数据库写入记忆，`EZREMEMBER_TEST_HUB` 应指向该项目。

i9-12900H 本机测量使用默认 4 个 CPU 核配额。六个已标注查询中，文本检索有一个命中前五项，语义和混合检索的六个正确结果均列首位。一个无相关答案的查询返回空结果。冷模型的就绪检查用时 3.77 秒。混合热查询 P50 为 383 毫秒，P95 为 513 毫秒。24 条正文的索引吞吐约为每秒 3.9 条，索引期间混合查询 P95 为 1.40 秒，推理容器内存峰值约 1.87 GiB。六项混合查询分别返回 36 至 66 个 Qwen Token 的正文。
