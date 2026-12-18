"""Several system-user tokens behind one server, plus the ACTIVE-status guard.

One Business Manager = one system user = one token. An agency with assets split
across Business Managers (a client shares its Page with BM 2, which cannot be
re-shared to BM 1) needs both tokens, but people should not have to know which
one applies. So the server keeps every configured token and picks per call:

  META_ACCESS_TOKEN            primary token (in HTTP mode it arrives per request)
  META_ACCESS_TOKEN_2, _3 ...  extra tokens, read from the environment
  META_ACCESS_TOKEN_LABEL, META_ACCESS_TOKEN_2_LABEL ...  names shown to the agent

Routing looks at the ids in the tool arguments:
  1. ad account and Page ids are matched against what each token is assigned
     (me/adaccounts, me/accounts — cached for INDEX_TTL seconds);
  2. if that leaves more than one candidate, the first object id (campaign,
     ad set, ad, creative...) is probed with a cheap GET and the answer cached;
  3. otherwise the primary token is used.
A Page id outweighs an ad account id on purpose: ad accounts can be shared
between Business Managers, client Pages cannot.

With no extra token configured none of this runs — behaviour is unchanged.

META_ADS_BLOCK_ACTIVE=1 makes every tool refuse status=ACTIVE: the agent builds
PAUSED objects and a person switches them on in Ads Manager.
"""

import os
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .utils import logger

INDEX_TTL = 300          # seconds an asset index stays fresh
MISS_REFRESH_AFTER = 60  # an unknown id may refresh an index this old (newly assigned asset)
MAX_INDEX_PAGES = 20     # x 200 assets per page

BLOCK_ACTIVE_ENV = "META_ADS_BLOCK_ACTIVE"
NO_ACCESS_HINT_ENV = "META_ADS_NO_ACCESS_HINT"

DEFAULT_NO_ACCESS_HINT = (
    "Meta refused this call for lack of access. Either the asset (ad account, Page, Instagram "
    "account) is not assigned to a system user of this connector, or Meta has not enabled API "
    "access for it yet. Run get_accessible_assets to see what the connector can reach. Do not "
    "retry in a loop: tell the user, and if the work is needed now, do it in Ads Manager in the "
    "browser on the user's own login."
)

# Meta error codes that mean "this token may not touch this object".
_ACCESS_ERROR_CODES = {3, 10, 200, 294}

# kwargs that carry ids, by kind. "object" ids are resolved by probing.
_ACCOUNT_KEYS = ("account_id",)
_PAGE_KEYS = ("page_id",)
_POST_KEYS = ("post_id", "object_story_id")
_OBJECT_KEYS = (
    "adset_id", "campaign_id", "ad_id", "creative_id", "object_id",
    "source_adset_id", "source_campaign_id", "video_id",
)


class TokenSlot:
    def __init__(self, token: str, label: str):
        self.token = token
        self.label = label
        self.accounts: Dict[str, str] = {}   # numeric account id -> name
        self.pages: Dict[str, str] = {}      # page id -> name
        self.user: Dict[str, Any] = {}
        self.loaded_at: float = 0.0
        self.error: Optional[Any] = None

    def fresh(self, ttl: float = INDEX_TTL) -> bool:
        return bool(self.loaded_at) and (time.monotonic() - self.loaded_at) < ttl


_slots: Dict[str, TokenSlot] = {}       # token -> slot (index cache survives across requests)
_probe_cache: Dict[str, str] = {}       # object id -> token


def reset() -> None:
    """Forget cached indexes and probes (tests, or after assets were reassigned)."""
    _slots.clear()
    _probe_cache.clear()


def active_blocked() -> bool:
    return os.environ.get(BLOCK_ACTIVE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def active_block_error(tool: str) -> Dict[str, Any]:
    return {
        "error": {
            "code": "ACTIVE_BLOCKED",
            "tool": tool,
            "message": (
                "This connector does not activate anything: status=ACTIVE is refused. Create or "
                "update with status=PAUSED (the default) and have a person switch it on in Ads Manager."
            ),
        }
    }


def requests_active(kwargs: Dict[str, Any]) -> bool:
    for key in ("status", "new_status", "status_option"):
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip().upper() == "ACTIVE":
            return True
    return False


def _extra_tokens() -> List[Tuple[str, str]]:
    """(token, label) for META_ACCESS_TOKEN_2, _3 ... — stops at the first gap."""
    found = []
    n = 2
    while True:
        token = os.environ.get(f"META_ACCESS_TOKEN_{n}", "").strip()
        if not token:
            break
        label = os.environ.get(f"META_ACCESS_TOKEN_{n}_LABEL", "").strip() or f"system-user-{n}"
        found.append((token, label))
        n += 1
    return found


def multi_token() -> bool:
    return bool(_extra_tokens())


def slots_for(primary: str) -> List[TokenSlot]:
    """Primary first, then the extra tokens; duplicates dropped."""
    wanted = [(primary, os.environ.get("META_ACCESS_TOKEN_LABEL", "").strip() or "system-user-1")]
    wanted += _extra_tokens()
    result: List[TokenSlot] = []
    seen: Set[str] = set()
    for token, label in wanted:
        if not token or token in seen:
            continue
        seen.add(token)
        slot = _slots.get(token)
        if slot is None:
            slot = _slots[token] = TokenSlot(token, label)
        slot.label = label
        result.append(slot)
    return result


def _numeric_account(value: Any) -> Optional[str]:
    text = str(value).strip()
    if text.startswith("act_"):
        text = text[4:]
    return text if text.isdigit() else None


async def _collect(endpoint: str, token: str, fields: str) -> Tuple[List[Dict[str, Any]], Optional[Any]]:
    from . import api  # late import: api imports this module

    rows: List[Dict[str, Any]] = []
    params: Dict[str, Any] = {"fields": fields, "limit": 200}
    for _ in range(MAX_INDEX_PAGES):
        data = await api.make_api_request(endpoint, token, params)
        if not isinstance(data, dict) or "error" in data:
            return rows, (data.get("error") if isinstance(data, dict) else data)
        rows.extend(data.get("data") or [])
        paging = data.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
        params = {"fields": fields, "limit": 200, "after": after}
    return rows, None


async def load_index(slot: TokenSlot, force: bool = False) -> TokenSlot:
    if slot.fresh() and not force:
        return slot
    from . import api

    accounts, err_a = await _collect("me/adaccounts", slot.token, "account_id,name")
    pages, err_p = await _collect("me/accounts", slot.token, "id,name")
    me = await api.make_api_request("me", slot.token, {"fields": "id,name"})
    slot.accounts = {str(a.get("account_id")): a.get("name", "") for a in accounts if a.get("account_id")}
    slot.pages = {str(p.get("id")): p.get("name", "") for p in pages if p.get("id")}
    slot.user = me if isinstance(me, dict) and "error" not in me else {}
    slot.error = err_a or err_p
    slot.loaded_at = time.monotonic()
    logger.info(
        "Token index '%s': %d ad accounts, %d pages%s",
        slot.label, len(slot.accounts), len(slot.pages), " (with errors)" if slot.error else "",
    )
    return slot


def _hints(kwargs: Dict[str, Any]) -> Tuple[Set[str], Set[str], List[str]]:
    """Pull (account ids, page ids, object ids) out of tool arguments."""
    accounts: Set[str] = set()
    pages: Set[str] = set()
    objects: List[str] = []

    for key in _ACCOUNT_KEYS:
        acc = _numeric_account(kwargs.get(key)) if kwargs.get(key) else None
        if acc:
            accounts.add(acc)
    for key in _PAGE_KEYS:
        if kwargs.get(key):
            pages.add(str(kwargs[key]).strip())
    for key in _POST_KEYS:
        value = kwargs.get(key)
        if value and "_" in str(value):
            pages.add(str(value).split("_", 1)[0].strip())
    promoted = kwargs.get("promoted_object")
    if isinstance(promoted, dict) and promoted.get("page_id"):
        pages.add(str(promoted["page_id"]).strip())

    for key in _OBJECT_KEYS:
        value = kwargs.get(key)
        if not value:
            continue
        text = str(value).strip()
        acc = _numeric_account(text) if text.startswith("act_") else None
        if acc:
            accounts.add(acc)          # get_insights(object_id="act_...")
        elif text.isdigit():
            objects.append(text)
    return accounts, pages, objects


async def _probe(object_id: str, candidates: List[TokenSlot]) -> Optional[TokenSlot]:
    from . import api

    cached = _probe_cache.get(object_id)
    for slot in candidates:
        if slot.token == cached:
            return slot
    for slot in candidates:
        data = await api.make_api_request(object_id, slot.token, {"fields": "id"})
        if isinstance(data, dict) and "error" not in data and data.get("id"):
            _probe_cache[object_id] = slot.token
            return slot
    return None


async def route(primary: str, kwargs: Dict[str, Any]) -> str:
    """Return the token that should serve a tool call with these arguments."""
    slots = slots_for(primary)
    if len(slots) < 2:
        return primary

    accounts, pages, objects = _hints(kwargs)
    if not (accounts or pages or objects):
        return primary

    candidates = slots
    if accounts or pages:
        for slot in slots:
            await load_index(slot)

        def matching(by_pages: bool, by_accounts: bool) -> List[TokenSlot]:
            return [
                s for s in slots
                if (not by_pages or pages <= set(s.pages))
                and (not by_accounts or accounts <= set(s.accounts))
            ]

        known = matching(True, True)
        if not known:
            # A just-assigned asset is missing from a cached index: reload once.
            stale = [s for s in slots if not s.fresh(MISS_REFRESH_AFTER)]
            for slot in stale:
                await load_index(slot, force=True)
            if stale:
                known = matching(True, True)
        if not known and pages:
            known = matching(True, False)   # the Page decides; the account may be shared
        if not known and accounts:
            known = matching(False, True)
        if known:
            candidates = known

    if len(candidates) > 1 and objects:
        owner = await _probe(objects[0], candidates)
        if owner:
            candidates = [owner]

    chosen = candidates[0]
    if chosen.token != primary:
        logger.info("Routing call to token '%s'", chosen.label)
    return chosen.token


def find_meta_error(obj: Any, depth: int = 0) -> Optional[Dict[str, Any]]:
    """Find Meta's own error object ({message, code, error_subcode...}) inside a tool result."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if isinstance(obj.get("code"), int) and ("message" in obj or "error_subcode" in obj):
            return obj
        for value in obj.values():
            found = find_meta_error(value, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj[:20]:
            found = find_meta_error(value, depth + 1)
            if found:
                return found
    return None


def is_access_error(error: Optional[Dict[str, Any]]) -> bool:
    if not error:
        return False
    code = error.get("code")
    if code in _ACCESS_ERROR_CODES:
        return True
    # "Unsupported get request. Object does not exist or missing permissions"
    return code == 100 and error.get("error_subcode") == 33


def no_access_hint() -> str:
    return os.environ.get(NO_ACCESS_HINT_ENV, "").strip() or DEFAULT_NO_ACCESS_HINT


async def describe(primary: str, refresh: bool = False) -> List[Dict[str, Any]]:
    """What each configured token can reach — the payload of get_accessible_assets."""
    out = []
    for slot in slots_for(primary):
        await load_index(slot, force=refresh)
        entry: Dict[str, Any] = {
            "system_user": slot.label,
            "meta_user": slot.user,
            "ad_accounts": [{"id": f"act_{k}", "name": v} for k, v in sorted(slot.accounts.items(), key=lambda kv: kv[1].lower())],
            "pages": [{"id": k, "name": v} for k, v in sorted(slot.pages.items(), key=lambda kv: kv[1].lower())],
        }
        if slot.error:
            entry["error"] = slot.error
        out.append(entry)
    return out


def labels_for_account(primary: str, account_id: Any) -> List[str]:
    acc = _numeric_account(account_id)
    return [s.label for s in slots_for(primary) if acc and acc in s.accounts]
