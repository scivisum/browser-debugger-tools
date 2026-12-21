import contextlib
import json
import logging
import socket
import time
import collections
import itertools
from threading import Thread, Lock, Event, RLock

from typing import Dict, Callable, Optional, List, NamedTuple

import requests
import websocket

from browserdebuggertools.event_handlers import (
    EventHandler, PageLoadEventHandler, JavascriptDialogEventHandler
)
from browserdebuggertools.exceptions import (
    DevToolsException, MaxRetriesException,
    DevToolsTimeoutException, DomainNotEnabledError,
    MethodNotFoundError, UnknownError, ResourceNotFoundError, MessagingThreadIsDeadError,
    InvalidParametersError, WebSocketBlockedException,
    TargetNotAttachedError, TargetNotFoundError, TargetCrashedError
)


class _ConnectionLostError(Exception):
    """ Raised while attaching a session again, when the browser connection is lost again.
        It's handled by reconnecting, so it's not a DevToolsException that would detach the session.
    """

    def __init__(self, producer):
        super().__init__("The browser connection was lost while attaching a session again")
        self.producer = producer


def _unwrap_json_response(request: Callable) -> Callable:
    def _make_request_and_check_response(*args, **kwargs) -> dict:
        response = request(*args, **kwargs)
        if not response.ok:
            raise DevToolsException("{} {} for url: {}".format(
                response.status_code, response.reason, response.url)
            )
        return response.json()

    return _make_request_and_check_response


class _WSMessageProducer(Thread):
    """ Interfaces with the websocket to send messages from the send queue
        or put messages from the websocket into recv queue
    """
    _CONN_TIMEOUT = 15
    _BLOCKED_TIMEOUT = 5
    _POLL_INTERVAL = 1  # How long to wait for new ws messages

    def __init__(self, ws_url, send_queue, on_message):
        super(_WSMessageProducer, self).__init__()
        self._ws_url = ws_url
        self._send_queue = send_queue
        self._on_message = on_message
        self._last_ws_attempt = None
        self._continue = True

        self.exception = None
        self.ws = self._get_websocket()
        self.daemon = True
        self.poll_signal = Event()

    def __del__(self):
        self.close()

    def _get_websocket(self):
        logging.info(f"Connecting to websocket {self._ws_url}")
        # websocket-client sends an Origin header (http://<host>:<port>) by default. Since Chrome 111 the
        # DevTools server rejects websocket connections with a 403 if they have an Origin that isn't allowed
        # by --remote-allow-origins, e.g. when we connect to the container's IP address rather than localhost.
        # Connections without an Origin can't come from a web page, so Chrome accepts them without the flag.
        ws = websocket.create_connection(
            self._ws_url, timeout=self._CONN_TIMEOUT, suppress_origin=True
        )
        ws.settimeout(0)  # Don"t wait for new messages
        return ws

    @contextlib.contextmanager
    def _ws_io(self):

        # noinspection PyBroadException
        try:
            yield
        except websocket.WebSocketConnectionClosedException as e:
            self.exception = e
            logging.warning("WS messaging thread terminated due to closed connection")
        except Exception as e:
            self.exception = e
            logging.warning("WS messaging thread terminated with exception", exc_info=True)
        finally:
            self.close()

    def close(self):
        if hasattr(self, "ws") and self.ws:
            try:
                self.ws.close()
            except websocket.WebSocketConnectionClosedException:
                pass

    def _empty_send_queue(self):
        while self._send_queue:
            message = self._send_queue.popleft()
            try:
                self.ws.send(message)
            except Exception:
                # Add the message to the beginning of the queue again
                self._send_queue.appendleft(message)
                raise

    def _empty_websocket(self):
        while True:
            try:
                message = self.ws.recv()
                self._on_message(json.loads(message))
            except socket.error as e:
                # We expect [Errno 11] when there are no more messages to read
                if "[Errno 11] Resource temporarily unavailable" not in str(e):
                    raise
                break

    def stop(self):
        self._continue = False
        self.poll_signal.set()

    def run(self):

        with self._ws_io():

            while self._continue:
                self._last_ws_attempt = time.time()
                self._empty_send_queue()
                self._empty_websocket()
                self.poll_signal.wait(self._POLL_INTERVAL)
                if self.poll_signal.is_set():
                    self.poll_signal.clear()

    @property
    def blocked(self):
        """ Returns True if:
                the websocket hangs https://github.com/websocket-client/websocket-client/issues/437,
                or we've been consuming messages from the websocket for too long **

            Although taking too long to receive messages from the websocket doesn't technically mean
            we're blocked it means we can't send any messages to that websocket either,
            some messages could allow us to reduce the load on the websocket
            so raising an exception in this case allows us to empty the send queue and try again.

            **  This could be solved by not handling sending messages in the thread,
                assuming ws.send() doesn't hang and is atomic.
                Then we could update self._last_ws_attempt after every successful ws send()/recv()
        """
        return (
            self._last_ws_attempt
            and ((time.time() - self._last_ws_attempt) > self._BLOCKED_TIMEOUT)
        )

    def health_check(self):
        """ Checks if the message_producer hasn't crashed
            and that we still have a connection to the websocket.
        """
        if self.is_alive():
            if self.blocked:
                logging.warning("WS messaging thread appears to be blocked")
                self.close()
                raise WebSocketBlockedException()
        else:
            if self.exception:
                raise self.exception
            else:
                raise MessagingThreadIsDeadError("WS messaging thread died for an unknown reason")


class _Timer:

    def __init__(self, timeout):
        """
        :param timeout: <int> seconds elapsed until considered timed out.
        """
        self.timeout = timeout
        self.start = time.time()

    @property
    def timed_out(self):
        """
        :return: <bool> True if the time from start to now is greater than the timeout threshold
        """
        return (time.time() - self.start) > self.timeout


class _Target:
    """
    A target is a tab or window that is open in the browser. It has a unique ID and a URL.
    It's attached through a flat session on the browser websocket.

    :param info: <dict> The target info returned by the Chrome DevTools API
    :param connection: The browser connection to attach the target through.
    :param session_id: The id of a session already attached to the target, e.g. by auto attach,
        otherwise a new session is attached.
    """

    def __init__(
            self, info: dict, timeout, connection: Optional["_BrowserConnection"],
            session_id: Optional[str] = None, domains=None
    ):
        self.info = info
        self._timeout = timeout
        self._connection = connection
        self._session_id = session_id
        self._domains = domains or {}
        self.wsm: Optional[_SessionManager] = None
        self.dom_manager: Optional[_DOMManager] = None

    def __repr__(self):
        return json.dumps(self.info)

    @property
    def id(self):
        return self.info["id"]

    @property
    def type(self):
        return self.info["type"]

    def reset(self):
        if not self.wsm:
            raise TargetNotAttachedError()
        self.wsm.reset()
        self.dom_manager.reset()

    def attach(self):
        # A session supplied by auto attach may be paused, so it can't wait for its domains to be enabled.
        may_be_paused = self._session_id is not None
        if not may_be_paused:
            self._session_id = self._connection.attach_to_target(self.id)
        self.wsm = _SessionManager(
            self._connection, self.id, self._session_id, self._timeout, domains=self._domains,
            wait_for_domains=not may_be_paused
        )
        self.dom_manager = _DOMManager(self.wsm)

    def detach(self):
        if self.wsm:
            self.wsm.close()


class ServiceWorkerTarget(_Target):
    """ A service worker target. No domains are enabled for it, as it doesn't support most page domains. """

    def __init__(self, info: dict, timeout, connection: "_BrowserConnection"):
        super().__init__(info, timeout, connection)


class EventHandlers(NamedTuple):
    pageLoad: PageLoadEventHandler
    javascriptDialog: JavascriptDialogEventHandler


class _SessionManager:
    """ Manages a target attached via a flat session on a _BrowserConnection.

        :param wait_for_domains: Whether to wait for the domains to be enabled. A target paused on start
            won't respond to renderer commands until it is resumed, so then they're enabled without waiting.
    """

    def __init__(
        self, connection: "_BrowserConnection", target_id, session_id, timeout, domains=None,
        wait_for_domains=False
    ):
        self._connection = connection
        self.target_id = target_id
        self.session_id = session_id
        self._closed = False
        self._wait_for_domains = wait_for_domains
        self.timeout = timeout
        self._domains = domains or {}
        self._events = dict([(k, []) for k in self._domains])
        self._results = {}

        self.event_handlers: EventHandlers = EventHandlers(
            PageLoadEventHandler(self),
            JavascriptDialogEventHandler(self)
        )

        self._internal_events: Dict[str, EventHandler] = {}
        for event in self.event_handlers.pageLoad.supported_events:
            self._internal_events[event] = self.event_handlers.pageLoad
        for event in self.event_handlers.javascriptDialog.supported_events:
            self._internal_events[event] = self.event_handlers.javascriptDialog

        # Used to manage concurrency within the session manager
        self._next_result_id = 0
        self._result_id_lock = Lock()
        self._events_access_lock = Lock()

        self._message_producer_lock = RLock()  # Lock making sure we don't attach the session twice

        # Used to fail fast instead of waiting for results that will never arrive
        self._detached_reason: Optional[str] = None
        self._crash_count = 0

        self._message_producer = None

        self._setup_session()

    def __del__(self):
        self.close()

    def _check_message_producer(self):
        """ Checks the browser connection is healthy, reconnecting and attaching the session again if not.
            Any other failure gets raised since we cant recover from it
        """
        with self._message_producer_lock:
            while True:
                self._raise_if_unavailable()
                producer = self._connection.producer
                if self._message_producer is producer:
                    try:
                        producer.health_check()
                        return
                    except (websocket.WebSocketConnectionClosedException, WebSocketBlockedException):
                        self._connection.reconnect(producer)
                        continue
                # The browser connection has been replaced, if this session wasn't attached again
                # by the reconnect, e.g. because it wasn't registered at the time, attach it now.
                try:
                    self.reattach()
                except _ConnectionLostError as e:
                    self._connection.reconnect(e.producer)

    def reattach(self, blocking=True) -> bool:
        """ Attaches a new session to the target, after the previous one was lost with the websocket.

        :param blocking: Whether to wait for another thread attaching this session.
        :return: False if another thread is attaching this session, so it wasn't attached.
        :raises _ConnectionLostError: If the browser connection was lost again while attaching.
        """
        if not self._message_producer_lock.acquire(blocking=blocking):
            return False
        try:
            if self._closed or self._message_producer is self._connection.producer:
                return True
            old_session_id = self.session_id
            try:
                self.session_id = self._connection.attach_to_target(self.target_id, reconnect=False)
            except DevToolsException as e:
                self._connection.unregister(old_session_id)
                self.on_detached(f"Failed to attach target {self.target_id} again: {e!r}")
                return True
            if self.session_id != old_session_id:
                self._connection.unregister(old_session_id)
            # Don't wait, so a failure doesn't stop the other sessions being attached again.
            self._wait_for_domains = False
            self._setup_session()
            return True
        finally:
            self._message_producer_lock.release()

    def _setup_session(self):
        self._message_producer = self._connection.producer
        self._connection.register(self.session_id, self)
        # Enabled for Inspector.targetCrashed
        self.execute_async("Inspector", "enable")
        for domain, params in self._domains.items():
            if domain != "Fetch":
                if self._wait_for_domains:
                    self.enable_domain(domain, params)
                else:
                    self.execute_async(domain, "enable", params)

    def _send(self, data):
        self._check_message_producer()
        data["sessionId"] = self.session_id
        self._connection.send(data)

    def close(self):
        if getattr(self, "_closed", True):
            return
        self._closed = True
        self._connection.unregister(self.session_id)
        if not getattr(self, "_detached_reason", None):
            self._connection.send_async(
                "Target", "detachFromTarget",
                {"sessionId": self.session_id}
            )

    def _process_message(self, message):

        if "result" in message:
            self._results[message["id"]] = message.get("result")
        elif "error" in message:
            result_id = message.pop("id")
            self._results[result_id] = message
        elif "method" in message:
            method = message["method"]
            if method == "Inspector.targetCrashed":
                logging.warning("The target crashed")
                self._crash_count += 1
            if method in self._internal_events:
                self._internal_events[method].handle(message)
            domain, event = method.split(".")
            if domain in self._events:
                with self._events_access_lock:
                    self._events[domain].append(message)
        else:
            logging.warning("Unrecognised message: {}".format(message))

    def _execute(self, domain_name, method_name, params=None):

        if params is None:
            params = {}

        with self._result_id_lock:
            self._next_result_id += 1
            result_id = self._next_result_id

        method = "{}.{}".format(domain_name, method_name)
        self._send({
            "id": result_id, "method": method, "params": params
        })
        return result_id

    def execute(self, domain_name, method_name, params=None):
        result_id = self._execute(domain_name, method_name, params)
        result = self._wait_for_result(result_id)
        self._raise_for_result_error(result)
        return result

    @staticmethod
    def _raise_for_result_error(result):
        if result and "error" in result:
            code = result["error"]["code"]
            message = result["error"]["message"]
            if code == -32000:
                raise ResourceNotFoundError(message)
            if code == -32601:
                raise MethodNotFoundError(message)
            if code == -32602:
                raise InvalidParametersError(message)
            raise UnknownError(f"DevTools Protocol error code {code}: {message}")

    def execute_async(self, domain_name, method_name, params=None):
        result_id = self._execute(domain_name, method_name, params)
        return result_id

    def is_domain_enabled(self, domain):
        return domain in self._domains

    def _add_domain(self, domain, params):
        if not self.is_domain_enabled(domain):
            self._domains[domain] = params
            self._events[domain] = []

    def _remove_domain(self, domain):
        if self.is_domain_enabled(domain):
            del self._domains[domain]
            del self._events[domain]

    def get_events(self, domain, clear=False):
        if not self.is_domain_enabled(domain):
            raise DomainNotEnabledError(
                'The domain "%s" is not enabled, try enabling it via the interface.' % domain
            )

        self._check_message_producer()

        with self._events_access_lock:
            events = self._events[domain]
            if clear:
                self._events[domain] = []
            else:
                # This is to make the events immutable unless using clear
                events = events[:]

        return events

    def reset(self):
        with self._events_access_lock:
            for domain in self._events:
                self._events[domain] = []

            self._results = {}
            self._next_result_id = 0

    def _wait_for_result(self, result_id):
        """ Waits for a result to complete within the timeout duration then returns it.
            Raises a DevToolsTimeoutException if it cannot find the result.

        :return: The result.
        """
        timer = _Timer(self.timeout)
        crash_count = self._crash_count
        while not timer.timed_out:
            if result_id in self._results:
                return self._results.pop(result_id)

            self._raise_if_unavailable(crash_count)
            self._check_message_producer()
            self._message_producer.poll_signal.set()
            time.sleep(0.01)
        raise DevToolsTimeoutException(
            "Reached timeout limit of {}, waiting for a response message".format(self.timeout)
        )

    def _raise_if_unavailable(self, crash_count=None):
        """ Raises if the target can no longer respond to commands.

        :param crash_count: The crash count when the command was sent, if the target crashed since then
            the command will never get a result.
        """
        if self._detached_reason:
            raise TargetNotAttachedError(self._detached_reason)
        if crash_count is not None and self._crash_count != crash_count:
            raise TargetCrashedError("The target crashed while waiting for a response message")

    def on_detached(self, reason):
        """ Called when the browser detaches the target, e.g. because it was closed. """
        logging.warning(reason)
        self._detached_reason = reason

    def enable_domain(self, domain_name, parameters=None):

        if not parameters:
            parameters = {}

        self.execute(domain_name, "enable", parameters)
        self._add_domain(domain_name, parameters)

        logging.info("\"{}\" domain has been enabled".format(domain_name))

    def disable_domain(self, domain_name):
        """ Disables further notifications from the given domain.
        """
        self._remove_domain(domain_name)
        result = self.execute(domain_name, "disable", {})
        if "error" in result:
            logging.warning("Domain \"{}\" doesn't exist".format(domain_name))
        else:
            logging.info("Domain {} has been disabled".format(domain_name))

    def get_result(self, result_id):
        result = self._results.pop(result_id, None)
        self._raise_for_result_error(result)
        return result

    def clear_results(self):
        self._results = {}


class _BrowserConnection:
    """ A browser level websocket that multiplexes flat sessions for every attached target.

        New page targets are auto attached and paused before they send any requests, so they can be
        configured (e.g. blocked urls, auth, headers) and observed from their very first request.

    :param on_new_page: Called on the messaging thread with the Target.attachedToTarget params of each new,
        paused page target. The target is resumed once it returns, or detached if it raises. The target won't
        respond to page level commands until it's resumed, so it must not wait for their results.
        Without it, new page targets are resumed and detached straight away.
    """

    _AUTO_ATTACH_PARAMS = {
        "autoAttach": True,
        "waitForDebuggerOnStart": True,
        "flatten": True,
        "filter": [{"type": "page"}]
    }
    MAX_RETRY_THREADS = 3
    RETRY_COUNT_TIMEOUT = 300  # Seconds

    def __init__(self, ws_url, timeout, on_new_page: Optional[Callable[[dict], None]] = None):
        self.ws_url = ws_url
        self.timeout = timeout
        self._on_new_page = on_new_page
        self._send_queue = collections.deque()
        self._sessions: Dict[str, "_SessionManager"] = {}
        self._results = {}
        self._awaited_result_ids = set()
        self._command_ids = itertools.count(1)
        self._lock = RLock()
        self._attaching_target_ids = set()
        self._last_not_ok = None
        self._not_ok_count = 0
        self.producer: Optional[_WSMessageProducer] = None
        self._connect()

    def __del__(self):
        self.close()

    def _connect(self):
        self.producer = _WSMessageProducer(
            self.ws_url, self._send_queue, self._process_message
        )
        self.producer.start()
        # Auto attach is per connection, so it's enabled again whenever the websocket is replaced.
        self.send_async("Target", "setAutoAttach", self._AUTO_ATTACH_PARAMS)

    def _increment_not_ok(self):
        now = time.time()

        if self._last_not_ok and (now - self._last_not_ok) > self.RETRY_COUNT_TIMEOUT:
            self._not_ok_count = 0

        self._last_not_ok = now
        self._not_ok_count += 1

        if self._not_ok_count > self.MAX_RETRY_THREADS:
            raise MaxRetriesException(
                "WS messaging thread not ok %s times within %s seconds" % (
                    self.MAX_RETRY_THREADS, self.RETRY_COUNT_TIMEOUT
                )
            )

    def reconnect(self, old_producer):
        """ Replaces the given producer, unless another caller already replaced it.

            Sessions don't survive the websocket closing, so every registered session is attached again.
            That happens outside the lock, because attaching waits for messages that are processed
            under the same lock. A session another thread is attaching is skipped, that thread attaches it.
            If the connection is lost again while attaching, it's replaced again, until too many retries.
        """
        while True:
            with self._lock:
                if self.producer is not old_producer:
                    return
                self._increment_not_ok()
                old_producer.close()
                self._connect()
                # Sessions stay registered under their old id until they are attached again,
                # so they still receive anything sent for them before the websocket closed.
                sessions = list(self._sessions.values())
            try:
                for session in sessions:
                    session.reattach(blocking=False)
                return
            except _ConnectionLostError as e:
                old_producer = e.producer

    def check(self):
        producer = self.producer
        try:
            producer.health_check()
        except (websocket.WebSocketConnectionClosedException, WebSocketBlockedException):
            self.reconnect(producer)

    def close(self):
        producer = getattr(self, "producer", None)
        if producer:
            producer.stop()
            producer.join(timeout=5)
            if producer.is_alive():
                producer.close()

    def register(self, session_id, session):
        with self._lock:
            self._sessions[session_id] = session

    def unregister(self, session_id):
        with self._lock:
            self._sessions.pop(session_id, None)

    def send(self, message: dict):
        self._send_queue.append(json.dumps(message, sort_keys=True))
        self.producer.poll_signal.set()

    def send_async(self, domain, method, params=None, session_id=None):
        message = {
            "id": next(self._command_ids),
            "method": f"{domain}.{method}",
            "params": params or {}
        }
        if session_id:
            message["sessionId"] = session_id
        self.send(message)
        return message["id"]

    def execute(self, domain, method, params=None, reconnect=True):
        """ Executes a browser level command and waits for its result.

            A command sent on a websocket that closed won't get a result, so it's sent again
            on the new websocket.

        :param reconnect: Whether to reconnect if the websocket closes, otherwise _ConnectionLostError is raised.
        """
        timer = _Timer(self.timeout)
        while True:
            producer = self.producer
            command_id = next(self._command_ids)
            self._awaited_result_ids.add(command_id)
            try:
                self.send(
                    {
                        "id": command_id,
                        "method": f"{domain}.{method}",
                        "params": params or {}
                    }
                )
                while not timer.timed_out:
                    if command_id in self._results:
                        message = self._results.pop(command_id)
                        _SessionManager._raise_for_result_error(message)
                        return message.get("result")
                    if producer is not self.producer:
                        break
                    try:
                        producer.health_check()
                    except (websocket.WebSocketConnectionClosedException, WebSocketBlockedException):
                        if not reconnect:
                            raise _ConnectionLostError(producer)
                        self.reconnect(producer)
                        break
                    producer.poll_signal.set()
                    time.sleep(0.01)
                else:
                    raise DevToolsTimeoutException(
                        f"Reached timeout limit of {self.timeout}, waiting for a response to {domain}.{method}"
                    )
            finally:
                self._awaited_result_ids.discard(command_id)
            if not reconnect:
                raise _ConnectionLostError(producer)

    def attach_to_target(self, target_id, reconnect=True) -> str:
        with self._lock:
            self._attaching_target_ids.add(target_id)
        try:
            return self.execute(
                "Target", "attachToTarget",
                {"targetId": target_id, "flatten": True},
                reconnect=reconnect
            )["sessionId"]
        finally:
            with self._lock:
                self._attaching_target_ids.discard(target_id)

    def _release(self, attached_params):
        session_id = attached_params["sessionId"]
        if attached_params["waitingForDebugger"]:
            self.send_async(
                "Runtime", "runIfWaitingForDebugger",
                session_id=session_id
            )
        self.send_async(
            "Target", "detachFromTarget",
            {"sessionId": session_id}
        )

    def _process_message(self, message):
        session_id = message.get("sessionId")
        if session_id is not None:
            session = self._sessions.get(session_id)
            if session:
                session._process_message(message)
        elif "id" in message:
            if message["id"] in self._awaited_result_ids:
                self._results[message["id"]] = message
            elif "error" in message:
                logging.debug(f"Browser command failed: {message}")
        elif message.get("method") == "Target.attachedToTarget":
            self._on_attached_to_target(message["params"])
        elif message.get("method") == "Target.detachedFromTarget":
            self._on_detached_from_target(message["params"])

    def _on_attached_to_target(self, params):
        target_info = params["targetInfo"]
        with self._lock:
            if params["sessionId"] in self._sessions:
                return
            being_attached = target_info["targetId"] in self._attaching_target_ids
        if not params["waitingForDebugger"]:
            # Either our own attachToTarget, or auto attach reporting a target that already existed.
            if not being_attached:
                self._release(params)
            return
        if being_attached or target_info["type"] != "page" or not self._on_new_page:
            self._release(params)
            return
        try:
            self._on_new_page(params)
        except Exception:
            logging.exception(f"Failed to set up new target {target_info['targetId']}")
            self._release(params)
            return
        self.send_async(
            "Runtime", "runIfWaitingForDebugger",
            session_id=params["sessionId"]
        )

    def _on_detached_from_target(self, params):
        session_id = params["sessionId"]
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session:
            session.on_detached(f"Target {session.target_id} was detached")


class _DOMManager:

    def __init__(self, socket_handler):
        self._socket_handler = socket_handler
        self._node_map = {}

    def get_outer_html(self, backend_node_id: int) -> str:
        return self._socket_handler.execute(
            "DOM", "getOuterHTML", {"backendNodeId": backend_node_id}
        )["outerHTML"]

    def get_iframe_html(self, xpath: str) -> str:
        backend_node_id = self._get_iframe_backend_node_id(xpath)
        try:
            return self.get_outer_html(backend_node_id)
        except ResourceNotFoundError:
            # The cached node doesn't exist anymore, so we need to find a new one that matches
            # the xpath. Backend node IDs are unique, so there is not a risk of getting the
            # outer html of the wrong node.
            if xpath in self._node_map:
                del self._node_map[xpath]
            backend_node_id = self._get_iframe_backend_node_id(xpath)
            return self.get_outer_html(backend_node_id)

    def _get_iframe_backend_node_id(self, xpath: str) -> int:
        if xpath in self._node_map:
            return self._node_map[xpath]

        node_info = self._get_info_for_first_matching_node(xpath)
        try:

            backend_node_id = node_info["node"]["contentDocument"]["backendNodeId"]
        except KeyError:
            raise ResourceNotFoundError("The node found by xpath '%s' is not an iframe" % xpath)

        self._node_map[xpath] = backend_node_id
        return backend_node_id

    def _get_info_for_first_matching_node(self, xpath: str) -> dict:
        with self._get_node_ids(xpath) as node_ids:
            if node_ids:
                return self._describe_node(node_ids[0])
        raise ResourceNotFoundError("No matching nodes for xpath: %s" % xpath)

    @contextlib.contextmanager
    def _get_node_ids(self, xpath: str, max_matches: int = 1) -> List:
        assert max_matches > 0
        search_info = self._perform_search(xpath)
        try:
            results = []
            if search_info["resultCount"] > 0:
                results = self._get_search_results(
                    search_info["searchId"], 0,
                    min([max_matches, search_info["resultCount"]])
                )["nodeIds"]
            yield results

        finally:
            self._discard_search(search_info["searchId"])

    def _perform_search(self, xpath: str) -> dict:
        # DOM.getDocument must have been called on the current page first otherwise performSearch
        # returns an array of 0s.
        self._socket_handler.event_handlers.pageLoad.check_page_load()
        return self._socket_handler.execute("DOM", "performSearch", {"query": xpath})

    def _get_search_results(self, search_id: str, from_index: int, to_index: int) -> dict:
        return self._socket_handler.execute("DOM", "getSearchResults", {
            "searchId": search_id, "fromIndex": from_index, "toIndex": to_index
        })

    def _discard_search(self, search_id: str) -> None:
        """
        Discards search results for the session with the given id. get_search_results should no
        longer be called for that search.
        """
        self._socket_handler.execute("DOM", "discardSearchResults", {"searchId": search_id})

    def _describe_node(self, node_id: str) -> dict:
        return self._socket_handler.execute("DOM", "describeNode", {"nodeId": node_id})

    def reset(self):
        self._node_map = {}


class TargetsManager:
    """
    Manages "targets" - end points which can be communicated with via the DevTools protocol
    e.g. tabs, iframes, chrome extensions
    """

    def __init__(
        self,
        connection_timeout: int,
        port: int,
        host: str = "localhost",
        domains: Optional[dict] = None,
        configure_new_target: Optional[Callable[["_Target"], None]] = None
    ):
        """
        :param domains: The default domains to enable for any attached target
        :param configure_new_target: Called with each new page target, e.g. a popup, while it's paused before
            it sends any requests. It's called on the messaging thread, and the target won't respond to page
            level commands until it's resumed, so it must not wait for their results,
            use target.wsm.execute_async() instead.
        """
        self._targets: dict[str, _Target] = {}
        self._targets_lock = RLock()
        self._configure_new_target = configure_new_target
        self._domains = domains or {}
        self._host = host
        self._port = port
        self._connection_timeout = connection_timeout
        self.current_target_id = None
        self._browser_connection: Optional[_BrowserConnection] = None

    def get_opened_javascript_dialog(self):
        return (
            self.current_target.wsm.event_handlers.javascriptDialog.get_opened_javascript_dialog()
        )

    def get_page_source(self):
        root_node_id = self.current_target.wsm.event_handlers.pageLoad.get_root_backend_node_id()
        return self.current_target.dom_manager.get_outer_html(root_node_id)

    def get_iframe_source_content(self, xpath):
        return self.current_target.dom_manager.get_iframe_html(xpath)

    def get_url(self):
        return self.current_target.wsm.event_handlers.pageLoad.get_current_url()

    @contextlib.contextmanager
    def set_timeout(self, value: int):
        """ Switches the timeout to the given value.
        """
        _timeout = self.current_target.wsm.timeout
        self.current_target.wsm.timeout = value
        try:
            yield
        finally:
            self.current_target.wsm.timeout = _timeout

    def get_all_events(self, *args, **kwargs):
        events = []
        for target in list(self._targets.values()):
            try:
                events.extend(target.wsm.get_events(*args, **kwargs))
            except DomainNotEnabledError:
                pass
        return events

    def get_events(self, *args, **kwargs):
        return self.current_target.wsm.get_events(*args, **kwargs)

    def get_result(self, *args, **kwargs):
        return self.current_target.wsm.get_result(*args, **kwargs)

    def clear_results(self):
        self.current_target.wsm.clear_results()

    def execute(self, *args, **kwargs):
        return self.current_target.wsm.execute(*args, **kwargs)

    def execute_on_browser(self, domain, method, params=None):
        """ Execute a synchronous command on the browser rather than a page. """
        return self.browser_connection.execute(domain, method, params)

    @property
    def browser_connection(self) -> _BrowserConnection:
        """ The browser level connection, created on first access. """
        if self._browser_connection is None:
            version = self._get_browser_version()
            self._browser_connection = _BrowserConnection(
                version["webSocketDebuggerUrl"], self._connection_timeout, on_new_page=self._on_new_page
            )
        return self._browser_connection

    def _close_browser_connection(self):
        if self._browser_connection is not None:
            self._browser_connection.close()
            self._browser_connection = None

    def _on_new_page(self, attached_params: dict):
        """ Adopts a new page target that was auto attached and paused, and configures it before it's resumed.
        """
        target_info = attached_params["targetInfo"]
        target = _Target(
            {
                "id": target_info["targetId"],
                "type": target_info["type"],
                "url": target_info["url"],
                "openerId": target_info.get("openerId"),
            },
            self._connection_timeout,
            self._browser_connection,
            attached_params["sessionId"],
            domains=self._domains,
        )
        with self._targets_lock:
            if target.id in self._targets:
                raise DevToolsException(f"Target {target.id} is already attached")
            try:
                target.attach()
                if self._configure_new_target:
                    self._configure_new_target(target)
            except BaseException:
                if target.wsm:
                    # The browser connection detaches the session.
                    self._browser_connection.unregister(target.wsm.session_id)
                raise
            self._targets[target.id] = target

    def wait_for_new_target(self, previous_target_ids, timeout=5) -> _Target:
        """ Waits for a page target that isn't one of the given targets to be attached.

            New page targets are attached as soon as they're created, so take the previous target ids
            before doing whatever opens the new target.

        :param previous_target_ids: The ids of the targets that existed before.
        :param timeout: Maximum time to wait for a new target, in seconds.
        :raises TimeoutError: If no new target is attached in time.
        """
        previous_target_ids = set(previous_target_ids)
        timer = _Timer(timeout)
        while True:
            with self._targets_lock:
                for target_id, target in self._targets.items():
                    if target_id not in previous_target_ids and target.type == "page":
                        return target
            if timer.timed_out:
                raise TimeoutError("Timed out waiting for a new target")
            self.browser_connection.check()
            time.sleep(0.01)

    @_unwrap_json_response
    def _get_browser_version(self):
        return requests.get(
            f"http://{self._host}:{self._port}/json/version", timeout=self._connection_timeout
        )

    def execute_async(self, *args, **kwargs):
        return self.current_target.wsm.execute_async(*args, **kwargs)

    def enable_domain(self, domain: str, parameters=None):
        self._domains[domain] = parameters or {}
        self.current_target.wsm.enable_domain(domain, parameters=parameters)

    def disable_domain(self, domain: str):
        if domain not in self._domains:
            raise DomainNotEnabledError(domain)
        del self._domains[domain]
        return self.current_target.wsm.disable_domain(domain)

    def switch_target(self, target_id: str):
        self.current_target_id = target_id

    @property
    def current_target(self) -> _Target:
        return self._targets[self.current_target_id]

    def detach_all(self):
        try:
            for target in list(self._targets.values()):
                target.detach()
        finally:
            self._close_browser_connection()

    def detach_pages(self):
        with self._targets_lock:
            targets = list(self._targets.values())
            self._targets.clear()
        for target in targets:
            target.detach()
        self.current_target_id = None

    def reset(self):
        for target in list(self._targets.values()):
            target.reset()

    def refresh_targets(self):
        # Targets auto attached after listing them aren't in the list, but they haven't gone.
        with self._targets_lock:
            previous_ids = set(self._targets)
        expected = self._get_targets()
        expected_ids = []
        # For each target we just fetched
        for targetInfo in expected:
            expected_ids.append(targetInfo["id"])

            # Ignore targets that are not pages. Some targets, do not support the same protocol,
            # i.e. a service_worker target doesn't support the "Page" domain, and if we try to
            # enable it, we get an exception.
            if targetInfo["type"] == "page":
                if targetInfo["id"] not in self._targets:
                    target = _Target(
                        targetInfo, self._connection_timeout, self.browser_connection, domains=self._domains
                    )
                    try:
                        target.attach()
                    except ResourceNotFoundError:
                        # A page may close between listing it and attaching to it.
                        if any(info["id"] == targetInfo["id"] for info in self._get_targets()):
                            raise
                        expected_ids.remove(targetInfo["id"])
                        continue
                    with self._targets_lock:
                        adopted = self._targets.setdefault(targetInfo["id"], target)
                    if adopted is not target:
                        # Auto attach adopted it in the meantime.
                        target.detach()
                else:
                    self._targets[targetInfo["id"]].info = targetInfo

        # detach and remove any target that does not exist anymore.
        with self._targets_lock:
            gone_ids = (previous_ids & set(self._targets)) - set(expected_ids)
            gone = [self._targets.pop(target_id) for target_id in gone_ids]
        for target in gone:
            target.detach()
        return self._targets

    @property
    def targets(self):
        return self._targets

    def _get_targets(self):
        target_infos = self.browser_connection.execute("Target", "getTargets")["targetInfos"]
        return [dict(info, id=info["targetId"]) for info in target_infos]

    def create_tab(self):
        target_id = self.browser_connection.execute("Target", "createTarget", {"url": "about:blank"})["targetId"]
        self.refresh_targets()
        return self._targets[target_id]

    def get_service_worker(self, service_script_name):

        def find_target_info():
            for target in self._get_targets():
                if (
                    target["type"] == "service_worker"
                    and target["url"].endswith(service_script_name)
                ):
                    return target

        targetInfo = find_target_info()
        if targetInfo:
            return ServiceWorkerTarget(targetInfo, self._connection_timeout, self.browser_connection)
        else:
            raise TargetNotFoundError(service_script_name)
