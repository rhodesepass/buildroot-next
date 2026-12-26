import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import epntool


class RecoveryTest(unittest.TestCase):
    owner = "aabbccddeeff"
    end = ("pending=1 requested=1 stage=3 state=4 session=42 ack=4 consumed=3000 durable=3000 "
           "error=0 bmc_staged=1 bmc_committed=0 repair=0 finished=0")
    done = ("pending=0 requested=0 stage=3 state=4 session=42 ack=4 consumed=3000 durable=3000 "
            "error=0 bmc_staged=1 bmc_committed=1 repair=0 finished=1")

    def drive(self, action, replies, *, target="bmc", device=None, session="42", size="3000"):
        self.calls = []
        self.client = type("Peer", (), {"device_id": self.owner})()

        @contextlib.asynccontextmanager
        async def connection(args):
            yield self.client

        async def control(client, command, timeout):
            self.assertIs(client, self.client)
            self.calls.append(command)
            result = replies.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        argv = [action, "--mac", "test", "--device-id", device or self.owner]
        if action != "ota-status":
            argv += ["--session", session, "--size", size, "--target", target]
        with patch.object(epntool, "connect_device", connection), patch.object(epntool, "control", control), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(epntool.main(argv), 0)
        return out.getvalue()

    def test_query_does_not_depend_on_pm_status(self):
        fields = json.loads(self.drive("ota-status", [self.done]))
        self.assertEqual((fields["device_id"], fields["session"], fields["bmc_committed"]), (self.owner, 42, 1))
        self.assertEqual(self.calls, ["ota-status"])

    def test_guard_error_and_new_slot_receipts(self):
        size=0x1e0000
        ack=2+(size+2015)//2016
        done=self.done.replace("3000",str(size)).replace("ack=4",f"ack={ack}")
        self.drive("ota-reboot",[done + " guard_error=0","ok"],size=str(size))
        self.assertEqual(self.calls,["ota-status","ota-reboot"])
        for value in (-1,0x1101):
            reply=done+f" guard_error={value}"
            self.assertEqual(json.loads(self.drive("ota-status",[reply]))["guard_error"],value)
            with self.assertRaises(RuntimeError):
                self.drive("ota-reboot",[reply],size=str(size))
            self.assertEqual(self.calls,["ota-status"])
        with self.assertRaises(ValueError):
            self.drive("ota-reboot",[done],size=str(size+1))
        self.assertEqual(self.calls,[])

    def test_check_finish_then_reboot(self):
        for target, stage in (("bmc", 3), ("combined", 2)):
            end, done = (s.replace("stage=3", f"stage={stage}") for s in (self.end, self.done))
            self.assertIn("已提交待重启", self.drive("ota-finish", [end, "ok", done], target=target))
            self.assertEqual(self.calls, ["ota-status", "ota-finish", "ota-status"])
            self.assertIn("已提交", self.drive("ota-finish", [done], target=target))
            self.assertEqual(self.calls, ["ota-status"])
            self.drive("ota-reboot", [done, "ok"], target=target)
            self.assertEqual(self.calls, ["ota-status", "ota-reboot"])
        legacy = self.done.split(" repair")[0]
        self.drive("ota-reboot", [legacy, "ok"])
        self.assertEqual(self.calls, ["ota-status", "ota-reboot"])
        system = self.done.replace("stage=3", "stage=2").replace("bmc_staged=1", "bmc_staged=0")
        system = system.replace("bmc_committed=1", "bmc_committed=0")
        self.assertIn("boot", self.drive("ota-finish", [system], target="system"))
        self.assertEqual(self.calls, ["ota-status"])

    def test_mismatch_never_mutates(self):
        for options in ({"device": "000000000000"}, {"session": "3"}, {"size": "2999"}, {"target": "combined"}):
            with self.subTest(options=options), self.assertRaises(RuntimeError):
                self.drive("ota-reboot", [self.done], **options)
            self.assertEqual(self.calls, [] if "device" in options else ["ota-status"])
        for failure in (self.end, self.done + " session=42", self.done + " extra=0",
                        self.done.replace("ack=4", "ack=3"), self.done.replace("repair=0", "repair=2"),
                        self.done.replace("durable=3000", "durable=0"), self.done.replace("error=0", "error=5"),
                        self.done.replace("finished=1", "finished=0"), self.done.replace("pending=0", "pending=1"),
                        self.done.replace("state=4", "state=2"), self.done.replace("stage=3", "stage=0"),
                        self.done.replace("bmc_staged=1", "bmc_staged=0"), self.done.replace(" repair=0", "")):
            with self.subTest(failure=failure), self.assertRaises(RuntimeError):
                self.drive("ota-reboot", [failure])
            self.assertEqual(self.calls, ["ota-status"])

    def test_lost_response_does_not_reissue(self):
        for action, initial, message in (("ota-finish", self.end, "提交结果未知"), ("ota-reboot", self.done, "未确认重启")):
            with self.assertRaisesRegex(RuntimeError, message):
                self.drive(action, [initial, TimeoutError()])
            self.assertEqual(self.calls, ["ota-status", action])
        with self.assertRaisesRegex(RuntimeError, "提交结果未知"):
            self.drive("ota-finish", [self.end, "ok", self.done.replace("session=42", "session=43")])
        self.assertEqual(self.calls, ["ota-status", "ota-finish", "ota-status"])


if __name__ == "__main__":
    unittest.main()
