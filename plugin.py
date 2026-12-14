import asyncio
import contextlib
import math
import time
from typing import Any

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.config_widgets import ConfigWidget, ConfigWidgetState
from maibot_sdk.types import HookOrder, ToolParameterInfo

from .affinity import Affinity
from .config_models import Config, Person
from .ecosystem import ChatIdentity, EcosystemMixin, anchor
from .frequency_lease import FrequencyLease, peer_state
from .runtime import RecentMessages, StateFile, identity, inject, render, result, service_send


class Plugin(EcosystemMixin, MaiBotPlugin):
    config_model = Config
    config_widgets = EcosystemMixin.config_widgets + [
        ConfigWidget(id="effective_relations", kind="status", label="当前生效关系"),
        ConfigWidget(
            id="reset_affinity",
            kind="action",
            label="重置好感度",
            confirmation="将所有动态好感度恢复到初始基准？",
        ),
    ]

    def __init__(self):
        super().__init__()
        self.recent = RecentMessages()
        self.store = None
        self.affinity = Affinity()
        self.frequency_routes = {}
        self.stream_users = {}
        self.frequency = FrequencyLease()
        self.task = None
        self.last_bot = {}
        self.observed_names = {}
        self._relations = None
        self._people_config = None
        self._people_store = None

    async def on_load(self):
        self.store = StateFile(
            self.ctx.paths.data_dir / "relations.json", {"schema_version": 1, "people": []}
        )
        for row in self.store.data.get("affinity", []):
            key = (row["platform"], row["user_id"], row["scope_kind"])
            self.affinity.rows[key] = row["state"]
        await self.frequency.recover(self.ctx)
        self.task = asyncio.create_task(self.frequency_loop(), name="circle-frequency")

    async def on_unload(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        await self.restore_frequency()
        self.persist_affinity()
        if self.store:
            await self.store.flush()
        self.recent = RecentMessages()

    async def on_config_update(self, scope, config_data, version):
        self._relations = None
        if not self.config.enabled or not self.config.affinity.fallback_frequency_enabled:
            self.stream_users.clear()
            self.frequency_routes.clear()
            await self.restore_frequency()

    def relation_entries(self):
        if not self.config.enabled:
            return {}
        if (
            self._relations is not None
            and self._people_config is self.config.people
            and self._people_store is self.store
        ):
            return self._relations
        configured = {(person.platform, person.user_id): (person, "config") for person in self.config.people}
        for raw in self.store.data["people"] if self.store else []:
            person = Person.model_validate(raw)
            configured.setdefault((person.platform, person.user_id), (person, "runtime"))
        self._people_config = self.config.people
        self._people_store = self.store
        self._relations = configured
        return configured

    def people(self):
        return [person for person, _ in self.relation_entries().values()]

    def person(self, platform, user_id):
        entry = self.relation_entries().get((platform, user_id))
        return entry[0] if entry else None

    def audit(self, action, platform="", target="", *, actor="", source="panel"):
        if self.store:
            entries = self.store.data.setdefault("audit", [])
            entries.append(
                {
                    "at": time.time(),
                    "action": action,
                    "source": source,
                    "actor": actor,
                    "platform": platform,
                    "target": target,
                }
            )
            del entries[:-500]
            self.store.mark_dirty()

    async def change_relation(self, platform, user_id, person=None, *, actor=""):
        entry = self.relation_entries().get((platform, user_id))
        if entry and entry[1] == "config":
            raise ValueError("这条关系由配置管理，请在 WebUI 中修改")
        rows = self.store.data["people"]
        rows[:] = [row for row in rows if (row["platform"], row["user_id"]) != (platform, user_id)]
        if person is not None:
            rows.append(person.model_dump(mode="json"))
        self._relations = None
        action = "delete_person" if person is None else "upsert_bot" if person.is_bot else "upsert_person"
        self.audit(action, platform, user_id, actor=actor, source="command" if actor else "panel")
        # Old tombstones never mask a configured row under the current ownership rules.
        self.store.data.pop("deleted", None)
        await self.store.commit()

    def is_admin(self, platform, user_id):
        return self.config.enabled and any(
            p.platform == platform and p.user_id == user_id for p in self.config.admins
        )

    def context(self, platform, user_ids, scope_kind="group"):
        if not self.config.enabled:
            return ""
        lines = []
        for user_id in dict.fromkeys(user_ids):
            person = self.person(platform, user_id)
            if not person:
                continue
            values = person.model_dump()
            if person.is_bot:
                values["name"] = self.observed_names.get((platform, person.user_id)) or person.name
            values["master_persona_hint"] = self.config.master_persona_hint
            template = self.config.bot_template if person.is_bot else self.config.relation_template
            definitions = [tag for tag in self.config.tags if tag.tag in person.tags]
            if definitions:
                lines.extend(
                    render(tag.prompt_template, **values, tag=tag.tag).strip() for tag in definitions
                )
            else:
                lines.append(render(template, **values).strip().rstrip("；").rstrip())
            if (
                self.config.affinity.enabled
                and self.config.affinity.show_dynamic_hint
                and not person.is_bot
                and self.affinity.offset((platform, person.user_id, scope_kind), self.config.affinity) > 0
            ):
                lines.append(self.config.affinity.active_hint)
            if person.persona_master:
                lines.append(render(self.config.master_template, **values).strip())
        return "；".join(lines)

    def resolve_scope_ref(self, ref):
        data = {"groups": [], "privates": [], "users": [], "resolved": False}
        if not self.config.enabled:
            return data
        if ref.startswith("@set:"):
            collection = next((row for row in self.config.group_sets if row.name == ref[5:]), None)
            if collection is None:
                return data
            members = collection.members
        elif ref.startswith("@tag:"):
            members = [
                f"{person.platform}:user:{person.user_id}"
                for person in self.people()
                if ref[5:] in person.tags or ref[5:] == person.relation_tag
            ]
            if not members and not any(tag.tag == ref[5:] for tag in self.config.tags):
                return data
        else:
            return data
        for member in members:
            platform, kind, value = anchor(member)
            key = {"group": "groups", "private": "privates", "user": "users"}[kind]
            data[key].append(f"{platform}:{kind}:{value}")
        data["resolved"] = True
        return data

    @API("resolve_scope_ref", public=True, version="1")
    async def api_scope_ref(self, ref: str, **kwargs):
        return result(self.resolve_scope_ref(ref))

    def console_text(self):
        people = self.people()
        active = sorted(
            self.affinity.rows, key=lambda key: self.affinity.offset(key, self.config.affinity), reverse=True
        )[:5]
        names = {(person.platform, person.user_id): person.name or "已标定联系人" for person in people}
        kind_labels = {"group": "群聊", "private": "私聊"}
        top = [
            f"{names.get(key[:2], '未标记联系人')}（{kind_labels.get(key[2], key[2])}好感度 +{self.affinity.offset(key, self.config.affinity):.2f}）"
            for key in active
            if self.affinity.offset(key, self.config.affinity) > 0
        ]
        return (
            f"已登记联系人：{sum(not row.is_bot for row in people)} 位熟人 · {sum(row.is_bot for row in people)} 个其他 Bot · {len(self.config.group_sets)} 个公共集合（管理员名单不进入对话）\n"
            + (f"近期好感度升温：{'；'.join(top)}" if top else "近期好感度升温：暂无明显变化（都在基准线上）")
        )

    def bot_weight(self):
        value = next((tag.weight_multiplier for tag in self.config.tags if tag.tag == "同行Bot"), 0.5)
        return max(self.config.affinity.min_weight, min(1.0, value))

    def weight(self, platform, user_ids, scope_kind="group", *, include_bots=False):
        values = []
        for uid in dict.fromkeys(user_ids):
            person = self.person(platform, uid)
            if person and person.is_bot:
                if include_bots:
                    values.append((self.bot_weight(), 0))
                continue
            tags = [
                tag
                for tag in self.config.tags
                if person and (tag.tag in person.tags or tag.tag == person.relation_tag)
            ]
            base_weight = (
                sum(tag.weight_multiplier for tag in tags) / len(tags)
                if tags
                else self.config.affinity.stranger_weight
            )
            relax = sum(tag.privacy_relax for tag in tags) / len(tags) if tags else 0
            base = sum(tag.base_affinity for tag in tags) / len(tags) if tags else 0.5
            key = (platform, uid, scope_kind)
            offset = self.affinity.offset(key, self.config.affinity) if self.config.affinity.enabled else 0
            offset = min(1 - base, offset)
            values.append((base_weight + offset * self.config.affinity.dynamic_weight_scale, relax))
        if values:
            weight = sum(row[0] for row in values) / len(values)
            relax = sum(row[1] for row in values) / len(values)
        else:
            weight, relax = 1, 0
        return {
            "weight": max(self.config.affinity.min_weight, min(self.config.affinity.max_weight, weight)),
            "relax_bonus": relax,
        }

    @API("get_chat_weight", public=True, version="1")
    async def api_weight(self, platform="qq", user_ids=None, scope_kind="group", **kwargs):
        if scope_kind not in ("group", "private"):
            return result(error="scope_kind 应为 group / private")
        return result(
            self.weight(platform, user_ids or [], scope_kind)
            if self.config.enabled
            else {"weight": 1, "relax_bonus": 0}
        )

    async def frequency_tick(self):
        self.persist_affinity()
        if self.store:
            await self.store.flush()
        if not self.config.enabled or not self.config.affinity.fallback_frequency_enabled:
            await self.restore_frequency()
            return
        cutoff = time.time() - self.config.affinity.window_minutes * 60
        for stream, users in list(self.stream_users.items()):
            active = {uid: stamp for uid, stamp in users.items() if stamp >= cutoff}
            if active:
                self.stream_users[stream] = active
            else:
                self.stream_users.pop(stream)
                self.frequency_routes.pop(stream, None)
        for stream in (
            self.frequency.owned.keys() | self.frequency.errors.keys()
        ) - self.frequency_routes.keys():
            await self.restore_frequency(stream)

        async def coordinate(stream, chat):
            revision = self.frequency.revision_for(stream)
            if not await self.target_in_scope(chat.platform, chat.group_id, chat.user_id, stream):
                await self.restore_frequency(stream)
                return
            day = await peer_state(self.ctx, "zeyr.mai-day.get_state", stream_id=stream)
            if day is None or (day and day.get("frequency_owner", day.get("phase") != "disabled")):
                await self.restore_frequency(stream)
                return
            insights = (
                await peer_state(
                    self.ctx,
                    "zeyr.mai-insights.observation_frequency_owner",
                    stream_id=stream,
                    platform=chat.platform,
                    group_id=chat.group_id,
                )
                if chat.group_id
                else {}
            )
            if insights is None or insights.get("frequency_owner"):
                await self.restore_frequency(stream)
                return
            desired = self.weight(chat.platform, self.stream_users.get(stream, {}), chat.kind)["weight"]
            if self.config.enabled and self.config.affinity.fallback_frequency_enabled:
                await self.frequency.apply(self.ctx, stream, desired, revision=revision)

        routes = list(self.frequency_routes.items())
        for index in range(0, len(routes), 4):
            await asyncio.gather(*(coordinate(stream, chat) for stream, chat in routes[index : index + 4]))

    async def frequency_loop(self):
        await asyncio.sleep(3)
        while True:
            try:
                await self.frequency_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("关系频率协调失败，下轮重试")
            await asyncio.sleep(self.config.affinity.tick_seconds)

    def persist_affinity(self):
        if self.store:
            rows = [
                {"platform": key[0], "user_id": key[1], "scope_kind": key[2], "state": row}
                for key, row in self.affinity.rows.items()
            ]
            if rows != self.store.data.get("affinity", []):
                self.store.data["affinity"] = rows
                self.store.mark_dirty()

    def resolve_bot_message(self, message):
        chat = ChatIdentity.from_message(message)
        person = self.person(chat.platform, chat.user_id)
        known = bool((message or {}).get("is_bot") or (person and person.is_bot))
        nickname = ""
        if message:
            info = message.get("message_info") or {}
            user = info.get("user_info") or {}
            nickname = str(user.get("user_cardname") or user.get("user_nickname") or "").strip()
        if known and nickname:
            self.observed_names[(chat.platform, chat.user_id)] = nickname[:80]
        return {
            "is_bot": known,
            "reply_weight": self.bot_weight() if known else 1.0,
            "display_name": nickname,
        }

    async def restore_frequency(self, only=None):
        return await self.frequency.release(self.ctx, only)

    @API("yield_frequency", public=True, version="1")
    async def api_yield_frequency(self, stream_id: str):
        if not stream_id:
            return result(error="需要会话标识")
        return result({"released": await self.restore_frequency(stream_id)})

    async def get_config_widget_state(self):
        lines = [
            f"{person.platform} · {person.name or person.user_id}（{'配置' if source == 'config' else '命令'}）"
            for person, source in self.relation_entries().values()
        ]
        return {
            **await super().get_config_widget_state(),
            "reset_affinity": ConfigWidgetState(),
            "effective_relations": ConfigWidgetState(text="\n".join(lines)[:2000] or "暂无生效关系"),
        }

    async def on_config_widget_action(self, action_id):
        if action_id == "reset_affinity":
            self.affinity = Affinity()
            self.persist_affinity()
            self.audit("reset_affinity", target="*", source="widget")
            if self.store:
                await self.store.flush()
            return
        await super().on_config_widget_action(action_id)

    @API("is_bot", public=True, version="1")
    async def api_bot(self, platform: str, user_id: str, **kwargs):
        person = self.person(platform, user_id)
        return result({"value": bool(person and person.is_bot)})

    @API("is_admin", public=True, version="1")
    async def api_admin(self, platform: str, user_id: str, **kwargs):
        return result({"value": self.is_admin(platform, user_id)})

    @API("filter_humans", public=True, version="1")
    async def api_humans(self, messages: list[dict], **kwargs):
        humans = []
        for message in messages:
            person = self.person(*identity(message)[:2])
            if not person or not person.is_bot:
                humans.append(message)
        return result({"messages": humans})

    @API("get_mentions_context", public=True, version="1")
    async def api_context(self, user_ids: list[str], platform: str = "qq", **kwargs):
        return result({"context": self.context(platform, user_ids, kwargs.get("scope_kind", "group"))})

    @Tool(
        "query_circle_relation",
        description="查询人物称呼、关系标签或是否为其他 Bot。",
        parameters=[ToolParameterInfo(name="user", description="人物称呼或平台用户标识")],
        visibility="visible",
    )
    async def query_relation(self, user: str, platform: str = "qq", **kwargs):
        if not await self.in_scope(**kwargs):
            return result(error="当前会话不在插件生效范围")
        ids = [p.user_id for p in self.people() if p.platform == platform and user in (p.user_id, p.name)]
        return result({"context": self.context(platform, ids)})

    @Command("relation", pattern=r"^/关系\s*\+\s*(?P<user>\S+)\s+(?P<tag>.+)$")
    async def relation(self, message=None, matched_groups=None, stream_id="", **kwargs):
        if not await self.in_scope(message, stream_id=stream_id):
            return False, "当前会话不在插件生效范围", 1
        platform, user, _, _ = identity(message or {})
        if not self.is_admin(platform, user):
            return False, "需要管理员权限", 1
        try:
            groups = matched_groups or {}
            person = Person(
                platform=platform,
                user_id=groups["user"],
                name=groups["user"],
                relation_tag=groups["tag"],
                tags=[tag.strip() for tag in groups["tag"].split(",") if tag.strip()],
            )
            if not person.user_id:
                raise ValueError("缺少 user_id")
            await self.change_relation(platform, person.user_id, person, actor=user)
        except (ValueError, KeyError) as exc:
            return False, str(exc), 1
        await service_send(
            self.ctx,
            "关系已记录",
            stream_id,
        )
        return True, "关系已记录", 2

    @Command("relation_list", pattern=r"^/关系\s*(?:列表)?$")
    async def relation_list(self, message=None, stream_id="", **kwargs):
        platform, uid, _, _ = identity(message or {})
        if not await self.in_scope(message, stream_id=stream_id) or not self.is_admin(platform, uid):
            return False, "需要管理员权限及有效范围", 1
        text = (
            "\n".join(
                f"{person.user_id} {person.name} {','.join(person.tags) or person.relation_tag}"
                for person in self.people()
                if person.platform == platform
            )
            or "暂无人工关系"
        )
        await service_send(self.ctx, text, stream_id)
        return True, text, 2

    @Command("relation_view", pattern=r"^/关系\s*查看(?:\s+(?P<user>\S+))?\s*$")
    async def relation_view(self, message=None, matched_groups=None, stream_id="", **kwargs):
        platform, actor, group_id, _ = identity(message or {})
        if not await self.in_scope(message, stream_id=stream_id) or not self.is_admin(platform, actor):
            return False, "需要管理员权限及有效范围", 1
        user_id = str((matched_groups or {}).get("user") or actor)
        entry = self.relation_entries().get((platform, user_id))
        if not entry:
            text = "未登记该账号的关系"
        else:
            person, source = entry
            tags = ",".join(person.tags) or person.relation_tag or "无标签"
            frequency = "私聊不调整群聊回复倍率"
            if group_id:
                weight = self.weight(platform, [user_id], "group", include_bots=True)["weight"]
                frequency = f"群聊回复倍率 ×{weight:.2f}"
            text = (
                f"{person.name or user_id}（{user_id}） · {'Bot' if person.is_bot else '好友'} · {tags}\n"
                f"来源：{'配置' if source == 'config' else '运行记录'} · {frequency}"
            )
        await service_send(self.ctx, text, stream_id)
        return True, text, 2

    @Command("relation_delete", pattern=r"^/关系\s*-\s*(?P<user>\S+)$")
    async def relation_delete(self, message=None, matched_groups=None, stream_id="", **kwargs):
        platform, uid, _, _ = identity(message or {})
        if not await self.in_scope(message, stream_id=stream_id) or not self.is_admin(platform, uid):
            return False, "需要管理员权限及有效范围", 1
        user = str((matched_groups or {}).get("user") or "")
        if not user:
            return False, "需要人物标识", 1
        try:
            await self.change_relation(platform, user, actor=uid)
        except ValueError as exc:
            return False, str(exc), 1
        await service_send(self.ctx, "关系已删除", stream_id)
        return True, "关系已删除", 2

    @Command("relation_bot", pattern=r"^/关系\s+bot\s+(?P<user>\S+)\s+(?P<owner>\S+)\s+(?P<role>.+)$")
    async def relation_bot(self, message=None, matched_groups=None, stream_id="", **kwargs):
        platform, uid, _, _ = identity(message or {})
        if not await self.in_scope(message, stream_id=stream_id) or not self.is_admin(platform, uid):
            return False, "需要管理员权限及有效范围", 1
        groups = matched_groups or {}
        if not all(groups.get(key) for key in ("user", "owner", "role")):
            return False, "需要同行标识、归属称呼和角色", 1
        person = Person(
            platform=platform,
            user_id=groups["user"],
            name=groups["user"],
            is_bot=True,
            owner_name=groups["owner"],
            bot_role=groups["role"],
            tags=["同行Bot"],
        )
        try:
            await self.change_relation(platform, person.user_id, person, actor=uid)
        except ValueError as exc:
            return False, str(exc), 1
        await service_send(self.ctx, "同行归属已记录", stream_id)
        return True, "同行归属已记录", 2

    @HookHandler("chat.receive.after_process")
    async def remember(self, message=None, **kwargs):
        if self.config.enabled and await self.in_scope(message, **kwargs):
            self.recent.add(message or {})
            chat = ChatIdentity.from_message(message)
            user = ((message or {}).get("message_info") or {}).get("user_info") or {}
            nickname = str(user.get("user_cardname") or user.get("user_nickname") or "").strip()
            if nickname:
                self.observed_names[(chat.platform, chat.user_id)] = nickname[:80]
                if len(self.observed_names) > 1024:
                    self.observed_names.pop(next(iter(self.observed_names)))
            text = str((message or {}).get("processed_plain_text") or "").strip()
            identity_policy = self.resolve_bot_message(message)
            known_bot = identity_policy["is_bot"]
            if known_bot:
                updated = dict(message or {})
                info = {**updated.get("message_info", {})}
                info["additional_config"] = {
                    **(info.get("additional_config") or {}),
                    "circle_is_bot": True,
                    "circle_reply_weight": identity_policy["reply_weight"],
                }
                updated["message_info"] = info
                return {"action": "continue", "modified_kwargs": {**kwargs, "message": updated}}
            if (
                chat.stream_id
                and chat.user_id
                and chat.group_id
                and self.config.affinity.fallback_frequency_enabled
            ):
                self.frequency_routes[chat.stream_id] = chat
                users = self.stream_users.setdefault(chat.stream_id, {})
                users[chat.user_id] = time.time()
                while len(self.frequency_routes) > self.config.scope.max_tracked_streams:
                    oldest = next(iter(self.frequency_routes))
                    self.frequency_routes.pop(oldest)
                    self.stream_users.pop(oldest, None)
            if chat.stream_id and chat.user_id:
                # Private turns, mentions and follow-ups to our recent messages count.
                quality = len(text) >= self.config.affinity.min_text_chars and (
                    chat.kind == "private"
                    or time.monotonic() - self.last_bot.get(chat.stream_id, -math.inf)
                    <= self.config.affinity.window_minutes * 60
                    or bool((message or {}).get("is_mentioned") or (message or {}).get("is_at"))
                )
                if self.config.affinity.enabled and quality:
                    self.affinity.observe(
                        (chat.platform, chat.user_id, chat.kind),
                        str((message or {}).get("message_id") or ""),
                        quality,
                        self.config.affinity,
                    )
        return {"action": "continue"}

    @HookHandler("send_service.after_send")
    async def after_send(self, message=None, sent=False, **kwargs):
        if (((message or {}).get("message_info") or {}).get("additional_config") or {}).get("service_output"):
            return {"action": "continue"}
        if sent and message and (stream := identity(message)[3]):
            self.last_bot[stream] = time.monotonic()
            self.last_bot = dict(list(self.last_bot.items())[-self.config.scope.max_tracked_streams :])
        return {"action": "continue"}

    def hint(self, kwargs: dict[str, Any]):
        messages = self.recent.matched(kwargs)
        by_platform = {}
        for message in messages:
            platform, uid, group, _ = identity(message)
            key = (platform, "group" if group else "private")
            by_platform.setdefault(key, set()).add(uid)
            for component in (
                message.get("raw_message", []) if isinstance(message.get("raw_message"), list) else []
            ):
                if component.get("type") in ("at", "mention"):
                    data = component.get("data") or {}
                    by_platform[key].add(
                        str(data.get("target_user_id") or data.get("user_id", ""))
                        if isinstance(data, dict)
                        else str(data)
                    )
        return "；".join(self.context(platform, ids, kind) for (platform, kind), ids in by_platform.items())

    @HookHandler("maisaka.planner.before_request", order=HookOrder.EARLY)
    async def planner(self, **kwargs):
        if not await self.in_scope(**kwargs):
            return {"action": "continue"}
        return inject(kwargs, "mai-circle", self.hint(kwargs), self.config.hint_chars)

    @HookHandler("maisaka.replyer.before_request", order=HookOrder.EARLY)
    async def replyer(self, **kwargs):
        if kwargs.get("request_type") == "plugin.replyer":
            return {"action": "continue"}
        if not await self.in_scope(**kwargs):
            return {"action": "continue"}
        return inject(kwargs, "mai-circle", self.hint(kwargs), self.config.hint_chars)

    @API("panel_snapshot", public=False, version="1")
    async def api_panel_snapshot(self, **kwargs):
        entries = self.relation_entries()
        tag_defs = {row.tag: row for row in self.config.tags}
        now_ts = time.time()
        people_out = []
        known_keys = set()

        def affinity_track(platform: str, user_id: str, scope_kind: str, tags_list: list[str], is_bot: bool):
            matched_tags = [tag_defs[t] for t in tags_list if t in tag_defs]
            base = sum(t.base_affinity for t in matched_tags) / len(matched_tags) if matched_tags else 0.5
            offset = (
                self.affinity.offset((platform, user_id, scope_kind), self.config.affinity, now_ts)
                if self.config.affinity.enabled and not is_bot
                else 0.0
            )
            offset = min(1.0 - base, offset)
            weight_val = self.weight(platform, [user_id], scope_kind, include_bots=True)["weight"]
            return {
                "base": round(base, 3),
                "offset": round(offset, 3),
                "weight": round(weight_val, 3),
            }

        for (platform, uid), (person, source) in entries.items():
            known_keys.add((platform, uid))
            person_tags = list(person.tags) or ([person.relation_tag] if person.relation_tag else [])
            people_out.append(
                {
                    "platform": platform,
                    "user_id": uid,
                    "name": person.name or uid,
                    "tags": person_tags,
                    "custom_note": person.custom_note,
                    "is_bot": bool(person.is_bot),
                    "owner_name": person.owner_name,
                    "bot_role": person.bot_role,
                    "persona_master": bool(person.persona_master),
                    "is_admin": self.is_admin(platform, uid),
                    "source": source,
                    "group_affinity": affinity_track(
                        platform, uid, "group", person_tags, bool(person.is_bot)
                    ),
                    "private_affinity": affinity_track(
                        platform, uid, "private", person_tags, bool(person.is_bot)
                    ),
                }
            )

        extra_keys = []
        for platform, uid, _kind in self.affinity.rows:
            if (platform, uid) not in known_keys and (platform, uid) not in extra_keys:
                extra_keys.append((platform, uid))
        extra_keys.sort(
            key=lambda k: max(
                abs(self.affinity.offset((k[0], k[1], "group"), self.config.affinity, now_ts)),
                abs(self.affinity.offset((k[0], k[1], "private"), self.config.affinity, now_ts)),
            ),
            reverse=True,
        )
        for platform, uid in extra_keys[:30]:
            people_out.append(
                {
                    "platform": platform,
                    "user_id": uid,
                    "name": uid,
                    "tags": [],
                    "custom_note": "",
                    "is_bot": False,
                    "owner_name": "",
                    "bot_role": "",
                    "persona_master": False,
                    "is_admin": self.is_admin(platform, uid),
                    "source": "affinity_only",
                    "group_affinity": affinity_track(platform, uid, "group", [], False),
                    "private_affinity": affinity_track(platform, uid, "private", [], False),
                }
            )

        return result(
            {
                "enabled": bool(self.config.enabled),
                "affinity_enabled": bool(self.config.affinity.enabled),
                "frequency_errors": dict(self.frequency.errors),
                "scope_summary": self.config.scope.model_dump(),
                "scope_overrides": self.effective_scope_overrides(),
                "people": people_out,
                "tags": [
                    {
                        "tag": t.tag,
                        "base_affinity": t.base_affinity,
                        "weight_multiplier": t.weight_multiplier,
                        "privacy_relax": t.privacy_relax,
                    }
                    for t in self.config.tags
                ],
                "group_sets": [{"name": s.name, "members": list(s.members)} for s in self.config.group_sets],
                "frequency_owned": [
                    {
                        "stream_id": stream,
                        "original": float(val[0]),
                        "current": float(val[1]),
                        "group_id": (
                            self.frequency_routes[stream].group_id if stream in self.frequency_routes else ""
                        ),
                    }
                    for stream, val in self.frequency.owned.items()
                ],
            }
        )

    @API("panel_action", public=False, version="1")
    async def api_panel_action(self, action: str, payload: dict | None = None, **kwargs):
        if not self.store:
            return result(error="群关系存储尚未就绪")
        data = dict(payload or {})
        try:
            if action == "upsert_person":
                platform = str(data.get("platform") or "qq").strip() or "qq"
                user_id = str(data.get("user_id") or "").strip()
                if not user_id:
                    raise ValueError("用户账号 user_id 不能为空")
                raw_tags = data.get("tags") or []
                tags = [str(t).strip() for t in raw_tags if str(t).strip()]
                person = Person(
                    platform=platform,
                    user_id=user_id,
                    name=str(data.get("name") or user_id).strip(),
                    tags=tags,
                    relation_tag=tags[0] if tags else "",
                    custom_note=str(data.get("custom_note") or "").strip(),
                    is_bot=bool(data.get("is_bot", False)),
                    owner_name=str(data.get("owner_name") or "").strip(),
                    bot_role=str(data.get("bot_role") or "").strip(),
                    persona_master=bool(data.get("persona_master", False)),
                )
                await self.change_relation(platform, user_id, person)
                return result({"saved": True, "user_id": user_id})
            if action == "delete_person":
                platform = str(data.get("platform") or "qq").strip() or "qq"
                user_id = str(data.get("user_id") or "").strip()
                if not user_id:
                    raise ValueError("用户账号 user_id 不能为空")
                await self.change_relation(platform, user_id, None)
                return result({"deleted": True, "user_id": user_id})
            if action == "reset_affinity":
                if data.get("all"):
                    self.affinity = Affinity()
                    self.audit(action, target="*")
                else:
                    platform = str(data.get("platform") or "qq").strip() or "qq"
                    user_id = str(data.get("user_id") or "").strip()
                    if not user_id:
                        raise ValueError("需要指定 user_id 或 all=true")
                    for scope_kind in ("group", "private"):
                        self.affinity.rows.pop((platform, user_id, scope_kind), None)
                    self.audit(action, platform, user_id)
                self.persist_affinity()
                await self.store.commit()
                return result({"reset": True})
            if action == "set_group_scope":
                platform = str(data.get("platform") or "qq").strip() or "qq"
                group_id = str(data.get("group_id") or "").strip()
                rule = str(data.get("rule") or "inherit").strip()
                overrides = self.set_group_scope_override(platform, group_id, rule)
                self.audit(f"{action}:{rule}", platform, group_id)
                await self.store.commit()
                return result({"scope_overrides": overrides})
            return result(error=f"未知操作: {action}")
        except (TypeError, ValueError) as exc:
            return result(error=str(exc))


def create_plugin():
    return Plugin()
