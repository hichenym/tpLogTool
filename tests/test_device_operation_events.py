from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class DeviceOperationEventsTests(unittest.TestCase):
    def test_operation_ids_reject_stale_events_and_retained_history_is_bounded(self):
        repo_root = Path(__file__).resolve().parents[1]
        script = textwrap.dedent(
            """
            import importlib.util
            from pathlib import Path
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier

            events_path = Path.cwd() / "query_tool" / "utils" / "device_operation_events.py"
            spec = importlib.util.spec_from_file_location("device_operation_events_test", events_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            events = module.DeviceOperationEvents()

            old_operation_id = events.begin("SN-OLD")
            events.invalidate("sn-old")
            assert not events.is_current("SN-OLD", old_operation_id)

            first_operation_id = None
            for index in range(2049):
                sn = f"SN-{index}"
                operation_id = events.begin(sn)
                if index == 0:
                    first_operation_id = operation_id
                events.finish(sn, operation_id, "success")

            assert not events.is_current("SN-0", first_operation_id)
            assert events.is_current("SN-2048", operation_id)

            old_operation_id = events.begin("SN-NEWER")
            current_operation_id = events.begin("SN-NEWER")
            assert not events.update("SN-NEWER", old_operation_id, "旧状态")
            assert events.is_current("SN-NEWER", current_operation_id)

            barrier = Barrier(16)

            def race_operation(index):
                operation_id = events.begin("SN-RACE")
                barrier.wait()
                accepted = events.update("SN-RACE", operation_id, f"状态-{index}")
                return operation_id, accepted

            with ThreadPoolExecutor(max_workers=16) as executor:
                race_results = list(executor.map(race_operation, range(16)))
            accepted_results = [item for item in race_results if item[1]]
            assert len(accepted_results) == 1
            assert accepted_results[0][0] == max(item[0] for item in race_results)
            """
        )
        subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            check=True,
        )


if __name__ == "__main__":
    unittest.main()
