# astrbot_plugin_chat_tuning

AstrBot 群聊调优插件：让机器人在群里更像群友——把同一个人的连发消息合并成一次回应、按语义判断要不要主动接话、控制参与时机与发送节奏。

- 当前版本：**v0.7.4**
- 许可证：MIT License（见 [LICENSE](LICENSE)）
- 包名：`astrbot_plugin_chat_tuning`

## 功能

- **消息防抖**：按（会话、发送者）分桶，把同一人的连发合并成一次回应；短句多等、长句快发。多人同时 @ 时各自处理。
- **主动接话（默认关闭）**：没人叫它时，用可选的判官模型做五维打分（相关、意愿、社交、时机、延续），比阈值才开口；支持质量闸门与频率控制。
- **直接点名**：没 @ 但直接叫名字也算找它（需先在 `active_reply.aliases` 填名字）。
- **参与时机**：气口等待、冷却、最小间隔、闭嘴词、免打扰时段；可关闭时机层回退到「判定通过立刻说」。
- **话题续接**：刚说过话时，判官认为对方在接话可短期跳过冷却。
- **拟人发送**：长回复按标点拆成 2~3 条，并按字数加打字延迟；迟到回复可按需带引用。
- **管理与规则**：管理员旁白、群聊规则注入、只读试判；`/调优状态` 看运行状态。

## 环境与依赖

- AstrBot：在 **4.30.5** 上开发与验证（Python ≥ 3.12）。
- 第三方依赖：无（`requirements.txt` 为空，仅用 Python 标准库与 AstrBot API）。
- 主动接话需要一个可用的对话模型 provider；默认使用当前会话的模型，也可以单独在 `active_reply.judge_provider_id` 指定。

## 安装

1. 在 AstrBot WebUI 的插件页从 GitHub 安装：
   `https://github.com/love240227/astrbot_plugin_chat_tuning`

   或者把本仓库放到 `AstrBot/data/plugins/astrbot_plugin_chat_tuning/`（插件目录名保持 `astrbot_plugin_chat_tuning`）。
2. 重启 AstrBot（或按 AstrBot 的插件重载方式重载）。
3. 打开 WebUI → 插件 → 本插件的配置页，按下面「最小配置」调整。

> 群聊要在 AstrBot 的会话白名单里，且被 @ / 被回复 / 带唤醒词的消息走 AstrBot 正常链路；本插件处理的是「要不要主动接话」与「防抖/时机」。

## 最小配置

在 WebUI 插件配置页（对应 `_conf_schema.json`）里，建议先看这几项：

| 配置键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 插件总开关 |
| `debounce.enable` | `true` | 是否合并同一人的连发 |
| `debounce.window_ms` / `max_wait_ms` | `2500` / `8000` | 等待窗口 / 最长等待 |
| `active_reply.enable` | `false` | 打开后才会在没人叫它时尝试主动接话 |
| `active_reply.aliases` | 空 | 机器人在群里的名字（逗号分隔，如 `小助手,小鱼`）；留空 = 不识别直接点名 |
| `active_reply.judge_provider_id` | 空 | 判官单独使用的 provider id；留空用当前会话模型 |
| `active_reply.base_threshold` | `0.6` | 主动接话的基准阈值；热度、动态阈值会在此基础上调整 |
| `participation.quiet_hours` | `01:00-08:00` | 免打扰时段；留空关闭 |
| `participation.mute_words` | `闭嘴,别说了` | 让它闭嘴的词（10 分钟内静默） |
| `pacing.min_interval` / `pacing.cooldown` | `20` / `120` | 最小间隔 / 新开话头的冷却（秒） |
| `humanize.enable` | `true` | 拆条与打字延迟 |
| `group_rules.enable` / `group_rules.text` | `true` / 空 | 是否注入群规 / 群规正文 |
| `identity.enable` / `identity.admin_note` | `true` / 内置文案 | 管理员身份旁白；不要把 QQ 号写进文案 |

其余去噪、判官提示词、阈值权重、话题续接、引用回复等选项都在配置页的「高级」区域，或直接看 `_conf_schema.json`。

## 指令

| 指令 | 谁能用 | 说明 |
|---|---|---|
| `/调优状态` | 管理员 | 查看当前状态（排队桶、桶结算统计、判官在途等） |
| `/调优试判 <文本>` | 管理员 | 只读预演：这句如果进来，会不会接、为什么 |

管理员由 AstrBot 的管理员设置（`admins_id`）决定，不是本插件另配的。

## 与其他插件一起用

- 与 `memory_growth`：会把合并后的批次写成 `_chat_tuning_batch_v2`（跨插件契约 v2，逐项带 message_id / sender / text / 是否提问），供记忆插件逐条记账；不装也能单独用。
- 与 `link_parse` / `media_memory`：卡片/媒体消息有自己的处理链路，本插件默认不抢答；媒体事件不会并入已有防抖桶。

## 自检

离线自检不需要 AstrBot 运行、不连 QQ、不调模型：

```powershell
python -m pip install "astrbot==4.30.5"
python -X utf8 -B tests/selftest.py
```

当前自检：**通过 1776 项，0 失败**。CI 在 Ubuntu + Python 3.12 上跑同一份自检。

## 数据与隐私

- 运行时状态文件为 AstrBot 数据目录 `data/plugin_data/astrbot_plugin_chat_tuning/runtime.json`；不写入插件源码目录。同目录只会出现该文件、损坏时的备份 `runtime.json.bad-<时间>`，以及写盘用的临时文件 `.tmp-*.json`。
- `runtime.json` 只保存热重载接续所需的「此刻状态」：未结算的防抖窗口（正在合并的消息原文）、热度时间戳、频率闸门最后开口时间、闭嘴到期时间、话题续接窗口、最近消息上下文、判断节流与上一条消息时间。不保存完整聊天记录。
- 最近消息（`recent`）只保留最近 **30 分钟**（1800 秒）内的条目，单条原文最多 **500 字**（超出截断并以 `…` 结尾）；写入时与生成快照时都按同一口径裁剪，过期条目与空会话不写入。判断节流时间戳保留 1 小时，上一条别人的消息时间保留 30 分钟。
- 内存里的会话级账本（最近消息、消息到达时间、拦截原因等）在消息入口限频清理，同样按上述 TTL 过期删除；状态目录里上次写盘中断遗留的 `.tmp-*.json` 会在启动时清理。
- 若 `runtime.json` 由更新版本插件写入，本插件不会加载也不会覆盖它，本次运行不写盘（保留原文件供新版继续使用）；状态文件读不出来或损坏后隔离失败时同样不写盘，保留原文件待人工处理。
- 日志里的 QQ 号会按 `mask_qq` 规则打码；不要把 token、完整会话或私人聊天内容贴到 issue。
- 默认不内置任何真实账号、群号或内网地址。

## 已知限制

- 「主动接话」依赖判官模型输出质量；模型超时/故障会自动降级为不接话 / 熔断。
- `energy` 与部分旧字段已废弃，仅为兼容旧配置保留，不再参与决策。
- 详细开发记录、历史版本与算法说明见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)。

## 许可证

本项目使用 **MIT License**，详见 [LICENSE](LICENSE)。
