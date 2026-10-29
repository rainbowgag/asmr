#!/usr/bin/env python3
"""外部解析脚本示例（协议说明）。

调用方式：
    example_resolver.py status  <room_id>     -> 输出一行 JSON
    example_resolver.py resolve <url_or_id>   -> 输出一行 JSON
环境变量 DOUYIN_COOKIE 中是该直播源保存的 Cookie。

status 输出：
    {"is_live": true, "live_key": "本场直播的唯一ID", "title": "...", "anchor": "主播名",
     "stream_url": "https://....flv", "headers": {"Referer": "https://live.douyin.com/"}}
resolve 输出：
    {"room_id": "稳定房间号", "display_name": "主播名", "url": "https://live.douyin.com/房间号",
     "candidates": []}      # 名称搜索有多个结果时列出候选，网页会让用户选择
退出码：0 成功；2 = Cookie/鉴权问题；3 = 找不到；其他 = 网络或未知错误（stderr 会显示在网页上，已脱敏）。

把你已经跑通的解析逻辑接到下面两个函数即可。
"""
import json
import os
import sys


def status(room_id: str, cookie: str | None) -> dict:
    raise NotImplementedError("在这里调用你的解析逻辑")


def resolve(url_or_id: str, cookie: str | None) -> dict:
    if url_or_id.isdigit():
        return {"room_id": url_or_id, "display_name": "", "url": f"https://live.douyin.com/{url_or_id}", "candidates": []}
    raise NotImplementedError


if __name__ == "__main__":
    cmd, arg = sys.argv[1], sys.argv[2]
    cookie = os.environ.get("DOUYIN_COOKIE")
    try:
        out = status(arg, cookie) if cmd == "status" else resolve(arg, cookie)
    except NotImplementedError as e:
        print(str(e), file=sys.stderr)
        sys.exit(4)
    print(json.dumps(out, ensure_ascii=False))
