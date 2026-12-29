"""Qt notifications for supported thing-model registry changes."""

from PyQt5.QtCore import QObject, pyqtSignal


class ThingModelRegistryEvents(QObject):
    changed = pyqtSignal()


thing_model_registry_events = ThingModelRegistryEvents()
