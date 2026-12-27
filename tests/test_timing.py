# -*- coding: utf-8 -*-
"""投递幂等 / 完整性判定 / 完整版识别的回归测试。

运行：python -m unittest discover -s tests -v

重点覆盖 2026-11-30「同一天推两条飞书」事故：
  * 完整版识别不能写死 19:00（11 月有 7 天是 21:00 重播，当时会把整期视频
    当成一条普通新闻，导致条目数虚增 1、进而误判成「补全」多推一条）；
  * 同一天第二次运行绝不重复推送（状态文件 / HTML 标记任一命中即算已投递）；
  * 央视网事后补稿只静默更新归档，不补推第二条；
  * 推送结果不确定（发了没收到回执）时按已投递处理，绝不重推。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build  # noqa: E402


def bj(y, m, d, hh, mm):
    """北京时间（naive，与 build.beijing_now() 的返回类型一致）。"""
    return datetime(y, m, d, hh, mm)


class FakeClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now = self.now + timedelta(**kw)


class SandboxCase(unittest.TestCase):
    """在临时目录里跑 build.main()，不联网、不写真实仓库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name, value in [
            ("REPO_ROOT", self.root),
            ("STATE_PATH", self.root / "state" / "delivered.json"),
        ]:
            p = mock.patch.object(build, name, value)
            p.start()
            self.addCleanup(p.stop)

        self.clock = FakeClock(bj(2026, 11, 30, 19, 40))
        p = mock.patch.object(build, "beijing_now", self.clock)
        p.start()
        self.addCleanup(p.stop)

        # build 里的 sleep 推进假时钟（不真的等）
        def fake_sleep(sec):
            self.clock.advance(seconds=sec)
        p = mock.patch.object(build.time, "sleep", fake_sleep)
        p.start()
        self.addCleanup(p.stop)

        self.pushes = []
        self.fetch_calls = []

    # --- 测试替身 ---

    def patch_fetch(self, script):
        """script = [(full_link, items), ...]，用完后重复最后一个。"""
        state = {"i": 0}

        def fake_fetch(target):
            self.fetch_calls.append(target)
            idx = min(state["i"], len(script) - 1)
            state["i"] += 1
            return script[idx]

        p = mock.patch.object(build, "fetch_xwlb_items", fake_fetch)
        p.start()
        self.addCleanup(p.stop)

    def patch_push(self, results=None):
        """拦截飞书 HTTP 调用，记录每次推送内容。"""
        queue = list(results or [])

        def fake_post(webhook, payload, max_retry=3):
            self.pushes.append(payload)
            if queue:
                return queue.pop(0)
            return True, "", False

        p = mock.patch.object(build, "post_feishu", fake_post)
        p.start()
        self.addCleanup(p.stop)

    # --- 便捷方法 ---

    def run_main(self, moment=None, **env):
        if moment is not None:
            self.clock.now = moment
        base = {
            "FEISHU_WEBHOOK": "https://open.feishu.cn/hook/test",
            "FEISHU_SECRET": "",
            "FORCE_RUN": "false",
            "TARGET_DATE": "",
        }
        base.update({k: str(v) for k, v in env.items()})
        with mock.patch.dict(os.environ, base, clear=False):
            build.main()

    def day_file(self, y=2026, m=11, d=30):
        return self.root / f"{y}年/{m}月/{d:02d}.html"

    def state(self):
        path = self.root / "state" / "delivered.json"
        if not path.exists():
            return {"days": {}}
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def items(n, prefix="新闻"):
        return [{"title": f"{prefix}{i}", "url": f"https://tv.cctv.com/{i}"} for i in range(1, n + 1)]

    @staticmethod
    def card_title(payload):
        return payload["card"]["header"]["title"]["content"]


# ---------------------------------------------------------------- 完整版识别

class FullVersionDetectionTests(unittest.TestCase):
    """整期视频必须被识别成 full_link，而不是混进新闻条目里。"""

    def _page(self, full_title, n_items):
        parts = []
        if full_title:
            parts.append(
                f'<a href="https://tv.cctv.com/2026/11/30/VIDEfull.shtml" title="{full_title}">'
                f'<i class="sql0"> </i></a>'
            )
        for i in range(n_items):
            parts.append(
                f'<a href="https://tv.cctv.com/2026/11/30/VIDE{i}.shtml" title="[视频]第{i+1}条">'
                f'<i class="sql1"> </i></a>'
            )
        return "<html>" + "".join(parts) + "</html>"

    def _fetch(self, raw):
        with mock.patch.object(build, "http_get", lambda *a, **k: raw.encode("utf-8")):
            return build.fetch_xwlb_items(datetime(2026, 11, 30))

    def test_full_version_at_1900_is_extracted(self):
        full, items = self._fetch(self._page("《新闻联播》 20261130 19:00", 5))
        self.assertEqual(full, "https://tv.cctv.com/2026/11/30/VIDEfull.shtml")
        self.assertEqual(len(items), 5)

    def test_full_version_at_2100_is_extracted(self):
        """回归：21:00 重播日（11-04/06/17/19/21/25/28）曾被当成普通新闻，条目虚增 1。"""
        full, items = self._fetch(self._page("《新闻联播》 20261119 21:00", 13))
        self.assertEqual(full, "https://tv.cctv.com/2026/11/30/VIDEfull.shtml")
        self.assertEqual(len(items), 13)
        self.assertNotIn("《新闻联播》 20261119 21:00", [i["title"] for i in items])

    def test_page_without_full_version(self):
        full, items = self._fetch(self._page(None, 8))
        self.assertIsNone(full)
        self.assertEqual(len(items), 8)

    def test_fallback_regex_also_detects_full_version(self):
        raw = ('<a href="https://tv.cctv.com/2026/11/30/VIDEfull.shtml" '
               'title="《新闻联播》 20261130 19:00">x</a>'
               '<a href="https://tv.cctv.com/2026/11/30/VIDE1.shtml" '
               'title="[视频]第一条">y</a>')
        with mock.patch.object(build, "http_get", lambda *a, **k: raw.encode("utf-8")):
            full, items = build.fetch_xwlb_items(datetime(2026, 11, 30))
        self.assertEqual(full, "https://tv.cctv.com/2026/11/30/VIDEfull.shtml")
        self.assertEqual(len(items), 1)


# ------------------------------------------------------------ 完整性判定

class WaitForCompleteTests(SandboxCase):
    def test_waits_until_full_version_appears(self):
        """整期视频没上线之前不能判齐全。"""
        partial = (None, self.items(8))
        complete = ("https://tv.cctv.com/full", self.items(15))
        self.patch_fetch([partial, partial, complete])
        self.clock.now = bj(2026, 11, 30, 19, 40)

        full, items, reason, is_complete, pushable = build.wait_for_complete(
            self.clock.now, mode="live", prev_count=None)
        self.assertTrue(is_complete)
        self.assertTrue(pushable)
        self.assertEqual(full, "https://tv.cctv.com/full")
        self.assertEqual(len(items), 15)
        self.assertGreaterEqual(len(self.fetch_calls), 3)

    def test_incomplete_page_at_deadline_is_not_pushable(self):
        """撞上截止时间时页面还在变 → 本轮不推，留给下一轮（宁可晚推也不推半截）。"""
        self.patch_fetch([(None, self.items(8))])
        self.clock.now = bj(2026, 11, 30, 22, 30)

        full, items, reason, is_complete, pushable = build.wait_for_complete(
            self.clock.now, mode="live", prev_count=None)
        self.assertFalse(is_complete)
        self.assertFalse(pushable, "页面疑似未贴完时不应推送")

    def test_truncated_count_is_not_treated_as_complete(self):
        """整期视频上线了但条目明显少于上一期 → 页面可能还没贴完。"""
        self.patch_fetch([("https://tv.cctv.com/full", self.items(5))])
        self.clock.now = bj(2026, 11, 30, 19, 40)

        _, _, _, is_complete, _ = build.wait_for_complete(
            self.clock.now, mode="live", prev_count=14)
        self.assertFalse(is_complete)

    def test_no_items_returns_empty(self):
        self.patch_fetch([(None, [])])
        self.clock.now = bj(2026, 11, 30, 19, 40)
        full, items, reason, is_complete, pushable = build.wait_for_complete(
            self.clock.now, mode="live", prev_count=None)
        self.assertEqual(items, [])
        self.assertFalse(pushable)


# ------------------------------------------------------------ 一天只推一条

class OneMessagePerDayTests(SandboxCase):
    """核心回归：同一天无论运行多少次，飞书只出一条消息。"""

    def test_first_run_pushes_once(self):
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(self.card_title(self.pushes[0]), "新闻联播 · 2026年11月30日")
        self.assertTrue(self.day_file().is_file())

        rec = self.state()["days"]["2026-11-30"]
        self.assertEqual(rec["status"], "sent")
        self.assertEqual(rec["count"], 15)

    def test_second_run_same_day_does_not_push_again(self):
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.run_main(bj(2026, 11, 30, 20, 30))
        self.run_main(bj(2026, 11, 30, 21, 30))
        self.assertEqual(len(self.pushes), 1, "同一天重复运行不得重复推送")

    def test_late_extra_items_update_archive_silently(self):
        """央视网事后补稿 → 只更新归档，不补推第二条。"""
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))

        # 第二轮：央视网补稿，条目变多
        self.patch_fetch([("https://tv.cctv.com/full2", self.items(17))])
        self.run_main(bj(2026, 11, 30, 20, 30))

        self.assertEqual(len(self.pushes), 1, "补稿不得产生第二条飞书消息")
        self.assertIn("共 17 条", self.day_file().read_text(encoding="utf-8"))
        self.assertEqual(self.state()["days"]["2026-11-30"]["count"], 17)

    def test_html_marker_alone_blocks_second_push(self):
        """状态文件丢了，HTML 内嵌标记仍然能挡住重复推送。"""
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))

        (self.root / "state" / "delivered.json").unlink()
        self.run_main(bj(2026, 11, 30, 20, 30))
        self.assertEqual(len(self.pushes), 1)

    def test_ambiguous_push_is_treated_as_delivered(self):
        """推送结果不确定（发了但没收到回执）→ 按已投递处理，绝不重推。"""
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push(results=[(False, "timeout", True)])
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(self.state()["days"]["2026-11-30"]["status"], "sending")

        self.run_main(bj(2026, 11, 30, 20, 30))
        self.assertEqual(len(self.pushes), 1, "结果不确定时不得重推")

    def test_definite_failure_allows_retry(self):
        """明确失败（webhook 被拒）→ 允许下一轮重试。"""
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push(results=[(False, "code 19001", False)])
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.assertEqual(self.state()["days"]["2026-11-30"]["status"], "failed")

        self.run_main(bj(2026, 11, 30, 20, 30))
        self.assertEqual(len(self.pushes), 2, "明确失败后应允许重试")

    def test_force_runs_bypass_idempotency(self):
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.run_main(bj(2026, 11, 30, 20, 30), FORCE_RUN="true")
        self.assertEqual(len(self.pushes), 2, "force=True 应无视幂等锚点重推")

    def test_failed_force_push_keeps_delivered_record(self):
        """已投递后强制重推失败 → 必须保留「已投递」记录和 HTML 标记。"""
        self.patch_fetch([("https://tv.cctv.com/full", self.items(15))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.assertEqual(self.state()["days"]["2026-11-30"]["status"], "sent")

        self.patch_push(results=[(False, "code 19001", False)])
        self.run_main(bj(2026, 11, 30, 20, 30), FORCE_RUN="true")
        self.assertEqual(self.state()["days"]["2026-11-30"]["status"], "sent",
                         "强制重推失败不得把「已投递」降级为「失败」")
        self.assertIn("news-daily-delivered", self.day_file().read_text(encoding="utf-8"))

        # 之后的普通运行仍然不应再推
        self.run_main(bj(2026, 11, 30, 21, 30))
        self.assertEqual(len(self.pushes), 2, "只应有首次 + 强制那一次推送")

    def test_news_lanbo_1130_incident_regression(self):
        """复刻 2026-11-30 事故：20:06 抓到 8 条半截，20:24 页面变 15 条。

        期望：只在页面完整后推一条（15 条），不会再出现「8 条 + 补全版」两条消息。
        """
        half = (None, self.items(8))
        full = ("https://tv.cctv.com/full", self.items(15))
        self.patch_fetch([half, half, full, full])
        self.patch_push()

        # 第一轮：19:40 起轮询，20:24 页面完整 → 推一次
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.assertEqual(len(self.pushes), 1)
        self.assertIn("共 15 条", self.pushes[0]["card"]["elements"][0]["text"]["content"])

        # 第二轮：20:30 再跑一次 → 不推送
        self.run_main(bj(2026, 11, 30, 20, 30))
        self.assertEqual(len(self.pushes), 1, "不得出现第二条消息")

    def test_incomplete_page_is_archived_but_not_pushed(self):
        """页面没贴完 → 归档照写，但本轮不推送（也不写投递状态）。"""
        self.patch_fetch([(None, self.items(8))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 22, 30))
        self.assertEqual(len(self.pushes), 0)
        self.assertTrue(self.day_file().is_file())
        self.assertNotIn("2026-11-30", self.state()["days"])


# ------------------------------------------------------------ 状态与渲染

class StateAndRenderTests(SandboxCase):
    def test_state_file_roundtrip(self):
        state = build.load_state()
        state["days"]["2026-11-30"] = {"status": "sent", "count": 15}
        build.save_state(state)
        self.assertTrue((self.root / "state" / "delivered.json").is_file())
        loaded = build.load_state()
        self.assertEqual(loaded["days"]["2026-11-30"]["count"], 15)

    def test_legacy_state_format_is_understood(self):
        rec = build.normalize_record({"archived": True, "done": True, "notified": True})
        self.assertEqual(rec["status"], "sent")
        rec = build.normalize_record({"archived": True, "done": True, "notified": False})
        self.assertEqual(rec["status"], "archived")

    def test_fingerprint_changes_with_content(self):
        a = build.fingerprint(self.items(3))
        b = build.fingerprint(self.items(3))
        c = build.fingerprint(self.items(4))
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_day_html_contains_delivery_marker(self):
        html = build.render_day_html(datetime(2026, 11, 30), "https://x",
                                     self.items(3), delivered_at="2026-11-30T20:24:45+08:00")
        self.assertIn('<meta name="news-daily-delivered" content="2026-11-30T20:24:45+08:00">', html)
        self.assertIn('<meta name="news-daily-count" content="3">', html)
        self.assertIn("共 3 条", html)

        path = self.root / "30.html"
        path.write_text(html, encoding="utf-8")
        marker = build.read_html_marker(path)
        self.assertEqual(marker["count"], 3)

    def test_readme_roundtrip_keeps_history(self):
        entries = {
            "2026-11-04": {"date_cn": "2026年11月4日", "path": "2026年/11月/04.html", "count": 16},
            "2026-11-03": {"date_cn": "2026年11月3日", "path": "2026年/11月/03.html", "count": 13},
        }
        (self.root / "README.md").write_text(build.render_readme(entries), encoding="utf-8")
        recovered = build.collect_entries()
        self.assertEqual(len(recovered), 2)
        self.assertEqual(recovered["2026-11-04"]["count"], 16)

    def test_readme_keeps_custom_sections(self):
        old = ("# 每日新闻联播文字版归档\n\n| 日期 | 条数 | 文字版 |\n|---|---|---|\n\n"
               "## 说明\n\n- 原说明\n\n## 运维笔记\n\n- 自定义内容\n")
        (self.root / "README.md").write_text(old, encoding="utf-8")
        extra = build.extract_extra_sections(old)
        self.assertIn("## 运维笔记", extra)

        entries = {"2026-11-04": {"date_cn": "2026年11月4日", "path": "2026年/11月/04.html", "count": 16}}
        out = build.render_readme(entries, extra=extra)
        self.assertIn("## 运维笔记", out)
        self.assertIn("自定义内容", out)

    def test_prev_archived_count(self):
        entries = {
            "2026-11-28": {"date_cn": "2026年11月28日", "path": "2026年/11月/28.html", "count": 12},
            "2026-11-29": {"date_cn": "2026年11月29日", "path": "2026年/11月/29.html", "count": 11},
            "2026-11-30": {"date_cn": "2026年11月30日", "path": "2026年/11月/30.html", "count": 15},
        }
        self.assertEqual(build.prev_archived_count(entries, "2026-11-30"), 11)
        self.assertEqual(build.prev_archived_count(entries, "2026-11-28"), None)


# ------------------------------------------------------------ 目标日期推导

class TargetDateTests(SandboxCase):
    def test_live_mode_targets_today(self):
        self.patch_fetch([(None, [])])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))
        self.assertEqual(self.fetch_calls[0].date(), datetime(2026, 11, 30).date())

    def test_before_evening_falls_back_to_yesterday(self):
        """凌晨补跑（GitHub cron 延迟）→ 目标改成昨天那一期。"""
        self.patch_fetch([(None, [])])
        self.patch_push()
        self.run_main(bj(2026, 12, 1, 3, 31))
        self.assertEqual(self.fetch_calls[0].date(), datetime(2026, 11, 30).date())

    def test_explicit_target_date_wins(self):
        self.patch_fetch([(None, [])])
        self.patch_push()
        self.run_main(bj(2026, 12, 1, 3, 31), TARGET_DATE="2026-11-28")
        self.assertEqual(self.fetch_calls[0].date(), datetime(2026, 11, 28).date())


# ------------------------------------------------------------ 飞书卡片版式

class FeishuCardLayoutTests(SandboxCase):
    """推送卡片：红色标题 + 概览 / 节目单 / 完整视频 / 来源四段式，分割线分隔。"""

    def test_card_sections_and_dividers(self):
        self.patch_fetch([("https://tv.cctv.com/full", self.items(4))])
        self.patch_push()
        self.run_main(bj(2026, 11, 30, 19, 40))
        card = self.pushes[0]["card"]
        self.assertEqual(card["header"]["template"], "red")
        self.assertEqual(self.card_title(self.pushes[0]), "新闻联播 · 2026年11月30日")
        els = card["elements"]
        self.assertEqual([e["tag"] for e in els],
                         ["div", "hr", "div", "hr", "note", "hr", "note"])
        self.assertEqual(els[0]["text"]["content"], "2026年11月30日 · 周一 · 共 4 条")
        self.assertIn("01. [新闻1](https://tv.cctv.com/1)", els[2]["text"]["content"])
        self.assertEqual(els[4]["elements"][0]["content"],
                         "[完整节目视频 · 央视网点播页](https://tv.cctv.com/full)")
        self.assertIn("来源：[央视网《新闻联播》]", els[6]["elements"][0]["content"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
