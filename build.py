# -*- coding: utf-8 -*-
"""
每日新闻联播文字版脚本（GitHub Actions 版）

── 2026-11-30 修复「同一天推两条飞书」─────────────────────────────────────
事故复盘（run 46415436769 → 46418354645）：
  · 20:06 那一轮运行，央视网当日页面还没更新完（只有 8 条、没有整期视频链接），
    20:20 触到 HARD_DEADLINE 兜底 → 把「半截」内容推了出去；
  · 20:24 那一轮运行，页面已完整（15 条 + 整期视频），而旧逻辑只比较
    「归档里的条数 < 新抓到的条数」就再补推一条带「（补全版）」的卡片。
  两个机制叠加 = 一天两条飞书消息。

修复后的四条铁律：
  1. 一天只推一次。以 state/delivered.json（持久投递状态）+ 归档 HTML 内嵌
     <meta name="news-daily-delivered">（双锚点）判定「今天是否已投递」，
     当天被触发十几次也只会有一条飞书消息。
  2. 补全不再二次推送。央视网事后补上的条目只「静默更新归档」，飞书不再打扰。
  3. 完整版识别不再写死 19:00。改为按 <i class="sql0"> 标记 + 标题
     《新闻联播》 YYYYMMDD HH:MM 识别，兼容 21:00 重播日（11 月有 7 天是 21:00）。
  4. 等不到完整就不推。单轮运行最多等 WAIT_MINUTES 分钟，没等到就退出，
     交给下一轮继续等；宁可晚推，也不再推半截。
"""

import base64
import hashlib
import hmac
import html as html_mod
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
STATE_PATH = REPO_ROOT / "state" / "delivered.json"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}


def beijing_now():
    """GitHub runner 跑在 UTC，统一换算成北京时间（无夏令时，固定 +8）。

    用北京时间定「今天」非常重要：否则 00:00-08:00（北京）之间的运行会把日期算成前一天。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)


def log(*a):
    print(f"[{beijing_now().strftime('%H:%M:%S')} 北京]", *a, flush=True)


def _hhmm(value, default):
    """解析 "HH:MM" 形式的配置，失败时用默认值。"""
    try:
        h, m = str(value).split(":")
        return int(h), int(m)
    except Exception:
        return default


def http_get(url, timeout=25, retries=3):
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                return r.read()
        except Exception as e:
            last_err = e
            log(f"  请求第 {i+1} 次失败: {e}")
            if i < retries - 1:
                time.sleep(3)
    raise last_err


# ---------- 抓新闻联播节目单 ----------

# 整期完整视频的标题形如： 《新闻联播》 20261130 19:00  /  《新闻联播》 20261119 21:00
# 21:00 是央视的重播时段，写死 19:00 会把整期视频当成一条普通新闻塞进列表（条目虚增 1）。
FULL_TITLE_RE = re.compile(r"《\s*新闻联播\s*》\s*\d{8}")


def _is_full_title(title):
    """标题是否是「整期完整视频」条目。"""
    return bool(FULL_TITLE_RE.search(title or ""))


def fetch_xwlb_items(target):
    ymd = target.strftime("%Y%m%d")
    url = f"https://tv.cctv.com/lm/xwlb/day/{ymd}.shtml"
    log(f"抓取: {url}")
    raw = http_get(url).decode("utf-8", "ignore")
    log(f"  页面长度: {len(raw)}")

    pattern = re.compile(
        r'<a\s+href="(https://tv\.cctv\.com/[^"]+)"[^>]*title="([^"]+)"[^>]*>\s*'
        r'<i class="(sql\d+)">[^<]*</i>([^<]*)</a>',
        re.S,
    )

    full_link, items = None, []
    for m in pattern.finditer(raw):
        href, title_attr, sql_class, after_i = m.groups()
        title = (after_i or title_attr).strip() or title_attr.strip()
        title = re.sub(r"^\[视频\]", "", title).strip()
        # 整期视频：<i class="sql0">，或标题形如《新闻联播》 20261130 19:00 / 21:00
        if sql_class == "sql0" or _is_full_title(title):
            if full_link is None:
                full_link = href
            continue
        if title:
            items.append({"title": title, "url": href})

    # 备用正则: 如果主正则没匹配到, 用更宽松的
    if not items:
        for m in re.finditer(
            r'<a\s+href="(https://tv\.cctv\.com/20\d\d/[^"]+)"[^>]*title="([^"]+)"', raw
        ):
            href, t = m.group(1), re.sub(r"^\[视频\]", "", m.group(2)).strip()
            if _is_full_title(t):
                if full_link is None:
                    full_link = href
                continue
            if t:
                items.append({"title": t, "url": href})

    log(f"  抓到 {len(items)} 条（整期视频链接: {'有' if full_link else '无'}）")
    return full_link, items


# ---------- 完整性判定（核心：等联播真的播完再推） ----------
#
# 背景：央视网当日节目单是「边播边传」——整期视频和每条新闻的切片是陆续上线的。
# 2026-11-12 就是 19:30 抓到 6 条（联播还没播完）就推了，之后央视网又上了
# 「晋谒衣冠冢仪式」「联播快讯」2 条，导致推送漏稿。
# 2026-11-30 则是反过来：20:20 兜底推了半截，20:24 页面完整后又补推一条。
#
# 判定「已经齐了」的条件（全部满足才算完整）：
#   1) 整期视频链接已出现 —— 《新闻联播》YYYYMMDD HH:MM，央视网在**整期播完**
#      之后才发布这条，是最可靠的「节目已结束」信号；
#   2) 当前时间 >= MIN_READY —— 兜住「整期链接提前挂出」的极端情况；
#   3) 条目连续 STABLE_SECONDS 秒没有变化 —— 兜住「切片还在陆续上传」；
#   4) 条目数不少于上一期的 MIN_RATIO —— 兜住「整期链接挂出但正文还没贴完」。
# 兜底：到 HARD_DEADLINE（北京）还没齐就退出本轮，交给下一轮继续等；
#       宁可晚推，也不再推半截（推半截正是「一天两条」的祸根）。

MIN_READY = os.environ.get("MIN_READY", "19:36")          # 早于此时间绝不判定齐全
HARD_DEADLINE = os.environ.get("HARD_DEADLINE", "22:30")  # 硬截止时间（北京）
WAIT_MINUTES = int(os.environ.get("WAIT_MINUTES", "30"))   # 单轮最多等多久（到点不齐全就退出）
RECOVERY_WAIT_MINUTES = int(os.environ.get("RECOVERY_WAIT_MINUTES", "10"))  # 补推模式最多等多久
STABLE_SECONDS = int(os.environ.get("STABLE_SECONDS", "90"))   # 条目需稳定多久
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))       # 轮询间隔
MIN_RATIO = float(os.environ.get("MIN_RATIO", "0.5"))          # 相对上一期的条数下限
LIVE_START_HOUR = int(os.environ.get("LIVE_START_HOUR", "19"))  # >= 该钟点按「今天」处理，否则补推昨天


def _looks_truncated(count, prev_count):
    """条目数明显少于上一期 —— 多半是页面还没贴完，不算完整。"""
    if not prev_count or prev_count < 8:
        return False
    return count < prev_count * MIN_RATIO


def wait_for_complete(target, mode="live", prev_count=None):
    """轮询当日节目单，直到「整期视频已上线 + 条目稳定」。

    mode="live"     → 目标就是今天，要等 MIN_READY 之后才可能判齐全；
    mode="recovery" → 目标是昨天（补推），联播早就播完，不需要等 MIN_READY。

    返回 (full_link, items, reason, complete, pushable)：
      complete=True  → 正常齐全，可以放心推送；
      pushable=True  → 本轮允许推送（含兜底情形）；
      pushable=False → 页面疑似还没贴完，本轮只更新归档、不推送，留给下一轮。
    """
    mh, mm = _hhmm(MIN_READY, (19, 36))
    dh, dm = _hhmm(HARD_DEADLINE, (22, 30))
    now = beijing_now()
    min_ready = now.replace(hour=mh, minute=mm, second=0, microsecond=0)
    hard = now.replace(hour=dh, minute=dm, second=0, microsecond=0)
    give_up = min(hard, now + timedelta(minutes=WAIT_MINUTES))

    if mode == "recovery" or mode == "manual":
        min_ready = now.replace(hour=0, minute=0, second=0, microsecond=0)
        give_up = min(give_up, now + timedelta(minutes=RECOVERY_WAIT_MINUTES))

    log(f"等待节目单齐全（整期视频上线 + 条目稳定 {STABLE_SECONDS}s），"
        f"兜底截止 {give_up:%H:%M}，模式 {mode}")

    last_sig, stable_since = None, None
    full_link, items = None, []
    stable = 0
    while True:
        try:
            full_link, items = fetch_xwlb_items(target)
        except Exception as e:
            log(f"  抓取异常: {e}")
            items = []

        now = beijing_now()
        if items:
            sig = tuple(it["title"] for it in items)
            if sig != last_sig:
                last_sig, stable_since = sig, now
                log(f"  当前 {len(items)} 条（整期视频: {'有' if full_link else '无'}），重新计时")
            stable = (now - stable_since).total_seconds()

            if full_link and now >= min_ready and stable >= STABLE_SECONDS:
                if _looks_truncated(len(items), prev_count):
                    log(f"  条目数 {len(items)} 明显少于上一期 {prev_count} 条，"
                        f"判定页面可能仍未贴完，继续等")
                else:
                    return (full_link, items,
                            f"联播已播完：整期视频已上线，{len(items)} 条已稳定 {int(stable)}s",
                            True, True)

        if now >= give_up:
            if not items:
                return None, [], "兜底时间到，仍无可解析条目", False, False
            # 撞上截止时间时再做一次稳定性确认（起跑就收尾的场景最容易误推半截）
            stable_ok = stable >= STABLE_SECONDS
            if not stable_ok:
                time.sleep(min(STABLE_SECONDS, 120))
                try:
                    fl2, items2 = fetch_xwlb_items(target)
                except Exception:
                    fl2, items2 = None, []
                if items2 and len(items2) == len(items):
                    items, full_link = items2, fl2
                    stable_ok = True
            if stable_ok and full_link and not _looks_truncated(len(items), prev_count):
                return (full_link, items,
                        f"兜底时间 {give_up:%H:%M} 到，按现有 {len(items)} 条推送"
                        f"（整期视频: {'有' if full_link else '无'}）",
                        False, True)
            # 整期视频还没上线 / 页面还在变 —— 本轮不推，宁可晚推也不推半截
            reason = (f"兜底时间 {give_up:%H:%M} 到，整期视频链接仍未上线"
                      f"（{len(items)} 条），本轮不推送，留待下一轮")
            if full_link:
                reason = (f"兜底时间 {give_up:%H:%M} 到，页面仍在变动"
                          f"（{len(items)} 条），本轮不推送，留待下一轮")
            return (full_link, items, reason, False, False)

        time.sleep(POLL_SECONDS)


def read_archived_count(path):
    """读已归档 HTML 里的「共 N 条」。不存在返回 None，存在但解析不出返回 -1。"""
    try:
        if not path.exists():
            return None
        m = re.search(r"共\s*(\d+)\s*条", path.read_text(encoding="utf-8"))
        return int(m.group(1)) if m else -1
    except Exception:
        return None


# ---------- 投递状态（幂等锚点） ----------

def fingerprint(items):
    """条目指纹：用来判断「内容相对上次有没有变」。"""
    h = hashlib.sha1()
    for it in items:
        h.update((it.get("title") or "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def load_state():
    data = {"days": {}, "updated_at": ""}
    try:
        if STATE_PATH.exists():
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("days"), dict):
                data["days"] = raw["days"]
                data["updated_at"] = raw.get("updated_at", "")
    except Exception as e:
        log(f"[WARN] 状态文件读取失败，按空状态处理: {e}")
    return data


def save_state(state):
    state["updated_at"] = beijing_now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_record(rec):
    """兼容 11-12 重写前的旧状态格式。"""
    if not isinstance(rec, dict):
        return {}
    out = dict(rec)
    if "status" not in out:
        if out.get("notified"):
            out["status"] = "sent"
        elif out.get("done"):
            out["status"] = "archived"
        else:
            out["status"] = "pending"
    return out


def read_html_marker(path):
    """读归档 HTML 里的投递标记（第二个幂等锚点）。"""
    try:
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    m = re.search(r'<meta name="news-daily-delivered" content="([^"]*)"', text)
    if not m:
        return None
    c = re.search(r'<meta name="news-daily-count" content="(\d+)"', text)
    return {"at": m.group(1), "count": int(c.group(1)) if c else -1}


# ---------- 渲染 ----------

def render_day_html(target, full_link, items, delivered_at=None):
    cn = f"{target.year}年{target.month}月{target.day}日"
    rows = []
    for i, it in enumerate(items, 1):
        rows.append(
            f'<li class="item"><span class="num">{i:02d}</span>'
            f'<a href="{html_mod.escape(it["url"])}" target="_blank">{html_mod.escape(it["title"])}</a></li>'
        )
    full = (
        f'<p class="full">完整节目视频: <a href="{html_mod.escape(full_link)}" target="_blank">央视网点播页</a></p>'
        if full_link else ""
    )
    metas = [
        f'<meta name="news-daily-date" content="{target:%Y-%m-%d}">',
        f'<meta name="news-daily-count" content="{len(items)}">',
        f'<meta name="news-daily-fingerprint" content="{fingerprint(items)}">',
    ]
    if delivered_at:
        metas.append(f'<meta name="news-daily-delivered" content="{html_mod.escape(delivered_at)}">')
    footer = f"共 {len(items)} 条 · 由 news_daily 自动生成"
    if delivered_at:
        footer += f" · 已推送 {html_mod.escape(delivered_at)}"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>新闻联播 {cn}</title>
{chr(10).join(metas)}
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;max-width:820px;margin:40px auto;padding:0 20px;color:#222;line-height:1.7}}
h1{{font-size:22px;border-left:4px solid #c00;padding-left:10px}}
.meta{{color:#888;font-size:13px;margin-bottom:24px}}
.full{{background:#f6f6f6;padding:10px 14px;border-radius:6px;font-size:14px}}
ol{{padding-left:0;list-style:none}}
.item{{padding:10px 0;border-bottom:1px solid #eee;display:flex;gap:12px;align-items:baseline}}
.num{{color:#c00;font-weight:700;font-size:14px;min-width:28px}}
a{{color:#1a5fb4;text-decoration:none}}a:hover{{text-decoration:underline}}
footer{{margin-top:30px;color:#aaa;font-size:12px}}
</style></head><body>
<h1>新闻联播 · {cn}</h1>
<div class="meta">来源: 央视网 tv.cctv.com/lm/xwlb · 自动整理</div>
{full}
<ol>{chr(10).join(rows)}</ol>
<footer>{footer}</footer>
</body></html>"""


def collect_entries():
    """从 README 表格解析出 {YYYY-MM-DD: {date_cn, path, count}}。"""
    out = {}
    readme_path = REPO_ROOT / "README.md"
    if not readme_path.exists():
        return out
    try:
        old = readme_path.read_text(encoding="utf-8")
    except Exception:
        return out
    for m in re.finditer(r"\|\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*\|\s*(\d+)\s*\|", old):
        y, mo, d, cnt = m.groups()
        key = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
        out[key] = {
            "date_cn": f"{int(y)}年{int(mo)}月{int(d)}日",
            "path": f"{int(y)}年/{int(mo)}月/{int(d):02d}.html",
            "count": int(cnt),
        }
    return out


def _sorted_entries(entries):
    return [entries[k] for k in sorted(entries.keys(), reverse=True)]


def render_index_html(entries):
    rows = []
    for e in _sorted_entries(entries):
        rows.append(
            f'<tr><td><a href="./{urllib.parse.quote(e["path"], safe="/")}">{html_mod.escape(e["date_cn"])}</a></td>'
            f'<td style="text-align:center">{e["count"]} 条</td></tr>'
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日新闻联播文字版归档</title>
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;max-width:820px;margin:40px auto;padding:0 20px;color:#222}}
h1{{font-size:22px;border-left:4px solid #c00;padding-left:10px}}
table{{width:100%;border-collapse:collapse;margin-top:20px}}
td{{padding:10px 8px;border-bottom:1px solid #eee}}
a{{color:#1a5fb4;text-decoration:none}}
.meta{{color:#888;font-size:13px}}
</style></head><body>
<h1>每日新闻联播文字版归档</h1>
<div class="meta">来源: 央视网 · 每日自动更新 · 共 {len(entries)} 期</div>
<table><thead><tr><th>日期</th><th style="width:100px;text-align:center">条数</th></tr></thead>
<tbody>{chr(10).join(rows)}</tbody></table>
</body></html>"""


def extract_extra_sections(old_md):
    """取出 README 表格之后的自定义章节（避免每次重写都把手写说明抹掉）。"""
    if not old_md:
        return ""
    lines = old_md.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("## ") and line.strip() != "## 说明":
            return "\n".join(lines[i:]).strip() + "\n"
    return ""


def render_readme(entries, extra=""):
    lines = ["# 每日新闻联播文字版归档", "",
             f"> 来源: 央视网 · 每日自动更新（北京时间） · 共 {len(entries)} 期",
             "", "| 日期 | 条数 | 文字版 |", "|---|---:|---|"]
    for e in _sorted_entries(entries):
        lines.append(
            f"| {e['date_cn']} | {e['count']} | [查看](./{urllib.parse.quote(e['path'], safe='/')}) |"
        )
    lines += ["", "## 说明", "",
              "- 每天由 GitHub Actions 自动抓取央视网当日《新闻联播》节目单",
              "- 开启 GitHub Pages 后, 根目录 index.html 即为归档主页",
              "- 飞书群推送通过仓库 Secret `FEISHU_WEBHOOK` 配置",
              "- **一天只推送一条飞书消息**：投递状态记录在 `state/delivered.json`，",
              "  并在归档 HTML 里内嵌 `news-daily-delivered` 标记作为第二重幂等锚点",
              "- 央视网事后补稿只静默更新归档（页面与 README），不再补推第二条飞书消息",
              ""]
    if extra:
        lines += [extra.rstrip(), ""]
    return "\n".join(lines)


def write_archive(target, full_link, items, delivered_at=None):
    """写归档页 + 主页 + README。delivered_at 非空表示这次内容已经推送过。"""
    key = f"{target:%Y-%m-%d}"
    rel_path = f"{target.year}年/{target.month}月/{target.day:02d}.html"
    day_file = REPO_ROOT / rel_path
    day_file.parent.mkdir(parents=True, exist_ok=True)
    day_file.write_text(
        render_day_html(target, full_link, items, delivered_at=delivered_at),
        encoding="utf-8",
    )

    entries = collect_entries()
    entries[key] = {
        "date_cn": f"{target.year}年{target.month}月{target.day}日",
        "path": rel_path,
        "count": len(items),
    }
    (REPO_ROOT / "index.html").write_text(render_index_html(entries), encoding="utf-8")

    readme_path = REPO_ROOT / "README.md"
    extra = extract_extra_sections(
        readme_path.read_text(encoding="utf-8") if readme_path.exists() else "")
    readme_path.write_text(render_readme(entries, extra=extra), encoding="utf-8")
    return day_file


def maybe_write_archive(target, full_link, items, delivered_at=None):
    """只有条目数不减少时才覆盖归档 —— 避免用残缺页盖掉已经完整的归档。

    返回 True 表示归档确实被更新了。
    """
    day_file = REPO_ROOT / f"{target.year}年/{target.month}月/{target.day:02d}.html"
    archived = read_archived_count(day_file)
    if archived is not None and archived >= 0 and len(items) < archived:
        log(f"  归档已有 {archived} 条，新抓到的 {len(items)} 条更少，保留原归档")
        return False
    write_archive(target, full_link, items, delivered_at=delivered_at)
    return True


# ---------- 飞书 ----------

def gen_feishu_sign(secret, timestamp):
    """飞书自定义机器人「签名校验」算法: key = timestamp + "\\n" + secret, 空消息体."""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def post_feishu(webhook, payload, max_retry=3):
    """发送 payload 并校验飞书业务返回码。返回 (ok, reason, ambiguous)。

    ambiguous=True 表示「结果不确定」——请求可能已经送达，只是没收到回执
    （网络超时、5xx）。这种情况下绝不能重推，否则会一天两条。

    重试策略（对齐 FXmonkey/workbuddy_auto_checkin 的做法）:
      - 网络异常 / HTTP 5xx → 退避重试，瞬时故障自愈
      - 飞书业务拒绝（code != 0，如 19001 地址无效、签名校验失败）→ 不重试，
        原因带改法返回（重试无用）
    """
    data = json.dumps(payload).encode("utf-8")
    attempt = 0
    while True:
        attempt += 1
        try:
            req = urllib.request.Request(
                webhook, data=data, method="POST",
                headers={"Content-Type": "application/json", "User-Agent": UA["User-Agent"]},
            )
            with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
                code = body.get("code", body.get("StatusCode", 0))
                if code == 0:
                    return True, "", False
                return False, (
                    "飞书返回码 %s：%s（19001 多为 webhook 地址不对；"
                    "若机器人开了签名校验，请在仓库 Secret 配置 FEISHU_SECRET，"
                    "或重建机器人时不勾选签名校验）" % (code, body.get("msg", ""))
                ), False
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < max_retry:
                log(f"  [飞书] HTTP {e.code}, 退避后重试 ({attempt}/{max_retry})")
                time.sleep(2.0 * attempt)
                continue
            # 5xx = 可能已经送达（不确定）；4xx = 明确被拒（一定没送达）
            return False, f"HTTP {e.code}", e.code >= 500
        except Exception as e:
            if attempt < max_retry:
                log(f"  [飞书] 请求异常, 退避后重试 ({attempt}/{max_retry}): {e}")
                time.sleep(2.0 * attempt)
                continue
            return False, f"{type(e).__name__}: {e}", True


def _feishu_secret():
    secret = os.environ.get("FEISHU_SECRET", "").strip()
    return secret or None


def send_feishu(target, items, full_link):
    """推送到飞书自定义机器人（interactive 卡片消息）。

    返回 {"sent": bool, "ambiguous": bool, "reason": str}
      sent=True       → 明确送达；
      ambiguous=True  → 结果不确定，按「已送达」处理，绝不再推第二次。
    """
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        log("[WARN] 未设置 FEISHU_WEBHOOK, 跳过飞书推送")
        return {"sent": False, "ambiguous": False, "reason": "未配置 FEISHU_WEBHOOK"}

    cn = f"{target.year}年{target.month}月{target.day}日"
    md = [f"**共 {len(items)} 条**"]
    for i, it in enumerate(items, 1):
        md.append(f"{i}. [{it['title']}]({it['url']})")

    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(md)}}]
    if full_link:
        elements.append({"tag": "hr"})
        # 注意: note 元素内只允许 plain_text / lark_md / img 标签,
        # 不能直接用 {"tag": "a"}, 否则飞书报 11246 parse card json err
        elements.append({
            "tag": "note",
            "elements": [
                {"tag": "lark_md", "content": f"完整节目视频: [央视网点播页]({full_link})"},
            ],
        })

    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red",
                "title": {"tag": "plain_text", "content": f"📺 新闻联播 · {cn}"},
            },
            "elements": elements,
        },
    }
    secret = _feishu_secret()
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = gen_feishu_sign(secret, ts)

    ok, reason, ambiguous = post_feishu(webhook, payload)
    if ok:
        log("【飞书推送】成功")
    elif ambiguous:
        log(f"【飞书推送】结果不确定: {reason} —— 按已送达处理, 不再重推")
    else:
        log(f"【飞书推送】失败: {reason}")
    return {"sent": ok, "ambiguous": ambiguous, "reason": reason}


def send_feishu_error(err_msg):
    """抓取失败时也发飞书通知"""
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        return
    payload = {"msg_type": "text",
               "content": {"text": f"⚠️ 新闻联播抓取失败\n{err_msg}"}}
    secret = _feishu_secret()
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = gen_feishu_sign(secret, ts)
    ok, reason, _ambiguous = post_feishu(webhook, payload, max_retry=2)
    if not ok:
        log(f"[WARN] 错误通知推送失败: {reason}")


# ---------- 主流程 ----------

def prev_archived_count(entries, date_key):
    """最近一期的归档条数，用作「页面是否贴完」的参考基线。"""
    earlier = [k for k in entries if k < date_key]
    if not earlier:
        return None
    latest = max(earlier)
    return entries[latest].get("count")


def main():
    # 只盯「今天」（北京时间），绝不回退到昨天：
    # 新闻联播 19:00 播出，央视网当日节目单是「边播边传」的，
    # 所以这里不是「有条目就推」，而是先等「联播播完」再推（见 wait_for_complete）。
    # 这样做的好处：1. 联播一结束（整期视频上线 + 条目稳定）就推，最快；
    #              2. 即使联播超时到 19:50/20:00，也不会提前推半截（11-12 的漏稿事故）。
    force = os.environ.get("FORCE_RUN", "").strip().lower() == "true"
    now = beijing_now()
    # 19:00 之前跑（例如 GitHub cron 延迟到凌晨）→ 今天的联播还没播，
    # 改为补推「昨天」那一期（补推模式不需要等 MIN_READY）。
    mode = "live" if now.hour >= LIVE_START_HOUR else "recovery"
    target = now if mode == "live" else now - timedelta(days=1)
    # 显式指定日期（Cloudflare Worker 手动触发 / 补推某一天）
    override = os.environ.get("TARGET_DATE", "").strip()
    if override:
        try:
            target = datetime.strptime(override, "%Y-%m-%d")
            mode = "manual"
        except Exception:
            log(f"[WARN] TARGET_DATE={override!r} 无法解析，忽略")
    date_key = f"{target:%Y-%m-%d}"
    rel_path = f"{target.year}年/{target.month}月/{target.day:02d}.html"
    day_file = REPO_ROOT / rel_path

    state = load_state()
    rec = normalize_record(state["days"].get(date_key))
    marker = read_html_marker(day_file)
    marker_at = (marker or {}).get("at")
    status = rec.get("status")

    # 已投递判定：状态文件 或 归档 HTML 标记，任一命中即认为今天已经发过。
    # status="sending" 表示上一轮「发了但没收到回执」，结果不确定 —— 按已投递处理，
    # 宁可漏推也绝不再推第二条。
    already = status == "sent" or bool(marker_at) or status == "sending"

    log(f"目标日期: {date_key}（{mode} 模式），强制: {force}")
    log(f"投递状态: {status or '无记录'}，HTML 标记: {marker_at or '无'}")

    if already and not force:
        # ── 今天已经推送过 ───────────────────────────────────────────────
        # 只做「静默补全」：央视网事后补的条目更新归档，绝不再发第二条飞书。
        log("今天已投递过飞书，本次不再推送（仅在条目增加时静默更新归档）")
        try:
            full_link, items = fetch_xwlb_items(target)
        except Exception as e:
            log(f"  抓取异常: {e}")
            return
        archived = read_archived_count(day_file)
        if items and (archived is None or archived < 0 or len(items) > archived):
            log(f"检测到补全: 归档 {archived} 条 → 现在 {len(items)} 条，静默更新归档（不推送）")
            maybe_write_archive(target, full_link, items, delivered_at=marker_at or rec.get("at"))
            rec = dict(rec)
            rec.update({"status": "sent", "count": len(items),
                        "fingerprint": fingerprint(items),
                        "note": rec.get("note", "") or "静默补全"})
            state["days"][date_key] = rec
            save_state(state)
        else:
            log(f"无新增条目（归档 {archived} 条 / 现在 {len(items) if items else 0} 条），无需更新")
        log("✅ 完成（已投递，静默补全）")
        return

    if force:
        log("⚠️ FORCE_RUN=true —— 忽略幂等锚点，强制重推")

    entries = collect_entries()
    prev = prev_archived_count(entries, date_key)
    full_link, items, reason, complete, pushable = wait_for_complete(
        target, mode=mode, prev_count=prev)

    if not items:
        log(f"今日({date_key}) {reason} —— 不归档、不推送，等下一轮定时")
        log("✅ 完成（无可用条目）")
        return

    log(f"归档日期: {date_key}, {len(items)} 条, 路径: {rel_path}")
    log(f"完整性: {'齐全' if complete else '兜底'} —— {reason}")

    # 先写归档（保留已有的投递标记），推送成功后再更新标记 ——
    # 这样「推送失败」不会被误判成「已经投递」，下一次运行还有机会重推；
    # 反过来，之前已经投递过的日子，标记绝不能被抹掉（否则会冒出第二条消息）。
    maybe_write_archive(target, full_link, items, delivered_at=marker_at)

    if not pushable:
        log("本轮不推送（页面疑似未贴完），归档已更新，等下一轮继续等")
        log("✅ 完成（未推送，等待下一轮）")
        return

    # 飞书
    try:
        result = send_feishu(target, items, full_link)
    except Exception as e:
        result = {"sent": False, "ambiguous": True, "reason": f"{type(e).__name__}: {e}"}
        log(f"【飞书推送】异常: {result['reason']}")

    at = beijing_now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
    fp = fingerprint(items)
    new_rec = {
        "status": "sent" if result["sent"] else ("sending" if result["ambiguous"] else "failed"),
        "count": len(items),
        "complete": bool(complete),
        "fingerprint": fp,
        "at": at,
        "note": reason,
    }
    if not result["sent"]:
        new_rec["error"] = result.get("reason", "")[:300]
        if rec.get("status") == "sent":
            # 之前已经投递过，这次强制重推失败 —— 保留「已投递」记录，
            # 绝不能因为一次失败就让后面又冒出第二条消息。
            new_rec = dict(rec)
            new_rec["note"] = f"{reason}（强制重推失败，保留原投递记录）"
            new_rec["last_error"] = result.get("reason", "")[:300]

    if result["sent"]:
        # 推送成功 → 在归档 HTML 里补上投递标记（第二个幂等锚点）
        maybe_write_archive(target, full_link, items, delivered_at=at)

    state["days"][date_key] = new_rec
    save_state(state)

    if result["sent"]:
        log("✅ 完成（已推送并记录投递状态）")
    elif result["ambiguous"]:
        log("✅ 完成（推送结果不确定，按已投递记录，不再重推）")
    else:
        log(f"⚠️ 推送失败: {result.get('reason')}（下次运行会重试）")


if __name__ == "__main__":
    main()
