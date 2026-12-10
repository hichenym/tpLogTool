import importlib.util
import sys
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_test_packages():
    import query_tool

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
subprocess_runner = _load_module(
    "query_tool.utils.siot_debug.subprocess_runner",
    "query_tool/utils/siot_debug/subprocess_runner.py",
)
CommandResult = models.CommandResult
TransferProgress = models.TransferProgress
protocol = sys.modules["query_tool.utils.siot_debug.protocol"]
tpsrtc = sys.modules["query_tool.utils.siot_debug.session"]
funclib = sys.modules["query_tool.utils.siot_debug.p2p_session"]


class _FakeSession:
    def __init__(self):
        self.device = SimpleNamespace(sn="SN001")
        self.calls = []

    def execute_command(self, command, timeout_ms, progress_callback=None, stream_log_callback=None):
        self.calls.append(
            {
                "command": command,
                "timeout_ms": timeout_ms,
                "progress_callback": progress_callback,
                "stream_log_callback": stream_log_callback,
            }
        )
        if progress_callback is not None:
            progress_callback(
                TransferProgress(
                    command=command,
                    filename="config.bin",
                    start_pos=0,
                    chunk_size=512,
                    received_bytes=512,
                    packet_index=1,
                    finished=False,
                )
            )
        return CommandResult(
            command=command,
            command_kind="GetSystemCfg",
            success=True,
            display_text="",
            acknowledged=True,
            binary_payload=b"",
            filename="config.bin",
            received_bytes=512,
            streamed_packets=1,
        )


class GetSystemCfgProgressTests(unittest.TestCase):
    def test_getsystemcfg_emits_prepare_progress_before_stream_progress(self):
        session = _FakeSession()
        events = []

        def fake_emit(event, **payload):
            events.append((event, payload))

        with mock.patch.object(subprocess_runner, "_emit", side_effect=fake_emit):
            subprocess_runner._handle_command(
                session,
                {
                    "command": "GetSystemCfg /tmp/config.bin",
                    "timeout_ms": 2000,
                    "download_root": "",
                },
            )

        progress_events = [payload for event, payload in events if event == "progress"]
        self.assertEqual(2, len(progress_events))
        self.assertEqual(1, len(session.calls))
        self.assertEqual("GetSystemCfg /tmp/config.bin", session.calls[0]["command"])
        self.assertEqual(progress_events[0]["progress_id"], progress_events[1]["progress_id"])
        self.assertTrue(progress_events[0]["message"].endswith("config.bin..."))
        self.assertIn("config.bin", progress_events[1]["message"])

    def test_getsystemcfg_no_longer_issues_extra_probe_commands(self):
        session = _FakeSession()

        with mock.patch.object(subprocess_runner, "_emit"):
            subprocess_runner._handle_command(
                session,
                {
                    "command": "GetSystemCfg /tmp/config.bin",
                    "timeout_ms": 2000,
                    "download_root": "",
                },
            )

        self.assertEqual(["GetSystemCfg /tmp/config.bin"], [call["command"] for call in session.calls])


def _file_packet(offset, data=b"", *, declared_length=None):
    length = len(data) if declared_length is None else declared_length
    xml = (
        '<XML_TOPSEE><MESSAGE_HEADER Msg_type="SYSTEM_LOG_DATA" Msg_flag="0"/>'
        f'<POS Filename="config.bin" StartPos="{offset}" DataLen="{length}"/></XML_TOPSEE>'
    )
    return protocol.parse_device_payload(xml.encode() + b"\x00" * 4 + data)


class _TransferClock:
    def __init__(self, arrivals):
        self.now = 100.0
        started_at = self.now
        self.arrivals = iter((started_at + delay, packet) for delay, packet in arrivals)
        self.next_arrival = next(self.arrivals, None)

    def monotonic(self):
        return self.now

    def wait(self, timeout):
        deadline = self.now + timeout
        if self.next_arrival is not None and self.next_arrival[0] <= deadline:
            self.now, packet = self.next_arrival
            self.next_arrival = next(self.arrivals, None)
            self.deliver(packet)
        else:
            self.now = deadline

    def clear(self):
        pass

    def set(self):
        pass


class DownloadCompletionTests(unittest.TestCase):
    @staticmethod
    def _run_transfer(transport, cls, waiter_name, arrivals, download_root):
        clock = _TransferClock(arrivals)
        device = object.__new__(cls)
        device.device = SimpleNamespace(sn="SN001")
        device._peer_conn = 1
        device._peer_ready = threading.Event()
        device._peer_connected = True
        device._connected = True
        device._stop_event = threading.Event()
        device.connection_lost = threading.Event()
        device._encrypt_method = 0
        device._secret_key = b""
        device.crypt = None
        device._target_id = "SN001"
        device._connect_error = ""
        device._connect_ready = threading.Event()
        device._waiter_lock = threading.Lock()
        device.lib = SimpleNamespace(TPSRTC_SendData=lambda *args: 0, FC_RemoteDiagnose=lambda *args: 0)
        actual_waiter = getattr(transport, waiter_name)

        def build_waiter(**kwargs):
            waiter = actual_waiter(**kwargs)
            waiter.event = clock

            def deliver(packet):
                if packet != "disconnect":
                    waiter.feed(packet)
                elif transport is tpsrtc:
                    device._on_peer_event(None, tpsrtc.TPSRTC_PEER_EVENT_DATA_CHANNEL_CLOSED, 0, None, 0, None)
                else:
                    device._handle_disconnect("P2P连接已断开")

            clock.deliver = deliver
            return waiter

        with mock.patch.object(tpsrtc, "time", clock), mock.patch.object(transport, waiter_name, build_waiter):
            with mock.patch.object(subprocess_runner, "_emit") as emit:
                subprocess_runner._handle_command(
                    SimpleNamespace(device=device.device, execute_command=device._execute_p2p_command),
                    {
                        "command": "GetSystemCfg /tmp/config.bin",
                        "download_root": download_root,
                        "staging_dir": download_root,
                        "timeout_ms": 1000,
                    },
                )
        return emit.call_args_list

    def test_download_requires_complete_packets_and_an_end_marker_in_both_transports(self):
        first = _file_packet(0, b"abc")
        second = _file_packet(3, b"def")
        end = _file_packet(6)
        status = models.ParsedPayload(message_type="SYSTEM_LOG_MESSAGE", resp_str="preparing")
        scenarios = (
            ("slow transfer", [(0.05, first), (0.4, status), (0.8, second), (1.6, end)], b"abcdef"),
            ("out of order", [(0.1, second), (0.2, first), (0.3, end)], b"abcdef"),
            ("empty file", [(0.1, _file_packet(0))], b""),
            ("end without a total", [(0.1, first), (0.2, _file_packet(0))], b"abc"),
            ("no response", [], "未返回文件数据"),
            ("missing end", [(0.1, first), (0.9, first), (1.2, second), (1.3, end)], "未收到文件结束包"),
            ("missing chunk", [(0.1, first), (0.2, _file_packet(5, b"z")), (0.3, end)], "偏移不连续"),
            ("missing tail", [(0.1, first), (0.2, end)], "文件长度不符"),
            ("empty data packet", [(0.1, first), (0.2, _file_packet(3, declared_length=3))], "数据不完整"),
            ("truncated data with padding", [(0.1, _file_packet(0, b"x", declared_length=5))], "数据不完整"),
            ("missing DataLen", [(0.1, first), (0.2, models.ParsedPayload(message_type="SYSTEM_LOG_DATA"))], "长度无效"),
            ("disconnect", [(0.1, first), (0.2, "disconnect")], "已断开"),
        )
        for transport, cls, waiter in (
            (tpsrtc, tpsrtc.DeviceSession, "_CommandWaiter"),
            (funclib, funclib.P2PDeviceSession, "_CommandWaiter"),
        ):
            for scenario, arrivals, expected in scenarios:
                with self.subTest(transport=cls.__name__, scenario=scenario), TemporaryDirectory() as root:
                    target = Path(root) / "SN001" / "config.bin"
                    target.parent.mkdir()
                    target.write_bytes(b"existing")
                    events = self._run_transfer(transport, cls, waiter, arrivals, root)
                    self.assertEqual("command_finished", events[-1].args[0])
                    if isinstance(expected, bytes):
                        saved = [event.kwargs.get("saved_file") for event in events if event.args[0] == "output"]
                        self.assertEqual([str(target)], saved)
                        self.assertEqual(expected, target.read_bytes())
                    else:
                        failures = [event.kwargs["message"] for event in events if event.args[0] == "command_failed"]
                        self.assertEqual(1, len(failures))
                        self.assertIn(expected, failures[0])
                        self.assertEqual(b"existing", target.read_bytes())
                        self.assertFalse(any(event.args[0] == "output" for event in events))
                    self.assertEqual([target], list(target.parent.iterdir()))

    def test_failed_replace_leaves_previous_file_and_removes_temporary_file(self):
        with TemporaryDirectory() as root:
            target = Path(root) / "SN001" / "config.bin"
            target.parent.mkdir()
            target.write_bytes(b"existing")
            result = CommandResult("GetSystemCfg /tmp/config.bin", "system_log", True, "", binary_payload=b"new")
            with mock.patch.object(Path, "replace", side_effect=PermissionError("busy")):
                with self.assertRaises(PermissionError):
                    subprocess_runner._save_getsystemcfg_file(result.command, result, root, "SN001")
            self.assertEqual(b"existing", target.read_bytes())
            self.assertEqual([target], list(target.parent.iterdir()))


if __name__ == "__main__":
    unittest.main()
