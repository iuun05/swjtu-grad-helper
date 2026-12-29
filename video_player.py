"""在可见的浏览器窗口中播放课程视频或音轨，读取媒体元素的实际状态。"""

import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from playback_log import log


class PlayerClosed(RuntimeError):
    """用户关闭了播放窗口。"""


class MediaLoadError(RuntimeError):
    """媒体元素未能加载或解码视频。"""


class PortalRequestError(RuntimeError):
    """仅包含安全的请求阶段、错误分类及已知的 HTTP 状态。"""


def _portal_error_reason(exc: Exception) -> str:
    """只从首行识别已知错误，绝不输出 Playwright 的原文或请求头。"""
    first_line = str(exc).partition("\n")[0].upper()
    for markers, description in (
        (("ECONNRESET", "ERR_CONNECTION_RESET"), "连接被重置（ECONNRESET）"),
        (("SOCKET HANG UP", "ERR_CONNECTION_CLOSED", "EPIPE"), "网络连接意外断开"),
        (("ECONNREFUSED", "ERR_CONNECTION_REFUSED"), "连接被拒绝"),
        (("ETIMEDOUT", "ERR_TIMED_OUT", "TIMEOUT ", "TIMED OUT"), "请求超时"),
        (("ENOTFOUND", "EAI_AGAIN", "ERR_NAME_NOT_RESOLVED"), "域名解析失败"),
        (("ENETUNREACH", "EHOSTUNREACH", "ERR_INTERNET_DISCONNECTED"), "网络不可达"),
        (("CERTIFICATE", "ERR_CERT_", "TLS", "SSL"), "TLS 或证书错误"),
        (("HAS BEEN CLOSED", "BROWSER CLOSED", "CONTEXT CLOSED"), "浏览器或页面已关闭"),
        (("DISPOSED",), "浏览器请求上下文或响应已释放"),
    ):
        if any(marker in first_line for marker in markers):
            return description
    return "其他 Playwright 错误"


_PLAYER_TEMPLATE = """
            <!doctype html><html lang="zh-CN"><meta charset="utf-8">
            <style>
              body { background: #11151c; color: #f6f7fa; margin: 3vh 4vw; font: 16px system-ui }
              h1 { font-size: 1.2rem }
              video { width: 100%; height: 68vh; background: black }
              audio { display: block; width: 100%; margin: 2em 0 }
              button { font: inherit; padding: .6em 1em; border-radius: 6px; cursor: pointer }
            </style>
            <h1></h1>
            {media}
            <p>正在读取视频时长…</p>
            <button id="continue-login" hidden onclick="this.disabled = true">已登录，继续当前视频</button>
            <button id="begin-video" hidden>开始播放</button>
            </html>
"""

PLAYER_HTML = _PLAYER_TEMPLATE.replace("{media}", '<video id="media" playsinline preload="metadata"></video>')
AUDIO_HTML = _PLAYER_TEMPLATE.replace("{media}", '<audio id="media" preload="metadata"></audio>')


class VideoPlayer:
    def __init__(self, page, *, audio_only: bool = False):
        self.page = page
        self.audio_only = audio_only
        self.html = AUDIO_HTML if audio_only else PLAYER_HTML
        self.media_status = ""
        self._before_login = None
        page.on("response", self._response)
        page.on("requestfailed", self._request_failed)
        page.set_content(self.html)

    def _response(self, response):
        if response.request.resource_type == "media":
            mime = response.headers.get("content-type", "未知类型").split(";")[0]
            self.media_status = f"HTTP {response.status}，{mime}"

    def _request_failed(self, request):
        if request.resource_type == "media" and request.failure != "net::ERR_ABORTED":
            self.media_status = request.failure or "浏览器请求失败"

    def _evaluate(self, script, arg):
        from playwright.sync_api import Error

        try:
            return self.page.evaluate(script, arg)
        except Error as exc:
            if self.page.is_closed():
                raise PlayerClosed() from exc
            raise RuntimeError(str(exc).splitlines()[0]) from exc

    def _login_state(self, url: str) -> tuple[str, str]:
        cookies = {c["name"]: c["value"] for c in self.page.context.cookies([url])
                   if c["name"] in ("ytoken", "__access_token") and c["value"] not in ("null", "undefined")}
        return cookies.get("ytoken", ""), cookies.get("__access_token", "")

    def _return_to_player(self):
        if self._before_login is not None:
            for page in set(self.page.context.pages).difference(self._before_login):
                if not page.is_closed():
                    page.close()
            self._before_login = None
        if not self.page.is_closed():
            self.page.bring_to_front()

    def _open_study_link(self, portals, origin: str) -> bool:
        """门户已登录但还没有课程会话时，使用页面上可见的校内学习入口。"""
        from playwright.sync_api import Error

        for tab in portals:
            if not isinstance(tab.url, str) or not tab.url.startswith(origin + "/") or tab.url.startswith(origin + "/study/"):
                continue
            try:
                opened = tab.evaluate("""origin => {
                    const link = [...document.links].find(a =>
                        a.origin === origin && a.pathname.startsWith("/study/") &&
                        /^(我的课程|学习空间|学生空间|个人空间|学习中心|进入学习空间)$/.test(a.innerText.trim()) &&
                        a.getClientRects().length > 0);
                    if (!link) return false;
                    link.click();
                    return true;
                }""", origin)
                if opened is True:
                    return True
            except Error:
                # 登录回跳期间页面可能正在切换。
                continue
        return False

    def ensure_login(self, origin: str, *, refresh: bool = False) -> None:
        """让用户在学校门户正常登录，复用同一浏览器上下文，不保存登录文件。"""
        if origin != "https://yhxt.swjtu.edu.cn":
            raise ValueError("登录仅限学校门户")
        target = origin + "/yethan/stu/webcourse/resource-learning/session/start"
        before = self._login_state(target)
        if any(before) and not refresh:
            log.info("[登录] 复用当前浏览器会话，由 start 验证登录状态")
            return
        log.info("[登录] 请在脚本打开的学校门户登录。若未自动返回，可切回播放器点击“已登录，继续当前视频”。")
        if refresh:
            log.warning("[登录] 上次认证未通过，请在门户进入课程页面，或重新登录后再继续")
        self._evaluate("""() => {
            document.querySelector("p").textContent = "请在学校门户登录。若已登录但仍在等待，请点击下方按钮。";
            const button = document.querySelector("#continue-login");
            button.disabled = false;
            button.hidden = false;
        }""", None)
        context = self.page.context
        if self._before_login is None:
            self._before_login = set(context.pages)
        portals = set(context.pages).difference(self._before_login)
        if not portals:
            portal = context.new_page()
            portal.goto(origin + "/", wait_until="domcontentloaded", timeout=60000)
        else:
            next(iter(portals)).bring_to_front()

        started = changed = time.monotonic()
        previous = before
        next_report = 0
        saw_sign_out = False
        opened_study = False
        while not self.page.is_closed():
            now = time.monotonic()
            portals = set(context.pages).difference(self._before_login)
            current = self._login_state(target)
            if current != previous:
                changed = now
                previous = current
                log.info("[登录] 状态更新，门户会话%s，课程会话%s",
                         "已检测到" if current[1] else "未检测到", "已检测到" if current[0] else "未检测到")
            if not any(current):
                saw_sign_out = True
            manual = self._evaluate('() => document.querySelector("#continue-login").disabled', None) is True
            if not manual and current[1] and not current[0] and not opened_study:
                opened_study = self._open_study_link(portals, origin)
                if opened_study:
                    log.info("[登录] 已进入校内学习空间，等待课程会话")
                    changed = now
            fresh = not refresh or current != before or saw_sign_out
            # 两个登录标记可能分批到达，只有一个时稍等片刻，再由服务器验证。
            ready = any(current) and fresh and (all(current) or not portals or now - changed >= 3)
            if manual or ready:
                self._evaluate("""() => {
                    document.querySelector("#continue-login").hidden = true;
                    document.querySelector("p").textContent = "正在验证登录并建立当前视频的学习会话…";
                }""", None)
                log.info("[登录] %s，提交当前视频的 start 进行验证", "收到手动继续" if manual else "检测到登录状态")
                return
            if not portals:
                raise PlayerClosed()
            if now - started >= 300:
                raise RuntimeError("等待登录超过 5 分钟，当前视频尚未开始")
            if now - started >= next_report:
                log.info("[登录] 已等待 %d 秒，门户会话%s，课程会话%s。若已登录，请进入“我的课程”或点击播放器的继续按钮。",
                         now - started, "已检测到" if current[1] else "未检测到",
                         "已检测到" if current[0] else "未检测到")
                next_report = now - started + 15
            self.page.wait_for_timeout(500)
        raise PlayerClosed()

    def portal_post(self, url: str, headers: dict, body: bytes, *, timeout_seconds: int = 15) -> tuple[int, bytes]:
        """复用门户的 Cookie 和服务端更新，只向固定学习接口发送请求。"""
        from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

        base = "https://yhxt.swjtu.edu.cn/yethan/stu/webcourse/resource-learning/"
        if url not in (base + "session/start", base + "heartbeat", base + "session/finish"):
            raise ValueError("非课程会话地址")
        stage = "读取登录状态"
        response = None
        status = None
        try:
            token, _ = self._login_state(url)
            if token:
                headers = {**headers, "ytoken": token}
            stage = "发送请求或等待响应"
            response = self.page.context.request.post(
                url, data=body, headers=headers,
                max_redirects=0, timeout=timeout_seconds * 1000,
            )
            stage = "读取响应内容"
            status = response.status
            return status, response.body()
        except Error as exc:
            reason = "请求超时" if isinstance(exc, PlaywrightTimeout) else _portal_error_reason(exc)
            state = "尚未发出请求" if response is None and stage == "读取登录状态" else "服务端处理结果未知"
            http = f"，HTTP {status}" if isinstance(status, int) else ""
            raise PortalRequestError(f"阶段={stage}，{reason}{http}，{state}") from None
        finally:
            if response is not None:
                try:
                    response.dispose()
                except Error as exc:
                    # 释放本地响应失败不能覆盖已收到的结果或更早的读取异常。
                    log.warning("[%s] 释放浏览器响应失败，%s", url.rsplit("/", 1)[-1], _portal_error_reason(exc))

    def collect_course_urls(self, media, on_match) -> None:
        """持续监听用户手动打开的门户和新标签页，逐条交付匹配的公开地址。"""
        from playwright.sync_api import Error

        context = self.page.context
        delivered = {}
        failures = []

        def observe(response):
            try:
                media.observe(response)
            except (Error, ValueError):
                return  # 切换页面时响应可能已经释放。
            for rid, url in list(media.urls.items()):
                if delivered.get(rid) == url:
                    continue
                try:
                    on_match(rid, url)
                except (OSError, ValueError) as exc:
                    failures.append(exc)
                    return
                delivered[rid] = url

        context.on("response", observe)
        try:
            self.page.goto(media.origin + "/", wait_until="domcontentloaded", timeout=60000)
            while context.pages and not failures:
                active = context.pages[0]
                try:
                    active.wait_for_timeout(300)
                except Error:
                    if not active.is_closed():
                        raise
            if failures:
                raise failures[0]
        finally:
            context.remove_listener("response", observe)

    def find_course_url(self, media, resource: dict) -> str:
        """等待用户打开官网课程，仅观察本次打开的课程页返回的媒体信息。"""
        from playwright.sync_api import Error

        resource_id = resource["lessonResId"]
        context = self.page.context
        existing = set(context.pages)
        media.urls.pop(resource_id, None)

        def observe(response):
            try:
                media.observe(response)
            except (Error, ValueError):
                # 页面跳转时响应可能已经释放，继续等待下一条课程数据。
                return

        title = resource["resTitle"]
        log.info("[匹配] 请在学校门户打开《%s》，需要获取该视频的实际地址。", title)
        log.info("[匹配] 匹配成功后会返回播放器。关闭课程页可停止。")
        self._evaluate("""
            title => {
                document.querySelector("h1").textContent = title;
                document.querySelector("p").textContent =
                    "请在学校门户打开课程，等待匹配当前视频。匹配成功后会自动回到这里。";
            }
        """, title)
        context.on("response", observe)
        try:
            portal = context.new_page()
            portal.goto(media.origin + "/", wait_until="domcontentloaded", timeout=60000)
            started = time.monotonic()
            next_report = 15
            while resource_id not in media.urls:
                if self.page.is_closed() or not set(context.pages).difference(existing):
                    raise PlayerClosed()
                elapsed = time.monotonic() - started
                if elapsed >= next_report:
                    log.info("[匹配] 已等待 %d 秒，仍未找到《%s》的视频地址。请在门户打开该视频。", elapsed, title)
                    next_report = elapsed + 15
                self.page.wait_for_timeout(300)
            log.info("[匹配] 已匹配《%s》，重新读取时长", title)
            return media.urls[resource_id]
        finally:
            context.remove_listener("response", observe)
            for page in set(context.pages).difference(existing):
                if not page.is_closed():
                    page.close()
            if not self.page.is_closed():
                self.page.bring_to_front()

    def load(self, url: str, title: str) -> float:
        """仅加载元数据。在 start 确认前禁用播放控件。"""
        self.media_status = ""
        result = self._evaluate("""
            ([url, title]) => new Promise((resolve, reject) => {
                const v = document.querySelector("#media");
                document.title = document.querySelector("h1").textContent = title;
                document.querySelector("p").textContent = "正在读取视频时长…";
                v.pause();
                v.controls = false;
                const timer = setTimeout(() => reject(Error("读取视频时长超时")), 120000);
                v.onerror = err => {
                    clearTimeout(timer);
                    const code = v.error?.code || 0;
                    const reasons = ["无法播放", "加载中止", "网络错误", "解码失败", "媒体源不可用"];
                    resolve({code, reason: reasons[code], detail: v.error?.message || err?.message});
                };
                v.onloadedmetadata = () => {
                    clearTimeout(timer);
                    v.onloadedmetadata = null;
                    v.onerror = null;
                    if (!Number.isFinite(v.duration) || v.duration <= 0)
                        return reject(Error("视频时长无效"));
                    if (v.tagName === "AUDIO" && v.audioTracks?.length === 0)
                        return reject(Error("当前视频没有可播放的音轨"));
                    document.querySelector("p").textContent = "正在建立学习会话…";
                    resolve(v.duration);
                };
                v.wasSeeked = false;
                v.onseeked = () => { v.wasSeeked = true; };
                v.src = url;
                v.load();
            })
        """, [url, title])
        if isinstance(result, dict):
            reason = f"MediaError {result['code']}，{result['reason']}"
            details = filter(None, [reason, result.get("detail"), self.media_status])
            raise MediaLoadError("，".join(details))
        return result

    def play(self) -> None:
        """会话建立后回到播放器，通过可见的播放按钮启动视频。"""
        self._return_to_player()
        kind = "课程音轨" if self.audio_only else "视频"
        log.info("[播放] 已回到播放器，正在启动%s", kind)
        self._evaluate("""
            () => {
                const v = document.querySelector("#media");
                const hint = document.querySelector("p");
                const button = document.querySelector("#begin-video");
                button.hidden = false;
                v.controls = true;
                hint.textContent = "正在开始播放…";
                button.onclick = () => {
                    button.hidden = true;
                    v.play().catch(err => {
                        button.hidden = false;
                        hint.textContent = "浏览器未能自动播放，请点击播放按钮。";
                    });
                };
            }
        """, None)
        self.page.locator("#begin-video").click(timeout=10000)
        self._evaluate("""
            () => new Promise((resolve, reject) => {
                const v = document.querySelector("#media");
                const timer = setTimeout(() => done(Error("等待视频开始播放超时")), 120000);
                function done(error) {
                    clearTimeout(timer);
                    v.onplaying = v.onerror = null;
                    if (error) return reject(error);
                    document.querySelector("#begin-video").hidden = true;
                    document.querySelector("p").textContent = "关闭窗口将停止后续任务。";
                    resolve();
                }
                v.onplaying = () => done();
                v.onerror = () => done(Error("播放失败，MediaError " + v.error.code));
                if (v.error) v.onerror();
                else if ((!v.paused && v.readyState >= 3) || v.ended) done();
            })
        """, None)
        log.info("[播放] %s已开始播放", kind)

    @contextmanager
    def local_files(self):
        """让播放器与临时媒体处于同一目录，播放结束后释放文件。"""
        with tempfile.TemporaryDirectory(prefix="lesson-video-") as folder:
            directory = Path(folder)
            html = directory / "player.html"
            html.write_text(self.html, encoding="utf-8")
            self.page.goto(html.as_uri())
            try:
                yield directory
            finally:
                if not self.page.is_closed():
                    self.page.goto("about:blank")
                    self.page.set_content(self.html)

    def sample(self, interval: float) -> dict:
        """定时采样，媒体结束或出错时立即唤醒。"""
        return self._evaluate("""
            async ms => {
                const v = document.querySelector("#media");
                if (!v.ended && !v.error) {
                    await new Promise(resolve => {
                        const timer = setTimeout(done, Math.ceil(ms));
                        function done() {
                            clearTimeout(timer);
                            v.removeEventListener("ended", done);
                            v.removeEventListener("error", done);
                            resolve();
                        }
                        v.addEventListener("ended", done);
                        v.addEventListener("error", done);
                    });
                }
                if (v.error) throw Error("MediaError " + v.error.code + " " + v.error.message);
                const state = {
                    position: v.currentTime, ended: v.ended, paused: v.paused,
                    playback_rate: v.playbackRate, seeked: v.wasSeeked,
                    page_visible: !document.hidden, window_focused: document.hasFocus()
                };
                v.wasSeeked = false;
                return state;
            }
        """, interval * 1000)


def convert_to_webm(source: Path) -> Path:
    """只有本地原片也无法播放时才转换格式，保留实际视频和音轨。"""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("本地视频也无法播放，兼容播放需要安装 ffmpeg")
    output = source.with_suffix(".webm")
    log.info("[转码] 正在用 FFmpeg 转为 WebM，转换完成后播放")
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
            "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "6",
            "-b:v", "2500k", "-pix_fmt", "yuv420p", "-c:a", "libopus", str(output),
        ],
        stderr=subprocess.PIPE, text=True,
    )
    if result.returncode:
        raise RuntimeError(f"FFmpeg 转换失败，{result.stderr.strip()[-500:]}")
    return output


@contextmanager
def open_player(*, referer: str | None = None, audio_only: bool = False):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise RuntimeError("播放列表需要安装 Playwright 和浏览器") from exc

    channel = "msedge" if sys.platform == "win32" else None
    if sys.platform.startswith("linux") and Path("/opt/google/chrome/chrome").is_file():
        channel = "chrome"
    try:
        with sync_playwright() as p:
            with p.chromium.launch(headless=False, channel=channel, timeout=15000) as browser:
                with browser.new_context() as context:
                    page = context.new_page()
                    if referer:
                        page.set_extra_http_headers({"Referer": referer})
                    yield VideoPlayer(page, audio_only=audio_only)
    except Error as exc:
        raise RuntimeError(f"无法使用播放窗口，{str(exc).splitlines()[0]}") from exc
