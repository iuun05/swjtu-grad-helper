from dataclasses import asdict, dataclass


@dataclass
class SessionStartPayload:
    lessonId: str
    chapterId: str
    resourceId: str
    resourceVersion: int = 1
    durationSeconds: int | float = 0

    def to_dict(self) -> dict:
        return asdict(self)

# start = {
#     "lessonId": "CBF916BF04084D37",
#     "chapterId": "6FE6D1F799F5CAEE",
#     "resourceId": "03AE1CCD6F3EF439",
#     "resourceVersion": 1,
#     "durationSeconds": 996
# }


@dataclass
class HeartbeatPayload:
    sessionToken: str
    sequence: int
    position: float
    playbackRate: int | float = 1
    pageVisible: bool = True
    windowFocused: bool = True
    paused: bool = False
    seeked: bool = False
    ended: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

# heartbeat = {
#     "sessionToken": "k9AzajfNDK8RpZofG1KKFlLdGKiXpJlHfwKLSXfjrm0",
#     "sequence": 8,
#     "position": 340.821333,
#     "playbackRate": 1,
#     "pageVisible": True,
#     "windowFocused": True,
#     "paused": True,
#     "seeked": False,
#     "ended": False
# }


@dataclass
class SessionFinishPayload:
    sessionToken: str
    sequence: int
    endReason: str = "ended"

    def to_dict(self) -> dict:
        return asdict(self)

# finish = {
#     "sessionToken": "ybN9ad3DK3IyW_uB91ua5UB6cMj94FP2m8P_Ns5llmo",
#     "sequence": 4,
#     "endReason": "ended"
# }