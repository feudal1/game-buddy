"""转头摄像头（ts-assistant 简易机器人板，ESP32-S3 + 舵机，WiFi HTTP 8080）。

闲时巡视用：游戏离线时拍一张看看用户在干嘛。板端接口清单看 http://<ip>:8080/info：
/snap 拍 JPEG（preview=1 为 QVGA）、/move 转头（angle 0~180, speed）、/status 状态。
板子是单任务固件：工作助手页面在推流（/stream）时 /snap 回 503 camera busy，本轮跳过即可。
"""
from __future__ import annotations

import base64
import http.client
import json
import time
import urllib.error
import urllib.request


class CameraError(RuntimeError):
    """板子不通 / 没拍到图。"""


def _board_message(data: bytes, fallback: str) -> str:
    try:
        return str(json.loads(data.decode("utf-8", "replace")).get("message") or fallback)
    except (ValueError, AttributeError):
        return fallback


def move(base: str, angle: int, speed: int = 5, timeout: float = 15.0) -> int:
    """转头到 angle（0~180），板子匀速走完才返回；返回实际停下的角度。

    speed 单位 °/s（固件 duration = span/speed，最小 1）。默认 5°/s 慢转不吓人；
    超时按最坏行程 180° 算，别在半路掐断连接。
    """
    angle = max(0, min(180, int(angle)))
    speed = max(1, int(speed))
    timeout = max(timeout, 180 / speed + 10)
    body = json.dumps({"angle": angle, "speed": speed}).encode()
    req = urllib.request.Request(
        f"{base.rstrip('/')}/move", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise CameraError(f"转头 HTTP {e.code}: {_board_message(e.read(), e.reason)}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CameraError(f"转头失败: {e}") from e
    if not data.get("ok"):
        raise CameraError(f"转头失败: {data.get('message') or data}")
    return int(data.get("angle", angle))


def snap_b64(base: str, angle: int | None = None, preview: bool = False,
             timeout: float = 20.0, attempts: int = 2, speed: int = 5) -> str:
    """拍一张 JPEG 返回 base64。angle 给了就先以 speed °/s 转到该角度再拍（None=镜头停哪拍哪）。

    板子偶发半路断连（Content-Length 没发完就 close，客户端见 IncompleteRead），
    实测连拍几乎都成，所以默认重试一次。
    """
    base = base.rstrip("/")
    if not base:
        raise CameraError("没配摄像头地址（idle_cam.url）")
    if angle is not None:
        move(base, angle, speed=speed, timeout=timeout)
    url = f"{base}/snap" + ("?preview=1" if preview else "")
    last_err: Exception | None = None
    for i in range(max(1, attempts)):
        if i:
            time.sleep(1.5)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                ctype = r.headers.get("Content-Type", "")
                data = r.read()
        except urllib.error.HTTPError as e:
            # 503 camera busy（页面正在推流）/ 500 capture failed：重试也没用，直接报
            raise CameraError(f"拍照 HTTP {e.code}: {_board_message(e.read(), e.reason)}") from e
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            last_err = e
            continue
        if "image" not in ctype or len(data) < 100:
            raise CameraError(f"板子没给图: {_board_message(data, ctype or '空响应')}")
        return base64.b64encode(data).decode()
    raise CameraError(f"摄像头不通（{base}）: {last_err}") from last_err
