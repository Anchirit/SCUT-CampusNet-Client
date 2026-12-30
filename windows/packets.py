"""SCUT 802.1X and Dr.COM wire format, adapted from scutclient (AGPL-3.0).
See COPYING and README.md for attribution and source revision.
"""
import hashlib
import socket
import struct
import time

SERVER = '202.38.210.131'
PORT = 61440
MULTICAST = bytes.fromhex('0180c2000003')
BROADCAST = b'\xff' * 6
START_ALIVE = bytes.fromhex('0700080001000000')


def control(mac, kind, destination=MULTICAST):
    frame = destination + mac + b'\x88\x8e\x01' + bytes([kind]) + b'\0\0'
    return frame.ljust(96, b'\xa5' if kind == 2 else b'\0')


def parse_eap(frame, mac):
    if len(frame) < 22 or frame[:6] != mac or frame[12:14] != b'\x88\x8e':
        return None
    if frame[15] == 2:
        return frame[6:12], 4, 0, b''
    if frame[15] != 0:
        return None
    length = int.from_bytes(frame[16:18], 'big')
    if length < 4 or len(frame) < 18 + length or frame[20:22] != frame[16:18]:
        return None
    return frame[6:12], frame[18], frame[19], frame[22:18 + length]


class Packets:
    def __init__(self, mac, ipv4, account, password):
        self.mac = mac
        self.ip = socket.inet_aton(ipv4)
        self.account = account.encode()
        self.password = password.encode()
        self.digest = None
        self.tail = None
        self.sequence = 0

    def response(self, peer, identifier, request):
        if request[:1] == b'\x01':
            body = b'\x01' + self.account + b'\0Da\0\0' + self.ip
        elif request[:2] == b'\x04\x10' and len(request) >= 18:
            self.digest = hashlib.md5(bytes([identifier]) + self.password + request[2:18]).digest()
            body = b'\x04\x10' + self.digest + self.account + b'\0Da*\0' + self.ip
        else:
            return None
        length = struct.pack('!H', 4 + len(body))
        eap = bytes([2, identifier]) + length + body
        return (peer + self.mac + b'\x88\x8e\x01\0' + length + eap).ljust(96, b'\0')

    def attributes(self, challenge):
        # The account and host name share a 32-byte field.
        packet = bytearray(244)
        packet[:6] = bytes([7, 1, 244, 0, 3, len(self.account)])
        packet[6:12] = self.mac
        packet[12:16] = self.ip
        packet[16:24] = b'\x02\x22\0*' + challenge
        packet[24:29] = bytes.fromhex('c72f31017e')
        host = socket.gethostname().encode('ascii', 'replace')
        packet[32:64] = (self.account + host)[:32].ljust(32, b'\0')
        packet[76:80] = socket.inet_aton('222.201.130.30')
        struct.pack_into('<5I', packet, 96, 148, 6, 2, 9200, 2)
        packet[116:125] = bytes.fromhex('4472434f4d0096022a')
        packet[180:220] = b'2ec15ad258aee9604b18f2f8114da38db16efd00'
        checksum = 0
        for word, in struct.iter_unpack('<I', packet):
            checksum ^= word
        packet[24:28] = struct.pack('<I', checksum * 19680126 & 0xffffffff)
        packet[28] = 0
        self.digest = packet[24:28] + self.digest[4:]
        return bytes(packet)

    def set_tail(self, value):
        self.tail = bytes(((byte << (i % 8)) | (byte >> (8 - i % 8))) & 255
                          for i, byte in enumerate(value))

    def heartbeat(self, flux=None):
        packet = bytearray(40)
        packet[:8] = bytes([7, self.sequence, 40, 0, 11, 1 if flux is None else 3, 220, 2])
        self.sequence = (self.sequence + 1) % 256
        if flux is not None:
            packet[16:20] = flux
            packet[28:32] = self.ip
        return bytes(packet)

    def alive(self):
        return (b'\xff' + self.digest + b'\0' * 3 + self.tail
                + struct.pack('<H', int(time.time()) & 65535))
