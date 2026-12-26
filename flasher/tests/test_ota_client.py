import hashlib
import importlib.util
import struct
import unittest

from firmware_fixtures import boot_fit
import tempfile
import shutil
import subprocess
import types
from unittest.mock import AsyncMock, patch
import zlib
from pathlib import Path

spec = importlib.util.spec_from_file_location('bmc_ota', Path(__file__).resolve().parents[1] / 'bmc_ota.py')
ota = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ota)


class ProtocolTests(unittest.TestCase):
    def test_acknowledged_upload_uses_negotiated_mtu(self):
        session = ota._load_ble_session()
        characteristic = types.SimpleNamespace(max_write_without_response_size=20)
        services = types.SimpleNamespace(get_characteristic=lambda _: characteristic)
        raw = types.SimpleNamespace(services=services, mtu_size=247)
        client = session.EncryptedBleClient(raw, crypto=object(), bond_store=object())
        self.assertEqual(client.max_plaintext_chunk(ota.UPLOAD), 224)
        self.assertEqual(client.max_plaintext_chunk(session.UART_RX_UUID), 1)
        raw.mtu_size = 128
        self.assertEqual(client.max_plaintext_chunk(ota.UPLOAD), 105)
        raw.mtu_size = 517
        self.assertEqual(client.max_plaintext_chunk(ota.UPLOAD), 224)

    def test_bmc_image_and_stage_boundaries(self):
        self.assertEqual(ota.TARGETS['bmc'], 7)
        for size in (288, 0x180000, 0x1e0000):
            ota.validate_image(b'\xe9' + bytes(size - 1), 7)
        for data in (b'', b'\xe9' + bytes(286), bytes(288), b'\xe9' + bytes(0x1e0000)):
            with self.assertRaises(ValueError):
                ota.validate_image(data, 7)
        self.assertEqual(ota.status(struct.pack('<8I', ota.MAGIC, 1, 1, 288, 288, 4, 0, 3))['stage'], 3)

    def test_removed_touch_target(self):
        self.assertNotIn("touch",ota.TARGETS)
        for size in (4,63488):
            with self.assertRaises(ValueError):
                list(ota.image_frames(bytes(size),6,42))

    def test_frame_stream_and_fragment_reassembly(self):
        data = bytes(range(256)) * 20
        packets = list(ota.image_frames(data, 5, 123))
        received = bytearray()
        for seq, packet in enumerate(packets, 1):
            self.assertEqual(len(packet), 2052)
            self.assertEqual(zlib.crc32(packet[:2048]), struct.unpack_from('<I', packet, 2048)[0])
            magic, op, session, actual_seq, offset, length, _, _ = struct.unpack_from('<8I', packet)
            self.assertEqual((magic, session, actual_seq), (ota.MAGIC, 123, seq))
            rebuilt = bytearray()
            for part in ota.fragments(packet):
                self.assertLessEqual(len(part), 20)
                self.assertEqual(struct.unpack_from('<I', part)[0], len(rebuilt))
                rebuilt.extend(part[4:])
            self.assertEqual(rebuilt, packet)
            if op == 11:
                self.assertEqual(offset, len(received))
                received.extend(packet[32:32 + length])
        self.assertEqual(received, data)
        self.assertEqual(struct.unpack_from('<I', packets[-1], 4)[0], 12)

    def test_reject_invalid_inputs(self):
        for target, data in [(0, b'x'), (4, b''), (3, bytes((1 << 20) + 1))]:
            with self.assertRaises(ValueError):
                list(ota.image_frames(data, target, 1))
        with self.assertRaises(ValueError):
            ota.status(bytes(32))
        with self.assertRaises(ValueError):
            ota.status(struct.pack('<8I', ota.MAGIC, 1, 1, 0, 1, 3, 0, 2))


class FakeClient:
    is_connected = True

    def __init__(self, complete=True):
        self.s = [ota.MAGIC, 0, 0, 0, 0, 0, 0, 2]
        self.buffer = bytearray()
        self.writes = 0
        self.complete = complete

    async def read_gatt_char(self, uuid):
        return struct.pack('<8I', *self.s)

    async def write_gatt_char(self, uuid, part, response):
        self.writes += 1
        offset = struct.unpack_from('<I', part)[0]
        if offset == 0:
            self.buffer.clear()
        assert offset == len(self.buffer)
        self.buffer.extend(part[4:])
        if len(self.buffer) == 2052:
            _, op, session, seq, offset, length, _, _ = struct.unpack_from('<8I', self.buffer)
            self.s = [ota.MAGIC, session, seq, offset + (length if op == 11 else 0), 0, 4 if op == 12 and self.complete else 3, 0, 2]


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_bmc_end_requires_full_durability(self):
        data = b'\xe9' + bytes(287)
        for cls in (ota.Uploader, ota.HttpUploader):
            for durable in (0, 287, 288):
                uploader = object.__new__(cls)
                uploader.progress = lambda _: None
                async def send(packet):
                    return {'durable': durable}
                uploader.send = send
                uploader.send_batch = lambda packets: send(packets[-1])
                if durable == len(data):
                    await uploader.upload(data, 7)
                else:
                    with self.assertRaisesRegex(RuntimeError, '持久化'):
                        await uploader.upload(data, 7)

    async def test_opensbi_end_requires_full_durability(self):
        for cls in (ota.Uploader, ota.HttpUploader):
            for durable in (0, 4):
                uploader = object.__new__(cls)
                uploader.progress = lambda _: None
                async def limit(target):
                    return 16
                uploader.image_batch_limit = limit
                async def send(packet):
                    return {'durable': durable}
                uploader.send = send
                uploader.send_batch = lambda packets: send(packets[-1])
                if durable:
                    await uploader.upload(b'SBI!', 3)
                else:
                    with self.assertRaisesRegex(RuntimeError, '持久化'):
                        await uploader.upload(b'SBI!', 3)

    async def test_complete_and_duplicate_ack(self):
        client = FakeClient()
        uploader = ota.Uploader(client, timeout=1, progress=lambda _: None)
        packets = list(ota.image_frames(b'abc', 5, 42))
        for packet in packets:
            await uploader.send(packet)
        writes = client.writes
        await uploader.send(packets[-1])
        self.assertEqual(client.writes, writes)

    async def test_disconnect_after_device_ack_queries_before_resend(self):
        class DisconnectAfterAck(FakeClient):
            dropped = False

            async def connect(self):
                self.is_connected = True

            async def write_gatt_char(self, *args, **kwargs):
                await super().write_gatt_char(*args, **kwargs)
                if len(self.buffer) == 2052 and not self.dropped:
                    self.dropped = True
                    self.is_connected = False
                    raise RuntimeError('模拟 BLE 链路断开')

        client = DisconnectAfterAck()
        uploader = ota.Uploader(client, timeout=2, progress=lambda _: None)
        packet = next(ota.image_frames(b'abc', 5, 42))
        await uploader.send(packet)
        self.assertEqual(client.writes, len(list(ota.fragments(packet))))

    async def test_att_write_is_not_completion(self):
        client = FakeClient(complete=False)
        uploader = ota.Uploader(client, timeout=1, progress=lambda _: None)
        with self.assertRaisesRegex(RuntimeError, 'END'):
            for packet in ota.image_frames(b'abc', 5, 42):
                await uploader.send(packet)


class TransactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_bmc_preflight_rejects_before_maintenance_or_upload(self):
        small = b"\xe9" + bytes(287)
        tagged = small + b"EPN-LAY2"
        large = tagged.ljust(0x180001, b"\xff")
        known = {"bmc_layout": 2, "bmc_slot_size": 0x1e0000}
        for info, data in (({}, large), (known, small), (known, small + b"EPN-MIG2"),
                           (dict(known,bmc_migration=1),tagged), (dict(known,bmc_layout=0),tagged),
                           (dict(known,bmc_slot_size=0x180000),tagged), ({"bmc_layout": 2},large)):
            with self.subTest(info=info, size=len(data)):
                ble = ota.Uploader(None)
                ble.control = AsyncMock(return_value=ota.json.dumps(info))
                with self.assertRaises(ValueError):
                    await ota.update_transaction(ble, types.SimpleNamespace(boot=False), [(data,7),(b'fit',1)])
                ble.control.assert_awaited_once_with("device-info")
                http = ota.HttpUploader("http://127.0.0.1", "test")
                self.addCleanup(http.close)
                http.request = AsyncMock(return_value=ota.json.dumps(info).encode())
                with self.assertRaises(ValueError):
                    await ota.update_transaction(http, types.SimpleNamespace(boot=False), [(data,7),(b'fit',1)])
                http.request.assert_awaited_once_with("GET","/v1/bmc/firmware")
        for info, data in (({},small), ({},tagged), (known,large)):
            ota.esp.layout.validate_reported_target(data, info)

    async def test_bmc_reboot_disconnect_reports_committed_and_does_not_retry(self):
        events = []
        class Updater:
            check_bmc = AsyncMock()
            async def control(self, command):
                events.append(command)
                if command == 'ota-reboot':
                    raise OSError('connection lost during reboot')
            async def wait_stage(self, stage):
                pass
            async def upload(self, data, target):
                events.append(target)
        with self.assertRaisesRegex(RuntimeError, '已提交.*不会自动重发'):
            await ota.update_transaction(Updater(), types.SimpleNamespace(boot=True), [(b'app', 7), (b'boot', 1)])
        self.assertEqual(events, ['ota-bmc', 7, 'ota', 1, 'ota-finish', 'ota-reboot'])

    async def test_lost_finish_keeps_the_last_receipt_and_never_restarts(self):
        import contextlib
        import io
        events = []

        class Updater:
            client = types.SimpleNamespace(device_id="aabbccddeeff")
            check_bmc = AsyncMock()

            async def control(self, command):
                events.append(command)
                if command == "ota-finish":
                    raise TimeoutError("lost")

            async def wait_stage(self, stage):
                pass

            async def upload(self, data, target):
                events.append(target)
                return 82 if target == 7 else 99

        with contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(RuntimeError, "提交结果未知.*ota-status.*不要重新上传"):
                await ota.update_transaction(Updater(), types.SimpleNamespace(boot=True), [(b'app', 7), (b'boot', 1)])
        self.assertEqual(events, ["ota-bmc", 7, "ota", 1, "ota-finish"])
        self.assertIn("--device-id aabbccddeeff --target combined --session 99 --size 4", output.getvalue())

    async def test_bmc_no_boot_only_commits(self):
        events = []
        class Updater:
            check_bmc = AsyncMock()
            async def control(self, command):
                events.append(command)
            async def wait_stage(self, stage):
                pass
            async def upload(self, data, target):
                pass
        await ota.update_transaction(Updater(), types.SimpleNamespace(boot=False), [(b'app', 7)])
        self.assertEqual(events, ['ota-bmc', 'ota-finish'])

    async def test_mixed_transaction_over_ble_and_http_wire_clients(self):
        for transport in ('ble', 'http'):
            for fail_target in (None, 7, 3):
                with self.subTest(transport=transport, fail_target=fail_target):
                    events = []
                    class Device:
                        is_connected = True
                        def __init__(self):
                            self.state = [ota.MAGIC, 0, 0, 0, 0, 0, 0, 0]
                            self.reply = b''
                            self.buffer = bytearray()
                            self.target = None
                        def control(self, command):
                            if command == 'device-info':
                                self.reply = b'OK {}'
                                return
                            events.append(command)
                            self.reply = ('OK ' + command).encode()
                            if command in ('ota-bmc', 'ota'):
                                self.state = [ota.MAGIC, 0, 0, 0, 0, 0, 0, 3 if command == 'ota-bmc' else 2]
                        def receive(self, packet):
                            _, op, session, seq, offset, length, _, _ = struct.unpack_from('<8I', packet)
                            if op == 10:
                                self.target = struct.unpack_from('<I', packet, 36)[0]
                            consumed = offset + (length if op == 11 else 0)
                            durable = consumed if op == 12 else 0
                            error = 9 if op == 12 and self.target == fail_target else 0
                            stage = 3 if self.target == 7 else 2
                            self.state = [ota.MAGIC, session, seq, consumed, durable, 5 if error else (4 if op == 12 else 3), error, stage]
                            if op == 12:
                                events.append(self.target)
                        async def read_gatt_char(self, uuid):
                            return self.reply if uuid == ota.CONTROL else struct.pack('<8I', *self.state)
                        async def write_gatt_char(self, uuid, data, response):
                            if uuid == ota.CONTROL:
                                self.control(data.decode())
                                return
                            offset = struct.unpack_from('<I', data)[0]
                            if not offset:
                                self.buffer.clear()
                            self.buffer.extend(data[4:])
                            if len(self.buffer) == 2052:
                                self.receive(self.buffer)
                        async def request(self, method, path, data=None):
                            if path == '/v1/bmc/firmware':
                                return b'{}'
                            if path == '/v1/control':
                                self.control(data.decode())
                                return self.reply
                            if method == 'POST':
                                for start in range(0, len(data), 2052):
                                    self.receive(data[start:start + 2052])
                            return struct.pack('<8I', *self.state)
                    device = Device()
                    if transport == 'ble':
                        uploader = ota.Uploader(device, timeout=1, progress=lambda _: None)
                    else:
                        uploader = ota.HttpUploader('http://127.0.0.1', 'test', timeout=1, progress=lambda _: None)
                        self.addCleanup(uploader.close)
                        uploader.request = device.request
                    images = [(b'boot', 1), (b'SBI!', 3), (b'\xe9' + bytes(287), 7)]
                    with patch.object(ota.asyncio, 'sleep', return_value=None):
                        if fail_target is not None:
                            with self.assertRaisesRegex(RuntimeError, '设备错误'):
                                await ota.update_transaction(uploader, types.SimpleNamespace(boot=True), images)
                            self.assertNotIn('ota-finish', events)
                            self.assertNotIn('ota-reboot', events)
                        else:
                            await ota.update_transaction(uploader, types.SimpleNamespace(boot=True), images)
                            self.assertEqual(events, ['ota-bmc', 7, 'ota', 1, 3, 'ota-finish', 'ota-reboot'])

    async def test_bmc_mixed_transaction_order_and_failure(self):
        for targets in ((7,), (1, 3, 7)):
            for fail_target in (None, *targets, 'ota-finish'):
                events = []
                class Updater:
                    check_bmc = AsyncMock()
                    async def control(self, command):
                        events.append(command)
                        if command == fail_target:
                            raise RuntimeError('failed')
                    async def wait_stage(self, stage):
                        events.append(('stage', stage))
                    async def upload(self, data, target):
                        events.append(('image', target))
                        if target == fail_target:
                            raise RuntimeError('failed')
                operation = ota.update_transaction(Updater(), types.SimpleNamespace(boot=True), [(b'image', target) for target in targets])
                if fail_target is not None:
                    with self.assertRaisesRegex(RuntimeError, 'failed'):
                        await operation
                    self.assertNotIn('ota-reboot', events)
                    if fail_target != 'ota-finish':
                        self.assertNotIn('ota-finish', events)
                else:
                    await operation
                    expected = ['ota-bmc', ('stage', 3), ('image', 7)]
                    if len(targets) > 1:
                        expected += ['ota', ('stage', 2), ('image', 1), ('image', 3)]
                    self.assertEqual(events, expected + ['ota-finish', 'ota-reboot'])

    async def test_bmc_only_needs_no_fit_and_invalid_other_image_prevents_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            bmc = Path(directory) / 'bmc.bin'
            touch = Path(directory) / 'touch.bin'
            bmc.write_bytes(b'\xe9' + bytes(287))
            touch.write_bytes(b'bad')
            args = types.SimpleNamespace(target='bmc', image=bmc, extra_images=[], sha256=None,
                                         boot=False, url='http://device', token='secret', timeout=1)
            with patch.object(ota, 'update_transaction') as transaction, patch.object(ota, 'HttpUploader'):
                await ota.run(args)
                self.assertEqual(transaction.call_args.args[2], [(bmc.read_bytes(), 7)])
                transaction.reset_mock()
                args.extra_images = [f'touch={touch}']
                with self.assertRaisesRegex(ValueError, '--image'):
                    await ota.run(args)
                transaction.assert_not_called()

    async def test_previous_bmc_stage_is_never_inherited_by_nand_only(self):
        for states, result in [([False, False], ['ota', 'ota-finish']),
                               ([True, False, False], ['ota-abort', 'ota', 'ota-finish']),
                               ([True, True], ['ota-abort']), ([False, True], ['ota'])]:
            with self.subTest(states=states):
                events = []
                uploader = ota.Uploader(None)
                async def control(command):
                    if command == 'ota-status':
                        return f'bmc_staged={int(states.pop(0))} bmc_committed=0'
                    events.append(command)
                uploader.control = control
                uploader.wait_stage = AsyncMock()
                uploader.upload = AsyncMock()
                operation = ota.update_transaction(uploader, types.SimpleNamespace(boot=False), [(b'fit', 1)])
                if 'ota-finish' in result:
                    await operation
                else:
                    with self.assertRaises(RuntimeError):
                        await operation
                self.assertEqual(events, result)
                self.assertFalse(states)

    async def test_combination_reply_binds_session_and_digest(self):
        for capable in (False, True):
            uploader = ota.HttpUploader('http://192.0.2.1', 'test')
            self.addCleanup(uploader.close)
            events = []
            async def request(method, path, body=None):
                if path == '/v1/bmc/firmware':
                    return b'{}'
                self.assertEqual(path, '/v1/control')
                events.append(body.decode())
                return b'OK ota-bmc: ESP_OK combine=1' if capable else b'OK ota-bmc: ESP_OK'
            uploader.request = request
            uploader.upload = AsyncMock(return_value=99)
            uploader.wait_stage = AsyncMock()
            await ota.update_transaction(uploader, types.SimpleNamespace(boot=False),
                                         [(b'bmc', 7), (b'boot', 1), (b'sbi', 3)])
            command = 'ota-combine 00000063 5 ' + hashlib.sha256(b'bmc').hexdigest() if capable else 'ota'
            self.assertEqual(events, ['ota-bmc', command, 'ota-finish'])

    async def test_http_stage_flags_are_required(self):
        uploader = ota.HttpUploader('http://192.0.2.1', 'test')
        self.addCleanup(uploader.close)
        for bad in (b'{}', b'{"staged":0,"committed":false}', b'{"staged":true,"committed":true}'):
            uploader.request = AsyncMock(return_value=bad)
            with self.assertRaises(RuntimeError):
                await uploader.bmc_staged()
        uploader.request = AsyncMock(return_value=b'{"staged":true,"committed":false}')
        self.assertTrue(await uploader.bmc_staged())

    async def test_opensbi_only_transaction_success_and_failure(self):
        for fail in (False, True):
            events = []
            class Updater:
                async def bmc_staged(self):
                    return False

                async def control(self, command):
                    events.append(command)
                async def wait_stage(self, stage):
                    events.append(('stage', stage))
                async def upload(self, data, target):
                    events.append(('image', target))
                    if target == 3 and fail:
                        raise RuntimeError('OpenSBI readback failed')
            args = types.SimpleNamespace(boot=False)
            if fail:
                with self.assertRaisesRegex(RuntimeError, 'OpenSBI'):
                    await ota.update_transaction(Updater(), args, [(b'SBI!', 3)])
                self.assertNotIn('ota-finish', events)
            else:
                await ota.update_transaction(Updater(), args, [(b'SBI!', 3)])
                self.assertEqual(events, ['ota', ('stage', 2), ('image', 3), 'ota-finish'])

    async def test_mtu_checked_before_ota_control(self):
        for negotiated, succeeds in ((23, False), (247, True)):
            events = []

            class Client:
                mtu_size = 23

                def __init__(self, *args, **kwargs):
                    self._backend = types.SimpleNamespace(_acquire_mtu=self.acquire)

                async def acquire(self):
                    events.append('mtu')
                    self.mtu_size = negotiated

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    pass

                async def write_gatt_char(self, uuid, data, response):
                    events.append(data.decode())
                    raise RuntimeError('reached control')

            with tempfile.TemporaryDirectory() as directory:
                args = types.SimpleNamespace(address='fake', timeout=1, att_payload=244)
                passthrough = types.SimpleNamespace(EncryptedBleClient=lambda raw, **_kw: raw)
                with patch.object(ota, 'load_images', return_value=[(b'test', 5)]), \
                        patch.object(ota, '_load_ble_session', return_value=passthrough), \
                        patch.dict('sys.modules', {'bleak': types.SimpleNamespace(BleakClient=Client)}):
                    with self.assertRaisesRegex(RuntimeError if succeeds else ValueError, 'reached control' if succeeds else '尚未开始 OTA'):
                        await ota.run(args)
                self.assertEqual(events, ['mtu', 'ota'] if succeeds else ['mtu'])

    async def test_multi_image_finishes_only_once(self):
        events = []

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        class Updater:
            async def bmc_staged(self):
                return False

            def __init__(self, *args):
                pass

            async def control(self, command):
                events.append(command)

            async def wait_stage(self, stage):
                events.append(('stage', stage))

            async def upload(self, data, target):
                events.append(('image', target))

        with tempfile.TemporaryDirectory() as directory:
            boot = Path(directory) / 'boot'
            rootfs = Path(directory) / 'rootfs'
            boot.write_bytes(boot_fit())
            rootfs.write_bytes(bytes(128 << 10))
            args = types.SimpleNamespace(target=None, image=None, extra_images=[f'boot={boot}', f'rootfs={rootfs}'], sha256=None, boot=True, address='fake', timeout=1, att_payload=20)
            passthrough = types.SimpleNamespace(EncryptedBleClient=lambda raw, **_kw: raw)
            with patch.object(ota, '_load_ble_session', return_value=passthrough), \
                    patch.dict('sys.modules', {'bleak': types.SimpleNamespace(BleakClient=Client)}), patch.object(ota, 'Uploader', Updater):
                await ota.run(args)
            self.assertEqual(events, ['ota', ('stage', 2), ('image', 1), ('image', 2), 'ota-finish', 'boot'])
            rootfs.write_bytes(b'not aligned')
            with self.assertRaisesRegex(ValueError, '128 KiB'):
                ota.load_images(args)


class CliTests(unittest.TestCase):
    def test_bmc_payload_limit_checked_before_run(self):
        for payload in (4, 245, 512):
            with patch('sys.argv', ['bmc_ota.py', 'verify', 'test.bin', '--att-payload', str(payload)]), patch.object(ota, 'run') as run:
                with self.assertRaises(SystemExit) as caught:
                    ota.main()
                self.assertEqual(caught.exception.code, 2)
                run.assert_not_called()
        with self.assertRaisesRegex(ValueError, '5..244'):
            ota.Uploader(FakeClient(), att_payload=245)

    def test_boot_needs_only_image(self):
        async def check(args):
            self.assertEqual(args.target, "boot")
        with patch('sys.argv', ['bmc_ota.py', 'boot', 'boot.bin']), patch.object(ota, 'run', check):
            ota.main()


if __name__ == '__main__':
    unittest.main()
