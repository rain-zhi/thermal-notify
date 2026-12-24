#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端自测: 启动临时 ntfy + bridge.py，用临时模拟 scan_debug 目录覆盖全部用例。

绝不写入真实 rbd_c13\\records\\scan_debug；所有调试包都创建在系统临时目录。
证据输出到 tests/evidence/e2e/。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import bridge  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
EVIDENCE = ROOT / "tests" / "evidence" / "e2e"
VENV_PYTHON = Path(os.environ.get(
    "THERMAL_NOTIFY_PYTHON", str(ROOT / ".venv" / "Scripts" / "python.exe")))
NTFY_EXE = Path(os.environ.get(
    "THERMAL_NOTIFY_NTFY_EXE", str(ROOT / "vendor" / "ntfy-server" / "ntfy.exe")))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now_clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def http_get(url: str, timeout: float = 5.0) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


def port_is_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def http_json(method: str, url: str, timeout: float = 3.0):
    data = b"" if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, {"raw": raw.decode("utf-8", "replace")}


class Evidence:
    def __init__(self) -> None:
        self.cases: List[Dict[str, Any]] = []
        self.current: Optional[Dict[str, Any]] = None
        self.extra: Dict[str, Any] = {}

    def begin(self, name: str, description: str) -> None:
        self.current = {"name": name, "description": description, "checks": [], "passed": False}
        self.cases.append(self.current)

    def check(self, condition: bool, desc: str, actual: Any = None) -> None:
        assert self.current is not None
        entry = {"check": desc, "ok": bool(condition)}
        if not condition:
            entry["actual"] = repr(actual)[:2000]
        self.current["checks"].append(entry)
        if not condition:
            raise AssertionError("[%s] %s | actual=%r" % (self.current["name"], desc, actual))

    def end(self) -> None:
        assert self.current is not None
        self.current["passed"] = all(c["ok"] for c in self.current["checks"]) and bool(self.current["checks"])
        self.current = None


class BundleFactory:
    def __init__(self, sim_dir: Path) -> None:
        self.sim_dir = sim_dir
        self.stamp = time.strftime("%Y%m%d_%H%M%S")
        self.n = 0

    def next_name(self, mode: str = "panorama") -> str:
        base = "%s_%s" % (self.stamp, mode)
        name = base if self.n == 0 else "%s_%d" % (base, self.n)
        self.n += 1
        return name

    def create(self, name: str, scan: Dict[str, Any], files: Optional[Dict[str, bytes]] = None,
               raw_json: Optional[bytes] = None) -> Path:
        bdir = self.sim_dir / name
        bdir.mkdir(parents=True, exist_ok=False)
        # 和热成像一致: 先写 scan.json, 再写 JPEG。
        if raw_json is not None:
            (bdir / "scan.json").write_bytes(raw_json)
        else:
            (bdir / "scan.json").write_text(
                json.dumps(scan, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        for rel, data in (files or {}).items():
            target = bdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return bdir


class Harness:
    def __init__(self) -> None:
        self.evidence = Evidence()
        self.work = Path(tempfile.mkdtemp(prefix="thermal-notify-e2e-"))
        self.sim_dir = self.work / "sim_scan_debug"
        self.sim_dir.mkdir()
        self.logs_dir = self.work / "logs"
        self.archive_dir = self.work / "data" / "archive"
        self.ntfy_dir = self.work / "ntfy"
        (self.ntfy_dir / "attachments").mkdir(parents=True)
        self.cfg_path = self.work / "config.test.json"
        self.watcher_proc: Optional[subprocess.Popen] = None
        self.watcher2_proc: Optional[subprocess.Popen] = None
        self.ntfy_proc: Optional[subprocess.Popen] = None
        self.watcher_out = None
        self.watcher_err = None
        self.ntfy_out_file = self.work / "ntfy.out.log"
        self.ntfy_err_file = self.work / "ntfy.err.log"
        self.watcher_out_file = self.work / "watcher.stdout.log"
        self.watcher_err_file = self.work / "watcher.stderr.log"
        self.public_base_url = ""
        self.topic = "thermal-alert"
        self.ntfy_local_url = "http://127.0.0.1:2586"
        self.ntfy_port = 2586
        self.cfg: Dict[str, Any] = {}
        self.messages_raw: List[Dict[str, Any]] = []
        self.downloaded: List[Dict[str, Any]] = []
        self.factory = BundleFactory(self.sim_dir)
        self.last_ids: set = set()

    # ---- setup ----
    def load_test_config(self) -> None:
        cfg_path = ROOT / "config.json"
        if not cfg_path.is_file():
            cfg_path = ROOT / "config.example.json"
        prod = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.public_base_url = prod["public_base_url"].rstrip("/")
        self.ntfy_local_url = prod["ntfy_url"].rstrip("/")
        self.topic = prod["topic"]
        parsed = urllib.parse.urlsplit(self.ntfy_local_url)
        self.ntfy_port = parsed.port or 80
        # 便于本机正式服务已占用 2586 时改端口跑测试（不改正式 config.json）
        override_port = os.environ.get("THERMAL_NOTIFY_TEST_NTFY_PORT", "").strip()
        if override_port:
            self.ntfy_port = int(override_port)
            self.ntfy_local_url = "http://127.0.0.1:%d" % self.ntfy_port
            self.public_base_url = self.ntfy_local_url
        cfg = dict(prod)
        ack_port = find_free_port()
        cfg.update({
            "scan_debug_dir": str(self.sim_dir),
            "ntfy_url": self.ntfy_local_url,
            "public_base_url": self.public_base_url,
            "poll_interval": 0.2,
            "cooldown_sec": 30,
            "merge_deg": 10,
            # 原 9 个用例不需要 30 秒升级，调大避免等待期间出现额外消息/存档。
            "escalate_after_sec": 9999,
            "ack_port": ack_port,
            "ack_public_base_url": "http://127.0.0.1:%d" % ack_port,
            "snapshot_url": "http://127.0.0.1:9/snapshot.jpg",  # 故意不可用
            "snapshot_retries": 2,
            "snapshot_timeout_sec": 0.4,
            "image_settle_sec": 0.2,
            "ntfy_timeout_sec": 5,
            "retries": 3,
            "retry_interval_sec": 0.2,
            "parse_retries": 6,
            "log_dir": str(self.logs_dir),
            "archive_dir": str(self.archive_dir),
            "pid_file": str(self.work / "data" / "watcher.pid"),
            "ntfy_cache_file": str(self.ntfy_dir / "cache.db"),
            "ntfy_attachment_cache_dir": str(self.ntfy_dir / "attachments"),
        })
        self.cfg = cfg
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def start_ntfy(self) -> None:
        if port_is_open("127.0.0.1", self.ntfy_port):
            raise RuntimeError("端口 %d 已被占用，拒绝启动测试 ntfy（不会杀未知进程）" % self.ntfy_port)
        args = [
            str(NTFY_EXE), "serve",
            "--listen-http", "0.0.0.0:%d" % self.ntfy_port,
            "--base-url", self.public_base_url,
            "--cache-file", str(self.ntfy_dir / "cache.db"),
            "--cache-duration", "24h",
            "--attachment-cache-dir", str(self.ntfy_dir / "attachments"),
            "--attachment-expiry-duration", "24h",
            "--attachment-total-size-limit", "500M",
            # 测试脚本高频 poll /json 很容易触发默认 60 次 burst 限流（HTTP 429），
            # 仅测试 ntfy 对 localhost 豁免；生产 service-ctl 参数不变。
            "--visitor-request-limit-exempt-hosts", "127.0.0.1,localhost",
        ]
        self.ntfy_out = self.ntfy_out_file.open("wb")
        self.ntfy_err = self.ntfy_err_file.open("wb")
        self.ntfy_proc = subprocess.Popen(
            args, cwd=str(ROOT), stdout=self.ntfy_out, stderr=self.ntfy_err,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.ntfy_proc.poll() is not None:
                raise RuntimeError("ntfy 提前退出 code=%s logs=%s" % (
                    self.ntfy_proc.returncode, self.ntfy_out_file.read_text(encoding="utf-8", errors="replace")[-2000:]))
            try:
                raw = http_get(self.ntfy_local_url + "/v1/health", timeout=1.0)
                health = json.loads(raw.decode("utf-8"))
                if health.get("healthy") is True:
                    self.evidence.extra["ntfy_health"] = health
                    return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("等待 ntfy /v1/health 超时")

    def start_watcher(self) -> None:
        args = [str(VENV_PYTHON), "-B", "-X", "utf8", "-u", str(ROOT / "bridge.py"), "--config", str(self.cfg_path)]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        self.watcher_out = self.watcher_out_file.open("wb")
        self.watcher_err = self.watcher_err_file.open("wb")
        self.watcher_proc = subprocess.Popen(
            args, cwd=str(ROOT), env=env, stdout=self.watcher_out, stderr=self.watcher_err,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    # ---- reading ----
    def watcher_log(self) -> str:
        p = self.logs_dir / "watcher.log"
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""

    def get_messages(self) -> List[Dict[str, Any]]:
        return self.get_messages_for(self.topic)

    def get_messages_for(self, topic: str) -> List[Dict[str, Any]]:
        url = "%s/%s/json?poll=1&since=all" % (self.ntfy_local_url, urllib.parse.quote(topic, safe=""))
        raw = http_get(url, timeout=5.0).decode("utf-8", errors="replace")
        msgs = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("event") == "message":
                msgs.append(obj)
        return msgs

    def wait_until(self, pred: Callable[[], Any], desc: str, timeout: float = 12.0) -> Any:
        deadline = time.monotonic() + timeout
        last_exc: Optional[Exception] = None
        while time.monotonic() < deadline:
            if self.watcher_proc is not None and self.watcher_proc.poll() is not None:
                raise RuntimeError("watcher 提前退出 code=%s\nstderr=%s\nlog=%s" % (
                    self.watcher_proc.returncode,
                    self.watcher_err_file.read_text(encoding="utf-8", errors="replace")[-2000:],
                    self.watcher_log()[-3000:],
                ))
            try:
                v = pred()
                if v:
                    return v
            except Exception as exc:
                last_exc = exc
            time.sleep(0.08)
        raise TimeoutError("等待超时: %s (last_exc=%r)\nlog_tail=%s" % (desc, last_exc, self.watcher_log()[-3000:]))

    def wait_log(self, needle: str, desc: str, timeout: float = 12.0) -> str:
        def _p():
            text = self.watcher_log()
            return text if needle in text else None
        return self.wait_until(_p, desc, timeout)

    def wait_new_message(self, expected_total: int, desc: str, timeout: float = 12.0) -> Dict[str, Any]:
        def _p():
            msgs = self.get_messages()
            if len(msgs) >= expected_total:
                new = [m for m in msgs if m.get("id") not in self.last_ids]
                if new:
                    return new[0]
            return None
        msg = self.wait_until(_p, desc, timeout)
        self.last_ids.add(msg.get("id"))
        return msg

    def verify_attachment(self, msg: Dict[str, Any], source_fixture: str, ev: Evidence) -> bytes:
        att = msg.get("attachment")
        ev.check(isinstance(att, dict), "消息带 attachment 对象", att)
        assert isinstance(att, dict)
        url = att.get("url", "")
        parsed = urllib.parse.urlsplit(url)
        expected_netloc = urllib.parse.urlsplit(self.public_base_url).netloc
        ev.check(parsed.scheme == "http" and parsed.netloc == expected_netloc,
                 "附件 URL 使用公网/局域网 base-url 而非 127.0.0.1", url)
        data = http_get(url, timeout=8.0)
        fixture = (FIXTURES / source_fixture).read_bytes()
        ev.check(data == fixture, "下载的附件字节与预期图片一致 (%s)" % source_fixture,
                 {"got_sha": sha256_bytes(data), "exp_sha": sha256_bytes(fixture), "len": len(data)})
        ev.check(bridge.is_jpeg_bytes(data), "下载的附件是合法 JPEG (SOI/EOI)", data[:8])
        out_dir = self.work / "downloaded_attachments"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / ("%s_%s.jpg" % (msg.get("id"), source_fixture))
        out_path.write_bytes(data)
        self.downloaded.append({
            "message_id": msg.get("id"), "url": url, "saved_filename": out_path.name,
            "bytes": len(data), "sha256": sha256_bytes(data), "expected_fixture": source_fixture,
        })
        return data

    # ---- cases ----
    def run(self) -> None:
        ev = self.evidence
        F = {name: (FIXTURES / name).read_bytes() for name in
             ("annotated.jpg", "raw.jpg", "left.jpg", "center.jpg", "right.jpg")}

        # 启动前旧包（基线）
        old_ts = time.time() - 3600
        self.factory.create("20000101_000000_panorama", {
            "mode": "panorama", "ts": old_ts,
            "observations": [{"position": "center", "az": -77.7, "pitch_aim": 20.0,
                              "track_id": 1, "score": 0.99, "edge_clipped": False}],
            "presence": {"left": False, "center": True, "right": False}, "error": None,
        }, {"pano_annotated.jpg": F["annotated.jpg"]})

        self.load_test_config()
        self.start_ntfy()
        self.start_watcher()
        self.wait_log("启动基线：", "watcher 输出启动基线日志")
        self.wait_until(lambda: "已有 1 个调试包" in self.watcher_log(), "基线识别 1 个已有调试包")
        time.sleep(0.8)

        ev.begin("startup_baseline", "启动前已有的旧包不重推")
        msgs = self.get_messages()
        ev.check(len(msgs) == 0, "启动后 ntfy 无消息（旧包被记为基线）", msgs)
        text = self.watcher_log()
        ev.check("启动基线：" in text and "已有 1 个调试包" in text, "日志记录基线数量", text[-500:])
        ev.end()

        # Case 1: observations -> 通知, pano_annotated, 中文标题/正文精确
        ev.begin("observations_with_annotated", "有 observations 的包：发通知、标题/正文/方向/置信度/时间正确、附件为 pano_annotated.jpg")
        ts1 = time.time()
        clock1 = now_clock(ts1)
        name1 = self.factory.next_name()
        self.factory.create(name1, {
            "mode": "panorama", "ts": ts1,
            "observations": [
                {"position": "center", "az": 12.34, "pitch_aim": -4.56, "track_id": 7, "score": 0.912, "edge_clipped": False},
                {"position": "left", "az": -35.0, "pitch_aim": -2.0, "track_id": 9, "score": 0.703, "edge_clipped": False},
            ],
            "presence": {"left": True, "center": True, "right": False}, "error": None,
        }, {
            "pano_annotated.jpg": F["annotated.jpg"],
            "pano_raw.jpg": F["raw.jpg"],
            "frames/center.jpg": F["center.jpg"],
            "frames/left.jpg": F["left.jpg"],
        })
        msg1 = self.wait_new_message(1, "等待 case1 通知")
        exp_title1 = "发现热源 · 正前方(center)"
        exp_msg1 = (
            "置信度：0.91\n"
            "云台：yaw 12.3° / pitch -4.6°\n"
            "目标数：2\n"
            "其他热源：左前方(left) 0.70\n"
            "时间：%s" % clock1
        )
        ev.check(msg1.get("title") == exp_title1, "中文标题精确（RFC2047 编码后服务器解码）", msg1.get("title"))
        ev.check(msg1.get("message") == exp_msg1, "中文正文精确（含换行/置信度/云台/目标数/其他热源/时间）", msg1.get("message"))
        ev.check("正前方(center)" in msg1.get("title", ""), "标题方向为 正前方(center)")
        ev.check("0.91" in msg1.get("message", ""), "正文置信度保留两位小数 0.91")
        ev.check("时间：%s" % clock1 in msg1.get("message", ""), "正文时间 HH:MM:SS 与 scan.ts 一致", clock1)
        ev.check(msg1.get("priority") == 4 and msg1.get("tags") == ["warning", "fire"],
                 "priority=4, tags=warning,fire", {"priority": msg1.get("priority"), "tags": msg1.get("tags")})
        self.verify_attachment(msg1, "annotated.jpg", ev)
        case1_done_mono = time.monotonic()
        text = self.watcher_log()
        ev.check("图片附件: 调试包 pano_annotated.jpg" in text, "选图优先级: pano_annotated.jpg 被选中")
        ev.end()

        # Case 2: presence only -> 通知, pano_raw
        ev.begin("presence_only_with_raw", "只有 presence 的包：发通知、无置信度、附件为 pano_raw.jpg")
        ts2 = time.time()
        clock2 = now_clock(ts2)
        name2 = self.factory.next_name()
        self.factory.create(name2, {
            "mode": "panorama", "ts": ts2, "observations": [],
            "presence": {"left": False, "center": False, "right": True}, "error": None,
        }, {"pano_raw.jpg": F["raw.jpg"], "frames/right.jpg": F["right.jpg"]})
        msg2 = self.wait_new_message(2, "等待 case2 通知")
        exp_title2 = "发现热源 · 右前方(right)"
        exp_msg2 = (
            "全景判定发现热源（大面积/未锁定目标）\n"
            "方向：右前方(right)\n"
            "时间：%s" % clock2
        )
        ev.check(msg2.get("title") == exp_title2, "presence-only 标题正确", msg2.get("title"))
        ev.check(msg2.get("message") == exp_msg2, "presence-only 正文正确且不带置信度", msg2.get("message"))
        ev.check("置信度" not in msg2.get("message", ""), "presence-only 正文不含置信度")
        self.verify_attachment(msg2, "raw.jpg", ev)
        ev.check("图片附件: 调试包 pano_raw.jpg" in self.watcher_log(), "无 annotated 时选 pano_raw.jpg")
        ev.end()

        # Case 3: no heat -> 不发
        ev.begin("no_heat", "无热源包：不推送，只写日志")
        name3 = self.factory.next_name()
        self.factory.create(name3, {
            "mode": "panorama", "ts": time.time(), "observations": [],
            "presence": {"left": False, "center": False, "right": False}, "error": None,
        }, {"pano_annotated.jpg": F["annotated.jpg"]})
        self.wait_until(lambda: ("无热源" in self.watcher_log() and name3 in self.watcher_log()),
                        "等待无热源日志")
        time.sleep(0.6)
        msgs = self.get_messages()
        ev.check(len(msgs) == 2, "无热源未产生新消息", len(msgs))
        ev.check("无热源：包=%s" % name3 in self.watcher_log(), "日志记录无热源不推送")
        ev.end()

        # Case 4: 30s cooldown same direction -> suppressed
        ev.begin("cooldown_suppressed", "30 秒冷却内同方向（Δaz <= 10°）第二个包：被抑制并记日志")
        ts4 = time.time()
        name4 = self.factory.next_name()
        self.factory.create(name4, {
            "mode": "panorama", "ts": ts4,
            "observations": [
                {"position": "center", "az": 15.0, "pitch_aim": -3.0, "track_id": 5, "score": 0.80, "edge_clipped": False},
            ],
            "presence": {"left": False, "center": True, "right": False}, "error": None,
        }, {"pano_annotated.jpg": F["annotated.jpg"]})
        self.wait_until(lambda: ("冷却抑制 suppressed" in self.watcher_log() and name4 in self.watcher_log()),
                        "等待冷却抑制日志")
        time.sleep(0.6)
        msgs = self.get_messages()
        ev.check(len(msgs) == 2, "冷却抑制期间未产生新消息", len(msgs))
        log4 = self.watcher_log()
        ev.check("包=%s 标题=发现热源 · 正前方(center)" % name4 in log4, "日志标明被抑制包的标题")
        ev.check("冷却抑制 suppressed" in log4, "日志包含 suppressed 标记")
        # 距 case1 推送在 30 秒内
        elapsed = time.monotonic() - case1_done_mono
        ev.check(elapsed < 30, "距离同方向上次推送仍在 30 秒窗口内（elapsed=%.2fs）" % elapsed)
        ev.end()

        # Case 5: no images + snapshot unavailable -> text only
        ev.begin("no_image_text_only", "无图片包且 snapshot 不可用：纯文字通知")
        ts5 = time.time()
        clock5 = now_clock(ts5)
        name5 = self.factory.next_name()
        self.factory.create(name5, {
            "mode": "panorama", "ts": ts5,
            "observations": [
                {"position": "left", "az": -44.0, "pitch_aim": 1.0, "track_id": 12, "score": 0.661, "edge_clipped": False},
            ],
            "presence": {"left": True, "center": False, "right": False}, "error": None,
        })
        msg3 = self.wait_new_message(3, "等待 case5 纯文字通知", timeout=15)
        exp_msg5 = (
            "置信度：0.66\n"
            "云台：yaw -44.0° / pitch 1.0°\n"
            "目标数：1\n"
            "时间：%s" % clock5
        )
        ev.check(msg3.get("title") == "发现热源 · 左前方(left)", "纯文字通知标题正确", msg3.get("title"))
        ev.check(msg3.get("message") == exp_msg5, "纯文字通知正文正确", msg3.get("message"))
        ev.check(not msg3.get("attachment"), "纯文字通知无 attachment", msg3.get("attachment"))
        log5 = self.watcher_log()
        ev.check("snapshot 获取失败 (1/2)" in log5 and "snapshot 获取失败 (2/2)" in log5,
                 "snapshot 尝试 2 次均失败并忽略")
        ev.check("将发送纯文字通知" in log5, "日志记录退回纯文字通知")
        ev.end()

        # Case 6: malformed scan.json -> retries, skip, no crash
        ev.begin("malformed_json_skip", "残缺/非法 scan.json：短间隔重试后记日志跳过，不崩溃")
        name6 = self.factory.next_name()
        bad_raw = ('{"mode":"panorama","ts":%f,"observations":[{"position":"center","az":' % time.time()).encode("utf-8")
        self.factory.create(name6, {}, raw_json=bad_raw)
        self.wait_until(
            lambda: ("重试 6 次仍不可用，跳过" in self.watcher_log() and name6 in self.watcher_log()),
            "等待非法 scan.json 重试耗尽并跳过", timeout=12,
        )
        ev.check(self.watcher_proc is not None and self.watcher_proc.poll() is None,
                 "非法 scan.json 后 watcher 仍存活", None if self.watcher_proc is None else self.watcher_proc.poll())
        log6 = self.watcher_log()
        ev.check(("调试包 %s 的 scan.json 暂不可用（第 1/6 次" % name6) in log6,
                 "日志记录解析失败重试（第 1/6 次）")
        ev.check("重试 6 次仍不可用，跳过" in log6, "日志记录重试耗尽后跳过")
        ev.check(len(self.get_messages()) == 3, "非法包未产生通知", len(self.get_messages()))
        ev.end()

        # Case 7: after bad package, normal package still processed (frames fallback)
        # 同时覆盖跨位置重复观测聚类: left 30.0/0.70 与 center 26.0/0.75 方位差 4° < 12°
        # 应合并为 1 个物理热源 (目标数 1，不列其他热源)。
        ev.begin("recovery_after_bad_with_frame", "非法包之后正常包仍能处理 + 跨位置重复观测聚类为 1 个目标 + frames/center.jpg 兜底")
        ts7 = time.time()
        clock7 = now_clock(ts7)
        name7 = self.factory.next_name()
        self.factory.create(name7, {
            "mode": "panorama", "ts": ts7,
            "observations": [
                {"position": "left", "az": 30.0, "pitch_aim": 0.8, "track_id": 9, "score": 0.70, "edge_clipped": False},
                {"position": "center", "az": 26.0, "pitch_aim": 1.2, "track_id": 8, "score": 0.75, "edge_clipped": False},
            ],
            "presence": {"left": True, "center": True, "right": False}, "error": None,
        }, {"frames/center.jpg": F["center.jpg"]})
        msg4 = self.wait_new_message(4, "等待 case7 恢复通知")
        exp_msg7 = (
            "置信度：0.75\n"
            "云台：yaw 26.0° / pitch 1.2°\n"
            "目标数：1\n"
            "时间：%s" % clock7
        )
        ev.check(msg4.get("title") == "发现热源 · 正前方(center)", "恢复包标题正确", msg4.get("title"))
        ev.check(msg4.get("message") == exp_msg7, "恢复包正文正确：跨位置 Δaz=4° 合并为目标数 1、无其他热源（Δaz=13.66° > 10° 未被冷却抑制）", msg4.get("message"))
        ev.check("其他热源" not in msg4.get("message", ""), "跨位置重复观测未误列其他热源")
        self.verify_attachment(msg4, "center.jpg", ev)
        ev.check("图片附件: 调试包 frames/center.jpg" in self.watcher_log(), "无全景图时选 frames/<最佳position>.jpg")
        ev.end()

        # Final aggregate checks
        ev.begin("aggregate", "汇总校验：消息总数、旧包未重推、存档记录、中文编码")
        msgs = self.get_messages()
        ev.check(len(msgs) == 4, "总计恰好 4 条通知（1 旧包+1 无热源+1 冷却+1 非法包均未推送）", len(msgs))
        all_blob = json.dumps(msgs, ensure_ascii=False)
        ev.check("-77.7" not in all_blob, "旧包（yaw -77.7°）未被重推")
        for m in msgs:
            ev.check(m.get("topic") == self.topic, "消息 topic 为 %s" % self.topic, m.get("topic"))
            ev.check(m.get("priority") == 4 and m.get("tags") == ["warning", "fire"],
                     "每条消息 priority=4 tags=warning,fire", {"id": m.get("id"), "p": m.get("priority"), "t": m.get("tags")})
        ev.check(all(v["url"].split("/")[2] == urllib.parse.urlsplit(self.public_base_url).netloc for v in self.downloaded),
                 "所有附件 URL 均为局域网地址 %s" % self.public_base_url)
        pushes_path = self.archive_dir / "pushes.jsonl"
        ev.check(pushes_path.is_file(), "存档 pushes.jsonl 存在")
        records = [json.loads(x) for x in pushes_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        ev.check([r["status"] for r in records] == ["sent", "sent", "suppressed", "sent", "sent"],
                 "推送记录状态序列正确（sent,sent,suppressed,sent,sent）", [r["status"] for r in records])
        img_files = [r["image_file"] for r in records if r.get("image_file")]
        ev.check(len(img_files) == 3 and all(Path(p).is_file() for p in img_files),
                 "3 条带图通知的存档图片存在", len(img_files))
        ev.check(all(r["message"] for r in records), "存档记录包含中文正文")
        ev.end()
        self.messages_raw = self.get_messages()

        # ---- 第二阶段：收到按钮 / ack 服务 / 未确认升级 ----
        self.run_ack_phase(F)

    def run_ack_phase(self, F: Dict[str, bytes]) -> None:
        ev = self.evidence
        work2 = self.work / "ack_phase"
        sim2 = work2 / "sim_scan_debug"
        sim2.mkdir(parents=True)
        logs2 = work2 / "logs"
        archive2 = work2 / "data" / "archive"
        topic2 = "thermal-alert-acktest"
        ack_port = find_free_port()
        ack_base = "http://127.0.0.1:%d" % ack_port
        cfg2 = dict(self.cfg)
        cfg2.update({
            "scan_debug_dir": str(sim2),
            "poll_interval": 0.1,
            "cooldown_sec": 30,
            "topic": topic2,
            "escalate_after_sec": 0.6,
            "escalate_priority": 5,
            "escalate_title": "【未确认】热源告警",
            "escalate_tags": ["rotating_light", "warning"],
            "ack_port": ack_port,
            "ack_public_base_url": ack_base,
            "snapshot_url": "http://127.0.0.1:9/snapshot.jpg",
            "image_settle_sec": 0.1,
            "retries": 2,
            "retry_interval_sec": 0.1,
            "ntfy_timeout_sec": 3,
            "log_dir": str(logs2),
            "archive_dir": str(archive2),
            "pid_file": str(work2 / "data" / "watcher.pid"),
        })
        cfg2_path = work2 / "config.ack.json"
        work2.mkdir(parents=True, exist_ok=True)
        cfg2_path.write_text(json.dumps(cfg2, ensure_ascii=False, indent=2), encoding="utf-8")
        out2 = (work2 / "watcher.stdout.log").open("wb")
        err2 = (work2 / "watcher.stderr.log").open("wb")
        self._ack_phase_files = {
            "logs": logs2, "archive": archive2, "work": work2, "topic": topic2,
            "ack_port": ack_port, "ack_base": ack_base,
        }
        try:
            args = [str(VENV_PYTHON), "-B", "-X", "utf8", "-u", str(ROOT / "bridge.py"),
                    "--config", str(cfg2_path)]
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONUNBUFFERED"] = "1"
            self.watcher2_proc = subprocess.Popen(
                args, cwd=str(ROOT), env=env, stdout=out2, stderr=err2,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            def log2() -> str:
                p = logs2 / "watcher.log"
                return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""

            def wait2(pred: Callable[[], Any], desc: str, timeout: float = 12.0) -> Any:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if self.watcher2_proc is not None and self.watcher2_proc.poll() is not None:
                        raise RuntimeError("watcher2 提前退出 code=%s\nstderr=%s\nlog=%s" % (
                            self.watcher2_proc.returncode,
                            (work2 / "watcher.stderr.log").read_text(encoding="utf-8", errors="replace")[-2000:],
                            log2()[-3000:]))
                    try:
                        v = pred()
                        if v:
                            return v
                    except Exception:
                        pass
                    time.sleep(0.08)
                raise TimeoutError("等待超时: %s\nlog_tail=%s" % (desc, log2()[-3000:]))

            wait2(lambda: "ack 服务已监听" in log2(), "ack 服务监听日志")
            wait2(lambda: "启动基线：" in log2(), "watcher2 启动基线")
            seen2: set = set()

            def wait_msg2(total: int, desc: str, timeout: float = 12.0) -> Dict[str, Any]:
                def _p():
                    msgs = self.get_messages_for(topic2)
                    if len(msgs) >= total:
                        new = [m for m in msgs if m.get("id") not in seen2]
                        if new:
                            return new[0]
                    return None
                msg = wait2(_p, desc, timeout)
                seen2.add(msg.get("id"))
                return msg

            def mk_bundle(name: str, observations: List[Dict[str, Any]], ts: float) -> Path:
                bdir = sim2 / name
                bdir.mkdir(parents=True, exist_ok=False)
                (bdir / "scan.json").write_text(json.dumps({
                    "mode": "panorama", "ts": ts, "observations": observations,
                    "presence": {"left": True, "center": True, "right": True}, "error": None,
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                (bdir / "pano_annotated.jpg").write_bytes(F["annotated.jpg"])
                return bdir

            # Case A: 健康检查 + 带按钮通知 + ack 取消升级 + 重复 ack 幂等
            ev.begin("ack_health_and_button_cancel", "ack 服务 /health、通知带“收到”按钮、POST /ack 取消升级、重复 POST 幂等")
            status, health = http_json("GET", ack_base + "/health")
            ev.check(status == 200 and health == {"ok": True}, "GET /health 返回 200 {\"ok\": true}", (status, health))
            ts_a = time.time()
            name_a = "20261222_120100_panorama"
            mk_bundle(name_a, [
                {"position": "center", "az": 10.0, "pitch_aim": 0.0, "track_id": 1, "score": 0.91, "edge_clipped": False},
            ], ts_a)
            msg_a = wait_msg2(1, "等待 phase2 caseA 初始通知")
            ev.check(msg_a.get("title") == "发现热源 · 正前方(center)", "初始通知标题正确", msg_a.get("title"))
            actions = msg_a.get("actions")
            ev.check(isinstance(actions, list) and len(actions) == 1, "消息带 1 个 action（收到按钮）", actions)
            act = actions[0]
            ev.check(act.get("action") == "http", "action 类型为 http", act)
            ev.check(act.get("label") == "收到", "按钮 label 为中文“收到”（RFC2047 已被 ntfy 服务端解码）", act.get("label"))
            ev.check(act.get("method") == "POST", "按钮 method=POST", act)
            ev.check(act.get("clear") is True or act.get("clear") == "true", "按钮 clear=true", act)
            ack_url = act.get("url")
            ev.check(ack_url == "%s/ack/%s" % (ack_base, act.get("url", "").rsplit("/", 1)[-1]),
                     "按钮 URL 指向 ack_public_base_url/ack/<alert_id>", ack_url)
            alert_id_a = ack_url.rsplit("/", 1)[-1]
            ev.check(re.match(r"^[0-9a-f]{8}$", alert_id_a) is not None, "alert_id 为 8 位 hex", alert_id_a)
            self.verify_attachment(msg_a, "annotated.jpg", ev)

            status, body = http_json("POST", ack_url)
            ev.check(status == 200 and body.get("ok") is True and body.get("result") == "acked",
                     "POST /ack/<id> 返回 200 result=acked", (status, body))
            status, body = http_json("POST", ack_url)
            ev.check(status == 200 and body.get("duplicate") is True, "重复 POST /ack/<id> 幂等 200 duplicate=true", (status, body))
            wait2(lambda: "收到确认 ack alert_id=%s" % alert_id_a in log2(), "日志记录收到确认 ack")
            time.sleep(1.2)  # > escalate_after_sec=0.6，确认无升级
            msgs_a = self.get_messages_for(topic2)
            ev.check(len(msgs_a) == 1, "已确认告警超过 escalate_after_sec 后仍无升级通知", len(msgs_a))
            ev.check("告警超时未确认" not in log2(), "日志无超时升级记录", log2()[-1000:])
            ev.end()

            # Case B: 未 ack 超时升级 -> 迟到确认
            ev.begin("escalate_on_timeout_and_late_ack", "未确认超时发送【未确认】热源告警（priority=5/tags），迟到 ack 不再发通知")
            ts_b = time.time()
            name_b = "20261222_120101_panorama"
            mk_bundle(name_b, [
                {"position": "right", "az": 60.0, "pitch_aim": 1.0, "track_id": 2, "score": 0.80, "edge_clipped": False},
            ], ts_b)
            msg_b1 = wait_msg2(2, "等待 phase2 caseB 初始通知")
            ev.check(msg_b1.get("title") == "发现热源 · 右前方(right)", "caseB 初始通知标题正确", msg_b1.get("title"))
            id_b = msg_b1["actions"][0]["url"].rsplit("/", 1)[-1]
            msg_b2 = wait_msg2(3, "等待未确认升级通知", timeout=10)
            ev.check(msg_b2.get("title") == "【未确认】热源告警", "升级通知标题为【未确认】热源告警", msg_b2.get("title"))
            ev.check(msg_b2.get("priority") == 5, "升级通知 priority=5", msg_b2.get("priority"))
            ev.check(msg_b2.get("tags") == ["rotating_light", "warning"],
                     "升级通知 tags=rotating_light,warning", msg_b2.get("tags"))
            ev.check(not msg_b2.get("attachment"), "升级通知为纯文字（无 attachment）", msg_b2.get("attachment"))
            body_b = msg_b2.get("message", "")
            ev.check("告警编号：%s" % id_b in body_b, "升级正文含告警编号", body_b)
            ev.check("0.6 秒内未点击收到，请立即查看" in body_b, "升级正文含“0.6 秒内未点击收到，请立即查看”", body_b)
            ev.check("方向：右前方(right)" in body_b, "升级正文含方向", body_b)
            ev.check("置信度：0.80" in body_b, "升级正文含置信度", body_b)
            ev.check("确认地址：%s/ack/%s" % (ack_base, id_b) in body_b, "升级正文含确认地址", body_b)
            wait2(lambda: "升级通知已发送 alert_id=%s" % id_b in log2(), "日志记录升级通知已发送")
            status, body = http_json("POST", "%s/ack/%s" % (ack_base, id_b))
            ev.check(status == 200 and body.get("late") is True and body.get("result") == "late_ack",
                     "升级后 ack 返回 200 late_ack", (status, body))
            status, body = http_json("POST", "%s/ack/%s" % (ack_base, id_b))
            ev.check(status == 200 and body.get("duplicate") is True and body.get("late") is True,
                     "升级后重复 ack 幂等 duplicate_late", (status, body))
            time.sleep(0.9)
            msgs_b = self.get_messages_for(topic2)
            ev.check(len(msgs_b) == 3, "升级后迟到 ack 不再产生任何通知", len(msgs_b))
            wait2(lambda: "收到迟到确认 late_ack alert_id=%s" % id_b in log2(), "日志记录迟到确认")
            ev.end()

            # Case C: 未知/非法 id 状态码 + 存档记录
            ev.begin("ack_errors_and_archive", "未知 id 404、非法 id 400、存档含 ack/escalated/late_ack 且不破坏原字段")
            status, body = http_json("POST", ack_base + "/ack/deadbeef")
            ev.check(status == 404 and body.get("ok") is False, "未知 alert_id 返回 404", (status, body))
            status, body = http_json("POST", ack_base + "/ack/not-valid")
            ev.check(status == 400 and body.get("ok") is False, "非法 alert_id 返回 400", (status, body))
            status, body = http_json("GET", ack_base + "/unknown")
            ev.check(status == 404, "未知 GET 路径返回 404", (status, body))
            pushes2 = archive2 / "pushes.jsonl"
            ev.check(pushes2.is_file(), "phase2 存档 pushes.jsonl 存在")
            recs2 = [json.loads(x) for x in pushes2.read_text(encoding="utf-8").splitlines() if x.strip()]
            statuses2 = [r["status"] for r in recs2]
            ev.check(statuses2 == ["sent", "ack", "sent", "escalated", "late_ack"],
                     "存档状态序列为 sent,ack,sent,escalated,late_ack", statuses2)
            sent_recs = [r for r in recs2 if r["status"] == "sent"]
            ev.check(all(r.get("alert_id") and len(r["alert_id"]) == 8 for r in sent_recs),
                     "原有 sent 记录保留全部字段并新增 alert_id", [r.get("alert_id") for r in sent_recs])
            ev.check(all(set(["bundle", "mode", "title", "message", "positions", "primary_position",
                              "az", "best_score", "target_count", "ntfy_id", "image_source", "image_file"]).issubset(r.keys())
                         for r in sent_recs), "sent 记录兼容原有字段", list(sent_recs[0].keys()) if sent_recs else None)
            esc_rec = [r for r in recs2 if r["status"] == "escalated"][0]
            ev.check(esc_rec["alert_id"] == id_b and esc_rec["escalate_ntfy_id"],
                     "escalated 记录含 alert_id 与升级 ntfy_id", esc_rec.get("escalate_ntfy_id"))
            late_rec = [r for r in recs2 if r["status"] == "late_ack"][0]
            ev.check(late_rec["alert_id"] == id_b and late_rec["late"] is True, "late_ack 记录标记 late=true", late_rec)
            ack_rec = [r for r in recs2 if r["status"] == "ack"][0]
            ev.check(ack_rec["alert_id"] == alert_id_a and ack_rec["late"] is False, "ack 记录标记 late=false", ack_rec)
            ev.end()
            self._ack_phase_files["messages"] = self.get_messages_for(topic2)
            self._ack_phase_files["log_text"] = log2()
            self._ack_phase_files["records"] = recs2
            self.evidence.extra["ack_phase"] = {
                "topic": topic2, "ack_base": ack_base,
                "messages": self._ack_phase_files["messages"],
                "records": recs2,
            }
        finally:
            proc = self.watcher2_proc
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)
            for fh in (out2, err2):
                try:
                    fh.close()
                except Exception:
                    pass
            time.sleep(0.3)
            port_still = port_is_open("127.0.0.1", ack_port)
            self.evidence.extra["ack_phase_port_after_stop"] = {"port": ack_port, "still_open": port_still}

    # ---- teardown / evidence ----
    def stop_procs(self) -> None:
        for name, proc in (("watcher", self.watcher_proc), ("ntfy", self.ntfy_proc)):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)
        for fh in (self.watcher_out, self.watcher_err, getattr(self, "ntfy_out", None), getattr(self, "ntfy_err", None)):
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass

    def collect_evidence(self) -> None:
        if EVIDENCE.exists():
            shutil.rmtree(EVIDENCE)
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        # 日志与存档
        shutil.copy2(self.logs_dir / "watcher.log", EVIDENCE / "watcher.log") if (self.logs_dir / "watcher.log").is_file() else None
        for src, dst in [
            (self.watcher_out_file, "watcher.stdout.log"),
            (self.watcher_err_file, "watcher.stderr.log"),
            (self.ntfy_out_file, "ntfy.out.log"),
            (self.ntfy_err_file, "ntfy.err.log"),
            (self.archive_dir / "pushes.jsonl", "pushes.jsonl"),
        ]:
            if src.is_file():
                shutil.copy2(src, EVIDENCE / dst)
        if self.archive_dir.is_dir():
            adst = EVIDENCE / "archive_images"
            adst.mkdir(exist_ok=True)
            for p in self.archive_dir.glob("*.jpg"):
                shutil.copy2(p, adst / p.name)
        if (self.work / "downloaded_attachments").is_dir():
            adst = EVIDENCE / "attachments"
            adst.mkdir(exist_ok=True)
            for p in (self.work / "downloaded_attachments").glob("*"):
                shutil.copy2(p, adst / p.name)
            for item in self.downloaded:
                item["saved"] = str(adst / item["saved_filename"])
        ap = getattr(self, "_ack_phase_files", None)
        if ap:
            adst = EVIDENCE / "ack_phase"
            adst.mkdir(exist_ok=True)
            work2 = ap["work"]
            for src, dst in [
                (ap["logs"] / "watcher.log", adst / "watcher.log"),
                (ap["archive"] / "pushes.jsonl", adst / "pushes.jsonl"),
                (work2 / "watcher.stdout.log", adst / "watcher.stdout.log"),
                (work2 / "watcher.stderr.log", adst / "watcher.stderr.log"),
            ]:
                if src.is_file():
                    shutil.copy2(src, dst)
            if ap.get("messages") is not None:
                (adst / "ntfy_messages.json").write_text(
                    json.dumps(ap["messages"], ensure_ascii=False, indent=2), encoding="utf-8")
            if ap.get("records") is not None:
                (adst / "records.json").write_text(
                    json.dumps(ap["records"], ensure_ascii=False, indent=2), encoding="utf-8")
        if self.sim_dir.is_dir():
            sdst = EVIDENCE / "sim_bundles"
            sdst.mkdir(exist_ok=True)
            for bdir in sorted(self.sim_dir.iterdir()):
                if bdir.is_dir():
                    sj = bdir / "scan.json"
                    if sj.is_file():
                        shutil.copy2(sj, sdst / (bdir.name + ".json"))
        if self.work.is_dir():
            # 记录模拟调试包结构（文件名/大小）
            pkg_manifest = {}
            for bdir in sorted(self.sim_dir.iterdir()):
                if bdir.is_dir():
                    pkg_manifest[bdir.name] = [
                        {"path": str(p.relative_to(bdir)).replace("\\", "/"), "size": p.stat().st_size}
                        for p in sorted(bdir.rglob("*")) if p.is_file()
                    ]
            self.evidence.extra["simulated_bundles"] = pkg_manifest
        payload = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "test_config": self.cfg,
            "passed": all(c.get("passed") for c in self.evidence.cases),
            "cases": self.evidence.cases,
            "extra": self.evidence.extra,
            "downloaded_attachments": self.downloaded,
            "ntfy_messages": self.messages_raw,
        }
        (EVIDENCE / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = ["E2E passed=%s" % payload["passed"]]
        for c in self.evidence.cases:
            lines.append("[%s] %s - %s" % ("PASS" if c["passed"] else "FAIL", c["name"], c["description"]))
            for chk in c["checks"]:
                lines.append("    %s %s" % ("OK" if chk["ok"] else "FAIL", chk["check"]))
        (EVIDENCE / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def cleanup(self) -> None:
        if self.work.exists():
            shutil.rmtree(self.work, ignore_errors=True)


def main() -> int:
    if not NTFY_EXE.is_file():
        print("missing ntfy.exe:", NTFY_EXE)
        return 2
    if not VENV_PYTHON.is_file():
        print("missing venv python:", VENV_PYTHON)
        return 2
    h = Harness()
    ok = False
    try:
        h.run()
        ok = True
    except Exception as exc:
        print("E2E FAILED: %s: %s" % (type(exc).__name__, exc))
        import traceback
        traceback.print_exc()
        h.evidence.extra["failure"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        if h.ntfy_proc is not None and h.ntfy_proc.poll() is None:
            try:
                h.messages_raw = h.get_messages()
            except Exception as exc:
                h.evidence.extra["messages_fetch_error"] = str(exc)
        h.stop_procs()
        time.sleep(0.4)
        try:
            h.collect_evidence()
        except Exception as exc:
            print("collect evidence failed:", exc)
        # 不删除临时目录前先把 watcher 尚未停干净的端口留给稍后检查
        port_still = port_is_open("127.0.0.1", h.ntfy_port)
        print("after cleanup: port %d still open=%s" % (h.ntfy_port, port_still))
        h.cleanup()
    summary = EVIDENCE / "summary.txt"
    if summary.is_file():
        print(summary.read_text(encoding="utf-8"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())