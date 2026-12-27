import asyncio
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool
from epntool_monitor import monitor


@unittest.skipUnless(shutil.which("tmux"), "需要 tmux")
class MonitorTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_real_panes_single_ble_client_and_app_only_input(self):
        finished = asyncio.Event()
        writes = []

        class Client:
            is_connected = True
            services = Mock(get_characteristic=Mock(return_value=Mock(max_write_without_response_size=20)))
            subscriptions = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *ignored):
                pass

            async def start_notify(self, characteristic, callback):
                self.subscriptions[characteristic] = callback
                callback(None, b"APP-PROBE\r\n" if characteristic == epntool.UART_TX else b"BMC-PROBE\r\n")

            async def write_gatt_char(self, characteristic, data, **ignored):
                if characteristic == epntool.UART_RX:
                    writes.append(data)
                elif data == b"uart-replay":
                    self.subscriptions[epntool.UART_TX](None, b"APP-PROBE\r\n")
                elif data == b"log-replay":
                    self.subscriptions[epntool.LOG](None, b"BMC-PROBE\r\n")

            async def read_gatt_char(self, characteristic):
                return b"OK replay"

        class Attachment:
            async def wait(self):
                await finished.wait()
                return 0

        factory = Mock(return_value=Client())
        session = f"epntool-{os.getpid()}"

        def tmux(*arguments):
            return subprocess.check_output(["tmux", "-L", session, *arguments], text=True)

        async def inspect_panes():
            try:
                for attempt in range(40):
                    await asyncio.sleep(.05)
                    app = tmux("capture-pane", "-p", "-t", f"{session}:0.0")
                    bmc = tmux("capture-pane", "-p", "-t", f"{session}:0.1")
                    if "APP-PROBE" in app and "BMC-PROBE" in bmc:
                        break
                self.assertIn("APP-PROBE", app)
                self.assertNotIn("BMC-PROBE", app)
                self.assertIn("BMC-PROBE", bmc)
                tmux("send-keys", "-t", f"{session}:0.0", "-l", "app-input")
                tmux("send-keys", "-t", f"{session}:0.1", "-l", "bmc-input")
                for attempt in range(40):
                    if b"app-input" in b"".join(writes):
                        break
                    await asyncio.sleep(.05)
                self.assertIn(b"app-input", b"".join(writes))
                self.assertNotIn(b"bmc-input", b"".join(writes))
            finally:
                finished.set()

        with tempfile.TemporaryDirectory() as directory:
            args = epntool.parser().parse_args(["monitor", "--mac", "test", "--log-dir", directory])
            inspection = None

            async def attach(*arguments, **keywords):
                nonlocal inspection
                inspection = asyncio.create_task(inspect_panes())
                return Attachment()

            with patch.object(epntool, "connect_device", factory), patch("epntool_monitor.asyncio.create_subprocess_exec", side_effect=attach):
                await asyncio.wait_for(monitor(args), 10)
                await inspection
            factory.assert_called_once()
            logs = list(Path(directory).glob("*.log"))
            self.assertEqual(len(logs), 2)
            self.assertEqual(next(path for path in logs if path.name.endswith("-app.log")).read_bytes(), b"APP-PROBE\r\n")
            self.assertEqual(next(path for path in logs if path.name.endswith("-bmc.log")).read_bytes(), b"BMC-PROBE\r\n")
        result = subprocess.run(["tmux", "-L", session, "has-session"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
