import asyncio
import time
from types import SimpleNamespace

from conftest import module


def make(**config):
    plugin = module.Plugin()
    plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, **config})
    return plugin


async def test_admin_identity_and_conversation_persona_are_independent():
    plugin = make(
        admins=[{"platform": "qq", "user_id": "SECRET_ADMIN"}],
        people=[{"platform": "qq", "user_id": "friend", "name": "朋友", "persona_master": True}],
    )
    assert (await plugin.api_admin("qq", "SECRET_ADMIN"))["data"]["value"]
    assert not (await plugin.api_admin("other", "SECRET_ADMIN"))["data"]["value"]
    assert not (await plugin.api_admin("qq", "friend"))["data"]["value"]
    text = plugin.context("qq", ["SECRET_ADMIN", "friend"])
    assert "SECRET_ADMIN" not in text
    assert "最铁的老熟人" in text


async def test_bot_filter_keeps_unknown_humans_and_separates_platforms():
    plugin = make(people=[{"platform": "qq", "user_id": "bot", "is_bot": True}])
    messages = [
        {"platform": platform, "message_info": {"user_info": {"user_id": user}}}
        for platform, user in [("qq", "bot"), ("qq", "human"), ("other", "bot")]
    ]
    data = (await plugin.api_humans(messages))["data"]["messages"]
    assert data == messages[1:]


async def test_disabled_does_not_claim_admin_or_inject():
    plugin = make(enabled=False, admins=[{"platform": "qq", "user_id": "admin"}])
    assert not plugin.is_admin("qq", "admin")
    assert plugin.context("qq", ["admin"]) == ""


def test_disabling_affinity_suppresses_hints_from_old_state():
    plugin = make(people=[{"user_id": "friend", "name": "朋友"}])
    plugin.config.affinity.show_dynamic_hint = True
    plugin.affinity.rows[("qq", "friend", "group")] = {"offset": 0.8, "at": time.time()}
    plugin.config.affinity.enabled = True
    assert plugin.config.affinity.active_hint in plugin.context("qq", ["friend"])
    plugin.config.affinity.enabled = False
    assert plugin.config.affinity.active_hint not in plugin.context("qq", ["friend"])


def test_relations_persist_separately_from_config(tmp_path):
    store = module.StateFile(tmp_path / "relations.json", {"schema_version": 1, "people": []})
    plugin = make()
    plugin.store = store
    store.data["people"].append({"platform": "qq", "user_id": "a", "name": "朋友", "relation_tag": "同学"})
    store.save()
    reloaded = make()
    reloaded.store = module.StateFile(store.path, {"schema_version": 1, "people": []})
    assert "同学" in reloaded.context("qq", ["a"])


async def test_runtime_relation_cannot_shadow_config_and_widget_shows_source(tmp_path):
    plugin = make(people=[{"user_id": "friend", "name": "配置好友"}])
    plugin.store = module.StateFile(tmp_path / "relations.json", {"schema_version": 1, "people": []})
    state = await plugin.get_config_widget_state()
    assert "配置" in state["effective_relations"].text
    try:
        await plugin.change_relation("qq", "friend")
    except ValueError as exc:
        assert "配置管理" in str(exc)
    else:
        raise AssertionError("配置所有者必须保留配置修改权")
    plugin.store.data["people"].append({"platform": "qq", "user_id": "runtime", "name": "命令好友"})
    plugin.store.data["deleted"] = ["qq:runtime"]
    await plugin.change_relation("qq", "runtime")
    assert plugin.store.data["people"] == []
    assert "deleted" not in plugin.store.data


async def test_relation_confirmation_authorizes_only_exact_service_output(tmp_path):
    from unittest.mock import AsyncMock

    plugin = make(admins=[{"user_id": "admin"}])
    plugin.store = module.StateFile(tmp_path / "relations.json", {"schema_version": 1, "people": []})
    api = SimpleNamespace(
        get=AsyncMock(return_value=True),
        call=AsyncMock(return_value={"schema_version": 1, "success": True, "data": {"value": True}}),
    )
    plugin._set_context(SimpleNamespace(api=api, send=SimpleNamespace(text=AsyncMock(return_value=True))))
    response = await plugin.relation(
        message={"platform": "qq", "message_info": {"user_info": {"user_id": "admin"}}},
        matched_groups={"user": "friend", "tag": "朋友"},
        stream_id="s",
    )
    assert response[0]
    assert plugin.store.data["audit"][0]["actor"] == "admin"
    assert plugin.store.data["audit"][0]["source"] == "command"
    assert [call.args[0] for call in api.call.await_args_list] == [
        "zeyr.mai-day.authorize_service_send",
        "zeyr.mai-day.revoke_service_send",
    ]
    assert api.call.await_args_list[0].kwargs == {
        "version": "1",
        "stream_id": "s",
        "text": "关系已记录",
        "kind": "text",
    }


async def test_public_sets_tags_and_local_scope_never_call_optional_apis():
    plugin = make(
        people=[{"user_id": "person", "tags": ["朋友", "同好"]}],
        group_sets=[{"name": "常去", "members": ["group:room", "telegram:private:friend"]}],
        scope={"mode": "whitelist", "groups": ["@set:常去"], "users": ["@tag:同好"]},
    )
    assert plugin.resolve_scope_ref("@set:常去") == {
        "groups": ["qq:group:room"],
        "privates": ["telegram:private:friend"],
        "users": [],
        "resolved": True,
    }
    assert plugin.resolve_scope_ref("@tag:朋友")["users"] == ["qq:user:person"]
    assert await plugin.in_scope(
        message={
            "platform": "qq",
            "message_info": {
                "group_info": {"group_id": "room"},
                "user_info": {"user_id": "stranger"},
            },
        }
    )
    assert (await plugin.api_scope_ref("@set:不存在"))["data"] == {
        "groups": [],
        "privates": [],
        "users": [],
        "resolved": False,
    }
    plugin.config.enabled = False
    assert not plugin.resolve_scope_ref("@set:常去")["groups"]


def test_tagged_bot_context_does_not_repeat_fallback_template():
    plugin = make(
        people=[{"user_id": "bot", "name": "同行", "is_bot": True, "tags": ["同行Bot"]}],
        tags=[{"tag": "同行Bot", "prompt_template": "{name}是同行Bot"}],
    )
    assert plugin.context("qq", ["bot"]) == "同行是同行Bot"
    plugin.config.people[0].tags = []
    assert not plugin.context("qq", ["bot"]).endswith("；")


async def test_service_reply_skips_relationship_context():
    assert await make().replyer(request_type="plugin.replyer") == {"action": "continue"}


async def test_relation_view_requires_admin_and_shows_only_current_platform():
    from unittest.mock import AsyncMock

    plugin = make(
        admins=[{"user_id": "admin"}],
        people=[
            {"user_id": "bot", "is_bot": True, "name": "同行", "custom_note": "机密备注"},
            {"platform": "other", "user_id": "bot", "name": "另一个平台"},
        ],
    )
    send = AsyncMock(return_value=True)
    plugin._set_context(
        SimpleNamespace(
            api=SimpleNamespace(get=AsyncMock(return_value=None)), send=SimpleNamespace(text=send)
        )
    )
    user = {"platform": "qq", "message_info": {"user_info": {"user_id": "guest"}}}
    admin = {"platform": "qq", "message_info": {"user_info": {"user_id": "admin"}}}
    assert not (await plugin.relation_view(user, {"user": "bot"}, "s"))[0]
    send.assert_not_awaited()
    success, text, _ = await plugin.relation_view(admin, {"user": "bot"}, "s")
    assert success and "同行" in text and "私聊不调整" in text and "×" not in text
    assert "机密备注" not in text and "另一个平台" not in text
    assert send.await_args.args == (text, "s")
    assert "未登记" in (await plugin.relation_view(admin, {}, "s"))[1]
    admin["message_info"]["group_info"] = {"group_id": "room"}
    success, text, _ = await plugin.relation_view(admin, {"user": "bot"}, "group-stream")
    assert success and "群聊回复倍率 ×0.50" in text
    assert send.await_args.args == (text, "group-stream")


async def test_index_refreshes_on_reconfiguration_and_audit_is_bounded(tmp_path):
    plugin = make(people=[{"user_id": "u", "name": "旧称呼"}])
    plugin.store = module.StateFile(tmp_path / "relations.json", {"schema_version": 1, "people": []})
    assert "旧称呼" in plugin.context("qq", ["u"])
    plugin.set_plugin_config(
        {"plugin": {"config_version": "0.1.0"}, "people": [{"user_id": "u", "name": "新称呼"}]}
    )
    assert "新称呼" in plugin.context("qq", ["u"])
    for index in range(520):
        plugin.audit("reset_affinity", "qq", str(index))
    await plugin.on_config_widget_action("reset_affinity")
    audit = module.StateFile(plugin.store.path, {"schema_version": 1}).data["audit"]
    assert len(audit) == 500 and audit[0]["target"] == "21" and audit[-1]["source"] == "widget"


async def test_private_and_stale_routes_do_not_change_frequency():
    plugin = make()
    plugin._set_context(object())
    message = {
        "platform": "qq",
        "message_id": "m",
        "stream_id": "p",
        "message_info": {"user_info": {"user_id": "u"}},
        "processed_plain_text": "私聊测试消息",
    }
    await plugin.remember(message)
    assert not plugin.frequency_routes and ("qq", "u", "private") in plugin.affinity.rows
    plugin.frequency_routes["g"] = module.ChatIdentity("qq", "u", "group", "g")
    plugin.stream_users["g"] = {"u": 1}
    await plugin.frequency_tick()
    assert not plugin.frequency_routes and not plugin.stream_users
    group = {
        **message,
        "stream_id": "g",
        "message_info": {**message["message_info"], "group_info": {"group_id": "group"}},
    }
    await plugin.remember(group)
    assert "g" in plugin.stream_users
    plugin.config.affinity.fallback_frequency_enabled = False
    await plugin.on_config_update("plugin", {}, "1")
    await plugin.remember(group)
    assert not plugin.frequency_routes and not plugin.stream_users


async def test_frequency_coordination_is_independent_and_clears_stale_errors():
    plugin = make()
    ready = asyncio.Event()
    values = {"slow": 1.0, "fast": 1.0}

    async def read(stream):
        if stream == "slow":
            await ready.wait()
        return values[stream]

    async def write(stream, value):
        values[stream] = value
        if stream == "fast":
            ready.set()
        return True

    plugin._set_context(SimpleNamespace(frequency=SimpleNamespace(get_adjust=read, set_adjust=write)))
    plugin.frequency.failed("expired", "unavailable")
    for stream in values:
        plugin.frequency_routes[stream] = module.ChatIdentity("qq", "u", "group", stream)
        plugin.stream_users[stream] = {"u": time.time()}
    await plugin.frequency_tick()
    assert all(value == plugin.config.affinity.stranger_weight for value in values.values())
    assert not plugin.frequency.errors
