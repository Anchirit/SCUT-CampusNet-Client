"""One worker owns both transports and the credentials for the active session."""
from contextlib import closing
import threading
import time

import network
import packets


class Disconnected(Exception):
    pass


class Rejected(Exception):
    pass


def validate(account, password):
    if not account or not password:
        return '请填写校园网账号和密码。'
    if any(char.isspace() for char in account) or '\0' in account + password:
        return '账号不能包含空白字符，账号和密码不能包含空字符。'
    if len(account.encode()) > 32 or len(password.encode()) > 35:
        return '账号和密码最多分别为 32 和 35 个 UTF-8 字节。'
    return ''


def check_notification(data):
    if data.startswith(b'AdminReset'):
        raise Disconnected('服务器已断开连接。')
    if data.startswith((b'userid error', b'Authentication Fail')):
        raise Rejected('认证被拒绝，请核对账号、密码和账号状态。')
    if b'In use' in data:
        raise Disconnected('账号仍在线，等待上次会话结束。')
    if b'Mac, IP, NASip, PORT' in data or b'flowover' in data:
        raise Rejected('校园网拒绝接入，请核对网卡、IP 和账号额度。')


class Session(threading.Thread):
    def __init__(self, guid, account, password, notify):
        super().__init__(name='mydrclient-session')
        self.guid = guid
        self.account = account
        self.password = password
        self.notify = notify
        self.stop = threading.Event()
        self.connected_once = False
        self.failures = 0

    def adapter(self):
        item = next((a for a in network.adapters() if a.guid == self.guid), None)
        if item is None:
            raise Disconnected('所选网卡已移除，等待恢复。')
        if item.issue():
            raise Disconnected(item.issue())
        return item

    def run(self):
        message = '已停止连接。'
        try:
            while not self.stop.is_set():
                try:
                    self.notify('connecting', '正在检查有线网络…')
                    adapter = self.adapter()
                    self.notify('adapter', adapter)
                    with closing(network.Ethernet(adapter)) as ethernet, closing(network.open_udp(adapter)) as udp:
                        self.authenticate(adapter, ethernet, udp)
                    break
                except Rejected as error:
                    message = str(error)
                    break
                except (Disconnected, OSError) as error:
                    if self.stop.is_set():
                        break
                    if isinstance(error, Disconnected) or error.errno is None:
                        reason = str(error)
                    elif getattr(error, 'winerror', None) == 10048:
                        reason = 'UDP 61440 已被占用，请退出其他校园网客户端。'
                    else:
                        reason = '网络通信中断，请检查有线连接和认证服务器路由。'
                    if not self.connected_once:
                        message = reason
                        break
                    self.failures += 1
                    delay = min(60, 2 ** min(self.failures, 6))
                    self.notify('retry', (reason, self.failures, delay))
                    self.stop.wait(delay)
        except Exception:
            message = '认证模块发生异常，请重新连接。'
        finally:
            self.password = ''
            self.notify('stopped' if self.stop.is_set() else 'error', message)

    def authenticate(self, adapter, ethernet, udp):
        codec = packets.Packets(adapter.mac, adapter.ipv4, self.account, self.password)
        self.notify('progress', '正在进行 802.1X 认证…')
        try:
            # Clear a stale port session before requesting a new identity challenge.
            for _ in range(2):
                ethernet.send(packets.control(adapter.mac, 2))
                if self.stop.wait(0.5):
                    return
            while ethernet.receive():
                if self.stop.is_set():
                    return
            self.exchange(adapter, ethernet, udp, codec)
        finally:
            try:
                ethernet.send(packets.control(adapter.mac, 2))
                ethernet.send(packets.control(adapter.mac, 2))
            except OSError:
                pass

    def exchange(self, adapter, ethernet, udp, codec):
        phase = 'start'
        peer = None
        deadline = next_start = next_check = time.monotonic()
        starts = 0
        last_tick = deadline
        initial_deadline = deadline + 35
        while not self.stop.is_set():
            now = time.monotonic()
            if now - last_tick > 6:
                raise Disconnected('系统暂停后恢复，重新检查网络。')
            last_tick = now
            if now >= initial_deadline and phase in ('start', 'eap', 'challenge', 'attributes'):
                raise Disconnected('校园网认证超时。')
            if now >= next_check:
                if self.adapter() != adapter:
                    raise Disconnected('网卡或 IPv4 已变化。')
                next_check = now + 1
            if phase == 'start' and now >= next_start:
                if starts >= 5:
                    raise Disconnected('802.1X 无响应，请检查网线和校园网端口。')
                address = packets.MULTICAST if starts % 2 == 0 else packets.BROADCAST
                ethernet.send(packets.control(adapter.mac, 1, address))
                starts += 1
                next_start = now + 1
            elif phase == 'online' and now >= deadline:
                udp.send(codec.alive())
                phase, deadline = 'heartbeat', now + 5
            elif phase not in ('start', 'online') and now >= deadline:
                if phase == 'eap':
                    raise Disconnected('802.1X 认证超时。')
                if self.connected_once and phase in ('heartbeat', 'first', 'second'):
                    raise Disconnected('服务器保活超时。')
                raise Disconnected('用户属性校验超时，请检查 UDP 61440 的有线出口。')

            frame = packets.parse_eap(ethernet.receive(), adapter.mac)
            if frame and (peer is None or frame[0] == peer):
                peer, code, identifier, body = frame
                if code == 4:
                    raise Disconnected('服务器已断开连接。' if self.connected_once else '802.1X 认证失败。')
                if code == 1 and body[:1] == b'\x02':
                    check_notification(body[1:])
                elif code == 1:
                    response = codec.response(peer, identifier, body)
                    if response:
                        ethernet.send(response)
                        if phase in ('start', 'eap'):
                            phase, deadline = 'eap', now + 8
                        elif body[:1] == b'\x04':
                            raise Disconnected('服务器要求重新认证。')
                elif code == 3 and codec.digest and phase == 'eap':
                    self.notify('progress', '802.1X 已通过，正在校验用户属性…')
                    if self.stop.wait(1):
                        return
                    udp.send(packets.START_ALIVE)
                    phase, deadline = 'challenge', time.monotonic() + 5

            try:
                data = udp.recv(2048)
            except BlockingIOError:
                data = b''
            if data.startswith(b'M8'):
                check_notification(data[4:])
            if len(data) >= 6 and data[0] == 7:
                kind = data[4]
                if phase == 'challenge' and kind == 2 and len(data) >= 12:
                    if self.stop.wait(1):
                        return
                    udp.send(codec.attributes(data[8:12]))
                    phase, deadline = 'attributes', time.monotonic() + 5
                elif phase == 'attributes' and kind == 4 and len(data) >= 32:
                    codec.set_tail(data[16:32])
                    udp.send(codec.heartbeat())
                    phase, deadline = 'first', now + 5
                elif phase == 'heartbeat' and kind == 6:
                    udp.send(codec.heartbeat())
                    phase, deadline = 'first', now + 5
                elif phase == 'first' and kind == 11 and data[5] == 6:
                    udp.send(codec.heartbeat())
                elif phase == 'first' and kind == 11 and data[5] == 2 and len(data) >= 20:
                    udp.send(codec.heartbeat(data[16:20]))
                    phase, deadline = 'second', now + 5
                elif phase == 'second' and kind == 11 and data[5] == 4:
                    phase, deadline = 'online', now + 12
                    if not self.connected_once or self.failures:
                        self.connected_once = True
                        self.failures = 0
                        self.notify('online', '校园网认证成功，断线后会自动重连。')
            self.stop.wait(0.05)
