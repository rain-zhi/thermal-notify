#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bridge.py 单元测试（纯标准库 unittest；不写真实 rbd_c13 目录）。"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from email.header import decode_header
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge  # noqa: E402


def rfc2047_decode(value: str) -> str:
    out = ""
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            out += chunk.decode(charset or "utf-8")
        else:
            out += chunk
    return out


def make_bundle(observations=None, presence=None, ts=1797911523.0, mode="panorama"):
    return bridge.ScanBundle(
        name="20261222_115203_panorama",
        path=Path("."),
        mode=mode,
        ts=ts,
        observations=[
            bridge.Observation(**o) for o in (observations or [])
        ],
        presence=presence or {"left": False, "center": False, "right": False},
    )


class Rfc2047Tests(unittest.TestCase):
    def test_ascii_unchanged(self):
        self.assertEqual(bridge.encode_rfc2047("thermal alert 123"), "thermal alert 123")

    def test_chinese_title_roundtrip(self):
        raw = "发现热源 · 左前方(left)"
        enc = bridge.encode_rfc2047(raw)
        self.assertTrue(enc.isascii())
        self.assertTrue(enc.startswith("=?UTF-8?B?"))
        self.assertEqual(rfc2047_decode(enc), raw)

    def test_long_chinese_multiline_roundtrip(self):
        raw = (
            "置信度：0.92\n云台：yaw -12.3° / pitch 4.5°\n目标数：3\n"
            "其他热源：右前方(right) 0.80\n其他热源：左前方(left) 0.70\n时间：11:52:03"
        )
        enc = bridge.encode_rfc2047(raw)
        self.assertTrue(enc.isascii())
        self.assertNotIn("\n", enc)
        self.assertNotIn("\r", enc)
        for word in enc.split(" "):
            self.assertLessEqual(len(word), 75)
        self.assertEqual(rfc2047_decode(enc), raw)

    def test_ascii_newline_is_encoded_for_header_safety(self):
        enc = bridge.encode_rfc2047("line1\nline2")
        self.assertNotIn("\n", enc)
        self.assertTrue(enc.startswith("=?UTF-8?B?"))
        self.assertEqual(rfc2047_decode(enc), "line1\nline2")


class AlertBuilderTests(unittest.TestCase):
    def test_observations_best_body_and_others(self):
        ts = time.mktime((2026, 12, 22, 11, 52, 3, 0, 0, -1))
        b = make_bundle(
            ts=ts,
            observations=[
                {"position": "left", "az": -32.1, "pitch_aim": 2.0, "score": 0.703, "track_id": 9},
                {"position": "center", "az": 12.34, "pitch_aim": -4.56, "score": 0.912, "track_id": 7},
                {"position": "right", "az": 44.0, "pitch_aim": 1.0, "score": 0.80, "track_id": 11},
                {"position": "left", "az": -30.0, "pitch_aim": 2.0, "score": 0.60, "track_id": 9},
            ],
            presence={"left": True, "center": True, "right": True},
        )
        a = bridge.build_alert(b)
        self.assertIsNotNone(a)
        self.assertEqual(a.title, "发现热源 · 正前方(center)")
        self.assertEqual(a.primary_position, "center")
        self.assertEqual(a.az, 12.34)
        self.assertEqual(a.target_count, 4)
        expected = (
            "置信度：0.91\n"
            "云台：yaw 12.3° / pitch -4.6°\n"
            "目标数：4\n"
            "其他热源：右前方(right) 0.80\n"
            "其他热源：左前方(left) 0.70\n"
            "时间：11:52:03"
        )
        self.assertEqual(a.message, expected)

    def test_others_limited_to_two(self):
        b = make_bundle(observations=[
            {"position": "center", "az": 0, "pitch_aim": 0, "score": 0.9, "track_id": 1},
            {"position": "left", "az": -30, "pitch_aim": 0, "score": 0.8, "track_id": 2},
            {"position": "right", "az": 30, "pitch_aim": 0, "score": 0.7, "track_id": 3},
            {"position": "left", "az": -20, "pitch_aim": 0, "score": 0.6, "track_id": 4},
        ])
        a = bridge.build_alert(b)
        self.assertEqual(a.target_count, 4)  # 同位置两个 left 永不合并
        self.assertEqual(a.message.count("其他热源："), 2)
        self.assertIn("其他热源：左前方(left) 0.80", a.message)
        self.assertIn("其他热源：右前方(right) 0.70", a.message)
        self.assertNotIn("0.60", a.message)

    def test_tie_keeps_first_observation(self):
        b = make_bundle(observations=[
            {"position": "left", "az": -20, "pitch_aim": 0, "score": 0.8},
            {"position": "right", "az": 20, "pitch_aim": 0, "score": 0.8},
        ])
        a = bridge.build_alert(b)
        self.assertEqual(a.primary_position, "left")

    def test_presence_only(self):
        b = make_bundle(observations=[], presence={"left": True, "center": False, "right": True})
        a = bridge.build_alert(b)
        self.assertEqual(a.title, "发现热源 · 左前方(left)、右前方(right)")
        self.assertIn("全景判定发现热源（大面积/未锁定目标）", a.message)
        self.assertNotIn("置信度", a.message)
        self.assertIn("时间：", a.message)
        self.assertEqual(a.positions, {"left", "right"})

    def test_no_heat(self):
        self.assertIsNone(bridge.build_alert(make_bundle(observations=[])))


class ClusteringTests(unittest.TestCase):
    """跨位置方位角聚类（对齐 thermal preview.py::_merge_thermal_observations）。"""

    @staticmethod
    def obs(pos, az, score, track_id=None):
        return bridge.Observation(
            position=pos, az=az, pitch_aim=0.0, score=score, track_id=track_id
        )

    def test_cross_position_same_az_merges_into_one_target(self):
        # 相邻采样位对同一物理热源的重复观测: Δaz=5° < 12° → 同一簇
        b = make_bundle(observations=[
            {"position": "left", "az": -10.0, "pitch_aim": 1.0, "score": 0.80, "track_id": 3},
            {"position": "center", "az": -5.0, "pitch_aim": 0.5, "score": 0.86, "track_id": 4},
        ])
        a = bridge.build_alert(b)
        self.assertEqual(a.target_count, 1)
        self.assertEqual(a.title, "发现热源 · 正前方(center)")
        self.assertEqual(a.az, -5.0)
        self.assertEqual(a.best_score, 0.86)
        self.assertIn("目标数：1", a.message)
        self.assertNotIn("其他热源", a.message)

    def test_same_position_never_merges(self):
        # 同一采样位内 Δaz=1° 也不合并（同帧可分辨 = 两个热源）
        b = make_bundle(observations=[
            {"position": "left", "az": -10.0, "pitch_aim": 0, "score": 0.80, "track_id": 3},
            {"position": "left", "az": -11.0, "pitch_aim": 0, "score": 0.70, "track_id": 4},
        ])
        a = bridge.build_alert(b)
        self.assertEqual(a.target_count, 2)
        self.assertEqual(a.primary_position, "left")
        self.assertIn("目标数：2", a.message)
        self.assertIn("其他热源：左前方(left) 0.70", a.message)

    def test_cross_position_beyond_threshold_stays_two_targets(self):
        # 不同位置但 Δaz=20° >= 12° → 两个独立热源
        b = make_bundle(observations=[
            {"position": "left", "az": -20.0, "pitch_aim": 0, "score": 0.80, "track_id": 5},
            {"position": "center", "az": 0.0, "pitch_aim": 0, "score": 0.90, "track_id": 6},
        ])
        a = bridge.build_alert(b)
        self.assertEqual(a.target_count, 2)
        self.assertEqual(a.title, "发现热源 · 正前方(center)")
        self.assertIn("目标数：2", a.message)
        self.assertIn("其他热源：左前方(left) 0.80", a.message)

    def test_threshold_is_strict_less_than_like_thermal(self):
        left = self.obs("left", 0.0, 0.8)
        center_at_12 = self.obs("center", 12.0, 0.9)
        center_at_11_9 = self.obs("center", 11.9, 0.9)
        self.assertEqual(len(bridge.cluster_observations([left, center_at_12], 12.0)), 2)
        self.assertEqual(len(bridge.cluster_observations([left, center_at_11_9], 12.0)), 1)

    def test_missing_az_is_tolerated(self):
        # 缺 az 不参与方位聚类；同 position+track_id 归同簇，其余各自成簇
        b = make_bundle(observations=[
            {"position": "left", "az": None, "pitch_aim": 0, "score": 0.70, "track_id": None},
            {"position": "center", "az": None, "pitch_aim": 0, "score": 0.90, "track_id": 5},
            {"position": "center", "az": None, "pitch_aim": 0, "score": 0.75, "track_id": 5},
            {"position": "right", "az": 10.0, "pitch_aim": 0, "score": 0.85, "track_id": 8},
        ])
        a = bridge.build_alert(b)
        self.assertEqual(a.target_count, 3)
        self.assertEqual(a.primary_position, "center")
        self.assertEqual(a.best_score, 0.90)
        self.assertIn("目标数：3", a.message)
        self.assertIn("云台：yaw 未知 / pitch 0.0°", a.message)
        self.assertIn("其他热源：右前方(right) 0.85", a.message)
        self.assertIn("其他热源：左前方(left) 0.70", a.message)

    def test_other_clusters_use_their_best_observation(self):
        # 簇内取最高分观测作为其他热源代表，而不是原始列表第一条
        b = make_bundle(observations=[
            {"position": "left", "az": -20.0, "pitch_aim": 0, "score": 0.60, "track_id": 1},
            {"position": "center", "az": -16.0, "pitch_aim": 0, "score": 0.78, "track_id": 2},
            {"position": "right", "az": 30.0, "pitch_aim": 0, "score": 0.90, "track_id": 3},
        ])
        a = bridge.build_alert(b)
        # left(-20)+center(-16) 合并为一簇，代表观测为 center .78；right .90 最佳
        self.assertEqual(a.target_count, 2)
        self.assertEqual(a.primary_position, "right")
        self.assertIn("目标数：2", a.message)
        self.assertIn("其他热源：正前方(center) 0.78", a.message)
        self.assertNotIn("左前方(left)", a.message)


class BundleParsingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="thermal-notify-unit-")
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, content):
        (self.dir / "scan.json").write_bytes(
            content if isinstance(content, bytes) else content.encode("utf-8")
        )

    def test_valid_and_bad_observations_skipped(self):
        self.write(json.dumps({
            "mode": "panorama", "ts": 123.5,
            "observations": [
                "bad", {"position": "top", "score": 1},
                {"position": "center", "az": 1.5, "pitch_aim": 2.5, "score": 0.88,
                 "track_id": 3, "edge_clipped": False},
            ],
            "presence": {"left": False, "center": True, "right": False},
        }))
        b = bridge.read_scan_bundle(self.dir, bridge.DEFAULT_CONFIG)
        self.assertEqual(len(b.observations), 1)
        self.assertEqual(b.observations[0].position, "center")
        self.assertEqual(b.observations[0].score, 0.88)
        self.assertEqual(b.presence, {"left": False, "center": True, "right": False})

    def test_bom_tolerated(self):
        self.write(b"\xef\xbb\xbf" + json.dumps({"observations": [], "presence": {}}).encode())
        b = bridge.read_scan_bundle(self.dir, bridge.DEFAULT_CONFIG)
        self.assertEqual(b.observations, [])

    def test_invalid_cases_raise_bundle_error(self):
        cases = [
            b"not json",
            b'{"mode":"panorama","observations": [',
            json.dumps([1, 2, 3]),
            json.dumps({"mode": "panorama"}),
            json.dumps({"observations": {}, "presence": {}}),
            json.dumps({"observations": [], "presence": []}),
            b"   ",
        ]
        for content in cases:
            with self.subTest(content=repr(content)[:40]):
                self.write(content)
                with self.assertRaises(bridge.BundleError):
                    bridge.read_scan_bundle(self.dir, bridge.DEFAULT_CONFIG)

    def test_missing_file_raises_bundle_error(self):
        with self.assertRaises(bridge.BundleError):
            bridge.read_scan_bundle(self.dir, bridge.DEFAULT_CONFIG)


class CooldownTests(unittest.TestCase):
    def doc_alert(self, pos="center", az=10.0, positions=None):
        return bridge.Alert(
            title="t", message="m", positions=set(positions or [pos]),
            primary_position=pos, az=az, best_score=0.5, target_count=1,
            clock="00:00:00", scan_ts=None,
        )

    def test_same_az_within_10_deg_suppressed(self):
        c = bridge.CooldownTracker(30, 10)
        c.add(self.doc_alert("center", 10.0), now=100.0)
        self.assertIsNotNone(c.match(self.doc_alert("center", 20.0), now=110.0))
        self.assertIsNotNone(c.match(self.doc_alert("left", 0.0), now=110.0))  # az rule dominates
        self.assertIsNone(c.match(self.doc_alert("center", 20.01), now=110.0))

    def test_window_expiry(self):
        c = bridge.CooldownTracker(30, 10)
        c.add(self.doc_alert("center", 10.0), now=100.0)
        self.assertIsNotNone(c.match(self.doc_alert("center", 10.0), now=129.9))
        self.assertIsNone(c.match(self.doc_alert("center", 10.0), now=130.0))

    def test_no_az_uses_position_overlap(self):
        c = bridge.CooldownTracker(30, 10)
        c.add(self.doc_alert("right", None), now=100.0)
        self.assertIsNotNone(c.match(self.doc_alert("right", None), now=105.0))
        self.assertIsNone(c.match(self.doc_alert("left", None), now=105.0))
        # 当前有 az、历史无 az -> 回退按 position 判断
        self.assertIsNone(c.match(self.doc_alert("left", 15.0), now=105.0))
        self.assertIsNotNone(c.match(self.doc_alert("right", 15.0), now=105.0))

    def test_presence_multi_positions_overlap(self):
        c = bridge.CooldownTracker(30, 10)
        c.add(self.doc_alert("left", None, {"left", "right"}), now=100.0)
        self.assertIsNotNone(c.match(self.doc_alert("right", None), now=110.0))


class DummyNtfy(BaseHTTPRequestHandler):
    mode = "recover"
    hits = 0

    def do_POST(self):
        type(self).hits += 1
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self.mode == "fail" or (self.mode == "recover" and self.hits < 3):
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"temporary failure")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"id":"msg-123"}')

    def log_message(self, fmt, *args):
        pass


class PublishRetryTests(unittest.TestCase):
    def run_server(self, mode):
        handler = type("Handler", (DummyNtfy,), {"mode": mode, "hits": 0})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, handler

    def cfg(self, port):
        return {
            "ntfy_url": "http://127.0.0.1:%d" % port,
            "topic": "thermal-alert",
            "priority": 4,
            "tags": ["warning", "fire"],
            "ntfy_timeout_sec": 2,
            "retries": 3,
            "retry_interval_sec": 0.05,
        }

    def alert(self):
        return bridge.Alert(
            title="发现热源 · 正前方(center)", message="Confidence: 0.90\n时间：12:00:00",
            positions={"center"}, primary_position="center", az=0.0,
            best_score=0.9, target_count=1, clock="12:00:00", scan_ts=None,
        )

    def test_recovers_on_third_attempt(self):
        srv, handler = self.run_server("recover")
        try:
            pub = bridge.NtfyPublisher(self.cfg(srv.server_address[1]))
            res = pub.publish(self.alert(), None)
            self.assertTrue(res.ok)
            self.assertEqual(res.attempts, 3)
            self.assertEqual(res.message_id, "msg-123")
            self.assertEqual(handler.hits, 3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gives_up_after_three_attempts(self):
        srv, handler = self.run_server("fail")
        try:
            pub = bridge.NtfyPublisher(self.cfg(srv.server_address[1]))
            res = pub.publish(self.alert(), None)
            self.assertFalse(res.ok)
            self.assertEqual(res.attempts, 3)
            self.assertIsNone(res.message_id)
            self.assertIn("500", res.error or "")
            self.assertEqual(handler.hits, 3)
        finally:
            srv.shutdown()
            srv.server_close()


class ConfigAckTests(unittest.TestCase):
    def base_cfg(self, **overrides):
        cfg = {
            "scan_debug_dir": ".", "ntfy_url": "http://127.0.0.1:2586",
            "public_base_url": "http://127.0.0.1:2586",
            "ack_port": 2587, "ack_public_base_url": "http://127.0.0.1:2587",
            "escalate_after_sec": 30, "escalate_priority": 5,
            "escalate_title": "【未确认】热源告警",
            "escalate_tags": ["rotating_light", "warning"],
            "topic": "thermal-alert", "poll_interval": 0.4, "cooldown_sec": 30,
            "merge_deg": 10, "cluster_merge_deg": 12,
            "snapshot_url": "http://127.0.0.1:8089/snapshot.jpg",
            "snapshot_retries": 2, "snapshot_timeout_sec": 1.5,
            "image_settle_sec": 0.3, "ntfy_timeout_sec": 10, "priority": 4,
            "tags": ["warning", "fire"], "log_dir": "logs",
            "archive_dir": r"data\archive", "pid_file": r"data\watcher.pid",
            "retries": 3, "retry_interval_sec": 2, "parse_retries": 8,
            "max_scan_json_bytes": 4194304, "max_image_bytes": 20971520,
            "ntfy_cache_file": r"data\ntfy\cache.db",
            "ntfy_attachment_cache_dir": r"data\ntfy\attachments",
            "ntfy_cache_duration": "24h",
        }
        cfg.update(overrides)
        return cfg

    def load(self, **overrides):
        with tempfile.TemporaryDirectory(prefix="thermal-notify-cfg-") as td:
            p = Path(td) / "config.json"
            p.write_text(json.dumps(self.base_cfg(**overrides), ensure_ascii=False), encoding="utf-8")
            return bridge.load_config(p)

    def test_defaults_and_project_config(self):
        self.assertEqual(bridge.DEFAULT_CONFIG["ack_port"], 2587)
        self.assertEqual(bridge.DEFAULT_CONFIG["escalate_after_sec"], 30.0)
        self.assertEqual(bridge.DEFAULT_CONFIG["escalate_priority"], 5)
        self.assertEqual(bridge.DEFAULT_CONFIG["escalate_title"], "【未确认】热源告警")
        self.assertEqual(bridge.DEFAULT_CONFIG["escalate_tags"], ["rotating_light", "warning"])
        cfg_path = ROOT / "config.json"
        if not cfg_path.is_file():
            cfg_path = ROOT / "config.example.json"
        cfg = bridge.load_config(cfg_path)
        self.assertEqual(cfg["public_base_url"], "http://127.0.0.1:2586")
        self.assertEqual(cfg["ack_port"], 2587)
        self.assertEqual(cfg["ack_public_base_url"], "http://127.0.0.1:2587")
        self.assertEqual(cfg["escalate_after_sec"], 30.0)
        self.assertEqual(cfg["escalate_priority"], 5)
        self.assertEqual(cfg["escalate_tags"], ["rotating_light", "warning"])

    def test_tags_as_comma_string_normalized(self):
        cfg = self.load(escalate_tags="a, b ,c", tags="x,y")
        self.assertEqual(cfg["escalate_tags"], ["a", "b", "c"])
        self.assertEqual(cfg["tags"], ["x", "y"])

    def test_invalid_values_rejected(self):
        cases = [
            {"ack_port": 0}, {"ack_port": 65536}, {"ack_port": "abc"}, {"ack_port": True},
            {"ack_public_base_url": ""}, {"escalate_after_sec": 0},
            {"escalate_after_sec": -3}, {"escalate_after_sec": "x"},
            {"escalate_priority": 0}, {"escalate_priority": 6}, {"escalate_priority": True},
            {"escalate_title": ""}, {"escalate_tags": 123},
            {"escalate_tags": ["ok", 3]}, {"source_name": 123},
        ]
        for override in cases:
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    self.load(**override)

    def test_source_name_default_and_trim(self):
        self.assertEqual(bridge.DEFAULT_CONFIG["source_name"], "")
        cfg = self.load()
        self.assertEqual(cfg["source_name"], "")
        cfg = self.load(source_name="  1号机  ")
        self.assertEqual(cfg["source_name"], "1号机")


class AlertIdActionsTests(unittest.TestCase):
    def alert(self):
        return bridge.Alert(
            title="发现热源 · 正前方(center)", message="置信度：0.90\n时间：12:00:00",
            positions={"center"}, primary_position="center", az=0.0,
            best_score=0.9, target_count=1, clock="12:00:00", scan_ts=None,
        )

    def test_alert_id_unique_hex8(self):
        a = bridge.build_alert(make_bundle(observations=[
            {"position": "center", "az": 0, "pitch_aim": 0, "score": 0.9}]))
        b = bridge.build_alert(make_bundle(observations=[
            {"position": "center", "az": 0, "pitch_aim": 0, "score": 0.9}]))
        self.assertRegex(a.alert_id, r"^[0-9a-f]{8}$")
        self.assertRegex(b.alert_id, r"^[0-9a-f]{8}$")
        self.assertNotEqual(a.alert_id, b.alert_id)

    def test_ack_action_header_encoding(self):
        a = self.alert()
        header = bridge.build_ack_action_header(a, "http://127.0.0.1:2587/")
        self.assertIsNotNone(header)
        self.assertTrue(header.isascii())
        parts = header.split(", ")
        self.assertEqual(parts[0], "http")
        self.assertEqual(rfc2047_decode(parts[1]), "收到")
        self.assertEqual(parts[2], "http://127.0.0.1:2587/ack/%s" % a.alert_id)
        self.assertEqual(parts[3:], ["method=POST", "clear=true"])
        self.assertIsNone(bridge.build_ack_action_header(a, ""))

    def test_escalation_message_contains_required_fields(self):
        a = self.alert()
        msg = bridge.build_escalation_message(a, "http://127.0.0.1:2587")
        self.assertIn("告警编号：%s" % a.alert_id, msg)
        self.assertIn("30 秒内未点击收到，请立即查看", msg)
        self.assertIn("方向：正前方(center)", msg)
        self.assertIn("置信度：0.90", msg)
        self.assertIn("确认地址：http://127.0.0.1:2587/ack/%s" % a.alert_id, msg)
        self.assertNotIn("设备：", msg)

    def test_source_name_added_to_alert_and_escalation(self):
        a = self.alert()
        bridge.apply_source_name(a, " 1号机 ")
        self.assertEqual(a.source_name, "1号机")
        self.assertEqual(a.title, "发现热源 · 正前方(center) · 1号机")
        self.assertIn("设备：1号机", a.message)
        self.assertEqual(
            bridge.build_escalation_title(a, "【未确认】热源告警"),
            "【未确认】热源告警 · 1号机")
        msg = bridge.build_escalation_message(a, "http://192.168.1.100:2587")
        self.assertIn("设备：1号机", msg)
        self.assertIn("原始标题：发现热源 · 正前方(center) · 1号机", msg)
        self.assertIn("确认地址：http://192.168.1.100:2587/ack/%s" % a.alert_id, msg)

    def test_empty_source_name_keeps_original_texts(self):
        a = self.alert()
        before_title, before_msg = a.title, a.message
        bridge.apply_source_name(a, "  ")
        self.assertEqual(a.source_name, "")
        self.assertEqual(a.title, before_title)
        self.assertEqual(a.message, before_msg)
        self.assertEqual(bridge.build_escalation_title(a, "【未确认】热源告警"), "【未确认】热源告警")


class CaptureNtfy(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        type(self).requests.append({
            "method": "POST", "path": self.path, "headers": dict(self.headers), "body": body,
        })
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"id":"msg-cap"}')

    do_PUT = do_POST

    def log_message(self, fmt, *args):
        pass


class PublisherActionsTests(unittest.TestCase):
    def setUp(self):
        handler = type("Handler", (CaptureNtfy,), {"requests": []})
        self.handler = handler
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.cfg = {
            "ntfy_url": "http://127.0.0.1:%d" % self.srv.server_address[1],
            "topic": "thermal-alert", "priority": 4, "tags": ["warning", "fire"],
            "ack_public_base_url": "http://127.0.0.1:2587",
            "escalate_title": "【未确认】热源告警", "escalate_priority": 5,
            "escalate_tags": ["rotating_light", "warning"],
            "ntfy_timeout_sec": 2, "retries": 2, "retry_interval_sec": 0.02,
        }

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=2)

    def alert(self):
        return bridge.Alert(
            title="发现热源 · 正前方(center)", message="Confidence: 0.90\n时间：12:00:00",
            positions={"center"}, primary_position="center", az=0.0,
            best_score=0.9, target_count=1, clock="12:00:00", scan_ts=None,
        )

    def test_normal_publish_has_ack_actions_header(self):
        a = self.alert()
        res = bridge.NtfyPublisher(self.cfg).publish(a, None)
        self.assertTrue(res.ok)
        self.assertEqual(len(self.handler.requests), 1)
        req = self.handler.requests[0]
        h = {k.lower(): v for k, v in req["headers"].items()}
        self.assertIn("actions", h)
        actions = h["actions"]
        self.assertTrue(actions.isascii())
        parts = actions.split(", ")
        self.assertEqual(parts[0], "http")
        self.assertEqual(rfc2047_decode(parts[1]), "收到")
        self.assertEqual(parts[2], "http://127.0.0.1:2587/ack/%s" % a.alert_id)
        self.assertEqual(parts[3:], ["method=POST", "clear=true"])
        self.assertEqual(h["priority"], "4")
        self.assertEqual(h["tags"], "warning,fire")
        self.assertEqual(req["body"].decode("utf-8"), a.message)

    def test_escalation_publish_headers_and_body(self):
        a = self.alert()
        res = bridge.NtfyPublisher(self.cfg).publish_escalation(a)
        self.assertTrue(res.ok)
        req = self.handler.requests[0]
        h = {k.lower(): v for k, v in req["headers"].items()}
        self.assertEqual(rfc2047_decode(h["title"]), "【未确认】热源告警")
        self.assertEqual(h["priority"], "5")
        self.assertEqual(h["tags"], "rotating_light,warning")
        self.assertNotIn("actions", h)
        body = req["body"].decode("utf-8")
        self.assertIn("告警编号：%s" % a.alert_id, body)
        self.assertIn("30 秒内未点击收到，请立即查看", body)
        self.assertIn("方向：正前方(center)", body)
        self.assertIn("置信度：0.90", body)

    def test_escalation_publish_uses_source_name(self):
        a = self.alert()
        bridge.apply_source_name(a, "2号机")
        res = bridge.NtfyPublisher(self.cfg).publish_escalation(a)
        self.assertTrue(res.ok)
        req = self.handler.requests[0]
        h = {k.lower(): v for k, v in req["headers"].items()}
        self.assertEqual(rfc2047_decode(h["title"]), "【未确认】热源告警 · 2号机")
        body = req["body"].decode("utf-8")
        self.assertIn("设备：2号机", body)
        self.assertIn("原始标题：发现热源 · 正前方(center) · 2号机", body)


class FakePublisher:
    def __init__(self, ok=True):
        self.ok = ok
        self.escalations = []
        self.calls = []

    def publish(self, alert, image):
        self.calls.append((alert, image))
        return bridge.PublishResult(ok=self.ok, message_id="m1" if self.ok else None,
                                    error=None if self.ok else "boom", attempts=1)

    def publish_escalation(self, alert):
        self.escalations.append(alert)
        return bridge.PublishResult(ok=True, message_id="m-esc", error=None, attempts=1)


class AckManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="thermal-notify-ack-")
        self.dir = Path(self.tmp.name)
        self.cfg = {
            "archive_dir": str(self.dir / "archive"),
            "ack_public_base_url": "http://127.0.0.1:2587",
            "escalate_after_sec": 0.25,
            "escalate_priority": 5,
            "escalate_title": "【未确认】热源告警",
            "escalate_tags": ["rotating_light", "warning"],
            "log_dir": str(self.dir / "logs"),
        }
        self.pub = FakePublisher()
        self.mgr = bridge.AckManager(self.cfg, self.dir, self.pub)

    def tearDown(self):
        self.mgr.shutdown()
        self.tmp.cleanup()

    def alert(self):
        return bridge.Alert(
            title="发现热源 · 右前方(right)", message="置信度：0.77\n时间：12:00:00",
            positions={"right"}, primary_position="right", az=40.0,
            best_score=0.77, target_count=1, clock="12:00:00", scan_ts=None,
        )

    def archive(self):
        p = self.dir / "archive" / "pushes.jsonl"
        if not p.is_file():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_ack_cancels_escalation_and_is_idempotent(self):
        a = self.alert()
        self.assertTrue(self.mgr.register(a, "b1", "panorama"))
        self.assertEqual(self.mgr.timer_count(), 1)
        result, rec = self.mgr.acknowledge(a.alert_id)
        self.assertEqual(result, "acked")
        self.assertEqual(rec["state"], "acked")
        result2, _ = self.mgr.acknowledge(a.alert_id)
        self.assertEqual(result2, "duplicate")
        time.sleep(0.45)
        self.assertEqual(self.pub.escalations, [])
        self.assertEqual(self.mgr.timer_count(), 0)
        records = self.archive()
        self.assertEqual([r["status"] for r in records], ["ack"])
        self.assertEqual(records[0]["alert_id"], a.alert_id)
        self.assertFalse(records[0]["late"])

    def test_timeout_escalates_once_then_late_ack(self):
        a = self.alert()
        self.assertTrue(self.mgr.register(a, "b2", "panorama"))
        deadline = time.monotonic() + 2.5
        while not self.pub.escalations and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.pub.escalations), 1)
        self.assertEqual(self.pub.escalations[0].alert_id, a.alert_id)
        time.sleep(0.05)
        rec = self.mgr.get(a.alert_id)
        self.assertEqual(rec["state"], "escalated")
        self.assertEqual(rec["escalate_ntfy_id"], "m-esc")
        result, _ = self.mgr.acknowledge(a.alert_id)
        self.assertEqual(result, "late_ack")
        result2, _ = self.mgr.acknowledge(a.alert_id)
        self.assertEqual(result2, "duplicate_late")
        time.sleep(0.3)
        self.assertEqual(len(self.pub.escalations), 1)
        records = self.archive()
        self.assertEqual([r["status"] for r in records], ["escalated", "late_ack"])
        self.assertTrue(records[1]["late"])
        self.assertIn("0.25 秒内未点击收到，请立即查看", records[0]["escalate_message"])
        self.assertIn("告警编号：%s" % a.alert_id, records[0]["escalate_message"])

    def test_register_rejects_invalid_and_duplicate(self):
        a = self.alert()
        a.alert_id = "bad!"
        self.assertFalse(self.mgr.register(a))
        a2 = self.alert()
        self.assertTrue(self.mgr.register(a2))
        self.assertFalse(self.mgr.register(a2))

    def test_unknown_id(self):
        self.assertEqual(self.mgr.acknowledge("deadbeef"), ("unknown", None))

    def test_shutdown_cancels_pending_timers(self):
        a = self.alert()
        self.cfg_short = dict(self.cfg, escalate_after_sec=0.3)
        mgr = bridge.AckManager(self.cfg_short, self.dir, self.pub)
        self.assertTrue(mgr.register(a))
        mgr.shutdown()
        time.sleep(0.55)
        self.assertEqual(self.pub.escalations, [])
        self.assertEqual(mgr.get(a.alert_id)["state"], "cancelled")
        self.assertEqual(mgr.timer_count(), 0)


class AckHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="thermal-notify-http-")
        self.dir = Path(self.tmp.name)
        self.cfg = {
            "archive_dir": str(self.dir / "archive"),
            "ack_public_base_url": "http://127.0.0.1:2587",
            "escalate_after_sec": 5,
            "escalate_priority": 5,
            "escalate_title": "【未确认】热源告警",
            "escalate_tags": ["rotating_light", "warning"],
        }
        self.pub = FakePublisher()
        self.mgr = bridge.AckManager(self.cfg, self.dir, self.pub)
        self.srv = bridge.AckServer(self.mgr, "127.0.0.1", 0)
        self.srv.start()
        self.base = "http://127.0.0.1:%d" % self.srv.port

    def tearDown(self):
        self.srv.stop()
        self.mgr.shutdown()
        self.tmp.cleanup()

    def request(self, method, path):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=b"" if method == "POST" else None)
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def alert(self):
        return bridge.Alert(
            title="t", message="m", positions={"center"}, primary_position="center", az=0.0,
            best_score=0.9, target_count=1, clock="12:00:00", scan_ts=None,
        )

    def test_health_and_ack_endpoints(self):
        status, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        status, _ = self.request("GET", "/nope")
        self.assertEqual(status, 404)

        a = self.alert()
        self.mgr.register(a)
        status, body = self.request("POST", "/ack/%s" % a.alert_id)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], "acked")
        self.assertFalse(body["duplicate"])
        status, body = self.request("POST", "/ack/%s" % a.alert_id)
        self.assertEqual(status, 200)
        self.assertTrue(body["duplicate"])

        status, _ = self.request("POST", "/ack/deadbeef")
        self.assertEqual(status, 404)
        status, _ = self.request("POST", "/ack/not-valid")
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/ack/")
        self.assertEqual(status, 400)

    def test_port_occupied_raises_clear_error_and_does_not_touch_owner(self):
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        try:
            srv = bridge.AckServer(self.mgr, "127.0.0.1", port)
            with self.assertRaises(bridge.AckServerError) as cm:
                srv.start()
            self.assertIn("ack", str(cm.exception).lower())
            self.assertIn(str(port), str(cm.exception))
            # 原占用者仍然存活可连接
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                pass
        finally:
            holder.close()


class WatcherAckIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="thermal-notify-watcher-")
        self.dir = Path(self.tmp.name)
        self.cfg = dict(bridge.DEFAULT_CONFIG)
        self.cfg.update({
            "scan_debug_dir": str(self.dir / "scan_debug"),
            "poll_interval": 0.05,
            "cooldown_sec": 0,
            "snapshot_url": "",
            "snapshot_retries": 0,
            "image_settle_sec": 0,
            "ntfy_timeout_sec": 1,
            "retries": 1,
            "retry_interval_sec": 0.01,
            "log_dir": str(self.dir / "logs"),
            "archive_dir": str(self.dir / "archive"),
            "pid_file": str(self.dir / "watcher.pid"),
            "ntfy_url": "http://127.0.0.1:1",
            "topic": "thermal-alert",
            "ack_public_base_url": "http://127.0.0.1:2587",
            "escalate_after_sec": 5,
            "escalate_title": "【未确认】热源告警",
            "escalate_priority": 5,
            "escalate_tags": ["rotating_light", "warning"],
        })
        (self.dir / "scan_debug").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def bundle(self, name="20261222_120000_panorama"):
        return bridge.ScanBundle(
            name=name, path=self.dir / "scan_debug" / name, mode="panorama",
            ts=time.time(),
            observations=[bridge.Observation("center", 0.0, 0.0, 0.9, 1)],
            presence={"left": False, "center": True, "right": False},
        )

    def test_push_failure_does_not_register_timer(self):
        w = bridge.Watcher(self.cfg, self.dir)
        w.publisher = FakePublisher(ok=False)
        w.handle_bundle(self.bundle())
        self.assertEqual(w.ack_manager.timer_count(), 0)
        self.assertEqual(w.ack_manager.pending_count(), 0)
        w.shutdown()

    def test_push_success_registers_timer_and_shutdown_cancels(self):
        w = bridge.Watcher(self.cfg, self.dir)
        w.publisher = FakePublisher(ok=True)
        w.handle_bundle(self.bundle())
        self.assertEqual(w.ack_manager.timer_count(), 1)
        self.assertEqual(w.ack_manager.pending_count(), 1)
        w.shutdown()
        self.assertEqual(w.ack_manager.timer_count(), 0)

    def test_source_name_applied_in_watcher(self):
        self.cfg["source_name"] = "1号机"
        w = bridge.Watcher(self.cfg, self.dir)
        w.publisher = FakePublisher(ok=True)
        w.handle_bundle(self.bundle())
        alert = w.publisher.calls[0][0]
        self.assertEqual(alert.source_name, "1号机")
        self.assertEqual(alert.title, "发现热源 · 正前方(center) · 1号机")
        self.assertIn("设备：1号机", alert.message)
        w.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)