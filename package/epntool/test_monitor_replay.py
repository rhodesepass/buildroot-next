"""Exercise both history requests and notification timing without a BLE adapter."""
from pathlib import Path
import asyncio
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool
from epntool_monitor import subscribe_history


class HistoryClient:
    def __init__(self, early=False, fail=None):
        self.early = early
        self.fail = fail
        self.events = []
        self.callbacks = {}

    async def write_gatt_char(self, uuid, data, *, response):
        assert uuid == epntool.CONTROL and response
        self.events.append(data.decode())
        if self.early and data.decode() != self.fail:
            stream = epntool.UART_TX if data == b"uart-replay" else epntool.LOG
            self.callbacks[stream](stream, b"head")

    async def read_gatt_char(self, uuid):
        assert uuid == epntool.CONTROL
        failed = self.events[-1] == self.fail
        self.events.append("error" if failed else "ok")
        return b"ERR replay" if failed else b"OK replay"

    async def start_notify(self, uuid, callback):
        self.events.append(uuid)
        if uuid == self.fail:
            raise OSError("subscribe failed")
        self.callbacks[uuid] = callback
        if self.early:
            callback(uuid, b"head")


class HistoryTest(unittest.IsolatedAsyncioTestCase):
    order = [epntool.UART_TX, epntool.LOG, "uart-replay", "ok", "log-replay", "ok"]

    async def check_session(self, client):
        app, bmc = [], []
        await subscribe_history(client, lambda _, data: app.append(data),
                                lambda _, data: bmc.append(data), timeout=1)
        self.assertEqual(client.events, self.order)
        client.callbacks[epntool.LOG](None, b"log")
        client.callbacks[epntool.UART_TX](None, b"uart")
        prefix = [b"head"] if client.early else []
        self.assertEqual(app, prefix + [b"uart"])
        self.assertEqual(bmc, prefix + [b"log"])

    async def test_normal_delivery(self):
        await self.check_session(HistoryClient())

    async def test_delivery_inside_start_notify(self):
        await self.check_session(HistoryClient(early=True))

    async def test_rejected_replay_stops_then_reconnects(self):
        for command in ("uart-replay", "log-replay"):
            with self.subTest(command=command):
                failed = HistoryClient(fail=command)
                with self.assertRaisesRegex(RuntimeError, command):
                    await self.check_session(failed)
                self.assertEqual(failed.events, self.order[:self.order.index(command) + 1] + ["error"])
                self.assertEqual(set(failed.callbacks), {epntool.UART_TX, epntool.LOG})
                await self.check_session(HistoryClient(early=True))

    async def test_full_startup_window_keeps_live_stream_without_rewinding(self):
        client = HistoryClient()
        start = client.start_notify

        async def backlog(uuid, receive):
            await start(uuid, receive)
            if uuid == epntool.UART_TX:
                receive(None, b"x" * 4095)
                receive(None, b"yz")
                receive(None, b"live")

        client.start_notify = backlog
        app = []
        await subscribe_history(client, lambda _, data: app.append(data), lambda *_: None, 1)
        self.assertEqual(b"".join(app), b"x" * 4095 + b"yzlive")
        self.assertEqual(client.events, [epntool.UART_TX, epntool.LOG, "log-replay", "ok"])

    async def test_slow_continuous_output_does_not_defer_attach_forever(self):
        client = HistoryClient()
        app = []

        async def send():
            while epntool.UART_TX not in client.callbacks:
                await asyncio.sleep(0)
            for _ in range(23):
                client.callbacks[epntool.UART_TX](None, b"x")
                await asyncio.sleep(.1)

        await asyncio.wait_for(asyncio.gather(
            subscribe_history(client, lambda _, data: app.append(data), lambda *_: None, 1), send()), 4)
        self.assertEqual(b"".join(app), b"x" * 23)
        self.assertNotIn("uart-replay", client.events)
        self.assertIn("log-replay", client.events)

    async def test_subscription_failure_stops_then_reconnects(self):
        for uuid in (epntool.UART_TX, epntool.LOG):
            with self.subTest(uuid=uuid):
                failed = HistoryClient(early=True, fail=uuid)
                with self.assertRaisesRegex(OSError, "subscribe failed"):
                    await self.check_session(failed)
                self.assertEqual(failed.events, self.order[:self.order.index(uuid) + 1])
                await self.check_session(HistoryClient(early=True))


if __name__ == "__main__":
    unittest.main()
