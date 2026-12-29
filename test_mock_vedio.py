"""用本地播放器状态和 HTTP 响应验证会话流程，全程不联网。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

import requests

import mock_vedio as app
import playback_log


def video_response(status=200, mime="video/mp4", content=b"\x00\x00\x00\x20ftypisom"):
    response = requests.Response()
    response.status_code = status
    response.headers["Content-Type"] = mime
    response._content = content
    response._content_consumed = True
    return response


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.urls_file = Path(folder, "video_urls.json")
        self.enterContext(patch.object(app, "VIDEO_URLS_FILE", self.urls_file))
        self.enterContext(patch.object(app, "YTOKEN", "test-token"))
        self.enterContext(patch.object(app, "ACCESS_TOKEN", "test-access"))
        self.enterContext(patch.object(app.helper, "encrypt_j", side_effect=lambda data: data))
        self.enterContext(patch.object(requests.Session, "send", side_effect=self.respond))
        self.player = self.enterContext(patch.object(app, "open_player")).return_value.__enter__.return_value
        self.player.load.return_value = 2.2
        self.player.sample.return_value = {"position": 2.2, "ended": True}
        self.calls = []
        self.events = []
        self.reject = None

    def respond(self, request, **kwargs):
        self.assertEqual(request.method, "POST")
        action = request.url.rsplit("/", 1)[-1]
        # 按官网请求逐条核对，避免生产配置与测试共用同一条错误路径。
        expected = {
            "start": "https://yhxt.swjtu.edu.cn/yethan/stu/webcourse/resource-learning/session/start",
            "heartbeat": "https://yhxt.swjtu.edu.cn/yethan/stu/webcourse/resource-learning/heartbeat",
            "finish": "https://yhxt.swjtu.edu.cn/yethan/stu/webcourse/resource-learning/session/finish",
        }
        self.assertEqual(request.url, expected[action])
        self.assertEqual(request.headers["Content-Type"], "application/json")
        self.assertEqual(request.headers["Referer"].partition("?")[0],
                         "https://yhxt.swjtu.edu.cn/study/webcourse/viewResource")
        payload = json.loads(request.body)["_j"]
        self.events.append(action)
        self.calls.append((action, payload))
        result = {"code": "00000"}
        if action == "start":
            result["data"] = {"sessionToken": "test-" + payload["resourceId"]}
        if action == self.reject:
            result = {"code": "failed", "message": "测试拒绝"}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(result).encode()
        return response

    def test_full_list_in_reverse_order(self):
        original = [r for r in app.list_by_lesson["data"] if r["resType"] == "视频"]
        videos = original[::-1]
        self.assertTrue(videos)

        def load(url, title):
            self.events.append("duration")
            return 2.2

        self.player.load.side_effect = load
        self.player.play.side_effect = lambda: self.events.append("play")
        self.player.sample.side_effect = [
            state for _ in videos for state in (
                {"position": 1, "ended": False, "paused": True, "window_focused": False},
                {"position": 2.1, "ended": False, "seeked": True},
                {"position": 2.2, "ended": True},
            )
        ]
        app.run_all(interval=0.5)
        self.assertEqual(app.video_resources(), original)
        self.assertEqual(
            [c.args[1] for c in self.player.load.call_args_list],
            [f"[{i}/{len(original)}] {v['resTitle']}" for i, v in enumerate(original, 1)][::-1],
        )
        self.assertEqual(
            self.events,
            ["duration", "start", "play", "heartbeat", "heartbeat", "heartbeat", "finish"] * len(videos),
        )
        self.assertEqual(len(self.calls), len(videos) * 5)
        self.assertEqual([c.args[0] for c in self.player.load.call_args_list],
                         [app.helper.video_url(r) for r in videos])
        for i, video in enumerate(videos):
            calls = self.calls[i * 5:(i + 1) * 5]
            self.assertEqual([a for a, _ in calls], ["start"] + ["heartbeat"] * 3 + ["finish"])
            start, first, second, last, finish = [data for _, data in calls]
            self.assertEqual(start["resourceId"], video["lessonResId"])
            self.assertEqual(start["durationSeconds"], 2)
            self.assertTrue(first["paused"])
            self.assertFalse(first["windowFocused"])
            self.assertTrue(second["seeked"])
            self.assertFalse(second["ended"])
            self.assertTrue(last["ended"])
            self.assertEqual(last["position"], start["durationSeconds"])
            self.assertEqual(finish["endReason"], "ended")
            for seq, (_, data) in enumerate(calls[1:], 1):
                self.assertEqual(data["sequence"], seq)
                self.assertEqual(data["sessionToken"], "test-" + video["lessonResId"])

    def test_random_intervals_include_request_time_and_end_early(self):
        self.use_single_video()
        clock = 0.0

        def sample(wait):
            nonlocal clock
            clock = min(clock + wait, 2.2)
            return {"position": clock, "ended": clock >= 2.2}

        def send(request, **kwargs):
            nonlocal clock
            response = self.respond(request, **kwargs)
            if request.url.endswith("/heartbeat"):
                clock += 0.1
            return response

        self.player.sample.side_effect = sample
        with patch.object(app.random, "randint", side_effect=[500, 750, 5000]) as draw, \
                patch.object(app.time, "monotonic", side_effect=lambda: clock), \
                patch.object(requests.Session, "send", side_effect=send), \
                self.assertLogs(app.log, level="INFO") as logs:
            app.run_all()
        self.assertEqual(draw.call_args_list, [call(500, 5000)] * 3)
        waits = [c.args[0] for c in self.player.sample.call_args_list]
        self.assertEqual(len(waits), 3)
        for wait, expected in zip(waits, (0.5, 0.65, 4.9)):
            self.assertAlmostEqual(wait, expected)
        self.assertIn("每次随机 500–5000 毫秒", "\n".join(logs.output))
        self.assertIn("目标间隔=5000ms 实际间隔=950ms", "\n".join(logs.output))
        self.assertTrue(self.calls[-2][1]["ended"])
        self.assertEqual(self.events, ["start", "heartbeat", "heartbeat", "heartbeat", "finish"])

    def test_explicit_interval_disables_random_draw(self):
        self.use_single_video()
        with patch.object(app.random, "randint") as draw, patch.object(app.random, "uniform") as custom, \
                patch.object(app.time, "monotonic", return_value=0):
            app.run_all(interval=0.8)
        draw.assert_not_called()
        custom.assert_not_called()
        self.player.sample.assert_called_once_with(0.8)

    def test_custom_interval_range_resampled_on_each_beat(self):
        self.use_single_video()
        self.player.sample.side_effect = [
            {"position": 0.25, "ended": False}, {"position": 1.0, "ended": False},
            {"position": 2.2, "ended": True},
        ]
        with patch.object(app, "configure_log"), patch.object(app.time, "monotonic", return_value=0), \
                patch.object(app.random, "uniform", side_effect=[0.25, 0.75, 3.5]) as draw, \
                self.assertLogs(app.log, level="INFO") as logs:
            self.assertEqual(app.main(["--run-all", "--interval-range", "0.25", "3.5"]), 0)
        self.assertEqual(draw.call_args_list, [call(0.25, 3.5)] * 3)
        self.assertEqual(self.player.sample.call_args_list, [call(0.25), call(0.75), call(3.5)])
        self.assertIn("每次随机 0.25–3.5 秒", "\n".join(logs.output))

    def test_custom_interval_range_for_paused_heartbeat(self):
        with patch.object(app, "configure_log"), patch.object(app.time, "monotonic", return_value=0), \
                patch.object(app.time, "sleep") as sleep, \
                patch.object(app.random, "uniform", side_effect=[1.2, 2.6]) as draw:
            self.assertEqual(app.main(["--heartbeat-test", "2", "--duration", "10",
                                       "--interval-range", "1", "3"]), 0)
        self.assertEqual(draw.call_args_list, [call(1, 3)] * 2)
        self.assertEqual(sleep.call_args_list, [call(1.2), call(2.6)])

    def test_equal_interval_range_uses_fixed_time(self):
        self.use_single_video()
        with patch.object(app, "configure_log"), patch.object(app.time, "monotonic", return_value=0), \
                patch.object(app.random, "uniform") as draw, self.assertLogs(app.log, level="INFO") as logs:
            self.assertEqual(app.main(["--audio-only", "--interval-range", "1.5", "1.5"]), 0)
        draw.assert_not_called()
        self.player.sample.assert_called_once_with(1.5)
        self.assertIn("固定 1.5 秒", "\n".join(logs.output))

    def test_interval_range_errors_before_login(self):
        for args in (
            ["--run-all", "--interval-range", "3", "1"],
            ["--run-all", "--interval-range", "0", "1"],
            ["--run-all", "--interval-range", "-1", "2"],
            ["--run-all", "--interval-range", "1", "inf"],
            ["--run-all", "--interval-range", "nan", "3"],
            ["--run-all", "--interval-range", "1"],
            ["--run-all", "--interval", "2", "--interval-range", "1", "3"],
            ["--list-only", "--interval-range", "1", "2"],
        ):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                app.main(args)
            self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.events, [])
        app.open_player.assert_not_called()

    def test_paused_heartbeat_cli_uses_last_video_without_media(self):
        last = app.video_resources()[-1]
        with patch.object(app, "configure_log"), patch.object(app.helper, "get_duration") as read, \
                patch.object(app.time, "sleep") as sleep, patch.object(app.time, "monotonic", return_value=0), \
                patch.object(app.random, "randint", side_effect=[500, 2750, 5000]) as draw:
            self.assertEqual(app.main(["--heartbeat-test", "--duration", "831.467"]), 0)
        read.assert_not_called()
        app.open_player.assert_not_called()
        self.assertEqual(draw.call_args_list, [call(500, 5000)] * 3)
        self.assertEqual(sleep.call_args_list, [call(0.5), call(2.75), call(5)])
        self.assertEqual(self.events, ["start", "heartbeat", "heartbeat", "heartbeat", "finish"])
        self.assertEqual(self.calls[0][1]["resourceId"], last["lessonResId"])
        self.assertEqual(self.calls[0][1]["durationSeconds"], 831)
        for seq, (_, hb) in enumerate(self.calls[1:-1], 1):
            self.assertEqual(hb["sequence"], seq)
            self.assertEqual(hb["position"], 0)
            self.assertTrue(hb["paused"])
            self.assertFalse(hb["ended"] or hb["pageVisible"] or hb["windowFocused"])
        self.assertEqual(self.calls[-1][1]["endReason"], "pagehide")

    def test_paused_heartbeat_cli_with_portal_and_metadata(self):
        video = app.video_resources()[0]
        self.player.portal_post.side_effect = [
            (200, b'{"code":"00000","data":{"sessionToken":"demo"}}'),
            (200, b'{"code":"00000"}'),
            (200, b'{"code":"00000"}'),
        ]
        with patch.object(app, "configure_log"), patch.object(app, "YTOKEN", ""), \
                patch.object(app.helper, "get_duration", return_value=4.1) as read, \
                patch.object(app.time, "sleep") as sleep, patch.object(app.time, "monotonic", return_value=0):
            result = app.main(["--heartbeat-test", "1", "--resource-id", video["lessonResId"], "--interval", "1"])
        self.assertEqual(result, 0)
        read.assert_called_once_with(app.helper.video_url(video))
        self.player.ensure_login.assert_called_once_with(app.ORIGIN)
        self.player.play.assert_not_called()
        self.player.load.assert_not_called()
        self.player.sample.assert_not_called()
        sleep.assert_called_once_with(1)
        calls = self.player.portal_post.call_args_list
        self.assertEqual([c.args[0].split("/")[-1] for c in calls], ["start", "heartbeat", "finish"])
        self.assertTrue(json.loads(calls[1].args[2])["_j"]["paused"])

    def test_paused_heartbeat_cli_reports_server_rejections(self):
        for action, expected, message in (
            ("start", ["start"], "start 失败"),
            ("heartbeat", ["start", "heartbeat"], "heartbeat 失败"),
            ("finish", ["start", "heartbeat", "heartbeat", "finish"], "关闭测试会话失败"),
        ):
            self.events.clear()
            self.reject = action
            with self.subTest(action=action), patch.object(app, "configure_log"), \
                    patch.object(app.time, "sleep"), self.assertLogs(app.log, level="ERROR") as logs:
                self.assertEqual(app.main(["--heartbeat-test", "2", "--duration", "5"]), 1)
                self.assertEqual(self.events, expected)
                self.assertIn(message, "\n".join(logs.output))

    def test_paused_heartbeat_cli_rejects_invalid_combinations(self):
        for args in (["0"], ["-1"], ["--list-only"], ["--run-all"], ["--interval", "nan"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                app.main(["--heartbeat-test", *args])
            self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.events, [])
        app.open_player.assert_not_called()

    def test_paused_heartbeat_invalid_resource_or_duration_before_login(self):
        with patch.object(app, "configure_log"), patch.object(app, "YTOKEN", ""), \
                patch.object(app.helper, "get_duration") as read:
            for args in (["--resource-id", "unknown"], ["--duration", "nan"], ["--duration", "0"]):
                with self.subTest(args=args):
                    self.assertEqual(app.main(["--heartbeat-test", *args]), 1)
            read.assert_not_called()
        app.open_player.assert_not_called()
        self.assertEqual(self.events, [])

    def test_no_play_waits_exact_media_duration_and_deducts_request_time(self):
        clock = 0.0
        sent = []

        def advance(delay):
            nonlocal clock
            clock += delay

        def send(request, **kwargs):
            if request.url.endswith("/heartbeat"):
                sent.append(clock)
                advance(0.1)
            return self.respond(request, **kwargs)

        with patch.object(app, "configure_log"), patch.object(app.helper, "get_duration") as read, \
                patch.object(app.time, "sleep", side_effect=advance), \
                patch.object(app.time, "monotonic", side_effect=lambda: clock), \
                patch.object(app.random, "randint", side_effect=[500, 750, 1000]), \
                patch.object(requests.Session, "send", side_effect=send):
            self.assertEqual(app.main(["--no-play", "--duration", "1.81"]), 0)
        self.assertEqual(sent, [0.5, 1.25, 1.81])
        self.assertEqual(self.events, ["start", "heartbeat", "heartbeat", "heartbeat", "finish"])
        self.assertEqual(self.calls[-1][1]["endReason"], "pagehide")
        self.assertTrue(all(p["position"] == 0 and p["paused"] and not p["ended"]
                            for action, p in self.calls if action == "heartbeat"))
        read.assert_not_called()
        app.open_player.assert_not_called()

    def test_no_play_full_list_in_reverse(self):
        videos = app.video_resources()[::-1]
        clock = 0.0

        def advance(delay):
            nonlocal clock
            clock += delay

        with patch.object(app, "configure_log"), patch.object(app.time, "sleep", side_effect=advance), \
                patch.object(app.time, "monotonic", side_effect=lambda: clock), \
                patch.object(app.helper, "get_duration", side_effect=[i % 2 + 1 for i in range(len(videos))]) as read:
            self.assertEqual(app.main(["--run-all", "--no-play", "--interval", "1"]), 0)
        self.assertEqual(read.call_args_list, [call(app.helper.video_url(r)) for r in videos])
        self.assertEqual([p["resourceId"] for a, p in self.calls if a == "start"],
                         [r["lessonResId"] for r in videos])
        expected = []
        for i in range(len(videos)):
            expected.extend(["start"] + ["heartbeat"] * (i % 2 + 1) + ["finish"])
        self.assertEqual(self.events, expected)
        app.open_player.assert_not_called()

    def test_no_play_rejected_close_stops_batch(self):
        self.reject = "finish"
        # 这些测试的模拟响应按每条资源一次心跳准备，固定间隔以排除随机分支。
        with patch.object(app, "configure_log"), patch.object(app.helper, "get_duration", return_value=0.01) as read, \
                patch.object(app.time, "sleep"), self.assertLogs(app.log, level="ERROR") as logs:
            self.assertEqual(app.main(["--run-all", "--no-play", "--interval", "1"]), 1)
        read.assert_called_once()
        self.assertEqual(self.events, ["start", "heartbeat", "finish"])
        self.assertIn("关闭测试会话失败", "\n".join(logs.output))

    def test_no_play_expired_credentials_retry_only_same_start(self):
        self.player.portal_post.side_effect = [
            (200, b'{"code":"00000","data":{"sessionToken":"demo"}}'),
            (200, b'{"code":"00000"}'),
            (200, b'{"code":"00000"}'),
        ]
        with patch.object(app, "configure_log"), patch.object(app.time, "sleep"), \
                patch.object(requests.Session, "send", return_value=video_response(401)) as send:
            self.assertEqual(app.main(["--no-play", "--duration", "0.01", "--interval", "1"]), 0)
        send.assert_called_once()
        app.open_player.assert_called_once()
        app.open_player.return_value.__exit__.assert_called_once()
        self.player.ensure_login.assert_called_once_with(app.ORIGIN, refresh=False)
        calls = self.player.portal_post.call_args_list
        self.assertEqual([c.args[0].split("/")[-1] for c in calls], ["start", "heartbeat", "finish"])
        self.assertEqual(json.loads(send.call_args.args[0].body)["_j"], json.loads(calls[0].args[2])["_j"])
        self.player.play.assert_not_called()

    def test_no_play_resolves_media_and_reuses_login(self):
        videos = app.video_resources()[-2:]
        url = app.ORIGIN + "/public/course/found.mp4"

        def find(media, resource):
            media.urls[resource["lessonResId"]] = url
            return url

        self.player.find_course_url.side_effect = find
        self.player.portal_post.side_effect = [
            (200, b'{"code":"00000","data":{"sessionToken":"demo"}}'),
            (200, b'{"code":"00000"}'),
            (200, b'{"code":"00000"}'),
        ] * 2
        with patch.dict(app.list_by_lesson, data=videos), patch.object(app, "configure_log"), \
                patch.object(app.time, "sleep"), \
                patch.object(app, "YTOKEN", ""), patch.object(app.helper, "get_duration", \
                    side_effect=[RuntimeError("404"), 0.01, 0.01]) as read:
            self.assertEqual(app.main(["--run-all", "--no-play", "--interval", "1"]), 0)
        self.assertEqual(read.call_args_list[1], call(url))
        self.assertEqual(app.saved_urls(), {videos[-1]["lessonResId"]: url})
        app.open_player.assert_called_once()
        self.assertEqual(self.player.ensure_login.call_count, 2)
        self.assertEqual(self.player.portal_post.call_count, 6)
        self.player.play.assert_not_called()
        self.player.load.assert_not_called()

    def test_audio_only_single_and_batch(self):
        videos = app.video_resources()[-2:]
        self.player.sample.side_effect = [
            {"position": 0.7, "paused": True, "ended": False},
            {"position": 2.2, "ended": True},
            {"position": 2.2, "ended": True},
            {"position": 2.2, "ended": True},
        ]
        with patch.dict(app.list_by_lesson, data=videos), patch.object(app, "configure_log"):
            self.assertEqual(app.main(["--audio-only", "--resource-id", videos[0]["lessonResId"]]), 0)
            self.assertEqual(app.main(["--audio-only", "--run-all"]), 0)
        self.assertEqual([c.kwargs["audio_only"] for c in app.open_player.call_args_list], [True, True])
        self.assertEqual([p["resourceId"] for a, p in self.calls if a == "start"],
                         [r["lessonResId"] for r in [videos[0], videos[1], videos[0]]])
        self.assertTrue(self.calls[1][1]["paused"])
        self.assertEqual(self.calls[1][1]["position"], 0.7)
        self.assertEqual([p["endReason"] for a, p in self.calls if a == "finish"], ["ended"] * 3)
        self.assertEqual(self.player.play.call_count, 3)

    def test_audio_only_uses_audio_element_including_local_fallback(self):
        page = Mock()
        page.is_closed.return_value = False
        player = app.VideoPlayer(page, audio_only=True)
        html = page.set_content.call_args.args[0]
        self.assertIn('<audio id="media"', html)
        self.assertNotIn("<video", html)
        with player.local_files() as directory:
            self.assertEqual((directory / "player.html").read_text(encoding="utf-8"), html)
        self.assertEqual(page.set_content.call_args, call(html))

    def test_play_mode_cli_conflicts(self):
        for args in (["--no-play", "--audio-only"], ["--no-play", "--heartbeat-test"],
                     ["--no-play", "--list-only"], ["--run-all", "--no-play", "--duration", "12"],
                     ["--audio-only", "--duration", "12"], ["--list-only", "--audio-only"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                app.main(args)
            self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.events, [])
        app.open_player.assert_not_called()

    def test_start_failure(self):
        self.reject = "start"
        with self.assertRaisesRegex(RuntimeError, "start 失败"):
            app.run_all()
        self.assertEqual([a for a, _ in self.calls], ["start"])
        self.player.play.assert_not_called()
        self.player.sample.assert_not_called()
        self.player.load.assert_called_once()

    def test_resume_90_reports_rejected_start_and_stops(self):
        self.player.load.return_value = 1074.518
        # 用户可能已经从列表中移除已完成的条目，独立构造当时的 91 条列表。
        template = app.video_resources()[0]
        videos = [{**template, "lessonResId": f"test-{i}"} for i in range(1, 92)]
        videos[89].update(lessonResId="75AF71D863F65C32", chapterId="6FB0E2F684A49316",
                          resTitle="中华体育精神（二）")
        rejected = video_response(200, "application/json", json.dumps({
            "code": "40001", "message": "错误信息: 请求参数错误",
        }).encode())

        def deny(request, **kwargs):
            self.respond(request, **kwargs)
            return rejected

        with patch.dict(app.list_by_lesson, data=videos), patch.object(app, "configure_log"), \
                patch.object(requests.Session, "send", side_effect=deny), \
                self.assertLogs(app.log, level="INFO") as logs:
            self.assertEqual(app.main(["--run-all", "--from-index", "90"]), 1)
        self.assertEqual(self.events, ["start"])
        self.assertEqual(self.calls[0][1]["resourceId"], "75AF71D863F65C32")
        self.assertEqual(self.calls[0][1]["chapterId"], "6FB0E2F684A49316")
        self.assertEqual(self.calls[0][1]["durationSeconds"], 1074)
        output = "\n".join(logs.output)
        for marker in ("[90/91]", "durationSeconds=1074", "业务码=40001", "请求参数错误"):
            self.assertIn(marker, output)
        self.assertNotIn("test-token", output)
        self.player.play.assert_not_called()

    def test_refresh_course_prefers_official_start_fields_and_continues(self):
        videos = app.video_resources()[-3:]
        current = videos[1]
        fresh = app.ORIGIN + "/public/course/fresh.mp4"
        app.remember_url(current["lessonResId"], app.ORIGIN + "/public/course/stale.mp4")

        def find(media, resource):
            self.assertEqual(resource["lessonResId"], current["lessonResId"])
            media.read_metadata({"data": [{**current, "playUrl": fresh,
                                          "resourceVersion": "2", "durationSeconds": 1075}]})
            return media.urls[current["lessonResId"]]

        self.player.find_course_url.side_effect = find
        self.player.load.side_effect = [1074.518, 123.36]
        self.player.sample.side_effect = [
            {"position": 1074.518, "ended": True}, {"position": 123.36, "ended": True},
        ]
        with patch.dict(app.list_by_lesson, data=videos), patch.object(app, "configure_log"):
            self.assertEqual(app.main(["--run-all", "--audio-only", "--from-id", current["lessonResId"],
                                       "--refresh-course"]), 0)
        self.player.find_course_url.assert_called_once()
        self.assertEqual(self.player.load.call_args_list[0].args[0], fresh)
        self.assertEqual(self.events, ["start", "heartbeat", "finish"] * 2)
        self.assertEqual(self.calls[0][1]["resourceId"], current["lessonResId"])
        self.assertEqual(self.calls[0][1]["durationSeconds"], 1075)
        self.assertEqual(self.calls[0][1]["resourceVersion"], 2)
        self.assertEqual(self.calls[3][1]["resourceId"], videos[0]["lessonResId"])
        self.assertEqual(self.calls[3][1]["resourceVersion"], 1)
        self.assertEqual(self.calls[3][1]["durationSeconds"], 123)

    def test_course_fields_require_matching_identity_and_duration(self):
        video = app.video_resources()[-2]
        media = app.CourseMedia(app.ORIGIN, [video])
        record = {**video, "durationSeconds": 123, "resourceVersion": 3}
        for key in ("lessonId", "chapterId", "lessonResId"):
            media.read_metadata({**record, key: "other"})
        media.read_metadata({**record, "resourceVersion": True, "durationSeconds": -2})
        self.assertEqual(media.start_fields, {})
        media.read_metadata(record)
        rid = video["lessonResId"]
        with self.assertRaisesRegex(ValueError, "时长.*不一致"):
            app.start(rid, 1074.518, playback_fields=media.start_fields[rid])
        self.assertEqual(self.events, [])

    def test_invalid_resume_index_stops_before_browser(self):
        with patch.object(app, "configure_log"):
            for index in ("0", str(len(app.video_resources()) + 1)):
                self.assertEqual(app.main(["--run-all", "--from-index", index]), 1)
            self.assertEqual(app.main(["--run-all", "--from-id", "removed"]), 1)
        app.open_player.assert_not_called()
        self.assertEqual(self.events, [])

    def test_rejected_start_uses_portal_and_retries_same_video_once(self):
        self.use_single_video()
        denied = video_response(200, "application/json", json.dumps({
            "code": "auth", "message": "未认证，请先登录",
        }).encode())
        self.player.portal_post.side_effect = [
            (200, b'{"code":"00000","data":{"sessionToken":"demo"}}'),
            (200, b'{"code":"00000"}'),
            (200, b'{"code":"00000"}'),
        ]
        with patch.object(requests.Session, "send", return_value=denied) as send:
            self.assertEqual(app.run_all(), 0)
        self.player.ensure_login.assert_called_once_with(app.ORIGIN, refresh=False)
        send.assert_called_once()
        self.player.load.assert_called_once()
        self.player.play.assert_called_once()
        calls = self.player.portal_post.call_args_list
        self.assertEqual([c.args[0].split("/")[-1] for c in calls], ["start", "heartbeat", "finish"])
        self.assertEqual(json.loads(send.call_args.args[0].body)["_j"], json.loads(calls[0].args[2])["_j"])

    def test_browser_rejected_twice_does_not_play_or_advance(self):
        self.player.portal_post.return_value = (401, b"")
        with patch.object(app, "YTOKEN", ""), patch.object(app, "ACCESS_TOKEN", ""):
            with self.assertRaises(app.LoginRequired):
                app.run_all()
        self.assertEqual(self.player.ensure_login.call_args_list, [call(app.ORIGIN), call(app.ORIGIN, refresh=True)])
        self.assertEqual(self.player.portal_post.call_count, 2)
        self.assertTrue(all(c.args[0].endswith("/session/start") for c in self.player.portal_post.call_args_list))
        self.player.load.assert_called_once()
        self.player.play.assert_not_called()
        self.player.sample.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_browser_login_reused_until_rejected(self):
        page, portal = Mock(), Mock()
        page.is_closed.return_value = portal.is_closed.return_value = False
        context = page.context
        context.pages = [page]
        context.cookies.return_value = []
        context.new_page.return_value = portal
        def sign_in(*args, **kwargs):
            context.pages = [page, portal]
            context.cookies.return_value = [
                {"name": "ytoken", "value": "browser-token"},
                {"name": "__access_token", "value": "browser-access"},
            ]
        portal.goto.side_effect = sign_in
        portal.close.side_effect = lambda: context.pages.remove(portal)
        player = app.VideoPlayer(page)
        player.ensure_login(app.ORIGIN)
        player.ensure_login(app.ORIGIN)
        context.new_page.assert_called_once()
        portal.close.assert_not_called()
        response = context.request.post.return_value
        response.status = 200
        response.body.return_value = b'{"code":"00000"}'
        url = app.BASE_URL + app.ENDPOINTS["start"]
        self.assertEqual(player.portal_post(url, {}, b"{}"), (200, b'{"code":"00000"}'))
        context.request.post.assert_called_once_with(
            url, data=b"{}", headers={"ytoken": "browser-token"}, max_redirects=0, timeout=15000,
        )
        response.dispose.assert_called_once()
        player.play()
        portal.close.assert_called_once()
        page.bring_to_front.assert_called_once()
        page.locator.assert_called_once_with("#begin-video")
        page.locator.return_value.click.assert_called_once()
        with self.assertRaises(ValueError):
            player.portal_post("https://example.org/session/start", {}, b"{}")
        context.request.post.assert_called_once()
        self.assertNotIn("browser-token", self.output.getvalue())
        self.assertNotIn("browser-access", self.output.getvalue())

    def login_window(self):
        page, portal = Mock(), Mock()
        page.is_closed.return_value = portal.is_closed.return_value = False
        page.context.pages = [page]
        page.context.new_page.return_value = portal
        portal.goto.side_effect = lambda *a, **kw: page.context.pages.append(portal)
        portal.url = app.ORIGIN + "/"
        portal.evaluate.return_value = False
        return app.VideoPlayer(page), page, portal

    def test_partial_login_uses_portal_cookies_for_real_server_check(self):
        player, page, portal = self.login_window()
        page.context.cookies.side_effect = [[], *[[{"name": "__access_token", "value": "demo"}]] * 3]
        with patch("video_player.time.monotonic", side_effect=[0, 1, 4.5]):
            player.ensure_login(app.ORIGIN)
        page.wait_for_timeout.assert_called_once()
        portal.close.assert_not_called()
        response = page.context.request.post.return_value
        response.status = 401
        response.body.return_value = b""
        url = app.BASE_URL + app.ENDPOINTS["start"]
        self.assertEqual(player.portal_post(url, {}, b"{}"), (401, b""))
        self.assertEqual(page.context.request.post.call_args.kwargs["headers"], {})

    def test_study_link_and_two_phase_sign_in(self):
        player, page, portal = self.login_window()
        access = {"name": "__access_token", "value": "demo"}
        portal.evaluate.return_value = True
        page.context.cookies.side_effect = [[], [access], [access, {"name": "ytoken", "value": "web"}]]
        player.ensure_login(app.ORIGIN)
        portal.evaluate.assert_called_once()
        page.wait_for_timeout.assert_called_once()

    def test_refresh_can_change_only_the_portal_session(self):
        player, page, _ = self.login_window()
        same = {"name": "ytoken", "value": "same"}
        page.context.cookies.side_effect = [
            [same, {"name": "__access_token", "value": value}] for value in ("old", "new")
        ]
        player.ensure_login(app.ORIGIN, refresh=True)
        page.wait_for_timeout.assert_not_called()

    def test_manual_continue_still_requires_server_confirmation(self):
        player, page, _ = self.login_window()
        page.context.cookies.return_value = []
        page.evaluate.side_effect = lambda script, arg: ".disabled" in script
        player.ensure_login(app.ORIGIN)
        page.wait_for_timeout.assert_not_called()
        page.context.request.post.return_value.status = 401
        page.context.request.post.return_value.body.return_value = b""
        with app.LessonClient(player) as client:
            client.use_portal = True
            with self.assertRaises(app.LoginRequired):
                app.post("start", {}, client)
        page.locator.assert_not_called()

    def test_login_timeout_produces_wait_diagnostics(self):
        player, page, _ = self.login_window()
        page.context.cookies.return_value = []
        with self.assertLogs(app.log, level="INFO") as logs, \
                patch("video_player.time.monotonic", side_effect=[0, 0, 15, 300]), \
                self.assertRaisesRegex(RuntimeError, "等待登录超过"):
            player.ensure_login(app.ORIGIN)
        self.assertIn("已等待 15 秒", "\n".join(logs.output))

    def test_console_and_file_logs_redact_sensitive_data(self):
        path = self.urls_file.with_name("logs") / "test.log"
        old_handlers, old_level = app.log.handlers[:], app.log.level
        app.log.handlers.clear()
        try:
            playback_log.configure_log(path)
            app.log.info("[登录] 测试 https://example.org/course?signature=private-signature")
            app.log.warning("Cookie: secret-cookie")
            app.log.error('{"sessionToken":"secret-session"}')
            app.log.error("Authorization: Bearer secret-auth")
            self.use_single_video()
            app.run_all()
            contents = path.read_text(encoding="utf-8")
            self.assertEqual(self.output.getvalue(), contents)
            self.assertRegex(contents, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\]")
            for marker in ("[duration]", "[start]", "[heartbeat #1]", "[finish #2]"):
                self.assertIn(marker, contents)
            for secret in ("private-signature", "secret-cookie", "secret-session", "secret-auth", "test-token"):
                self.assertNotIn(secret, contents)
        finally:
            for handler in app.log.handlers[:]:
                handler.close()
            app.log.handlers[:] = old_handlers
            app.log.setLevel(old_level)

    def test_cancel_portal_login_before_start(self):
        page = Mock()
        page.is_closed.return_value = False
        page.context.pages = [page]
        page.context.cookies.return_value = []
        player = app.VideoPlayer(page)
        self.player.ensure_login.side_effect = player.ensure_login
        with patch.object(app, "YTOKEN", ""), self.assertRaises(app.PlayerClosed):
            app.run_all()
        self.player.portal_post.assert_not_called()
        self.player.play.assert_not_called()
        self.player.load.assert_called_once()
        self.assertFalse(self.calls)

    def test_heartbeat_failure(self):
        self.reject = "heartbeat"
        with self.assertRaisesRegex(RuntimeError, "heartbeat 失败"):
            app.run_all()
        self.assertEqual(self.events, ["start", "heartbeat"])
        self.player.play.assert_called_once()

    def test_portal_heartbeat_timeout_preserves_confirmed_progress_without_secrets(self):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        page = Mock()
        page.context.cookies.return_value = [{"name": "ytoken", "value": "browser-secret"}]
        self.player.portal_post.side_effect = app.VideoPlayer(page).portal_post
        self.player.load.return_value = 1128.449
        self.player.sample.side_effect = [
            {"position": pos, "ended": False} for pos in [*range(1, 13), 120.3, 129.1]
        ]
        started, accepted = Mock(status=200), Mock(status=200)
        started.body.return_value = b'{"code":"00000","data":{"sessionToken":"private-session"}}'
        accepted.body.return_value = b'{"code":"00000"}'
        send = page.context.request.post
        send.side_effect = [started] + [accepted] * 13 + [
            PlaywrightTimeout("APIRequestContext.post: timeout\nCall log:\n"
                              "ytoken: browser-secret\ncookie: secret-cookie")
        ]
        path = self.urls_file.with_name("timeout.log")
        old_handlers, old_level = app.log.handlers[:], app.log.level
        app.log.handlers.clear()
        try:
            with patch.object(app, "YTOKEN", ""):
                self.assertEqual(app.main(["--run-all", "--log-file", str(path)]), 1)
            contents = path.read_text(encoding="utf-8")
            self.assertEqual(self.output.getvalue(), contents)
            for marker in ("heartbeat #14", "请求超时", "最后确认的心跳 #13", "120.3/1128.0s", "未发送 finish"):
                self.assertIn(marker, contents)
            for marker in ("browser-secret", "secret-cookie", "private-session", "Call log:", "Traceback"):
                self.assertNotIn(marker, contents)
        finally:
            for handler in app.log.handlers[:]:
                handler.close()
            app.log.handlers[:] = old_handlers
            app.log.setLevel(old_level)
        self.assertEqual([c.args[0].split("/")[-1] for c in send.call_args_list],
                         ["start"] + ["heartbeat"] * 14)
        self.assertEqual(send.call_args_list[0].kwargs["timeout"], 15000)
        self.assertEqual(send.call_args_list[-1].kwargs["timeout"], 30000)
        self.player.load.assert_called_once()

    def test_portal_reset_does_not_count_heartbeat_wait_as_request_time(self):
        from playwright.sync_api import Error

        page = Mock()
        page.context.cookies.return_value = []
        self.player.portal_post.side_effect = app.VideoPlayer(page).portal_post
        self.player.load.return_value = 1128.449
        clock = 0.0
        positions = iter([*range(1, 47), 475.0, 486.0])

        def sample(wait):
            nonlocal clock
            clock += wait
            return {"position": next(positions), "ended": False}

        def respond_or_reset(*args, **kwargs):
            nonlocal clock
            response = next(responses, None)
            if response is not None:
                return response
            clock += 20
            raise Error("APIRequestContext.post: read ECONNRESET private-value\nCall log:\nCookie: secret-value")

        self.player.sample.side_effect = sample
        started, accepted = Mock(status=200), Mock(status=200)
        started.body.return_value = b'{"code":"00000","data":{"sessionToken":"private-session"}}'
        accepted.body.return_value = b'{"code":"00000"}'
        send = page.context.request.post
        responses = iter([started] + [accepted] * 47)
        send.side_effect = respond_or_reset
        with patch.object(app, "YTOKEN", ""), patch.object(app, "configure_log"), \
                patch.object(app.time, "monotonic", side_effect=lambda: clock), \
                self.assertLogs(app.log, level="WARNING") as logs:
            self.assertEqual(app.main(["--run-all", "--interval", "11"]), 1)
        output = "\n".join(logs.output)
        for expected in ("heartbeat #48", "ECONNRESET", "发送请求或等待响应", "耗时 20.00 秒",
                         "最后确认的心跳 #47", "475.0/1128.0s", "未发送 finish"):
            self.assertIn(expected, output)
        for private in ("private-value", "secret-value", "private-session", "Call log", "请求超时"):
            self.assertNotIn(private, output)
        self.assertEqual([c.args[0].split("/")[-1] for c in send.call_args_list], ["start"] + ["heartbeat"] * 48)
        self.player.load.assert_called_once()

    def test_portal_dispose_failure_preserves_status_and_body(self):
        from playwright.sync_api import Error

        page = Mock()
        page.context.cookies.return_value = []
        response = page.context.request.post.return_value
        response.status = 200
        response.body.return_value = b'{"code":"00000"}'
        response.dispose.side_effect = Error("APIResponse.dispose: context disposed\nCookie: private-cookie")
        player = app.VideoPlayer(page)
        with self.assertLogs(app.log, level="WARNING") as logs:
            result = player.portal_post(app.BASE_URL + app.ENDPOINTS["heartbeat"], {}, b"{}")
        self.assertEqual(result, (200, b'{"code":"00000"}'))
        self.assertIn("释放浏览器响应失败", logs.output[0])
        self.assertNotIn("private-cookie", logs.output[0])
        response.dispose.assert_called_once()

    def test_portal_read_failure_preserves_original_cause_during_cleanup(self):
        from playwright.sync_api import Error

        page = Mock()
        page.context.cookies.return_value = []
        response = page.context.request.post.return_value
        response.status = 502
        response.body.side_effect = Error("APIResponse.body: socket hang up\nAuthorization: private-header")
        response.dispose.side_effect = Error("unknown failure private-key")
        with self.assertLogs(app.log, level="WARNING") as logs, \
                self.assertRaises(app.PortalRequestError) as caught:
            app.VideoPlayer(page).portal_post(app.BASE_URL + app.ENDPOINTS["heartbeat"], {}, b"{}")
        self.assertIn("读取响应内容", str(caught.exception))
        self.assertIn("HTTP 502", str(caught.exception))
        self.assertIn("网络连接意外断开", str(caught.exception))
        self.assertNotIn("private", str(caught.exception) + logs.output[0])

    def test_portal_cookie_read_error_never_sends_request(self):
        from playwright.sync_api import Error

        page = Mock()
        page.context.cookies.side_effect = Error("Unknown private-value\nCall log:\nCookie: ECONNRESET")
        with self.assertRaises(app.PortalRequestError) as caught:
            app.VideoPlayer(page).portal_post(app.BASE_URL + app.ENDPOINTS["heartbeat"], {}, b"{}")
        page.context.request.post.assert_not_called()
        self.assertIn("读取登录状态", str(caught.exception))
        self.assertIn("尚未发出请求", str(caught.exception))
        self.assertNotIn("private-value", str(caught.exception))
        self.assertNotIn("ECONNRESET", str(caught.exception))

    def test_timeout_during_last_heartbeat_does_not_confirm_or_finish(self):
        def send(request, **kwargs):
            if request.url.endswith("/heartbeat"):
                self.assertEqual(kwargs["timeout"], 30)
                raise requests.ReadTimeout("Cookie: private-value")
            return self.respond(request, **kwargs)

        with patch.object(requests.Session, "send", side_effect=send) as calls, \
                self.assertRaisesRegex(RuntimeError, "heartbeat #1.*请求超时") as caught:
            app.run_all()
        self.assertNotIn("private-value", str(caught.exception))
        self.assertEqual([c.args[0].url.split("/")[-1] for c in calls.call_args_list], ["start", "heartbeat"])
        self.player.load.assert_called_once()

    def test_finish_timeout_is_not_retried(self):
        def send(request, **kwargs):
            if request.url.endswith("/finish"):
                self.assertEqual(kwargs["timeout"], 15)
                raise requests.ReadTimeout()
            return self.respond(request, **kwargs)

        with patch.object(requests.Session, "send", side_effect=send) as calls, \
                self.assertRaisesRegex(RuntimeError, "finish #2.*请求超时"):
            app.run_all()
        self.assertEqual([c.args[0].url.split("/")[-1] for c in calls.call_args_list],
                         ["start", "heartbeat", "finish"])
        self.player.load.assert_called_once()

    def test_finish_failure_stops_playlist(self):
        self.reject = "finish"
        with self.assertRaisesRegex(RuntimeError, "finish 失败"):
            app.run_all()
        self.assertEqual([a for a, _ in self.calls], ["start", "heartbeat", "finish"])
        self.player.play.assert_called_once()
        self.player.load.assert_called_once()

    def test_player_closed(self):
        self.player.sample.side_effect = app.PlayerClosed()
        with self.assertRaises(app.PlayerClosed):
            app.run_all()
        self.assertEqual(self.events, ["start"])
        self.player.play.assert_called_once()

    def use_single_video(self):
        first = app.video_resources()[0]
        self.enterContext(patch.dict(app.list_by_lesson, data=[first]))
        page = Mock()
        page.is_closed.return_value = False
        self.player.local_files.side_effect = app.VideoPlayer(page).local_files

    def test_remote_failed_local_mp4_works(self):
        self.use_single_video()
        self.player.load.side_effect = [app.MediaLoadError("网络错误"), 2.2]
        with patch.object(requests, "get", return_value=video_response()) as get, \
                patch.object(app, "convert_to_webm") as convert:
            app.run_all()
        get.assert_called_once()
        convert.assert_not_called()
        self.assertTrue(self.player.load.call_args.args[0].endswith("/video.mp4"))
        self.assertEqual([a for a, _ in self.calls], ["start", "heartbeat", "finish"])

    def test_local_mp4_failed_webm_works(self):
        self.use_single_video()
        self.player.load.side_effect = [
            app.MediaLoadError("网络错误"), app.MediaLoadError("解码失败"), 2.2,
        ]
        with patch.object(requests, "get", return_value=video_response()), \
                patch.object(app, "convert_to_webm", side_effect=lambda p: p.with_suffix(".webm")) as convert:
            app.run_all()
        source = convert.call_args.args[0]
        self.assertFalse(source.parent.exists())
        self.assertEqual(self.player.load.call_args.args[0], source.with_suffix(".webm").as_uri())
        self.assertEqual([a for a, _ in self.calls], ["start", "heartbeat", "finish"])

    def test_login_retry_stays_on_course_url(self):
        self.use_single_video()
        self.player.load.side_effect = [app.MediaLoadError("HTTP 403"), 2.2]
        with patch.object(requests, "get", side_effect=[video_response(403), video_response()]) as get:
            app.run_all()
        original, retry = get.call_args_list
        self.assertNotIn("cookies", original.kwargs)
        self.assertEqual(original.args[0], retry.args[0])
        self.assertFalse(retry.kwargs["allow_redirects"])
        self.assertEqual(retry.kwargs["cookies"]["ytoken"], "test-token")
        self.assertEqual([a for a, _ in self.calls], ["start", "heartbeat", "finish"])

    def test_bad_responses_never_start(self):
        self.use_single_video()
        self.player.load.side_effect = app.MediaLoadError("媒体源不可用")
        partial = video_response(206)
        partial.headers["Content-Range"] = "bytes 0-11/100"
        for response, reason in [
            (video_response(200, "text/html", b"<html>login"), "text/html"),
            (partial, "部分视频"),
        ]:
            with self.subTest(reason=reason), patch.object(requests, "get", return_value=response):
                with self.assertRaisesRegex(RuntimeError, reason):
                    app.run_all()
                self.assertEqual(self.calls, [])

    def test_missing_duration_stops_before_start_and_before_next_video(self):
        page = Mock()
        page.is_closed.return_value = False
        self.player.local_files.side_effect = app.VideoPlayer(page).local_files
        videos = app.video_resources()[:2]
        self.player.load.side_effect = [app.MediaLoadError("net::ERR_BLOCKED_BY_ORB"), 2.2]
        self.player.find_course_url.return_value = None
        with patch.dict(app.list_by_lesson, data=videos), \
                patch.object(requests, "get", return_value=video_response(404, "text/html")) as get:
            with self.assertRaisesRegex(RuntimeError, "404.*无法获取时长"):
                app.run_all()
        get.assert_called_once()
        self.assertNotIn("cookies", get.call_args.kwargs)
        self.assertEqual(self.calls, [])
        self.player.load.assert_called_once()
        self.player.play.assert_not_called()

    def test_404_recovers_same_task_then_uses_next_link_from_course(self):
        original = app.video_resources()[:2]
        videos = original[::-1]
        page = Mock()
        page.is_closed.return_value = False
        self.player.local_files.side_effect = app.VideoPlayer(page).local_files
        self.player.load.side_effect = [app.MediaLoadError("net::ERR_BLOCKED_BY_ORB"), 2.2, 4.5]
        first_url = app.ORIGIN + "/public/course/20260901/other-name.mp4"
        second_url = app.ORIGIN + "/public/course/20260924/second.mp4?sig=temporary"

        def lookup(media, resource):
            self.assertEqual(resource, videos[0])
            self.assertEqual(self.calls, [])
            response = Mock(status=200, url=app.ORIGIN + "/yethan/lesson/resources",
                            headers={"content-type": "application/json;charset=utf-8"})
            response.json.return_value = {"data": [
                {"lessonResId": videos[1]["lessonResId"], "playUrl": second_url},
                {"fileId": videos[0]["fileId"], "fileUrl": first_url},
            ]}
            media.observe(response)
            return media.urls[resource["lessonResId"]]

        self.player.find_course_url.side_effect = lookup
        with patch.dict(app.list_by_lesson, data=original), patch.object(requests, "get", return_value=video_response(404)):
            self.assertEqual(app.run_all(), 0)
        self.player.find_course_url.assert_called_once()
        self.assertEqual([c.args[0] for c in self.player.load.call_args_list],
                         [app.helper.video_url(videos[0]), first_url, second_url])
        self.assertEqual(self.events, ["start", "heartbeat", "finish"] * 2)
        self.assertEqual([p["resourceId"] for a, p in self.calls if a == "start"],
                         [r["lessonResId"] for r in videos])
        self.assertEqual(app.saved_urls(), {videos[0]["lessonResId"]: first_url})
        self.assertNotIn("temporary", self.output.getvalue())

    def test_404_recovery_also_missing_does_not_start_or_cache(self):
        self.use_single_video()
        self.player.load.side_effect = app.MediaLoadError("媒体源不可用")
        self.player.find_course_url.return_value = app.ORIGIN + "/public/course/failed.mp4"
        with patch.object(requests, "get", side_effect=[video_response(404), video_response(404)]):
            with self.assertRaisesRegex(RuntimeError, "官网地址仍返回"):
                app.run_all()
        self.assertFalse(self.urls_file.exists())
        self.assertEqual(self.calls, [])
        self.player.find_course_url.assert_called_once()

    def test_portal_response_matches_only_full_file_size(self):
        first, second = app.video_resources()[:2]
        media = app.CourseMedia(app.ORIGIN, [first, second])
        url = app.ORIGIN + "/public/course/different-id.mp4"
        response = Mock(status=206, url=url, headers={
            "content-type": "video/mp4",
            "content-length": str(first["fileSize"]),
            "content-range": f'bytes 0-{first["fileSize"] - 1}/{second["fileSize"]}',
        })
        media.observe(response)
        self.assertEqual(media.urls, {second["lessonResId"]: url})
        response.body.assert_not_called()
        response.json.assert_not_called()

    def capture_window(self):
        page = Mock()
        page.context.pages = [page]
        player = app.VideoPlayer(page)
        app.open_player.return_value.__enter__.return_value = player
        return page

    def test_sync_urls_caches_each_click_before_next_tab(self):
        videos = app.video_resources()
        page = self.capture_window()
        tab = Mock()
        expected = {}

        def click(_ms):
            observe = page.context.on.call_args.args[1]
            for i, video in enumerate(videos):
                url = f"{app.ORIGIN}/public/course/actual-{i}.mp4"
                response = Mock(status=206, url=url, headers={
                    "content-type": "video/mp4", "content-length": "32",
                    "content-range": f"bytes 0-31/{video['fileSize']}",
                })
                observe(response)
                observe(response)
                response.body.assert_not_called()
                expected[video["lessonResId"]] = url
                self.assertEqual(app.saved_urls(), expected)
            page.context.pages = [tab]  # 关闭登录页后仍监听新标签页。

        def finish(_ms):
            page.context.pages = []

        page.wait_for_timeout.side_effect = click
        tab.wait_for_timeout.side_effect = finish
        with patch.object(app, "configure_log"), patch.object(app, "remember_url", wraps=app.remember_url) as save:
            self.assertEqual(app.main(["--cache-urls"]), 0)
        self.assertEqual(save.call_count, len(videos))
        page.context.remove_listener.assert_called_once_with(*page.context.on.call_args.args)
        page.context.new_page.assert_not_called()
        page.context.route.assert_not_called()
        page.context.request.post.assert_not_called()
        tab.wait_for_timeout.assert_called_once()
        self.assertEqual(self.calls, [])

    def test_sync_urls_immediate_write_and_interrupt(self):
        first, second = app.video_resources()[:2]
        old = app.ORIGIN + "/public/course/old.mp4"
        app.remember_url(first["lessonResId"], old)
        page = self.capture_window()
        url = app.ORIGIN + "/public/course/new.mp4"

        def click(_ms):
            observe = page.context.on.call_args.args[1]
            response = Mock(status=200, url=app.ORIGIN + "/yethan/lesson/resources",
                            headers={"content-type": "application/json"})
            response.json.return_value = {"data": [
                {"lessonResId": second["lessonResId"], "fileInfo": {"path": url}},
                {"lessonResId": first["lessonResId"], "fileUrl": "/public/course/token.mp4?sig=secret"},
            ]}
            observe(response)
            self.assertEqual(app.saved_urls(), {first["lessonResId"]: old, second["lessonResId"]: url})
            raise KeyboardInterrupt()

        page.wait_for_timeout.side_effect = click
        with patch.object(app, "configure_log"), self.assertLogs(app.log, level="INFO") as logs:
            self.assertEqual(app.main(["--sync-urls"]), 0)
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertNotIn("secret", self.urls_file.read_text())
        page.context.remove_listener.assert_called_once()

    def test_sync_urls_replaces_stale_url_and_ignores_unmatched_files(self):
        first, second = app.video_resources()[:2]
        old = app.ORIGIN + "/public/course/old.mp4"
        app.remember_url(first["lessonResId"], old)
        page = self.capture_window()
        new = app.ORIGIN + "/public/course/refreshed.mp4"

        def click(_ms):
            observe = page.context.on.call_args.args[1]
            for url, size in (
                (app.ORIGIN + "/private/course/skip.mp4", second["fileSize"]),
                (app.ORIGIN + "/public/course/skip.mp4?sig=private", second["fileSize"]),
                ("https://example.org/public/course/skip.mp4", second["fileSize"]),
                (app.ORIGIN + "/public/course/unknown.mp4", 4),
                (new, first["fileSize"]),
            ):
                observe(Mock(status=200, url=url, headers={"content-type": "video/mp4", "content-length": str(size)}))
            page.context.pages = []

        page.wait_for_timeout.side_effect = click
        with patch.object(app, "configure_log"):
            self.assertEqual(app.main(["--sync-urls"]), 0)
        self.assertEqual(app.saved_urls(), {first["lessonResId"]: new})
        self.assertEqual(self.calls, [])

    def test_sync_urls_write_error_is_reported(self):
        page = self.capture_window()
        first = app.video_resources()[0]

        def click(_ms):
            observe = page.context.on.call_args.args[1]
            observe(Mock(status=200, url=app.ORIGIN + "/public/course/test.mp4",
                         headers={"content-type": "video/mp4", "content-length": str(first["fileSize"])}))
            page.context.pages = []

        page.wait_for_timeout.side_effect = click
        with patch.object(app, "configure_log"), patch.object(app, "remember_url", side_effect=OSError("无法写入")), \
                self.assertLogs(app.log, level="ERROR") as logs:
            self.assertEqual(app.main(["--sync-urls"]), 1)
        self.assertIn("无法写入", "\n".join(logs.output))
        self.assertFalse(self.urls_file.exists())

    def test_sync_urls_is_a_separate_command(self):
        for args in (["--run-all"], ["--no-play"], ["--audio-only"], ["--heartbeat-test"], ["--interval", "2"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                app.main(["--sync-urls", *args])
            self.assertEqual(exc.exception.code, 2)
        app.open_player.assert_not_called()

    def test_media_lookup_does_not_read_session_responses(self):
        media = app.CourseMedia(app.ORIGIN, app.video_resources())
        for path in app.ENDPOINTS.values():
            response = Mock(status=200, url=app.BASE_URL + path,
                            headers={"content-type": "application/json"})
            media.observe(response)
            response.json.assert_not_called()
        self.assertEqual(media.urls, {})

    def test_unrelated_or_ambiguous_responses_are_ignored(self):
        first, second = app.video_resources()[:2]
        media = app.CourseMedia(app.ORIGIN, [first, {**second, "fileSize": first["fileSize"]}])
        url = app.ORIGIN + "/public/course/unknown.mp4"
        headers = {"content-type": "video/mp4", "content-length": str(first["fileSize"])}
        media.observe(Mock(status=200, url=url, headers=headers))
        media.observe(Mock(status=404, url=app.helper.video_url(first), headers=headers))
        media.observe(Mock(status=200, url=app.helper.video_url(first).replace(app.ORIGIN, "https://example.org"),
                           headers=headers))
        media.read_metadata({"lessonResId": first["lessonResId"], "fileId": second["fileId"], "fileUrl": url})
        self.assertEqual(media.urls, {})

    def test_invalid_duration_no_sessions(self):
        for duration in (0, -1, float("inf"), float("nan")):
            self.player.load.return_value = duration
            with self.subTest(duration=duration), self.assertRaisesRegex(ValueError, "时长无效"):
                app.run_all()
        self.assertEqual(self.calls, [])
        self.player.play.assert_not_called()

    def test_start_http_404_still_stops_batch(self):
        with patch.object(requests.Session, "send", return_value=video_response(404)):
            with self.assertRaisesRegex(RuntimeError, "start 请求失败，HTTP 404"):
                app.run_all()
        self.player.load.assert_called_once()
        self.player.play.assert_not_called()
        self.player.sample.assert_not_called()

    def test_video_url_overrides_by_id(self):
        first, second = app.video_resources()[:2]
        path = "/public/course/20260901/actual.mp4?test=secret"
        self.urls_file.write_text(json.dumps({first["lessonResId"]: path}), encoding="utf-8")
        with patch.dict(app.list_by_lesson, data=[first, second]):
            videos = app.video_resources()
            self.assertEqual(app.helper.video_url(videos[0]), app.ORIGIN + path)
            self.assertEqual(app.helper.video_url(videos[1]), app.helper.video_url(second))
            self.assertNotIn("videoUrl", first)
            self.assertEqual(app.read_videos(list_only=True), 0)
            self.assertNotIn("secret", self.output.getvalue())
        self.assertEqual(app.helper.video_url({"playUrl": app.ORIGIN + path}), app.ORIGIN + path)

    def test_missing_browser_error_message(self):
        page = Mock()
        player = app.VideoPlayer(page)

        def fail(script, arg):
            response = Mock(status=403, headers={"content-type": "text/html"})
            response.request.resource_type = "media"
            player._response(response)
            return {"code": 4, "reason": "媒体源不可用", "detail": ""}

        page.evaluate.side_effect = fail
        with self.assertRaisesRegex(app.MediaLoadError, "MediaError 4.*HTTP 403.*text/html"):
            player.load("https://example.invalid/video.mp4", "测试")


if __name__ == "__main__":
    unittest.main()
