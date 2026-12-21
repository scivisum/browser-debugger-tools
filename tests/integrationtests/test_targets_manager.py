import json
import socket
import time
from unittest import TestCase
from unittest.mock import MagicMock, patch
from multiprocessing.pool import ThreadPool

import websocket

from browserdebuggertools.exceptions import DevToolsTimeoutException, MaxRetriesException
from browserdebuggertools.targets_manager import (
    _SessionManager, _WSMessageProducer, _BrowserConnection
)

MODULE_PATH = "browserdebuggertools.WSSessionManager."


class _DummyWebsocket(object):

    def __init__(self):
        self.queue = []
        self.recv_message = None

    def set_recv_message(self, data):
        self.recv_message = json.dumps(data)

    def send(self, data):
        data = json.loads(data)
        result = {"result": "Some result", "id": data["id"]}
        self.queue.append(json.dumps(result))

    def unblock(self):
        pass

    def close(self):
        pass

    def recv(self):
        if self.queue:
            return self.queue.pop(0)
        if self.recv_message:
            return self.recv_message
        raise socket.error("[Errno 11] Resource temporarily unavailable")


class _DummyBrowserWebsocket(_DummyWebsocket):
    """ A browser level websocket with a single page target, which replies to flat session commands. """

    TARGET_ID = "abc123"
    SESSION_ID = "session1"

    def send(self, data):
        data = json.loads(data)
        if data["method"] == "Target.getTargets":
            result = {"targetInfos": [{"targetId": self.TARGET_ID, "type": "page", "url": "about:blank"}]}
        elif data["method"] == "Target.attachToTarget":
            result = {"sessionId": self.SESSION_ID}
        else:
            result = "Some result"
        response = {"result": result, "id": data["id"]}
        if "sessionId" in data:
            response["sessionId"] = data["sessionId"]
        self.queue.append(json.dumps(response))


def _session_manager(timeout, domains=None, wait_for_domains=False):
    """ Creates a session manager attached over a browser connection, which uses the patched websocket """
    connection = _BrowserConnection("ws://foo:8988/devtools/browser", timeout)
    return _SessionManager(
        connection, _DummyBrowserWebsocket.TARGET_ID, _DummyBrowserWebsocket.SESSION_ID, timeout, domains,
        wait_for_domains=wait_for_domains
    )


class FullWebSocket(_DummyBrowserWebsocket):

    def send(self, data):
        super(FullWebSocket, self).send(data)
        for i in range(9999):
            result = {"method": "Network.Something", "params": {"index": i}, "sessionId": self.SESSION_ID}
            self.queue.append(json.dumps(result))


class Test_SessionManager__execute(TestCase):
    """ It's very hard to make this test fail, but it will catch major regressions
    """
    def setUp(self):
        self.pool = ThreadPool(10)

    def tearDown(self):
        self.pool.close()

    def continually_send(self, _key):
        for i in range(500):
            self.session_manager._execute("foo", "bar")

    def test_no_dupe_ids(self):
        with patch.object(
            _WSMessageProducer, "_get_websocket", new=MagicMock(return_value=_DummyBrowserWebsocket())
        ):
            self.session_manager = _session_manager(1, {"Network": {}})
            self.ids = []

            def _send(message):
                self.ids.append(message["id"])

            self.session_manager._send = _send

            self.pool.map(self.continually_send, range(10))
            time.sleep(5)

            self.assertEqual(len(set(self.ids)), len(self.ids))


class Test_SessionManager_get_events(TestCase):
    """ It's very hard to make this test fail, but it will catch major regressions
    """

    def test_locked_get_events(self):
        self.ws = FullWebSocket()
        with patch.object(
            _WSMessageProducer, "_get_websocket", new=MagicMock(return_value=self.ws)
        ):
            self.session_manager = _session_manager(1, domains={"Network": {}}, wait_for_domains=True)

            events = list(reversed(self.session_manager.get_events("Network", clear=True)))

            while self.session_manager._message_producer.ws.queue:
                # Wait until all messages have been processed
                pass

            # make sure we don't lose any
            last_event_collected = events[0]
            next_event = {"method": "Network.Something", "params": {"index": -1}}
            first_event = {"method": "Network.Something", "params": {"index": -1}}
            if self.session_manager._events["Network"]:
                first_event = self.session_manager._events["Network"][0]

            assert (
                last_event_collected["params"]["index"] == next_event["params"]["index"] - 1
                or last_event_collected["params"]["index"] == first_event["params"]["index"] - 1
            )


class Test_SessionManager_wait_for_result(TestCase):

    def test_no_messages_with_result_timeout(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=_DummyBrowserWebsocket())):
            self.session_manager = _session_manager(1)

            with self.assertRaises(DevToolsTimeoutException):
                self.session_manager._wait_for_result(99)

    def test_message_spamming_with_result_timeout(self):

        with patch.object(
            _WSMessageProducer, "_get_websocket",
            new=MagicMock(return_value=_DummyBrowserWebsocket())
        ):
            self.session_manager = _session_manager(1)

            with self.assertRaises(DevToolsTimeoutException):
                self.session_manager._message_producer.ws.set_recv_message(
                    {"method": "Network.Something", "params": {}, "sessionId": _DummyBrowserWebsocket.SESSION_ID}
                )
                self.session_manager._wait_for_result(99)


class BlockingWS(_DummyBrowserWebsocket):

    blocked = 0

    def __init__(self, times_to_block=1):
        super(BlockingWS, self).__init__()
        self.times_to_block = times_to_block
        self._continue = True

    def recv(self):
        if BlockingWS.blocked < self.times_to_block:
            BlockingWS.blocked += 1
            while self._continue:
                time.sleep(0.1)

        return super(BlockingWS, self).recv()

    def unblock(self):
        self._continue = False


class TimeoutBlockingWS(BlockingWS):

    def send(self, data):
        pass


class ExceptionThrowingWS(_DummyBrowserWebsocket):

    exceptions = 0

    def __init__(self, times_to_except=1):
        super(ExceptionThrowingWS, self).__init__()
        self.times_to_except = times_to_except

    def recv(self):

        if ExceptionThrowingWS.exceptions < self.times_to_except:
            ExceptionThrowingWS.exceptions += 1
            time.sleep(1)
            raise websocket.WebSocketConnectionClosedException()

        else:
            return super(ExceptionThrowingWS, self).recv()

    def close(self):
        pass


class Test_SessionManager_blocked_with_domains(TestCase):
    """ We need this test to prove we have fixed the problem of a message producer being blocked.
        When it tried to recreate the websocket, it shouldn't deadlock.
    """

    def tearDown(self):
        self.session_manager.close()
        self.session_manager._connection.close()

    def test_deadlock(self):

        with patch.object(
            _WSMessageProducer, "_get_websocket",
            new=MagicMock(return_value=_DummyBrowserWebsocket())
        ):

            self.session_manager = _session_manager(1234, domains={"Network": {}})
            # The first message producer and web socket are clocked.
            # When the ws session is recreated we get a new one which won't be blocked.
            self.session_manager._message_producer._BLOCKED_TIMEOUT = -1

            self.session_manager.execute("Network", "enable")


class Test_SessionManager_execute(TestCase):

    @staticmethod
    def resetWS():
        """ flush_messages runs async, so we only want the socket to start blocking when we're
            ready
        """
        ExceptionThrowingWS.exceptions = 0
        BlockingWS.blocked = 0

    def setUp(self):
        """ We don't want the socket to block before we call execute()
        """
        ExceptionThrowingWS.exceptions = 2
        BlockingWS.blocked = 2

    def tearDown(self):
        self.session_manager._message_producer.ws.unblock()
        self.session_manager.close()
        self.session_manager._connection.close()

    def test_thread_blocked_once(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=BlockingWS(times_to_block=1))):

            self.session_manager = _session_manager(30)

            start = time.time()
            self.session_manager.execute("Network", "enable")

            # todo wtf
            # We should find the execution result after 5 seconds because
            # we give the thread 5 seconds to poll before we consider it blocked,
            self.assertLess(time.time() - start, 10)

    def test_thread_blocked_twice(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=BlockingWS(times_to_block=2))):

            self.session_manager = _session_manager(30)
            self.resetWS()
            start = time.time()
            self.session_manager.execute("Network", "enable")

            self.assertLess(time.time() - start, 15)

    def test_thread_blocks_causes_timeout(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=TimeoutBlockingWS())):

            self.session_manager = _session_manager(3)
            self.resetWS()
            start = time.time()
            with self.assertRaises(DevToolsTimeoutException):
                self.session_manager.execute("Network", "enable")
            self.assertLess(time.time() - start, 5)

    def test_max_thread_blocks_exceeded(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=BlockingWS(times_to_block=4))):

            self.session_manager = _session_manager(60)
            self.resetWS()
            start = time.time()
            with self.assertRaises(MaxRetriesException):
                self.session_manager.execute("Network", "enable")

            self.assertLess(time.time() - start, 25)

    def test_thread_died_once(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=ExceptionThrowingWS())):

            self.session_manager = _session_manager(60)
            self.resetWS()
            start = time.time()
            self.session_manager.execute("Network", "enable")
            self.assertLess(time.time() - start, 10)

    def test_thread_died_twice(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=ExceptionThrowingWS(times_to_except=2))):

            self.session_manager = _session_manager(30)
            self.resetWS()
            start = time.time()
            self.session_manager.execute("Network", "enable")
            self.assertLess(time.time() - start, 10)

    def test_thread_died_too_many_times(self):

        with patch.object(_WSMessageProducer, "_get_websocket",
                          new=MagicMock(return_value=ExceptionThrowingWS(times_to_except=4))):

            self.session_manager = _session_manager(30)

            self.resetWS()
            start = time.time()
            with self.assertRaises(MaxRetriesException):
                self.session_manager.execute("Network", "enable")
            self.assertLess(time.time() - start, 10)
