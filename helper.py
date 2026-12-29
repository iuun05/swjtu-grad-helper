import json
import math
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

from gmssl import sm2

from lesson_data import lesson_info

# 去掉前端硬编码公钥开头的 "04"（gmssl 要求 128 位 hex）
SM2_PUB_KEY = (
    "9121366953ab694e775b71062461b91b1648316ae32d89ad1b59bc6a4b0a5c61"
    "84c9851df7e97b6a4948618c1e7a30d740dca436f0556cadce9bc4d67a179eab"
)

# 对应 fa20 中 y(A(u, m, l)) 的 C1C3C2 顺序
sm2_crypt = sm2.CryptSM2(public_key=SM2_PUB_KEY, private_key="", mode=1)


def encrypt_j(payload: dict) -> str:
    # 严格对应 T(e): JSON.stringify({ _t: Date.now(), _d: e })
    wrapped = {"_t": int(time.time() * 1000), "_d": payload}
    raw = json.dumps(wrapped, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    # gmssl 输出不带 04 前缀，补齐以匹配前端 encode("hex", false) 的未压缩点格式
    return "04" + sm2_crypt.encrypt(raw).hex()


def read_lessons() -> list[dict]:
    return lesson_info["data"]


def validate_local_url(url: str) -> str:
    """校验本机测试接口的完整地址，保留路径和查询参数。"""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or parts.hostname not in ("localhost", "127.0.0.1", "::1")
        or parts.username is not None
        or parts.port == 0
        or "#" in url
        or "\\" in parts.netloc
    ):
        raise ValueError("请使用本机 HTTP(S) 地址，不含用户信息或片段标识")
    return url


def video_url(resource: dict) -> str:
    """优先使用实际播放地址，缺失时再按文件时间戳推算。"""
    for key in ("videoUrl", "playUrl", "fileUrl"):
        value = resource.get(key)
        if not value:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 不是有效的视频地址")
        url = urljoin("https://yhxt.swjtu.edu.cn/", value.strip())
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            raise ValueError(f"{key} 应为 HTTPS 地址或站内路径")
        return url
    file_id = resource["fileId"]
    timestamp = int(file_id[-13:]) / 1000
    day = datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8)))
    return f"https://yhxt.swjtu.edu.cn/public/course/{day:%Y%m%d}/{file_id}.{resource['fileType']}"


URL = "https://yhxt.swjtu.edu.cn/public/course/20260924/1277a7c9-e3d3-4682-ab53-4b450caf579d1790224488863.mp4"


def get_duration(url: str = URL) -> float:
    """仅读取媒体元数据，未安装 ffprobe 时沿用无头浏览器。"""
    if shutil.which("ffprobe"):
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    "-i",
                    url,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            duration = float(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise RuntimeError("无法读取视频时长，请检查视频地址") from exc
    else:
        duration = _browser_duration(url)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("无效的视频时长")
    return duration


def _browser_duration(url: str) -> float:
    from playwright.sync_api import Error, sync_playwright

    channel = "msedge" if sys.platform == "win32" else None
    try:
        with sync_playwright() as p, p.chromium.launch(channel=channel) as browser:
            page = browser.new_page()
            return float(
                page.evaluate(
                    """url => new Promise((resolve, reject) => {
                const v = document.createElement("video");
                v.preload = "metadata";
                v.onloadedmetadata = () => resolve(v.duration);
                v.onerror = () => reject(Error(v.error.message));
                setTimeout(() => reject(Error("Timeout")), 120000);
                v.src = url;
            })""",
                    url,
                )
            )
    except Error as exc:
        raise RuntimeError("浏览器无法读取视频时长，请检查视频地址和 Playwright 配置") from exc
