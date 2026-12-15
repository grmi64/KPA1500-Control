"""Offline regressions for blocked reads, worker loss, and service lifetime."""
import os
from pathlib import Path
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Sources'))
import engine
from reader_mailbox import ReaderEvents
from server import LocalServer, handler_for


def flood(config, events, commands, stop):
    # Several MiB of synthetic readings without a single status request.
    events.put(('action', dict(id='receipt', status='confirmed')))
    for i in range(2500):
        events.put(('state', dict(status='live', demo=True, age_seconds=0,
                                  fault_code='40' if i == 2 else '00',
                                  lcd='x' * 80, forward_watts=i)))
    config['_completion'].send([('error', 'Simulated reader stopped')])


def interrupted(config, events, commands, stop):
    # Model a process dying halfway through publishing an update.
    events.slot.lock.acquire()
    events.slot.buffer[:3] = b'bad'
    events.slot.length.value = 3
    config['_completion'].lock.acquire()
    os._exit(7)


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = engine.Controller(Path(directory.name) / 'settings.json', offline_only=True)

    def bounded(self, fn):
        result = queue.Queue()
        def run():
            try:
                result.put(fn())
            except Exception as exc:
                result.put(exc)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(3)
        self.assertFalse(t.is_alive(), 'Reader blocked status or disconnect')
        value = result.get_nowait()
        if isinstance(value, Exception):
            raise value
        return value

    def test_latest_reading_preserves_action_and_transient_fault(self):
        self.c.events = ReaderEvents()
        self.c.events.put(('action', dict(id='test', status='confirmed')))
        for i in range(500):
            self.c.events.put(('state', dict(status='live', age_seconds=0,
                                             forward_watts=i, fault_code='40' if i == 3 else '00')))
        self.assertLess(self.c.events.slot.length.value, 1024)
        s = self.c.snapshot()
        self.assertEqual(s['state']['forward_watts'], 499)
        self.assertEqual([x['code'] for x in s['faults']], ['40'])
        self.assertEqual([x['id'] for x in s['actions']], ['test'])
        self.assertEqual(self.c.snapshot()['faults'], s['faults'])

    def test_backlog_and_abrupt_exit_do_not_strand_readers_or_disconnect(self):
        for target in (flood, interrupted):
            with self.subTest(target=target.__name__):
                with patch.object(engine, 'worker_main', target):
                    self.c.connect(dict(mode='simulator'))
                worker = self.c.worker
                worker.join(8)
                if worker.is_alive():
                    worker.kill()
                    worker.join(2)
                    self.fail('Reader could not exit without a consumer')
                s = self.bounded(self.c.snapshot)
                self.assertEqual(s['state']['status'], 'error')
                self.assertIsNone(s['state']['forward_watts'])
                if target is flood:
                    self.assertEqual(s['state']['message'], 'Simulated reader stopped')
                    self.assertEqual(s['actions'][0]['status'], 'confirmed')
                    self.assertEqual(s['faults'][0]['code'], '40')
                else:
                    self.assertEqual(worker.exitcode, 7)
                self.assertEqual(self.bounded(self.c.snapshot)['state'], s['state'])
                self.bounded(self.c.disconnect)
                self.assertIsNone(self.c.worker)
        try:
            self.c.connect(dict(mode='simulator'))
            deadline = time.monotonic() + 5
            while self.c.snapshot()['state']['status'] != 'live':
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.025)
            self.assertEqual(self.c.snapshot()['actions'], [])
        finally:
            self.bounded(self.c.disconnect)

    def test_status_does_not_wait_for_writer(self):
        self.c.events = ReaderEvents()
        with self.c.events.slot.lock:
            self.assertEqual(self.bounded(self.c.snapshot)['state']['status'], 'disconnected')

    def test_startup_cannot_wait_for_disconnect_while_holding_guard(self):
        def start():
            with self.c.guard:
                self.c.connect(dict(mode='simulator'), power_request='synthetic')
        with self.c.operation, patch.object(engine.multiprocessing, 'Process') as process:
            with self.assertRaisesRegex(ValueError, 'connection change'):
                self.bounded(start)
            process.assert_not_called()

    def test_parent_loss_ends_service_and_reader(self):
        with LocalServer(('127.0.0.1', 0), handler_for(self.c, 'test')) as server:
            server.parent_pid = os.getppid()
            server.service_actions()
            with patch('server.os.getppid', return_value=server.parent_pid + 1):
                with self.assertRaises(KeyboardInterrupt):
                    server.service_actions()
        with patch('engine.multiprocessing.parent_process') as parent:
            parent.return_value.is_alive.return_value = False
            self.assertTrue(engine.StopFlag().is_set())

    def test_request_overload_does_not_create_more_threads(self):
        class Single(LocalServer):
            max_requests = 1
        with Single(('127.0.0.1', 0), handler_for(self.c, 'test')) as server:
            with socket.socket() as client:
                client.settimeout(2)
                client.connect(server.server_address)
                with server.slots, patch('server.threading.Thread') as create:
                    server.handle_request()
                    create.assert_not_called()
                    self.assertEqual(client.recv(1), b'')
            self.assertTrue(server.slots.acquire(False))
            server.slots.release()


if __name__ == '__main__':
    unittest.main()
