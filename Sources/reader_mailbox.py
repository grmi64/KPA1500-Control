"""One reader process, one controller. No pipe reads on the HTTP request path."""
import json
import multiprocessing
import queue
import time


class Slot:
    """Publish complete records. Never wait for a writer that may have died."""
    def __init__(self):
        self.lock = multiprocessing.Lock()
        self.buffer = multiprocessing.RawArray('c', 64 * 1024)
        self.length = multiprocessing.RawValue('i', 0)

    def write(self, value):
        data = json.dumps(value, separators=(',', ':')).encode()
        if len(data) > len(self.buffer):
            raise ValueError('Amplifier update too large.')
        self.buffer[:len(data)] = data
        self.length.value = len(data)

    def read(self):
        return json.loads(self.buffer[:self.length.value])

    def take(self):
        if not self.lock.acquire(False):
            raise queue.Empty
        try:
            if not self.length.value:
                raise queue.Empty
            result = self.read()
            self.length.value = 0
            return result
        finally:
            self.lock.release()

    def send(self, value):
        if not self.lock.acquire(timeout=0.5):
            raise TimeoutError('Amplifier update channel busy.')
        try:
            self.write(value)
        finally:
            self.lock.release()


class ReaderEvents:
    """Coalesce readings only. Keep acknowledgments and transient fault changes."""
    def __init__(self):
        self.slot = Slot()
        self.last_fault = None

    def take(self):
        return self.slot.take()

    def put(self, event):
        kind, data = event
        if not self.slot.lock.acquire(timeout=0.5):
            raise TimeoutError('Amplifier event channel busy.')
        try:
            pending = self.slot.read() if self.slot.length.value else []
            if kind == 'state':
                pending = [item for item in pending if item[0] != 'state']
                fault = data.get('fault_code')
                if fault != self.last_fault:
                    self.last_fault = fault
                    if fault and fault != '00':
                        faults = [item for item in pending if item[0] == 'fault']
                        if len(faults) >= 30:
                            pending.remove(faults[0])
                        pending.append(('fault', dict(code=fault, at=time.time(),
                                                      message=data.get('fault', 'Unknown fault'))))
            pending.append(event)
            self.slot.write(pending)
        finally:
            self.slot.lock.release()
