"""播放器的终端日志及轮转文件日志。"""

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


DEFAULT_LOG = Path(__file__).resolve().parent / "logs" / "mock_vedio.log"
log = logging.getLogger("lesson.playback")
log.addHandler(logging.NullHandler())
log.propagate = False


class SafeFormatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        text = re.sub(r"(?i)((?:https?://|/)[^\s?#]+)[?#]\S+", r"\1", text)
        text = re.sub(r"(?i)(?:cookie|authorization|ytoken|sessiontoken|(?:__)?access_token|_j)"
                      r"""['"]?\s*[:=].*""", "[已隐藏]", text)
        text = re.sub(r"(?i)\bBearer\s+\S+|eyJ[\w-]+\.[\w-]+\.[\w-]+|[a-z0-9_+=-]{64,}", "[已隐藏]", text)
        return text.replace("\r", " ").replace("\n", " ")


def configure_log(path: Path = DEFAULT_LOG) -> None:
    for handler in log.handlers[:]:
        log.removeHandler(handler)
        handler.close()
    log.setLevel(logging.INFO)
    fmt = SafeFormatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    log.addHandler(console)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        file = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    except OSError as exc:
        log.warning("无法写入文件日志，保留终端输出。%s", exc)
        return
    file.setFormatter(fmt)
    log.addHandler(file)
    log.info("日志文件 %s", path.resolve())
