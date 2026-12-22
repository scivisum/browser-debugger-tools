import collections
import copy
import itertools
import json
import socket
import unittest

import pytest
import time
from parameterized import parameterized
from unittest import TestCase
from unittest.mock import patch, MagicMock, call, PropertyMock

from typing import Dict
from websocket import (
    WebSocketBadStatusException, WebSocketConnectionClosedException
)

from browserdebuggertools.exceptions import (
    DevToolsException,
    DomainNotEnabledError, DevToolsTimeoutException, MethodNotFoundError,
    InvalidParametersError, WebSocketBlockedException, MessagingThreadIsDeadError,
    ResourceNotFoundError, TargetCrashedError, TargetNotAttachedError, TargetNotFoundError
)
from browserdebuggertools.targets_manager import (
    _SessionManager, _WSMessageProducer, TargetsManager, _Target, _DOMManager, _BrowserConnection,
    ServiceWorkerTarget
)

MODULE_PATH = "browserdebuggertools.targets_manager."


@pytest.fixture()
def ws():
    _ws = MagicMock()
    _ws.side_effect = [
        '{"foo": "bar"}'
    ]
    return _ws


@pytest.fixture()
def producer(ws):
    with patch(MODULE_PATH + "websocket.create_connection"):
        p = _WSMessageProducer("wss://foo.com", MagicMock(), MagicMock())
        p.ws = ws
    return p


@pytest.fixture()
def session_manager():
    return _SessionManager(MagicMock(), "target", "session1", 30)


@pytest.fixture()
def target_info():
    class InfoFactory:

        def __init__(self):
            self._id = 0

        def get(self):
            self._id += 1
            if self._id == 6:
                return {
                    "id": "6",
                    "type": "service_worker",
                    "webSocketDebuggerUrl": f"ws://localhost:9222/devtools/page/{self._id}"
                }
            return {
                "id": f"{self._id}",
                "type": "page",
                "webSocketDebuggerUrl": f"ws://localhost:9222/devtools/page/{self._id}"
            }

    return InfoFactory()


class _TestTarget(_Target):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.wsm: MagicMock = MagicMock(timeout=10)
        self.dom_manager: MagicMock = MagicMock()


@pytest.fixture()
def target(target_info):

    class TargetFactory:
        @staticmethod
        def get():
            return _TestTarget(target_info.get(), 10, MagicMock(), domains={"Network": {}, "Page": {}})

    return TargetFactory()


@pytest.fixture
def targets_manager(target, target_info):

    class _TargetsManager(TargetsManager):

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._browser_connection = MagicMock()
            self._targets: Dict[str, _TestTarget] = {}
            while len(self._targets) < 5:
                t = target.get()
                self._targets[t.id] = t
            self.current_target_id = next(iter(self._targets.keys()))

        def _get_targets(self):
            return [target_info.get(), target_info.get()]

    return _TargetsManager(10, 9222)


class MockException(Exception):
    pass


class WSMessageProducerTest(TestCase):

    class MockWSMessageProducer(_WSMessageProducer):

        def _get_websocket(self):
            return MagicMock()

    def setUp(self):
        self.send_queue = collections.deque()
        self.messaging_thread = self.MockWSMessageProducer(
            "localhost:1111", self.send_queue, MagicMock()
        )
        self.ws_message_producer = self.messaging_thread


class SessionManagerTest(TestCase):

    def setUp(self):
        self.session_manager = _SessionManager(MagicMock(), "10", "session1", 1234)


class Test__WSMessageProducer__empty_send_queue(WSMessageProducerTest):

    def test(self):
        message1, message2, message3 = MagicMock(), MagicMock(), MagicMock()
        self.ws_message_producer._send_queue.append(message1)
        self.ws_message_producer._send_queue.append(message2)
        self.ws_message_producer._send_queue.append(message3)

        self.ws_message_producer._empty_send_queue()

        self.assertListEqual([
            call.send(message1),
            call.send(message2),
            call.send(message3)
        ], self.ws_message_producer.ws.mock_calls)
        self.assertFalse(self.ws_message_producer._send_queue)

    def test_fail(self):
        message1, message2, message3 = MagicMock(), MagicMock(), MagicMock()
        self.ws_message_producer._send_queue.append(message1)
        self.ws_message_producer._send_queue.append(message2)
        self.ws_message_producer._send_queue.append(message3)
        self.ws_message_producer.ws.send.side_effect = [None, MockException(), None]

        with self.assertRaises(MockException):
            self.ws_message_producer._empty_send_queue()

        self.assertListEqual([
            call.send(message1),
            call.send(message2),
        ], self.ws_message_producer.ws.mock_calls)
        self.assertListEqual([
            message2,
            message3,
        ], list(self.ws_message_producer._send_queue))

    @patch(MODULE_PATH + "time")
    def test_records_progress(self, time_):
        time_.time.side_effect = [10, 11]
        self.ws_message_producer._send_queue.extend([MagicMock(), MagicMock()])

        self.ws_message_producer._empty_send_queue()

        self.assertEqual(11, self.ws_message_producer._last_ws_attempt)


class Test__WSMessageProducer__empty_websocket(WSMessageProducerTest):

    def setUp(self):
        super(Test__WSMessageProducer__empty_websocket, self).setUp()
        self.message1 = '{"1": "foo"}'
        self.message2 = '{"2": "foo"}'
        self.message3 = '{"3": "foo"}'
        self.message4 = '{"4": "foo"}'
        self.processed_messages = []

        def callback(message):
            self.processed_messages.append(message)

        self.ws_message_producer._on_message = callback

    def test(self):
        self.ws_message_producer.ws.recv.side_effect = [
            self.message1, self.message2, self.message3,
            socket.error("[Errno 11] Resource temporarily unavailable"),
        ]

        more_pending = self.ws_message_producer._empty_websocket()

        self.assertFalse(more_pending)
        self.assertListEqual([
            {"1": "foo"},
            {"2": "foo"},
            {"3": "foo"},
        ], self.processed_messages)

    @patch(MODULE_PATH + "_WSMessageProducer._MAX_RECV_TIME", 2)
    @patch(MODULE_PATH + "time")
    def test_records_progress(self, time_):
        time_.time.side_effect = [100, 100.5, 101]
        self.ws_message_producer.ws.recv.side_effect = [
            self.message1, self.message2,
            socket.error("[Errno 11] Resource temporarily unavailable"),
        ]

        self.ws_message_producer._empty_websocket()

        self.assertEqual(101, self.ws_message_producer._last_ws_attempt)

    @patch(MODULE_PATH + "_WSMessageProducer._MAX_RECV_TIME", 2)
    @patch(MODULE_PATH + "time")
    def test_yields_after_max_recv_time(self, time_):
        time_.time.side_effect = [100, 101, 102, 103]
        self.ws_message_producer.ws.recv.side_effect = [
            self.message1, self.message2, self.message3, self.message4,
        ]

        more_pending = self.ws_message_producer._empty_websocket()

        self.assertTrue(more_pending)
        self.assertListEqual([
            {"1": "foo"},
            {"2": "foo"},
        ], self.processed_messages)
        self.assertEqual(102, self.ws_message_producer._last_ws_attempt)

    def test_other_socket_error(self):
        self.ws_message_producer.ws.recv.side_effect = [
            self.message1, self.message2, socket.error(), self.message3
        ]

        with self.assertRaises(socket.error):
            self.ws_message_producer._empty_websocket()

        self.assertListEqual([
            {"1": "foo"},
            {"2": "foo"},
        ], self.processed_messages)

    def test_fail(self):
        self.ws_message_producer.ws.recv.side_effect = [
            self.message1, self.message2, MockException(), self.message3
        ]

        with self.assertRaises(MockException):
            self.ws_message_producer._empty_websocket()

        self.assertListEqual([
            {"1": "foo"},
            {"2": "foo"},
        ], self.processed_messages)


@patch(MODULE_PATH + "_WSMessageProducer._empty_send_queue", MagicMock())
@patch(MODULE_PATH + "_WSMessageProducer._empty_websocket", MagicMock())
class Test__WSMessageProducer_run(WSMessageProducerTest):

    def prepare(self, time_):
        self.next_time = 0

        def increment_time():
            current_time = self.next_time
            self.next_time += 1
            if current_time == 10:
                self.ws_message_producer.stop()

            return current_time

        time_.time = increment_time

    @patch(MODULE_PATH + "_WSMessageProducer._POLL_INTERVAL", 0)
    @patch(MODULE_PATH + "time")
    def test(self, time_):
        self.prepare(time_)

        self.ws_message_producer.run()

        self.assertEqual(10, self.ws_message_producer._last_ws_attempt)

    @patch(MODULE_PATH + "_WSMessageProducer._POLL_INTERVAL", 0)
    @patch(MODULE_PATH + "time")
    def test_exception(self, time_):
        exception = Exception()
        self.ws_message_producer._empty_send_queue.side_effect = exception
        self.prepare(time_)

        self.ws_message_producer.run()

        self.assertEqual(0, self.ws_message_producer._last_ws_attempt)
        self.assertEqual(exception, self.ws_message_producer.exception)

    def test_wait_timeout(self):

        def _stop():
            self.ws_message_producer._continue = False

        self.ws_message_producer._empty_send_queue = MagicMock()
        self.ws_message_producer._empty_websocket.side_effect = _stop
        self.ws_message_producer.poll_signal.clear = MagicMock()
        start = time.time()

        self.ws_message_producer.run()

        self.assertGreater(time.time() - start, 1)
        self.ws_message_producer.poll_signal.clear.assert_not_called()

    def test_poll_signal_set(self):

        def _stop():
            self.ws_message_producer._continue = False

        self.ws_message_producer._empty_send_queue = MagicMock()
        self.ws_message_producer._empty_websocket.side_effect = _stop
        self.ws_message_producer.poll_signal.set()
        self.ws_message_producer.poll_signal.clear = MagicMock()

        start = time.time()
        self.ws_message_producer.run()

        self.assertLess(time.time() - start, 1)
        self.ws_message_producer.poll_signal.clear.assert_called_once_with()

    def test_more_messages_pending(self):
        self.ws_message_producer._empty_send_queue = MagicMock()
        self.ws_message_producer._empty_websocket = MagicMock(side_effect=[True, False])
        self.ws_message_producer.poll_signal.wait = MagicMock(
            side_effect=lambda _timeout: self.ws_message_producer.stop()
        )

        self.ws_message_producer.run()

        self.assertEqual(2, self.ws_message_producer._empty_send_queue.call_count)
        self.ws_message_producer.poll_signal.wait.assert_called_once_with(1)


class Test__WSMessagingThread_blocked(WSMessageProducerTest):

    def test_thread_not_started(self):

        self.messaging_thread._last_ws_attempt = None

        self.assertFalse(self.messaging_thread.blocked)

    @patch(f"{MODULE_PATH }time")
    def test_thread_blocked(self, _time):

        now = 100
        _time.time.return_value = now

        self.messaging_thread._last_ws_attempt = now - self.messaging_thread._BLOCKED_TIMEOUT - 1

        self.assertTrue(self.messaging_thread.blocked)

    @patch(f"{MODULE_PATH }time")
    def test_thread_not_blocked(self, _time):

        now = 100
        _time.time.return_value = now

        self.messaging_thread._last_ws_attempt = now - self.messaging_thread._BLOCKED_TIMEOUT + 1

        self.assertFalse(self.messaging_thread.blocked)


@patch(MODULE_PATH + "_WSMessageProducer.is_alive", MagicMock())
class Test__WSMessageProducer_health_check(WSMessageProducerTest):

    @patch(MODULE_PATH + "_WSMessageProducer.blocked", new_callable=PropertyMock)
    def test_fine(self, blocked):
        self.ws_message_producer.is_alive.return_value = True
        blocked.return_value = False

        self.ws_message_producer.health_check()

    @patch(MODULE_PATH + "_WSMessageProducer.close")
    @patch(MODULE_PATH + "_WSMessageProducer.blocked", new_callable=PropertyMock)
    def test_blocked(self, close, blocked):
        self.ws_message_producer.is_alive.return_value = True
        blocked.return_value = True

        with self.assertRaises(WebSocketBlockedException):
            self.ws_message_producer.health_check()

        close.assert_called_once_with()

    def test_stopped_with_exception(self):
        self.ws_message_producer.is_alive.return_value = False
        self.ws_message_producer.exception = MockException()

        with self.assertRaises(MockException):
            self.ws_message_producer.health_check()

    def test_stopped_no_exception(self):
        self.ws_message_producer.is_alive.return_value = False
        self.ws_message_producer.exception = None

        with self.assertRaises(MessagingThreadIsDeadError):
            self.ws_message_producer.health_check()


class Test_SessionManager__process_message(SessionManagerTest):

    def test_result(self):
        mock_result = MagicMock()
        message = {"id": 1, "result": mock_result}

        self.session_manager._process_message(message)

        self.assertEqual(mock_result, self.session_manager._results[1])

    def test_error(self):
        mock_result = MagicMock()
        mock_error = {"error": mock_result}
        message = {"id": 1, "error": mock_result}

        self.session_manager._process_message(message)

        self.assertEqual(mock_error, self.session_manager._results[1])

    def test_event(self):
        self.session_manager._events["MockDomain"] = []
        mock_event = {"method": "MockDomain.mockMethod", "params": MagicMock}

        self.session_manager._process_message(mock_event)

        self.assertIn(mock_event, self.session_manager._events["MockDomain"])

    def test_internal_event(self):
        self.session_manager._events["MockDomain"] = []
        mock_event_handler = MagicMock()
        self.session_manager.event_handlers = {
            "MockEvent": mock_event_handler
        }
        self.session_manager._internal_events = {"MockDomain.mockMethod": mock_event_handler}
        mock_event = {"method": "MockDomain.mockMethod", "params": MagicMock}

        self.session_manager._process_message(mock_event)

        self.assertIn(mock_event, self.session_manager._events["MockDomain"])
        self.assertTrue(mock_event_handler.handle.called)

    def test_target_crashed(self):

        self.session_manager._process_message({"method": "Inspector.targetCrashed", "params": {}})

        self.assertEqual(1, self.session_manager._crash_count)


@patch(MODULE_PATH + "websocket.send", MagicMock())
class Test_SessionManager_execute(SessionManagerTest):

    def test(self):

        domain = "Page"
        method = "navigate"

        self.session_manager._wait_for_result = MagicMock()
        self.session_manager._send = MagicMock()
        self.session_manager._next_result_id = 3

        self.session_manager.execute(domain, method, None)

        self.assertEqual(4, self.session_manager._next_result_id)
        self.session_manager._wait_for_result.assert_called_once_with(4)
        self.session_manager._send.assert_called_once_with({
            "id": 4, "method": "%s.%s" % (domain, method), "params": {}
        })

    @patch(MODULE_PATH + "_SessionManager._execute", new=MagicMock())
    def test_error(self):

        self.session_manager._wait_for_result = MagicMock(
            return_value={"error": {"code": -32602, "message": "Invalid interceptionId"}}
        )

        with self.assertRaises(InvalidParametersError):
            self.session_manager.execute(MagicMock(), MagicMock(), None)


class Test_SessionManager_get_result(SessionManagerTest):

    def test_not_found(self):
        self.session_manager._results = {1: {"id": 1, "foo": "bar"}}

        result = self.session_manager.get_result(2)

        self.assertIsNone(result)
        self.assertEqual({1: {"id": 1, "foo": "bar"}}, self.session_manager._results)

    def test_found(self):
        self.session_manager._results = {
            1: {"id": 1, "foo": "bar"},
            2: {"id": 2, "spam": "eggs"}
        }

        result = self.session_manager.get_result(2)

        self.assertEqual({"id": 2, "spam": "eggs"}, result)
        self.assertEqual({1: {"id": 1, "foo": "bar"}}, self.session_manager._results)

    def test_error_in_result(self):
        self.session_manager._results = {
            1: {"id": 1, "foo": "bar"},
            2: {"id": 2, "error": {"code": -32602, "message": "boom!"}}
        }

        with self.assertRaises(InvalidParametersError):
            self.session_manager.get_result(2)


class Test_SessionManager_clear_results(SessionManagerTest):

    def test(self):
        self.session_manager._results = {1: {"id": 1, "foo": "bar"}}
        self.session_manager._next_result_id = 1

        self.session_manager.clear_results()

        self.assertEqual({}, self.session_manager._results)
        self.assertEqual(1, self.session_manager._next_result_id)


class Test_SessionManager_add_domain(SessionManagerTest):

    def test_new_domain(self):
        self.session_manager._domains = {}
        self.session_manager._add_domain("MockDomain", {})

        self.assertEqual({"MockDomain": {}}, self.session_manager._domains)
        self.assertEqual({"MockDomain": []}, self.session_manager._events)

    def test_existing_domain(self):
        self.session_manager._domains = {"MockDomain": {}}
        mock_events = [MagicMock(), MagicMock()]
        self.session_manager._events["MockDomain"] = mock_events
        self.session_manager._add_domain("MockDomain", {"test": 1})

        self.assertEqual({"MockDomain": {}}, self.session_manager._domains)
        self.assertEqual({"MockDomain": mock_events}, self.session_manager._events)


class Test_SessionManager_remove_domain(SessionManagerTest):

    def test_existing_domain(self):

        domain = "MockDomain"

        self.session_manager._domains = {domain: {}}
        self.session_manager._events = {domain: []}

        self.session_manager._remove_domain(domain)

        self.assertEqual(self.session_manager._domains, {})
        self.assertEqual(self.session_manager._events, {})

    def test_invalid(self):

        domain = "MockDomain"

        self.session_manager._domains = {domain: {}}
        self.session_manager._events = {domain: []}

        self.session_manager._remove_domain("InvalidMockDomain")

        self.assertEqual(self.session_manager._domains, {domain: {}})
        self.assertEqual(self.session_manager._events, {domain: []})


class Test_SessionManager_get_events(SessionManagerTest):

    def setUp(self):
        super(Test_SessionManager_get_events, self).setUp()
        self.domain = "MockDomain"
        self.session_manager._domains = {self.domain: {}}

    @patch(MODULE_PATH + "_SessionManager._check_message_producer")
    def test_no_clear(self, _check_message_producer):

        self.mock_events = {self.domain: [MagicMock()]}
        self.session_manager._events = self.mock_events

        events = self.session_manager.get_events(self.domain)

        self.assertEqual(self.mock_events[self.domain], events)
        self.assertEqual(self.mock_events, self.session_manager._events)

    def test_domain_not_enabled(self):
        self.session_manager._domains = {}
        with self.assertRaises(DomainNotEnabledError):
            self.session_manager.get_events("MockDomain")

    @patch(MODULE_PATH + "_SessionManager._check_message_producer")
    def test_clear(self, _check_message_producer):

        self.mock_events = {self.domain: [MagicMock()]}
        self.session_manager._events = copy.deepcopy(self.mock_events)

        events = self.session_manager.get_events(self.domain, clear=True)

        self.assertEqual(self.mock_events[self.domain], events)
        self.assertEqual([], self.session_manager._events[self.domain])


class Test_SessionManager_reset(SessionManagerTest):

    def test(self):
        self.session_manager.domains = ["Page", "Network"]
        self.session_manager._events = {
            "Page": [MagicMock(), MagicMock()],
            "Network": [MagicMock(), MagicMock()]
        }
        self.session_manager._results = {1: MagicMock()}
        self.session_manager._next_result_id = 2

        self.session_manager.reset()

        for key, value in self.session_manager._events.items():
            self.assertEqual([], value)
        self.assertFalse(self.session_manager._results)
        self.assertEqual(2, self.session_manager._next_result_id)


@patch(MODULE_PATH + "_SessionManager.execute")
@patch(MODULE_PATH + "_SessionManager._add_domain")
class Test_SessionManager_enable_domain(SessionManagerTest):

    def test_no_parameters(self, _add_domain, execute):

        domain_name = "Network"

        self.session_manager.enable_domain(domain_name)

        execute.assert_called_once_with(domain_name, "enable", {})
        _add_domain.assert_called_once_with(domain_name, {})

    def test_with_parameters(self, _add_domain, execute):

        domain_name = "Network"
        parameters = {"some": "param"}

        self.session_manager.enable_domain(domain_name, parameters=parameters)

        execute.assert_called_once_with(domain_name, "enable", parameters)
        _add_domain.assert_called_once_with(domain_name, parameters)

    def test_invalid_domain(self, _add_domain, execute):

        domain_name = "Network"
        execute.side_effect = [MethodNotFoundError("Domain not found")]

        with self.assertRaises(MethodNotFoundError):
            self.session_manager.enable_domain(domain_name)

        execute.assert_called_once_with(domain_name, "enable", {})
        _add_domain.assert_not_called()


class Test_SessionManager_wait_for_result(SessionManagerTest):

    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test_succeed_immediately(self):
        mock_result = MagicMock()
        self.session_manager._results[1] = mock_result

        result = self.session_manager._wait_for_result(1)
        self.assertEqual(mock_result, result)

    @patch(MODULE_PATH + "time")
    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test_wait_and_then_succeed(self, mock_time):
        mock_result = MagicMock()
        self.session_manager._results = {}

        def sleep(_wait):
            self.session_manager._results[1] = mock_result

        mock_time.sleep = sleep

        self.session_manager.timer = MagicMock(timed_out=False)

        result = self.session_manager._wait_for_result(1)

        self.assertEqual(mock_result, result)

    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=True)))
    def test_timed_out(self):
        self.session_manager.timer = MagicMock(timed_out=True)
        with self.assertRaises(DevToolsTimeoutException):
            self.session_manager._wait_for_result(1)

    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test_detached(self):
        self.session_manager.on_detached("Target 10 was detached")

        with self.assertRaisesRegex(TargetNotAttachedError, "Target 10 was detached"):
            self.session_manager._wait_for_result(1)

    @patch(MODULE_PATH + "time")
    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test_crashed(self, mockTime):
        mockTime.sleep = lambda _wait: self.session_manager._process_message(
            {"method": "Inspector.targetCrashed", "params": {}}
        )

        with self.assertRaises(TargetCrashedError):
            self.session_manager._wait_for_result(1)

    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test_crashed_before_command(self):
        self.session_manager._crash_count = 1
        self.session_manager._results[1] = {"value": 1}

        result = self.session_manager._wait_for_result(1)

        self.assertEqual({"value": 1}, result)


@patch(MODULE_PATH + "logging")
class Test_WSMessageProducer_ws_io:

    @pytest.fixture
    def _producer(self, producer):
        self._close = patch.object(producer, "close").start()
        return producer

    def test_WebSocketConnectionClosedException(self, _logging, _producer):
        with _producer._ws_io():
            raise WebSocketConnectionClosedException("foo")

        _logging.warning.assert_called_once_with(
            "WS messaging thread terminated due to closed connection"
        )
        self._close.assert_called_once_with()

    def test_other_exception(self, _logging, _producer):

        e = Exception("foo")

        with _producer._ws_io():
            raise e

        _logging.warning.assert_called_once_with(
            "WS messaging thread terminated with exception", exc_info=True
        )
        self._close.assert_called_once_with()
        assert e == _producer.exception


class Test_Target(unittest.TestCase):

    def setUp(self):
        self.connection = MagicMock()
        self.target = _Target({"id": 4, "type": "Page"}, 10, self.connection, domains={"Page": {}})

    def test_id(self):
        self.assertEqual(4, self.target.id)

    def test_type(self):
        self.assertEqual("Page", self.target.type)

    @patch(MODULE_PATH + "_SessionManager")
    def test_attach(self, _SessionManager):
        self.target.attach()

        self.connection.attach_to_target.assert_called_once_with(4)
        _SessionManager.assert_called_once_with(
            self.connection, 4, self.connection.attach_to_target.return_value, 10, domains={"Page": {}},
            wait_for_domains=True
        )
        self.assertEqual(_SessionManager.return_value, self.target.wsm)
        self.assertEqual(_SessionManager.return_value, self.target.dom_manager._socket_handler)

    @patch(MODULE_PATH + "_SessionManager")
    def test_attach_session(self, _SessionManager):
        target = _Target({"id": 4, "type": "page"}, 10, self.connection, session_id="session", domains={"Page": {}})

        target.attach()

        self.connection.attach_to_target.assert_not_called()
        _SessionManager.assert_called_once_with(
            self.connection, 4, "session", 10, domains={"Page": {}}, wait_for_domains=False
        )

    @patch(MODULE_PATH + "_SessionManager")
    def test_detach(self, _SessionManager):
        self.target.attach()

        self.target.detach()

        _SessionManager.return_value.close.assert_called_once_with()

    def test_detach_notAttached(self):
        self.target.detach()

    @patch(MODULE_PATH + "_SessionManager")
    def test_reset(self, _SessionManager):
        self.target.attach()
        self.target.dom_manager.reset = MagicMock()

        self.target.reset()

        _SessionManager.return_value.reset.assert_called_once_with()
        self.target.dom_manager.reset.assert_called_once_with()

    def test_reset_notAttached(self):
        with self.assertRaises(TargetNotAttachedError):
            self.target.reset()


class Test_ServiceWorkerTarget_attach(TestCase):

    @patch(MODULE_PATH + "_SessionManager")
    def test(self, _SessionManager):
        connection = MagicMock()
        connection.attach_to_target.return_value = "session1"
        target = ServiceWorkerTarget({"id": "6", "type": "service_worker"}, 10, connection)

        target.attach()

        connection.attach_to_target.assert_called_once_with("6")
        _SessionManager.assert_called_once_with(
            connection, "6", "session1", 10, domains={}, wait_for_domains=True
        )
        self.assertEqual(_SessionManager.return_value, target.wsm)


class Test_TargetsManager_get_opened_javascript_dialog:

    def test(self, targets_manager):
        eventHandler = MagicMock()
        targets_manager.current_target.wsm.event_handlers.javascriptDialog = eventHandler

        dialog = targets_manager.get_opened_javascript_dialog()

        assert dialog == eventHandler.get_opened_javascript_dialog.return_value


class Test_TargetsManager_get_page_source:

    def test(self, targets_manager):
        eventHandler = MagicMock()
        targets_manager.current_target.wsm.event_handlers.pageLoad = eventHandler

        source = targets_manager.get_page_source()

        assert source == targets_manager.current_target.dom_manager.get_outer_html.return_value
        targets_manager.current_target.dom_manager.get_outer_html.assert_called_once_with(
            eventHandler.get_root_backend_node_id.return_value
        )


class Test_TargetsManager_get_iframe_source_content:

    def test(self, targets_manager):
        content = targets_manager.get_iframe_source_content("x-path")

        assert targets_manager.current_target.dom_manager.get_iframe_html.return_value == content
        targets_manager.current_target.dom_manager.get_iframe_html.assert_called_once_with("x-path")


class Test_TargetsManager_get_url:

    def test(self, targets_manager):
        eventHandler = MagicMock()
        targets_manager.current_target.wsm.event_handlers.pageLoad = eventHandler

        url = targets_manager.get_url()

        assert url == eventHandler.get_current_url()


class Test_TargetsManager_set_timeout:

    def test(self, targets_manager):
        assert targets_manager.current_target.wsm.timeout == 10
        with targets_manager.set_timeout(333):
            assert targets_manager.current_target.wsm.timeout == 333
        assert targets_manager.current_target.wsm.timeout == 10


class Test_TargetsManager_get_all_events:

    def test(self, targets_manager):
        get_events1 = patch.object(targets_manager._targets["1"].wsm, "get_events").start()
        get_events1.return_value = [{
            "method": "Network.requestWillBeSent", "params": {"requestId": "1"}
        }]
        get_events2 = patch.object(targets_manager._targets["2"].wsm, "get_events").start()
        get_events2.return_value = [{
            "method": "Network.requestWillBeSent", "params": {"requestId": "2"}
        }]
        assert [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "1"}},
            {"method": "Network.requestWillBeSent", "params": {"requestId": "2"}}
        ] == targets_manager.get_all_events("Network")
        get_events1.assert_called_once_with("Network")
        get_events2.assert_called_once_with("Network")

    def test_clear_true(self, targets_manager):
        targets_manager.get_all_events("Page", clear=True)
        for target in targets_manager._targets.values():
            target.wsm.get_events.assert_called_once_with("Page", clear=True)

    def test_clear_false(self, targets_manager):
        targets_manager.get_all_events("Page", clear=True)
        for target in targets_manager._targets.values():
            target.wsm.get_events.assert_called_once_with("Page", clear=True)


class Test_TargetsManager_get_events:

    def test(self, targets_manager):
        events = targets_manager.get_events("Page", clear=True)

        assert targets_manager.current_target.wsm.get_events.return_value == events
        targets_manager.current_target.wsm.get_events.assert_called_once_with("Page", clear=True)


class Test_TargetsManager_execute:

    def test(self, targets_manager):
        result = targets_manager.execute("domain", "method", params={"foo": "baa"})

        assert targets_manager.current_target.wsm.execute.return_value == result


@patch.object(TargetsManager, "_get_browser_version", return_value={"webSocketDebuggerUrl": "ws://localhost/browser"})
@patch(MODULE_PATH + "_WSMessageProducer")
class Test_TargetsManager_execute_on_browser(TestCase):

    @patch.object(_BrowserConnection, "execute", return_value={"browserContextId": "demo"})
    def test(self, execute, producerClass, _getVersion):
        manager = TargetsManager(5, 9222)

        result = manager.execute_on_browser("Target", "createBrowserContext", {"disposeOnDetach": True})

        self.assertEqual({"browserContextId": "demo"}, result)
        execute.assert_called_once_with("Target", "createBrowserContext", {"disposeOnDetach": True})
        producerClass.assert_called_once()

    @patch.object(_BrowserConnection, "execute")
    def test_reuses_browser_connection_when_pages_detach(self, _execute, producerClass, _getVersion):
        manager = TargetsManager(5, 9222)

        manager.execute_on_browser("Target", "createBrowserContext")
        manager.detach_pages()
        manager.execute_on_browser("Target", "disposeBrowserContext", {"browserContextId": "demo"})
        manager.detach_all()

        producerClass.assert_called_once()
        producerClass.return_value.stop.assert_called_once_with()


class Test_TargetsManager_enable_domain:

    def test(self, targets_manager):
        targets_manager.enable_domain("Fetch", parameters={"foo": "bar"})
        targets_manager._targets[
            targets_manager.current_target_id
        ].wsm.enable_domain.assert_called_once_with(
            "Fetch", parameters={"foo": "bar"}
        )


class Test_TargetsManager_disable_domain:

    def test(self, targets_manager):
        targets_manager.enable_domain("Fetch", parameters={"foo": "bar"})

        targets_manager.disable_domain("Fetch")

        targets_manager.current_target.wsm.disable_domain("Fetch")
        assert "Fetch" not in targets_manager._domains

    def test_domainNotEnabled(self, targets_manager):
        try:
            targets_manager.disable_domain("Fetch")
        except DomainNotEnabledError:
            pass
        else:
            raise Exception("Expected DomainNotEnabledError")


class Test_TargetsManager_switch_target_and_current_target:

    def test(self, targets_manager):
        targets_manager.switch_target("1")

        assert targets_manager.current_target.id == "1"

        targets_manager.switch_target("3")

        assert targets_manager.current_target.id == "3"


class Test_TargetsManager_detach_all:

    def test(self, targets_manager):
        targets = targets_manager._targets.values()
        assert len(targets) > 0

        webSocketManagers = [target.wsm for target in targets]
        targets_manager.detach_all()

        for webSocketManager in webSocketManagers:
            webSocketManager.close.assert_called_once_with()


class Test_TargetsManager_reset:

    def test(self, targets_manager):
        targets = targets_manager._targets.values()
        assert len(targets) > 0

        targets_manager.reset()

        for target in targets:
            target.wsm.reset.assert_called_once_with()
            target.dom_manager.reset.assert_called_once_with()


class Test_TargetsManager_refresh_targets:

    @staticmethod
    def _check(expected: Dict[str, dict], actual: Dict[str, _Target]):
        assert expected.keys() == actual.keys()
        for id_ in expected:
            assert expected[id_] == actual[id_].info

    @patch.object(_Target, "attach")
    def test(self, attach, targets_manager):
        self._check(actual=targets_manager.targets, expected={
            "1": {
                "id": "1", "type": "page",
                "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/1"
            },
            "2": {
                "id": "2", "type": "page",
                "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/2"
            },
            "3": {
                "id": "3", "type": "page",
                "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/3"
            },
            "4": {
                "id": "4", "type": "page",
                "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/4"
            },
            "5": {
                "id": "5", "type": "page",
                "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/5"
            }
        })

        targets_manager.refresh_targets()
        self._check(
            actual=targets_manager.targets,
            expected={
                # "6": {
                #     "id": "6", "type": "page",
                #     "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/6"
                # },
                "7": {
                    "id": "7", "type": "page",
                    "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/7"
                }
            }
        )

    @patch.object(_Target, "attach", autospec=True)
    @patch.object(TargetsManager, "_get_targets")
    @patch.object(TargetsManager, "browser_connection")
    def test_skips_target_that_disappears_during_attachment(self, _browserConnection, getTargets, attach):
        manager = TargetsManager(5, 9222)
        gone = {"id": "gone", "type": "page"}
        active = {"id": "active", "type": "page"}
        getTargets.side_effect = [[gone, active], [active]]

        def attachTarget(target):
            if target.id == "gone":
                raise ResourceNotFoundError("No target with given id found")

        attach.side_effect = attachTarget

        assert {"active": active} == {
            targetID: target.info for targetID, target in manager.refresh_targets().items()
        }
        assert attach.call_count == 2

    @patch.object(_Target, "attach")
    @patch.object(TargetsManager, "_get_targets")
    @patch.object(TargetsManager, "browser_connection")
    def test_preserves_error_if_target_is_still_listed(self, _browserConnection, getTargets, attach):
        manager = TargetsManager(5, 9222)
        target = {"id": "active", "type": "page"}
        getTargets.side_effect = [[target], [target]]
        attach.side_effect = ResourceNotFoundError("No target with given id found")

        with pytest.raises(ResourceNotFoundError):
            manager.refresh_targets()

    @patch.object(_Target, "attach")
    @patch.object(TargetsManager, "_get_targets")
    @patch.object(TargetsManager, "browser_connection")
    def test_preserves_unrelated_error(self, _browserConnection, getTargets, attach):
        manager = TargetsManager(5, 9222)
        getTargets.return_value = [{"id": "active", "type": "page"}]
        attach.side_effect = DevToolsTimeoutException("Timed out")

        with pytest.raises(DevToolsTimeoutException):
            manager.refresh_targets()

        getTargets.assert_called_once_with()


class Test_TargetsManager_refresh_targets_auto_attached(TestCase):

    @patch.object(_Target, "attach")
    @patch.object(TargetsManager, "_get_targets")
    @patch.object(TargetsManager, "browser_connection")
    def test_keeps_target_adopted_after_listing(self, _browserConnection, getTargets, _attach):
        manager = TargetsManager(5, 9222)
        adopted = MagicMock()

        def getTargetsThenAdopt():
            manager._targets["popup"] = adopted
            return [{"id": "active", "type": "page"}]

        getTargets.side_effect = getTargetsThenAdopt

        result = manager.refresh_targets()

        self.assertEqual({"active", "popup"}, set(result))
        adopted.detach.assert_not_called()

    @patch.object(_Target, "detach")
    @patch.object(_Target, "attach")
    @patch.object(TargetsManager, "_get_targets")
    @patch.object(TargetsManager, "browser_connection")
    def test_detaches_duplicate_adopted_during_attach(self, _browserConnection, getTargets, attach, detach):
        manager = TargetsManager(5, 9222)
        adopted = MagicMock()
        getTargets.return_value = [{"id": "active", "type": "page"}]
        attach.side_effect = lambda: manager._targets.update(active=adopted)

        result = manager.refresh_targets()

        self.assertIs(adopted, result["active"])
        detach.assert_called_once_with()


class Test_TargetsManager_targets:

    def test(self, targets_manager):
        targets = targets_manager.targets

        assert [targetID for targetID in targets.keys()] == ["1", "2", "3", "4", "5"]


@patch.object(TargetsManager, "browser_connection", new_callable=PropertyMock)
class Test_TargetsManager__get_targets(unittest.TestCase):

    def test(self, browserConnection):
        browserConnection.return_value.execute.return_value = {"targetInfos": [
            {"targetId": "1", "type": "page", "url": "about:blank"},
            {"targetId": "2", "type": "service_worker", "url": "chrome-extension://a/service.js"},
        ]}
        targetsManager = TargetsManager(10, 9222)

        targets = targetsManager._get_targets()

        browserConnection.return_value.execute.assert_called_once_with("Target", "getTargets")
        self.assertEqual([
            {"id": "1", "targetId": "1", "type": "page", "url": "about:blank"},
            {"id": "2", "targetId": "2", "type": "service_worker", "url": "chrome-extension://a/service.js"},
        ], targets)


@patch.object(TargetsManager, "refresh_targets")
@patch.object(TargetsManager, "browser_connection", new_callable=PropertyMock)
class Test_TargetsManager_create_tab(unittest.TestCase):

    def test(self, browserConnection, refreshTargets):
        browserConnection.return_value.execute.return_value = {"targetId": "6"}
        targetsManager = TargetsManager(10, 9222)
        tab = MagicMock()
        refreshTargets.side_effect = lambda: targetsManager._targets.update({"6": tab})

        result = targetsManager.create_tab()

        browserConnection.return_value.execute.assert_called_once_with(
            "Target", "createTarget", {"url": "about:blank"}
        )
        refreshTargets.assert_called_once_with()
        self.assertEqual(tab, result)


class Test_TargetsManager_get_service_worker(unittest.TestCase):

    def setUp(self):
        self._targets_manager = TargetsManager(10, 9222)
        self._targets_manager._browser_connection = MagicMock()
        self._targets_manager._get_targets = MagicMock()
        self._targets_manager._get_targets.return_value = [
            {
                "description": "",
                "devtoolsFrontendUrl":
                    "/devtools/inspector.html?ws=172.17.0.2:10000/devtools/page/extension-id",
                "id": "extension-id",
                "title": "Service Worker chrome-extension://..../service.js",
                "type": "service_worker",
                "url": "chrome-extension://..../service.js",
                "webSocketDebuggerUrl": "ws://172.17.0.2:10000/devtools/page/extension-ID"
            },
            {
                "description": "",
                "devtoolsFrontendUrl":
                    "/devtools/inspector.html?ws=172.17.0.2:10001/devtools/page/other-extension-id",
                "id": "other-extension-id",
                "title": "Service Worker chrome-extension://ih...gi/other-service.js",
                "type": "service_worker",
                "url": "chrome-extension://ih...gi/other-service.js",
                "webSocketDebuggerUrl": "ws://172.17.0.2:10000/devtools/page/other-extension-id"
            }
        ]

    def test(self):
        self.assertEqual(
            "extension-id", self._targets_manager.get_service_worker("service.js").id
        )
        self.assertEqual(
            "other-extension-id", self._targets_manager.get_service_worker("other-service.js").id
        )

    def test_target_not_found(self):
        with self.assertRaises(TargetNotFoundError):
            self._targets_manager.get_service_worker("not-installed")



class DOMManagerTest(TestCase):

    def setUp(self):
        self.socket_handler = MagicMock()
        self.dom_manager = _DOMManager(self.socket_handler)


class Test__DOMManager_get_outer_html(DOMManagerTest):

    def test(self):
        self.socket_handler.execute.return_value = {"outerHTML": "<html></html>"}

        outerHTML = self.dom_manager.get_outer_html(5)

        self.assertEqual(outerHTML, "<html></html>")
        self.socket_handler.execute.assert_called_once_with(
            "DOM", "getOuterHTML", {"backendNodeId": 5}
        )


class Test__DOMManager_get_iframe_html(DOMManagerTest):

    def test_exception_then_ok(self):

        html = "<html></html>"
        self.dom_manager._get_iframe_backend_node_id = MagicMock()
        self.dom_manager.get_outer_html = MagicMock(
            side_effect=[ResourceNotFoundError(), html]
        )

        self.assertEqual(html,  self.dom_manager.get_iframe_html("//iframe"))
        self.dom_manager._get_iframe_backend_node_id._assert_has_calls([
            call("//iframe"), call("//iframe")
        ])

    def test_exception_then_exception(self):

        self.dom_manager._get_iframe_backend_node_id = MagicMock()
        self.dom_manager.get_outer_html = MagicMock(
            side_effect=[ResourceNotFoundError(), ResourceNotFoundError()]
        )
        with self.assertRaises(ResourceNotFoundError):
            self.dom_manager.get_iframe_html("//iframe")


class Test__DOMManager__get_iframe_backend_node_id(DOMManagerTest):

    def test_already_cached(self):
        self.dom_manager._node_map = {"//iframe": 5}
        self.assertEqual(5, self.dom_manager._get_iframe_backend_node_id("//iframe"))

    def test_not_already_cached(self):
        node_info = {
            "node": {
                "contentDocument": {
                    "backendNodeId": 10
                }
            }
        }
        self.dom_manager._get_info_for_first_matching_node = MagicMock(return_value=node_info)
        self.dom_manager._node_map = {}

        self.assertEqual(10, self.dom_manager._get_iframe_backend_node_id("//iframe"))
        self.assertEqual({"//iframe": 10}, self.dom_manager._node_map)

    def test_cached_but_reset(self):
        self.dom_manager._node_map = {"//iframe": 5}
        node_info = {
            "node": {
                "contentDocument": {
                    "backendNodeId": 10
                }
            }
        }
        self.dom_manager.reset()

        self.dom_manager._get_info_for_first_matching_node = MagicMock(return_value=node_info)

        self.assertEqual(10, self.dom_manager._get_iframe_backend_node_id("//iframe"))
        self.assertEqual({"//iframe": 10}, self.dom_manager._node_map)

    def test_node_found_but_not_an_iframe(self):
        node_info = {"node": {}}
        self.dom_manager._get_info_for_first_matching_node = MagicMock(return_value=node_info)

        with self.assertRaises(ResourceNotFoundError):
            self.dom_manager._get_iframe_backend_node_id("//iframe")

    def test_node_not_found(self):
        self.dom_manager._get_info_for_first_matching_node = MagicMock(
            side_effect=ResourceNotFoundError()
        )
        with self.assertRaises(ResourceNotFoundError):
            self.dom_manager._get_iframe_backend_node_id("//iframe")


class Test__DOMManager__get_info_for_first_matching_node(DOMManagerTest):

    def test_ok(self):

        self.dom_manager._get_node_ids = MagicMock()
        self.dom_manager._get_node_ids.return_value.__enter__.return_value = [10, 4, 6]
        expected_node_info = MagicMock()
        self.dom_manager._describe_node = MagicMock(return_value=expected_node_info)

        actual_node_info = self.dom_manager._get_info_for_first_matching_node("//iframe")

        self.assertEqual(expected_node_info, actual_node_info)
        self.dom_manager._describe_node.assert_called_once_with(10)

    def test_no_matches(self):

        self.dom_manager._get_node_ids = MagicMock()
        self.dom_manager._get_node_ids.return_value.__enter__.return_value = []

        with self.assertRaises(ResourceNotFoundError):
            self.dom_manager._get_info_for_first_matching_node("//iframe")


class Test__DOMManager__get_node_ids(DOMManagerTest):

    def test_no_matches(self):
        self.dom_manager._discard_search = MagicMock()
        self.dom_manager._perform_search = MagicMock(
            return_value={"resultCount": 0, "searchId": "SomeID"}
        )

        with self.dom_manager._get_node_ids("//iframe") as node_ids:
            self.assertEqual([], node_ids)

        self.dom_manager._discard_search.assert_called_once_with("SomeID")

    def test_exception_getting_search_results(self):

        self.dom_manager._perform_search = MagicMock(return_value={
            "resultCount": 1, "searchId": "SomeID"
        })
        self.dom_manager._get_search_results = MagicMock(side_effect=ResourceNotFoundError())
        self.dom_manager._discard_search = MagicMock()

        with self.assertRaises(ResourceNotFoundError):
            with self.dom_manager._get_node_ids("//iframe"):
                pass

        self.dom_manager._discard_search.assert_called_once_with("SomeID")

    def test_exception_performing_search(self):

        self.dom_manager._perform_search = MagicMock(side_effect=ResourceNotFoundError())

        with self.assertRaises(ResourceNotFoundError):
            with self.dom_manager._get_node_ids("//iframe"):
                pass

    def test_resultCount_is_max(self):

        self.dom_manager._perform_search = MagicMock(return_value={
            "resultCount": 2, "searchId": "SomeID"
        })
        self.dom_manager._get_search_results = MagicMock(return_value={"nodeIds": [20, 30]})
        self.dom_manager._discard_search = MagicMock()

        with self.dom_manager._get_node_ids("//iframe", max_matches=2) as node_ids:
            pass

        self.dom_manager._get_search_results.assert_called_once_with("SomeID", 0, 2)
        self.assertEqual([20, 30], node_ids)
        self.dom_manager._discard_search.assert_called_once_with("SomeID")

    def test_resultCount_less_than_max(self):

        self.dom_manager._perform_search = MagicMock(return_value={
            "resultCount": 2, "searchId": "SomeID"
        })
        self.dom_manager._get_search_results = MagicMock(return_value={"nodeIds": [20, 30]})
        self.dom_manager._discard_search = MagicMock()

        with self.dom_manager._get_node_ids("//iframe", max_matches=3) as node_ids:
            pass

        self.dom_manager._get_search_results.assert_called_once_with("SomeID", 0, 2)
        self.assertEqual([20, 30], node_ids)
        self.dom_manager._discard_search.assert_called_once_with("SomeID")

    def test_resultCount_more_than_max(self):

        self.dom_manager._perform_search = MagicMock(return_value={
            "resultCount": 3, "searchId": "SomeID"
        })
        self.dom_manager._get_search_results = MagicMock(return_value={"nodeIds": [20, 30]})
        self.dom_manager._discard_search = MagicMock()

        with self.dom_manager._get_node_ids("//iframe", max_matches=2) as node_ids:
            pass

        self.assertEqual([20, 30], node_ids)
        self.dom_manager._get_search_results.assert_called_once_with("SomeID", 0, 2)
        self.dom_manager._discard_search.assert_called_once_with("SomeID")


class Test__DOMManager_perform_search(DOMManagerTest):

    def test(self):
        self.dom_manager._perform_search("x-path")

        self.socket_handler.execute.assert_called_once_with(
            "DOM", "performSearch", {"query": "x-path"}
        )
        self.socket_handler.event_handlers.pageLoad.check_page_load.assert_called_once_with()


class Test__DOMManager_get_search_results(DOMManagerTest):

    def test(self):
        self.dom_manager._get_search_results("search-id", 3, 8)

        self.socket_handler.execute.assert_called_once_with("DOM", "getSearchResults", {
            "searchId": "search-id", "fromIndex": 3, "toIndex": 8
        })


class Test__DOMManager_discard_search(DOMManagerTest):

    def test(self):
        self.dom_manager._discard_search("search-id")

        self.socket_handler.execute.assert_called_once_with(
            "DOM", "discardSearchResults", {"searchId": "search-id"}
        )


class Test__DOMManager_describe_node(DOMManagerTest):

    def test(self):
        self.dom_manager._describe_node("node-id")

        self.socket_handler.execute.assert_called_once_with(
            "DOM", "describeNode", {"nodeId": "node-id"}
        )


def _attached_params(target_id="new-tab", session_id="session1", waiting=True, target_type="page"):
    return {
        "sessionId": session_id,
        "waitingForDebugger": waiting,
        "targetInfo": {"targetId": target_id, "type": target_type, "url": "about:blank", "openerId": "opener"},
    }


def _sent_messages(connection):
    return [json.loads(message) for message in connection._send_queue]


def _new_connection(*args, **kwargs):
    """ A connection without the messages it sends when it connects. """
    connection = _BrowserConnection(*args, **kwargs)
    connection._send_queue.clear()
    connection._command_ids = itertools.count(1)
    connection.producer.reset_mock()
    return connection


_AUTO_ATTACH_PARAMS = {
    "autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True, "filter": [{"type": "page"}]
}
_DOCUMENT_FETCH_PARAMS = {
    "patterns": [{"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}]
}


class Test_BrowserConnection___init__(TestCase):

    @patch(MODULE_PATH + "_WSMessageProducer")
    def test(self, producerClass):
        onNewPage = MagicMock()

        connection = _BrowserConnection("ws://localhost/browser", 5, on_new_page=onNewPage)

        producerClass.assert_called_once_with(
            "ws://localhost/browser", connection._send_queue, connection._process_message
        )
        producerClass.return_value.start.assert_called_once_with()
        self.assertEqual(producerClass.return_value, connection.producer)
        self.assertEqual(onNewPage, connection._on_new_page)
        self.assertEqual(
            [{"id": 1, "method": "Target.setAutoAttach", "params": _AUTO_ATTACH_PARAMS}],
            _sent_messages(connection),
        )


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection_start_capturing_new_pages(TestCase):

    @patch.object(_BrowserConnection, "execute")
    def test(self, execute, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        connection._document_interception_deadline = 1

        connection.start_capturing_new_pages()

        execute.assert_called_once_with("Fetch", "enable", _DOCUMENT_FETCH_PARAMS)
        self.assertTrue(connection._intercepting_documents)
        self.assertIsNone(connection._document_interception_deadline)


_FETCH_DISABLE_MESSAGE = {"id": 1, "method": "Fetch.disable", "params": {}}


@patch(MODULE_PATH + "time.monotonic", new=MagicMock(return_value=100))
@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection_stop_capturing_new_pages(TestCase):

    def test_stops_intercepting(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        connection._intercepting_documents = True

        connection.stop_capturing_new_pages()

        self.assertEqual([_FETCH_DISABLE_MESSAGE], _sent_messages(connection))
        self.assertFalse(connection._intercepting_documents)
        self.assertIsNone(connection._document_interception_deadline)

    def test_waits_for_new_pages_first_document_request(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        connection._intercepting_documents = True
        connection._new_page_sessions["new-tab"] = MagicMock()

        connection.stop_capturing_new_pages()

        self.assertEqual([], _sent_messages(connection))
        self.assertTrue(connection._intercepting_documents)
        self.assertEqual(110, connection._document_interception_deadline)

    def test_not_capturing(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        connection.stop_capturing_new_pages()

        self.assertEqual([], _sent_messages(connection))


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection__stop_intercepting_documents_if_done(TestCase):

    @parameterized.expand([
        ("no_new_pages", {}, 100, True),
        ("grace_period_passed", {"new-tab": MagicMock()}, 110, True),
        ("new_page_pending", {"new-tab": MagicMock()}, 109, False),
    ])
    @patch(MODULE_PATH + "time.monotonic")
    def test(self, _name, newPageSessions, now, expectStopped, monotonic, _producerClass):
        monotonic.return_value = now
        connection = _new_connection("ws://localhost/browser", 5)
        connection._intercepting_documents = True
        connection._document_interception_deadline = 110
        connection._new_page_sessions.update(newPageSessions)

        connection._stop_intercepting_documents_if_done()

        self.assertEqual([_FETCH_DISABLE_MESSAGE] if expectStopped else [], _sent_messages(connection))
        self.assertEqual(not expectStopped, connection._intercepting_documents)
        self.assertEqual({} if expectStopped else newPageSessions, connection._new_page_sessions)

    def test_still_capturing(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        connection._intercepting_documents = True

        connection._stop_intercepting_documents_if_done()

        self.assertEqual([], _sent_messages(connection))
        self.assertTrue(connection._intercepting_documents)


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection_send_async(TestCase):

    def test_browser_command(self, producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        commandId = connection.send_async("Target", "setDiscoverTargets", {"discover": True})

        self.assertEqual(1, commandId)
        self.assertEqual(
            [{"id": 1, "method": "Target.setDiscoverTargets", "params": {"discover": True}}],
            _sent_messages(connection),
        )
        producerClass.return_value.poll_signal.set.assert_called_once_with()

    def test_session_command(self, producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        connection.send_async("Target", "setDiscoverTargets")

        connection.send_async("Runtime", "runIfWaitingForDebugger", session_id="session1")

        self.assertEqual(
            {"id": 2, "method": "Runtime.runIfWaitingForDebugger", "params": {}, "sessionId": "session1"},
            _sent_messages(connection)[1],
        )


@patch(MODULE_PATH + "time.sleep")
@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection_execute(TestCase):

    def test_result(self, _producerClass, sleep):
        connection = _new_connection("ws://localhost/browser", 5)
        sleep.side_effect = lambda _: connection._process_message({"id": 1, "result": {"sessionId": "session1"}})

        result = connection.execute("Target", "attachToTarget", {"targetId": "new-tab"})

        self.assertEqual({"sessionId": "session1"}, result)
        self.assertEqual(
            [{"id": 1, "method": "Target.attachToTarget", "params": {"targetId": "new-tab"}}],
            _sent_messages(connection),
        )
        self.assertEqual(set(), connection._awaited_result_ids)
        self.assertEqual({}, connection._results)

    def test_error(self, _producerClass, sleep):
        connection = _new_connection("ws://localhost/browser", 5)
        sleep.side_effect = lambda _: connection._process_message(
            {"id": 1, "error": {"code": -32000, "message": "No target with given id found"}}
        )

        with self.assertRaisesRegex(ResourceNotFoundError, "No target with given id found"):
            connection.execute("Target", "attachToTarget", {"targetId": "new-tab"})

        self.assertEqual(set(), connection._awaited_result_ids)

    @patch(MODULE_PATH + "_Timer")
    def test_timeout(self, timer, _producerClass, _sleep):
        connection = _new_connection("ws://localhost/browser", 5)
        timer.return_value.timed_out = True

        with self.assertRaisesRegex(DevToolsTimeoutException, "Target.attachToTarget"):
            connection.execute("Target", "attachToTarget", {"targetId": "new-tab"})

        self.assertEqual(set(), connection._awaited_result_ids)

    @parameterized.expand([
        ("closed", WebSocketConnectionClosedException()),
        ("blocked", WebSocketBlockedException()),
    ])
    def test_connection_lost(self, producerClass, _sleep, _name, exception):
        connection = _new_connection("ws://localhost/browser", 5)
        producerClass.return_value.health_check.side_effect = exception

        with self.assertRaises(type(exception)):
            connection.execute("Target", "attachToTarget", {"targetId": "new-tab"})

        self.assertEqual(1, producerClass.call_count)
        self.assertEqual(
            [{"id": 1, "method": "Target.attachToTarget", "params": {"targetId": "new-tab"}}],
            _sent_messages(connection),
        )
        self.assertEqual(set(), connection._awaited_result_ids)


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection_attach_to_target(TestCase):

    def test(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        attachingTargetIds = []

        def execute(*_args, **_kwargs):
            attachingTargetIds.extend(connection._attaching_target_ids)
            return {"sessionId": "session1"}

        with patch.object(connection, "execute", side_effect=execute) as executeMock:
            sessionId = connection.attach_to_target("new-tab")

        self.assertEqual("session1", sessionId)
        executeMock.assert_called_once_with(
            "Target", "attachToTarget", {"targetId": "new-tab", "flatten": True}
        )
        self.assertEqual(["new-tab"], attachingTargetIds)
        self.assertEqual(set(), connection._attaching_target_ids)


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection__process_message(TestCase):

    def test_session_message(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = MagicMock()
        connection.register("session1", session)
        message = {"sessionId": "session1", "method": "Network.requestWillBeSent", "params": {}}

        connection._process_message(message)

        session._process_message.assert_called_once_with(message)

    def test_unknown_session_message(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = MagicMock()
        connection.register("session1", session)
        connection.unregister("session1")

        connection._process_message({"sessionId": "session1", "method": "Network.requestWillBeSent"})

        session._process_message.assert_not_called()

    def test_unawaited_result(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        connection._process_message({"id": 1, "result": {}})

        self.assertEqual({}, connection._results)

    @patch.object(_BrowserConnection, "_on_attached_to_target")
    def test_attached_to_target(self, onAttachedToTarget, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        params = _attached_params()

        connection._process_message({"method": "Target.attachedToTarget", "params": params})

        onAttachedToTarget.assert_called_once_with(params)

    @patch.object(_BrowserConnection, "_on_document_request_paused")
    def test_document_request_paused(self, onDocumentRequestPaused, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        params = _paused_params()

        connection._process_message({"method": "Fetch.requestPaused", "params": params})

        onDocumentRequestPaused.assert_called_once_with(params)

    def test_detached_from_target(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = MagicMock(target_id="new-tab")
        connection.register("session1", session)
        connection._new_page_sessions["new-tab"] = session

        connection._process_message(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "session1", "targetId": "new-tab"}}
        )

        session.on_detached.assert_called_once_with("Target new-tab was detached")
        self.assertEqual({}, connection._sessions)
        self.assertEqual({}, connection._new_page_sessions)

    def test_unknown_detached_from_target(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        connection._process_message(
            {"method": "Target.detachedFromTarget", "params": {"sessionId": "session1", "targetId": "new-tab"}}
        )

        self.assertEqual({}, connection._sessions)


_RESUME_MESSAGE = {"id": 1, "method": "Runtime.runIfWaitingForDebugger", "params": {}, "sessionId": "session1"}
_DETACH_MESSAGE = {"id": 2, "method": "Target.detachFromTarget", "params": {"sessionId": "session1"}}


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection__on_attached_to_target(TestCase):

    def test_new_page(self, _producerClass):
        onNewPage = MagicMock()
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)
        params = _attached_params()

        connection._on_attached_to_target(params)

        onNewPage.assert_called_once_with(params)
        self.assertEqual([_RESUME_MESSAGE], _sent_messages(connection))

    @parameterized.expand([
        ("network_enabled", True, True, {"new-tab": "session"}),
        ("network_disabled", True, False, {}),
        ("not_capturing", False, True, {}),
    ])
    def test_new_page_resumed_by_its_session(
        self, _producerClass, _name, intercepting, networkEnabled, expectedNewPageSessions
    ):
        session = MagicMock()
        session.is_domain_enabled.return_value = networkEnabled
        connection = _new_connection("ws://localhost/browser", 5)
        connection._intercepting_documents = intercepting
        connection._on_new_page = lambda params: connection.register(params["sessionId"], session)

        connection._on_attached_to_target(_attached_params())

        session.execute_async.assert_called_once_with("Runtime", "runIfWaitingForDebugger")
        self.assertEqual([], _sent_messages(connection))
        self.assertEqual(
            {targetId: session for targetId in expectedNewPageSessions}, connection._new_page_sessions
        )

    @patch(MODULE_PATH + "logging")
    def test_new_page_handler_fails(self, _logging, _producerClass):
        onNewPage = MagicMock(side_effect=DevToolsException("failed"))
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)

        connection._on_attached_to_target(_attached_params())

        self.assertEqual([_RESUME_MESSAGE, _DETACH_MESSAGE], _sent_messages(connection))

    @parameterized.expand([
        ("no_handler", None, _attached_params()),
        ("not_a_page", MagicMock(), _attached_params(target_type="iframe")),
    ])
    def test_released(self, _producerClass, _name, onNewPage, params):
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)

        connection._on_attached_to_target(params)

        if onNewPage:
            onNewPage.assert_not_called()
        self.assertEqual([_RESUME_MESSAGE, _DETACH_MESSAGE], _sent_messages(connection))

    def test_released_when_not_waiting(self, _producerClass):
        onNewPage = MagicMock()
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)

        connection._on_attached_to_target(_attached_params(waiting=False))

        onNewPage.assert_not_called()
        self.assertEqual(
            [{"id": 1, "method": "Target.detachFromTarget", "params": {"sessionId": "session1"}}],
            _sent_messages(connection),
        )

    def test_ignores_registered_session(self, _producerClass):
        onNewPage = MagicMock()
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)
        connection.register("session1", MagicMock())

        connection._on_attached_to_target(_attached_params())

        onNewPage.assert_not_called()
        self.assertEqual([], _sent_messages(connection))

    def test_ignores_target_being_attached_when_not_waiting(self, _producerClass):
        onNewPage = MagicMock()
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)
        connection._attaching_target_ids.add("new-tab")

        connection._on_attached_to_target(_attached_params(waiting=False))

        onNewPage.assert_not_called()
        self.assertEqual([], _sent_messages(connection))

    def test_releases_paused_target_being_attached(self, _producerClass):
        onNewPage = MagicMock()
        connection = _new_connection("ws://localhost/browser", 5, on_new_page=onNewPage)
        connection._attaching_target_ids.add("new-tab")

        connection._on_attached_to_target(_attached_params())

        onNewPage.assert_not_called()
        self.assertEqual([_RESUME_MESSAGE, _DETACH_MESSAGE], _sent_messages(connection))


def _paused_params(frame_id="new-tab", network_id=None, method="GET", headers=None):
    params = {
        "requestId": "interception-1",
        "frameId": frame_id,
        "resourceType": "Document",
        "request": {
            "url": "https://example.com/page",
            "method": method,
            "headers": {"Referer": "https://example.com/"} if headers is None else headers,
        },
    }
    if network_id:
        params["networkId"] = network_id
    return params


_CONTINUE_MESSAGE = {"id": 1, "method": "Fetch.continueRequest", "params": {"requestId": "interception-1"}}
_FAIL_MESSAGE = {
    "id": 1, "method": "Fetch.failRequest", "params": {"requestId": "interception-1", "errorReason": "Aborted"}
}


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection__on_document_request_paused(TestCase):

    @parameterized.expand([("Referer",), ("referer",)])
    @patch(MODULE_PATH + "logging")
    def test_navigates_again(self, headerName, _logging, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = MagicMock()
        connection._new_page_sessions["new-tab"] = session

        connection._on_document_request_paused(_paused_params(headers={headerName: "https://example.com/"}))

        self.assertEqual([_FAIL_MESSAGE], _sent_messages(connection))
        session.execute_async.assert_called_once_with(
            "Page", "navigate",
            {
                "url": "https://example.com/page",
                "transitionType": "link",
                "referrer": "https://example.com/",
                "referrerPolicy": "unsafeUrl",
            }
        )
        self.assertEqual({}, connection._new_page_sessions)

    @patch(MODULE_PATH + "logging")
    def test_navigates_again_without_referrer(self, _logging, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = MagicMock()
        connection._new_page_sessions["new-tab"] = session

        connection._on_document_request_paused(_paused_params(headers={}))

        self.assertEqual([_FAIL_MESSAGE], _sent_messages(connection))
        session.execute_async.assert_called_once_with(
            "Page", "navigate", {"url": "https://example.com/page", "transitionType": "link"}
        )

    @parameterized.expand([
        ("seen_by_the_page", _paused_params(network_id="network-1"), {}),
        ("post", _paused_params(method="POST"), {}),
        ("not_a_new_page", _paused_params(frame_id="frame"), {"new-tab": "session"}),
    ])
    def test_continues(self, _producerClass, _name, params, expectedNewPageSessions):
        connection = _new_connection("ws://localhost/browser", 5)
        session = MagicMock()
        connection._new_page_sessions["new-tab"] = session

        connection._on_document_request_paused(params)

        self.assertEqual([_CONTINUE_MESSAGE], _sent_messages(connection))
        session.execute_async.assert_not_called()
        self.assertEqual(
            {targetId: session for targetId in expectedNewPageSessions}, connection._new_page_sessions
        )

    @parameterized.expand([
        ("navigated_again", _paused_params(), _FAIL_MESSAGE),
        ("continued", _paused_params(network_id="network-1"), _CONTINUE_MESSAGE),
    ])
    @patch(MODULE_PATH + "logging", new=MagicMock())
    def test_stops_intercepting_after_capturing_stopped(self, _name, params, expectedMessage, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        connection._intercepting_documents = True
        connection._document_interception_deadline = float("inf")
        connection._new_page_sessions["new-tab"] = MagicMock()

        connection._on_document_request_paused(params)

        self.assertEqual(
            [expectedMessage, {"id": 2, "method": "Fetch.disable", "params": {}}], _sent_messages(connection)
        )
        self.assertFalse(connection._intercepting_documents)


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_BrowserConnection_check(TestCase):

    @parameterized.expand([
        ("closed", WebSocketConnectionClosedException()),
        ("blocked", WebSocketBlockedException()),
    ])
    def test_unhealthy(self, producerClass, _name, exception):
        connection = _new_connection("ws://localhost/browser", 5)
        producerClass.return_value.health_check.side_effect = exception

        with self.assertRaises(type(exception)):
            connection.check()

        self.assertEqual(1, producerClass.call_count)

    def test_healthy(self, producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        connection.check()

        producerClass.return_value.health_check.assert_called_once_with()


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_SessionManager___init__(TestCase):

    def test(self, producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        session = _SessionManager(
            connection, "new-tab", "session1", 5, domains={"Network": {}, "Fetch": {}, "Page": {}}
        )

        self.assertEqual(1, producerClass.call_count)
        self.assertEqual(session, connection._sessions["session1"])
        self.assertEqual([
            {"id": 1, "method": "Inspector.enable", "params": {}, "sessionId": "session1"},
            {"id": 2, "method": "Network.enable", "params": {}, "sessionId": "session1"},
            {"id": 3, "method": "Page.enable", "params": {}, "sessionId": "session1"},
        ], _sent_messages(connection))


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_SessionManager__setup_session(TestCase):

    @patch.object(_SessionManager, "enable_domain")
    def test_wait_for_domains(self, enableDomain, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)

        _SessionManager(
            connection, "tab", "session1", 5, domains={"Network": {"a": 1}, "Fetch": {}}, wait_for_domains=True
        )

        enableDomain.assert_called_once_with("Network", {"a": 1})
        self.assertEqual(
            [{"id": 1, "method": "Inspector.enable", "params": {}, "sessionId": "session1"}],
            _sent_messages(connection),
        )


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_SessionManager_execute_async(TestCase):

    def test(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        connection._send_queue.clear()

        resultId = session.execute_async("Network", "setBlockedURLs", {"urls": ["*.png"]})

        self.assertEqual(2, resultId)
        self.assertEqual(
            [{"id": 2, "method": "Network.setBlockedURLs", "params": {"urls": ["*.png"]}, "sessionId": "session1"}],
            _sent_messages(connection),
        )

    def test_result(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        resultId = session.execute_async("Runtime", "evaluate", {"expression": "1"})

        connection._process_message({"id": resultId, "sessionId": "session1", "result": {"value": 1}})

        self.assertEqual({"value": 1}, session.get_result(resultId))


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_SessionManager_close(TestCase):

    def test(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        connection._send_queue.clear()

        session.close()
        session.close()

        self.assertNotIn("session1", connection._sessions)
        self.assertEqual(
            [{"id": 1, "method": "Target.detachFromTarget", "params": {"sessionId": "session1"}}],
            _sent_messages(connection),
        )

    def test_already_detached(self, _producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        connection._send_queue.clear()
        session.on_detached("Target new-tab was detached")

        session.close()

        self.assertNotIn("session1", connection._sessions)
        self.assertEqual([], _sent_messages(connection))


@patch(MODULE_PATH + "_WSMessageProducer")
class Test_SessionManager__check_message_producer(TestCase):

    def test_healthy(self, producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        producerClass.return_value.health_check.reset_mock()

        session._check_message_producer()

        producerClass.return_value.health_check.assert_called_once_with()

    def test_detached(self, producerClass):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        producerClass.return_value.health_check.reset_mock()
        session.on_detached("Target new-tab was detached")

        with self.assertRaisesRegex(TargetNotAttachedError, "Target new-tab was detached"):
            session._check_message_producer()

        producerClass.return_value.health_check.assert_not_called()

    @parameterized.expand([
        ("closed", WebSocketConnectionClosedException()),
        ("blocked", WebSocketBlockedException()),
    ])
    def test_unhealthy(self, producerClass, _name, exception):
        connection = _new_connection("ws://localhost/browser", 5)
        session = _SessionManager(connection, "new-tab", "session1", 5)
        producerClass.return_value.health_check.reset_mock()
        producerClass.return_value.health_check.side_effect = exception

        with self.assertRaises(type(exception)):
            session._check_message_producer()

        self.assertEqual(1, producerClass.call_count)
        self.assertEqual("session1", session.session_id)


def _manager_with_connection(**kwargs):
    """ A manager with a browser connection, without the messages the connection sends when it connects. """
    manager = TargetsManager(5, 9222, **kwargs)
    connection = manager.browser_connection
    connection._send_queue.clear()
    connection._command_ids = itertools.count(1)
    return manager, connection


@patch.object(TargetsManager, "_get_browser_version", return_value={"webSocketDebuggerUrl": "ws://localhost/browser"})
@patch(MODULE_PATH + "_WSMessageProducer")
class Test_TargetsManager_browser_connection(TestCase):

    def test(self, producerClass, _getVersion):
        manager = TargetsManager(5, 9222)

        connection = manager.browser_connection

        self.assertIs(connection, manager.browser_connection)
        self.assertEqual(1, producerClass.call_count)
        self.assertEqual(manager._on_new_page, connection._on_new_page)


@patch.object(TargetsManager, "_get_browser_version", return_value={"webSocketDebuggerUrl": "ws://localhost/browser"})
@patch(MODULE_PATH + "_WSMessageProducer")
class Test_TargetsManager__on_new_page(TestCase):

    def test(self, _producerClass, _getVersion):
        configure = MagicMock()
        manager, connection = _manager_with_connection(domains={"Network": {}}, configure_new_target=configure)

        manager._on_new_page(_attached_params())

        target = manager._targets["new-tab"]
        self.assertIsInstance(target, _Target)
        self.assertEqual("opener", target.info["openerId"])
        self.assertEqual("session1", target.wsm.session_id)
        configure.assert_called_once_with(target)
        self.assertEqual([
            {"id": 1, "method": "Inspector.enable", "params": {}, "sessionId": "session1"},
            {"id": 2, "method": "Network.enable", "params": {}, "sessionId": "session1"},
        ], _sent_messages(connection))

    def test_without_configurer(self, _producerClass, _getVersion):
        manager, _connection = _manager_with_connection()

        manager._on_new_page(_attached_params())

        self.assertEqual(["new-tab"], list(manager._targets))

    def test_already_attached(self, _producerClass, _getVersion):
        manager, connection = _manager_with_connection()
        existing = MagicMock()
        manager._targets["new-tab"] = existing

        with self.assertRaisesRegex(DevToolsException, "Target new-tab is already attached"):
            manager._on_new_page(_attached_params())

        self.assertIs(existing, manager._targets["new-tab"])
        self.assertEqual([], _sent_messages(connection))

    def test_configure_fails(self, _producerClass, _getVersion):
        configure = MagicMock(side_effect=MockException("configure failed"))
        manager, connection = _manager_with_connection(configure_new_target=configure)

        with self.assertRaisesRegex(MockException, "configure failed"):
            manager._on_new_page(_attached_params())

        self.assertEqual({}, manager._targets)
        self.assertEqual({}, connection._sessions)

    def test_adopted_from_auto_attach(self, _producerClass, _getVersion):
        configure = MagicMock()
        manager, connection = _manager_with_connection(configure_new_target=configure)

        connection._on_attached_to_target(_attached_params())

        configure.assert_called_once_with(manager._targets["new-tab"])
        self.assertEqual([
            {"id": 1, "method": "Inspector.enable", "params": {}, "sessionId": "session1"},
            {"id": 2, "method": "Runtime.runIfWaitingForDebugger", "params": {}, "sessionId": "session1"},
        ], _sent_messages(connection))


class Test_TargetsManager_wait_for_new_target(TestCase):

    @staticmethod
    def _target(target_type="page"):
        return MagicMock(type=target_type)

    @patch.object(TargetsManager, "browser_connection")
    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test(self, _browserConnection):
        manager = TargetsManager(5, 9222)
        new = self._target()
        manager._targets = {"old": self._target(), "worker": self._target("service_worker"), "new": new}

        result = manager.wait_for_new_target(["old"])

        self.assertIs(new, result)

    @patch(MODULE_PATH + "time.sleep")
    @patch.object(TargetsManager, "browser_connection")
    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=False)))
    def test_waits(self, browserConnection, sleep):
        manager = TargetsManager(5, 9222)
        new = self._target()
        sleep.side_effect = lambda _seconds: manager._targets.update(new=new)

        result = manager.wait_for_new_target([])

        self.assertIs(new, result)
        browserConnection.check.assert_called_once_with()

    @patch(MODULE_PATH + "time.sleep", new=MagicMock())
    @patch.object(TargetsManager, "browser_connection")
    @patch(MODULE_PATH + "_Timer", new=MagicMock(return_value=MagicMock(timed_out=True)))
    def test_timeout(self, _browserConnection):
        manager = TargetsManager(5, 9222)
        manager._targets = {"old": self._target()}

        with self.assertRaisesRegex(TimeoutError, "Timed out waiting for a new target"):
            manager.wait_for_new_target(["old"])


class Test_TargetsManager_capture_new_pages(TestCase):

    @patch.object(TargetsManager, "browser_connection")
    def test(self, browserConnection):
        manager = TargetsManager(5, 9222)

        with manager.capture_new_pages():
            browserConnection.start_capturing_new_pages.assert_called_once_with()
            browserConnection.stop_capturing_new_pages.assert_not_called()

        browserConnection.stop_capturing_new_pages.assert_called_once_with()

    @patch.object(TargetsManager, "browser_connection")
    def test_stops_on_error(self, browserConnection):
        manager = TargetsManager(5, 9222)

        with self.assertRaises(ValueError):
            with manager.capture_new_pages():
                raise ValueError()

        browserConnection.stop_capturing_new_pages.assert_called_once_with()


class Test_TargetsManager_detach_all_browser_connection(TestCase):

    @patch.object(TargetsManager, "_get_browser_version", return_value={"webSocketDebuggerUrl": "ws://localhost/browser"})
    @patch(MODULE_PATH + "_WSMessageProducer")
    def test(self, producerClass, _getVersion):
        manager = TargetsManager(5, 9222)
        self.assertIsNotNone(manager.browser_connection)

        manager.detach_all()

        producerClass.return_value.stop.assert_called_once_with()
        self.assertIsNone(manager._browser_connection)
