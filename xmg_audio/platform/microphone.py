"""录音前检查 App 本身的系统授权，等用户选择时仍可暂停或退出。"""
import threading
import time


def authorized(cancel: threading.Event) -> bool:
    from AVFoundation import (
        AVAuthorizationStatusAuthorized,
        AVAuthorizationStatusNotDetermined,
        AVCaptureDevice,
        AVMediaTypeAudio,
    )

    status = AVCaptureDevice.authorizationStatusForMediaType_(AVMediaTypeAudio)
    if status == AVAuthorizationStatusAuthorized:
        return not cancel.is_set()
    if status == AVAuthorizationStatusNotDetermined:
        answered = threading.Event()
        allowed = []

        def completion(granted):
            allowed.append(bool(granted))
            answered.set()

        AVCaptureDevice.requestAccessForMediaType_completionHandler_(AVMediaTypeAudio, completion)
        deadline = time.monotonic() + 90
        while not answered.wait(0.1):
            if cancel.is_set() or time.monotonic() >= deadline:
                return False
        if allowed[0]:
            return not cancel.is_set()
    raise PermissionError("请在「系统设置 → 隐私与安全性 → 麦克风」中允许 XMG-Audio")
