# 持续感知、记忆、主动对话与语音

本文件记录实现入口与配置。实时语音、Tencent MemoryCore 服务及真实场景评测需要单独配置和联调；仓库内的离线组件样例只验证本地规则。

## 四层记忆

分层边界参考 [TencentDB Agent Memory](https://github.com/Tencent/TencentDB-Agent-Memory)。新增代码位于 `memory/layers.py`、`memory/atom_store.py`、`memory/tencent_backend.py`。

| 层 | 存储与生命周期 | 上下文读取 |
|---|---|---|
| L0 Conversation | `SessionManager(persistent=False)`；会话结束先移除缓存，再提取长期记忆 | 当前会话原文 |
| L1 Atom | SQLite 为权威源；FTS5 BM25 与 ChromaDB 语义排名用 RRF 融合；同一 slot 更新当前事实，旧值进 revisions | `memory(action="search")` |
| L2 Scenario | 本地 `memory/layers/scenarios/*.md` 或 Tencent 场景文件 | 常驻目录，`read_scenario` 按需读正文 |
| L3 Persona | `SOUL.md` / `USER.md` / `TOOLS.md` 或 Tencent core | 常驻文件名，`read_persona` 按需读正文 |

四层模式下，system prompt 只追加目录，单次工具返回默认限制为 6000 字符；不再自动注入全部 facts、旧 MEMORY.md 或 persona 正文。通用身份和 Agent 操作指令属于基础提示词。`semantic: false` 时只走 BM25，可用于离线评测。

L0 在 `/new`、文本 WebSocket `session.end`、同一会话最后一个文本连接断开或实时语音会话关闭时清理。结束与普通消息共用会话锁；断线清理获取锁后重新检查连接，避免旧连接清空重连后的对话。先分离旧快照，再排队提取；同会话快照按结束顺序提取，已结束的 Session 不能被迟到的归档重新挂回。SQLite 聊天记录和 JSONL 执行轨迹作为产品历史/排障数据单独保留，不用来重新加载 L0。记忆提取失败会写入轨迹，显式结束接口返回 `memory_saved: false`。

默认本地实现对会话原文提取 atoms/scenarios；已存在的事实槽名会提供给提取器。同槽只有一个当前值。向量索引写入失败保留 dirty 标记，后续检索重试；向量命中后从 SQLite 读取当前内容，避免召回已替换的旧事实。

### Tencent MemoryCore

适配器对照上游本地仓库的 `sdk/memory-core/python/tencentdb_agent_memory/v3/client.py` 与 `_v3_http.py` 实现 HTTP 调用，不复制或捆绑上游服务代码。使用 Bearer 与 `x-tdai-service-id`，每次请求附带 team/agent/user 隔离字段；写会话必须附带 session_id。对接的实际接口：

| 操作 | 接口 |
|---|---|
| 会话送入服务端提取管线 | `POST /v3/conversation/add` |
| 跨会话原子记忆检索 | `POST /v3/atomic/search` |
| 场景目录 / 正文 | `POST /v3/scenario/ls`、`/v3/scenario/read` |
| Persona | `POST /v3/core/read` |

`provider: tencent` 时，会话结束提交给服务端提取，不运行本地 LLM 提取器；显式 `remember` 保留在 NAVI 本地 overlay，搜索同时返回本地与服务端结果。Tencent 的远程 L0 留存与异步提取由服务端管理，NAVI 清理的是自己的会话缓存。两端的长期事实没有自动双向合并策略。

在 `~/.navi/config.yaml` 配置：

```yaml
layered_memory:
  enabled: true
  provider: tencent
  semantic: true
  context_chars: 6000
  tencent:
    endpoint: http://127.0.0.1:8001 # 按自己的 MemoryCore 部署地址修改
    api_key_env: TENCENT_MEMORY_API_KEY
    service_id: your-service
    team_id: personal-team
    agent_id: navi
    user_id: local-user
    timeout_sec: 10
```

密钥通过 `TENCENT_MEMORY_API_KEY` 环境变量提供。默认 `provider: local` 不请求 Tencent。旧 `FactMemory` / `EpisodicMemory` 用于旧数据与采集链路，设 `layered_memory.enabled: false` 可继续使用原聊天记忆路径；本次未迁移旧事实与个人文件。

## 快慢语音分流

`voice/realtime.py` 提供独立 `/ws/voice?chat_id=...`，快端直接使用 `gpt-realtime` 输入和输出音频。需要检索、工具或复杂推理时，实时模型调用 `think_deeply(request)`，慢端复用 `AgentLoop.process_direct`，把结果通过 `function_call_output` 交回实时模型继续说话。慢端使用文本模型配置，可指定 `voice.slow_model`；与快端是独立模型调用。

慢端调用在独立 asyncio task 中执行，不阻塞接收语音事件。设置超时；用户中断或连接关闭取消待处理任务，通过 generation 标记阻止旧结果继续发起回复。取消无法撤销已经执行完成的工具副作用。

```yaml
voice:
  enabled: true
  model: gpt-realtime
  api_key_env: OPENAI_REALTIME_API_KEY
  base_url: https://api.openai.com/v1
  voice: marin
  slow_model: "" # 空值使用已有 text_model / text_base_url / text_api_key
  slow_timeout_sec: 90
tracing:
  enabled: true
```

设置 `OPENAI_REALTIME_API_KEY` 后重启后端。语音默认关闭。输入协议为 PCM16、小端、单声道、24 kHz：

```json
{"type":"audio.append","audio":"<base64 PCM16>"}
{"type":"audio.commit"}
{"type":"interrupt"}
{"type":"session.end"}
```

采用手动提交一段录音的模式，收到 `audio.commit` 后生成回复。输出保留 Realtime 的 `response.output_audio.delta`、`response.output_audio_transcript.delta` 等事件，额外发送 `voice.ready`、`voice.slow_started`、`voice.slow_finished`、`voice.interrupted`。

前端 `src/voice/client.ts` 提供连接、PCM16 发送、提交、中断与 PCM 播放器。它是客户端模块，尚未接入聊天页按钮与麦克风采集；调用者需提供符合采样格式的录音数据。文字继续走 `/ws/chat`，每条文字消息可以带 `"tts": false` 关闭本轮 TTS，不进入实时语音链路。

## 执行轨迹与评测

`observability/trace.py` 使用 ContextVar 隔离并发运行，记录 `run_started`、每轮模型请求/回复、工具名与完整参数、完整工具返回、最终结果、异常/取消及 `run_finished`。轨迹位于配置的 `data_dir/traces/<run_id>.jsonl`，按序追加；密钥字段脱敏，原始音频帧只记录大小。文本 Agent、子 Agent、主动对话、语音连接与会话提取都有入口；子 Agent 与语音慢端记录父轨迹编号。

运行信息接口：

- `GET /api/runtime/traces/{run_id}`：读取本地轨迹。
- `GET /api/runtime/memory/catalog`：查看或刷新目录。
- `POST /api/runtime/sessions/{chat_id}/end`：结束该本地文本会话 L0。

### 会话并发与资源生命周期

本地、消息总线、直接调用和后台结果在 `AgentLoop._process_message` 内统一获取实际会话锁；后台结果使用来源会话的 key。每轮结束前保存对话，后台归档不能恢复已经清理的会话。不同会话继续并行。

`message / spawn / cron / proactive` 共用的工具对象使用 ContextVar 绑定本轮路由，正常结束、异常与取消时恢复作用域。消息工具的临时捕获仅接管指定目的地，其他目的地仍走默认发送器；本地与微信入口不再临时覆盖全局回调。工具和 skill 统计也按本轮会话归因。断开的文本连接取消其 TTS 工作；统计读写显式关闭 SQLite 连接。

设计约束、反例和测试入口见 [session/LIFECYCLE.md](session/LIFECYCLE.md)。这里隔离的是个人桌面程序内的会话状态，长期记忆仍按本人的配置共享；已经执行的工具副作用不会因取消而撤销。

评测入口与真实轨迹抽取步骤见 [evaluation/README.md](evaluation/README.md)。每条 case 包含固定输入、带 SHA-256 的环境快照和事先写好的通过条件。默认确定性规则，开放文本显式提供 LLM judge，支持和基线报告比较回归。

## 主动门控与持续感知

原有 `collector/` 提供前台窗口、截图和摄像头情绪采集；日报从这些数据构建。`proactive/engine.py` 的 System 1 消费实时回调，System 2 定时查询活动；窗口停留、空闲、情绪变化等触发统一进入 `ThoughtBuffer`。

合并窗口默认 60 秒；同类型、相同上下文去重，保留较高紧急度。处理顺序为规则 GateKeeper → 话题抑制 → 模型是否开口判断 → 策略与消息生成 → 分发。规则包含静默模式、支持跨午夜的静默时段、全局冷却、每日上限和紧急度阈值。模型决策失败时保持安静。

实现边界和 2026-12-06 的一手来源调研见 [proactive/DESIGN.md](proactive/DESIGN.md)。System 1／2 在本项目指调度入口，不等于复现论文的双系统思考。

`proactive_events` 保存事件状态、反馈来源及参数快照；`proactive_deliveries` 保存渠道、会话和固定收件人的投递记录。反馈与 `proactive_gate_state` 的效果在同一 SQLite 事务中提交，重复点击、重试或并发超时不会重复学习；失败回滚也恢复内存投影。历史消息通过事件编号恢复反馈状态。

聊天页与 Live2D 反馈区域需要在前台、有焦点且足够可见，停留后才发送可见性心跳；Windows 输入空闲超过阈值时服务端否决该观察。后端只累计间隔不超过 45 秒的心跳；关闭窗口、离开、重启期间不会整段计入。累计 300 秒仍未回应记录为 `ignore/timeout`，注意不足的事件 24 小时后中性过期。可见性是代理，不证明已读。

明确“先不用／稍后”算暂时跳过；未知、无关或归因不唯一的文本不分类。明确安静命令独立于待反馈事件生效。接受暂停同类提醒；拒绝默认只影响同类；全局静默需要明确请求。未响应与明确跳过默认不改变内容阈值，仅限时降低节奏。临时阈值偏移默认以 7 天为半衰期回归基线，忽略序列间隔 24 小时恢复；这些时间与增量是可配置的启发式，尚未验证最优。

静默截止、上次主动发言／用户活动、每日计数、同类暂停、临时偏移及时间锚点均持久化。跨午夜重置每日计数不会抹掉全局冷却。用户输入、静默或配置变更会使生成中的主动消息失效，分发前再次检查。语义判断和生成失败均保持安静。

反馈接口：`GET /api/proactive/events`、`GET /api/proactive/events/{id}`、`POST /api/proactive/events/{id}/seen`、`POST /api/proactive/events/{id}/feedback`；静默使用 `POST /api/proactive/quiet`（`duration_minutes`）与 `DELETE /api/proactive/quiet`。配置通过原有 `/api/proactive/config` 部分更新，启动与运行时共用验证。API 是本机单用户服务的一部分，事件作用域检查不是多租户鉴权。

候选层 `opportunities.py` 持久化 episode、等待时间、原始证据时间、有效期、尝试次数、租约、模型决策及投递状态。同一个未解除的问题只创建一个候选；应用提醒按应用区分，连续工作不因标题、窗口或分钟数改变而产生新提醒。实际输入空闲、持续非工作、观测缺口、应用离开及明确任务取消可解除相关问题。处理不是任意主题的语义聚类。

`OpportunityDecision` 输出 `notify / defer / store / abstain`，要求候选任务、用户收益和输入证据键；严格验证结构与证据引用。候选重试重新收集当前上下文，不保存到点必发的旧文案。当前进程缺失、快照过旧、正在输入或持续操作工作软件时先等待；工作软件输入活动仅为弱代理，尚无自动会议检测。实际生成每次限时，受每小时判断预算与单候选尝试上限约束。

`store` 发布到独立待看列表，不写聊天、不启动传输与音频、不计主动打断；该类消息没有可见超时负反馈。默认主动推送只有桌面文字；配置 `proactive_tts_enabled` 和 `proactive_wechat_enabled` 分别选择升级媒介。候选、桌面历史、事件、计数和状态在同一 SQLite 事务提交；worker 租约防止重复准备，已注册事件不会在崩溃后重新发一遍不确定的外部通知。传输已经开始的消息仍不能撤回。

反馈改用追加观察 `proactive_feedback_observations` 与逐事件效果 `proactive_learning_effects`。创建后 7 天内允许明确反馈更正超时推断或中性过期：只失活被替代贡献，新结论和效果原子提交，其他事件贡献保留。前端使用 revision 防乱序。旧版没有账本的结算效果不逆算；明确决定和取消状态不任意改判。无关的一轮对话会移除短回复的自动归因资格。

持久偏好通过 `GET /api/proactive/preferences`、`PUT /api/proactive/preferences/{topic}` 管理，不随临时偏移恢复而失效。输入活动由 `POST /api/proactive/activity` 提供限时否决。`GET /api/proactive/inbox`、`GET /api/proactive/opportunities`、`DELETE /api/proactive/opportunities/{id}` 支持查询与撤回，`GET /api/proactive/decisions` 提供原因记录。

软跟进通过 `GET/POST /api/proactive/followups` 与 `DELETE /api/proactive/followups/{id}` 管理。Agent 的 `proactive` 工具同样支持跟进和偏好，使用 ContextVar 隔离会话；后台及外部渠道不能通过该工具修改。它只承接明确请求，准点提醒继续用 cron，建议本身不授权执行工具。

语音麦克风界面与 Tencent 服务仍未联调；本轮浏览器连接隔离的真实 API／SQLite、合成活动与假模型，没有替代原生桌面及外部渠道验证。
