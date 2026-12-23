#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手动发一条中文测试通知（用于手机订阅/锁屏测试），不读写 scan_debug。"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import bridge  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="向 ntfy topic 发送一条测试通知（中文标题/正文）")
    parser.add_argument("--config", default=str(ROOT / "config.json"))
    parser.add_argument("--text-only", action="store_true", help="只发纯文字，不带测试图片")
    args = parser.parse_args()

    config_path = Path(args.config).expanduser().resolve()
    try:
        cfg = bridge.load_config(config_path)
    except ValueError as exc:
        sys.stderr.write("配置错误: %s\n" % exc)
        return 2

    clock = time.strftime("%H:%M:%S")
    alert = bridge.Alert(
        title="测试通知 · 热成像热源告警",
        message=(
            "这是一条来自 thermal-notify 的测试消息。\n"
            "置信度：0.99\n"
            "云台：yaw 0.0° / pitch 0.0°\n"
            "目标数：1\n"
            "时间：%s" % clock
        ),
        positions={"center"},
        primary_position="center",
        az=0.0,
        best_score=0.99,
        target_count=1,
        clock=clock,
        scan_ts=None,
    )
    image = None
    if not args.text_only:
        fixture = ROOT / "tests" / "fixtures" / "annotated.jpg"
        if not fixture.is_file():
            sys.stderr.write("缺少测试图片: %s\n" % fixture)
            return 2
        image = bridge.ImageData(
            data=fixture.read_bytes(), filename="thermal_test.jpg", source="test-fixture"
        )
    res = bridge.NtfyPublisher(cfg).publish(alert, image)
    if res.ok:
        print("测试通知已发送: ntfy=%s/%s id=%s attempts=%d image=%s" % (
            cfg["ntfy_url"], cfg["topic"], res.message_id, res.attempts, "yes" if image else "no"))
        print("手机订阅地址: %s/%s" % (cfg["public_base_url"], cfg["topic"]))
        return 0
    print("发送失败: attempts=%d error=%s" % (res.attempts, res.error), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())