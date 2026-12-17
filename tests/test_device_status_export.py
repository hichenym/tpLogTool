import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

from device_status_page_test_helper import load_device_status_page


DeviceStatusPage = load_device_status_page()


class DeviceStatusExportTests(unittest.TestCase):
    def test_json_uses_queried_node_for_each_filtered_row(self):
        query_results = {
            0: {"sn": "HIDDEN", "password": "hidden-pwd", "node": "hidden-node"},
            2: {"sn": "SN-A", "password": "pwd-a", "node": "tx-bj-dgw-0001_dgw1"},
            4: {"sn": "SN-B", "password": "pwd-b", "node": "tx-bj-dgw-0002_dgw1"},
            5: {"sn": "SN-C", "password": "pwd-c", "node": None, "p2p_node": "p2p.example.com:10088"},
        }
        visible_rows = {0: 2, 1: 4, 2: 5}

        def table_item(row, column):
            result = query_results[visible_rows[row]]
            field = {3: "sn", 5: "password"}[column]
            return SimpleNamespace(text=lambda: result[field])

        with TemporaryDirectory() as directory:
            destination = Path(directory) / "devices.json"
            page = SimpleNamespace(
                result_table=SimpleNamespace(rowCount=lambda: len(visible_rows), item=table_item),
                display_row_to_original=visible_rows,
                query_results=query_results,
                filtered_results={row: query_results[row] for row in visible_rows.values()},
                export_path=directory,
                export_path_input=Mock(),
                show_success=Mock(),
                show_error=Mock(side_effect=AssertionError),
            )
            page._get_row_query_item = MethodType(DeviceStatusPage._get_row_query_item, page)
            dialog = SimpleNamespace(getSaveFileName=lambda *args: (str(destination), ""))
            with patch.object(sys.modules[DeviceStatusPage.__module__], "QFileDialog", dialog):
                DeviceStatusPage.on_export_json(page)
            records = json.loads(destination.read_text(encoding="utf-8"))["RECORDS"]

        self.assertEqual(
            [(record["sn"], record["gatewayId"]) for record in records],
            [
                ("SN-A", "tx-bj-dgw-0001_dgw1"),
                ("SN-B", "tx-bj-dgw-0002_dgw1"),
                ("SN-C", ""),
            ],
        )
