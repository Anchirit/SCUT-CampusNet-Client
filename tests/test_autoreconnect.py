#!/usr/bin/python3
"""Automated tests for Ubuntu MyDrClient auto-reconnect (client, GTK UI, tray, keyring)."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from client import Adapter, Client


FAKE_ENGINE_CODE = r'''#!/usr/bin/python3
import argparse, base64, json, signal, socket, sys, time
from pathlib import Path
sys.path.insert(0, {root_dir!r})
from protocol import decrypt, encrypt

parser = argparse.ArgumentParser()
parser.add_argument('-p', type=int, required=True)
parser.add_argument('-f', required=True)
parser.add_argument('-l')
opts = parser.parse_args()

state_dir = Path(opts.f)
counter_file = state_dir / 'attempt.txt'
attempt = int(counter_file.read_text()) + 1 if counter_file.exists() else 1
counter_file.write_text(str(attempt))
mode = (state_dir / 'mode.txt').read_text().strip() if (state_dir / 'mode.txt').exists() else 'normal'

channel = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
channel.bind(('127.0.0.1', opts.p))
channel.settimeout(0.05)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

selected = ''
account = ''
peer_addr = None
online_at = None
kicked = False

while True:
    if online_at is not None and not kicked:
        cur_mode = (state_dir / 'mode.txt').read_text().strip() if (state_dir / 'mode.txt').exists() else mode
        if cur_mode == 'kick-once' and attempt == 1 and time.monotonic() - online_at >= 0.15:
            kicked = True
            channel.sendto(encrypt(f'LGO {{account}} 0 0 0 229 Null'.encode().ljust(32, b'\0')), peer_addr)
        elif cur_mode == 'crash-once' and attempt == 1 and time.monotonic() - online_at >= 0.15:
            sys.exit(17)
        elif cur_mode == 'kick-then-reject' and attempt == 1 and time.monotonic() - online_at >= 0.15:
            kicked = True
            channel.sendto(encrypt('LGO ERR 服务器主动下线'.encode().ljust(32, b'\0')), peer_addr)

    try:
        packet, peer = channel.recvfrom(8192)
    except socket.timeout:
        continue
    words = decrypt(packet).split()
    command = words[0]
    with (state_dir / 'trace.jsonl').open('a') as f:
        f.write(json.dumps({{'attempt': attempt, 'command': command, 'words': words[:2]}}) + '\n')
    response = 'SUC '
    if words[:2] == ['GET', 'AUT']:
        response = 'AUT 00000001'
    elif words[:2] == ['GET', 'ADP']:
        response = 'ADP 1 IP:192.0.2.20|GW:|MAC:020000000001@enp-test'
    elif words[:2] == ['GET', 'VER']:
        response = 'VER test-fixture'
    elif words[:2] == ['SET', 'ADP']:
        selected = words[2]
    elif command == 'LGI':
        account, password = (base64.b64decode(w, validate=True).decode() for w in words[1:3])
        cur_mode = (state_dir / 'mode.txt').read_text().strip() if (state_dir / 'mode.txt').exists() else mode
        if cur_mode == 'initial-fail':
            response = 'LGI ERR 账号或密码错误'
        elif cur_mode == 'kick-then-reject' and attempt >= 2:
            response = 'LGI ERR 账号或密码错误'
        elif selected != 'enp-test' or password != 'secret-pass':
            response = 'LGI ERR 凭据或网卡不正确'
        else:
            response = 'LGI OK 校园网认证成功'
            peer_addr = peer
            online_at = time.monotonic()
    elif command == 'LGO':
        response = 'LGO OK 已退出'
    channel.sendto(encrypt(response.encode('utf-8').ljust(32, b'\0')), peer)
'''


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def make_fixture(tmp_dir, mode='normal'):
    engine = Path(tmp_dir) / 'engine'
    engine.mkdir(parents=True, exist_ok=True)
    exe = engine / 'drcomauthsvr'
    exe.write_text(FAKE_ENGINE_CODE.format(root_dir=str(ROOT)))
    exe.chmod(0o755)
    (engine / 'mode.txt').write_text(mode)
    return engine


def wait_for(predicate, timeout=6.0, msg='condition timed out'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


def run_client_tests():
    # 1. Initial failure -> NO auto-reconnect
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'initial-fail')
        events = []
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.1, backoff_max=0.4, link_check_interval=0.05,
                   adapter_check_interval=0.05, fast_retry_delay=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'error', msg=f'expected error, got {events}')
            time.sleep(0.25)
            assert c.state == 'error', events
            assert c.session is None
            assert not any(ev == ('state', 'reconnecting') for ev in events), events
            assert all('secret-pass' not in m and '20250001' not in m for _, m in events), events
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 1. Initial login failure does not auto-reconnect and redacts credentials')

    # 2. Server LGO kick (with raw Null message) -> auto-reconnects to online
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'kick-once')
        events = []
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.15, backoff_max=0.5, link_check_interval=0.05,
                   adapter_check_interval=0.05, fast_retry_delay=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: events.count(('state', 'online')) >= 2, timeout=6,
                     msg=f'expected 2 online transitions, got {events}')
            assert ('state', 'reconnecting') in events, events
            assert c.retries == 0
            assert any('自动重新连接' in m for k, m in events if k == 'message'), events
            assert all('secret-pass' not in m and '20250001' not in m for _, m in events), events
            assert all('Null' not in m for k, m in events if k == 'message'), events
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 2. Server LGO disconnect triggers auto-reconnect and formats clean message')

    # 3. Engine crash after online -> auto-restarts engine & reconnects
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'crash-once')
        events = []
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.15, backoff_max=0.5, link_check_interval=0.05,
                   adapter_check_interval=0.05, fast_retry_delay=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: events.count(('state', 'online')) >= 2, timeout=6,
                     msg=f'expected reconnect after crash, got {events}')
            assert ('state', 'reconnecting') in events
            assert int((engine / 'attempt.txt').read_text()) == 2
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 3. Unexpected engine exit triggers automatic restart and reconnect')

    # 4. Link drop -> no IPv4 -> link+IPv4 restored (fast-track out of long backoff)
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'normal')
        events = []
        state = {'carrier': True, 'ipv4': '192.0.2.20'}
        def get_adapters():
            return [Adapter('enp-test', '有线', state['carrier'], state['ipv4'], '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=get_adapters, privileged=False,
                   backoff_base=10.0, backoff_max=60.0, link_check_interval=0.05,
                   adapter_check_interval=0.05, fast_retry_delay=0.1)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'online', msg=f'initial online failed: {events}')
            state['carrier'] = False
            state['ipv4'] = ''
            wait_for(lambda: c.state == 'reconnecting', msg=f'expected reconnecting on carrier drop: {events}')
            state['carrier'] = True
            time.sleep(0.15)
            assert c.state == 'reconnecting', f'should stay reconnecting without IPv4: {events}'
            t0 = time.monotonic()
            state['ipv4'] = '192.0.2.20'
            wait_for(lambda: events.count(('state', 'online')) >= 2, timeout=3.0,
                     msg=f'expected fast-track reconnect after DHCP, got {events}')
            elapsed = time.monotonic() - t0
            assert elapsed < 3.0, f'fast-track took too long: {elapsed:.2f}s'
        finally:
            c.close()
            c.thread.join(timeout=3)
    print(f'[PASS] 4. Carrier drop + DHCP recovery fast-tracks reconnect in {elapsed:.2f}s')

    # 5. IPv4 address change while online -> reconnects with new IPv4
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'normal')
        events = []
        state = {'ipv4': '192.0.2.20'}
        def get_adapters():
            return [Adapter('enp-test', '有线', True, state['ipv4'], '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=get_adapters, privileged=False,
                   backoff_base=0.1, backoff_max=0.4, link_check_interval=0.05,
                   adapter_check_interval=0.05, fast_retry_delay=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'online', msg=f'initial online failed: {events}')
            state['ipv4'] = '192.0.2.99'
            wait_for(lambda: events.count(('state', 'online')) >= 2, timeout=5.0,
                     msg=f'expected reconnect after IPv4 change: {events}')
            assert c.connected_ipv4 == '192.0.2.99'
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 5. IPv4 address change while online triggers reconnect')

    # 6. System suspend/resume detection
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'normal')
        events = []
        boot_offset = {'val': 0.0}
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.1, backoff_max=0.4, link_check_interval=0.05,
                   adapter_check_interval=0.5, fast_retry_delay=0.05,
                   boottime=lambda: time.monotonic() + boot_offset['val'])
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'online', msg=f'initial online failed: {events}')
            boot_offset['val'] = 30.0
            wait_for(lambda: events.count(('state', 'online')) >= 2, timeout=5.0,
                     msg=f'expected reconnect after suspend/resume: {events}')
            assert any('休眠恢复' in m for k, m in events if k == 'message'), events
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 6. System suspend/resume triggers automatic re-authentication')

    # 7. Fatal credential error during reconnect -> stops retrying & clears session
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'kick-then-reject')
        events = []
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.1, backoff_max=0.4, link_check_interval=0.05,
                   adapter_check_interval=0.05, fast_retry_delay=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'error', timeout=5.0,
                     msg=f'expected fatal error on retry reject: {events}')
            assert ('state', 'reconnecting') in events
            assert c.session is None
            assert int((engine / 'attempt.txt').read_text()) == 2
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 7. Fatal credential rejection during reconnect stops retrying')

    # 8. User stops reconnecting (cancel) -> idle & clears session
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'normal')
        events = []
        state = {'carrier': True}
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: [Adapter('enp-test', '有线', state['carrier'],
                                            '192.0.2.20' if state['carrier'] else '', '02:00:00:00:00:01')],
                   privileged=False, backoff_base=5.0, backoff_max=10.0,
                   link_check_interval=0.05, adapter_check_interval=0.05, fast_retry_delay=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'online')
            state['carrier'] = False
            wait_for(lambda: c.state == 'reconnecting')
            c.cancel()
            wait_for(lambda: c.state == 'idle', msg=f'cancel from reconnecting failed: {events}')
            assert c.session is None
            assert any('已停止自动重连' in m for k, m in events if k == 'message'), events
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 8. Cancel during reconnecting stops cleanly to idle')

    # 9. Manual disconnect while online -> idle, NO auto-reconnect
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'normal')
        events = []
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.1, backoff_max=0.4, link_check_interval=0.05,
                   adapter_check_interval=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'online')
            c.disconnect()
            wait_for(lambda: c.state == 'idle', msg=f'disconnect failed: {events}')
            time.sleep(0.25)
            assert c.state == 'idle'
            assert c.session is None
            assert not any(ev == ('state', 'reconnecting') for ev in events), events
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 9. Manual disconnect does not trigger auto-reconnect')

    # 10. Auto-reconnect disabled (both initial False and live toggle off)
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'kick-once')
        events = []
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: list(adapters), privileged=False,
                   backoff_base=0.1, backoff_max=0.4, link_check_interval=0.05,
                   adapter_check_interval=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=False)
            wait_for(lambda: c.state == 'error', msg=f'expected error when auto_reconnect=False: {events}')
            assert not any(ev == ('state', 'reconnecting') for ev in events)
        finally:
            c.close()
            c.thread.join(timeout=3)

    with tempfile.TemporaryDirectory() as tmp:
        engine = make_fixture(tmp, 'normal')
        events = []
        state = {'carrier': True}
        c = Client(lambda k, m: events.append((k, m)), directory=engine, port=free_udp_port(),
                   network=lambda: [Adapter('enp-test', '有线', state['carrier'],
                                            '192.0.2.20' if state['carrier'] else '', '02:00:00:00:00:01')],
                   privileged=False, backoff_base=5.0, backoff_max=10.0,
                   link_check_interval=0.05, adapter_check_interval=0.05)
        try:
            c.login('enp-test', '20250001', 'secret-pass', auto_reconnect=True)
            wait_for(lambda: c.state == 'online')
            state['carrier'] = False
            wait_for(lambda: c.state == 'reconnecting')
            c.set_auto_reconnect(False)
            wait_for(lambda: c.state == 'idle', msg=f'live toggle off failed: {events}')
            assert c.session is None
        finally:
            c.close()
            c.thread.join(timeout=3)
    print('[PASS] 10. Auto-reconnect toggle (initial False & live toggle off) works cleanly')


def run_ui_and_keyring_tests():
    """Verify GTK4 Window, Tray menu, storage persistence, and keyring safety on reconnect."""
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['XDG_CONFIG_HOME'] = tmp
        os.environ['XDG_STATE_HOME'] = tmp
        import importlib
        import storage
        importlib.reload(storage)
        import app as app_mod
        from gi.repository import Gio, GLib

        engine = make_fixture(tmp, 'kick-once')
        adapters = [Adapter('enp-test', '有线', True, '192.0.2.20', '02:00:00:00:00:01')]
        keyring_calls = []

        class FakeKeyring:
            def __init__(self):
                self.cancel = Gio.Cancellable()
            def lookup(self, account, callback):
                callback('', '')
            def store(self, account, password, callback):
                keyring_calls.append(('store', account, password))
                callback('')
            def clear(self, account, callback):
                keyring_calls.append(('clear', account))
                callback('')

        storage.Keyring = FakeKeyring

        port = free_udp_port()
        app = app_mod.Application(
            client_factory=lambda cb: Client(
                cb, directory=engine, port=port, network=lambda: list(adapters),
                privileged=False, backoff_base=0.15, backoff_max=0.5,
                link_check_interval=0.05, adapter_check_interval=0.05, fast_retry_delay=0.05),
            network_loader=lambda: list(adapters),
            tray_factory=None,
            application_id='io.github.Anchirit.MyDrClient.AutoReconnectTest' + uuid.uuid4().hex)

        ctx = GLib.MainContext.default()
        def pump(cond, timeout=6.0, msg='UI condition timed out'):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                while ctx.pending():
                    ctx.iteration(False)
                if cond():
                    return
                time.sleep(0.02)
            raise AssertionError(msg)

        assert app.register(None)
        app.activate()
        w = app.window
        try:
            pump(lambda: bool(w.items), msg='adapter scan did not finish')
            assert w.auto_reconnect.get_active() is True
            w.account.set_text('20250001')
            w.password.set_text('secret-pass')
            w.remember.set_active(True)
            w.action_clicked(None)

            saw_reconnecting = {'val': False, 'btn': '', 'status': ''}
            online_count = {'val': 0}
            orig_event = w.event
            def spy_event(kind, msg):
                res = orig_event(kind, msg)
                if kind == 'state' and msg == 'reconnecting':
                    saw_reconnecting['val'] = True
                    saw_reconnecting['btn'] = w.action.get_label()
                    saw_reconnecting['status'] = w.status.get_text()
                elif kind == 'state' and msg == 'online':
                    online_count['val'] += 1
                return res
            w.event = spy_event

            pump(lambda: online_count['val'] >= 2, timeout=6.0,
                 msg=f'expected UI to reconnect to online twice, state={w.state}, lines={w.message_lines}')
            assert saw_reconnecting['val'] is True
            assert saw_reconnecting['btn'] == '停止重连', saw_reconnecting
            assert saw_reconnecting['status'] == '等待重连', saw_reconnecting
            assert w.action.get_label() == '断开连接'
            assert keyring_calls == [('store', '20250001', 'secret-pass')], keyring_calls
            saved = storage.load()
            assert saved.get('auto_reconnect') is True, saved

            from tray import Tray
            fake_tray = object.__new__(Tray)
            fake_tray.state, fake_tray.title, fake_tray.background, fake_tray.quitting = 'reconnecting', '等待重连', True, False
            assert fake_tray._icon().name == 'mydrclient-tray-busy.svg'
            assert fake_tray._items()[3]['label'].unpack() == '停止重连'
            assert fake_tray._items()[3]['enabled'].unpack() is True
        finally:
            app.request_quit()
            pump(lambda: app.window is None, timeout=5.0, msg='app failed to quit cleanly')
    print('[PASS] 11. GTK4 UI, Tray, settings persistence, and Keyring safety across reconnect verified')


if __name__ == '__main__':
    run_client_tests()
    run_ui_and_keyring_tests()
    print('\nALL 11 AUTO-RECONNECT TESTS PASSED!')
