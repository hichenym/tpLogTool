"""Thread-safe status events for device commands and wake operations."""

from collections import deque
from threading import Lock

from PyQt5.QtCore import QObject, pyqtSignal


_MAX_COMPLETED_OPERATION_HISTORY = 2048


class DeviceOperationEvents(QObject):
    status_changed = pyqtSignal(str, int, str, str)

    def __init__(self):
        super().__init__()
        self._lock = Lock()
        self._next_operation_id = 0
        self._latest_operation_by_sn = {}
        self._completed_operations = deque()

    @staticmethod
    def _device_key(sn):
        return str(sn or "").strip().upper()

    def begin(self, sn, status="下发命令"):
        device_key = self._device_key(sn)
        with self._lock:
            self._next_operation_id += 1
            operation_id = self._next_operation_id
            if device_key:
                self._latest_operation_by_sn[device_key] = operation_id

        if device_key:
            self.status_changed.emit(device_key, operation_id, status, "default")
        return operation_id

    def update(self, sn, operation_id, status, result="default"):
        device_key = self._device_key(sn)
        if not device_key:
            return False

        with self._lock:
            if self._latest_operation_by_sn.get(device_key) != operation_id:
                return False

        self.status_changed.emit(device_key, operation_id, status, result)
        return True

    def finish(self, sn, operation_id, status):
        if status == "success":
            status, result = "下发成功", "success"
        elif status == "offline":
            status, result = "设备离线", "failure"
        elif status == "wake_failed":
            status, result = "唤醒失败", "failure"
        else:
            status, result = "下发失败", "failure"

        if self.update(sn, operation_id, status, result):
            self.complete(sn, operation_id)

    def is_current(self, sn, operation_id):
        device_key = self._device_key(sn)
        with self._lock:
            return self._latest_operation_by_sn.get(device_key) == operation_id

    def invalidate(self, sn):
        device_key = self._device_key(sn)
        if not device_key:
            return
        with self._lock:
            self._latest_operation_by_sn.pop(device_key, None)

    def complete(self, sn, operation_id):
        device_key = self._device_key(sn)
        if not device_key:
            return

        with self._lock:
            if self._latest_operation_by_sn.get(device_key) != operation_id:
                return

            self._completed_operations.append((device_key, operation_id))
            while len(self._completed_operations) > _MAX_COMPLETED_OPERATION_HISTORY:
                old_key, old_operation_id = self._completed_operations.popleft()
                if self._latest_operation_by_sn.get(old_key) == old_operation_id:
                    del self._latest_operation_by_sn[old_key]


device_operation_events = DeviceOperationEvents()
