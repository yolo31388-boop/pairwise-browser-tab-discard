"""标签休眠恢复与输入法草稿：核心实现。

修复点：
- 还原按稳定锚点：滚动位置记为「锚点元素 + 元素内偏移比例」，
  图片懒加载重新触发布局时，还原目标仍跟随锚点而不是旧像素坐标。
- 草稿按输入法安全点：仅在未处于输入法组合（composition）状态时
  落盘草稿；组合进行中保留上一份安全快照，重开不会出现首字变拼音。
- 会话按固定标记保序：写会话时记录显式序号与 pinned 标记，
  恢复时按序号排序、按标记还原固定标签，不再错乱或丢固定态。
- 登录态按广播同步：同一站点（origin）的标签共享登录态，
  任一标签登出立即广播，其余标签同步失效。
- 唤醒按分批调度：恢复大量标签时按优先级分批唤醒，
  每批让出主线程，避免一次性唤醒卡住主线程。
- 休眠按可见性策略：仅休眠长期不可见且空闲的标签；
  固定、有声、正在输入的标签永不休眠。
"""

from __future__ import annotations

import hashlib
import json

# ---------------------------------------------------------------------------
# 数据模型（用 dict 表示一个标签，字段齐全即可，缺省值由 _normalize 补齐）
# ---------------------------------------------------------------------------

_TAB_DEFAULTS = {
    "id": None,
    "url": "about:blank",
    "origin": "about:blank",
    "title": "",
    "pinned": False,
    "visible": False,
    "audible": False,
    "sleeping": False,
    "idle_seconds": 0,
    "last_active": 0,          # 单调递增的逻辑时间戳，越大越近
    "scroll_y": 0,             # 旧式像素滚动位置（仅作兜底）
    "anchor": None,            # {"element": "css 选择器", "ratio": 0..1}
    "draft": "",               # 当前草稿文本
    "draft_snapshot": "",      # 上一份输入法安全点快照
    "ime_composing": False,    # 是否处于输入法组合状态
    "auth": "anonymous",       # anonymous / logged-in
}

# 休眠策略参数
IDLE_THRESHOLD_S = 900         # 不可见且空闲超过 15 分钟才允许休眠
# 唤醒调度参数
WAKE_BATCH_SIZE = 8            # 每批最多唤醒的标签数


def _normalize(tab, index=0):
    """补齐标签缺省字段，返回新 dict。"""
    t = dict(_TAB_DEFAULTS)
    t.update(tab or {})
    if t["id"] is None:
        t["id"] = "tab-%d" % index
    if t["origin"] == "about:blank" and "://" in str(t["url"]):
        t["origin"] = str(t["url"]).split("/")[2]
    return t


def _sample_tabs(n=3):
    """生成 n 个示例标签，覆盖固定/休眠/草稿/登录态等典型场景。"""
    n = max(1, int(n))
    samples = []
    for i in range(n):
        samples.append(_normalize({
            "id": "tab-%d" % i,
            "url": "https://example.com/page-%d" % i,
            "origin": "example.com",
            "title": "Page %d" % i,
            "pinned": i == 0,
            "visible": i == 0,
            "sleeping": i >= 2,
            "idle_seconds": 2000 if i >= 2 else 0,
            "last_active": n - i,
            "scroll_y": 1200 + i * 100,
            "anchor": {"element": "#article > p:nth-of-type(%d)" % (i + 2),
                       "ratio": 0.4},
            "draft": "未提交的草稿 %d" % i,
            "draft_snapshot": "未提交的草稿 %d" % i,
            "auth": "logged-in",
        }, i))
    return samples


def _as_tabs(x):
    """把入参统一成标签列表：int -> 示例标签；list -> 规范化；dict -> 取 tabs。"""
    if x is None or isinstance(x, int):
        return _sample_tabs(x if isinstance(x, int) else 3)
    if isinstance(x, dict) and "tabs" in x:
        x = x["tabs"]
    return [_normalize(t, i) for i, t in enumerate(x)]


# ---------------------------------------------------------------------------
# 1. 还原按稳定锚点
# ---------------------------------------------------------------------------

def tab_restore_anchor(tabs=None):
    """为每个标签生成滚动还原计划。

    优先使用稳定锚点（元素选择器 + 元素内偏移比例），
    懒加载导致布局变化时仍还原到同一内容位置；
    没有锚点时退化为像素坐标并标记 degraded。
    """
    plan = {}
    for t in _as_tabs(tabs):
        if t["anchor"] and t["anchor"].get("element"):
            plan[t["id"]] = {
                "mode": "anchor",
                "element": t["anchor"]["element"],
                "ratio": t["anchor"].get("ratio", 0.0),
                "degraded": False,
            }
        else:
            plan[t["id"]] = {
                "mode": "pixel",
                "scroll_y": t["scroll_y"],
                "degraded": True,
            }
    return plan


# ---------------------------------------------------------------------------
# 2. 草稿按输入法安全点
# ---------------------------------------------------------------------------

def tab_draft_safe_point(tabs=None):
    """按输入法安全点落盘草稿。

    处于 IME 组合状态（ime_composing）的标签不落盘当前文本，
    继续保留上一份安全快照，避免重开后第一个字变成拼音。
    """
    result = {}
    for t in _as_tabs(tabs):
        if t["ime_composing"]:
            result[t["id"]] = {
                "saved": t["draft_snapshot"],
                "pending": t["draft"],
                "safe_point": False,
            }
        else:
            result[t["id"]] = {
                "saved": t["draft"],
                "pending": "",
                "safe_point": True,
            }
    return result


# ---------------------------------------------------------------------------
# 3. 会话按固定标记保序
# ---------------------------------------------------------------------------

def tab_session_order(tabs=None):
    """序列化会话：每条记录带显式序号与 pinned 标记。

    恢复时按 index 排序即可还原原始顺序，
    pinned 标记随记录持久化，固定标签不会被当成普通标签。
    """
    session = []
    for i, t in enumerate(_as_tabs(tabs)):
        session.append({
            "index": i,
            "id": t["id"],
            "url": t["url"],
            "pinned": bool(t["pinned"]),
            "sleeping": bool(t["sleeping"]),
        })
    return session


# ---------------------------------------------------------------------------
# 4. 登录态按广播同步
# ---------------------------------------------------------------------------

def tab_auth_broadcast(tabs=None, event=None):
    """把登录态变更广播给同站点的所有标签。

    event: {"origin": ..., "auth": "anonymous" | "logged-in"}
    缺省时取第一个标签的 origin 并广播登出。
    """
    tabs = _as_tabs(tabs)
    if event is None:
        event = {"origin": tabs[0]["origin"], "auth": "anonymous"}
    updated = []
    for t in tabs:
        if t["origin"] == event["origin"] and t["auth"] != event["auth"]:
            t["auth"] = event["auth"]
            updated.append(t["id"])
    return {
        "origin": event["origin"],
        "auth": event["auth"],
        "updated": updated,
        "tabs": tabs,
    }


# ---------------------------------------------------------------------------
# 5. 唤醒按分批调度
# ---------------------------------------------------------------------------

def tab_wake_schedule(tabs=None, batch_size=WAKE_BATCH_SIZE):
    """把待唤醒标签切成若干批，分批唤醒避免主线程长任务。

    优先级：可见标签 > 固定标签 > 最近活跃（last_active 大者优先）。
    """
    tabs = _as_tabs(tabs)
    pending = [t for t in tabs if t["sleeping"]]
    pending.sort(key=lambda t: (not t["visible"], not t["pinned"],
                                -t["last_active"], t["id"]))
    batches = []
    for i in range(0, len(pending), max(1, batch_size)):
        batches.append([t["id"] for t in pending[i:i + batch_size]])
    return batches


# ---------------------------------------------------------------------------
# 6. 休眠按可见性策略
# ---------------------------------------------------------------------------

def tab_sleep_policy(tabs=None, idle_threshold_s=IDLE_THRESHOLD_S):
    """按可见性策略挑选应当休眠的标签。

    永不休眠：可见、固定、有声、正在输入法组合的标签。
    """
    sleep, keep = [], []
    for t in _as_tabs(tabs):
        protected = (t["visible"] or t["pinned"] or t["audible"]
                     or t["ime_composing"])
        if not protected and not t["sleeping"] \
                and t["idle_seconds"] >= idle_threshold_s:
            sleep.append(t["id"])
        else:
            keep.append(t["id"])
    return {"sleep": sleep, "keep": keep}


# ---------------------------------------------------------------------------
# 管线：load -> build -> render -> validate -> metrics -> audit
# ---------------------------------------------------------------------------

def load_tabs(source=None):
    """加载标签数据：int/None -> 示例；list -> 原样；dict -> 取 tabs；
    str -> 按 JSON 文件路径读取。"""
    if isinstance(source, str):
        with open(source, "r", encoding="utf-8") as f:
            source = json.load(f)
    return _as_tabs(source)


def build_tabs(specs=None):
    """把原始规格规范化为完整标签记录，并保证 id 唯一。"""
    tabs = _as_tabs(specs)
    seen = set()
    for i, t in enumerate(tabs):
        if t["id"] in seen:
            t["id"] = "%s#%d" % (t["id"], i)
        seen.add(t["id"])
    return tabs


def render_tabs(tabs=None):
    """把标签条渲染为确定性文本，一行一个标签。"""
    lines = []
    for t in _as_tabs(tabs):
        flags = []
        if t["pinned"]:
            flags.append("pinned")
        if t["sleeping"]:
            flags.append("sleeping")
        if t["visible"]:
            flags.append("visible")
        suffix = (" [%s]" % ",".join(flags)) if flags else ""
        lines.append("%s %s%s" % (t["id"], t["url"], suffix))
    return "\n".join(lines)


def validate_tabs(tabs=None):
    """校验标签不变量，返回问题列表（空列表表示通过）。"""
    issues = []
    tabs = _as_tabs(tabs)
    ids = [t["id"] for t in tabs]
    if len(ids) != len(set(ids)):
        issues.append("duplicate tab ids")
    for t in tabs:
        if t["pinned"] and t["sleeping"]:
            issues.append("pinned tab sleeping: %s" % t["id"])
        if t["visible"] and t["sleeping"]:
            issues.append("visible tab sleeping: %s" % t["id"])
        if t["anchor"] is None and t["scroll_y"] < 0:
            issues.append("negative scroll without anchor: %s" % t["id"])
    return issues


def metrics_tabs(tabs=None):
    """统计标签条指标。"""
    tabs = _as_tabs(tabs)
    return {
        "total": len(tabs),
        "pinned": sum(1 for t in tabs if t["pinned"]),
        "sleeping": sum(1 for t in tabs if t["sleeping"]),
        "visible": sum(1 for t in tabs if t["visible"]),
        "with_draft": sum(1 for t in tabs if t["draft"]),
        "composing": sum(1 for t in tabs if t["ime_composing"]),
        "degraded_restore": sum(
            1 for p in tab_restore_anchor(tabs).values() if p["degraded"]),
    }


def audit_tabs(tabs=None):
    """综合体检：不变量校验 + 策略预演 + 指标。"""
    tabs = _as_tabs(tabs)
    issues = validate_tabs(tabs)
    policy = tab_sleep_policy(tabs)
    return {
        "ok": not issues,
        "issues": issues,
        "would_sleep": policy["sleep"],
        "wake_batches": len(tab_wake_schedule(tabs)),
        "metrics": metrics_tabs(tabs),
    }


# ---------------------------------------------------------------------------
# 兜底 / 确定性 / 重放
# ---------------------------------------------------------------------------

def fallback_tabs(tabs=None):
    """兜底还原计划：只包含缺少锚点、退化为像素还原的标签。"""
    plan = tab_restore_anchor(tabs)
    return {tid: p for tid, p in plan.items() if p["degraded"]}


def determinism_tabs(tabs=None):
    """会话序列化的确定性指纹：同样的标签列表必得同样的哈希。"""
    session = tab_session_order(tabs)
    blob = json.dumps(session, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def replay_tabs(session=None):
    """从会话快照重放标签条：按 index 排序，按 pinned 还原固定标记。"""
    if session is None or isinstance(session, int):
        session = tab_session_order(_sample_tabs(session or 3))
    entries = sorted(session, key=lambda e: e["index"])
    tabs = []
    for e in entries:
        tabs.append(_normalize({
            "id": e["id"],
            "url": e["url"],
            "pinned": bool(e.get("pinned")),
            "sleeping": bool(e.get("sleeping")),
        }))
    return tabs
