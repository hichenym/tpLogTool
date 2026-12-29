import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class FlowLayoutTests(unittest.TestCase):
    def test_height_for_width_respects_fixed_height_before_widget_polish(self):
        repo_root = Path(__file__).resolve().parents[1]
        script = textwrap.dedent(
            """
            import importlib.util
            from pathlib import Path
            from PyQt5.QtCore import QRect
            from PyQt5.QtWidgets import QApplication, QPushButton, QWidget

            app = QApplication([])
            flow_layout_path = Path.cwd() / "query_tool" / "widgets" / "flow_layout.py"
            spec = importlib.util.spec_from_file_location("flow_layout_regression", flow_layout_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            container = QWidget()
            layout = module.FlowLayout(container, margin=2, h_spacing=6, v_spacing=6)
            button = QPushButton("TD53E32")
            button.setFixedHeight(28)
            layout.addWidget(button)

            assert layout.heightForWidth(240) == 32
            container.resize(240, 32)
            layout.setGeometry(QRect(0, 0, 240, 32))
            assert button.height() == 28
            """
        )
        environment = os.environ.copy()
        environment["QT_QPA_PLATFORM"] = "offscreen"
        subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=environment,
            check=True,
        )


if __name__ == "__main__":
    unittest.main()
