"""Windows 的端口复用可让两个进程绑定同一个端口，必须显式独占。"""
import errno
import socket


def prepare(server):
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        server.allow_reuse_address = False
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


def port_busy(exc: OSError) -> bool:
    return exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in (10013, 10048)
