import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel

from query_tool.main import MainWindow
from query_tool.utils.message_manager import MessageManager


class MainWindowStatusMessageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_success_message_clears_after_requested_duration(self):
        label = QLabel()
        window = SimpleNamespace(_status_message_manager=MessageManager(label))

        MainWindow.show_success(window, "复制成功", 1000)
        self.assertIn("复制成功", label.text())

        QTest.qWait(1100)
        self.assertEqual("", label.text())


if __name__ == "__main__":
    unittest.main()
