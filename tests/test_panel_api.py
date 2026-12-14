import pytest
from test_mai_circle.runtime import StateFile


@pytest.mark.asyncio
async def test_panel_snapshot_and_person_actions(plugin_class, tmp_path):
    plugin = plugin_class()
    plugin.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "people": [{"platform": "qq", "user_id": "1001", "name": "配置好友", "tags": ["老熟人"]}],
            "group_sets": [{"name": "观察群", "members": ["123456"]}],
        }
    )
    plugin.store = StateFile(tmp_path / "relations.json", {"schema_version": 1, "people": []})

    upserted = await plugin.api_panel_action(
        "upsert_person",
        {"platform": "qq", "user_id": "2002", "name": "运行好友", "tags": ["损友"], "custom_note": "备注"},
    )
    assert upserted["success"] is True

    blocked = await plugin.api_panel_action(
        "upsert_person",
        {"platform": "qq", "user_id": "1001", "name": "覆盖配置", "tags": ["损友"]},
    )
    assert blocked["success"] is False

    snap = await plugin.api_panel_snapshot()
    assert snap["success"] is True
    sources = {row["user_id"]: row["source"] for row in snap["data"]["people"]}
    assert sources["1001"] == "config"
    assert sources["2002"] == "runtime"
    assert len(snap["data"]["group_sets"]) == 1

    deleted = await plugin.api_panel_action("delete_person", {"platform": "qq", "user_id": "2002"})
    assert deleted["success"] is True

    reset_res = await plugin.api_panel_action("reset_affinity", {"all": True})
    assert reset_res["success"] is True

    scoped = await plugin.api_panel_action(
        "set_group_scope", {"platform": "qq", "group_id": "555666", "rule": "exclude"}
    )
    assert scoped["success"] is True
    assert await plugin.target_in_scope("qq", group_id="555666") is False
    snap2 = await plugin.api_panel_snapshot()
    assert snap2["data"]["scope_overrides"]["qq:group:555666"] == "exclude"
    audit = StateFile(plugin.store.path, {"schema_version": 1}).data["audit"]
    assert [row["action"] for row in audit] == [
        "upsert_person",
        "delete_person",
        "reset_affinity",
        "set_group_scope:exclude",
    ]
    assert "备注" not in str(audit) and all(row["source"] == "panel" for row in audit)
    assert audit[-1]["target"] == "555666"


async def test_untagged_bot_uses_same_weight_on_panel_and_message(plugin_class, tmp_path):
    plugin = plugin_class()
    plugin.set_plugin_config({})
    plugin.store = StateFile(tmp_path / "relations.json", {"schema_version": 1, "people": []})
    initial = plugin.relation_entries()
    assert initial is plugin.relation_entries()
    await plugin.api_panel_action("upsert_person", {"user_id": "bot", "is_bot": True})
    current = plugin.relation_entries()
    assert current is not initial and current is plugin.relation_entries()
    assert (await plugin.api_bot("qq", "bot"))["data"]["value"]
    message = {"platform": "qq", "message_info": {"user_info": {"user_id": "bot"}}}
    inbound = await plugin.remember(message)
    metadata = inbound["modified_kwargs"]["message"]["message_info"]["additional_config"]
    assert metadata["circle_reply_weight"] == 0.5
    plugin.frequency.errors["s"] = "读回失败"
    snapshot = (await plugin.api_panel_snapshot())["data"]
    assert snapshot["frequency_errors"] == {"s": "读回失败"}
    assert snapshot["people"][0]["group_affinity"]["weight"] == 0.5
    assert snapshot["people"][0]["private_affinity"]["weight"] == 0.5
    await plugin.api_panel_action("delete_person", {"user_id": "bot"})
    assert not (await plugin.api_bot("qq", "bot"))["data"]["value"]
    panel = [item for item in plugin.get_components() if item["name"].startswith("panel_")]
    assert len(panel) == 2 and all(item["metadata"]["public"] is False for item in panel)
