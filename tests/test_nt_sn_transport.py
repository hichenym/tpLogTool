import unittest
from unittest.mock import MagicMock, Mock, patch

import requests

from query_tool.utils import nt_sn


class NotionRequestTransportTests(unittest.TestCase):
    def test_update_config_reader_includes_model_visibility_from_same_snapshot(self):
        session = MagicMock()
        session.__enter__.return_value = session
        response = Mock()
        response.json.return_value = {
            "has_more": False,
            "results": [{
                "properties": {
                    "key": {"rich_text": [{"plain_text": "show_model"}]},
                    "value": {"rich_text": [{"plain_text": "true"}]},
                },
            }],
        }
        session.post.return_value = response

        with patch.object(
            nt_sn,
            "get_nt_connection",
            return_value=("test-token", "43cb2b01-2d65-80b1-ab6b-000bd7e248dc"),
        ), patch.object(nt_sn.requests, "Session", return_value=session) as session_factory:
            config = nt_sn.read_nt_update_config()

        self.assertEqual("true", config["show_model"])
        session_factory.assert_called_once_with()
        session.post.assert_called_once()

    def test_get_nt_connection_prefers_embedded_values_and_falls_back_to_environment(self):
        with patch.object(
            nt_sn,
            "_NT_DEFAULTS",
            {"NT_TOKEN": "built-token", "NT_DBID": "built-db", "NT_CFID": "built-config"},
        ):
            self.assertEqual(nt_sn.get_nt_connection(), ("built-token", "built-db"))
            self.assertEqual(nt_sn.get_nt_connection(config=True), ("built-token", "built-config"))

        with patch.object(nt_sn, "_NT_DEFAULTS", {"NT_TOKEN": "", "NT_DBID": "", "NT_CFID": ""}), \
                patch.dict(
                    nt_sn.os.environ,
                    {"NT_TOKEN": "env-token", "NT_DBID": "env-db", "NT_CFID": "env-config"},
                    clear=False,
                ):
            self.assertEqual(nt_sn.get_nt_connection(), ("env-token", "env-db"))
            self.assertEqual(nt_sn.get_nt_connection(config=True), ("env-token", "env-config"))

    def test_windows_read_uses_curl_transport(self):
        session = requests.Session()
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"properties": {}}'
        with patch.object(nt_sn.os, "name", "nt"), \
                patch.object(session, "request") as send_request, \
                patch.object(nt_sn, "_windows_curl_request", return_value=response) as curl_request:
            result = nt_sn._request(session, "GET", "/data_sources/test-id", read_only=True)

        self.assertEqual(result, {"properties": {}})
        send_request.assert_not_called()
        curl_request.assert_called_once_with(
            session, "GET", nt_sn._API_URL + "/data_sources/test-id", cancel_event=None
        )

    def test_mutating_request_is_not_retried_after_timeout(self):
        session = requests.Session()
        with patch.object(nt_sn.os, "name", "posix"), \
                patch.object(nt_sn, "_wait_or_cancel"), \
                patch.object(session, "request", side_effect=requests.ReadTimeout) as send_request, \
                patch.object(nt_sn, "_windows_curl_request") as curl_request:
            with self.assertRaisesRegex(requests.RequestException, r"Notion POST /pages failed \(ReadTimeout\)"):
                nt_sn._request(session, "POST", "/pages", json={"properties": {}})

        send_request.assert_called_once()
        curl_request.assert_not_called()

    def test_retry_safe_patch_falls_back_without_duplicate_effect(self):
        session = requests.Session()
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"id": "page-id"}'
        with patch.object(nt_sn.os, "name", "nt"), \
                patch.object(session, "request") as send_request, \
                patch.object(nt_sn, "_windows_curl_request", return_value=response) as curl_request:
            result = nt_sn._request(
                session, "PATCH", "/pages/page-id", retry_safe=True, json={"properties": {}}
            )

        self.assertEqual(result, {"id": "page-id"})
        send_request.assert_not_called()
        curl_request.assert_called_once()

    def test_timed_out_page_creation_is_reconciled_before_returning_failure(self):
        schema = {
            "User": {"type": "title"},
            "Seetong": {"type": "rich_text"},
            "Update": {"type": "rich_text"},
            "Version": {"type": "rich_text"},
            "Count": {"type": "number"},
            "Date": {"type": "date"},
        }
        created_page = {"id": "page-id", "properties": {}}
        with patch.object(nt_sn.requests, "Session") as session_factory, \
                patch.object(nt_sn, "_request", side_effect=[
                    {"properties": schema},
                    nt_sn._NotionTransportError("create response timed out"),
                ]) as send_request, \
                patch.object(nt_sn, "_find_record", side_effect=[None, created_page]) as find_record:
            result = nt_sn.sn_version_to_nt(
                "test-token",
                "43cb2b01-2d65-80b1-ab6b-000bd7e248dc",
                {"User": "user", "Seetong": "", "Update": "", "Version": "3.8.9"},
            )

        self.assertEqual(result, created_page)
        self.assertEqual(send_request.call_count, 2)
        self.assertEqual(find_record.call_count, 2)

    def test_curl_request_keeps_auth_and_body_off_command_line(self):
        session = requests.Session()
        session.headers.update({"Authorization": "Bearer test-token", "Notion-Version": "2026-12-01"})
        result = Mock(returncode=0, stdout=b'{"results": []}\nHTTP_STATUS:200', stderr=b"")
        with patch.object(nt_sn.subprocess, "run", return_value=result) as run:
            response = nt_sn._windows_curl_request(
                session,
                "POST",
                nt_sn._API_URL + "/data_sources/test-id/query",
                json={"filter": {"equals": "private value"}},
            )

        self.assertEqual(response.json(), {"results": []})
        command = run.call_args.args[0]
        self.assertNotIn("test-token", " ".join(command))
        self.assertNotIn("private value", " ".join(command))
        config = run.call_args.kwargs["input"].decode("utf-8")
        self.assertIn("Bearer test-token", config)
        self.assertIn("private value", config)


if __name__ == "__main__":
    unittest.main()
