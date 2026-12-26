#!/usr/bin/env python3
"""Watch live espBMCTest short cards on a Linux BlueZ adapter."""
import argparse
import binascii
from pathlib import Path
import sys
import time

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib


ADAPTER = 'org.bluez.Adapter1'
DEVICE = 'org.bluez.Device1'
PROPERTIES = 'org.freedesktop.DBus.Properties'
MANAGER = 'org.freedesktop.DBus.ObjectManager'


def usb_id(adapter):
    for parent in adapter.resolve().parents:
        if (parent / 'idVendor').exists():
            return ':'.join((parent / key).read_text().strip()
                            for key in ('idVendor', 'idProduct'))
    return None


def short_card(data):
    # BlueZ strips the company ID. A short card has a two-byte default icon.
    if (len(data) != 71 or data[0] != 2 or data[1] & ~1 or not any(data[2:10])
            or data[10] != 0 or data[11] + data[12] != len(data) - 17):
        return None
    name = data[13:13 + data[11]]
    if not name.startswith(b'ESP32-S3'):
        return None
    crc = binascii.crc_hqx(data[:-2], 0xffff)
    valid = crc == int.from_bytes(data[-2:], 'little')
    return name.decode('utf-8', 'replace'), valid


def watch(name, seconds, once):
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    node = '/org/bluez/' + name
    obj = bus.get_object('org.bluez', node)
    adapter = dbus.Interface(obj, ADAPTER)
    props = dbus.Interface(obj, PROPERTIES)
    if not props.Get(ADAPTER, 'Powered'):
        sys.exit(f'{name} 未开启，请在 bluetoothctl 选中该控制器后执行 power on')
    loop = GLib.MainLoop()
    received = 0
    levels = {}

    def report(path, data):
        nonlocal received
        if not path.startswith(node + '/'):
            return
        if 'RSSI' in data:
            levels[path] = int(data['RSSI'])
        frame = bytes(data.get('ManufacturerData', {}).get(0xe9a5, []))
        card = short_card(frame)
        if card is None:
            return
        title, valid = card
        print(time.strftime('%H:%M:%S'), name, repr(title), 'RSSI', levels.get(path, '?'),
              'CRC16', 'OK' if valid else 'ERROR', flush=True)
        print('0xe9a5', frame.hex(' '), flush=True)
        if valid:
            received += 1
            if once:
                loop.quit()

    def added(path, interfaces):
        if DEVICE in interfaces:
            report(path, interfaces[DEVICE])

    def changed(interface, data, invalidated, path=None):
        if interface == DEVICE:
            report(path, data)

    def removed(path, interfaces):
        if path == node and ADAPTER in interfaces:
            loop.quit()

    bus.add_signal_receiver(added, 'InterfacesAdded', MANAGER, bus_name='org.bluez')
    bus.add_signal_receiver(removed, 'InterfacesRemoved', MANAGER, bus_name='org.bluez')
    bus.add_signal_receiver(changed, 'PropertiesChanged', PROPERTIES,
                            bus_name='org.bluez', path_keyword='path')
    adapter.SetDiscoveryFilter(dbus.Dictionary({
        'Transport': 'le', 'DuplicateData': dbus.Boolean(True),
    }, signature='sv'))
    adapter.StartDiscovery()
    print(f'正在用 {name} 等待 ESP32-S3 短帧测试卡，按 Ctrl+C 停止', flush=True)
    try:
        if seconds:
            GLib.timeout_add_seconds(seconds, loop.quit)
        loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            adapter.StopDiscovery()
        except dbus.DBusException:
            if (Path('/sys/class/bluetooth') / name).exists():
                raise
    print(f'收到 {received} 条 CRC 正确的实时报告')
    return 0 if received else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adapter', help='例如 hci0，默认自动寻找通行证')
    parser.add_argument('--seconds', type=int, default=0, help='扫描秒数，默认持续扫描')
    parser.add_argument('--once', action='store_true', help='首个有效帧后退出')
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error('扫描时长不能为负数')
    choices = list(Path('/sys/class/bluetooth').glob('hci[0-9]*'))
    if args.adapter:
        matches = [p for p in choices if p.name == args.adapter]
    else:
        matches = [p for p in choices if usb_id(p) == '1d6b:0207']
    if len(matches) != 1:
        parser.error('请先启用通行证的蓝牙适配器模式，或通过 --adapter 指定控制器。'
                     '当前可用 ' + ', '.join(p.name for p in choices))
    print(f'使用 {matches[0].name}，USB ID {usb_id(matches[0]) or "未知"}', flush=True)
    try:
        return watch(matches[0].name, args.seconds, args.once)
    except dbus.DBusException as exc:
        sys.exit(f'BlueZ 调用失败 {exc}')


if __name__ == '__main__':
    sys.exit(main())
