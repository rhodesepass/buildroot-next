"""一个 BLE 连接服务两个 tmux 窗格，只有 APP 窗格能写 UART。"""

import asyncio
from contextlib import ExitStack
from datetime import datetime
import os
from pathlib import Path
import select
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import tty


def pane(endpoint, channel):
    saved = termios.tcgetattr(sys.stdin.fileno())
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(endpoint)
            print(f"{channel.upper()} {'读写终端' if channel == 'app' else '只读日志'}；Ctrl-a d 退出监视", flush=True)
            tty.setraw(sys.stdin.fileno())
            while True:
                ready, _, _ = select.select([connection, sys.stdin], [], [])
                if connection in ready:
                    data = connection.recv(65536)
                    if not data:
                        return 0
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                if sys.stdin in ready:
                    data = os.read(sys.stdin.fileno(), 244)
                    if not data:
                        return 0
                    if channel == "app":
                        connection.sendall(data)
    finally:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved)


class HistoryReceiver:
    """Separate the initial unsolicited backlog from the requested replay."""

    def __init__(self, receive):
        self.receive = receive
        self.pending = bytearray()
        self.last = 0

    def __call__(self, sender, data):
        if self.pending is None:
            self.receive(sender, data)
            return
        self.last = asyncio.get_running_loop().time()
        self.pending.extend(data)
        # Rewinding a busy stream can discard data beyond the smaller history
        # window or deliver it twice. Keep the original stream in that case.
        if len(self.pending) >= 4096:
            self.forward()

    def forward(self):
        data, self.pending = self.pending, None
        if data:
            self.receive(None, bytes(data))


async def subscribe_history(client, app_receiver, bmc_receiver, timeout):
    from epntool import control, LOG, UART_TX

    app, bmc = HistoryReceiver(app_receiver), HistoryReceiver(bmc_receiver)
    await client.start_notify(UART_TX, app)
    await client.start_notify(LOG, bmc)
    # Notifications can start before BlueZ has finished installing the two
    # subscriptions. Request the history only once both callbacks are ready.
    now = asyncio.get_running_loop().time
    start = now()
    quiet = .3
    for stream, request in ((app, "uart-replay"), (bmc, "log-replay")):
        while stream.pending is not None:
            remaining = max(start, stream.last) + quiet - now()
            if remaining <= 0:
                # Replay can arrive inside the command, before its acknowledgement.
                stream.pending = None
                await control(client, request, timeout)
                break
            if now() >= start + 2:
                stream.forward()
                break
            await asyncio.sleep(min(remaining, start + 2 - now()))


async def monitor(args):
    from epntool import connect_device, UART_RX
    session = f"epntool-{os.getpid()}"

    def tmux(*arguments, check=True):
        result = subprocess.run(["tmux", "-L", session, *arguments],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if check and result.returncode:
            raise RuntimeError(f"tmux：{result.stderr.decode(errors='replace').strip()}")
        return result

    with tempfile.TemporaryDirectory(prefix="epntool-") as directory, ExitStack() as stack:
        endpoints = {name: str(Path(directory) / name) for name in ("app", "bmc")}
        queues = {name: asyncio.Queue(maxsize=1024) for name in endpoints}
        connected = {name: asyncio.Event() for name in endpoints}
        stop = asyncio.Event()
        failures = []
        tasks = set()
        sinks = {}
        if args.log_dir:
            args.log_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            for name in endpoints:
                sinks[name] = stack.enter_context(open(args.log_dir / f"{stamp}-{name}.log", "ab", buffering=0))

        async with connect_device(args, disconnected_callback=lambda _client: stop.set()) as client:
            async def serve(reader, writer, channel):
                task = asyncio.current_task()
                tasks.add(task)
                if connected[channel].is_set():
                    writer.close()
                    await writer.wait_closed()
                    tasks.discard(task)
                    return
                connected[channel].set()

                async def output():
                    while True:
                        writer.write(await queues[channel].get())
                        await writer.drain()

                output_task = asyncio.create_task(output())
                try:
                    while data := await reader.read(224):
                        if channel == "app":
                            max_chunk = getattr(client, "max_plaintext_chunk", None)
                            if callable(max_chunk):
                                maximum = max_chunk(UART_RX)
                            else:
                                characteristic = client.services.get_characteristic(UART_RX)
                                maximum = min(224, max(1, characteristic.max_write_without_response_size - 20))
                            for offset in range(0, len(data), maximum):
                                await client.write_gatt_char(UART_RX, data[offset:offset + maximum], response=True)
                except Exception as error:
                    failures.append(error)
                finally:
                    stop.set()
                    output_task.cancel()
                    await asyncio.gather(output_task, return_exceptions=True)
                    writer.close()
                    await writer.wait_closed()
                    tasks.discard(task)

            def receiver(channel):
                def receive(_sender, data):
                    try:
                        if channel in sinks:
                            sinks[channel].write(data)
                        queues[channel].put_nowait(bytes(data))
                    except (OSError, asyncio.QueueFull) as error:
                        failures.append(RuntimeError(f"{channel} 日志保存失败或显示积压：{error}"))
                        stop.set()
                return receive

            servers = []
            attached = None
            waiters = []
            try:
                for channel, endpoint in endpoints.items():
                    async def accept(reader, writer, channel=channel):
                        await serve(reader, writer, channel)
                    servers.append(await asyncio.start_unix_server(accept, path=endpoint))
                entry = Path(__file__).with_name("epntool.py")

                def pane_command(channel):
                    return shlex.join([sys.executable, str(entry), "_pane", endpoints[channel], channel])

                size = shutil.get_terminal_size((100, 30))
                tmux("new-session", "-d", "-s", session, "-x", str(size.columns), "-y", str(size.lines), pane_command("app"))
                tmux("set-option", "-g", "prefix", "C-a")
                tmux("bind-key", "C-a", "send-prefix")
                tmux("split-window", "-v", "-t", session, pane_command("bmc"))
                tmux("select-pane", "-t", f"{session}:0.0")
                await asyncio.wait_for(asyncio.gather(*(event.wait() for event in connected.values())), 10)
                await subscribe_history(client, receiver("app"), receiver("bmc"), args.timeout)
                environment = os.environ.copy()
                environment.pop("TMUX", None)
                attached = await asyncio.create_subprocess_exec("tmux", "-L", session, "attach-session", "-t", session, env=environment)
                waiters = [asyncio.create_task(attached.wait()), asyncio.create_task(stop.wait())]
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                if failures:
                    raise failures[0]
                if not client.is_connected:
                    raise RuntimeError("BLE 连接断开，监视已停止")
            finally:
                for server in servers:
                    server.close()
                tmux("kill-server", check=False)
                if attached:
                    await attached.wait()
                for task in [*tasks, *waiters]:
                    task.cancel()
                await asyncio.gather(*tasks, *waiters, return_exceptions=True)
                for server in servers:
                    await server.wait_closed()
