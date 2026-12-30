"""MyDrClient for Windows. The UI thread never owns a network handle."""
from collections import deque
import ctypes
from pathlib import Path
import sys
import time

from PySide6.QtCore import QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QKeySequence, QShortcut
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMenu, QPlainTextEdit,
                               QPushButton, QSystemTrayIcon, QVBoxLayout, QWidget)

import credentials
import network
from session import Session, validate

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT if getattr(sys, 'frozen', False) else ROOT.parent
APP_ID = 'io.github.Anchirit.MyDrClient.Windows'
NPCAP_DOWNLOAD = 'https://npcap.com/#download'
STATES = {
    'idle': ('待连接', '#677d83', 'idle'),
    'connecting': ('正在认证', '#b57815', 'busy'),
    'retry': ('等待重连', '#b57815', 'busy'),
    'online': ('已连接', '#087d60', 'online'),
    'stopping': ('正在断开', '#677d83', 'busy'),
    'error': ('连接未完成', '#b64940', 'error'),
    'driver': ('需要 Npcap', '#b57815', 'error'),
}


def label(text, name=''):
    widget = QLabel(text)
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def button(text, callback):
    widget = QPushButton(text)
    widget.clicked.connect(callback)
    return widget


class Window(QWidget):
    event_received = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.setObjectName('window')
        self.setWindowTitle('MyDrClient · 校园网')
        self.setWindowIcon(QIcon(str(ASSETS / 'mydrclient.svg')))
        style = (ROOT / 'style.qss').read_text(encoding='utf-8')
        self.setStyleSheet(style.replace('arrow.svg', (ROOT / 'arrow.svg').as_posix()))
        self.setFixedWidth(426)
        self.settings = QSettings('Anchirit', 'MyDrClient')
        self.worker = None
        self.driver_issue = ''
        self.state = 'idle'
        self.quitting = False
        self.history = deque(maxlen=60)
        self.since = 0
        self.retry_at = 0
        self.event_received.connect(self.update_session, Qt.ConnectionType.QueuedConnection)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 21, 24, 16)
        layout.setSpacing(12)
        header = QHBoxLayout()
        brand = QLabel()
        brand.setPixmap(self.windowIcon().pixmap(52, 52))
        header.addWidget(brand)
        header.addSpacing(5)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        titles.addWidget(label('MyDrClient', 'brand'))
        titles.addWidget(label('华南理工大学 · 有线校园网', 'subtitle'))
        header.addLayout(titles, 1)
        layout.addLayout(header)

        row = QHBoxLayout()
        self.dot = label('●', 'dot')
        self.status = label('', 'status')
        self.elapsed = label('', 'elapsed')
        row.addWidget(self.dot)
        row.addWidget(self.status, 1)
        row.addWidget(self.elapsed)
        layout.addLayout(row)

        card = QFrame()
        card.setObjectName('card')
        network_layout = QVBoxLayout(card)
        network_layout.setContentsMargins(15, 9, 15, 14)
        network_layout.setSpacing(7)
        row = QHBoxLayout()
        row.addWidget(label('连接网络', 'section'), 1)
        self.refresh = button('刷新网卡', self.scan)
        row.addWidget(self.refresh)
        self.recheck = button('重新检测', lambda: self.check_driver(manual=True))
        self.recheck.hide()
        row.addWidget(self.recheck)
        network_layout.addLayout(row)
        self.selector = QComboBox()
        self.selector.setMinimumHeight(39)
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.selector.setMinimumContentsLength(12)
        self.selector.currentIndexChanged.connect(self.show_details)
        network_layout.addWidget(self.selector)
        self.details = label('', 'details')
        self.details.setWordWrap(True)
        self.details.setMinimumHeight(40)
        network_layout.addWidget(self.details)
        layout.addWidget(card)

        self.account = QLineEdit(self.settings.value('account', ''))
        self.account.setPlaceholderText('请输入校园网账号')
        self.account.returnPressed.connect(lambda: self.password.setFocus())
        self.account.textEdited.connect(self.account_changed)
        self.password = QLineEdit()
        self.password.setPlaceholderText('请输入密码')
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.returnPressed.connect(self.connect_clicked)
        self.reveal = button('显示', self.toggle_password)
        self.reveal.setCursor(Qt.CursorShape.PointingHandCursor)
        self.password.setTextMargins(0, 0, 48, 0)
        self.reveal.setParent(self.password)
        self.reveal.setGeometry(309, 4, 56, 32)
        for title, field in [('校园网账号', self.account), ('密码', self.password)]:
            caption = label(title, 'section')
            caption.setBuddy(field)
            layout.addWidget(caption)
            field.setFixedHeight(41)
            layout.addWidget(field)
        self.remember = QCheckBox('在 Windows 凭据管理器中保存密码')
        self.remember.setChecked(self.settings.value('remember', False, type=bool))
        self.remember.toggled.connect(self.remember_changed)
        layout.addWidget(self.remember)
        self.message = label('', 'message')
        self.message.setWordWrap(True)
        self.message.setMinimumHeight(42)
        layout.addWidget(self.message)
        self.action = button('连接校园网', self.connect_clicked)
        self.action.setObjectName('connect')
        self.action.setFixedHeight(46)
        layout.addWidget(self.action)
        row = QHBoxLayout()
        row.addWidget(button('连接诊断', self.diagnostics))
        row.addStretch()
        self.background = QCheckBox('关闭时留在托盘')
        self.background.setChecked(self.settings.value('background', True, type=bool))
        self.background.toggled.connect(lambda value: self.settings.setValue('background', value))
        row.addWidget(self.background)
        layout.addLayout(row)

        self.tray = QSystemTrayIcon(self)
        self.menu = QMenu(self)
        self.menu.addAction('显示窗口', self.restore)
        self.tray_action = self.menu.addAction('断开连接', self.disconnect)
        self.menu.addSeparator()
        self.menu.addAction('退出程序', self.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.tray_clicked)
        QShortcut(QKeySequence('Ctrl+Q'), self, self.quit)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(500)
        self.scan()
        self.set_state('idle', '选择已接入校园网的有线网卡，然后登录。')
        self.check_driver()
        if self.remember.isChecked():
            try:
                self.password.setText(credentials.read(self.account.text()))
            except (OSError, UnicodeError):
                if self.state != 'driver':
                    self.note('无法读取已保存的密码，请手动输入。')
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self.adjustSize()
        self.setFixedHeight(self.sizeHint().height())
        (self.password if self.account.text() else self.account).setFocus()

    def scan(self):
        selected = self.selector.currentData()
        guid = selected.guid if selected else self.settings.value('adapter', '')
        self.selector.clear()
        try:
            items = network.adapters()
        except OSError:
            items = []
        for item in items:
            self.selector.addItem(item.name + '  ·  有线', item)
            if item.guid == guid and not item.issue():
                self.selector.setCurrentIndex(self.selector.count() - 1)
        if not items:
            self.selector.addItem('未发现物理有线网卡')
        self.show_details()

    def show_details(self):
        item = self.selector.currentData()
        self.action.setEnabled(self.state != 'stopping' and
                               (self.state == 'driver' or bool(item) or self.worker is not None))
        if item:
            link = '链路已连接' if item.connected else '链路未连接'
            self.details.setText(f'{link}   ·   IPv4  {item.ipv4 or "未配置"}\nMAC  {item.mac.hex(":", 1).upper()}')
            self.selector.setToolTip(item.description)
        else:
            self.details.setText('请检查有线网卡和驱动，然后刷新。')

    def check_driver(self, manual=False):
        try:
            network.load_npcap()
        except network.NpcapError as error:
            if manual or self.state != 'driver' or self.driver_issue != str(error):
                self.driver_issue = str(error)
                self.set_state('driver', self.driver_issue)
            return False
        if self.state == 'driver':
            self.scan()
            self.set_state('idle', 'Npcap 已就绪，请选择有线网卡并登录。')
        return True

    def open_download(self):
        if QDesktopServices.openUrl(QUrl(NPCAP_DOWNLOAD)):
            self.note('请使用默认选项安装 Npcap，完成后点击“重新检测”。')
        else:
            self.note('请在浏览器打开 ' + NPCAP_DOWNLOAD + ' 下载 Npcap。')

    def toggle_password(self):
        hidden = self.password.echoMode() == QLineEdit.EchoMode.Password
        self.password.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
        self.reveal.setText('隐藏' if hidden else '显示')

    def account_changed(self):
        if self.remember.isChecked() and self.password.isModified() is False:
            self.password.clear()

    def remember_changed(self, checked):
        if not checked:
            self.settings.setValue('remember', False)
            try:
                credentials.save('', '')
            except OSError:
                self.note('无法删除旧密码，请在 Windows 凭据管理器中检查。')

    def connect_clicked(self):
        if self.worker:
            self.disconnect()
            return
        if self.state == 'driver':
            self.open_download()
            return
        if not self.check_driver():
            return
        item = self.selector.currentData()
        if not item:
            return
        account, password = self.account.text().strip(), self.password.text()
        problem = validate(account, password)
        if problem:
            self.set_state('error', problem)
            return
        if self.password.echoMode() == QLineEdit.EchoMode.Normal:
            self.toggle_password()
        self.settings.setValue('adapter', item.guid)
        self.worker = Session(item.guid, account, password, self.event_received.emit)
        self.set_state('connecting', '正在检查有线网络…')
        self.worker.start()

    def disconnect(self):
        if self.worker and not self.worker.stop.is_set():
            self.worker.stop.set()
            self.set_state('stopping', '正在结束认证并释放网卡…')

    def update_session(self, kind, value):
        if kind in ('error', 'stopped'):
            self.worker = None
            if self.quitting:
                self.quit()
                return
            self.scan()
            self.set_state('idle' if kind == 'stopped' else 'error', value)
            self.check_driver()
        elif self.worker and not self.worker.stop.is_set():
            if kind == 'adapter':
                self.selector.setItemData(self.selector.currentIndex(), value)
                self.show_details()
            elif kind == 'retry':
                reason, count, delay = value
                self.retry_at = time.monotonic() + delay
                self.set_state('retry', f'{reason} 第 {count} 次重连即将开始。')
            elif kind == 'progress':
                self.note(value)
            else:
                self.set_state(kind, value)
                if kind == 'online':
                    self.settings.setValue('account', self.account.text().strip())
                if kind == 'online' and self.remember.isChecked():
                    try:
                        credentials.save(self.account.text().strip(), self.password.text())
                        self.settings.setValue('remember', True)
                    except OSError:
                        self.note('连接成功，但 Windows 凭据管理器未能保存密码。')

    def note(self, message):
        if self.message.text() != message:
            self.history.append(time.strftime('%H:%M:%S  ') + message)
        self.message.setText(message)
        self.message.setMinimumHeight(max(42, self.message.heightForWidth(378)))
        if self.isVisible():
            self.setFixedHeight(self.sizeHint().height())

    def set_state(self, state, message):
        self.state = state
        title, color, icon = STATES[state]
        self.status.setText(title)
        self.dot.setStyleSheet('color: ' + color)
        self.tray.setIcon(QIcon(str(ASSETS / 'icons' / f'mydrclient-tray-{icon}.svg')))
        self.tray.setToolTip('MyDrClient · ' + title)
        self.note(message)
        self.since = time.monotonic()
        self.elapsed.clear()
        active = self.worker is not None
        needs_driver = state == 'driver'
        self.refresh.setVisible(not needs_driver)
        self.recheck.setVisible(needs_driver)
        for widget in (self.account, self.password, self.selector, self.remember):
            widget.setEnabled(not active and not needs_driver)
        self.refresh.setEnabled(not active)
        text = {'online': '断开连接', 'connecting': '取消连接', 'retry': '停止重连',
                'stopping': '正在断开…', 'driver': '打开 Npcap 官方下载页'}.get(state, '连接校园网')
        self.action.setText(text)
        self.action.setEnabled(state != 'stopping' and (needs_driver or active or bool(self.selector.currentData())))
        self.tray_action.setText(text if active else '断开连接')
        self.tray_action.setEnabled(active and state != 'stopping')

    def tick(self):
        if self.state == 'online':
            seconds = int(time.monotonic() - self.since)
            self.elapsed.setText(f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}')
        elif self.state == 'retry':
            self.elapsed.setText(f'{max(0, int(self.retry_at - time.monotonic() + 0.99))} 秒后重试')
        elif self.worker is None and not self.isHidden() and time.monotonic() - self.since > 5:
            if self.state == 'driver':
                self.check_driver()
            else:
                self.scan()
            self.since = time.monotonic()

    def diagnostics(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('连接诊断')
        dialog.resize(460, 320)
        layout = QVBoxLayout(dialog)
        log = QPlainTextEdit('\n\n'.join(self.history))
        log.setReadOnly(True)
        layout.addWidget(log)
        layout.addWidget(button('关闭', dialog.accept))
        dialog.exec()

    def tray_clicked(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.restore()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        event.ignore()
        if self.background.isChecked() and not self.quitting:
            if self.tray.isVisible() and QSystemTrayIcon.isSystemTrayAvailable():
                self.hide()
            else:
                self.showMinimized()
        else:
            self.quit()

    def quit(self):
        self.quitting = True
        if self.worker:
            self.disconnect()
            return
        self.tray.hide()
        QApplication.quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    # Windows named pipes allow multiple listeners. Hold the mutex for the process lifetime.
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, 'Local\\' + APP_ID)
    if not handle:
        return 1
    if ctypes.get_last_error() == 183:
        client = QLocalSocket()
        client.connectToServer(APP_ID)
        return 0 if client.waitForConnected(1500) else 1
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(APP_ID):
        return 1
    window = Window()

    def activated():
        connection = server.nextPendingConnection()
        if connection:
            connection.deleteLater()
            window.restore()

    server.newConnection.connect(activated)
    window.show()
    result = app.exec()
    if window.worker:
        window.worker.stop.set()
        window.worker.join()
    return result


if __name__ == '__main__':
    sys.exit(main())
