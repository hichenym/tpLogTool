import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.gui_module_test_helper import load_custom_widgets_module


custom_widgets = load_custom_widgets_module()
SettingsDialog = custom_widgets.SettingsDialog


class _FakeTabWidget:
    def __init__(self):
        self.current_index = None

    def setCurrentIndex(self, index):
        self.current_index = index


class _FakeScrollBar:
    def __init__(self):
        self.value = None

    def setValue(self, value):
        self.value = value


class _FakeScrollArea:
    def __init__(self):
        self._scroll_bar = _FakeScrollBar()

    def verticalScrollBar(self):
        return self._scroll_bar


class _FakeGroup:
    def __init__(self, y_pos):
        self._y_pos = y_pos

    def y(self):
        return self._y_pos


class _FakeInput:
    def __init__(self):
        self.focus_reason = None
        self.selected = False

    def setFocus(self, reason):
        self.focus_reason = reason

    def selectAll(self):
        self.selected = True


class SettingsDialogAccountFocusTests(unittest.TestCase):
    def test_focus_target_account_group_scrolls_and_focuses_username(self):
        username_input = _FakeInput()
        dialog = type("DialogStub", (), {})()
        dialog.target_account_type = "firmware"
        dialog._target_account_scroll_scheduled = True
        dialog.tab_widget = _FakeTabWidget()
        dialog.account_group_widgets = {"firmware": _FakeGroup(88)}
        dialog.account_username_inputs = {"firmware": username_input}
        dialog.account_scroll_area = _FakeScrollArea()

        SettingsDialog.focus_target_account_group(dialog)

        self.assertEqual(0, dialog.tab_widget.current_index)
        self.assertEqual(76, dialog.account_scroll_area.verticalScrollBar().value)
        self.assertIsNotNone(username_input.focus_reason)
        self.assertTrue(username_input.selected)

    def test_adding_model_persists_immediately(self):
        dialog = SimpleNamespace(
            supported_thing_model_models=["TD53E32"],
            thing_model_input=Mock(),
            thing_model_validation_label=Mock(),
            refresh_supported_thing_model_list=Mock(),
        )
        dialog.thing_model_input.text.return_value = " td53e50 "

        with (
            patch.object(custom_widgets, "register_supported_thing_model", return_value=True) as register,
            patch.object(custom_widgets, "load_supported_thing_model_models", return_value=["TD53E32", "TD53E50"]),
        ):
            SettingsDialog.add_supported_thing_model(dialog)

        self.assertEqual(["TD53E32", "TD53E50"], dialog.supported_thing_model_models)
        register.assert_called_once_with("TD53E50")
        dialog.refresh_supported_thing_model_list.assert_called_once_with()

    def test_failed_model_save_keeps_the_existing_list(self):
        dialog = SimpleNamespace(
            supported_thing_model_models=["TD53E32"],
            thing_model_input=Mock(),
            thing_model_validation_label=Mock(),
            refresh_supported_thing_model_list=Mock(),
        )
        dialog.thing_model_input.text.return_value = "TD53E50"

        with patch.object(custom_widgets, "register_supported_thing_model", return_value=False):
            SettingsDialog.add_supported_thing_model(dialog)

        self.assertEqual(["TD53E32"], dialog.supported_thing_model_models)
        dialog.refresh_supported_thing_model_list.assert_not_called()

    def test_removing_model_persists_immediately(self):
        dialog = SimpleNamespace(
            supported_thing_model_models=["TD53E32", "TD53E50"],
            thing_model_validation_label=Mock(),
            refresh_supported_thing_model_list=Mock(),
        )

        with (
            patch.object(custom_widgets, "remove_supported_thing_model", return_value=True) as remove,
            patch.object(custom_widgets, "load_supported_thing_model_models", return_value=["TD53E32"]),
        ):
            SettingsDialog.remove_supported_thing_model(dialog, "TD53E50")

        self.assertEqual(["TD53E32"], dialog.supported_thing_model_models)
        remove.assert_called_once_with("TD53E50")
        dialog.refresh_supported_thing_model_list.assert_called_once_with()

    def test_model_tab_reloads_registry_values_when_selected(self):
        dialog = SimpleNamespace(
            thing_model_tab_index=1,
            supported_thing_model_models=["TD53E32"],
            _reload_supported_thing_model_list=Mock(),
        )

        SettingsDialog._on_settings_tab_changed(dialog, 1)

        dialog._reload_supported_thing_model_list.assert_called_once_with()

    def test_model_list_reload_reads_current_registry_values(self):
        dialog = SimpleNamespace(
            supported_thing_model_models=["TD53E32"],
            refresh_supported_thing_model_list=Mock(),
        )

        with patch.object(
            custom_widgets,
            "load_supported_thing_model_models",
            return_value=["TD53E32", "TD53E50"],
        ):
            SettingsDialog._reload_supported_thing_model_list(dialog)

        self.assertEqual(["TD53E32", "TD53E50"], dialog.supported_thing_model_models)
        dialog.refresh_supported_thing_model_list.assert_called_once_with()

    def test_model_tab_visibility_uses_only_the_cached_startup_flag(self):
        for config, expected in (
            ({"show_model": "true"}, True),
            ({"show_model": "false"}, False),
            ({}, False),
        ):
            with self.subTest(config=config), patch.object(
                custom_widgets.UpdateChecker,
                "get_cached_session_config",
                return_value=config,
            ) as get_cached_config:
                self.assertEqual(expected, custom_widgets._should_show_thing_model_tab())
            get_cached_config.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
