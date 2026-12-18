"""Ads from existing posts, ad set copies and a campaign structure check.

Building blocks for an agent that assembles a campaign itself (create_campaign →
create_adset → one ad per ad set) and promotes organic content as "Use existing
post", for Facebook and for Instagram:

  create_ad_from_fb_post   creative {object_story_id} + ad, in an existing ad set
  create_ad_from_ig_post   creative {source_instagram_media_id, instagram_user_id,
                           object_id} + ad — the post itself, no copied video or text
  copy_adset               native POST /{adset_id}/copies (no Pipeboard involved)
  get_campaign_structure   campaign → ad sets → ads → creative source, with checks
"""

import json
from datetime import datetime
from typing import Any, Dict, List, Optional, Union

from .api import meta_api_tool, make_api_request, ensure_act_prefix
from .server import mcp_server
from .ads import create_ad
from .pages import boost_page_post, _has_error, _parse_tool_result, _result_id, _step_error
from . import tokens

ADSET_FIELDS = (
    "id,name,status,effective_status,daily_budget,lifetime_budget,start_time,end_time,"
    "optimization_goal,billing_event,destination_type,promoted_object,targeting"
)
AD_FIELDS = (
    "id,name,adset_id,status,effective_status,"
    "creative{id,name,object_story_id,effective_object_story_id,source_instagram_media_id,"
    "instagram_user_id,object_type}"
)
CAMPAIGN_FIELDS = (
    "id,name,objective,status,effective_status,daily_budget,lifetime_budget,bid_strategy,"
    "buying_type,start_time,stop_time,special_ad_categories"
)


async def _account_of_adset(adset_id: str, access_token: str) -> Dict[str, Any]:
    """Ad set → {'account_id': 'act_..', 'campaign_id': ..} or {'error': ..}."""
    data = await make_api_request(str(adset_id), access_token, {"fields": "account_id,campaign_id,name"})
    if _has_error(data):
        return data
    if not data.get("account_id"):
        return {"error": {"message": "Ad set has no account_id", "response": data}}
    return {"account_id": ensure_act_prefix(str(data["account_id"])), "campaign_id": data.get("campaign_id")}


def _to_unix(value: Union[str, int]) -> Union[str, int]:
    """/copies wants UNIX timestamps; accept ISO 8601 with offset too."""
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        try:
            return int(datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp())
        except ValueError:
            return text


@mcp_server.tool()
@meta_api_tool
async def create_ad_from_fb_post(
    adset_id: str,
    post_id: Union[str, int],
    page_id: Optional[Union[str, int]] = None,
    name: Optional[str] = None,
    account_id: Optional[str] = None,
    status: str = "PAUSED",
    force: bool = False,
    access_token: Optional[str] = None,
) -> str:
    """
    Add an existing Facebook Page post (photo, video, reel) as an ad to an existing ad set.
    In Ads Manager the ad shows as "Use existing post" under the Page's identity and keeps
    the organic post's reactions, comments and shares.

    The tool resolves the post's promotable_id itself (for reels it differs from the video
    id you see in the URL), creates the creative {object_story_id} and then the ad.

    Args:
        adset_id: Ad set that receives the ad. Its placements must accept the post's format.
        post_id: '{page_id}_{post_id}', or the bare post id (then pass page_id)
        page_id: Facebook Page that owns the post (required with a bare post_id)
        name: Ad name (default: 'Boost <post id>')
        account_id: Ad account (act_XXX). Optional — read from the ad set when omitted.
        status: PAUSED (default). A person activates the ad in Ads Manager.
        force: Try even if Meta reports is_eligible_for_promotion=false
        access_token: Meta API access token (optional - will use cached token if not provided)

    Returns:
        JSON with object_story_id, creative_id, ad_id — or the ids created so far plus
        `error` naming the failed step.
    """
    if not adset_id:
        return json.dumps({"error": "No ad set ID provided"}, indent=2)
    if not post_id:
        return json.dumps({"error": "No post ID provided"}, indent=2)

    if not account_id:
        owner = await _account_of_adset(adset_id, access_token)
        if _has_error(owner):
            return json.dumps({"adset_id": adset_id, "error": _step_error("get_adset", owner)}, indent=2)
        account_id = owner["account_id"]

    result = _parse_tool_result(await boost_page_post(
        account_id=account_id,
        post_id=post_id,
        page_id=page_id,
        adset_id=adset_id,
        ad_name=name,
        status=status,
        force=force,
        access_token=access_token,
    ))
    post = result.get("post") or {}
    if post.get("object_story_id"):
        result["object_story_id"] = post["object_story_id"]
    result.pop("next_step", None)
    return json.dumps(result, indent=2)


@mcp_server.tool()
@meta_api_tool
async def create_ad_from_ig_post(
    adset_id: str,
    page_id: Union[str, int],
    ig_media_id: Optional[Union[str, int]] = None,
    instagram_user_id: Optional[Union[str, int]] = None,
    name: Optional[str] = None,
    account_id: Optional[str] = None,
    link_url: Optional[str] = None,
    call_to_action_type: Optional[str] = None,
    ad_code: Optional[str] = None,
    ad_format: int = 1,
    status: str = "PAUSED",
    access_token: Optional[str] = None,
) -> str:
    """
    Add an existing Instagram post (photo, carousel, reel) as an ad to an existing ad set.
    In Ads Manager the ad shows as "Use existing post" under the Instagram profile and keeps
    the organic likes and comments. Nothing is copied: the creative only references the post
    (source_instagram_media_id + instagram_user_id + object_id=page_id).

    Two modes:
    - Own post: pass ig_media_id and instagram_user_id (the brand's Instagram account id).
    - Partnership ad from a creator's code: pass ad_code (starts with 'adcode-') instead of
      ig_media_id. The creative is then built from the code alone.

    Args:
        adset_id: Ad set that receives the ad. It needs Instagram placements.
        page_id: Facebook Page connected to the Instagram account (sent as object_id)
        ig_media_id: Instagram media id of the post. Required unless ad_code is given.
        instagram_user_id: Instagram account id that published the post. Required with ig_media_id.
        name: Ad name (default: 'IG post <media id>')
        account_id: Ad account (act_XXX). Optional — read from the ad set when omitted.
        link_url: Destination for a call-to-action button (needs call_to_action_type)
        call_to_action_type: e.g. LEARN_MORE, SHOP_NOW (needs link_url)
        ad_code: Partnership ad code from the creator (alternative to ig_media_id)
        ad_format: Partnership ads only — 1 both identities in the header (default),
                   2 first identity only, 3 let Meta choose
        status: PAUSED (default). A person activates the ad in Ads Manager.
        access_token: Meta API access token (optional - will use cached token if not provided)

    Returns:
        JSON with creative_id, ad_id — or the ids created so far plus `error` naming the
        failed step (get_adset, create_ad_creative, create_ad).
    """
    if not adset_id:
        return json.dumps({"error": "No ad set ID provided"}, indent=2)
    if not page_id:
        return json.dumps({"error": "No page ID provided (the Facebook Page connected to the Instagram account)"}, indent=2)
    if not ad_code and not ig_media_id:
        return json.dumps({"error": "Provide ig_media_id (own post) or ad_code (partnership ad)"}, indent=2)
    if ig_media_id and not ad_code and not instagram_user_id:
        return json.dumps({"error": "instagram_user_id is required with ig_media_id"}, indent=2)
    if bool(link_url) != bool(call_to_action_type):
        return json.dumps({"error": "link_url and call_to_action_type must be given together"}, indent=2)

    result: Dict[str, Any] = {"adset_id": adset_id, "requested_status": status}

    if not account_id:
        owner = await _account_of_adset(adset_id, access_token)
        if _has_error(owner):
            result["error"] = _step_error("get_adset", owner)
            return json.dumps(result, indent=2)
        account_id = owner["account_id"]
    account_id = ensure_act_prefix(account_id)
    result["account_id"] = account_id

    label = f"IG post {ig_media_id}" if ig_media_id else "IG partnership ad"
    creative: Dict[str, Any] = {"name": f"{name or label} - creative", "object_id": str(page_id)}
    if ad_code:
        creative["branded_content"] = {"instagram_boost_post_access_token": str(ad_code).strip(), "ad_format": ad_format}
        result["mode"] = "partnership_ad_code"
    else:
        creative["source_instagram_media_id"] = str(ig_media_id)
        creative["instagram_user_id"] = str(instagram_user_id)
        result["mode"] = "existing_instagram_post"
        result["source_instagram_media_id"] = str(ig_media_id)
    if link_url:
        creative["call_to_action"] = {"type": call_to_action_type, "value": {"link": link_url}}

    created = await make_api_request(f"{account_id}/adcreatives", access_token, creative, method="POST")
    creative_id = None if _has_error(created) else created.get("id")
    if not creative_id:
        result["error"] = _step_error("create_ad_creative", created)
        return json.dumps(result, indent=2)
    result["creative_id"] = creative_id

    ad = _parse_tool_result(await create_ad(
        account_id=account_id,
        name=name or label,
        adset_id=adset_id,
        creative_id=creative_id,
        status=status,
        access_token=access_token,
    ))
    ad_id = None if _has_error(ad) else _result_id(ad)
    if not ad_id:
        result["error"] = _step_error("create_ad", ad)
        return json.dumps(result, indent=2)
    result["ad_id"] = ad_id
    result["status"] = status
    return json.dumps(result, indent=2)


@mcp_server.tool()
@meta_api_tool
async def copy_adset(
    adset_id: str,
    campaign_id: Optional[str] = None,
    name: Optional[str] = None,
    start_time: Optional[Union[str, int]] = None,
    end_time: Optional[Union[str, int]] = None,
    deep_copy: bool = False,
    status_option: str = "PAUSED",
    access_token: Optional[str] = None,
) -> str:
    """
    Copy an ad set — targeting, placements, optimization and bids — optionally into another
    campaign of the same ad account. The fast way to reuse a proven setup (e.g. the Wide /
    remarketing / lookalike ad sets of the previous campaign): copy, rename, set new dates,
    then add the ads.

    Args:
        adset_id: Ad set to copy
        campaign_id: Target campaign (default: the source ad set's campaign)
        name: Name for the copy (default: Meta appends ' - Copy' to the source name)
        start_time: New start — ISO 8601 with offset (2026-11-27T13:30:00+0100) or UNIX timestamp
        end_time: New end — same formats. Without it the copy inherits the source's end time.
        deep_copy: Also copy the ads inside (default: false — add fresh ads instead)
        status_option: PAUSED (default) or INHERITED_FROM_SOURCE
        access_token: Meta API access token (optional - will use cached token if not provided)

    Returns:
        JSON with copied_adset_id (and the rename result when `name` was given).
    """
    if not adset_id:
        return json.dumps({"error": "No ad set ID provided"}, indent=2)
    if tokens.active_blocked() and str(status_option).upper() != "PAUSED":
        return json.dumps({"error": {
            "code": "ACTIVE_BLOCKED",
            "message": "Copies are created PAUSED in this connector; status_option must be PAUSED.",
        }}, indent=2)

    params: Dict[str, Any] = {"deep_copy": "true" if deep_copy else "false", "status_option": status_option}
    if campaign_id:
        params["campaign_id"] = str(campaign_id)
    if start_time:
        params["start_time"] = _to_unix(start_time)
    if end_time:
        params["end_time"] = _to_unix(end_time)
    if name:
        params["rename_options"] = {"rename_strategy": "NO_RENAME"}

    data = await make_api_request(f"{adset_id}/copies", access_token, params, method="POST")
    if _has_error(data):
        return json.dumps({"source_adset_id": adset_id, "error": _step_error("copy_adset", data)}, indent=2)

    new_id = data.get("copied_adset_id")
    result: Dict[str, Any] = {"source_adset_id": adset_id, "copied_adset_id": new_id, "response": data}
    if name and new_id:
        renamed = await make_api_request(str(new_id), access_token, {"name": name}, method="POST")
        if _has_error(renamed):
            result["error"] = _step_error("rename", renamed)
        else:
            result["name"] = name
    return json.dumps(result, indent=2)


@mcp_server.tool()
@meta_api_tool
async def get_campaign_structure(campaign_id: str, limit: int = 100, access_token: Optional[str] = None) -> str:
    """
    Read a whole campaign in one call: the campaign, its ad sets (budget, schedule,
    targeting, placements) and every ad with where its creative comes from. Use it to
    verify a build before reporting it done.

    `checks` flags what usually goes wrong: ad sets without any ad, ads whose creative is
    not an existing post (no object_story_id / source_instagram_media_id), and anything
    not PAUSED.

    Args:
        campaign_id: Campaign to read
        limit: Maximum ad sets and ads to fetch (default: 100 each)
        access_token: Meta API access token (optional - will use cached token if not provided)
    """
    if not campaign_id:
        return json.dumps({"error": "No campaign ID provided"}, indent=2)

    campaign = await make_api_request(str(campaign_id), access_token, {"fields": CAMPAIGN_FIELDS})
    if _has_error(campaign):
        return json.dumps(campaign, indent=2)
    adsets = await make_api_request(f"{campaign_id}/adsets", access_token, {"fields": ADSET_FIELDS, "limit": limit})
    if _has_error(adsets):
        return json.dumps({"campaign": campaign, "error": _step_error("get_adsets", adsets)}, indent=2)
    ads = await make_api_request(f"{campaign_id}/ads", access_token, {"fields": AD_FIELDS, "limit": limit})
    if _has_error(ads):
        return json.dumps({"campaign": campaign, "error": _step_error("get_ads", ads)}, indent=2)

    by_adset: Dict[str, List[Dict[str, Any]]] = {}
    not_existing_post: List[str] = []
    not_paused: List[str] = []
    for ad in ads.get("data", []):
        creative = ad.get("creative") or {}
        if creative.get("source_instagram_media_id"):
            ad["creative_source"] = "existing_instagram_post"
        elif creative.get("object_story_id"):
            ad["creative_source"] = "existing_facebook_post"
        else:
            ad["creative_source"] = "new_creative"
            not_existing_post.append(ad.get("id"))
        if ad.get("status") != "PAUSED":
            not_paused.append(f"ad {ad.get('id')}")
        by_adset.setdefault(str(ad.get("adset_id")), []).append(ad)

    structure = []
    without_ads: List[str] = []
    for adset in adsets.get("data", []):
        adset["ads"] = by_adset.get(str(adset.get("id")), [])
        if not adset["ads"]:
            without_ads.append(adset.get("id"))
        if adset.get("status") != "PAUSED":
            not_paused.append(f"adset {adset.get('id')}")
        structure.append(adset)
    if campaign.get("status") != "PAUSED":
        not_paused.append(f"campaign {campaign.get('id')}")

    return json.dumps({
        "campaign": campaign,
        "adsets": structure,
        "checks": {
            "adsets": len(structure),
            "ads": len(ads.get("data", [])),
            "adsets_without_ads": without_ads,
            "ads_not_from_existing_post": not_existing_post,
            "not_paused": not_paused,
            "truncated": bool((adsets.get("paging") or {}).get("next") or (ads.get("paging") or {}).get("next")),
        },
    }, indent=2)
