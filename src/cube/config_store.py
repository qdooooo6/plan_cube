"""业务配置读写：数据存数据库，前端读、后台写。

设计要点（Owner 2026-11-26 定）：
- 唯一取值来源是 app_settings 表；代码里的默认值只作「表不可用时」的兜底，
  且兜底值与表里的初始值同源（FALLBACK 常量就在这里，不散落别处）。
- 分两层：环境级（数据库/密钥/端口）留在环境变量，不进本表；业务级才在这里。
- 运行中可改，不用重启。但前端样式表现在是静态 CSS，颜色与字体的改动
  要刷新页面才看得到；若将来把 CSS 也做成动态注入，就能即时生效。
- 短缓存 30 秒：避免每个请求都查库；代价是改完最多 30 秒才生效。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal

log = logging.getLogger(__name__)

# 表不可用时的兜底默认值。**必须与建表时写入的初始值一致**，
# 不允许两处各写一份不同的数。改动这里要同步改迁移里的初始值。
FALLBACK: dict[str, str] = {
    # 等提交超时阈值（小时）。超过这个时长还没交，就在审核人待办里标「已超时」。
    # 48 小时是个保守起点：一天内交不上通常说明卡住了，两天足够正常节奏。
    "reminder.awaiting_submit_hours": "48",
    "inbox.unread_preview": "10",
    "tasks.default_page_size": "20",
    "inbox.done_retention_days": "30",
    "evidence.max_content_bytes": "1048576",
    "evidence.max_original_bytes": "5242880",
    "brand.product_name": "计划魔方社区版",
    "brand.logo_url": "./community-logo.svg",
    "brand.logo_white_url": "./community-logo-white.svg",
    "brand.color_primary": "#292827",
    "brand.color_accent": "#DA392A",
    "brand.font_sans": "\"Noto Sans CJK SC\", \"PingFang SC\", \"Microsoft YaHei\", system-ui, sans-serif",
    # 界面主题：light=浅色（现役默认）/ dark=深色驾驶舱。
    # 前端读到后给 <html> 加 class，CSS 里深色样式挂在 .theme-dark 下。
    # 默认 light：现有企业与试用企业不受影响，谁要深色谁自己切。
    "ui.theme": "light",
    # ── 界面文案（2026-11-27 Owner 要求：不能写死，必须可配置）──
    # 这些字是给人看的状态说明与动作名词。改这里改的是"怎么说"，
    # 不改"能做什么"——能不能审、能不能发布仍由服务端判定，前端只负责措辞。
    # 换一家企业想换一套说法（比如把"计划"叫"方案"），改配置即可，不用发版。
    "ui.text.plan.review": "一份新计划，等你定能不能开工",
    "ui.text.plan.review_action": "去审核",
    "ui.text.change.review": "改了这些要求，等你定能不能改",
    "ui.text.authorize.missing": "还没",
    "ui.text.authorize.ready": "手续齐了",
    "ui.text.authorize.action": "去确认",
    "ui.text.apply": "审核过了，等你点头才能生效",
    "ui.text.apply_action": "去应用",
    "ui.text.waiting": "已经交出去了，等对方看",
    "ui.text.view_action": "去看",
}

# 白名单：不在这个集合里的键一律拒写。
WRITABLE_KEYS = frozenset(FALLBACK)

# 数值类的上下限。越界报错，不静默接受。
LIMITS: dict[str, tuple[int, int]] = {
    # 等提交超时阈值：1 小时到 1 年。太小会一直误报，太大会失去提醒意义。
    "reminder.awaiting_submit_hours": (1, 8760),
    "inbox.unread_preview": (1, 100),
    "tasks.default_page_size": (1, 200),
    "inbox.done_retention_days": (1, 3650),
    "evidence.max_content_bytes": (1024, 100 * 1024 * 1024),
    "evidence.max_original_bytes": (1024, 1024 * 1024 * 1024),
}

# 前端读接口只放品牌项，且必须是白名单里的键。
BRAND_KEYS = (
    "brand.product_name",
    "brand.logo_url",
    "brand.logo_white_url",
    "brand.color_primary",
    "brand.color_accent",
    "brand.font_sans",
    "ui.theme",  # 前端按它切换深/浅色；走品牌接口下发，不改代码即可换肤
    # 界面文案（2026-11-27）：跟主题一起下发，前端只读不写死。
    "ui.text.plan.review",
    "ui.text.plan.review_action",
    "ui.text.change.review",
    "ui.text.authorize.missing",
    "ui.text.authorize.ready",
    "ui.text.authorize.action",
    "ui.text.apply",
    "ui.text.apply_action",
    "ui.text.waiting",
    "ui.text.view_action",
)

CACHE_TTL_SECONDS = 30

# 缓存**按企业分开**：{organization_id: {"value": {...}, "at": 时间戳}}
# 为什么不能共用一份缓存：系统是一库多企业（现役同库里有 org-owner 与 org-pwtest），
# 共用缓存会让 A 企业读到 B 企业的配置。
_cache: dict[str, dict[str, Any]] = {}


def _load_all(conn: Any, organization_id: str) -> dict[str, str]:
    """读**这一个企业**的全部配置。没配的键用 FALLBACK 兜底。"""
    rows = conn.execute(text(
        "SELECT setting_key, setting_value FROM app_settings "
        "WHERE organization_id = :o"), {"o": organization_id}).all()
    out = dict(FALLBACK)          # 先铺兜底，再用库里的覆盖
    for r in rows:
        out[r.setting_key] = r.setting_value
    return out


def get_all(conn: Any, organization_id: str, *, use_cache: bool = True) -> dict[str, str]:
    """读某个企业的全部业务配置。表不可用时退回 FALLBACK，不抛错。

    `organization_id` 现在是必填：一库多企业，不传就读不到正确的配置。
    """
    if not organization_id:
        # 没给企业：退回兜底而不是读全部企业混在一起——混读比读不到更危险。
        log.warning("已退回默认值：调用方未提供 organization_id")
        return dict(FALLBACK)

    now = time.time()
    slot = _cache.get(organization_id)
    if use_cache and slot and now - slot["at"] < CACHE_TTL_SECONDS:
        return dict(slot["value"])
    try:
        value = _load_all(conn, organization_id)
    except Exception as exc:
        # 表坏了/没建：退回兜底，绝不让业务因读配置而失败。
        # 必须留日志，否则「配置没生效」会变成查不出来的静默故障。
        log.warning("已退回默认值：app_settings 读取失败（org=%s, %s: %s）",
                    organization_id, type(exc).__name__, exc)
        value = dict(FALLBACK)
    _cache[organization_id] = {"value": value, "at": now}
    return dict(value)


def invalidate_cache(organization_id: str | None = None) -> None:
    """失效缓存。传企业就只失效那一家，不传就全清。"""
    if organization_id is None:
        _cache.clear()
    else:
        _cache.pop(organization_id, None)


def get_str(conn: Any, organization_id: str, key: str,
            default: str | None = None) -> str:
    return get_all(conn, organization_id).get(
        key, default if default is not None else FALLBACK.get(key, ""))


def get_int(conn: Any, organization_id: str, key: str,
            default: int | None = None) -> int:
    raw = get_all(conn, organization_id).get(key)
    if raw is None:
        return default if default is not None else int(FALLBACK[key])
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default if default is not None else int(FALLBACK[key])


def brand_for_public(conn: Any, organization_id: str) -> dict[str, str]:
    """前端读接口的返回：只有**这一个企业**的品牌项，不含内部阈值与敏感项。"""
    allv = get_all(conn, organization_id)
    return {k: allv.get(k, FALLBACK.get(k, "")) for k in BRAND_KEYS}


def read_all_with_source(conn: Any, principal: Principal) -> dict:
    """管理侧读：给全部键值 + 来源（配置表 or 兜底）。"""
    rows = conn.execute(text(
        "SELECT setting_key, setting_value, value_type, description, is_brand, "
        "       updated_at, updated_by FROM app_settings "
        "WHERE organization_id = :o ORDER BY is_brand DESC, setting_key"
    ), {"o": principal.organization_id}).all()
    items = []
    seen = set()
    for r in rows:
        seen.add(r.setting_key)
        items.append({
            "key": r.setting_key, "value": r.setting_value,
            "type": r.value_type, "description": r.description,
            "brand": bool(r.is_brand), "source": "config_table",
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "updated_by": r.updated_by,
        })
    for k, v in FALLBACK.items():
        if k not in seen:
            items.append({"key": k, "value": v, "type": "string", "description": "",
                          "brand": k in BRAND_KEYS, "source": "code_fallback",
                          "updated_at": None, "updated_by": None})
    return {"items": items, "count": len(items),
            "cache_ttl_seconds": CACHE_TTL_SECONDS,
            "note": "改完最多 %d 秒生效；颜色与字体要刷新页面才看得到" % CACHE_TTL_SECONDS}


def write(conn: Any, principal: Principal, key: str, value: str) -> dict:
    """改一个配置项。白名单 + 范围校验，不认识的键一律拒。"""
    k = (key or "").strip()
    if k not in WRITABLE_KEYS:
        raise CubeError("INVALID_ARGUMENT",
                        "不认识的配置项：%s。可写的键：%s"
                        % (k or "(空)", "、".join(sorted(WRITABLE_KEYS))))
    v = ("" if value is None else str(value)).strip()
    if k in LIMITS:
        lo, hi = LIMITS[k]
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise CubeError("INVALID_ARGUMENT", "%s 必须是整数，收到的是「%s」" % (k, v))
        if n < lo or n > hi:
            raise CubeError("INVALID_ARGUMENT",
                            "%s 必须在 %d 到 %d 之间，收到 %d" % (k, lo, hi, n))
        v = str(n)
    elif k == "ui.theme":
        # 主题是封闭取值：写错一个字母页面就变成"既不浅也不深"的怪状态。
        # 与其让前端猜，不如在写接口这层就挡住。
        if v not in ("light", "dark"):
            raise CubeError("INVALID_ARGUMENT",
                            "ui.theme 只能是 light 或 dark，收到「%s」" % v)
    else:
        if len(v) > 500:
            raise CubeError("INVALID_ARGUMENT", "%s 的值过长（最多 500 字）" % k)
        if len(v) == 0:
            raise CubeError("INVALID_ARGUMENT", "%s 不能设成空值" % k)

    conn.execute(text(
        "INSERT INTO app_settings (organization_id, setting_key, setting_value, "
        "                          updated_at, updated_by) "
        "VALUES (:o, :k, :v, now(), :by) "
        "ON CONFLICT (organization_id, setting_key) DO UPDATE "
        "SET setting_value = :v, updated_at = now(), updated_by = :by"),
        {"o": principal.organization_id, "k": k, "v": v, "by": principal.actor_id})
    # 只失效这一个企业的缓存，别的企业不受影响
    invalidate_cache(principal.organization_id)
    return {"key": k, "value": v, "updated_by": principal.actor_id,
            "organization_id": principal.organization_id,
            "effective_within_seconds": CACHE_TTL_SECONDS}


# 各配置项的类型与说明。**与 FALLBACK 一起构成唯一的默认值来源**：
# 建表播种、迁移、以及代码兜底，全部从这里派生，不允许在别处再写一份数。
SEED_META: dict[str, dict[str, Any]] = {
    "reminder.awaiting_submit_hours": {
        "type": "int", "brand": False,
        "desc": "等提交超时阈值（小时）。审核人待办里超过这个时长还没交的任务标记为已超时。"},
    "inbox.unread_preview": {"type": "int", "brand": False,
                             "desc": "收件箱未读事件预览条数。查活接口与收件箱读取共用此值。"},
    "tasks.default_page_size": {"type": "int", "brand": False,
                                "desc": "待办列表默认分页条数。"},
    "inbox.done_retention_days": {"type": "int", "brand": False,
                                  "desc": "收件箱已处理记录保留天数，超过的会被清理任务删除。"},
    "evidence.max_content_bytes": {"type": "int", "brand": False,
                                   "desc": "成果正文单次返回字节上限。超过则要求分段读取。"},
    "evidence.max_original_bytes": {"type": "int", "brand": False,
                                    "desc": "证据原件上传大小上限（字节）。"},
    "brand.product_name": {"type": "string", "brand": True,
                           "desc": "产品名称。前端页面标题、登录页、页签统一取这个值。"},
    "brand.logo_url": {"type": "string", "brand": True,
                       "desc": "主 logo 地址（相对站点根或绝对 URL）。"},
    "brand.logo_white_url": {"type": "string", "brand": True,
                             "desc": "深色背景下的白色 logo 地址。"},
    "brand.color_primary": {"type": "string", "brand": True,
                            "desc": "主色（标题/强调）。改了要重启服务：样式表是静态 CSS。"},
    "brand.color_accent": {"type": "string", "brand": True,
                           "desc": "强调色/品牌红。改了要重启服务。"},
    "brand.font_sans": {"type": "string", "brand": True,
                        "desc": "正文字体族。改了要重启服务。"},
    "ui.theme": {"type": "string", "brand": True,
                 "desc": "界面主题：light=浅色 / dark=深色驾驶舱。前端启动时读取并切换，刷新页面生效。"},
    "ui.text.plan.review": {"type": "string", "brand": True,
                            "desc": "计划待审核时，列表里那句话（给人看的状态说明）。"},
    "ui.text.plan.review_action": {"type": "string", "brand": True,
                                   "desc": "计划待审核时右侧的动作文字（如「去审核」）。"},
    "ui.text.change.review": {"type": "string", "brand": True,
                              "desc": "要求变更待审核时的状态说明。"},
    "ui.text.authorize.missing": {"type": "string", "brand": True,
                                  "desc": "等授权且缺手续时的前缀（如「还没」）。"},
    "ui.text.authorize.ready": {"type": "string", "brand": True,
                                "desc": "等授权但手续已齐时的说明。"},
    "ui.text.authorize.action": {"type": "string", "brand": True,
                                 "desc": "等授权时的动作文字（如「去确认」）。"},
    "ui.text.apply": {"type": "string", "brand": True,
                      "desc": "审核已过、等待应用变更时的说明。"},
    "ui.text.apply_action": {"type": "string", "brand": True,
                             "desc": "应用变更的动作文字（如「去应用」）。"},
    "ui.text.waiting": {"type": "string", "brand": True,
                        "desc": "已在等别人处理时的说明。"},
    "ui.text.view_action": {"type": "string", "brand": True,
                            "desc": "只能查看时的动作文字（如「去看」）。"},
}


def ensure_seed(conn: Any, organization_id: str) -> dict:
    """把默认值写进**某个企业**的配置表。**唯一来源是 FALLBACK + SEED_META**，幂等。

    新企业初始化时调它；已有键不覆盖（不冲掉已改过的值）。
    """
    inserted = 0
    for key, meta in SEED_META.items():
        value = FALLBACK[key]
        r = conn.execute(text(
            "INSERT INTO app_settings (organization_id, setting_key, setting_value, "
            "                          value_type, description, is_brand) "
            "VALUES (:o, :k, :v, :t, :d, :b) "
            "ON CONFLICT (organization_id, setting_key) DO NOTHING"),
            {"o": organization_id, "k": key, "v": value, "t": meta["type"],
             "d": meta["desc"], "b": meta["brand"]})
        inserted += (r.rowcount or 0)
    return {"inserted": inserted, "total_keys": len(SEED_META),
            "organization_id": organization_id}
