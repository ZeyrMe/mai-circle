# 群关系（麦麦人物标识与好感度）

自定义 QQ 群聊与私聊中的人物标识、熟人备注与动态好感度系统：支持一人多标签、其他 Bot 识别降权防互刷，以及多插件共用的群组集合与白名单管理。群聊/私聊分开统计好感与回复意愿，支持聊天指令与 WebUI 配置。

![Version](https://img.shields.io/badge/version-0.4.2-brightgreen)
![MaiBot](https://img.shields.io/badge/MaiBot-1.4.8%2B-2f81f7)
![SDK](https://img.shields.io/badge/SDK-2.23.0-0e8a16)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776ab)
![Standalone](https://img.shields.io/badge/独立运行-支持-blue)
![License](https://img.shields.io/badge/License-MIT-lightgrey)

| 项目 | 说明 |
|---|---|
| 当前版本 | `0.4.2` |
| 兼容范围 | MaiBot `1.4.8+` / SDK `2.23.0` |
| 额外依赖 | 无额外第三方依赖 |
| 问题反馈 | [GitHub Issues](https://github.com/ZeyrMe/mai-circle/issues) |

## 功能介绍

- **自定义人物标签**：在标签字典中自由设置称呼模板、基础亲疏度、说话意愿倍率与私密话题松口加成，一人可同时挂多个标签。
- **身份与好感度分层**：人物身份与动态好感度分开处理；新添加或刚重置好感度的熟人立即按标签基准生效，标记为其他 Bot 的账号不参与好感度与发言权重计算。
- **稳定的动态好感度**：采用单日对数上限与半衰期回落机制，仅随真实互动温和波动（结合自身近期回复判定群聊互动质量），群聊和私聊分开统计并各自注入对应语气。
- **全生态公共集合与权限**：维护 `@set:集合名` 供所有插件复用，同时保存仅在程序层生效、不写入提示词的管理员名单。
- **配置与命令共管**：WebUI 控制台实时展示「当前生效关系」，区分配置文件项与聊天命令项（配置文件项以 WebUI 修改为准）。

## 效果示例

- **熟人与备注生效**：标记 `老熟人` 与备注后，对话上下文会附带对应称呼与语气引导，平时回复也会略微积极。
- **其他 Bot 防互刷**：标记 `is_bot = true` 后，群内仅有 Bot 的消息批次使用 `同行Bot` 的倍率，默认 `0.5`。未贴该标签也使用相同规则，标签已删除则回退到 `0.5`。真人参与同一批消息时保留完整权重。
- **跨插件名单复用**：在公共集合建好 `观察群` 后，其他插件的生效范围填写 `@set:观察群` 即可同步生效。

## 如何使用

1. **安装插件**（无额外第三方依赖，二选一即可）：
   - 从 MaiBot WebUI 插件市场搜索 **群关系** 一键安装，或直接克隆到宿主 `plugins/` 目录并重启：
     ```bash
     cd /path/to/MaiBot/plugins
     git clone https://github.com/ZeyrMe/mai-circle.git
     ```
2. 在 WebUI 打开 **群关系** 配置页，在 **人物名单** 中添加熟人或群内其他 Bot 的账号、称呼和标签；若对方是机器人，勾选 **是其他 Bot** 并填写归属和定位。
3. 在 **公共集合** 中建立常用群集合（如 `观察群`），其余插件即可直接填写 `@set:观察群`。

## 使用前注意

- **管理员名单权限边界**：`admins` 仅在代码层校验 `/关系` 等管理命令权限，永远不会写入对话提示词；如果 `admins` 留空，聊天中的任何人都无法触发 `/关系` 管理命令。
- **与记忆系统的分工**：本插件只负责人工标定称呼、其他 Bot 过滤和好感度倍率，不会替代或修改 MaiBot 原生记忆学习。
- **与 `mai-day` 共存**：同时安装 `mai-day` 时，群聊频率调节会自动让位给 `mai-day` 统一计算，不会重复覆盖。
- MaiBot 1.4.8 需应用套件的宿主联动补丁，才能在群聊触发时使用 Bot 倍率、连续响应上限和生活台专用面板接口。纯 Bot 群聊批次默认使用 0.5 倍率，有真人参与则为 1。私聊照常记录独立好感度，不写入群聊倍率。
- 数据目录的 `relations.json` 在 `audit` 中保留最近 500 次变更，涵盖聊天命令与面板增删关系、重置好感度和设置群范围。日志保存时间、来源、操作、平台与目标。聊天命令另存实际管理员账号，面板和配置按钮只记录来源。日志不含备注、聊天正文或授权编号。

<details>
<summary>config.toml 配置示例</summary>

```toml
enabled = true

[[group_sets]]
name = "观察群"
members = ["111222333"]

[[people]]
user_id = "987654"
name = "阿云"
tags = ["老熟人"]
persona_master = true
custom_note = "经常熬夜写代码"

[[people]]
user_id = "654321"
name = "小Q"
is_bot = true
tags = ["同行Bot"]
owner_name = "阿明"
bot_role = "群管"

[affinity]
enabled = true
half_life_days = 7

[[admins]]
platform = "qq"
user_id = "987654"
```

</details>

## 配置说明

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `tags` | 内置 4 套 | 关系标签字典，可修改提示词模板、说话倍率与好感度基准 |
| `people` | `[]` | 人物名单，支持多标签和标记其他 Bot |
| `group_sets` | `[]` | 公共集合定义，成员可写 QQ 群号、`private:QQ号` 或 `user:QQ号` |
| `affinity.enabled` | `true` | 动态好感度开关，群聊与私聊分开计算 |
| `affinity.stranger_weight` | `0.85` | 未在名单内用户的默认发言倍率 |
| `admins` | `[]` | 高级设置：管理命令鉴权名单，其他插件默认继承此名单 |

## 命令与工具

| 类别 | 名称 / 格式 | 说明 |
|---|---|---|
| 管理命令 | `/关系 + <QQ号> <标签1,标签2>` | 添加或更新指定用户的人物标签 |
| 管理命令 | `/关系 bot <QQ号> <主人称呼> <角色>` | 快捷标记其他 Bot 及其归属 |
| 管理命令 | `/关系` 或 `/关系 列表` | 列出当前已登记的关系条目 |
| 管理命令 | `/关系 查看 [QQ号]` | 查看同平台账号的标签、来源和 Bot 标记，群聊中另显示回复倍率，省略账号时查看自己 |
| 管理命令 | `/关系 - <QQ号>` | 删除由聊天命令添加的记录（配置文件中的条目请在 WebUI 中修改） |
| 对话工具 | `query_circle_relation(user)` | 按称呼或账号查询未在最近上下文出现的联系人信息 |
| WebUI 控件 | `运行状态与生效范围` / `重置好感度` | 查看熟人、Bot 数量与近期好感度变化，或重置好感度进度 |

<details>
<summary>开发与自检</summary>

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r .github/requirements-ci.txt
.venv/bin/python scripts/check.py
```

</details>

## 联动与同系列插件

本插件可单独使用；与同系列插件一起安装时会自动联动：

- **全系列共享底座**：提供 `@set:集合名`、`@tag:标签名` 范围解析以及默认管理员名单继承（其余插件的 `admins` 留空时自动沿用这里的配置）。
- **搭配 `mai-profile`**：为熟人标签提供 `shy` 保密设定的追问松口加成。
- **搭配 `mai-day`**：将群聊发言频率调整让位给 `mai-day` 统一合成；并在睡醒消息回顾与延睡判定中过滤已知其他 Bot。
- **搭配 `mai-insights`**：自动过滤观察群中其他 Bot 的发言，防止无意义消息进入汇总池。

同系列插件：

- [麦设（麦麦人设扩展）](https://github.com/ZeyrMe/mai-profile) — 分栏/正文双模式人设与追问松口控制
- [群关系（麦麦人物标识与好感度）](https://github.com/ZeyrMe/mai-circle) — 人物标签、动态好感度与公共集合
- [麦记（麦麦日历与待办提醒）](https://github.com/ZeyrMe/mai-calendar) — 节假日调休自动同步、农历节气与待办提醒
- [更好的麦麦联网搜索](https://github.com/ZeyrMe/better-search) — 免配置开箱可用的多源联网搜索与正文抓取
- [麦麦见闻（资讯订阅与群聊总结）](https://github.com/ZeyrMe/mai-insights) — RSS 与观察群订阅、空闲分享与客观总结
- [麦的一天（麦麦生活日程）](https://github.com/ZeyrMe/mai-day) — 日常作息模板、夜间安静与睡醒消息回顾
