#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""热成像热源 -> 局域网 ntfy Android 通知桥接服务。

设计约束:
  * 完全独立: 不调用 /api/scan、不控制云台、不修改 rbd_c13 任何文件。
  * 只旁听热成像服务写入的 <scan_debug_dir>/<时间戳>_<mode>/scan.json。
  * 文件系统轮询发现新调试包 -> 判定 -> 冷却去重 -> 选图 -> 发 ntfy。
  * 纯 Python 标准库实现, 用本目录 .venv 的解释器运行。
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import math
import os
import re
import secrets
import signal
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger("thermal_notify")

POSITION_ORDER: Tuple[str, ...] = ("left", "center", "right")
POSITION_LABELS: Dict[str, str] = {
    "left": "左前方(left)",
    "center": "正前方(center)",
    "right": "右前方(right)",
}

# 热成像 src/common/preview.py::_dump_scan_debug 的目录命名:
#   <YYYYMMDD_HHMMSS>_<mode>[_<n>]
BUNDLE_DIR_RE = re.compile(
    r"^(?P<stamp>\d{8}_\d{6})_(?P<mode>panorama_failed|panorama|fallback)"
    r"(?:_(?P<n>\d+))?$"
)

# ntfy topic 只允许 URL 安全且不含层级/空白的字符，避免配置错误或注入。
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]+$")
ESCALATE_TITLE_MARKER = "未确认"

DEFAULT_CONFIG: Dict[str, Any] = {
    "scan_debug_dir": r"C:\path\to\thermal-service\records\scan_debug",
    "ntfy_url": "http://127.0.0.1:2586",
    # 默认按 USB/adb reverse 模式：手机访问 http://127.0.0.1:2586 / :2587。
    # 局域网部署请改为 http://192.168.1.100:2586 / http://192.168.1.100:2587。
    "public_base_url": "http://127.0.0.1:2586",
    "ack_port": 2587,
    "ack_public_base_url": "http://127.0.0.1:2587",
    "escalate_after_sec": 30.0,
    "escalate_priority": 5,
    "escalate_title": "【未确认】热源告警",
    "escalate_tags": ["rotating_light", "warning"],
    # 机器显示名（例如“1号机”/“东门”）；留空则保持原有标题格式。会追加到普通通知标题、
    # 升级通知标题与正文，方便手机区分多台热成像电脑。
    "source_name": "",
    "topic": "thermal-alert",
    "poll_interval": 0.4,
    "cooldown_sec": 30.0,
    "merge_deg": 10.0,
    "cluster_merge_deg": 12.0,
    "snapshot_url": "http://127.0.0.1:8089/snapshot.jpg",
    "snapshot_retries": 2,
    "snapshot_timeout_sec": 1.5,
    "image_settle_sec": 0.3,
    "ntfy_timeout_sec": 10.0,
    "priority": 4,
    "tags": ["warning", "fire"],
    "log_dir": "logs",
    "archive_dir": r"data\archive",
    "pid_file": r"data\watcher.pid",
    "retries": 3,
    "retry_interval_sec": 2.0,
    "parse_retries": 8,
    "max_scan_json_bytes": 4 * 1024 * 1024,
    "max_image_bytes": 20 * 1024 * 1024,
    # 以下三项供 service-ctl.ps1 启动 ntfy 服务端使用:
    "ntfy_cache_file": r"data\ntfy\cache.db",
    "ntfy_attachment_cache_dir": r"data\ntfy\attachments",
    "ntfy_cache_duration": "24h",
}


class BundleError(Exception):
    """scan.json 未就绪 / 非法 / 不完整。"""


@dataclass
class Observation:
    position: str
    az: Optional[float]
    pitch_aim: Optional[float]
    score: float
    track_id: Any = None
    edge_clipped: bool = False


@dataclass
class ScanBundle:
    name: str
    path: Path
    mode: str
    ts: Optional[float]
    observations: List[Observation]
    presence: Dict[str, bool]
    error: Any = None


@dataclass
class Alert:
    title: str
    message: str
    positions: Set[str]
    primary_position: str
    az: Optional[float]
    best_score: Optional[float]
    target_count: int
    clock: str
    scan_ts: Optional[float]
    observations: List[Observation] = field(default_factory=list)
    presence: Dict[str, bool] = field(default_factory=dict)
    # 8 位随机 hex；每条告警唯一，用于“收到”按钮与本机 ack 服务关联。
    alert_id: str = field(default_factory=lambda: secrets.token_hex(4))
    # 多台电脑时用于区分来源；留空表示单机/未命名。
    source_name: str = ""


@dataclass
class ImageData:
    data: bytes
    filename: str
    source: str


@dataclass
class PublishResult:
    ok: bool
    message_id: Optional[str]
    error: Optional[str]
    attempts: int


# ---------------------------------------------------------------------------
# 配置 / 路径 / 日志
# ---------------------------------------------------------------------------


def resolve_path(value: Any, base_dir: Path) -> Path:
    p = Path(str(value)).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p


def load_config(config_path: Path) -> Dict[str, Any]:
    if not config_path.is_file():
        raise ValueError("配置文件不存在: %s" % config_path)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("读取配置失败 %s: %s" % (config_path, exc)) from exc
    if not isinstance(raw, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象: %s" % config_path)

    cfg: Dict[str, Any] = dict(DEFAULT_CONFIG)
    cfg.update(raw)

    def _cfg_float(key: str, message: str) -> float:
        raw_val = cfg.get(key)
        if isinstance(raw_val, bool):
            raise ValueError(message)
        if isinstance(raw_val, float) and not math.isfinite(raw_val):
            raise ValueError(message)
        try:
            value = float(raw_val)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(message) from exc
        if not math.isfinite(value):
            raise ValueError(message)
        return value

    def _cfg_int(key: str, low: int, high: Optional[int], message: str) -> int:
        raw_val = cfg.get(key)
        if isinstance(raw_val, bool):
            raise ValueError(message)
        if isinstance(raw_val, float) and not math.isfinite(raw_val):
            raise ValueError(message)
        try:
            value = int(raw_val)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(message) from exc
        if value < low or (high is not None and value > high):
            raise ValueError(message)
        return value

    # 基础校验: 数值类型/范围不合法时给出明确错误, 不让服务带病启动。
    # 注意: JSON 数字里的 NaN/Infinity 与 bool 都不能绕过校验。
    for key in ("poll_interval", "snapshot_timeout_sec", "ntfy_timeout_sec",
                "retry_interval_sec", "max_scan_json_bytes", "max_image_bytes"):
        msg = "配置项 %s 必须是大于 0 的有限数字" % key
        value = _cfg_float(key, msg)
        if value <= 0:
            raise ValueError(msg)
        cfg[key] = value
    for key in ("cooldown_sec", "merge_deg", "cluster_merge_deg", "image_settle_sec"):
        msg = "配置项 %s 必须是不小于 0 的有限数字" % key
        value = _cfg_float(key, msg)
        if value < 0:
            raise ValueError(msg)
        cfg[key] = value
    for key in ("snapshot_retries", "retries", "parse_retries"):
        msg = "配置项 %s 必须是整数" % key
        value = _cfg_int(key, 0 if key == "snapshot_retries" else 1, None, msg)
        cfg[key] = value
    cfg["priority"] = _cfg_int("priority", 1, 5, "配置项 priority 必须是 1~5 的整数")

    def _parse_tags(value: Any, name: str) -> List[str]:
        if isinstance(value, str):
            value = [t.strip() for t in value.split(",") if t.strip()]
        if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
            raise ValueError("配置项 %s 必须是字符串数组或逗号分隔字符串" % name)
        return value

    cfg["tags"] = _parse_tags(cfg.get("tags", []), "tags")

    # ack 服务 / 未确认升级配置
    cfg["ack_port"] = _cfg_int(
        "ack_port", 1, 65535, "配置项 ack_port 必须是 1~65535 的整数")
    cfg["escalate_after_sec"] = _cfg_float(
        "escalate_after_sec", "配置项 escalate_after_sec 必须是大于 0 的有限数字")
    if cfg["escalate_after_sec"] <= 0:
        raise ValueError("配置项 escalate_after_sec 必须是大于 0 的有限数字")
    cfg["escalate_priority"] = _cfg_int(
        "escalate_priority", 1, 5, "配置项 escalate_priority 必须是 1~5 的整数")
    escalate_title = cfg.get("escalate_title")
    if not isinstance(escalate_title, str) or not escalate_title.strip():
        raise ValueError("配置项 escalate_title 必须是非空字符串")
    escalate_title = escalate_title.strip()
    if ESCALATE_TITLE_MARKER not in escalate_title:
        raise ValueError(
            "配置项 escalate_title 必须包含“%s”（Android App 只识别标题含该关键字的通知）"
            % ESCALATE_TITLE_MARKER)
    cfg["escalate_title"] = escalate_title
    cfg["escalate_tags"] = _parse_tags(cfg.get("escalate_tags", []), "escalate_tags")

    source_name = cfg.get("source_name", "")
    if not isinstance(source_name, str):
        raise ValueError("配置项 source_name 必须是字符串（可留空）")
    cfg["source_name"] = source_name.strip()

    for key in ("ntfy_url", "public_base_url", "ack_public_base_url"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise ValueError("配置项 %s 必须是非空字符串" % key)
        cfg[key] = cfg[key].strip().rstrip("/")
    topic = cfg.get("topic")
    if not isinstance(topic, str):
        raise ValueError("配置项 topic 必须是非空字符串")
    topic = topic.strip()
    if not topic or not TOPIC_RE.match(topic):
        raise ValueError("配置项 topic 只能包含字母、数字、'-'、'_'，且不能为空")
    cfg["topic"] = topic

    for key in ("scan_debug_dir", "log_dir", "archive_dir", "pid_file"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise ValueError("配置项 %s 必须是非空字符串" % key)

    if not isinstance(cfg.get("snapshot_url", ""), str):
        raise ValueError("配置项 snapshot_url 必须是字符串")
    return cfg


def setup_logging(cfg: Dict[str, Any], base_dir: Path, console: bool = True) -> Path:
    log_dir = resolve_path(cfg["log_dir"], base_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    for h in list(LOG.handlers):
        LOG.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    backup_days = int(cfg.get("log_backup_days", 14))
    fh = TimedRotatingFileHandler(
        str(log_dir / "watcher.log"),
        when="midnight",
        interval=1,
        backupCount=max(1, backup_days),
        encoding="utf-8",
        delay=False,
    )
    fh.setFormatter(formatter)
    LOG.addHandler(fh)
    if console:
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(formatter)
        LOG.addHandler(ch)
    return log_dir


# ---------------------------------------------------------------------------
# 调试包发现与解析
# ---------------------------------------------------------------------------


def bundle_sort_key(path: Path) -> Tuple[Any, ...]:
    m = BUNDLE_DIR_RE.match(path.name)
    if m:
        return (0, m.group("stamp"), m.group("mode"), int(m.group("n") or 0), path.name)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (1, "%.6f" % mtime, "", 0, path.name)


def list_bundle_dirs(scan_debug_dir: Path) -> List[Path]:
    try:
        entries = [p for p in scan_debug_dir.iterdir() if p.is_dir()]
    except FileNotFoundError:
        return []
    except OSError as exc:
        LOG.warning("列出 scan_debug_dir 失败 %s: %s", scan_debug_dir, exc)
        return []
    entries.sort(key=bundle_sort_key)
    return entries


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def read_scan_bundle(bundle_dir: Path, cfg: Dict[str, Any]) -> ScanBundle:
    scan_path = bundle_dir / "scan.json"
    max_bytes = int(cfg["max_scan_json_bytes"])
    try:
        st = scan_path.stat()
        if st.st_size > max_bytes:
            raise BundleError("scan.json 过大 (%d 字节)" % st.st_size)
        raw = scan_path.read_bytes()
    except FileNotFoundError as exc:
        raise BundleError("scan.json 尚未生成") from exc
    except OSError as exc:
        raise BundleError("无法读取 scan.json: %s" % exc) from exc

    if not raw.strip():
        raise BundleError("scan.json 为空")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError("scan.json 不是合法 UTF-8 JSON: %s" % exc) from exc
    if not isinstance(data, dict):
        raise BundleError("scan.json 顶层不是对象")
    if "observations" not in data and "presence" not in data:
        raise BundleError("scan.json 缺少 observations 与 presence")

    raw_obs = data.get("observations")
    if raw_obs is None:
        raw_obs = []
    if not isinstance(raw_obs, list):
        raise BundleError("observations 不是数组")

    raw_presence = data.get("presence")
    if raw_presence is None:
        raw_presence = {}
    if not isinstance(raw_presence, dict):
        raise BundleError("presence 不是对象")

    observations: List[Observation] = []
    skipped = 0
    for item in raw_obs:
        if not isinstance(item, dict):
            skipped += 1
            continue
        pos = str(item.get("position") or "").strip().lower()
        if pos not in POSITION_LABELS:
            skipped += 1
            continue
        score = _finite_float(item.get("score"))
        observations.append(Observation(
            position=pos,
            az=_finite_float(item.get("az")),
            pitch_aim=_finite_float(item.get("pitch_aim")),
            score=0.0 if score is None else score,
            track_id=item.get("track_id"),
            edge_clipped=bool(item.get("edge_clipped")),
        ))
    if skipped:
        LOG.warning("调试包 %s 有 %d 条无法识别的 observations 已忽略", bundle_dir.name, skipped)

    presence = {p: bool(raw_presence.get(p, False)) for p in POSITION_ORDER}
    mode = str(data.get("mode") or "")
    if not mode:
        m = BUNDLE_DIR_RE.match(bundle_dir.name)
        mode = m.group("mode") if m else "unknown"
    return ScanBundle(
        name=bundle_dir.name,
        path=bundle_dir,
        mode=mode,
        ts=_finite_float(data.get("ts")),
        observations=observations,
        presence=presence,
        error=data.get("error"),
    )


# ---------------------------------------------------------------------------
# 判定与文案
# ---------------------------------------------------------------------------


def _format_deg(value: Optional[float]) -> str:
    return "未知" if value is None else ("%.1f°" % value)


def _clock_from_ts(ts: Optional[float]) -> str:
    if ts is not None:
        try:
            return time.strftime("%H:%M:%S", time.localtime(ts))
        except (OverflowError, OSError, ValueError):
            pass
    return time.strftime("%H:%M:%S")


def cluster_observations(
    observations: Sequence[Observation], merge_deg: float
) -> List[List[Tuple[int, Observation]]]:
    """跨位置方位角聚类, 与热成像 preview.py::_merge_thermal_observations 等价。

    规则:
      * 有 az 的观测按 az 升序处理 (稳定排序);
      * 同一 position 的观测永不合并 (同帧/同视角能分辨开就是不同热源);
      * 不同 position 观测与簇内所有成员的最大方位差 < merge_deg (严格小于)
        才合并; 多个可合并簇时取 gap 最小者 — 与 thermal 实现逐条对齐。
      * 缺 az 的观测无法比较方位: 不参与方位聚类; 同 position + 同 track_id
        归为一簇 (仅同位置内按 track_id 去重), 其余各自成簇。
    返回 [(原始索引, Observation), ...] 的簇列表。
    """
    indexed = list(enumerate(observations))
    clusters: List[List[Tuple[int, Observation]]] = []
    with_az = [(i, o) for i, o in indexed if o.az is not None]
    without_az = [(i, o) for i, o in indexed if o.az is None]

    ordered = sorted(with_az, key=lambda pair: pair[1].az)
    for idx, obs in ordered:
        best_cluster: Optional[List[Tuple[int, Observation]]] = None
        best_gap: Optional[float] = None
        for cluster in clusters:
            if any(member.position == obs.position for _, member in cluster):
                continue
            gap = max(abs(obs.az - member.az) for _, member in cluster)
            if gap < merge_deg and (best_gap is None or gap < best_gap):
                best_cluster = cluster
                best_gap = gap
        if best_cluster is not None:
            best_cluster.append((idx, obs))
        else:
            clusters.append([(idx, obs)])

    no_az_groups: Dict[Tuple[str, str], List[Tuple[int, Observation]]] = {}
    for idx, obs in without_az:
        if obs.track_id is None:
            clusters.append([(idx, obs)])
            continue
        key = (obs.position, str(obs.track_id))
        no_az_groups.setdefault(key, []).append((idx, obs))
    clusters.extend(no_az_groups.values())
    return clusters


def build_alert(
    bundle: ScanBundle,
    cluster_merge_deg: float = DEFAULT_CONFIG["cluster_merge_deg"],
) -> Optional[Alert]:
    """按已敲定规则生成通知; 无热源返回 None。

    observations 先做跨位置聚类 (簇 = 物理热源), 最佳目标 = 最高 score 簇内
    最高 score 观测; 目标数 = 簇数; 其他热源 = 其他簇的最佳观测 (最多 2 条)。
    """
    clock = _clock_from_ts(bundle.ts)

    if bundle.observations:
        clusters = cluster_observations(bundle.observations, float(cluster_merge_deg))
        # 每簇的最佳观测: score 最高, 并列取原始索引最小。
        cluster_bests: List[Tuple[int, Observation]] = [
            max(cluster, key=lambda pair: (pair[1].score, -pair[0]))
            for cluster in clusters
        ]
        best_ci = max(
            range(len(cluster_bests)),
            key=lambda ci: (cluster_bests[ci][1].score, -cluster_bests[ci][0]),
        )
        _, best = cluster_bests[best_ci]
        direction = POSITION_LABELS[best.position]
        title = "发现热源 · %s" % direction
        lines = [
            "置信度：%.2f" % best.score,
            "云台：yaw %s / pitch %s" % (_format_deg(best.az), _format_deg(best.pitch_aim)),
            "目标数：%d" % len(clusters),
        ]
        # 其他簇各取最佳观测, 按分数降序最多列 2 条。
        other_pairs = sorted(
            (pair for ci, pair in enumerate(cluster_bests) if ci != best_ci),
            key=lambda pair: (-pair[1].score, pair[0]),
        )
        others = [obs for _, obs in other_pairs[:2]]
        for obs in others:
            lines.append("其他热源：%s %.2f" % (POSITION_LABELS[obs.position], obs.score))
        lines.append("时间：%s" % clock)
        return Alert(
            title=title,
            message="\n".join(lines),
            positions={best.position},
            primary_position=best.position,
            az=best.az,
            best_score=best.score,
            target_count=len(clusters),
            clock=clock,
            scan_ts=bundle.ts,
            observations=bundle.observations,
            presence=bundle.presence,
        )

    present = [p for p in POSITION_ORDER if bundle.presence.get(p)]
    if present:
        direction = "、".join(POSITION_LABELS[p] for p in present)
        title = "发现热源 · %s" % direction
        lines = [
            "全景判定发现热源（大面积/未锁定目标）",
            "方向：%s" % direction,
            "时间：%s" % clock,
        ]
        return Alert(
            title=title,
            message="\n".join(lines),
            positions=set(present),
            primary_position=present[0],
            az=None,
            best_score=None,
            target_count=len(present),
            clock=clock,
            scan_ts=bundle.ts,
            observations=[],
            presence=bundle.presence,
        )
    return None


# ---------------------------------------------------------------------------
# 冷却去重
# ---------------------------------------------------------------------------


class CooldownTracker:
    """默认 30s 内同方向不重复推送。

    同方向:
      * 当前与历史都带 az: |Δaz| <= merge_deg
      * 任一缺 az: positions 有交集 (无 az 时按 position 相同判断)
    """

    def __init__(self, cooldown_sec: float, merge_deg: float) -> None:
        self.cooldown_sec = float(cooldown_sec)
        self.merge_deg = float(merge_deg)
        self._history: List[Dict[str, Any]] = []

    def _prune(self, now: float) -> None:
        if self.cooldown_sec <= 0:
            self._history.clear()
            return
        self._history = [
            rec for rec in self._history
            if (now - rec["at"]) < self.cooldown_sec
        ]

    def match(self, alert: Alert, now: Optional[float] = None) -> Optional[Tuple[Dict[str, Any], float]]:
        now = time.monotonic() if now is None else now
        self._prune(now)
        for rec in reversed(self._history):
            if rec["az"] is not None and alert.az is not None:
                if abs(rec["az"] - alert.az) <= self.merge_deg:
                    return rec, now - rec["at"]
            elif set(rec["positions"]) & set(alert.positions):
                return rec, now - rec["at"]
        return None

    def add(self, alert: Alert, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        if self.cooldown_sec <= 0:
            return
        self._history.append({
            "at": now,
            "az": alert.az,
            "positions": set(alert.positions),
            "primary": alert.primary_position,
            "title": alert.title,
        })
        self._prune(now)


# ---------------------------------------------------------------------------
# 图片选择
# ---------------------------------------------------------------------------


def is_jpeg_bytes(data: bytes) -> bool:
    return (
        isinstance(data, (bytes, bytearray))
        and len(data) >= 32
        and data[:2] == b"\xff\xd8"
        and b"\xff\xd9" in data
    )


def _attachment_filename(alert: Alert) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    pos = alert.primary_position if alert.primary_position in POSITION_LABELS else "alert"
    return "thermal_%s_%s.jpg" % (stamp, pos)


def _read_bundle_image(path: Path, max_bytes: int) -> Optional[bytes]:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > max_bytes:
            LOG.warning("图片过大，忽略: %s", path)
            return None
        data = path.read_bytes()
    except OSError as exc:
        LOG.warning("读取图片失败 %s: %s", path, exc)
        return None
    if not is_jpeg_bytes(data):
        LOG.warning("文件不是合法 JPEG，忽略: %s", path)
        return None
    return data


def _fetch_snapshot(cfg: Dict[str, Any], alert: Alert) -> Optional[ImageData]:
    url = str(cfg.get("snapshot_url") or "").strip()
    attempts = int(cfg.get("snapshot_retries", 0))
    if not url or attempts <= 0:
        return None
    max_bytes = int(cfg["max_image_bytes"])
    timeout = float(cfg["snapshot_timeout_sec"])
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(
                url, method="GET",
                headers={"User-Agent": "thermal-notify-bridge/1.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise OSError("HTTP %s" % status)
                data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise OSError("snapshot 超过 %d 字节" % max_bytes)
            if not is_jpeg_bytes(data):
                raise OSError("snapshot 返回的不是合法 JPEG")
            LOG.info("图片附件: snapshot URL (%s)", url)
            return ImageData(data=data, filename=_attachment_filename(alert), source="snapshot:%s" % url)
        except Exception as exc:  # noqa: BLE001 - 故障时忽略, 纯文字兜底
            LOG.warning("snapshot 获取失败 (%d/%d): %s", attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(0.25)
    return None


def _find_bundle_image(bundle: ScanBundle, alert: Alert, cfg: Dict[str, Any]) -> Optional[ImageData]:
    """在调试包内按优先级找图；不访问网络。"""
    max_bytes = int(cfg["max_image_bytes"])
    candidates: List[Tuple[str, Path]] = [
        ("pano_annotated.jpg", bundle.path / "pano_annotated.jpg"),
        ("pano_raw.jpg", bundle.path / "pano_raw.jpg"),
    ]
    if alert.primary_position in POSITION_LABELS:
        candidates.append((
            "frames/%s.jpg" % alert.primary_position,
            bundle.path / "frames" / ("%s.jpg" % alert.primary_position),
        ))
    for label, path in candidates:
        data = _read_bundle_image(path, max_bytes)
        if data is not None:
            LOG.info("图片附件: 调试包 %s (%s)", label, path)
            return ImageData(data=data, filename=_attachment_filename(alert), source=label)
    return None


def select_image(bundle: ScanBundle, alert: Alert, cfg: Dict[str, Any]) -> Optional[ImageData]:
    """优先级: pano_annotated.jpg -> pano_raw.jpg -> frames/<最佳position>.jpg -> snapshot URL。

    热成像落盘顺序是先 scan.json 再写 JPEG。若轮询恰好落在中间，稍等
    image_settle_sec 再找一次包内图片，避免无谓退回 snapshot/纯文字。
    """
    image = _find_bundle_image(bundle, alert, cfg)
    if image is not None:
        return image
    settle = float(cfg.get("image_settle_sec", 0.0))
    if settle > 0:
        time.sleep(settle)
        image = _find_bundle_image(bundle, alert, cfg)
        if image is not None:
            return image
    image = _fetch_snapshot(cfg, alert)
    if image is not None:
        return image
    LOG.info("没有可用图片（调试包与 snapshot 均不可用），将发送纯文字通知")
    return None


# ---------------------------------------------------------------------------
# ntfy 推送 (RFC 2047 中文 header)
# ---------------------------------------------------------------------------


def encode_rfc2047(value: str) -> str:
    """HTTP header 非 ASCII 值编码为 RFC 2047 encoded-word。

    Go net/http 要求 header 为 ASCII; 中文直接放 header 会被拒绝或乱码。
    每个 encoded-word 控制在 75 字符内: 前缀 12 + base64(<=45 bytes -> 60) + 后缀 2 = 74。
    多词之间以单个空格分隔, mime.WordDecoder 会忽略 encoded-word 间空白。
    """
    if not value:
        return ""
    needs = any(ord(ch) > 127 or ord(ch) < 32 for ch in value)
    if not needs:
        return value
    words: List[str] = []
    buf = ""
    buf_bytes = 0
    for ch in value:
        b = ch.encode("utf-8")
        if buf and buf_bytes + len(b) > 45:
            enc = base64.b64encode(buf.encode("utf-8")).decode("ascii")
            words.append("=?UTF-8?B?%s?=" % enc)
            buf = ""
            buf_bytes = 0
        buf += ch
        buf_bytes += len(b)
    if buf or not words:
        enc = base64.b64encode(buf.encode("utf-8")).decode("ascii")
        words.append("=?UTF-8?B?%s?=" % enc)
    return " ".join(words)


ACK_BUTTON_LABEL = "收到"
ACK_ID_RE = re.compile(r"^[0-9a-f]{8}$")


def build_ack_action_header(alert: Alert, ack_public_base_url: str) -> Optional[str]:
    """构造 ntfy Actions header：一个 http POST 动作，清理通知（clear=true）。

    中文 label 用 RFC 2047 编码后放入 header（Go/ntfy 对 header 要求 ASCII）；
    ntfy 服务端解码后把 actions 数组下发给手机 App。
    """
    base = (ack_public_base_url or "").strip().rstrip("/")
    alert_id = getattr(alert, "alert_id", "") or ""
    if not base or not ACK_ID_RE.match(alert_id):
        return None
    url = "%s/ack/%s" % (base, alert_id)
    label = encode_rfc2047(ACK_BUTTON_LABEL)
    return "http, %s, %s, method=POST, clear=true" % (label, url)


def append_source_name(title: str, source_name: Optional[str]) -> str:
    """多台电脑时在标题末尾追加“ · 机器名”；source_name 为空则原样返回。"""
    base = (title or "").strip()
    src = (source_name or "").strip()
    if not src:
        return base
    return "%s · %s" % (base, src) if base else src


def apply_source_name(alert: Alert, source_name: str) -> Alert:
    """把机器名写入 Alert 标题/正文；空机器名不改变原通知文本。"""
    src = (source_name or "").strip()
    alert.source_name = src
    if src:
        alert.title = append_source_name(alert.title, src)
        extra = "设备：%s" % src
        alert.message = ("%s\n%s" % (alert.message, extra)) if alert.message else extra
    return alert


def build_escalation_title(alert: Alert, base_title: str) -> str:
    return append_source_name(base_title, getattr(alert, "source_name", ""))


def _format_escalate_seconds(value: Any) -> str:
    """把升级等待秒数格式化为不含多余小数点的文本；非法值回退到默认 30。"""
    try:
        sec = float(value)
    except (TypeError, ValueError):
        sec = 30.0
    if not math.isfinite(sec) or sec <= 0:
        sec = 30.0
    if float(sec).is_integer():
        return str(int(sec))
    return ("%.3f" % sec).rstrip("0").rstrip(".")


def build_escalation_message(
    alert: Alert, ack_public_base_url: str, escalate_after_sec: float = 30.0
) -> str:
    base = (ack_public_base_url or "").strip().rstrip("/")
    if len(alert.positions) > 1:
        ordered = sorted(
            alert.positions,
            key=lambda p: POSITION_ORDER.index(p) if p in POSITION_ORDER else len(POSITION_ORDER),
        )
        direction = "、".join(POSITION_LABELS.get(p, p) for p in ordered)
    else:
        direction = POSITION_LABELS.get(alert.primary_position, alert.primary_position or "未知")
    confidence = ("%.2f" % alert.best_score) if alert.best_score is not None else "无（全景判定）"
    lines = [
        "告警编号：%s" % alert.alert_id,
    ]
    source_name = (getattr(alert, "source_name", "") or "").strip()
    if source_name:
        lines.append("设备：%s" % source_name)
    lines.extend([
        "%s 秒内未点击收到，请立即查看" % _format_escalate_seconds(escalate_after_sec),
        "方向：%s" % direction,
        "置信度：%s" % confidence,
        "目标数：%d" % alert.target_count,
        "时间：%s" % alert.clock,
        "原始标题：%s" % alert.title,
    ])
    if base:
        lines.append("确认地址：%s/ack/%s" % (base, alert.alert_id))
    return "\n".join(lines)


class NtfyPublisher:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.base_url = str(cfg["ntfy_url"]).rstrip("/")
        self.topic = str(cfg["topic"])
        self.url = "%s/%s" % (self.base_url, urllib.parse.quote(self.topic, safe=""))

    def _send_once(self, alert: Alert, image: Optional[ImageData]) -> Optional[str]:
        headers: Dict[str, str] = {
            "Title": encode_rfc2047(alert.title),
            "Priority": str(self.cfg["priority"]),
        }
        tags = self.cfg.get("tags") or []
        if tags:
            headers["Tags"] = ",".join(str(t) for t in tags)
        ack_base = str(self.cfg.get("ack_public_base_url", DEFAULT_CONFIG["ack_public_base_url"]))
        actions = build_ack_action_header(alert, ack_base)
        if actions:
            headers["Actions"] = actions
        if image is not None:
            method = "PUT"
            body = image.data
            headers["Message"] = encode_rfc2047(alert.message)
            headers["Filename"] = image.filename
            headers["Content-Type"] = "image/jpeg"
        else:
            method = "POST"
            body = alert.message.encode("utf-8")
            headers["Content-Type"] = "text/plain; charset=utf-8"
        req = urllib.request.Request(self.url, data=body, headers=headers, method=method)
        timeout = float(self.cfg["ntfy_timeout_sec"])
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read()
            if not 200 <= status < 300:
                raise OSError("HTTP %s" % status)
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(500).decode("utf-8", "replace")
            except Exception:
                detail = ""
            raise OSError("HTTP %s %s" % (exc.code, detail.strip())) from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
            msg_id = payload.get("id") if isinstance(payload, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            msg_id = None
        return str(msg_id) if msg_id is not None else None

    def publish(self, alert: Alert, image: Optional[ImageData]) -> PublishResult:
        attempts = max(1, int(self.cfg["retries"]))
        interval = float(self.cfg["retry_interval_sec"])
        last_error: Optional[str] = None
        for attempt in range(1, attempts + 1):
            try:
                msg_id = self._send_once(alert, image)
                return PublishResult(ok=True, message_id=msg_id, error=None, attempts=attempt)
            except Exception as exc:  # noqa: BLE001 - 推送失败不能中断监听
                last_error = str(exc)
                LOG.warning("推送失败 (第 %d/%d 次): %s", attempt, attempts, last_error)
                if attempt < attempts:
                    time.sleep(interval)
        return PublishResult(ok=False, message_id=None, error=last_error, attempts=attempts)

    def _send_escalation_once(self, title: str, message: str, priority: int,
                              tags: Sequence[str]) -> Optional[str]:
        headers: Dict[str, str] = {
            "Title": encode_rfc2047(title),
            "Priority": str(priority),
        }
        if tags:
            headers["Tags"] = ",".join(str(t) for t in tags)
        headers["Content-Type"] = "text/plain; charset=utf-8"
        req = urllib.request.Request(
            self.url, data=message.encode("utf-8"), headers=headers, method="POST"
        )
        timeout = float(self.cfg["ntfy_timeout_sec"])
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read()
            if not 200 <= status < 300:
                raise OSError("HTTP %s" % status)
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(500).decode("utf-8", "replace")
            except Exception:
                detail = ""
            raise OSError("HTTP %s %s" % (exc.code, detail.strip())) from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
            msg_id = payload.get("id") if isinstance(payload, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            msg_id = None
        return str(msg_id) if msg_id is not None else None

    def publish_escalation(self, alert: Alert) -> PublishResult:
        """发送“未确认”紧急升级通知（纯文字，priority/tags 可配置）。"""
        title = build_escalation_title(
            alert, str(self.cfg.get("escalate_title", DEFAULT_CONFIG["escalate_title"])))
        priority = int(self.cfg.get("escalate_priority", DEFAULT_CONFIG["escalate_priority"]))
        tags = self.cfg.get("escalate_tags", DEFAULT_CONFIG["escalate_tags"]) or []
        ack_base = str(self.cfg.get("ack_public_base_url", DEFAULT_CONFIG["ack_public_base_url"]))
        escalate_after = float(self.cfg.get(
            "escalate_after_sec", DEFAULT_CONFIG["escalate_after_sec"]))
        message = build_escalation_message(alert, ack_base, escalate_after)
        attempts = max(1, int(self.cfg["retries"]))
        interval = float(self.cfg["retry_interval_sec"])
        last_error: Optional[str] = None
        for attempt in range(1, attempts + 1):
            try:
                msg_id = self._send_escalation_once(title, message, priority, tags)
                return PublishResult(ok=True, message_id=msg_id, error=None, attempts=attempt)
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                LOG.warning("升级通知推送失败 alert_id=%s (第 %d/%d 次): %s",
                            alert.alert_id, attempt, attempts, last_error)
                if attempt < attempts:
                    time.sleep(interval)
        return PublishResult(ok=False, message_id=None, error=last_error, attempts=attempts)


# ---------------------------------------------------------------------------
# 存档
# ---------------------------------------------------------------------------


ARCHIVE_LOCK = threading.Lock()


def _archive_dir(cfg: Dict[str, Any], base_dir: Path) -> Path:
    d = resolve_path(cfg["archive_dir"], base_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def append_archive_record(cfg: Dict[str, Any], base_dir: Path, record: Dict[str, Any]) -> None:
    """线程安全地向 pushes.jsonl 追加一条 JSON 记录；失败只记日志。"""
    try:
        adir = _archive_dir(cfg, base_dir)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with ARCHIVE_LOCK:
            with (adir / "pushes.jsonl").open("a", encoding="utf-8", newline="\n") as f:
                f.write(line)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("写存档失败（不影响推送/确认）: %s", exc)


def _alert_base_record(alert: Alert, status: str) -> Dict[str, Any]:
    return {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "alert_id": getattr(alert, "alert_id", None),
        "source_name": getattr(alert, "source_name", "") or "",
        "title": alert.title,
        "message": alert.message,
        "positions": sorted(alert.positions),
        "primary_position": alert.primary_position,
        "az": alert.az,
        "best_score": alert.best_score,
        "target_count": alert.target_count,
        "status": status,
        "ntfy_id": None,
        "error": None,
        "attempts": 0,
        "image_source": None,
        "image_file": None,
    }


def archive_decision(
    cfg: Dict[str, Any],
    base_dir: Path,
    bundle: ScanBundle,
    alert: Alert,
    status: str,
    image: Optional[ImageData] = None,
    ntfy_id: Optional[str] = None,
    error: Optional[str] = None,
    attempts: int = 0,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """写入推送记录 JSONL; 实际尝试推送时同时存档图片。失败只记日志。"""
    try:
        adir = _archive_dir(cfg, base_dir)
        record: Dict[str, Any] = _alert_base_record(alert, status)
        record.update({
            "bundle": bundle.name,
            "mode": bundle.mode,
            "clock": alert.clock,
            "ntfy_id": ntfy_id,
            "error": error,
            "attempts": attempts,
            "image_source": image.source if image else None,
        })
        if extra:
            record.update(extra)
        if image is not None and status in ("sent", "failed"):
            stamp = time.strftime("%Y%m%d_%H%M%S")
            safe_bundle = re.sub(r"[^A-Za-z0-9_.-]+", "_", bundle.name)
            target = adir / ("%s_%s_%s" % (stamp, safe_bundle, image.filename))
            n = 1
            while target.exists():
                target = adir / ("%s_%s_%d_%s" % (stamp, safe_bundle, n, image.filename))
                n += 1
            target.write_bytes(image.data)
            record["image_file"] = str(target)
        append_archive_record(cfg, base_dir, record)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("写存档失败（不影响推送）: %s", exc)


# ---------------------------------------------------------------------------
# “收到”确认服务 + 30 秒未确认升级
# ---------------------------------------------------------------------------


class AckServerError(Exception):
    """ack HTTP 服务启动/绑定失败。"""


class AckManager:
    """管理已成功推送告警的确认状态与未确认升级计时器（线程安全）。

    状态机:
      pending --ack--> acked（取消 Timer，不再升级）
      pending --timeout--> escalating --> escalated（同一告警只升级一次）
      escalated/escalating --ack--> late_ack（记录迟到确认，不再发通知）
      重复 ack 幂等返回，不重复记录。

    内存清理: 已终结记录（acked / cancelled / escalated）超过 TTL 或超过总条数
    上限时从内存移除；JSONL 存档不受影响，进行中的 pending/escalating 永不清理。
    """

    TERMINAL_TTL_SEC = 3600.0
    MAX_ALERTS = 500
    ESCALATE_WAIT_TIMEOUT_SEC = 60.0

    def __init__(self, cfg: Dict[str, Any], base_dir: Path, publisher: NtfyPublisher) -> None:
        self.cfg = cfg
        self.base_dir = base_dir
        self.publisher = publisher
        self.escalate_after_sec = float(cfg.get(
            "escalate_after_sec", DEFAULT_CONFIG["escalate_after_sec"]))
        self._lock = threading.RLock()
        self._alerts: Dict[str, Dict[str, Any]] = {}
        self._closed = False

    def _prune_locked(self, now: Optional[float] = None) -> None:
        """清理已终结的旧记录（仅在持有 self._lock 时调用）。"""
        now = time.monotonic() if now is None else now
        for alert_id in list(self._alerts):
            rec = self._alerts[alert_id]
            if rec["state"] in ("pending", "escalating"):
                continue
            terminal_at = rec.get("terminal_at")
            if terminal_at is None:
                terminal_at = rec.get("published_mono", now)
                rec["terminal_at"] = terminal_at
            if now - terminal_at >= self.TERMINAL_TTL_SEC:
                timer = rec.get("timer")
                if timer is not None:
                    timer.cancel()
                del self._alerts[alert_id]
        if len(self._alerts) > self.MAX_ALERTS:
            terminal = sorted(
                (
                    (
                        rec.get("terminal_at",
                                rec.get("published_mono", 0.0)),
                        alert_id,
                    )
                    for alert_id, rec in self._alerts.items()
                    if rec["state"] not in ("pending", "escalating")
                ),
                key=lambda item: item[0],
            )
            for _, alert_id in terminal:
                if len(self._alerts) <= self.MAX_ALERTS:
                    break
                rec = self._alerts.pop(alert_id, None)
                if rec is not None:
                    timer = rec.get("timer")
                    if timer is not None:
                        timer.cancel()

    # ---- 注册 ----
    def register(self, alert: Alert, bundle_name: str = "", bundle_mode: str = "") -> bool:
        alert_id = getattr(alert, "alert_id", "") or ""
        if not ACK_ID_RE.match(alert_id):
            LOG.error("告警 alert_id 非法，无法注册确认/升级: %r", alert_id)
            return False
        with self._lock:
            if self._closed:
                LOG.warning("AckManager 已关闭，忽略注册 alert_id=%s", alert_id)
                return False
            self._prune_locked()
            existing = self._alerts.get(alert_id)
            if existing is not None:
                LOG.warning("告警 alert_id=%s 重复注册，忽略", alert_id)
                return False
            now_wall = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            timer = threading.Timer(self.escalate_after_sec, self._on_timeout, args=(alert_id,))
            timer.daemon = True
            timer.name = "escalate-%s" % alert_id
            rec: Dict[str, Any] = {
                "alert_id": alert_id,
                "alert": alert,
                "bundle": bundle_name,
                "mode": bundle_mode,
                "published_at": now_wall,
                "published_mono": time.monotonic(),
                "state": "pending",
                "terminal_at": None,
                "acked_at": None,
                "late_acked": False,
                "escalated_at": None,
                "escalate_title": None,
                "escalate_ntfy_id": None,
                "escalate_error": None,
                "escalate_attempts": 0,
                "escalate_message": None,
                "escalate_done": threading.Event(),
                "timer": timer,
            }
            self._alerts[alert_id] = rec
            LOG.info("已注册未确认计时 alert_id=%s 超时=%.1fs 标题=%s",
                     alert_id, self.escalate_after_sec, alert.title)
            timer.start()
            return True

    # ---- 超时升级 ----
    def _on_timeout(self, alert_id: str) -> None:
        with self._lock:
            rec = self._alerts.get(alert_id)
            if rec is None or rec["state"] != "pending" or self._closed:
                return
            rec["state"] = "escalating"
            alert: Alert = rec["alert"]
            done_event = rec.get("escalate_done")
        if done_event is None:
            done_event = threading.Event()
        try:
            escalate_title = build_escalation_title(
                alert, str(self.cfg.get("escalate_title", DEFAULT_CONFIG["escalate_title"])))
            ack_base = str(self.cfg.get("ack_public_base_url", DEFAULT_CONFIG["ack_public_base_url"]))
            escalate_after = float(self.cfg.get(
                "escalate_after_sec", DEFAULT_CONFIG["escalate_after_sec"]))
            escalate_message = build_escalation_message(alert, ack_base, escalate_after)
            LOG.warning("告警超时未确认，发送升级通知 alert_id=%s 标题=%s",
                        alert_id, alert.title)
            try:
                result = self.publisher.publish_escalation(alert)
            except Exception as exc:  # noqa: BLE001 - 升级失败不能崩溃
                result = PublishResult(ok=False, message_id=None, error=str(exc), attempts=1)
            # 先落盘 escalated 记录并更新状态，再唤醒等待中的迟到确认，
            # 保证 JSONL 中 escalated 永远排在 late_ack 之前且字段完整。
            with self._lock:
                rec = self._alerts.get(alert_id)
                if rec is None:
                    return
                rec["state"] = "escalated"
                rec["terminal_at"] = time.monotonic()
                rec["escalated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                rec["escalate_title"] = escalate_title
                rec["escalate_ntfy_id"] = result.message_id
                rec["escalate_error"] = result.error
                rec["escalate_attempts"] = result.attempts
                rec["escalate_message"] = escalate_message
                record = _alert_base_record(alert, "escalated")
                record.update({
                    "event": "escalated",
                    "bundle": rec.get("bundle", ""),
                    "mode": rec.get("mode", ""),
                    "clock": alert.clock,
                    "published_at": rec.get("published_at"),
                    "escalated_at": rec.get("escalated_at"),
                    "escalate_title": escalate_title,
                    "escalate_message": escalate_message,
                    "escalate_ntfy_id": result.message_id,
                    "escalate_error": result.error,
                    "ntfy_id": result.message_id,
                    "error": result.error,
                    "attempts": result.attempts,
                })
                append_archive_record(self.cfg, self.base_dir, record)
            if result.ok:
                LOG.warning("升级通知已发送 alert_id=%s ntfy_id=%s attempts=%d 标题=%s",
                            alert_id, result.message_id, result.attempts, escalate_title)
            else:
                LOG.error("升级通知最终失败 alert_id=%s attempts=%d error=%s",
                          alert_id, result.attempts, result.error)
        finally:
            done_event.set()

    def _write_late_ack_locked(self, rec: Dict[str, Any], alert_id: str) -> Tuple[str, Dict[str, Any]]:
        """写入迟到确认记录（仅在持有 self._lock 时调用）。"""
        if rec.get("late_acked"):
            return "duplicate_late", rec
        rec["late_acked"] = True
        rec["acked_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        alert: Alert = rec["alert"]
        LOG.info("收到迟到确认 late_ack alert_id=%s 标题=%s（已升级过，不再发通知）",
                 alert_id, alert.title)
        record = _alert_base_record(alert, "late_ack")
        record.update({
            "event": "late_ack",
            "bundle": rec.get("bundle", ""),
            "mode": rec.get("mode", ""),
            "clock": alert.clock,
            "published_at": rec.get("published_at"),
            "acked_at": rec.get("acked_at"),
            "escalated_at": rec.get("escalated_at"),
            "escalate_title": rec.get("escalate_title"),
            "escalate_message": rec.get("escalate_message"),
            "escalate_ntfy_id": rec.get("escalate_ntfy_id"),
            "escalate_error": rec.get("escalate_error"),
            "escalate_attempts": rec.get("escalate_attempts", 0),
            "late": True,
        })
        append_archive_record(self.cfg, self.base_dir, record)
        return "late_ack", rec

    # ---- 确认 ----
    def acknowledge(self, alert_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """返回 (result, record)；result ∈ acked / duplicate / late_ack / duplicate_late / unknown。"""
        waited_for_escalation = False
        while True:
            wait_event: Optional[threading.Event] = None
            with self._lock:
                self._prune_locked()
                rec = self._alerts.get(alert_id)
                if rec is None:
                    return "unknown", None
                state = rec["state"]
                if state == "acked":
                    return "duplicate", rec
                if state == "pending":
                    rec["state"] = "acked"
                    rec["terminal_at"] = time.monotonic()
                    rec["acked_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                    timer = rec.get("timer")
                    if timer is not None:
                        timer.cancel()
                    alert: Alert = rec["alert"]
                    LOG.info("收到确认 ack alert_id=%s 标题=%s（已取消升级计时）",
                             alert_id, alert.title)
                    record = _alert_base_record(alert, "ack")
                    record.update({
                        "event": "ack",
                        "bundle": rec.get("bundle", ""),
                        "mode": rec.get("mode", ""),
                        "clock": alert.clock,
                        "published_at": rec.get("published_at"),
                        "acked_at": rec.get("acked_at"),
                        "late": False,
                    })
                    append_archive_record(self.cfg, self.base_dir, record)
                    return "acked", rec
                if state == "escalating" and not waited_for_escalation:
                    wait_event = rec.get("escalate_done")
                    if wait_event is None:
                        # 没有事件对象时不要空转，直接按当前状态写迟到确认。
                        waited_for_escalation = True
                if state != "escalating" or waited_for_escalation:
                    # escalating / escalated -> 迟到确认
                    return self._write_late_ack_locked(rec, alert_id)
            if wait_event is not None:
                LOG.info("收到迟到确认，等待升级结果落盘后记录 alert_id=%s", alert_id)
                if not wait_event.wait(timeout=self.ESCALATE_WAIT_TIMEOUT_SEC):
                    LOG.warning("等待升级结果落盘超时（%.0fs）alert_id=%s，按当前状态记录迟到确认",
                                self.ESCALATE_WAIT_TIMEOUT_SEC, alert_id)
                waited_for_escalation = True

    # ---- 查询/测试辅助 ----
    def get(self, alert_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._prune_locked()
            return self._alerts.get(alert_id)

    def pending_count(self) -> int:
        with self._lock:
            self._prune_locked()
            return sum(
                1 for rec in self._alerts.values()
                if rec["state"] in ("pending", "escalating", "escalated")
            )

    def timer_count(self) -> int:
        with self._lock:
            self._prune_locked()
            return sum(
                1 for rec in self._alerts.values()
                if rec["state"] == "pending" and rec.get("timer") is not None
            )

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            cancelled = 0
            for rec in self._alerts.values():
                timer = rec.get("timer")
                if timer is not None:
                    timer.cancel()
                    cancelled += 1
                done_event = rec.get("escalate_done")
                if done_event is not None and rec["state"] != "escalating":
                    done_event.set()
                if rec["state"] == "pending":
                    rec["state"] = "cancelled"
                    rec["terminal_at"] = time.monotonic()
            n_pending = len(self._alerts)
        if n_pending:
            LOG.info("AckManager 关闭：已取消未到期计时（告警记录 %d 条，timer cancel %d）",
                     n_pending, cancelled)


class AckHTTPServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 会允许重复绑定，反而掩盖端口占用；这里禁用。
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], manager: AckManager) -> None:
        self.ack_manager = manager
        super().__init__(server_address, AckRequestHandler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind() 默认调用 socket.getfqdn() 做反向 DNS 查询；
        # Windows 上可能阻塞十余秒，导致 ack 端口迟迟未监听。这里只做 socket 绑定。
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class AckRequestHandler(BaseHTTPRequestHandler):
    server_version = "thermal-notify-ack/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("ack http: %s - %s", self.address_string(), fmt % args)

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _drain_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if 0 < length <= 65536:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        self._drain_body()
        path = urllib.parse.urlsplit(self.path).path
        if not path.startswith("/ack/"):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        alert_id = path[len("/ack/"):]
        if not alert_id:
            self._send_json(400, {"ok": False, "error": "missing alert id"})
            return
        if not ACK_ID_RE.match(alert_id):
            self._send_json(400, {"ok": False, "error": "invalid alert id"})
            return
        manager: AckManager = self.server.ack_manager  # type: ignore[attr-defined]
        result, _rec = manager.acknowledge(alert_id)
        if result == "unknown":
            self._send_json(404, {"ok": False, "error": "unknown alert id", "alert_id": alert_id})
            return
        payload = {
            "ok": True,
            "alert_id": alert_id,
            "result": result,
            "late": result in ("late_ack", "duplicate_late"),
            "duplicate": result in ("duplicate", "duplicate_late"),
        }
        self._send_json(200, payload)


class AckServer:
    def __init__(self, manager: AckManager, host: str, port: int) -> None:
        self.manager = manager
        self.host = host
        self.port = int(port)
        self.httpd: Optional[AckHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        try:
            self.httpd = AckHTTPServer((self.host, self.port), self.manager)
        except OSError as exc:
            raise AckServerError(
                "无法监听 ack 端口 %s:%d：%s（端口可能被其它进程占用；本服务不会结束其它进程，"
                "请排查或修改 config.json 的 ack_port）" % (self.host, self.port, exc)
            ) from exc
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="ack-http",
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        httpd = self.httpd
        if httpd is None:
            return
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        if self.thread is not None:
            self.thread.join(timeout=3.0)
        self.httpd = None
        self.thread = None


# ---------------------------------------------------------------------------
# 监听主逻辑
# ---------------------------------------------------------------------------


class Watcher:
    def __init__(self, cfg: Dict[str, Any], base_dir: Path,
                 ack_manager: Optional[AckManager] = None) -> None:
        self.cfg = cfg
        self.base_dir = base_dir
        self.scan_debug_dir = resolve_path(cfg["scan_debug_dir"], base_dir)
        self.poll_interval = float(cfg["poll_interval"])
        self.cooldown = CooldownTracker(cfg["cooldown_sec"], cfg["merge_deg"])
        self.publisher = NtfyPublisher(cfg)
        self.ack_manager = ack_manager or AckManager(cfg, base_dir, self.publisher)
        self.processed: Set[str] = set()
        self.pending: Dict[str, Dict[str, Any]] = {}
        self._missing_dir_logged = False
        self._baseline_done = False
        _archive_dir(cfg, base_dir)  # 启动即确保存档目录存在

    def shutdown(self) -> None:
        self.ack_manager.shutdown()

    def take_baseline(self) -> bool:
        """对当前已存在的调试包做基线快照。

        目录不存在时返回 False 且不标记基线完成；等目录首次出现后再快照，
        避免把目录出现前就存在（或出现瞬间已有）的历史包当成新包重推。
        """
        if not self.scan_debug_dir.exists():
            if not self._missing_dir_logged:
                self._missing_dir_logged = True
                LOG.warning(
                    "scan_debug_dir 当前不存在：%s（暂不建立基线，目录出现后先快照已有包）",
                    self.scan_debug_dir,
                )
            return False
        bundles = list_bundle_dirs(self.scan_debug_dir)
        self.processed = {p.name for p in bundles}
        self._baseline_done = True
        LOG.info("启动基线：%s 已有 %d 个调试包，全部记为已处理（不重推）",
                 self.scan_debug_dir, len(bundles))
        if bundles:
            LOG.info("基线最新包：%s", bundles[-1].name)
        return True

    def scan_once(self) -> None:
        if not self.scan_debug_dir.exists():
            if not self._missing_dir_logged:
                self._missing_dir_logged = True
                LOG.warning("scan_debug_dir 不存在：%s（仅监听，不会创建该目录）", self.scan_debug_dir)
            return
        if self._missing_dir_logged:
            self._missing_dir_logged = False
            LOG.info("scan_debug_dir 已出现：%s", self.scan_debug_dir)
        if not self._baseline_done:
            # 启动时目录不存在：首次出现时先做基线快照，再开始监听之后的新包。
            if not self.take_baseline():
                return

        bundles = list_bundle_dirs(self.scan_debug_dir)
        current = {p.name for p in bundles}
        for name in list(self.pending):
            if name not in current:
                self.pending.pop(name, None)
                LOG.info("尚未解析完的调试包 %s 已消失，放弃重试", name)

        for bdir in bundles:
            if bdir.name in self.processed:
                continue
            try:
                bundle = read_scan_bundle(bdir, self.cfg)
            except BundleError as exc:
                st = self.pending.setdefault(bdir.name, {"attempts": 0, "last": ""})
                st["attempts"] += 1
                st["last"] = str(exc)
                max_try = int(self.cfg["parse_retries"])
                if st["attempts"] >= max_try:
                    LOG.error("调试包 %s 的 scan.json 重试 %d 次仍不可用，跳过：%s",
                              bdir.name, st["attempts"], exc)
                    self.processed.add(bdir.name)
                    self.pending.pop(bdir.name, None)
                else:
                    LOG.warning("调试包 %s 的 scan.json 暂不可用（第 %d/%d 次，下次轮询重试）：%s",
                                bdir.name, st["attempts"], max_try, exc)
                continue

            self.pending.pop(bdir.name, None)
            # 先标记已处理，保证异常/失败时不会无限重复消费同一个包。
            self.processed.add(bdir.name)
            try:
                self.handle_bundle(bundle)
            except Exception:  # noqa: BLE001
                LOG.exception("处理调试包 %s 时出现未预期异常，已跳过", bundle.name)

    def handle_bundle(self, bundle: ScanBundle) -> None:
        presence_text = ",".join("%s=%s" % (p, bundle.presence.get(p, False)) for p in POSITION_ORDER)
        LOG.info("收到调试包 %s mode=%s obs=%d presence=[%s]",
                 bundle.name, bundle.mode, len(bundle.observations), presence_text)
        if bundle.mode != "panorama" and bundle.error:
            LOG.warning("调试包 %s mode=%s error=%s", bundle.name, bundle.mode, bundle.error)

        alert = build_alert(bundle, self.cfg["cluster_merge_deg"])
        if alert is None:
            LOG.info("无热源：包=%s observations=0 presence全false，不推送", bundle.name)
            return
        apply_source_name(alert, str(self.cfg.get("source_name", "") or ""))

        LOG.info("判定：有热源 标题=%s 方向=%s 置信度=%s 目标数=%d 时间=%s",
                 alert.title,
                 ",".join(sorted(alert.positions)),
                 ("%.2f" % alert.best_score) if alert.best_score is not None else "无",
                 alert.target_count, alert.clock)

        hit = self.cooldown.match(alert)
        if hit is not None:
            rec, age = hit
            LOG.info("冷却抑制 suppressed：包=%s 标题=%s 与上次推送「%s」相距 %.1fs（窗口 %.1fs，Δaz阈值 %.1f°）",
                     bundle.name, alert.title, rec["title"], age,
                     self.cooldown.cooldown_sec, self.cooldown.merge_deg)
            archive_decision(
                self.cfg, self.base_dir, bundle, alert, "suppressed",
                extra={"suppressed_by": rec["title"], "suppressed_age_sec": round(age, 2)},
            )
            return

        image = select_image(bundle, alert, self.cfg)
        result = self.publisher.publish(alert, image)
        if result.ok:
            self.cooldown.add(alert)
            LOG.info("推送成功 ntfy_id=%s alert_id=%s attempts=%d attachment=%s 标题=%s",
                     result.message_id, alert.alert_id, result.attempts,
                     image.source if image else "无(纯文字)", alert.title)
            archive_decision(
                self.cfg, self.base_dir, bundle, alert, "sent",
                image=image, ntfy_id=result.message_id, attempts=result.attempts,
            )
            # 仅在 ntfy 推送成功后注册未确认升级计时（时长由 escalate_after_sec 配置）。
            self.ack_manager.register(alert, bundle_name=bundle.name, bundle_mode=bundle.mode)
        else:
            LOG.error("推送最终失败（已尝试 %d 次）：%s；包=%s 标题=%s alert_id=%s",
                      result.attempts, result.error, bundle.name, alert.title, alert.alert_id)
            archive_decision(
                self.cfg, self.base_dir, bundle, alert, "failed",
                image=image, error=result.error, attempts=result.attempts,
            )

    def poll_forever(self, stop_event: threading.Event) -> None:
        if not self._baseline_done:
            self.take_baseline()
        while not stop_event.is_set():
            try:
                self.scan_once()
            except Exception:  # noqa: BLE001
                LOG.exception("轮询出现未预期异常，继续运行")
            stop_event.wait(self.poll_interval)


# ---------------------------------------------------------------------------
# PID / 入口
# ---------------------------------------------------------------------------


def write_pid_file(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(os.getpid()), encoding="ascii")
    except OSError as exc:
        LOG.warning("写 PID 文件失败 %s: %s", path, exc)


def remove_pid_file(path: Path) -> None:
    try:
        if path.is_file() and path.read_text(encoding="ascii").strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


def install_signal_handlers(stop_event: threading.Event) -> None:
    def _handler(signum: int, _frame: Any) -> None:
        LOG.info("收到信号 %s，准备停止 watcher", signum)
        stop_event.set()
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handler)
            except (OSError, ValueError):
                pass


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="热成像热源 -> ntfy 局域网通知监听服务")
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent / "config.json"),
        help="配置文件路径（默认：bridge.py 同目录 config.json）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    config_path = Path(args.config).expanduser().resolve()
    base_dir = config_path.parent
    try:
        cfg = load_config(config_path)
    except ValueError as exc:
        sys.stderr.write("配置错误: %s\n" % exc)
        return 2

    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    try:
        setup_logging(cfg, base_dir)
    except OSError as exc:
        sys.stderr.write("无法初始化日志目录: %s\n" % exc)
        return 2

    pid_path = resolve_path(cfg["pid_file"], base_dir)
    write_pid_file(pid_path)
    stop_event = threading.Event()
    install_signal_handlers(stop_event)

    public = str(cfg["public_base_url"])
    ack_public = str(cfg["ack_public_base_url"])
    LOG.info("thermal-notify watcher 启动 pid=%d config=%s", os.getpid(), config_path)
    LOG.info("配置: scan_debug_dir=%s ntfy_url=%s public_base_url=%s topic=%s",
             resolve_path(cfg["scan_debug_dir"], base_dir), cfg["ntfy_url"], public, cfg["topic"])
    LOG.info("参数: poll=%.2fs cooldown=%.1fs merge_deg=%.1f° cluster_merge=%.1f° retries=%d interval=%.1fs parse_retries=%d snapshot=%s",
             cfg["poll_interval"], cfg["cooldown_sec"], cfg["merge_deg"], cfg["cluster_merge_deg"],
             cfg["retries"], cfg["retry_interval_sec"], cfg["parse_retries"],
             cfg["snapshot_url"] or "(disabled)")
    if cfg.get("image_settle_sec", 0):
        LOG.info("图片落盘等待: %.2fs", cfg["image_settle_sec"])
    LOG.info("确认/升级: ack_port=%d ack_public_base_url=%s escalate_after=%.1fs escalate_priority=%d escalate_title=%s source_name=%s",
             cfg["ack_port"], ack_public, cfg["escalate_after_sec"],
             cfg["escalate_priority"], cfg["escalate_title"], cfg.get("source_name") or "(未设置)")
    if any(h in public.lower() for h in ("127.0.0.1", "localhost", "[::1]")):
        LOG.info("public_base_url=%s 为本机回环地址：按 USB/adb reverse 模式运行"
                 "（手机侧需 adb reverse tcp:2586 tcp:2586）；回实验室局域网请改为 http://192.168.1.100:2586",
                 public)
    if any(h in ack_public.lower() for h in ("127.0.0.1", "localhost", "[::1]")):
        LOG.info("ack_public_base_url=%s 为本机回环地址：按 USB/adb reverse 模式运行"
                 "（手机侧需 adb reverse tcp:%d tcp:%d）；回实验室局域网请改为 http://192.168.1.100:2587",
                 ack_public, cfg["ack_port"], cfg["ack_port"])

    watcher = Watcher(cfg, base_dir)
    ack_server = AckServer(watcher.ack_manager, "0.0.0.0", int(cfg["ack_port"]))
    try:
        ack_server.start()
    except AckServerError as exc:
        LOG.error("%s", exc)
        sys.stderr.write("ack 服务启动失败: %s\n" % exc)
        remove_pid_file(pid_path)
        logging.shutdown()
        return 2
    LOG.info("ack 服务已监听 0.0.0.0:%d（GET /health, POST /ack/<alert_id>）", cfg["ack_port"])
    try:
        watcher.poll_forever(stop_event)
    except KeyboardInterrupt:
        LOG.info("收到 KeyboardInterrupt，停止 watcher")
    finally:
        ack_server.stop()
        watcher.shutdown()
        LOG.info("watcher 退出 pid=%d", os.getpid())
        remove_pid_file(pid_path)
        logging.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())