"""从学校课程页正常返回的课程数据中识别本课视频。"""

import re
from collections import Counter
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit


def course_mp4(origin: str, value) -> str | None:
    """只接受学校站内的媒体地址，不解析登录参数或猜测文件名。"""
    if not isinstance(value, str) or not value.startswith(("/", "https://", "public/")):
        return None
    if "\\" in value or any(ch.isspace() for ch in value):
        return None
    try:
        url = urljoin(origin + "/", value)
        parts = urlsplit(url)
    except ValueError:
        return None
    if not url.startswith(origin + "/") or not parts.path.lower().endswith(".mp4"):
        return None
    return url.partition("#")[0]


class CourseMedia:
    def __init__(self, origin: str, resources: list[dict]):
        self.origin = origin
        self.urls = {}
        self.resources = {r["lessonResId"]: r for r in resources}
        self.start_fields: dict[str, dict[str, int]] = {}
        self.ids = {r["lessonResId"] for r in resources}
        sizes = Counter(r.get("fileSize") for r in resources)
        self.by_size = {
            r["fileSize"]: r["lessonResId"] for r in resources
            if r.get("fileSize") and sizes[r["fileSize"]] == 1
        }
        files = Counter(r.get("fileId") for r in resources)
        self.by_file = {r["fileId"]: r["lessonResId"] for r in resources
                        if r.get("fileId") and files[r["fileId"]] == 1}

    def read_metadata(self, data, parent_id=None):
        """仅把明确归属于该资源的文件字段与地址配对。"""
        if isinstance(data, list):
            for item in data:
                self.read_metadata(item)
            return
        if not isinstance(data, dict):
            return
        matches = {
            data[key] for key in ("lessonResId", "resourceId", "resId")
            if isinstance(data.get(key), str) and data[key] in self.ids
        }
        if parent_id:
            matches.add(parent_id)
        file_id = data.get("fileId")
        if isinstance(file_id, str) and file_id in self.by_file:
            matches.add(self.by_file[file_id])
        size = str(data.get("fileSize", ""))
        if size.isdecimal() and len(size) <= 18 and int(size) in self.by_size:
            matches.add(self.by_size[int(size)])
        resource_id = None
        if len(matches) == 1:
            resource_id = matches.pop()
            # 只有官网明确标识的同一课、同一章、同一资源才能更新会话信息。
            # 文件名或大小匹配只能用于找视频地址。
            local = self.resources[resource_id]
            if any(data.get(k) and data[k] != local.get(k) for k in ("lessonId", "chapterId")):
                return
            if data.get("lessonResId") and data["lessonResId"] != resource_id:
                return
            if (data.get("lessonResId", data.get("resourceId")) == resource_id
                    and data.get("lessonId") == local.get("lessonId") and local.get("lessonId")
                    and data.get("chapterId") == local.get("chapterId") and local.get("chapterId")):
                fields = {}
                for key in ("resourceVersion", "durationSeconds"):
                    value = data.get(key)
                    if isinstance(value, str) and value.isdecimal() and len(value) <= 10:
                        value = int(value)
                    if type(value) is int and value > 0:
                        fields[key] = value
                if fields:
                    self.start_fields.setdefault(resource_id, {}).update(fields)
            for key in ("playUrl", "videoUrl", "fileUrl", "resourceUrl", "filePath", "url", "path", "src"):
                url = course_mp4(self.origin, data.get(key))
                if url:
                    self.urls.setdefault(resource_id, url)
                    break
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                nested = key in ("file", "fileInfo", "video", "videoInfo", "media", "fileData")
                self.read_metadata(value, resource_id if nested else None)

    def match_file(self, url: str, status: int, headers) -> str | None:
        """用 MP4 完整文件大小或文件 ID 核对资源，排除身份冲突。"""
        if status == 206:
            match = re.fullmatch(r"bytes \d+-\d+/(\d+)", headers.get("content-range", ""), re.I)
            total = match.group(1) if match else ""
        else:
            total = headers.get("content-length", "")
        file_match = self.by_file.get(PurePosixPath(urlsplit(url).path).stem)
        size_match = self.by_size.get(int(total)) if total.isdecimal() and len(total) <= 18 else None
        if file_match and size_match and file_match != size_match:
            return None
        rid = file_match or size_match
        if rid and total.isdecimal() and self.resources[rid].get("fileSize"):
            if str(self.resources[rid]["fileSize"]) != total:
                return None
        return rid

    def observe(self, response):
        """只看已成功返回的课程响应，不下载视频正文。"""
        if response.status not in (200, 206) or not response.url.startswith(self.origin + "/"):
            return
        headers = response.headers
        mime = headers.get("content-type", "").partition(";")[0].lower()
        path = urlsplit(response.url).path
        if "/resource-learning/" in path:
            return  # 学习会话响应不用于匹配媒体地址。
        if mime == "application/json" and re.search(r"lesson|course|resource|chapter|video|file", path, re.I):
            self.read_metadata(response.json())
            return

        url = course_mp4(self.origin, response.url)
        if not url or mime not in ("video/mp4", "application/octet-stream"):
            return
        resource_id = self.match_file(url, response.status, headers)
        if resource_id:
            self.urls[resource_id] = url
