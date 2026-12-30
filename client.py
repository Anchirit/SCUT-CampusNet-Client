"""Network preflight and the complete lifecycle of one Dr.COM session with auto-reconnect."""

import base64
from dataclasses import dataclass
import hashlib
import ipaddress
import json
from pathlib import Path
import queue
import select
import socket
import stat
import subprocess
import threading
import time

from protocol import decrypt, encrypt

APP_ROOT = Path(__file__).resolve().parent
PACKAGED = APP_ROOT == Path('/usr/lib/mydrclient')
ENGINE = APP_ROOT / 'engine' if PACKAGED else Path('/usr/local/lib/mydrclient')
INSTALL_HINT = '请重新安装 MyDrClient 安装包。' if PACKAGED else '请运行项目目录中的 privillege.sh。'
ENGINE_HASH = 'ae8bd0b11a3606c8e85f47bf5e914a09e515c75cf83e333e8b722ee6952ef40c'


class FatalError(ValueError):
    """Non-retryable error that requires user action."""


class RetryableError(ValueError):
    """Transient disconnect or network error eligible for automatic reconnect."""

    def __init__(self, message, *, wait_for_link=False):
        super().__init__(message)
        self.wait_for_link = wait_for_link


def _boottime():
    clock_id = getattr(time, 'CLOCK_BOOTTIME', None)
    return time.clock_gettime(clock_id) if clock_id is not None else time.monotonic()


def _is_fatal_auth_error(message):
    text = message.lower()
    if any(token in text for token in ('超时', 'timeout', 'in use', '在线', '忙', '网络', '服务器无响应')):
        return False
    return any(token in text for token in (
        '密码', '账号', '帐户', '用户不存在', 'userid error', 'authentication fail',
        '余额', '欠费', '停机', '注销', '冻结', '锁定', 'flowover',
        'mac, ip, nasip, port', '绑定', '禁止'))


def _format_server_lgo(message):
    cleaned = message.strip()
    if not cleaned or 'Null' in cleaned or not any('\u4e00' <= ch <= '\u9fff' for ch in cleaned):
        return '服务器已断开校园网连接。'
    return cleaned


@dataclass(frozen=True)
class Adapter:
    name: str
    kind: str
    carrier: bool
    ipv4: str
    mac: str

    def issue(self):
        if not self.carrier:
            return '尚未连接网络，请检查网线或无线连接。'
        if not self.ipv4:
            return '此网卡尚无 IPv4 地址，请先在系统网络设置中配置校园网连接。'
        return ''


def adapters():
    """Physical interfaces only; never change the user's network configuration."""
    data = subprocess.check_output(['/usr/sbin/ip', '-j', 'address', 'show'],
                                   timeout=3, text=True)
    result = []
    for item in json.loads(data):
        name = item['ifname']
        path = Path('/sys/class/net') / name
        if not (path / 'device').exists() or item.get('link_type') != 'ether':
            continue
        addresses = [entry['local'] for entry in item.get('addr_info', [])
                     if entry['family'] == 'inet' and not ipaddress.ip_address(entry['local']).is_link_local]
        result.append(Adapter(name, '无线' if (path / 'wireless').exists() else '有线',
                              'LOWER_UP' in item.get('flags', []),
                              addresses[0] if addresses else '', item.get('address', '')))
    return sorted(result, key=lambda item: (bool(item.issue()), item.kind != '有线', item.name))


class Client:
    """One worker owns the socket, credentials, child process and all state changes."""

    def __init__(self, notify, *, directory=ENGINE, port=2080, network=adapters,
                 privileged=True, startup_timeout=12, login_timeout=40,
                 backoff_base=2.0, backoff_max=60.0, link_check_interval=1.0,
                 adapter_check_interval=2.0, fast_retry_delay=1.0,
                 clock=time.monotonic, boottime=_boottime):
        self.notify = notify
        self.directory, self.port = Path(directory), port
        self.network, self.privileged = network, privileged
        self.startup_timeout, self.login_timeout = startup_timeout, login_timeout
        self.backoff_base, self.backoff_max = backoff_base, backoff_max
        self.link_check_interval = link_check_interval
        self.adapter_check_interval = adapter_check_interval
        self.fast_retry_delay = fast_retry_delay
        self.clock, self.boottime = clock, boottime

        self.state, self.account, self.interface = 'idle', '', ''
        self.process, self.channel = None, None
        self.credentials = None
        self.session = None
        self.auto_reconnect = True
        self.connected_once = False
        self.connected_ipv4 = ''
        self.retries = 0
        self.retry_at = 0.0
        self.retry_reason = ''
        self.retry_wait_for_link = False
        self.last_retry_notice = 0.0
        self.deadline, self.last_query, self.last_link_check = 0.0, 0.0, 0.0
        self.last_adapter_check, self.adapter_poll_failures = 0.0, 0
        self.last_mono, self.last_boot = self.clock(), self.boottime()
        self.seen, self.redactions = {}, []
        self.commands = queue.Queue()
        self.closing = threading.Event()
        self.thread = threading.Thread(target=self._run, name='mydrclient-session', daemon=True)
        self.thread.start()

    def login(self, interface, account, password, auto_reconnect=True):
        self.commands.put(('login', interface, account, password, bool(auto_reconnect)))

    def disconnect(self):
        self.commands.put(('disconnect',))

    def cancel(self):
        self.commands.put(('cancel',))

    def set_auto_reconnect(self, enabled):
        self.commands.put(('auto_reconnect', bool(enabled)))

    def close(self):
        self.closing.set()

    def _emit(self, kind, message):
        for token in self.redactions:
            if token:
                message = message.replace(token, '•••')
        self.notify(kind, message[:400])

    def _state(self, state, message):
        self.state = state
        self._emit('state', state)
        self._emit('message', message)

    def _send(self, text):
        self.channel.sendto(encrypt(text.encode('utf-8')), ('127.0.0.1', self.port))

    def _clear_session(self):
        self.session = None
        self.connected_once = False
        self.connected_ipv4 = ''
        self.retries = 0
        self.retry_at = 0.0
        self.retry_reason = ''
        self.retry_wait_for_link = False
        self.last_retry_notice = 0.0

    def _find_adapter(self, interface):
        return next((item for item in self.network() if item.name == interface), None)

    def _schedule_retry(self, reason, *, wait_for_link=False):
        self.retries += 1
        delay = min(self.backoff_max, self.backoff_base * (2 ** min(self.retries - 1, 6)))
        now = self.clock()
        self.retry_at = now + delay
        self.retry_reason = reason
        self.retry_wait_for_link = wait_for_link
        self.last_adapter_check = now
        self.last_retry_notice = now
        seconds = max(1, int(round(delay)))
        self._state('reconnecting', f'{reason} 将在 {seconds} 秒后进行第 {self.retries} 次自动重连…')

    def _begin_login(self, interface, account, password, auto_reconnect):
        if self.state not in ('idle', 'error'):
            return
        account = account.strip()
        if not account or not password:
            raise FatalError('请填写校园网账号和密码。')
        if any(character.isspace() for character in account) or '\0' in account + password:
            raise FatalError('账号不能包含空白字符，账号和密码不能包含空字符。')
        if max(len(account.encode()), len(password.encode())) > 35:
            raise FatalError('原认证后台最多支持 35 个 UTF-8 字节的账号或密码。')
        self._clear_session()
        self.auto_reconnect = bool(auto_reconnect)
        self.session = (interface, account, password)
        self._start(interface, account, password, is_retry=False)

    def _start(self, interface, account, password, *, is_retry=False):
        if not is_retry and self.state not in ('idle', 'error'):
            return
        if is_retry and self.state != 'reconnecting':
            return
        self.account, self.interface = account, interface
        self.redactions = [password, account, base64.b64encode(password.encode()).decode(),
                           base64.b64encode(account.encode()).decode()]
        self._state('starting',
                    f'正在进行第 {self.retries} 次自动重连…' if is_retry else '正在检查网络和认证服务…')
        adapter = self._find_adapter(interface)
        if adapter is None:
            raise RetryableError('所选网卡已消失，等待恢复。' if is_retry else '所选网卡已消失，请刷新网卡列表。',
                                 wait_for_link=True)
        if adapter.issue():
            raise RetryableError(adapter.issue(), wait_for_link=True)
        executable = self.directory / 'drcomauthsvr'
        if not executable.is_file():
            raise FatalError('认证服务尚未安装，' + INSTALL_HINT)
        if self.privileged:
            info = executable.stat()
            parent = self.directory.stat()
            if (info.st_uid != 0 or not info.st_mode & stat.S_ISUID or
                    parent.st_uid != 0 or parent.st_mode & 0o022 or
                    hashlib.sha256(executable.read_bytes()).hexdigest() != ENGINE_HASH):
                raise FatalError('认证服务的版本或权限不正确，' + INSTALL_HINT)
        ports = [('127.0.0.1', self.port)]
        if self.privileged:
            ports.append(('0.0.0.0', 61440))
        for address in ports:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                try:
                    probe.bind(address)
                except OSError as error:
                    if is_retry:
                        raise RetryableError('认证端口仍被占用，稍后自动重试。') from error
                    raise FatalError('已有认证客户端在运行，请先退出旧客户端，再连接。') from error
        self.channel = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.channel.bind(('127.0.0.1', 0))
        self.channel.setblocking(False)
        self.process = subprocess.Popen(
            [str(executable), '-f', str(self.directory), '-p', str(self.port), '-l', '1'],
            cwd=self.directory, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'zh_CN.UTF-8'},
            start_new_session=True)
        self.seen = {}
        self.connected_ipv4 = adapter.ipv4
        self.adapter_poll_failures = 0
        self.credentials = (base64.b64encode(account.encode()).decode(),
                            base64.b64encode(password.encode()).decode())
        now = self.clock()
        self.deadline = now + self.startup_timeout
        self.last_query = 0.0
        self.last_link_check = now
        self.last_adapter_check = now

    def _packet(self, text):
        kind, _, value = text.strip().partition(' ')
        if self.state == 'starting' and kind in ('AUT', 'ADP', 'VER'):
            self.seen[kind] = value
            if len(self.seen) == 3:
                if self.seen['AUT'] not in ('00000001', '00000002'):
                    raise FatalError('此认证模式尚未支持；第一版支持当前校园网使用的普通认证和 802.1X。')
                names = [entry.rsplit('@', 1)[-1] for entry in self.seen['ADP'].split() if '@' in entry]
                if self.interface not in names:
                    raise RetryableError('认证服务未识别到所选网卡，请重新连接网线后重试。', wait_for_link=True)
                self._send('SET ADP ' + self.interface + ' ')
                self._send('LGI %s %s' % self.credentials)
                self.credentials = None
                self.deadline = self.clock() + self.login_timeout
                self._state('authenticating', '正在向校园网认证，请稍候…')
        elif kind == 'LGI' and self.state in ('authenticating', 'online'):
            status, _, message = value.partition(' ')
            if status == 'OK' and self.state == 'authenticating':
                self.deadline = 0.0
                was_retry = self.connected_once or self.retries > 0
                self.connected_once = True
                self.retries = 0
                self.retry_at = 0.0
                self.retry_reason = ''
                self.retry_wait_for_link = False
                if was_retry:
                    notice = '校园网已自动重新连接。'
                elif self.auto_reconnect:
                    notice = '校园网认证成功，断线后将自动重连。'
                else:
                    notice = '校园网认证成功。'
                self._state('online', notice)
            elif status == 'ERR':
                if '属性' in message and '超时' in message:
                    message += ' 若同时连接 Wi-Fi，请检查认证服务器的 UDP 61440 是否仍从所选有线网卡发送。'
                reason = message or '服务器拒绝了认证，请核对账号和网络设置。'
                if _is_fatal_auth_error(reason):
                    raise FatalError(reason)
                raise RetryableError(reason)
            elif status in ('STM', '81X') and self.state == 'authenticating':
                self._emit('message', message or '正在完成 802.1X 握手…')
        elif kind == 'LGO':
            status, _, message = value.partition(' ')
            if self.state == 'disconnecting' and status == 'OK':
                self._stop()
                self._clear_session()
                self._state('idle', '已断开校园网连接。')
            elif self.state == 'disconnecting' and status == 'ERR':
                raise FatalError(message or '服务器未能确认退出，已停止本地认证进程。')
            elif self.state == 'online':
                raise RetryableError(_format_server_lgo(message))
        elif kind == 'ERR' and self.state in ('starting', 'authenticating'):
            reason = value or '认证服务返回错误。'
            if _is_fatal_auth_error(reason):
                raise FatalError(reason)
            raise RetryableError(reason)
        elif kind == 'STM' and self.state == 'authenticating':
            self._emit('message', value)

    def _stop(self):
        if self.channel:
            if (self.state in ('authenticating', 'online') and self.account
                    and (not self.process or self.process.poll() is None)):
                try:
                    self._send('LGO ' + self.account)
                    readable, _, _ = select.select([self.channel], [], [], 0.3)
                    if readable:
                        self.channel.recv(8192)
                except OSError:
                    pass
            self.channel.close()
            self.channel = None
        if self.process:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
            self.process = None
        self.credentials = None
        self.deadline = 0.0

    def _check_online_adapter(self):
        try:
            adapter = self._find_adapter(self.interface)
        except (OSError, subprocess.SubprocessError, ValueError):
            self.adapter_poll_failures += 1
            if self.adapter_poll_failures >= 3:
                raise RetryableError('无法读取网卡状态，准备重新检查网络。', wait_for_link=True)
            return
        self.adapter_poll_failures = 0
        if adapter is None:
            raise RetryableError('所选网卡已断开。', wait_for_link=True)
        if adapter.issue():
            raise RetryableError(adapter.issue(), wait_for_link=True)
        if self.connected_ipv4 and adapter.ipv4 != self.connected_ipv4:
            raise RetryableError('网卡 IPv4 地址已变化。', wait_for_link=False)

    def _run(self):
        try:
            while not self.closing.is_set():
                wait = 0.05 if (self.channel or self.state == 'reconnecting') else 0.2
                try:
                    command = self.commands.get(timeout=wait)
                except queue.Empty:
                    command = None
                mono_now = self.clock()
                boot_now = self.boottime()
                suspend_gap = (boot_now - self.last_boot) - (mono_now - self.last_mono)
                self.last_mono, self.last_boot = mono_now, boot_now
                try:
                    if command and command[0] == 'login':
                        self._begin_login(*command[1:])
                    elif command and command[0] == 'cancel':
                        was_reconnecting = (self.state == 'reconnecting')
                        self._stop()
                        self._clear_session()
                        self._state('idle', '已停止自动重连。' if was_reconnecting else '已取消本次连接。')
                    elif command and command[0] == 'disconnect':
                        if self.state == 'online':
                            self._clear_session()
                            self._send('LGO ' + self.account)
                            self.deadline = self.clock() + 8
                            self._state('disconnecting', '正在退出校园网认证…')
                        elif self.state == 'reconnecting':
                            self._clear_session()
                            self._state('idle', '已停止自动重连。')
                    elif command and command[0] == 'auto_reconnect':
                        self.auto_reconnect = bool(command[1])
                        if not self.auto_reconnect and self.state == 'reconnecting':
                            self._clear_session()
                            self._state('idle', '已关闭自动重连。')

                    if self.state == 'reconnecting':
                        if not self.auto_reconnect or self.session is None:
                            self._clear_session()
                            self._state('idle', '已停止自动重连。')
                            continue
                        now = self.clock()
                        if suspend_gap > 5.0:
                            self.retry_at = min(self.retry_at, now + self.fast_retry_delay)
                        if self.retry_wait_for_link and now - self.last_adapter_check >= self.link_check_interval:
                            self.last_adapter_check = now
                            try:
                                adapter = self._find_adapter(self.session[0])
                            except (OSError, subprocess.SubprocessError, ValueError):
                                adapter = None
                            if adapter is not None and not adapter.issue():
                                self.retry_at = min(self.retry_at, now + self.fast_retry_delay)
                                self.retry_wait_for_link = False
                        if now >= self.retry_at:
                            self._start(*self.session, is_retry=True)
                        elif now - self.last_retry_notice >= 1.0:
                            remaining = max(1, int(self.retry_at - now + 0.99))
                            self._emit('message',
                                       f'{self.retry_reason} 将在 {remaining} 秒后进行第 {self.retries} 次自动重连…')
                            self.last_retry_notice = now

                    if not self.channel:
                        continue
                    if suspend_gap > 5.0 and self.state in ('starting', 'authenticating', 'online'):
                        raise RetryableError('系统休眠恢复，准备重新认证。', wait_for_link=True)
                    if self.process.poll() is not None:
                        raise RetryableError(
                            '认证后台意外退出。' if self.connected_once and self.auto_reconnect
                            else '认证后台意外退出，请重新连接；反复出现时请查看诊断记录。')
                    now = self.clock()
                    if (self.privileged and self.state in ('authenticating', 'online')
                            and now - self.last_link_check >= self.link_check_interval):
                        path = Path('/sys/class/net') / self.interface
                        if not path.exists() or (path / 'carrier').read_text().strip() != '1':
                            raise RetryableError('网络链路已断开，请检查网线或无线连接。', wait_for_link=True)
                        self.last_link_check = now
                    if (self.state == 'online'
                            and now - self.last_adapter_check >= self.adapter_check_interval):
                        self.last_adapter_check = now
                        self._check_online_adapter()
                    if self.state == 'starting' and now - self.last_query >= 0.6:
                        for query in ('AUT', 'ADP', 'VER'):
                            self._send('GET ' + query + ' ')
                        self.last_query = now
                    readable, _, _ = select.select([self.channel], [], [], 0.1)
                    if readable:
                        packet, address = self.channel.recvfrom(8192)
                        if address == ('127.0.0.1', self.port):
                            try:
                                text = decrypt(packet)
                            except (UnicodeError, ValueError):
                                continue
                            self._packet(text)
                    if self.deadline and self.clock() >= self.deadline:
                        if self.state == 'starting':
                            raise RetryableError('认证服务启动超时，请检查首次配置或关闭其他认证客户端。')
                        if self.state == 'disconnecting':
                            raise FatalError('服务器未确认退出，已停止本地认证进程。')
                        raise RetryableError('认证等待超时，请检查有线 IPv4、网卡选择和校园网服务后重试。')
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    prev_state = self.state
                    self._stop()
                    should_retry = (
                        not isinstance(error, FatalError)
                        and prev_state != 'disconnecting'
                        and self.connected_once
                        and self.auto_reconnect
                        and self.session is not None
                    )
                    if should_retry:
                        self._schedule_retry(str(error), wait_for_link=getattr(error, 'wait_for_link', False))
                    else:
                        self._clear_session()
                        self._state('error', str(error))
        finally:
            self._stop()
            self._clear_session()
