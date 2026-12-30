"""Offline session checks. No real adapters, credentials or network transmissions."""
from collections import deque
from dataclasses import replace
import time
import unittest
from unittest.mock import patch

import network
import packets
from session import Session

ADAPTER = network.Adapter('test', 1, 'test', 'test', bytes.fromhex('020000000001'), '192.0.2.1', True)
PEER = bytes.fromhex('020000000002')


def eap(code, data=b''):
    size = (4 + len(data)).to_bytes(2, 'big')
    return ADAPTER.mac + PEER + b'\x88\x8e\x01\0' + size + bytes([code, 7]) + size + data


class Transport:
    def __init__(self):
        self.queue = deque()
        self.closed = False

    def close(self):
        self.closed = True


class Ethernet(Transport):
    def send(self, frame):
        if frame[15] == 1:
            self.queue.append(eap(1, b'\x01'))
        elif frame[15] == 0 and frame[22] == 1:
            self.queue.append(eap(1, b'\x04\x10' + bytes(16)))
        elif frame[15] == 0 and frame[22] == 4:
            self.queue.append(eap(3))

    def receive(self):
        return self.queue.popleft() if self.queue else b''


class UDP(Transport):
    def send(self, data):
        if data == packets.START_ALIVE:
            self.queue.append(bytes.fromhex('07000c0002000000') + bytes(4))
        elif data[0] == 255:
            self.queue.append(bytes.fromhex('0700080006000000'))
        elif data[4] == 3:
            self.queue.append(bytes.fromhex('0700200004000000') + bytes(24))
        elif data[5] == 1:
            self.queue.append(bytes.fromhex('070028000b02') + bytes(34))
        elif data[5] == 3:
            self.queue.append(bytes.fromhex('070028000b04') + bytes(34))

    def recv(self, size):
        if self.queue:
            return self.queue.popleft()
        raise BlockingIOError


class SessionTest(unittest.TestCase):
    def test_wire_format(self):
        codec = packets.Packets(ADAPTER.mac, ADAPTER.ipv4, 'account', 'password')
        identity = codec.response(PEER, 7, b'\x01')
        self.assertEqual(identity[16:23], bytes.fromhex('00150207001501'))
        self.assertEqual(identity[23:39], b'account\0Da\0\0\xc0\0\x02\x01')
        response = codec.response(PEER, 7, b'\x04\x10' + bytes(16))
        self.assertEqual(response[24:40].hex(), '920226fb64b9a0abf9bc28e498eed024')
        with patch('socket.gethostname', return_value='test-pc'):
            info = codec.attributes(bytes.fromhex('12345678'))
        self.assertEqual(len(info), 244)
        self.assertEqual(info[24:29].hex(), 'bc55f6cb00')
        codec.set_tail(bytes(range(16)))
        self.assertEqual(codec.tail.hex(), '0002081840a0818308122858c0a18387')
        self.assertEqual(codec.alive()[1:5], info[24:28])
        self.assertEqual(codec.heartbeat(b'abcd')[16:20], b'abcd')

    def setUp(self):
        self.clock = 0
        self.adapter = ADAPTER
        self.events = []
        self.handles = []
        self.worker = Session('test', 'account', 'password', self.notify)

    def wait(self, seconds):
        self.clock += seconds
        if self.clock > 150:
            self.worker.stop.set()
        return self.worker.stop.is_set()

    def open(self, cls):
        handle = cls()
        self.handles.append(handle)
        return handle

    def notify(self, kind, value):
        self.events.append(kind)
        if kind == 'online':
            if self.events.count('online') == 2:
                self.worker.stop.set()
            else:
                self.interrupt()
        if kind == 'retry' and self.events.count('retry') == 2:
            self.adapter = ADAPTER

    def exercise(self):
        with (patch.object(network, 'adapters', lambda: [self.adapter]),
              patch.object(network, 'Ethernet', lambda _: self.open(Ethernet)),
              patch.object(network, 'open_udp', lambda _: self.open(UDP)),
              patch.object(time, 'monotonic', lambda: self.clock),
              patch.object(self.worker.stop, 'wait', self.wait)):
            self.worker.run()
        self.assertTrue(all(handle.closed for handle in self.handles))
        self.assertEqual(self.worker.password, '')

    def test_reconnect(self):
        for fault in ('server', 'notice', 'unplug', 'ip', 'heartbeat', 'socket', 'sleep'):
            with self.subTest(fault=fault):
                self.setUp()

                def interrupt():
                    ethernet, udp = self.handles[-2:]
                    if fault == 'server':
                        ethernet.queue.append(eap(4))
                    elif fault == 'notice':
                        udp.queue.append(b'M8\0\0AdminReset')
                    elif fault == 'unplug':
                        self.adapter = replace(ADAPTER, connected=False)
                    elif fault == 'ip':
                        self.adapter = replace(ADAPTER, ipv4='192.0.2.2')
                    elif fault == 'heartbeat':
                        udp.send = lambda data: None
                    elif fault == 'socket':
                        udp.recv = lambda size: self.fail_socket()
                    elif fault == 'sleep':
                        self.clock += 10

                self.interrupt = interrupt
                self.exercise()
                self.assertEqual(self.events.count('online'), 2)
                self.assertIn('retry', self.events)
                self.assertEqual(self.events[-1], 'stopped')

    def fail_socket(self):
        raise ConnectionResetError(10054, 'reset')

    def test_stop_retry(self):
        self.interrupt = lambda: self.handles[-2].queue.append(eap(4))
        self.wait = self.stop_during_retry
        self.exercise()
        self.assertEqual(self.events.count('online'), 1)
        self.assertEqual(self.events[-2:], ['retry', 'stopped'])

    def stop_during_retry(self, seconds):
        if self.events[-1] == 'retry':
            self.worker.stop.set()
        return SessionTest.wait(self, seconds)

    def test_missing_attributes(self):
        with patch.object(UDP, 'send', lambda self, data: None):
            self.exercise()
        self.assertNotIn('online', self.events)
        self.assertEqual(self.events[-1], 'error')

    def test_bad_password(self):
        def reject(ethernet, frame):
            if frame[15] == 1:
                ethernet.queue.append(eap(1, b'\x02userid error2'))

        with patch.object(Ethernet, 'send', reject):
            self.exercise()
        self.assertNotIn('online', self.events)
        self.assertEqual(self.events[-1], 'error')


if __name__ == '__main__':
    unittest.main()
