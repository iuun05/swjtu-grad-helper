"""缓存或检查视频 URL、倒序播放课程，或测试暂停状态下的心跳请求。"""

import argparse
import json
import math
import os
import random
import time
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import requests

import helper
from course_media import CourseMedia, course_mp4
from lesson_data import list_by_lesson
# from lesson_data_backup import list_by_lesson
from models import HeartbeatPayload, SessionFinishPayload, SessionStartPayload
from playback_log import DEFAULT_LOG, configure_log, log
from video_player import MediaLoadError, PlayerClosed, PortalRequestError, VideoPlayer, convert_to_webm, open_player

DEFAULT_RESOURCE_ID = "DCA8B74BD72378D3"
VIDEO_URLS_FILE = Path(__file__).with_name("video_urls.json")
HEARTBEAT_MIN_MS = 10_000
HEARTBEAT_MAX_MS = 20_000
HEARTBEAT_TIMEOUT_SECONDS = 30
MAX_RECONNECTS = 3
HEARTBEAT_TIMING = f"每次随机 {HEARTBEAT_MIN_MS / 1000:g}–{HEARTBEAT_MAX_MS / 1000:g} 秒"
# 固定间隔和自定义区间均以秒为单位，None 使用默认毫秒范围。
HeartbeatInterval = float | tuple[float, float] | None

ORIGIN = "https://yhxt.swjtu.edu.cn"
BASE_URL = f"{ORIGIN}/yethan/stu/webcourse"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 显式配置的凭证用于非交互调用，批量运行默认使用门户登录。
YTOKEN = os.environ.get("YHXT_YTOKEN", "").strip()
ACCESS_TOKEN = os.environ.get("YHXT_ACCESS_TOKEN", "").strip()

# 官网的 heartbeat 直接位于 resource-learning 下。
ENDPOINTS = {
    "start": "/resource-learning/session/start",
    "heartbeat": "/resource-learning/heartbeat",
    "finish": "/resource-learning/session/finish",
}


class VideoNotFound(RuntimeError):
    """视频地址返回 404，无法读取时长。"""


class RequestTransportError(RuntimeError):
    """网络层超时或连接异常，服务端处理结果未知。"""


def video_chunks(resp: requests.Response, chunk_size: int):
    """验证响应确实是媒体，避免将登录页或错误页交给播放器。"""
    if resp.status_code == 404:
        raise VideoNotFound("视频文件不存在，HTTP 404")
    if resp.status_code not in (200, 206):
        raise RuntimeError(f"视频请求失败，HTTP {resp.status_code}")
    content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    chunks = resp.iter_content(chunk_size=chunk_size)
    prefix = next(chunks, b"")
    if not prefix:
        raise RuntimeError("视频响应为空")
    if not content_type.startswith("video/") and prefix[4:8] != b"ftyp":
        raise RuntimeError(f"未识别到视频，HTTP {resp.status_code}，Content-Type={content_type or '未知'}")
    yield prefix
    yield from chunks


def check_video_url(http: requests.Session, url: str) -> str:
    """只读文件开头，避免服务器忽略 Range 时下载整个视频。"""
    headers = {"Range": "bytes=0-31", "Referer": f"{ORIGIN}/"}
    with http.get(url, headers=headers, stream=True, timeout=(5, 10)) as resp:
        next(video_chunks(resp, 32))
        return f"HTTP {resp.status_code}"


def download_video(url: str, target: Path) -> None:
    """仅在直接播放失败时，分块缓存当前视频。"""
    headers = {"User-Agent": USER_AGENT, "Referer": f"{ORIGIN}/", "Accept-Encoding": "identity"}
    resp = requests.get(url, headers=headers, stream=True, timeout=(5, 30))
    requires_login = resp.status_code in (401, 403) or (
        resp.status_code == 200 and "text/html" in resp.headers.get("Content-Type", "").lower()
    )
    if requires_login and YTOKEN and ACCESS_TOKEN and url.startswith(f"{ORIGIN}/public/course/"):
        # 只向同站的原始课程地址重试，不将登录信息转发给重定向目标。
        resp.close()
        resp = requests.get(
            url, headers=headers, cookies={"ytoken": YTOKEN, "__access_token": ACCESS_TOKEN},
            stream=True, timeout=(5, 30), allow_redirects=False,
        )
    with resp:
        chunks = video_chunks(resp, 1024 * 1024)
        first = next(chunks)
        log.info("[缓存] HTTP %s，正在缓存当前视频", resp.status_code)
        with target.open("wb") as out:
            out.write(first)
            for index, chunk in enumerate(chunks, 1):
                out.write(chunk)
                if index % 64 == 0:
                    log.info("[缓存] 已缓存 %.0f MiB", out.tell() / 1024**2)
            expected = resp.headers.get("Content-Length")
            size = out.tell()
            if expected and not resp.headers.get("Content-Encoding") and size != int(expected):
                raise RuntimeError("视频下载不完整")
            if resp.status_code == 206 and resp.headers.get("Content-Range") != f"bytes 0-{size - 1}/{size}":
                raise RuntimeError("服务器仅返回了部分视频")


@contextmanager
def prepare_video(player: VideoPlayer, url: str, title: str):
    """读取时长并保留当前媒体，兼容格式也在提交 start 前准备好。"""
    try:
        duration = player.load(url, title)
    except MediaLoadError as exc:
        log.warning("[duration] 浏览器读取元数据失败，%s", exc)
    else:
        yield duration
        return

    with player.local_files() as directory:
        source = directory / "video.mp4"
        download_video(url, source)
        try:
            duration = player.load(source.as_uri(), title)
        except MediaLoadError as exc:
            log.warning("[duration] 本地 MP4 元数据读取失败，%s", exc)
            duration = player.load(convert_to_webm(source).as_uri(), title)
        yield duration


def saved_urls() -> dict[str, str]:
    if not VIDEO_URLS_FILE.is_file():
        return {}
    urls = json.loads(VIDEO_URLS_FILE.read_text(encoding="utf-8-sig"))
    if not isinstance(urls, dict) or not all(isinstance(v, str) and v.strip() for v in urls.values()):
        raise ValueError("video_urls.json 应为 lessonResId 到视频地址的 JSON 对象")
    return urls


def cacheable_url(url: str) -> bool:
    return (url.startswith(f"{ORIGIN}/public/course/") and "?" not in url
            and "#" not in url and course_mp4(ORIGIN, url) == url)


def remember_url(resource_id: str, url: str) -> None:
    """只保存已核对、不带查询参数的校内公开文件地址。"""
    if not cacheable_url(url):
        return
    urls = saved_urls()
    if urls.get(resource_id) == url:
        return
    urls[resource_id] = url
    temp = VIDEO_URLS_FILE.with_suffix(".json.tmp")
    temp.write_text(json.dumps(urls, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(VIDEO_URLS_FILE)


def video_resources() -> list[dict]:
    if list_by_lesson.get("code") != "00000":
        raise RuntimeError(list_by_lesson.get("message") or "读取资源列表失败")
    videos = [r for r in list_by_lesson["data"] if r.get("resType") == "视频"]
    urls = saved_urls()
    return [
        {**r, "videoUrl": urls[r["lessonResId"]]} if r["lessonResId"] in urls else r
        for r in videos
    ]


def sync_urls() -> int:
    """在独立浏览器中手动打开课程，每次匹配后立即保存 URL。"""
    videos = video_resources()
    if not videos:
        raise ValueError("课程列表中没有视频")
    media = CourseMedia(ORIGIN, videos)
    cached = saved_urls()
    updated = set()
    skipped = set()

    def save(rid: str, url: str) -> None:
        if not cacheable_url(url):
            if rid not in skipped:
                log.warning("[同步] 《%s》使用临时或非公开地址，未保存", media.resources[rid]["resTitle"])
                skipped.add(rid)
            return
        status = "已有缓存"
        if cached.get(rid) != url:
            status = "已更新" if rid in cached else "已保存"
            remember_url(rid, url)
            cached[rid] = url
            updated.add(rid)
        log.info("[同步] %s《%s》 (%s)，当前已缓存 %d/%d 条", status,
                 media.resources[rid]["resTitle"], rid, len(media.ids.intersection(cached)), len(videos))

    log.info("[同步] 当前已缓存 %d/%d 条。请在脚本打开的浏览器登录，依次点击视频。",
             len(media.ids.intersection(cached)), len(videos))
    log.info("[同步] 匹配后立即写入 %s，关闭所有门户标签页或按 Ctrl+C 结束", VIDEO_URLS_FILE)
    try:
        with open_player() as player:
            player.collect_course_urls(media, save)
    except (KeyboardInterrupt, PlayerClosed):
        log.info("[同步] 已停止监听")
    finally:
        log.info("[同步] 本次新增或更新 %d 条，当前已缓存 %d/%d 条",
                 len(updated), len(media.ids.intersection(cached)), len(videos))
    return 0


def read_videos(*, list_only: bool = False) -> int:
    """按原顺序处理每一条视频，返回失败数量。"""
    videos = video_resources()
    total = len(videos)
    failed = 0
    with requests.Session() as http:
        http.headers.update({"User-Agent": USER_AGENT})
        for index, resource in enumerate(videos, 1):
            log.info("[%d/%d] %s (%s)", index, total, resource.get("resTitle", "未命名"),
                     resource.get("lessonResId", "缺少资源 ID"))
            try:
                url = helper.video_url(resource)
                log.info("  %s", url.partition("?")[0])
                if not list_only:
                    log.info("  可访问，%s", check_video_url(http, url))
            except (KeyError, TypeError, ValueError, RuntimeError, requests.RequestException) as exc:
                failed += 1
                log.error("  检查失败，%s", exc)

    action = "读取" if list_only else "检查"
    log.info("共 %d 个视频，%s成功 %d 个，失败 %d 个", total, action, total - failed, failed)
    return failed


@dataclass
class Session:
    duration: float
    token: str = field(repr=False)
    sequence: int = 0
    ended: bool = False
    finished: bool = False
    confirmed_position: float = 0.0


class LoginRequired(RuntimeError):
    """服务端明确要求登录，尚未建立学习会话。"""


class LessonClient(requests.Session):
    def __init__(self, player: VideoPlayer | None = None):
        super().__init__()
        self._player = player
        self._login_windows = ExitStack()
        self.use_portal = not (YTOKEN and ACCESS_TOKEN)

    @property
    def player(self) -> VideoPlayer:
        """无播放或心跳测试时仅在需要登录或恢复视频地址时打开门户。"""
        if self._player is None:
            log.info("[门户] 正在打开学校门户，脚本不会启动播放")
            self._player = self._login_windows.enter_context(open_player(referer=f"{ORIGIN}/"))
        return self._player

    def close(self) -> None:
        try:
            self._login_windows.close()
        finally:
            super().close()


def post(action: str, payload: dict, http_session: requests.Session | None = None) -> dict:
    """加密并发送 POST 请求，校验 HTTP 与业务状态码。"""
    if action not in ENDPOINTS:
        raise ValueError(f"未知操作：{action}")
    portal = isinstance(http_session, LessonClient) and http_session.use_portal
    if not portal and not (YTOKEN and ACCESS_TOKEN):
        raise ValueError("请先设置环境变量 YHXT_YTOKEN 和 YHXT_ACCESS_TOKEN")

    url = f"{BASE_URL}{ENDPOINTS[action]}"
    body = json.dumps({"_j": helper.encrypt_j(payload)}, separators=(",", ":")).encode("utf-8")
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": ORIGIN,
        "Referer": f"{ORIGIN}/study/webcourse/viewResource",
    }
    sent = time.monotonic()
    if action != "heartbeat":
        log.info("[%s] 发送请求，认证来源为%s", action, "浏览器会话" if portal else "环境变量")
    timeout = HEARTBEAT_TIMEOUT_SECONDS if action == "heartbeat" else 15
    label = f"{action} #{payload['sequence']}" if "sequence" in payload else action
    try:
        if portal:
            status, content = http_session.player.portal_post(url, headers, body, timeout_seconds=timeout)
        else:
            sender = http_session or requests
            resp = sender.post(
                url, data=body, headers={**headers, "User-Agent": USER_AGENT, "ytoken": YTOKEN},
                cookies={"ytoken": YTOKEN, "__access_token": ACCESS_TOKEN},
                timeout=timeout, allow_redirects=False,
            )
            status, content = resp.status_code, resp.content
    except PortalRequestError as exc:
        elapsed = time.monotonic() - sent
        raise PortalRequestError(
            f"[{label}] {exc}，耗时 {elapsed:.2f} 秒（上限 {timeout} 秒），未自动重发"
        ) from None
    except (TimeoutError, requests.Timeout):
        raise RequestTransportError(
            f"[{label}] 请求超时，耗时 {time.monotonic() - sent:.2f} 秒（上限 {timeout} 秒），"
            "服务端处理结果未知，未自动重发"
        ) from None
    except requests.RequestException as exc:
        raise RequestTransportError(
            f"[{label}] 网络请求异常（{type(exc).__name__}），未自动重发"
        ) from None
    if action != "heartbeat" or status != 200:
        log.info("[%s] HTTP %d，耗时 %.2f 秒", action, status, time.monotonic() - sent)
    if status == 401:
        raise LoginRequired(f"{action} 未认证，HTTP 401")
    if not 200 <= status < 300:
        raise RuntimeError(f"{action} 请求失败，HTTP {status}（POST {url}）")

    try:
        result = json.loads(content)
    except ValueError as exc:
        raise RuntimeError(f"{action} 未返回有效 JSON") from exc

    if not isinstance(result, dict) or result.get("code") != "00000":
        msg = result.get("message") if isinstance(result, dict) else None
        code = result.get("code") if isinstance(result, dict) else None
        if isinstance(code, (int, str)) and str(code).isalnum() and len(str(code)) <= 16:
            log.warning("[%s] HTTP %d，业务码=%s", action, status, code)
        if isinstance(msg, str) and any(word in msg for word in ("未认证", "未登录", "请先登录", "登录已过期", "登录失效")):
            raise LoginRequired(f"{action} 失败：{msg}")
        raise RuntimeError(f"{action} 失败：{msg or '状态码或响应格式异常'}")
    return result


def start(
    resource_id: str = DEFAULT_RESOURCE_ID,
    duration: float | None = None,
    http_session: requests.Session | None = None,
    *,
    playback_fields: dict[str, int] | None = None,
) -> Session:
    resource = next((r for r in video_resources() if r["lessonResId"] == resource_id), None)
    if resource is None:
        raise ValueError(f"找不到视频资源 {resource_id}")
    if duration is None:
        duration = helper.get_duration(helper.video_url(resource))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("视频时长必须是有限正数")

    version = resource["resourceVersion"]
    duration_seconds = max(1, round(duration))
    if playback_fields is not None:
        version = playback_fields.get("resourceVersion", version)
        # 优先采用同一资源的官网整秒值。只有播放器时长时取完整秒，结束仍看 ended。
        duration_seconds = playback_fields.get("durationSeconds", max(1, math.floor(duration)))
        if abs(duration_seconds - duration) > 1:
            raise ValueError(
                f"官网时长 {duration_seconds}s 与媒体时长 {duration:.3f}s 不一致，"
                f"请核对资源 {resource_id} 的地址，未发送 start"
            )
        log.info("[start] 时长来源=%s，版本来源=%s，媒体时长=%.3fs",
                 "官网" if "durationSeconds" in playback_fields else "播放器完整秒",
                 "官网" if "resourceVersion" in playback_fields else "本地列表", duration)
    payload = SessionStartPayload(
        lessonId=resource["lessonId"],
        chapterId=resource["chapterId"],
        resourceId=resource_id,
        resourceVersion=version,
        durationSeconds=duration_seconds,
    )
    log.info("[start] lessonId=%s chapterId=%s resourceId=%s resourceVersion=%s durationSeconds=%s",
             payload.lessonId, payload.chapterId, payload.resourceId, payload.resourceVersion, payload.durationSeconds)
    data = post("start", payload.to_dict(), http_session).get("data")
    token = data.get("sessionToken") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("start 响应缺少有效的 sessionToken")
    return Session(duration=float(duration_seconds), token=token)


def open_session(
    resource_id: str,
    duration: float | None,
    http_session: requests.Session,
    client: LessonClient | None,
    playback_fields: dict[str, int] | None,
) -> Session:
    """建立学习会话；若服务端要求认证且可用门户，则登录后重试一次。"""
    try:
        return start(resource_id, duration=duration, http_session=http_session, playback_fields=playback_fields)
    except LoginRequired:
        if client is None:
            raise
        log.warning("[start] 服务端未通过认证，登录后只重试当前视频一次")
        client.player.ensure_login(ORIGIN, refresh=client.use_portal)
        client.use_portal = True
        return start(resource_id, duration=duration, http_session=http_session, playback_fields=playback_fields)


def heartbeat(
    session: Session,
    position: float,
    http_session: requests.Session | None = None,
    *,
    ended: bool | None = None,
    playback_rate: float = 1.0,
    page_visible: bool = True,
    window_focused: bool = True,
    paused: bool = False,
    seeked: bool = False,
) -> HeartbeatPayload:
    if session.ended or session.finished:
        raise ValueError("会话已到达结尾")
    if abs(position - session.duration) <= 1e-9:
        position = session.duration
    if not 0 <= position <= session.duration:
        raise ValueError("心跳位置超出视频时长范围")
    if ended and position != session.duration:
        raise ValueError("结束心跳必须位于视频末尾")

    payload = HeartbeatPayload(
        sessionToken=session.token,
        sequence=session.sequence + 1,
        position=position,
        ended=position == session.duration if ended is None else ended,
        playbackRate=playback_rate,
        pageVisible=page_visible,
        windowFocused=window_focused,
        paused=paused,
        seeked=seeked,
    )
    post("heartbeat", payload.to_dict(), http_session)
    session.sequence = payload.sequence
    session.confirmed_position = payload.position
    session.ended = payload.ended
    return payload


def finish(
    session: Session,
    end_reason: str = "ended",
    http_session: requests.Session | None = None,
) -> SessionFinishPayload:
    if session.finished:
        raise ValueError("会话已经结束")
    if end_reason == "ended" and not session.ended:
        raise ValueError("会话尚未收到结束心跳")

    payload = SessionFinishPayload(
        sessionToken=session.token,
        sequence=session.sequence + 1,
        endReason=end_reason,
    )
    log.info("[finish] sequence=%d endReason=%s", payload.sequence, end_reason)
    post("finish", payload.to_dict(), http_session)
    session.sequence = payload.sequence
    session.finished = True
    return payload


def heartbeat_timing(interval: HeartbeatInterval) -> str:
    """校验启动参数，并返回终端及日志中显示的间隔。"""
    if interval is None:
        return HEARTBEAT_TIMING
    low, high = interval if isinstance(interval, tuple) else (interval, interval)
    if not all(math.isfinite(value) and value > 0 for value in (low, high)):
        raise ValueError("心跳间隔必须是有限正数，单位为秒")
    if low > high:
        raise ValueError("心跳间隔下限不能大于上限")
    if low == high:
        return f"固定 {low:g} 秒"
    return f"每次随机 {low:g}–{high:g} 秒"


def next_heartbeat_interval(interval: HeartbeatInterval) -> float:
    """每次心跳重新取样，固定间隔直接返回。"""
    if interval is None:
        return random.randint(HEARTBEAT_MIN_MS, HEARTBEAT_MAX_MS) / 1000
    if isinstance(interval, tuple):
        low, high = interval
        return low if low == high else random.uniform(low, high)
    return interval


def send_paused_heartbeats(
    session: Session,
    http_session: requests.Session,
    seconds: float,
    interval: HeartbeatInterval,
    count: int | None,
) -> None:
    """按次数或真实经过的时间测试心跳，不把等待时间写入媒体进度。"""
    started = last = time.monotonic()
    deadline = started + seconds if count is None else None
    while count is None or session.sequence < count:
        now = time.monotonic()
        if deadline is not None and now >= deadline and session.sequence:
            break
        period = next_heartbeat_interval(interval)
        target = last + period
        if deadline is not None:
            target = min(target, deadline)
        time.sleep(max(0.0, target - now))
        sent = time.monotonic()
        hb = heartbeat(session, 0.0, http_session, paused=True, ended=False,
                       page_visible=False, window_focused=False)
        confirmed = time.monotonic()
        progress = f"{hb.sequence}/{count} 次" if count is not None else f"{sent - started:.1f}/{seconds:.1f}s"
        log.info("[heartbeat #%d] 暂停心跳已确认，测试 %s，position=0 paused=True ended=False "
                 "目标间隔=%.0fms 实际间隔=%.0fms 请求耗时=%.0fms",
                 hb.sequence, progress, (target - last) * 1000, (sent - last) * 1000, (confirmed - sent) * 1000)
        if deadline is not None and confirmed >= deadline:
            break
        last = sent


def run(
    resource_id: str = DEFAULT_RESOURCE_ID,
    duration: float | None = None,
    interval: HeartbeatInterval = None,
    *,
    player: VideoPlayer | None = None,
    client: LessonClient | None = None,
    test_heartbeats: int | None = None,
    playback_fields: dict[str, int] | None = None,
    max_reconnects: int = MAX_RECONNECTS,
) -> Session:
    heartbeat_timing(interval)
    testing = test_heartbeats is not None
    if testing and (player is not None or test_heartbeats < 1):
        raise ValueError("暂停心跳测试不能启动播放，指定次数时需为正整数")

    with (nullcontext(client) if client is not None else requests.Session()) as http_session:
        if client is not None and client.use_portal:
            client.player.ensure_login(ORIGIN)
        session = open_session(resource_id, duration, http_session, client, playback_fields)
        log.info("[start] OK duration=%ss", session.duration)

        pos = 0.0
        reconnects = 0
        try:
            if testing:
                send_paused_heartbeats(session, http_session, duration or session.duration, interval, test_heartbeats)
            elif player is not None:
                player.play()
            last_beat = time.monotonic()
            while not testing and not session.ended:
                period = next_heartbeat_interval(interval)
                # 把上一条心跳的请求耗时算入间隔，避免每次额外等待一次网络往返。
                elapsed = time.monotonic() - last_beat
                if player is None:
                    step = min(period, session.duration - pos)
                    time.sleep(max(0.0, step - elapsed))
                    pos = session.duration if pos + step >= session.duration - 1e-9 else round(pos + step, 3)
                    state = {}
                else:
                    state = player.sample(max(0.0, period - elapsed)).copy()
                    # start 使用整数秒，是否结束以播放器的 ended 事件为准。
                    current = state.pop("position")
                    pos = session.duration if state["ended"] else min(current, session.duration)
                now = time.monotonic()
                actual = now - last_beat
                last_beat = now
                try:
                    hb = heartbeat(session, pos, http_session, **state)
                except (PortalRequestError, RequestTransportError) as exc:
                    resumed_pos = session.confirmed_position
                    reconnected = False
                    while reconnects < max_reconnects:
                        reconnects += 1
                        delay = 5 * reconnects
                        log.warning(
                            "[重连] %s，%d 秒后重建新会话并从 %.1fs 续跑（第 %d/%d 次）",
                            exc, delay, resumed_pos, reconnects, max_reconnects,
                        )
                        time.sleep(delay)
                        try:
                            session = open_session(resource_id, duration, http_session, client, playback_fields)
                        except (PortalRequestError, RequestTransportError) as retry_exc:
                            exc = retry_exc
                            continue
                        session.confirmed_position = resumed_pos
                        if player is None:
                            pos = resumed_pos
                        log.info("[start] 重建会话 OK duration=%ss，续跑位置=%.1fs", session.duration, resumed_pos)
                        last_beat = time.monotonic()
                        reconnected = True
                        break
                    if not reconnected:
                        raise exc
                    continue
                reconnects = 0
                log.info("[heartbeat #%s] %.1f/%.1fs paused=%s ended=%s 目标间隔=%.0fms 实际间隔=%.0fms",
                         hb.sequence, hb.position, session.duration, hb.paused, hb.ended,
                         period * 1000, actual * 1000)
        except (KeyboardInterrupt, Exception) as exc:
            # 请求可能已经到达服务端。保留最后确认的序号，避免用同一序号再提交 finish。
            log.warning("[会话中断] %s，资源 %s，最后确认的心跳 #%d，位置 %.1f/%.1fs，未发送 finish",
                        type(exc).__name__, resource_id, session.sequence, session.confirmed_position, session.duration)
            raise

        try:
            res = finish(session, end_reason="pagehide" if testing else "ended", http_session=http_session)
        except (RuntimeError, ValueError, requests.RequestException) as exc:
            if testing:
                raise RuntimeError(f"暂停心跳均已确认，但关闭测试会话失败，{exc}") from exc
            raise
        log.info("[finish #%s] OK endReason=%s", res.sequence, res.endReason)
    return session


def select_tasks(videos: list[dict], batch: bool, resource_id: str | None) -> list[tuple[int, dict]]:
    """保留原序号，单条默认选最后一条。"""
    if not videos:
        raise ValueError("课程列表中没有视频")
    if batch:
        return list(enumerate(videos, 1))[::-1]
    if resource_id is None:
        return [(len(videos), videos[-1])]
    for index, resource in enumerate(videos, 1):
        if resource["lessonResId"] == resource_id:
            return [(index, resource)]
    raise ValueError(f"找不到视频资源 {resource_id}")


def slice_tasks_from(
    videos: list[dict],
    tasks: list[tuple[int, dict]],
    batch: bool,
    from_index: int | None,
    from_id: str | None,
) -> list[tuple[int, dict]]:
    if from_id is not None:
        from_index = select_tasks(videos, False, from_id)[0][0]
    if from_index is not None:
        if not batch or not 1 <= from_index <= len(videos):
            raise ValueError(f"--from-index 必须在 1 到 {len(videos)} 之间且配合 --run-all")
        tasks = [(index, item) for index, item in tasks if index <= from_index]
    return tasks


def resolve_duration(
    client: LessonClient,
    media: CourseMedia,
    resource: dict,
    duration: float | None = None,
) -> float:
    seconds = duration
    if seconds is None:
        rid = resource["lessonResId"]
        url = media.urls.get(rid) or helper.video_url(resource)
        try:
            seconds = helper.get_duration(url)
        except (RuntimeError, requests.RequestException):
            log.warning("[匹配] 无法读取视频时长，正在从官网匹配当前视频")
            url = client.player.find_course_url(media, resource)
            if not course_mp4(ORIGIN, url):
                raise RuntimeError(f"未找到匹配的视频，无法获取时长（{rid}）")
            seconds = helper.get_duration(url)
        if media.urls.get(rid) == url:
            cache_media_url(rid, url)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("视频时长必须是有限正数")
    return seconds


def run_no_play(
    resource_id: str | None = None,
    duration: float | None = None,
    interval: HeartbeatInterval = None,
    *,
    batch: bool = False,
    from_index: int | None = None,
    from_id: str | None = None,
    refresh_course: bool = False,
) -> int:
    """不启动播放。按视频时长正常推进进度（paused=False），每条收到 finish 确认后再继续。"""
    timing = heartbeat_timing(interval)
    if batch and duration is not None:
        raise ValueError("批量运行需要分别读取每条视频的时长")
    videos = video_resources()
    tasks = slice_tasks_from(videos, select_tasks(videos, batch, resource_id), batch, from_index, from_id)
    media = CourseMedia(ORIGIN, videos)
    log.info("[无播放任务] 共 %d 条，不启动播放，心跳间隔%s", len(tasks), timing)
    with LessonClient() as client:
        for index, resource in tasks:
            rid = resource["lessonResId"]
            title = f"[{index}/{len(videos)}] {resource['resTitle']}"
            log.info("%s (%s) 正在读取时长", title, rid)
            if refresh_course:
                log.info("[匹配] 从官网重新核对本次首条资源，忽略缓存地址")
                url = client.player.find_course_url(media, resource)
                if not course_mp4(ORIGIN, url):
                    raise RuntimeError(f"官网没有返回当前视频地址（{rid}），未发送 start")
                media.urls[rid] = url
                refresh_course = False
            seconds = resolve_duration(client, media, resource, duration)
            log.info("[duration] %.3fs", seconds)
            playback_fields = media.start_fields.get(rid, {}) if duration is None else None
            session = run(rid, duration=seconds, interval=interval, client=client, playback_fields=playback_fields)
            if not (session.ended and session.finished):
                raise RuntimeError(f"{title} 尚未收到正常结束确认")
    log.info("[无播放任务] 全部 %d 条均已收到 finish 确认", len(tasks))
    return 0


def run_heartbeat_test(
    count: int,
    resource_id: str | None,
    duration: float | None,
    interval: HeartbeatInterval,
    *,
    batch: bool = False,
) -> Session:
    """不启动播放。发送指定次数的暂停心跳，收到关闭确认后结束。"""
    if count < 1:
        raise ValueError("暂停心跳测试次数必须为正整数")
    if batch and duration is not None:
        raise ValueError("批量测试需要分别读取每条视频的时长")
    videos = video_resources()
    tasks = select_tasks(videos, batch, resource_id)
    media = CourseMedia(ORIGIN, videos)
    log.info("[心跳测试] 共 %d 条，心跳间隔%s，将建立真实会话，暂停心跳的进度保持 0 秒",
             len(tasks), heartbeat_timing(interval))
    with LessonClient() as client:
        for index, resource in tasks:
            rid = resource["lessonResId"]
            log.info("[%d/%d] %s (%s)", index, len(videos), resource["resTitle"], rid)
            seconds = resolve_duration(client, media, resource, duration)
            log.info("[duration] %.3fs，测试 %d 次", seconds, count)
            session = run(rid, seconds, interval, client=client, test_heartbeats=count)
            if not session.finished:
                raise RuntimeError(f"尚未收到测试会话关闭确认（{rid}）")
        log.info("[心跳测试] %d 条会话均已关闭，未上报播放完成", len(tasks))
        return session


def cache_media_url(resource_id: str, url: str) -> None:
    try:
        remember_url(resource_id, url)
    except OSError as exc:
        log.warning("[缓存] 地址未写入缓存，本次继续。%s", exc)


@contextmanager
def prepared_task(player: VideoPlayer, media: CourseMedia, resource: dict, title: str):
    """只在建立会话之前恢复失效链接，保留当前视频直至 finish。"""
    resource_id = resource["lessonResId"]
    url = media.urls.get(resource_id) or helper.video_url(resource)
    with ExitStack() as stack:
        try:
            duration = stack.enter_context(prepare_video(player, url, title))
        except VideoNotFound:
            log.warning("[匹配] 原地址返回 HTTP 404，正在从官网匹配当前视频")
            url = player.find_course_url(media, resource)
            if not course_mp4(ORIGIN, url):
                raise RuntimeError(f"原地址返回 HTTP 404，未找到匹配的视频，无法获取时长（{resource_id}）")
            try:
                duration = stack.enter_context(prepare_video(player, url, title))
            except VideoNotFound as exc:
                raise RuntimeError(f"官网地址仍返回 HTTP 404，无法获取时长（{resource_id}）") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError(f"{title} 视频时长无效")
        if media.urls.get(resource_id) == url:
            cache_media_url(resource_id, url)
        yield duration


def run_all(
    interval: HeartbeatInterval = None, *, audio_only: bool = False,
    batch: bool = True, resource_id: str | None = None,
    from_index: int | None = None, from_id: str | None = None, refresh_course: bool = False,
) -> int:
    """按原列表序号从大到小播放，每条收到正常结束确认后再继续。"""
    timing = heartbeat_timing(interval)
    videos = video_resources()
    tasks = slice_tasks_from(videos, select_tasks(videos, batch, resource_id), batch, from_index, from_id)
    media = CourseMedia(ORIGIN, videos)
    log.info("[任务] 共 %d 条，%s，心跳间隔%s。正在启动浏览器", len(tasks),
             "仅播放音轨" if audio_only else "播放视频", timing)
    with open_player(referer=f"{ORIGIN}/", audio_only=audio_only) as player, LessonClient(player) as client:
        for index, resource in tasks:
            resource_id = resource["lessonResId"]
            title = f"[{index}/{len(videos)}] {resource['resTitle']}"
            log.info("%s (%s) 正在读取时长", title, resource_id)
            if refresh_course:
                log.info("[匹配] 从官网重新核对本次首条资源，忽略缓存地址")
                url = player.find_course_url(media, resource)
                if not course_mp4(ORIGIN, url):
                    raise RuntimeError(f"官网没有返回当前视频地址（{resource_id}），未发送 start")
                media.urls[resource_id] = url
                refresh_course = False
            with prepared_task(player, media, resource, title) as duration:
                log.info("[duration] %.3fs", duration)
                session = run(resource_id, duration=duration, interval=interval, player=player, client=client,
                              playback_fields=media.start_fields.get(resource_id, {}))
                if not (session.ended and session.finished):
                    raise RuntimeError(f"{title} 尚未收到正常结束确认")
    log.info("[任务] 全部 %d 条均已收到 finish 确认", len(tasks))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list-only", action="store_true", help="仅打印视频列表和 URL，不联网")
    mode.add_argument("--sync-urls", "--cache-urls", action="store_true", help="登录后手动点击视频，持续缓存匹配的公开地址")
    mode.add_argument("--run-all", action="store_true", help="从最后一条开始倒序执行全部任务，默认播放视频")
    mode.add_argument("--resource-id", help="按 lessonResId 运行单个学习会话，会提交学习记录")
    playback = parser.add_mutually_exclusive_group()
    playback.add_argument("--heartbeat-test", type=int, nargs="?", const=3, metavar="次数",
                          help="单条暂停心跳测试（默认 3 次，默认最后一条）")
    playback.add_argument("--no-play", action="store_true",
                          help="不启动播放，按视频时长正常推进进度并上报，默认最后一条，可配合 --run-all")
    playback.add_argument("--audio-only", action="store_true",
                          help="只播放课程音轨并上报实际进度，默认最后一条，可配合 --run-all")
    resume = parser.add_mutually_exclusive_group()
    resume.add_argument("--from-index", type=int, metavar="序号", help="从当前列表的指定序号开始倒序执行")
    resume.add_argument("--from-id", metavar="资源ID", help="从指定 lessonResId 开始倒序执行，包含该条")
    parser.add_argument("--refresh-course", action="store_true", help="执行前从官网重新核对本次首条资源")
    parser.add_argument("--duration", type=float, help="单个会话的视频时长（秒）")
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--interval", type=float, metavar="秒", help="固定心跳间隔，例如 --interval 15")
    timing.add_argument("--interval-range", type=float, nargs=2, metavar=("最短秒数", "最长秒数"),
                        help=f"每次随机取值，例如 --interval-range 10 20，默认{HEARTBEAT_TIMING}")
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG, help="日志文件（默认 logs/mock_vedio.log）")
    args = parser.parse_args(argv)
    testing = args.heartbeat_test is not None
    resuming = args.from_index is not None or args.from_id is not None
    if resuming and not args.run_all:
        parser.error("--from-index 或 --from-id 需要 --run-all")
    if (resuming or args.refresh_course) and (
        testing or not (args.run_all or args.audio_only or args.no_play)
    ):
        parser.error("指定起点或刷新课程信息适用于视频、音轨或 --no-play 任务")
    if (args.list_only or args.sync_urls) and (testing or args.no_play or args.audio_only):
        parser.error("列表和地址同步不能与播放或心跳测试选项一起使用")
    if args.heartbeat_test is not None and (args.run_all or args.heartbeat_test < 1):
        parser.error("--heartbeat-test 需要正整数次数，不能与 --run-all 或 --list-only 一起使用")
    if args.duration is not None and (
        args.run_all or args.audio_only or (args.resource_id is None and not (testing or args.no_play))
    ):
        parser.error("--duration 仅用于单条心跳测试、单条 --no-play 或单个 --resource-id 会话，音轨播放自动读取时长")
    if args.interval_range is not None:
        args.interval = tuple(args.interval_range)
    if args.interval is not None and not (args.run_all or args.resource_id or testing or args.no_play or args.audio_only):
        parser.error("设置心跳间隔需要指定播放或心跳测试任务")
    try:
        heartbeat_timing(args.interval)
    except ValueError as exc:
        parser.error(str(exc))
    configure_log(args.log_file)
    try:
        if args.sync_urls:
            return sync_urls()
        if testing:
            run_heartbeat_test(args.heartbeat_test, args.resource_id, args.duration, args.interval, batch=args.run_all)
        elif args.no_play:
            return run_no_play(
                args.resource_id, args.duration, args.interval,
                batch=args.run_all, from_index=args.from_index,
                from_id=args.from_id, refresh_course=args.refresh_course,
            )
        elif args.run_all or args.audio_only:
            return run_all(args.interval, audio_only=args.audio_only, batch=args.run_all, resource_id=args.resource_id,
                           from_index=args.from_index, from_id=args.from_id, refresh_course=args.refresh_course)
        elif args.resource_id is not None:
            run(args.resource_id, duration=args.duration, interval=args.interval)
        else:
            return int(bool(read_videos(list_only=args.list_only)))
        return 0
    except (KeyboardInterrupt, PlayerClosed):
        log.warning("心跳测试已中止" if testing else "任务已中止，未继续下一条视频")
        return 1
    except (ValueError, RuntimeError, OSError, PortalRequestError, requests.RequestException) as exc:
        log.error("运行失败，%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())