import importlib.util
import ctypes
import json
import subprocess
import sys
import tempfile
import types
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_test_packages():
    import query_tool

    if "PyQt5" not in sys.modules:
        pyqt5_pkg = types.ModuleType("PyQt5")
        qtcore_pkg = types.ModuleType("PyQt5.QtCore")

        class QObject:
            pass

        class _Signal:
            def connect(self, *args, **kwargs):
                return None

            def emit(self, *args, **kwargs):
                return None

        def pyqtSignal(*args, **kwargs):
            return _Signal()

        def pyqtSlot(*args, **kwargs):
            def decorator(func):
                return func

            return decorator

        qtcore_pkg.QObject = QObject
        qtcore_pkg.pyqtSignal = pyqtSignal
        qtcore_pkg.pyqtSlot = pyqtSlot
        pyqt5_pkg.QtCore = qtcore_pkg
        sys.modules["PyQt5"] = pyqt5_pkg
        sys.modules["PyQt5.QtCore"] = qtcore_pkg

    if "query_tool.utils" not in sys.modules:
        utils_pkg = types.ModuleType("query_tool.utils")
        utils_pkg.__path__ = [str(REPO_ROOT / "query_tool" / "utils")]
        sys.modules["query_tool.utils"] = utils_pkg

    if "query_tool.utils.device_query" not in sys.modules:
        device_query_stub = types.ModuleType("query_tool.utils.device_query")

        class DeviceQuery:
            def __init__(self, *args, **kwargs):
                self.init_error = None

        device_query_stub.DeviceQuery = DeviceQuery
        sys.modules["query_tool.utils.device_query"] = device_query_stub

    if "query_tool.utils.siot_debug" not in sys.modules:
        siot_debug_pkg = types.ModuleType("query_tool.utils.siot_debug")
        siot_debug_pkg.__path__ = [str(REPO_ROOT / "query_tool" / "utils" / "siot_debug")]
        sys.modules["query_tool.utils.siot_debug"] = siot_debug_pkg


def _load_module(module_name: str, relative_path: str):
    _ensure_test_packages()
    if module_name in sys.modules:
        return sys.modules[module_name]

    module_path = REPO_ROOT / relative_path
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


models = _load_module("query_tool.utils.siot_debug.models", "query_tool/utils/siot_debug/models.py")
connect_payload = _load_module(
    "query_tool.utils.siot_debug.connect_payload",
    "query_tool/utils/siot_debug/connect_payload.py",
)
session = _load_module("query_tool.utils.siot_debug.session", "query_tool/utils/siot_debug/session.py")
p2p_session = _load_module("query_tool.utils.siot_debug.p2p_session", "query_tool/utils/siot_debug/p2p_session.py")
service = _load_module("query_tool.utils.siot_debug.service", "query_tool/utils/siot_debug/service.py")
subprocess_runner = _load_module(
    "query_tool.utils.siot_debug.subprocess_runner",
    "query_tool/utils/siot_debug/subprocess_runner.py",
)

CloudCredentials = models.CloudCredentials
CommandResult = models.CommandResult
DeviceCredentials = models.DeviceCredentials


class _FakeQuery:
    init_error = None

    def get_device_info(self, dev_sn=None, dev_id=None):
        return {
            "data": {
                "records": [
                    {
                        "devId": "DEV001",
                        "devSN": dev_sn or "SN001",
                    }
                ]
            }
        }

    def is_siot_platform_device(self, dev_id=None, sn=None):
        return True

    def get_cloud_password(self, dev_id):
        return "cloud-password"

    def query_device_online_state(self, sn, dev_id=None):
        return None

    def get_device_header(self, dev_sn):
        return {"data": {"productName": f"Model-{dev_sn}"}}

    def get_device_name(self, dev_id):
        return f"Name-{dev_id}"

    def get_device_version(self, dev_id):
        raise AssertionError("model fallback should not request device version")


class _NonSiotQuery(_FakeQuery):
    def __init__(self, online_state):
        self.online_state = online_state

    def is_siot_platform_device(self, dev_id=None, sn=None):
        return False

    def query_device_online_state(self, sn, dev_id=None):
        return self.online_state


class _FakeConnectSession:
    def __init__(self):
        self.connect_calls = 0
        self.execute_calls = 0

    def connect(self, credentials, status_callback=None):
        self.connect_calls += 1

    def execute_command(self, command, timeout_ms, progress_callback=None, stream_log_callback=None):
        self.execute_calls += 1
        return CommandResult(
            command=command,
            command_kind="syscmd",
            success=False,
            display_text="",
            acknowledged=False,
            responses=[],
            streamed_packets=0,
            binary_payload=b"",
        )

    def close(self):
        return None


class SiotDebugConnectOptimizationTests(unittest.TestCase):
    def setUp(self):
        service._DEVICE_CONTEXT_CACHE.clear()

    def test_build_connect_payload_includes_prefetched_credentials(self):
        credentials = DeviceCredentials(
            sn="SN001",
            username="admin",
            password="device-password",
            dev_id="DEV001",
            is_siot=True,
            protocol="siot",
        )
        prefetched = CloudCredentials(
            client_id="cid",
            access_node="access-node",
            access_jwt_token="access-token",
            relay_jwt_token="relay-token",
            relay_nodes="relay-a:0",
            vip_relay_nodes="vip-a:0",
            jwt_key_version=7,
        )

        payload = connect_payload.build_connect_payload(
            device_credentials=credentials,
            cloud_username="cloud-user",
            cloud_password="cloud-pass",
            prefetched_cloud_credentials=prefetched,
        )

        self.assertEqual("connect", payload["action"])
        self.assertEqual("cid", payload["cloud"]["credentials"]["client_id"])
        self.assertEqual("SN001", payload["device"]["sn"])

    def test_resolve_device_credentials_reads_model_from_device_header(self):
        with mock.patch.object(service, "get_shared_device_query", return_value=_FakeQuery()):
            credentials, context = service.resolve_device_credentials("SN001", "prod", "user", "pass")

        self.assertEqual("SN001", credentials.sn)
        self.assertEqual("DEV001", credentials.dev_id)
        self.assertEqual("cloud-password", credentials.password)
        self.assertEqual("Model-SN001", context["model"])
        self.assertEqual("Name-DEV001", context["device_name"])

    def test_cached_siot_credentials_recheck_console_online_state_on_relogin(self):
        query = _FakeQuery()
        query.query_device_online_state = mock.Mock(side_effect=[True, False])
        query.get_cloud_password = mock.Mock(return_value="cloud-password")
        with mock.patch.object(service, "get_shared_device_query", return_value=query):
            first, _ = service.resolve_device_credentials("SN001", "pro", "user", "password")
            second, context = service.resolve_device_credentials("SN001", "pro", "user", "password")
        self.assertIs(True, first.console_online)
        self.assertIs(False, second.console_online)
        self.assertIs(False, context["online_state"])
        self.assertEqual([mock.call("SN001", dev_id="DEV001")] * 2, query.query_device_online_state.call_args_list)
        query.get_cloud_password.assert_called_once_with("DEV001")

    def test_offline_console_overrides_provisional_siot_online_on_connect(self):
        with mock.patch.object(session, "SdkLibraries"):
            device_session = session.DeviceSession("cloud-user", "cloud-password")
        device = DeviceCredentials("SN001", "device", "password", console_online=False)
        device_session._load_cloud_credentials_for_connect = mock.Mock()
        device_session._probe_device_status_via_siot_helper = mock.Mock(return_value={"online": 1})
        device_session._connect_signaling = mock.Mock()
        messages = []
        with self.assertRaisesRegex(session.SiotError, "不在线"):
            device_session.connect(device, messages.append)
        device_session._connect_signaling.assert_not_called()
        device_session._load_cloud_credentials_for_connect.assert_called_once_with(False)
        self.assertIn("不在线", messages[-1])

    def test_sleeping_4g_device_can_still_be_woken_when_console_is_offline(self):
        with mock.patch.object(session, "SdkLibraries"):
            device_session = session.DeviceSession("cloud-user", "cloud-password")
        device = DeviceCredentials("SN001", "device", "password", console_online=False)
        device_session._load_cloud_credentials_for_connect = mock.Mock()
        device_session._probe_device_status_via_siot_helper = mock.Mock(return_value={"online": 0, "online4g": 1})
        device_session._prepare_device_via_siot_helper = mock.Mock()
        device_session._connect_signaling = mock.Mock()
        device_session._query_device = mock.Mock()
        device_session._authenticate_via_signaling = mock.Mock()
        device_session._connect_peer = mock.Mock()
        device_session._start_heartbeat_loop = mock.Mock()
        messages = []
        device_session.connect(device, messages.append)
        device_session._prepare_device_via_siot_helper.assert_called_once()
        device_session._connect_peer.assert_called_once()
        self.assertEqual(
            ["检查设备状态...", "唤醒休眠设备...", "正在连接设备..."],
            messages,
        )

    def test_authentication_does_not_hide_a_signaling_unreachable_reply(self):
        with mock.patch.object(session, "SdkLibraries"):
            device_session = session.DeviceSession("cloud-user", "cloud-password")
        device_session.device = DeviceCredentials("SN001", "device", "password")
        device_session._siot_conn = 1
        reply = session.TPSIOT_DeviceMessage()
        reply.deviceSN = b"SN001"
        reply.feedbackCode = session.TPSIOT_FB_UNREACHABLE_DEVICE
        device_session._on_siot_event(
            None, session.TPSIOT_CONN_APP_RECEIVED_DATA, 0, ctypes.addressof(reply), ctypes.sizeof(reply), None
        )
        with self.assertRaisesRegex(session.SiotError, "不在线"):
            device_session._authenticate_via_signaling()
        device_session.lib.TPSIOT_AppSend.assert_not_called()

    def test_online_non_siot_device_uses_p2p_then_tpsrtc_strategy(self):
        with mock.patch.object(service, "get_shared_device_query", return_value=_NonSiotQuery(True)):
            credentials, context = service.resolve_device_credentials("SN001", "prod", "user", "pass")

        self.assertFalse(credentials.is_siot)
        self.assertEqual("p2p_then_siot", credentials.protocol)
        self.assertIs(True, context["online_state"])

    def test_offline_or_unknown_non_siot_device_uses_p2p_only(self):
        for online_state in (False, None):
            with self.subTest(online_state=online_state):
                with mock.patch.object(service, "get_shared_device_query", return_value=_NonSiotQuery(online_state)):
                    credentials, context = service.resolve_device_credentials("SN001", "prod", "user", "pass")

                self.assertEqual("p2p", credentials.protocol)
                self.assertIs(online_state, context["online_state"])

    def test_lookup_timeout_releases_worker_for_retry(self):
        worker = service.SiotDebugWorker()
        process = mock.Mock()
        worker._process = process
        stopped = service.threading.Event()
        process.stop.side_effect = stopped.set
        def read_until_stopped():
            stopped.wait(2)
            return b""

        process.stdout.readline.side_effect = read_until_stopped
        failed_messages = []
        worker.connect_failed.connect(failed_messages.append)
        with mock.patch.object(service, "DEVICE_LOOKUP_TIMEOUT_S", 0.02):
            worker._read_process_output(process)
        process.stop.assert_called_once_with()
        self.assertIsNone(worker._process)
        self.assertEqual(1, len(failed_messages))
        self.assertIn("超时", failed_messages[0])
        worker.prepare_connect()
        with mock.patch.object(service, "SessionProcess") as new_process:
            worker.connect_with_accounts("SN001", "pro", "user", "pass", "cloud", "pass")
            new_process.return_value.start_reader.assert_called_once()

    def test_lookup_timeout_ignores_completed_or_replaced_process(self):
        worker = service.SiotDebugWorker()
        old = mock.Mock()
        current = mock.Mock()
        worker._process = current
        worker._lookup_process = current
        worker._expire_lookup(old)
        worker._handle_process_line(current, '{"event":"lookup_done"}')
        worker._expire_lookup(current)
        old.stop.assert_not_called()
        current.stop.assert_not_called()

    def test_connect_with_accounts_moves_device_lookup_into_owned_process(self):
        worker = service.SiotDebugWorker()
        process = mock.Mock()
        with mock.patch.object(service, "SessionProcess", return_value=process):
            with mock.patch.object(service, "resolve_device_credentials") as lookup:
                worker.connect_with_accounts("SN001", "pro", "user", "pass", "cloud-user", "cloud-pass")
        lookup.assert_not_called()
        payload = process.send.call_args.args[0]
        self.assertEqual("lookup_connect", payload["action"])
        self.assertEqual("SN001", payload["lookup"]["sn"])
        self.assertEqual("cloud-user", payload["cloud"]["username"])
        process.start_reader.assert_called_once_with(worker._read_process_output)

    @unittest.skipUnless(sys.platform == "win32", "Windows job object test")
    def test_stop_joins_the_process_tree_and_removes_incomplete_download(self):
        from query_tool.utils.siot_debug import session_process

        child_code = """
import json
import subprocess
import sys
import time

path = json.loads(sys.stdin.buffer.readline())["part"]
child = '''
import sys, time
with open(sys.argv[1], "wb") as part:
    part.write(b"partial")
    part.flush()
    print("ready", flush=True)
    time.sleep(10)
'''
helper = subprocess.Popen([sys.executable, "-c", child, path], stdout=subprocess.PIPE)
if helper.stdout.readline().strip() == b"ready":
    print(helper.pid, flush=True)
time.sleep(10)
"""
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        with tempfile.TemporaryDirectory() as root, mock.patch.object(
            session_process, "build_internal_command", return_value=[sys.executable, "-c", child_code]
        ):
            process = session_process.SessionProcess()
            handle = None
            staging = Path(process.staging_directory(root))
            try:
                process.send({"part": str(staging / "config.part")})
                pid = int(process.stdout.readline())
                handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                self.assertTrue(handle)
                self.assertEqual(258, kernel.WaitForSingleObject(handle, 0))  # WAIT_TIMEOUT
                self.assertTrue((staging / "config.part").is_file())
                process.stop()
                process.close()
                self.assertIsNotNone(process.poll())
                self.assertEqual(0, kernel.WaitForSingleObject(handle, 0))  # WAIT_OBJECT_0
                self.assertFalse(staging.exists())
            finally:
                process.close()
                if handle:
                    kernel.CloseHandle(handle)

    def test_device_session_prefetched_credentials_and_query_wait_timeout(self):
        prefetched = CloudCredentials(
            client_id="cid",
            access_node="access-node",
            access_jwt_token="access-token",
            relay_jwt_token="relay-token",
            relay_nodes="relay-a:0",
            vip_relay_nodes="vip-a:0",
            jwt_key_version=7,
        )
        device_session = session.DeviceSession.__new__(session.DeviceSession)
        device_session._prefetched_cloud_credentials = prefetched
        device_session.cloud_username = "cloud-user"
        device_session.cloud_password = "cloud-pass"
        device_session._gateway_id = ""
        device_session._gateway_id_4g = ""
        device_session._device_online = False
        device_session._device_is_4g = False

        with mock.patch.object(session, "fetch_cloud_credentials") as fetch_mock:
            resolved = session.DeviceSession._load_cloud_credentials_for_connect(device_session, force_refresh=False)

        self.assertIs(prefetched, resolved)
        self.assertIsNone(device_session._prefetched_cloud_credentials)
        fetch_mock.assert_not_called()
        self.assertEqual(session.DEFAULT_QUERY_DEVICE_DELAY_S, session.DeviceSession._query_device_wait_timeout(device_session))

        device_session._gateway_id = "gw-1"
        self.assertEqual(0.0, session.DeviceSession._query_device_wait_timeout(device_session))

    def test_prepare_helper_does_not_inherit_session_stdin(self):
        with mock.patch.object(session, "SdkLibraries"):
            device_session = session.DeviceSession("cloud-user", "cloud-password")
        device_session.device = DeviceCredentials("SN001", "device", "password")
        device_session._build_prepare_params = mock.Mock(return_value={})

        with mock.patch.object(session.subprocess, "run", return_value=mock.Mock(returncode=0)) as run_helper:
            device_session._prepare_device_via_siot_helper()

        run_helper.assert_called_once()
        self.assertEqual(subprocess.DEVNULL, run_helper.call_args.kwargs.get("stdin"))

    def test_probe_timeout_reports_stage_and_sends_token_only_on_stdin(self):
        device_session = object.__new__(session.DeviceSession)
        device_session.device = DeviceCredentials(sn="SN001", username="", password="")
        credentials = CloudCredentials(
            client_id="cid",
            access_node="access-node",
            access_jwt_token="probe-token-test",
            relay_jwt_token="relay-token",
            relay_nodes="",
            vip_relay_nodes="",
            jwt_key_version=3,
        )

        def timeout_after_query(command, *, input, stdout, **kwargs):
            self.assertNotIn(credentials.access_jwt_token, " ".join(command))
            self.assertEqual(credentials.access_jwt_token, json.loads(input)["access_token"])
            stdout.write(b'{"probe_stage":"handshake"}\n{"probe_stage":"query_wait"}\n')
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with mock.patch.object(session.subprocess, "run", side_effect=timeout_after_query):
            with self.assertRaisesRegex(session.SiotError, "设备状态探测超时（等待设备状态响应，40 秒）") as error:
                device_session._probe_device_status_via_siot_helper(credentials)
        self.assertNotIn(credentials.access_jwt_token, str(error.exception))

    def test_connect_with_retries_treats_empty_start_result_as_soft_success_without_retry(self):
        fake_session = _FakeConnectSession()
        credentials = DeviceCredentials(
            sn="SN001",
            username="admin",
            password="device-password",
            dev_id="DEV001",
            is_siot=True,
            protocol="siot",
        )

        returned = subprocess_runner._connect_with_retries(lambda: fake_session, credentials)

        self.assertIs(fake_session, returned)
        self.assertEqual(1, fake_session.connect_calls)
        self.assertEqual(1, fake_session.execute_calls)

    def test_tpsrtc_disconnect_invalidates_auth_and_stops_heartbeat(self):
        with mock.patch.object(session, "SdkLibraries"):
            device_session = session.DeviceSession("cloud-user", "cloud-pass")
        device_session.device = mock.Mock()
        device_session.cloud_credentials = mock.Mock()
        device_session._signal_connected = True
        device_session._authenticated = True
        device_session._peer_connected = True
        waiter = session._CommandWaiter(command="syscmd date", command_kind="system_log")
        device_session._active_waiter = waiter

        device_session._on_peer_event(None, session.TPSRTC_PEER_EVENT_DATA_CHANNEL_CLOSED, 0, None, 0, None)

        self.assertTrue(device_session.connection_lost.is_set())
        self.assertFalse(device_session._authenticated)
        self.assertTrue(waiter.event.is_set())
        self.assertFalse(waiter.build_result().success)
        device_session._heartbeat_loop()
        with self.assertRaisesRegex(session.SiotError, "请重新登录"):
            device_session.execute_command("syscmd date")
        self.assertEqual([], device_session.lib.mock_calls)

    def test_p2p_disconnect_stays_disconnected_after_late_login_callback(self):
        with mock.patch.object(p2p_session, "P2PLibraries"):
            device_session = p2p_session.P2PDeviceSession()
        device_session.device = mock.Mock()
        device_session._target_id = "DEV001"
        device_session._connected = True

        device_session._on_message(p2p_session.TPS_MSG_NOTIFY_P2P_TCP_TIMEOUT, None, 0, None, 0)
        device_session._on_message(p2p_session.TPS_MSG_P2P_CONNECT_OK, None, 0, None, 0)

        self.assertTrue(device_session.connection_lost.is_set())
        self.assertFalse(device_session._connected)
        with self.assertRaisesRegex(p2p_session.SiotError, "请重新登录"):
            device_session.execute_command("syscmd date", 1000)
        device_session.lib.FC_Login.assert_not_called()

    def test_command_interrupted_by_disconnect_is_reported_as_failed(self):
        device_session = mock.Mock()
        device_session.connection_lost.is_set.return_value = True
        device_session.execute_command.return_value = CommandResult(
            command="syscmd date",
            command_kind="system_log",
            success=False,
            display_text="设备信令连接已断开",
        )

        with mock.patch.object(subprocess_runner, "_emit") as emit:
            subprocess_runner._handle_command(device_session, {"command": "syscmd date"})

        self.assertEqual(
            [mock.call("command_failed", message="设备信令连接已断开"), mock.call("command_finished")],
            emit.call_args_list,
        )

    def test_idle_runner_reports_disconnect_and_exits_with_stdin_open(self):
        child_code = """
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, "tests")
from test_siot_debug_connect_optimizations import service, subprocess_runner

loss = threading.Event()
session = SimpleNamespace(connection_lost=loss, close=lambda: print("session-closed", flush=True))
emit = subprocess_runner._emit

def lookup_before_reader(**kwargs):
    assert not any(t.name == "siot-debug-input" for t in threading.enumerate())
    return None, {"is_siot": True, "model": "TD53E32", "device_name": "门口"}

def emit_and_disconnect(event, **payload):
    emit(event, **payload)
    if event == "connected":
        threading.Timer(0.05, loss.set).start()

with (
    patch.object(service, "resolve_device_credentials", side_effect=lookup_before_reader),
    patch.object(subprocess_runner, "_connect_with_protocol_fallback", return_value=(session, "tpsrtc", "")),
    patch.object(subprocess_runner, "_emit", side_effect=emit_and_disconnect),
):
    raise SystemExit(subprocess_runner.main())
"""
        with subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c", child_code],
            cwd=REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as process:
            try:
                process.stdin.write(b'{"action":"lookup_connect","lookup":{}}\n')
                process.stdin.flush()
                self.assertEqual(0, process.wait(timeout=5))
                lines = process.stdout.read().decode("utf-8").splitlines()
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual("session-closed", lines[-1])
        events = [json.loads(line) for line in lines[:-1]]
        self.assertEqual(["status", "lookup_done", "connected", "disconnected"], [event["event"] for event in events])
        self.assertEqual("查询到SIOT设备 [TD53E32] 门口", events[0]["message"])
        self.assertNotIn("message", events[1])
        self.assertEqual("连接已断开，请重新登录", events[-1]["message"])


if __name__ == "__main__":
    unittest.main()
