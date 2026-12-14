import importlib

from conftest import module

Affinity = importlib.import_module(module.__package__ + ".affinity").Affinity


def test_logarithmic_quality_saturation_decay_and_scope_separation():
    config = module.Config().affinity
    state = Affinity()
    key = ("qq", "u", "group")
    for i in range(15):
        state.observe(key, str(i), True, config, now=100)
    saturated = state.offset(key, config, now=100)
    for i in range(15, 300):
        state.observe(key, str(i), True, config, now=100)
    assert state.offset(key, config, now=100) == saturated
    assert abs(state.offset(key, config, now=100 + 7 * 86400) - saturated / 2) < 1e-8
    assert state.offset(("qq", "u", "private"), config, now=100) == 0
    before = state.rows[key].copy()
    state.observe(key, "299", True, config, now=100)
    assert state.rows[key] == before


async def test_multitag_weight_and_relax_exclude_other_bots():
    plugin = module.Plugin()
    plugin.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "people": [
                {"user_id": "friend", "name": "朋友", "tags": ["老熟人", "损友"]},
                {"user_id": "bot", "is_bot": True, "tags": ["老熟人"]},
            ],
        }
    )
    weight = (await plugin.api_weight("qq", ["friend"]))["data"]
    assert abs(weight["weight"] - 1.17) < 1e-8
    assert weight["relax_bonus"] > 0
    assert (await plugin.api_weight("qq", ["bot"]))["data"]["weight"] == 1
    assert (await plugin.api_weight("qq", ["bot", "friend"]))["data"] == weight


async def test_marked_bot_uses_tag_multiplier_for_message_policy():
    plugin = module.Plugin()
    plugin.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "people": [{"user_id": "bot", "is_bot": True, "tags": ["同行Bot"]}],
        }
    )
    policy = plugin.resolve_bot_message(
        {"platform": "qq", "message_info": {"user_info": {"user_id": "bot", "user_nickname": "momo"}}}
    )
    assert policy == {"is_bot": True, "reply_weight": 0.5, "display_name": "momo"}
    assert (await plugin.api_weight("qq", ["bot"]))["data"]["weight"] == 1


def test_bot_baseline_does_not_use_stranger_or_human_tag_weight():
    plugin = module.Plugin()
    plugin.set_plugin_config(
        {
            "plugin": {"config_version": "0.1.0"},
            "people": [{"user_id": "bot", "is_bot": True, "tags": ["老熟人"]}],
        }
    )
    assert plugin.weight("qq", ["bot"], include_bots=True)["weight"] == 0.5
    next(tag for tag in plugin.config.tags if tag.tag == "同行Bot").weight_multiplier = 0.65
    assert plugin.weight("qq", ["bot"], include_bots=True)["weight"] == 0.65
    plugin.config.tags = []
    assert plugin.weight("qq", ["bot"], include_bots=True)["weight"] == 0.5
    assert plugin.resolve_bot_message({"is_bot": True, "user_id": "unlisted"})["reply_weight"] == 0.5
