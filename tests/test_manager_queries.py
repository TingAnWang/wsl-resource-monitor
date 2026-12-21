"""One systemctl show for a job's unit and the slice in verify and check_identity."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from delta_resource import backend

JOB = "1" * 32
UNIT = backend.unit_name(JOB)
INVOCATION, SLICE_ID = "b" * 32, "a" * 32
# systemd 255 output for a running service and an active slice, as captured on this
# machine for dbus.service and app.slice with the identity properties, names replaced.
REAL = """Restart=no
TimeoutStopUSec=2s
MainPID=4242
OOMPolicy=kill
Slice=deltaresource.slice
ControlGroup=/user.slice/user-{uid}.slice/user@{uid}.service/deltaresource.slice/{unit}
Delegate=no
KillMode=control-group
SendSIGKILL=yes
Id={unit}
Description=Delta Resource job {job}
ActiveState=active
Transient=yes
InvocationID={invocation}

Slice=-.slice
ControlGroup=/user.slice/user-{uid}.slice/user@{uid}.service/deltaresource.slice
Delegate=no
Id=deltaresource.slice
Description=Delta Resource aggregate v1
ActiveState=active
Transient=yes
InvocationID={slice_id}"""


def real(**changes):
    text = REAL.format(uid=os.getuid(), unit=UNIT, job=JOB, invocation=INVOCATION, slice_id=SLICE_ID)
    for old, new in changes.items():
        text = text.replace(old, new)
    return text


class FakeManager:
    """Prints only the requested properties of each named unit, one block per unit."""

    def __init__(self):
        self.units = {}
        self.commands = []
        self.runtime = "t 10000000"
        for block in real().split("\n\n"):
            props = dict(line.split("=", 1) for line in block.split("\n"))
            self.units[props["Id"]] = props
        self.units[UNIT]["RequiredBy"] = ""
        self.units[backend.SLICE]["RequiredBy"] = UNIT  # Never requested.

    def __call__(self, *command, timeout=4):
        self.commands.append(command)
        if "show" in command:
            wanted = next(arg for arg in command if arg.startswith("--property=")).split("=", 1)[1].split(",")
            units = command[command.index("--") + 1:]
            return "\n\n".join("\n".join(f"{key}={self.units[unit][key]}" for key in wanted
                                         if key in self.units[unit]) for unit in units)
        if "get-property" in command:
            return self.runtime
        if "stop" in command:
            return ""
        raise AssertionError(command)

    def kinds(self):
        return ["show" if "show" in c else "busctl" if "get-property" in c else "stop" for c in self.commands]


class ShowWithSliceTests(unittest.TestCase):
    def parse(self, text):
        with mock.patch.object(backend, "_output", return_value=text) as output:
            result = backend.show_with_slice(UNIT)
        command, = output.call_args_list
        self.assertEqual(command.args[:5], (backend.SYSTEMCTL, "--user", "--no-pager", "show", "--all"))
        self.assertEqual(command.args[-3:], ("--", UNIT, backend.SLICE))
        return result

    def test_real_output_in_either_order(self):
        first, second = real().split("\n\n")
        for text in (real(), second + "\n\n" + first):
            with self.subTest(order=text[:20]):
                service, aggregate = self.parse(text)
                self.assertEqual(service["Id"], UNIT)
                self.assertEqual(service["MainPID"], "4242")
                self.assertEqual(aggregate["InvocationID"], SLICE_ID)
                self.assertNotIn("KillMode", aggregate)
                self.assertEqual(backend._owned_slice(aggregate), SLICE_ID)
                backend._require_service(service, JOB, INVOCATION, observing=False)

    def test_anything_but_one_block_per_unit_fails_closed(self):
        first, second = real().split("\n\n")
        cases = {
            "empty": "",
            "one block": first,
            "three blocks": real() + "\n\n" + second,
            "unit twice": first + "\n\n" + first,
            "slice twice": second + "\n\n" + second,
            "foreign unit": real(**{f"Id={UNIT}": "Id=other.service"}),
            "duplicate property": real(**{"Delegate=no\nKillMode": "Delegate=no\nDelegate=yes\nKillMode"}),
            "line without a value": real(**{"Transient=yes\nInvocationID=b": "Transient=yes\nnoise\nInvocationID=b"}),
            "unrequested property": real(**{"Restart=no": "Restart=no\nRequiredBy="}),
            "injected block": real(**{f"Description=Delta Resource job {JOB}":
                                      f"Description=x\n\nId={backend.SLICE}"}),
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(backend.ManagerError):
                self.parse(text)


class _Fixture(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(backend, "CGROUP", root))
        self.manager = FakeManager()
        self.enterContext(mock.patch.object(backend, "_output", self.manager))
        self.enterContext(mock.patch.object(backend.os, "getpriority", return_value=10))
        self.limits = {"cpu_percent": 20, "memory_max_bytes": 1 << 26, "memory_swap_max_bytes": 0,
                       "tasks_max": 16, "wall_seconds": 10, "nice": 10,
                       "aggregate": {"cpu_percent": 200, "memory_max_bytes": 1 << 31,
                                     "memory_swap_max_bytes": 0, "tasks_max": 1024}}
        for relative, limits in ((backend.SLICE_PATH, self.limits["aggregate"]),
                                 (f"{backend.SLICE_PATH}/{UNIT}", self.limits)):
            directory = root / relative.lstrip("/")
            directory.mkdir(parents=True)
            for key, value in {"cpu.max": f"{limits['cpu_percent'] * 1000} 100000",
                               "memory.max": limits["memory_max_bytes"],
                               "memory.swap.max": limits["memory_swap_max_bytes"],
                               "pids.max": limits["tasks_max"]}.items():
                (directory / key).write_text(f"{value}\n")
        self.job = None

    def verify(self):
        return backend.verify(JOB, INVOCATION, 4242, self.limits, SLICE_ID)


class VerifyTests(_Fixture):
    def test_one_query_for_unit_and_slice_and_busctl_for_the_wall_limit(self):
        identity = self.verify()
        self.assertEqual(self.manager.kinds(), ["show", "busctl"])
        self.assertEqual(identity["aggregate_invocation_id"], SLICE_ID)
        self.assertEqual(identity["effective_limits"]["kill_mode"], "control-group")

    def test_every_verified_field_still_refuses_release(self):
        service = {"Id": "x.service", "Slice": "other.slice", "Transient": "no", "ActiveState": "deactivating",
                   "ControlGroup": "/elsewhere", "InvocationID": "c" * 32, "Description": "other",
                   "KillMode": "process", "SendSIGKILL": "no", "TimeoutStopUSec": "1min 30s",
                   "OOMPolicy": "stop", "Delegate": "yes", "Restart": "always", "MainPID": "1"}
        aggregate = {"ActiveState": "inactive", "Transient": "no", "Description": "other",
                     "ControlGroup": "/elsewhere", "InvocationID": "d" * 32}
        for unit, fields in ((UNIT, service), (backend.SLICE, aggregate)):
            for key, value in fields.items():
                with self.subTest(unit=unit, key=key):
                    saved = self.manager.units[unit][key]
                    self.manager.units[unit][key] = value
                    try:
                        with self.assertRaises(backend.ControlError):
                            self.verify()
                    finally:
                        self.manager.units[unit][key] = saved
        for runtime in ("t 10000001", "t 1000000", "10s", ""):
            with self.subTest(runtime=runtime):
                self.manager.runtime = runtime
                with self.assertRaisesRegex(backend.ControlError, "wall limit"):
                    self.verify()
        self.manager.runtime = "t 10000000"
        self.verify()


class CheckIdentityTests(_Fixture):
    def setUp(self):
        super().setUp()
        identity = self.verify()
        self.manager.commands.clear()
        self.job = {"job_id": JOB, "host": {"boot_id": backend.boot_id()}, **identity}

    def test_one_query_per_check(self):
        self.assertEqual(backend.check_identity(self.job), "active")
        self.assertEqual(self.manager.kinds(), ["show"])

    def test_every_identity_field_still_refuses(self):
        changes = {UNIT: {"InvocationID": "c" * 32, "ControlGroup": "/elsewhere", "ActiveState": "inactive",
                          "KillMode": "process", "Slice": "other.slice", "Description": "other"},
                   backend.SLICE: {"InvocationID": "d" * 32, "ActiveState": "inactive", "Transient": "no"}}
        for unit, fields in changes.items():
            for key, value in fields.items():
                with self.subTest(unit=unit, key=key):
                    saved = self.manager.units[unit][key]
                    self.manager.units[unit][key] = value
                    try:
                        with self.assertRaises(backend.ControlError):
                            backend.check_identity(self.job)
                    finally:
                        self.manager.units[unit][key] = saved

    def test_deactivating_is_observable_but_not_stoppable(self):
        self.manager.units[UNIT]["ActiveState"] = "deactivating"
        self.assertEqual(backend.check_identity(self.job, observing=True), "deactivating")
        with self.assertRaises(backend.ControlError):
            backend.stop_owned(self.job)
        self.assertNotIn("stop", self.manager.kinds())

    def test_dispatch_is_preceded_by_its_own_fresh_query(self):
        backend.check_identity(self.job)
        self.manager.units[UNIT]["InvocationID"] = "c" * 32  # Replaced after the first check.
        with self.assertRaisesRegex(backend.ControlError, "InvocationID"):
            backend.stop_owned(self.job)
        self.assertEqual(self.manager.kinds(), ["show", "show"])
        self.manager.units[UNIT]["InvocationID"] = INVOCATION
        self.manager.commands.clear()
        backend.stop_owned(self.job)
        self.assertEqual(self.manager.kinds(), ["show", "stop"])


if __name__ == "__main__":
    unittest.main()
