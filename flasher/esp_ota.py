#!/usr/bin/env python3
"""通过已建立的 Wi-Fi 会话更新 ESP32-C3 本体 app。"""
import argparse
import hashlib
import importlib.util
import http.client
import json
import math
import os
import select
import socket
import struct
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SPEC = importlib.util.spec_from_file_location("flash_esp", Path(__file__).with_name("flash_esp.py"))
layout = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(layout)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def endpoint_and_token(url, environ=None):
    environ = os.environ if environ is None else environ
    parts = urlsplit(url)
    if (parts.scheme != 'http' or not parts.hostname or parts.username
            or parts.password or parts.query
            or parts.path not in ('', '/', '/v1/bmc/firmware')):
        raise ValueError('URL 必须是设备 HTTP 根地址或 /v1/bmc/firmware 地址')
    parts.port
    token = environ.get('BMC_TOKEN') or parse_qs(parts.fragment).get('token', [''])[0]
    if not token or any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise ValueError('请设置 BMC_TOKEN，或在 URL fragment 中提供 #token=...')
    return urlunsplit(('http', parts.netloc, '/v1/bmc/firmware', '', '')), token


def validate_image(data):
    if len(data) < 288 or data[0] != 0xe9:
        raise ValueError('不是有效的 ESP app 镜像：至少 288 字节且首字节必须是 0xe9')
    if len(data) > layout.LARGE_LIMIT:
        raise ValueError('ESP app 镜像超过最大 OTA 槽容量')
    if data[288:296] == layout.MIGRATION_MARKER:
        raise ValueError('过渡固件不能通过常规 OTA 安装')


def send_image(connection, data, timeout, progress):
    # C3 的 TCP 窗口可能大于擦写期间的可用堆。限制在途数据，只将最终的 staged 视为成功。
    sock = connection.sock
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
    if sys.platform.startswith('linux'):
        import fcntl
        import termios
    for offset in range(0, len(data), 1024):
        pause = 0.25 if offset == 0 else 0.025 if offset % 4096 == 0 else 0.004
        if select.select([sock], [], [], pause)[0]:
            return
        chunk = data[offset:offset + 1024]
        connection.send(chunk)
        if sys.platform.startswith('linux'):
            deadline = time.monotonic() + timeout
            while struct.unpack('I', fcntl.ioctl(sock, termios.TIOCOUTQ, bytes(4)))[0]:
                if select.select([sock], [], [], 0.004)[0]:
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError
        else:
            time.sleep(0.15)
        sent = offset + len(chunk)
        if progress and (sent % 65536 == 0 or sent == len(data)):
            progress(f'已发送 {sent} / {len(data)} B，等待设备校验')


def request_json(endpoint, token, data=None, timeout=120, progress=None):
    parts = urlsplit(endpoint)
    if parts.scheme != 'http' or not parts.hostname or parts.path != '/v1/bmc/firmware':
        raise ValueError('无效的 ESP 固件地址')
    # 直连当前设备，不经系统代理、不跟随重定向、不自动重发。
    connection = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
    try:
        connection.putrequest('GET' if data is None else 'POST', parts.path)
        connection.putheader('Authorization', 'Bearer ' + token)
        connection.putheader('Accept', 'application/json')
        if data is not None:
            connection.putheader('Content-Type', 'application/octet-stream')
            connection.putheader('Content-Length', str(len(data)))
            connection.putheader('X-SHA256', hashlib.sha256(data).hexdigest())
        connection.endheaders()
        if data is not None:
            send_image(connection, data, timeout, progress)
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f'设备返回 HTTP {response.status}，未确认提交成功')
            body = response.read(16385)
            if len(body) > 16384:
                raise ValueError('设备回复过长')
            result = json.loads(body)
    except (http.client.HTTPException, OSError, ValueError) as exc:
        action = '结果未知，请重新连接 BLE 后查询；不会自动重发' if data is not None else '查询失败'
        raise RuntimeError(action) from exc
    finally:
        connection.close()
    if not isinstance(result, dict):
        raise RuntimeError('设备返回的 JSON 不是对象；未确认成功')
    return result


def control(endpoint, token, command, timeout=120):
    parts = urlsplit(endpoint)
    url = urlunsplit((parts.scheme, parts.netloc, '/v1/control', '', ''))
    request = Request(url, data=command.encode(), headers={
        'Authorization': 'Bearer ' + token, 'Content-Type': 'text/plain'}, method='POST')
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            reply = response.read(8193).decode()
            if response.status != 200 or not reply.startswith('OK ') or len(reply) > 8192:
                raise RuntimeError('控制命令未确认：' + command)
    except HTTPError as exc:
        exc.close()
        raise RuntimeError(f'设备返回 HTTP {exc.code}；控制命令未确认：{command}') from None
    except (URLError, OSError, ValueError) as exc:
        raise RuntimeError(f'{command} 结果未知；请查询状态，不会自动重试') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='BLE 配网返回的设备 URL')
    parser.add_argument('--firmware', type=Path, help='ESP app，例如 images/esp/epass_bmc.bin；省略时只查询')
    parser.add_argument('--commit', action='store_true', help='所有目标更新完成后显式提交 ota-finish')
    parser.add_argument('--reboot', action='store_true', help='显式发送 ota-reboot；设备要求已提交')
    parser.add_argument('--timeout', type=float, default=120, help='HTTP 超时秒数，默认 120')
    args = parser.parse_args(argv)
    try:
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError('timeout 必须大于 0')
        endpoint, token = endpoint_and_token(args.url)
        if args.firmware is None and not (args.commit or args.reboot):
            result = request_json(endpoint, token, timeout=args.timeout)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.firmware is not None:
            data = args.firmware.read_bytes()
            validate_image(data)
            info = request_json(endpoint, token, timeout=args.timeout)
            layout.validate_reported_target(data, info)
            print(f'ESP app: {len(data)} 字节，SHA256={hashlib.sha256(data).hexdigest()}', flush=True)
            result = request_json(endpoint, token, data, args.timeout, progress=print)
            if (result.get('status') != 'staged' or result.get('reboot') is not False
                    or result.get('partition') not in ('ota_0', 'ota_1')):
                raise RuntimeError('响应未确认暂存完成，结果未知；请查询状态')
            print(f"已暂存至 {result['partition']}，未切换启动槽；使用 --commit 显式提交。")
        if args.commit:
            control(endpoint, token, 'ota-finish', args.timeout)
            print('全部更新已提交，未自动重启；可使用 --reboot。')
        if args.reboot:
            control(endpoint, token, 'ota-reboot', args.timeout)
            print('重启命令已确认；尚未验证新固件运行，请重新配网后查询运行槽和版本。')
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
