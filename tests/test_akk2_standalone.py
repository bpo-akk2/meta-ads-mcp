"""AKK2 standalone mode: token routing across system users, ACTIVE guard, ads from posts."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from meta_ads_mcp.core import tokens
from meta_ads_mcp.core.accounts import get_ad_accounts, get_accessible_assets
from meta_ads_mcp.core.campaigns import create_campaign, update_campaign
from meta_ads_mcp.core.adsets import update_adset
from meta_ads_mcp.core.post_ads import (
    create_ad_from_fb_post, create_ad_from_ig_post, copy_adset, get_campaign_structure, _to_unix,
)

T1, T2 = "token_bm1", "token_bm2"
ACC_OWN, ACC_SHARED, ACC_BM2 = "111", "222", "333"
PAGE_BM1, PAGE_BM2 = "9001", "9002"

ASSETS = {
    T1: {"accounts": [ACC_OWN, ACC_SHARED], "pages": [PAGE_BM1], "objects": {"5001"}},
    T2: {"accounts": [ACC_SHARED, ACC_BM2], "pages": [PAGE_BM2], "objects": {"6001"}},
}
DENIED = {"error": {"message": "HTTP Error: 400", "details": {"error": {
    "message": "Unsupported get request. Object does not exist or missing permissions",
    "code": 100, "error_subcode": 33}}}}


def _load(raw):
    data = json.loads(raw)
    if set(data) == {"data"} and isinstance(data["data"], str):
        data = json.loads(data["data"])
    return data


class FakeMeta:
    """Stand-in for make_api_request that knows which token reaches which asset."""

    def __init__(self):
        self.calls = []

    async def __call__(self, endpoint, access_token, params=None, method="GET"):
        self.calls.append((endpoint, access_token, dict(params or {}), method))
        own = ASSETS.get(access_token)
        if own is None:
            return {"error": {"message": "bad token"}}
        if endpoint == "me/adaccounts":
            return {"data": [{"id": f"act_{a}", "account_id": a, "name": f"Account {a}",
                              "currency": "PLN", "amount_spent": "100", "balance": "0"} for a in own["accounts"]]}
        if endpoint == "me/accounts":
            return {"data": [{"id": p, "name": f"Page {p}"} for p in own["pages"]]}
        if endpoint == "me":
            return {"id": "su_1", "name": "System user"}
        if method == "GET" and endpoint.isdigit():
            if endpoint in own["objects"]:
                return {"id": endpoint, "account_id": own["accounts"][-1], "campaign_id": "77"}
            return DENIED
        if method == "POST" and endpoint.endswith("/adcreatives"):
            return {"id": "cr_1"}
        if method == "POST" and endpoint.endswith("/ads"):
            return {"id": "ad_1"}
        if method == "POST" and endpoint.endswith("/campaigns"):
            return {"id": "camp_1"}
        if method == "POST" and endpoint.endswith("/copies"):
            return {"copied_adset_id": "6002"}
        if method == "POST":
            return {"success": True}
        return {"data": []}

    def tokens_for(self, suffix, method=None):
        return [c[1] for c in self.calls if c[0].endswith(suffix) and (method is None or c[3] == method)]


@pytest.fixture
def meta(monkeypatch):
    tokens.reset()
    monkeypatch.setenv("META_ACCESS_TOKEN_2", T2)
    monkeypatch.setenv("META_ACCESS_TOKEN_LABEL", "AKK2")
    monkeypatch.setenv("META_ACCESS_TOKEN_2_LABEL", "AKK2 v2")
    monkeypatch.delenv("META_ADS_BLOCK_ACTIVE", raising=False)
    fake = FakeMeta()
    with patch("meta_ads_mcp.core.api.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.accounts.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.campaigns.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.adsets.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.ads.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.pages.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.post_ads.make_api_request", new=fake), \
         patch("meta_ads_mcp.core.auth.get_current_access_token", new=AsyncMock(return_value=T1)):
        yield fake
    tokens.reset()


# --- routing -------------------------------------------------------------

@pytest.mark.asyncio
async def test_no_extra_token_means_no_routing(monkeypatch):
    tokens.reset()
    monkeypatch.delenv("META_ACCESS_TOKEN_2", raising=False)
    assert not tokens.multi_token()
    assert await tokens.route(T1, {"account_id": "act_333"}) == T1


@pytest.mark.asyncio
async def test_account_only_in_second_bm_routes_to_second_token(meta):
    assert await tokens.route(T1, {"account_id": f"act_{ACC_BM2}"}) == T2
    assert await tokens.route(T1, {"account_id": ACC_OWN}) == T1


@pytest.mark.asyncio
async def test_shared_account_stays_on_primary_until_a_page_decides(meta):
    assert await tokens.route(T1, {"account_id": f"act_{ACC_SHARED}"}) == T1
    assert await tokens.route(T1, {"account_id": f"act_{ACC_SHARED}", "page_id": PAGE_BM2}) == T2
    assert await tokens.route(T1, {"account_id": f"act_{ACC_SHARED}", "promoted_object": {"page_id": PAGE_BM2}}) == T2
    assert await tokens.route(T1, {"account_id": f"act_{ACC_SHARED}", "post_id": f"{PAGE_BM2}_123"}) == T2


@pytest.mark.asyncio
async def test_object_ids_are_probed_and_cached(meta):
    assert await tokens.route(T1, {"adset_id": "6001"}) == T2
    probes = len([c for c in meta.calls if c[0] == "6001"])
    assert await tokens.route(T1, {"adset_id": "6001"}) == T2
    assert len([c for c in meta.calls if c[0] == "6001"]) == probes  # served from cache
    assert await tokens.route(T1, {"campaign_id": "5001"}) == T1


@pytest.mark.asyncio
async def test_insights_object_id_with_act_prefix_uses_the_index(meta):
    assert await tokens.route(T1, {"object_id": f"act_{ACC_BM2}"}) == T2


@pytest.mark.asyncio
async def test_unknown_asset_falls_back_to_primary(meta):
    assert await tokens.route(T1, {"account_id": "act_999"}) == T1


@pytest.mark.asyncio
async def test_tool_call_uses_the_routed_token(meta):
    result = _load(await create_campaign(account_id=f"act_{ACC_BM2}", name="C", objective="OUTCOME_ENGAGEMENT",
                                         lifetime_budget=33116))
    assert result["id"] == "camp_1"
    assert meta.tokens_for("/campaigns", "POST") == [T2]


@pytest.mark.asyncio
async def test_explicit_token_is_not_rerouted(meta):
    await create_campaign(account_id=f"act_{ACC_BM2}", name="C", objective="OUTCOME_ENGAGEMENT", access_token=T1)
    assert meta.tokens_for("/campaigns", "POST") == [T1]


@pytest.mark.asyncio
async def test_get_ad_accounts_merges_both_system_users(meta):
    data = _load(await get_ad_accounts())["data"]
    by_id = {a["id"]: a["system_users"] for a in data}
    assert by_id == {
        f"act_{ACC_OWN}": ["AKK2"],
        f"act_{ACC_SHARED}": ["AKK2", "AKK2 v2"],
        f"act_{ACC_BM2}": ["AKK2 v2"],
    }


@pytest.mark.asyncio
async def test_get_accessible_assets_lists_assets_per_system_user(meta):
    users = _load(await get_accessible_assets())["system_users"]
    assert [u["system_user"] for u in users] == ["AKK2", "AKK2 v2"]
    assert {p["id"] for p in users[1]["pages"]} == {PAGE_BM2}
    assert {a["id"] for a in users[0]["ad_accounts"]} == {f"act_{ACC_OWN}", f"act_{ACC_SHARED}"}
    assert T1 not in json.dumps(users) and T2 not in json.dumps(users)


# --- ACTIVE guard --------------------------------------------------------

@pytest.mark.asyncio
async def test_active_is_refused_when_blocked(meta, monkeypatch):
    monkeypatch.setenv("META_ADS_BLOCK_ACTIVE", "1")
    for call in (
        create_campaign(account_id=ACC_OWN, name="C", objective="OUTCOME_ENGAGEMENT", status="ACTIVE"),
        update_campaign(campaign_id="5001", status="active"),
        update_adset(adset_id="6001", status="ACTIVE"),
        copy_adset(adset_id="6001", status_option="ACTIVE"),
    ):
        assert _load(await call)["error"]["code"] == "ACTIVE_BLOCKED"
    assert _load(await copy_adset(adset_id="6001", status_option="INHERITED_FROM_SOURCE"))["error"]["code"] == "ACTIVE_BLOCKED"
    assert not [c for c in meta.calls if c[3] == "POST"]


@pytest.mark.asyncio
async def test_paused_and_archived_still_pass_when_blocked(meta, monkeypatch):
    monkeypatch.setenv("META_ADS_BLOCK_ACTIVE", "1")
    assert "error" not in _load(await update_campaign(campaign_id="5001", status="PAUSED"))
    assert "error" not in _load(await update_campaign(campaign_id="5001", status="ARCHIVED"))


@pytest.mark.asyncio
async def test_active_allowed_when_not_blocked(meta):
    assert "error" not in _load(await update_campaign(campaign_id="5001", status="ACTIVE"))


# --- access hint ---------------------------------------------------------

@pytest.mark.asyncio
async def test_access_refusal_gets_a_hint(meta):
    result = _load(await get_campaign_structure(campaign_id="4242"))
    assert "browser" in result["access_hint"]


def test_other_errors_get_no_hint():
    err = {"error": {"details": {"error": {"message": "Invalid parameter", "code": 100, "error_subcode": 1885154}}}}
    assert not tokens.is_access_error(tokens.find_meta_error(err))
    assert tokens.is_access_error({"message": "(#200) Permissions error", "code": 200})


# --- ads from posts ------------------------------------------------------

@pytest.mark.asyncio
async def test_ig_post_creative_references_the_post_and_nothing_else(meta):
    result = _load(await create_ad_from_ig_post(
        adset_id="6001", page_id=PAGE_BM2, ig_media_id="18176865211460295",
        instagram_user_id="17841401056929777", name="IG reel"))
    assert result["creative_id"] == "cr_1" and result["ad_id"] == "ad_1" and result["status"] == "PAUSED"

    endpoint, token, params, _ = [c for c in meta.calls if c[0].endswith("/adcreatives")][0]
    assert endpoint == f"act_{ACC_BM2}/adcreatives" and token == T2
    assert params == {
        "name": "IG reel - creative",
        "object_id": PAGE_BM2,
        "source_instagram_media_id": "18176865211460295",
        "instagram_user_id": "17841401056929777",
    }
    ad_params = [c for c in meta.calls if c[0].endswith("/ads") and c[3] == "POST"][0][2]
    assert ad_params["status"] == "PAUSED" and ad_params["adset_id"] == "6001"


@pytest.mark.asyncio
async def test_ig_post_with_cta_and_partnership_code(meta):
    await create_ad_from_ig_post(adset_id="6001", page_id=PAGE_BM2, ig_media_id="1", instagram_user_id="2",
                                 link_url="https://example.com", call_to_action_type="SHOP_NOW")
    params = [c for c in meta.calls if c[0].endswith("/adcreatives")][-1][2]
    assert params["call_to_action"] == {"type": "SHOP_NOW", "value": {"link": "https://example.com"}}

    await create_ad_from_ig_post(adset_id="6001", page_id=PAGE_BM2, ad_code="adcode-abc")
    params = [c for c in meta.calls if c[0].endswith("/adcreatives")][-1][2]
    assert params["branded_content"] == {"instagram_boost_post_access_token": "adcode-abc", "ad_format": 1}
    assert "source_instagram_media_id" not in params and "instagram_user_id" not in params


@pytest.mark.asyncio
async def test_ig_post_validates_arguments_before_any_write(meta):
    for kwargs in (
        {"adset_id": "6001", "page_id": PAGE_BM2},
        {"adset_id": "6001", "page_id": PAGE_BM2, "ig_media_id": "1"},
        {"adset_id": "6001", "page_id": PAGE_BM2, "ig_media_id": "1", "instagram_user_id": "2", "link_url": "https://x.pl"},
    ):
        assert "error" in _load(await create_ad_from_ig_post(**kwargs))
    assert not [c for c in meta.calls if c[3] == "POST"]


@pytest.mark.asyncio
async def test_ig_post_reports_created_ids_when_the_ad_step_fails(meta):
    async def failing(endpoint, access_token, params=None, method="GET"):
        if method == "POST" and endpoint.endswith("/ads"):
            return {"error": {"message": "HTTP Error: 400", "details": {"error": {"message": "bad", "code": 100, "error_subcode": 1885154}}}}
        return await meta(endpoint, access_token, params, method)

    with patch("meta_ads_mcp.core.ads.make_api_request", new=failing):
        result = _load(await create_ad_from_ig_post(adset_id="6001", page_id=PAGE_BM2, ig_media_id="1", instagram_user_id="2"))
    assert result["creative_id"] == "cr_1" and "ad_id" not in result
    assert result["error"]["step"] == "create_ad"
    assert result["error"]["details"]["error"]["error_subcode"] == 1885154


@pytest.mark.asyncio
async def test_fb_post_resolves_account_and_promotable_id(meta):
    post = {"id": f"{PAGE_BM2}_1611604096944923", "promotable_id": f"{PAGE_BM2}_1632967662205190",
            "is_eligible_for_promotion": True}

    async def with_post(endpoint, access_token, params=None, method="GET"):
        if endpoint == PAGE_BM2 and (params or {}).get("fields") == "access_token":
            return {"access_token": "page_token", "id": PAGE_BM2}
        if endpoint == post["id"]:
            return post
        return await meta(endpoint, access_token, params, method)

    with patch("meta_ads_mcp.core.pages.make_api_request", new=with_post):
        result = _load(await create_ad_from_fb_post(adset_id="6001", post_id="1611604096944923", page_id=PAGE_BM2))
    assert result["object_story_id"] == post["promotable_id"]
    assert result["creative_id"] and result["ad_id"] == "ad_1" and result["adset_reused"] is True
    assert "campaign_created" not in result


# --- copy_adset / structure ---------------------------------------------

@pytest.mark.asyncio
async def test_copy_adset_copies_paused_then_renames(meta):
    result = _load(await copy_adset(adset_id="6001", campaign_id="88", name="Wide | new",
                                    start_time="2026-11-27T13:30:00+0100", end_time="2026-11-30T23:59:00+0100"))
    assert result["copied_adset_id"] == "6002" and result["name"] == "Wide | new"
    endpoint, token, params, _ = [c for c in meta.calls if c[0].endswith("/copies")][0]
    assert endpoint == "6001/copies" and token == T2
    assert params["status_option"] == "PAUSED" and params["deep_copy"] == "false" and params["campaign_id"] == "88"
    assert params["start_time"] == 1795782600
    assert params["rename_options"] == {"rename_strategy": "NO_RENAME"}
    assert ("6002", T2, {"name": "Wide | new"}, "POST") in meta.calls


def test_to_unix_accepts_iso_with_and_without_colon_and_timestamps():
    assert _to_unix("2026-11-27T13:30:00+0100") == _to_unix("2026-11-27T13:30:00+01:00") == 1795782600
    assert _to_unix("1795782600") == 1795782600
    assert _to_unix("not a date") == "not a date"


@pytest.mark.asyncio
async def test_campaign_structure_flags_gaps(meta):
    async def api(endpoint, access_token, params=None, method="GET"):
        if endpoint == "5001":
            return {"id": "5001", "name": "C", "status": "PAUSED"}
        if endpoint == "5001/adsets":
            return {"data": [{"id": "a1", "status": "PAUSED"}, {"id": "a2", "status": "ACTIVE"}, {"id": "a3", "status": "PAUSED"}]}
        if endpoint == "5001/ads":
            return {"data": [
                {"id": "ad1", "adset_id": "a1", "status": "PAUSED", "creative": {"id": "c1", "object_story_id": "9001_1"}},
                {"id": "ad2", "adset_id": "a2", "status": "PAUSED", "creative": {"id": "c2", "source_instagram_media_id": "18"}},
                {"id": "ad3", "adset_id": "a2", "status": "PAUSED", "creative": {"id": "c3"}},
            ]}
        return await meta(endpoint, access_token, params, method)

    with patch("meta_ads_mcp.core.post_ads.make_api_request", new=api):
        result = _load(await get_campaign_structure(campaign_id="5001"))
    checks = result["checks"]
    assert checks["adsets"] == 3 and checks["ads"] == 3
    assert checks["adsets_without_ads"] == ["a3"]
    assert checks["ads_not_from_existing_post"] == ["ad3"]
    assert checks["not_paused"] == ["adset a2"]
    sources = [ad["creative_source"] for adset in result["adsets"] for ad in adset["ads"]]
    assert sources == ["existing_facebook_post", "existing_instagram_post", "new_creative"]


def test_paging_urls_never_carry_the_token():
    from meta_ads_mcp.core.api import _scrub_tokens
    raw = {"data": [{"id": "1", "access_token": "page-token-field-stays"}], "paging": {
        "cursors": {"after": "MQZDZD"},
        "next": "https://graph.facebook.com/v25.0/search?type=adgeolocation&q=Warszawa&access_token=EAASECRET&after=MQZDZD",
        "previous": "https://graph.facebook.com/v25.0/search?appsecret_proof=abc&access_token=EAASECRET",
    }}
    clean = _scrub_tokens(raw)
    assert "EAASECRET" not in json.dumps(clean) and "abc" not in clean["paging"]["previous"]
    assert "after=MQZDZD" in clean["paging"]["next"] and "q=Warszawa" in clean["paging"]["next"]
    assert clean["paging"]["cursors"] == {"after": "MQZDZD"}
    assert clean["data"][0]["access_token"] == "page-token-field-stays"  # Page token exchange still works
