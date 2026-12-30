"""Windows IP Helper and Npcap. Only the chosen physical Ethernet device is opened."""
import ctypes as c
from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import socket
import struct
import uuid

from packets import PORT, SERVER

DWORD = c.c_uint32
PTR = c.c_void_p
BYTE = c.c_ubyte


class NpcapError(OSError):
    """A missing or unavailable driver can be repaired without restarting the client."""


def check_npcap_service():
    api = c.WinDLL('advapi32', use_last_error=True)
    api.OpenSCManagerW.restype = api.OpenServiceW.restype = PTR
    manager = PTR(api.OpenSCManagerW(None, None, 1))  # SC_MANAGER_CONNECT
    if not manager:
        raise NpcapError('无法查询 Npcap 服务，请检查当前用户的权限。')
    try:
        service = PTR(api.OpenServiceW(manager, 'npcap', 4))  # SERVICE_QUERY_STATUS
        if not service:
            if c.get_last_error() == 1060:
                raise NpcapError('未安装 Npcap。请下载安装后重新检测。')
            raise NpcapError('无法读取 Npcap 服务状态，请检查访问权限。')
        try:
            status = (DWORD * 7)()  # SERVICE_STATUS
            if not api.QueryServiceStatus(service, c.byref(status)):
                raise NpcapError('无法读取 Npcap 服务状态，请稍后重新检测。')
            if status[1] != 4:  # SERVICE_RUNNING
                raise NpcapError('Npcap 已安装，但驱动未运行。请启动服务或重启电脑后重新检测。')
        finally:
            api.CloseServiceHandle(service)
    finally:
        api.CloseServiceHandle(manager)


def load_npcap():
    check_npcap_service()
    folder = Path(os.environ['SystemRoot']) / 'System32' / 'Npcap'
    try:
        with os.add_dll_directory(str(folder)):
            api = c.CDLL(str(folder / 'wpcap.dll'))
        api.pcap_lib_version.restype = c.c_char_p
        version = api.pcap_lib_version()
    except (AttributeError, OSError) as error:
        raise NpcapError('Npcap 组件缺失或无法加载，请重新安装后再检测。') from error
    if b'Npcap' not in (version or b''):
        raise NpcapError('检测到不兼容的抓包库，请重新安装 Npcap。')
    return api


class Address(c.Structure):
    _fields_ = [('header', c.c_uint64), ('next', PTR), ('address', PTR), ('length', c.c_int),
                ('padding', DWORD),
                ('prefix', DWORD), ('suffix', DWORD), ('dad', DWORD)]


class AdapterInfo(c.Structure):
    _fields_ = [('length', DWORD), ('index', DWORD), ('next', PTR), ('guid', c.c_char_p),
                ('first', PTR), ('anycast', PTR), ('multicast', PTR), ('dns', PTR),
                ('suffix', c.c_wchar_p), ('description', c.c_wchar_p), ('name', c.c_wchar_p),
                ('mac', BYTE * 8), ('mac_length', DWORD), ('flags', DWORD), ('mtu', DWORD),
                ('type', DWORD), ('status', DWORD)]


class InterfaceRow(c.Structure):
    # MIB_IF_ROW2 through InterfaceAndOperStatusFlags, with space for the remaining fields.
    _fields_ = [('luid', c.c_uint64), ('index', DWORD), ('guid', BYTE * 16),
                ('alias', c.c_wchar * 257), ('description', c.c_wchar * 257),
                ('length', DWORD), ('mac', BYTE * 32), ('permanent', BYTE * 32),
                ('mtu', DWORD), ('type', DWORD), ('tunnel', DWORD), ('media', DWORD),
                ('physical', DWORD), ('access', DWORD), ('direction', DWORD),
                ('flags', BYTE), ('remaining', BYTE * 512)]


@dataclass(frozen=True)
class Adapter:
    guid: str
    index: int
    name: str
    description: str
    mac: bytes
    ipv4: str
    connected: bool

    def issue(self):
        if not self.connected:
            return '网线未连接，请检查有线网络。'
        if not self.ipv4:
            return '网卡没有可用的 IPv4 地址，请检查校园网配置。'
        return ''


def ipv4_address(pointer):
    while pointer:
        entry = Address.from_address(pointer)
        if entry.address and entry.length >= 16 and entry.dad == 4:
            address = ipaddress.IPv4Address(c.string_at(entry.address + 4, 4))
            if not address.is_link_local and not address.is_unspecified:
                return str(address)
        pointer = entry.next
    return ''


def adapters():
    api = c.WinDLL('iphlpapi.dll')
    size = DWORD(16384)
    for _ in range(3):
        buffer = c.create_string_buffer(size.value)
        result = api.GetAdaptersAddresses(socket.AF_INET, 0x10e, None, buffer, c.byref(size))
        if result != 111:
            break
    if result == 232:
        return []
    if result:
        raise OSError('无法读取 Windows 网卡信息。')
    items = []
    pointer = c.addressof(buffer)
    while pointer:
        info = AdapterInfo.from_address(pointer)
        pointer = info.next
        if info.type != 6 or info.mac_length != 6:
            continue
        row = InterfaceRow(index=info.index)
        if api.GetIfEntry2(c.byref(row)) or not row.flags & 1 or row.flags & 2:
            continue
        if row.physical not in (0, 14) or row.flags & 0x80:
            continue
        guid = '{' + str(uuid.UUID(info.guid.decode())).upper() + '}'
        items.append(Adapter(guid, info.index, info.name, info.description, bytes(info.mac[:6]),
                             ipv4_address(info.first), info.status == 1))
    return sorted(items, key=lambda item: (bool(item.issue()), item.name))


def open_udp(adapter):
    channel = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        channel.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Windows IP_UNICAST_IF expects the interface index in network byte order.
        channel.setsockopt(socket.IPPROTO_IP, 31, struct.pack('!I', adapter.index))
        channel.bind((adapter.ipv4, PORT))
        channel.connect((SERVER, PORT))
        channel.setblocking(False)
        return channel
    except OSError:
        channel.close()
        raise


class Filter(c.Structure):
    _fields_ = [('length', DWORD), ('instructions', PTR)]


class Header(c.Structure):
    _fields_ = [('seconds', DWORD), ('microseconds', DWORD), ('captured', DWORD), ('length', DWORD)]


class Ethernet:
    def __init__(self, adapter):
        self.api = load_npcap()
        api = self.api
        api.pcap_open_live.restype = PTR
        error = c.create_string_buffer(256)
        device = ('\\Device\\NPF_' + adapter.guid).encode('ascii')
        handle = api.pcap_open_live(device, 2048, 0, 50, error)
        if not handle:
            raise OSError('无法打开网卡，请检查 Npcap 服务和访问权限。')
        self.handle = PTR(handle)
        try:
            if api.pcap_datalink(self.handle) != 1:
                raise OSError('请选择支持以太网帧的有线网卡。')
            program = Filter()
            if api.pcap_compile(self.handle, c.byref(program), b'ether proto 0x888e', 1, DWORD(-1)):
                raise OSError('无法设置 802.1X 接收过滤器。')
            try:
                if api.pcap_setfilter(self.handle, c.byref(program)):
                    raise OSError('无法启用 802.1X 接收过滤器。')
            finally:
                api.pcap_freecode(c.byref(program))
            if api.pcap_setnonblock(self.handle, 1, error):
                raise OSError('无法初始化 Npcap 接收模式。')
        except Exception:
            self.close()
            raise

    def send(self, frame):
        if self.api.pcap_sendpacket(self.handle, frame, len(frame)):
            raise OSError('网卡发送失败，请检查网线和驱动。')

    def receive(self):
        header = c.POINTER(Header)()
        data = PTR()
        status = self.api.pcap_next_ex(self.handle, c.byref(header), c.byref(data))
        if status < 0:
            raise OSError('网卡接收中断。')
        if status == 1:
            return c.string_at(data, header.contents.captured)
        return b''

    def close(self):
        self.api.pcap_close(self.handle)
