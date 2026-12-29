import json
import threading
import time
import unittest
from unittest import mock

from query_tool.utils.config import (
    ConfigManager,
    DEFAULT_SUPPORTED_THING_MODEL_MODELS,
    SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
    SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY,
    SUPPORTED_THING_MODEL_MODELS_KEY,
)


class SupportedThingModelModelsConfigTests(unittest.TestCase):
    def test_first_use_seeds_confirmed_model(self):
        manager = ConfigManager()
        stored_values = {}

        def fake_set_value(key, value, *_args, **_kwargs):
            stored_values[key] = value
            return True

        with (
            mock.patch.object(manager, "_get_value", return_value=None),
            mock.patch.object(manager, "_set_value", side_effect=fake_set_value),
        ):
            self.assertEqual(
                list(DEFAULT_SUPPORTED_THING_MODEL_MODELS),
                manager.load_supported_thing_model_models(),
            )
        self.assertEqual(
            list(DEFAULT_SUPPORTED_THING_MODEL_MODELS),
            json.loads(stored_values[SUPPORTED_THING_MODEL_MODELS_KEY]),
        )

    def test_saved_empty_list_stays_empty(self):
        manager = ConfigManager()
        stored_values = {SUPPORTED_THING_MODEL_MODELS_KEY: "[]"}
        def fake_set_value(key, value, *_args, **_kwargs):
            stored_values[key] = value
            return True

        with mock.patch.object(
            manager,
            "_get_value",
            side_effect=lambda key, default=None: stored_values.get(key, default),
        ), mock.patch.object(manager, "_set_value", side_effect=fake_set_value):
            self.assertEqual([], manager.load_supported_thing_model_models())
        self.assertEqual(
            SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
            stored_values[SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY],
        )

    def test_existing_registry_list_gets_new_defaults_once(self):
        manager = ConfigManager()
        stored_values = {SUPPORTED_THING_MODEL_MODELS_KEY: '["TD53E32", "CUSTOM"]'}

        def fake_set_value(key, value, *_args, **_kwargs):
            stored_values[key] = value
            return True

        with (
            mock.patch.object(
                manager,
                "_get_value",
                side_effect=lambda key, default=None: stored_values.get(key, default),
            ),
            mock.patch.object(manager, "_set_value", side_effect=fake_set_value),
        ):
            models = manager.load_supported_thing_model_models()

        self.assertEqual(
            ["TD53E32", "CUSTOM", "TD53E31", "TA531", "TD53E325"],
            models,
        )
        self.assertEqual(models, json.loads(stored_values[SUPPORTED_THING_MODEL_MODELS_KEY]))
        self.assertEqual(
            SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
            stored_values[SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY],
        )

    def test_migrated_registry_preserves_later_user_removals(self):
        manager = ConfigManager()
        stored_values = {
            SUPPORTED_THING_MODEL_MODELS_KEY: '["TD53E32"]',
            SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY: SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
        }
        with mock.patch.object(
            manager,
            "_get_value",
            side_effect=lambda key, default=None: stored_values.get(key, default),
        ):
            self.assertEqual(["TD53E32"], manager.load_supported_thing_model_models())

    def test_save_normalizes_and_deduplicates_model_names(self):
        manager = ConfigManager()
        stored_values = {}

        def fake_set_value(key, value, *_args, **_kwargs):
            stored_values[key] = value
            return True

        with mock.patch.object(manager, "_set_value", side_effect=fake_set_value):
            self.assertTrue(manager.save_supported_thing_model_models([
                " td53e32 ", "TD53E32", "TD53E50", "",
            ]))

        self.assertEqual(
            ["TD53E32", "TD53E50"],
            json.loads(stored_values[SUPPORTED_THING_MODEL_MODELS_KEY]),
        )
        self.assertEqual(
            SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
            stored_values[SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY],
        )

    def test_register_adds_exact_model_once_without_rewriting_existing_models(self):
        manager = ConfigManager()
        stored_values = {
            SUPPORTED_THING_MODEL_MODELS_KEY: '["TD53E325"]',
            SUPPORTED_THING_MODEL_DEFAULTS_VERSION_KEY: SUPPORTED_THING_MODEL_DEFAULTS_VERSION,
        }
        writes = []

        def fake_set_value(key, value, *_args, **_kwargs):
            writes.append((key, value))
            stored_values[key] = value
            return True

        with (
            mock.patch.object(
                manager,
                "_get_value",
                side_effect=lambda key, default=None: stored_values.get(key, default),
            ),
            mock.patch.object(manager, "_set_value", side_effect=fake_set_value),
        ):
            self.assertTrue(manager.register_supported_thing_model(" td53e32 "))
            writes_after_add = len(writes)
            self.assertTrue(manager.register_supported_thing_model("TD53E32"))
            self.assertTrue(manager.register_supported_thing_model("td53e325"))

        self.assertEqual(["TD53E325", "TD53E32"], json.loads(
            stored_values[SUPPORTED_THING_MODEL_MODELS_KEY]
        ))
        self.assertEqual(2, writes_after_add)
        self.assertEqual(writes_after_add, len(writes))

    def test_first_load_cannot_overwrite_a_concurrent_registration(self):
        manager = ConfigManager()
        stored_values = {}
        initial_load_blocked = threading.Event()
        continue_initial_load = threading.Event()
        registration_started = threading.Event()
        registration_finished = threading.Event()

        def fake_get_value(key, default=None):
            if threading.current_thread().name == "initial-load" and key == SUPPORTED_THING_MODEL_MODELS_KEY:
                initial_load_blocked.set()
                continue_initial_load.wait(timeout=2)
            return stored_values.get(key, default)

        def fake_set_value(key, value, *_args, **_kwargs):
            stored_values[key] = value
            return True

        def load_defaults():
            manager.load_supported_thing_model_models()

        def register_model():
            registration_started.set()
            manager.register_supported_thing_model("RACE-MODEL")
            registration_finished.set()

        with (
            mock.patch.object(manager, "_get_value", side_effect=fake_get_value),
            mock.patch.object(manager, "_set_value", side_effect=fake_set_value),
        ):
            initial_thread = threading.Thread(target=load_defaults, name="initial-load")
            initial_thread.start()
            self.assertTrue(initial_load_blocked.wait(timeout=2))

            registration_thread = threading.Thread(target=register_model)
            registration_thread.start()
            self.assertTrue(registration_started.wait(timeout=2))
            time.sleep(0.05)
            continue_initial_load.set()
            initial_thread.join(timeout=2)
            registration_thread.join(timeout=2)

        self.assertFalse(initial_thread.is_alive())
        self.assertFalse(registration_thread.is_alive())
        self.assertTrue(registration_finished.is_set())
        self.assertIn(
            "RACE-MODEL",
            json.loads(stored_values[SUPPORTED_THING_MODEL_MODELS_KEY]),
        )


if __name__ == "__main__":
    unittest.main()
