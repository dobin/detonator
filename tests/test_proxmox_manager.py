import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call, patch

from requests import ConnectionError

from detonatorapi.connectors import proxmox_manager


class TestProxmoxTasks(unittest.TestCase):
    def setUp(self):
        self.manager = proxmox_manager.ProxmoxManager()
        self.manager.proxmox_node_name = "pve"
        self.api = Mock()
        self.manager.proxmoxApi = self.api
        self.node = self.api.nodes.return_value
        self.vm = self.node.qemu.return_value
        self.sleep = self.enterContext(patch.object(proxmox_manager.time, "sleep"))
        self.enterContext(patch.object(proxmox_manager, "DISABLE_REVERT_VM", False))

    def test_rollback_waits_for_its_task_before_start(self):
        rollback_upid = "UPID:pve:00000001:00000002:00000003:qmrollback:106:test@pve:"
        start_upid = "UPID:pve:00000002:00000003:00000004:qmstart:106:test@pve:"
        rollback = self.vm.snapshot.return_value.rollback.post
        rollback.return_value = rollback_upid
        start = self.vm.status.start.post
        start.return_value = start_upid
        status = self.node.tasks.return_value.status.get
        status.side_effect = [
            {"status": "running"},
            {"status": "stopped", "exitstatus": "OK"},
            {"status": "stopped", "exitstatus": "OK"},
        ]
        self.vm.status.current.get.side_effect = [
            {"status": "stopped"},
            {"status": "stopped"},
            {"status": "running"},
        ]
        events = Mock()
        events.attach_mock(rollback, "rollback")
        events.attach_mock(status, "task_status")
        events.attach_mock(start, "start")

        self.assertTrue(self.manager.RevertVm(106, "clean"))
        self.assertTrue(self.manager.StartVm(106))

        self.assertEqual(events.mock_calls, [
            call.rollback(), call.task_status(), call.task_status(),
            call.start(), call.task_status(),
        ])
        self.assertEqual(self.node.tasks.call_args_list, [
            call(rollback_upid), call(rollback_upid), call(start_upid),
        ])
        self.sleep.assert_called_once_with(2)

    def test_failed_start_task_does_not_poll_power_status(self):
        upid = "UPID:pve:00000002:00000003:00000004:qmstart:106:test@pve:"
        self.vm.status.start.post.return_value = upid
        self.vm.status.current.get.return_value = {"status": "running"}
        self.node.tasks.return_value.status.get.return_value = {
            "status": "stopped", "exitstatus": "VM is locked (rollback)",
        }

        with self.assertLogs(proxmox_manager.logger, "ERROR") as logs:
            self.assertFalse(self.manager.StartVm(106))
        self.assertIn(upid, logs.output[0])
        self.assertIn("VM is locked (rollback)", logs.output[0])
        self.vm.status.current.get.assert_called_once_with()

    def test_missing_task_id_is_not_success(self):
        self.vm.snapshot.return_value.rollback.post.return_value = None
        self.vm.status.current.get.return_value = {"status": "stopped"}

        with self.assertLogs(proxmox_manager.logger, "ERROR"):
            self.assertFalse(self.manager.RevertVm(106, "clean"))
        self.vm.status.current.get.assert_not_called()


class TestProxmoxTeardown(unittest.TestCase):
    def test_restart_failure_marks_submission_error(self):
        # Load the real connector without initializing the submission database.
        database = ModuleType("detonatorapi.database")
        database.Submission = database.Profile = Mock()
        database.get_db_direct = Mock()
        db_interface = ModuleType("detonatorapi.db_interface")
        for name in ("db_submission_change_status_quick", "db_submission_add_log",
                     "db_get_profile_by_id", "db_submission_change_status"):
            setattr(db_interface, name, Mock())
        base = ModuleType("detonatorapi.connectors.connector")
        base.ConnectorBase = object
        path = Path(proxmox_manager.__file__).with_name("connector_proxmox.py")
        spec = importlib.util.spec_from_file_location("detonatorapi.connectors._test_proxmox", path)
        assert spec is not None and spec.loader is not None
        connector_module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {m.__name__: m for m in (database, db_interface, base)}):
            spec.loader.exec_module(connector_module)

        db = database.get_db_direct.return_value
        submission = SimpleNamespace(profile=SimpleNamespace(data={"proxmox_id": 106, "proxmox_snapshot": "clean"}))
        db.get.return_value = submission
        connector = connector_module.ConnectorProxmox()
        connector.proxmox_manager = Mock()
        connector.proxmox_manager.RevertVm.return_value = True
        for failure in (None, ConnectionError("connection closed")):
            with self.subTest(failure=failure):
                db.reset_mock()
                db_interface.db_submission_change_status_quick.reset_mock()
                connector.proxmox_manager.StartVm.return_value = False
                connector.proxmox_manager.StartVm.side_effect = failure
                with patch.object(connector_module.threading, "Thread", side_effect=lambda target, args: (
                    SimpleNamespace(start=lambda: target(*args))
                )), patch.object(connector_module.time, "sleep") as sleep:
                    connector.remove(288)

                db_interface.db_submission_change_status_quick.assert_called_once_with(db, submission, "error")
                db_interface.db_submission_change_status.assert_not_called()
                db.close.assert_called_once_with()
                sleep.assert_not_called()