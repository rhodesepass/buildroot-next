"""Exercise selection and reconnects without opening a host USB interface."""
from argparse import Namespace
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool
import epntool_device as device
import epntool_packages as packages


class UsbIdentityTest(unittest.TestCase):
    def setUp(self):
        self.first = Mock(serial_number="first-device")
        self.other = Mock(serial_number="second-device")
        self.module = Mock()
        self.target = Namespace(serial=None, timeout=1)
        self.opened = []
        self.calls = []

        def client(*args, device, **kwargs):
            self.opened.append(device)
            return device.client

        self.module.UsbResponderClient.side_effect = client
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(device, "usb_client_module", return_value=self.module))
        stack.enter_context(patch.object(packages.time, "sleep"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def test_poll_stays_on_first_device_after_query_or_lost_reply(self):
        for reply in (b'{"pending":true}', OSError("lost reply")):
            self.opened.clear()
            self.module.usb.core.find.side_effect = [[self.first], [self.other], [self.other, self.first]]
            self.first.client.package_command.side_effect = [reply, b'{"pending":false}']
            self.assertFalse(packages.result(self.target, "job")["pending"])
            self.assertEqual(self.opened, [self.first, self.first])
            self.assertIsNone(self.target.serial)
            self.other.client.package_command.assert_not_called()

    def test_initial_ambiguity_or_failed_open_never_switches_target(self):
        self.module.usb.core.find.side_effect = [[self.first, self.other], [self.other]]
        with self.assertRaisesRegex(RuntimeError, "唯一"):
            packages.result(self.target, "job")
        self.assertEqual(self.opened, [])
        self.module.usb.core.find.side_effect = [[self.first], [self.other]]
        self.module.UsbResponderClient.side_effect = OSError("failed open")
        with self.assertRaises(OSError):
            packages.result(self.target, "job")
        self.other.client.package_command.assert_not_called()

    def test_submit_binds_even_if_only_another_device_is_present_on_first_poll(self):
        self.module.usb.core.find.side_effect = [[self.first], [self.other], [self.other, self.first]]
        self.first.client.package_command.side_effect = [b'{}', b'{}', b'{"pending":false}']
        args = epntool.parser().parse_args(["package", "remove", "sample"])
        with patch.object(packages, "catalog", return_value={}):
            packages.use_feed(args, None, None)
        self.assertEqual(self.opened, [self.first, self.first])
        self.assertEqual([json.loads(call.args[0])["action"]
                          for call in self.first.client.package_command.call_args_list],
                         ["prepare", "remove", "poll"])
        self.other.client.package_command.assert_not_called()

    def sync(self, devices, serial=None):
        self.module.usb.core.find.return_value = devices
        args = Namespace(serial=serial, only=[], dry_run=False, skip_rebuild=True)
        plan = [("cp", Path("example"), "/usr/local/epass-debug/app/")]
        with patch.object(epntool, "need_tools"), patch.object(epntool, "buildroot_root"), \
                patch.object(epntool, "resolve_sync_packages", return_value=([dict(name="example")], {})), \
                patch.object(epntool, "collect_sync_uploads", return_value=plan), \
                patch.object(epntool.subprocess, "run", side_effect=lambda cmd, **kw: self.calls.append(cmd)):
            epntool.sync_apps(args)

    def test_sync_pins_mkdir_copy_and_reload_to_first_selection(self):
        self.sync([self.first])
        self.module.usb.core.find.assert_called_once()
        self.assertEqual([cmd[3] for cmd in self.calls], ["exec", "cp", "exec"])
        for cmd in self.calls:
            self.assertEqual(cmd[:3], ["usbaiohost", "--serial", self.first.serial_number])

    def test_no_unsafe_fallback_when_target_is_ambiguous_or_anonymous(self):
        with self.assertRaisesRegex(RuntimeError, "唯一"):
            self.sync([self.first, self.other])
        for serial in (None, "", " "):
            self.first.serial_number = serial
            with self.assertRaisesRegex(RuntimeError, "序列号"):
                self.sync([self.first])
            args = epntool.parser().parse_args(["package", "remove", "sample"])
            with patch.object(packages, "catalog", return_value={}), self.assertRaisesRegex(RuntimeError, "序列号"):
                packages.use_feed(args, None, None)
            self.first.client.package_command.assert_not_called()
        self.assertEqual(self.calls, [])
