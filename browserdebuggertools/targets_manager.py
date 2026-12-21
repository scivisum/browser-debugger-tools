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
    TargetNotAttachedError, TargetNotFoundError
)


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

    def __init__(self, ws_url, send_queue, on_message, suppress_origin=False):
        super(_WSMessageProducer, self).__init__()
        self._ws_url = ws_url
        self._suppress_origin = suppress_origin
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
        if self._suppress_origin:
            kwargs = {"suppress_origin": True}
        else:
            kwargs = {}
        ws = websocket.create_connection(
            self._ws_url, timeout=self._CONN_TIMEOUT, **kwargs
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
    :param info: <dict> The target info returned by the Chrome DevTools API
    """

    def __init__(self, info: dict, timeout, domains=None):
        self.info = info
        self._timeout = timeout
        self._domains = domains or {}
        self.wsm: Optional[_WSSessionManager] = None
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
        self.wsm = _WSSessionManager(
            self.info["webSocketDebuggerUrl"], self._timeout, domains=self._domains)
        self.dom_manager = _DOMManager(self.wsm)

    def detach(self):
        self.wsm.close()


class _FlatTarget(_Target):
    """ A target attached through a flat session on the browser websocket,
    rather than its own websocket. """

    def __init__(
            self, info: dict, timeout, connection: "_BrowserConnection", session_id: str, domains=None
    ):
        super().__init__(info, timeout, domains=domains)
        self._connection = connection
        self._session_id = session_id

    def attach(self):
        self.wsm = _FlatSessionManager(
            self._connection, self.id, self._session_id, self._timeout, domains=self._domains
        )
        self.dom_manager = _DOMManager(self.wsm)


class ServiceWorkerTarget(_Target):

    def __init__(self, info: dict, timeout):
        super().__init__(info, timeout)


class EventHandlers(NamedTuple):
    pageLoad: PageLoadEventHandler
    javascriptDialog: JavascriptDialogEventHandler


class _WSSessionManager:
    MAX_RETRY_THREADS = 3
    RETRY_COUNT_TIMEOUT = 300  # Seconds

    def __init__(self, ws_url, timeout, domains=None):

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

        # Used to manage the health of the message producer
        self._message_producer_lock = RLock()  # Lock making sure we don't create 2 ws connections
        self._last_not_ok = None
        self._message_producer_not_ok_count = 0
        self._send_queue = collections.deque()

        self.ws_url = ws_url
        self._message_producer = None

        self._setup_ws_session()

    def __del__(self):
        self.close()

    def _check_message_producer(self):
        """ Checks if the websocket is healthy and recreates the connection if not
            Any other failure gets raised since we cant recover from it
        """
        with self._message_producer_lock:
            try:
                self._message_producer.health_check()
            except (websocket.WebSocketConnectionClosedException, WebSocketBlockedException):
                # If the current ws connection is only blocked, we better make sure we close it
                # before opening a new one.
                self._message_producer.close()
                self._increment_message_producer_not_ok()
                self._setup_ws_session()

    def _increment_message_producer_not_ok(self):
        now = time.time()

        if self._last_not_ok and (now - self._last_not_ok) > self.RETRY_COUNT_TIMEOUT:
            self._message_producer_not_ok_count = 0

        self._last_not_ok = now
        self._message_producer_not_ok_count += 1

        if self._message_producer_not_ok_count > self.MAX_RETRY_THREADS:
            raise MaxRetriesException(
                "WS messaging thread not ok %s times within %s seconds" % (
                    self.MAX_RETRY_THREADS, self.RETRY_COUNT_TIMEOUT
                )
            )

    def _setup_ws_session(self):

        self._message_producer = _WSMessageProducer(
            self.ws_url, self._send_queue, self._process_message
        )
        self._message_producer.start()

        for domain, params in self._domains.items():
            if domain != "Fetch":
                self.enable_domain(domain, params)

    def _send(self, data):
        self._send_queue.append(json.dumps(data, sort_keys=True))
        self._check_message_producer()

    def close(self):
        if hasattr(self, "_message_producer") and self._message_producer:
            self._message_producer.stop()
            self._message_producer.join(timeout=5)
            if self._message_producer.is_alive():
                self._message_producer.close()

    def _process_message(self, message):

        if "result" in message:
            self._results[message["id"]] = message.get("result")
        elif "error" in message:
            result_id = message.pop("id")
            self._results[result_id] = message
        elif "method" in message:
            method = message["method"]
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

            self._send_queue.clear()

    def _wait_for_result(self, result_id):
        """ Waits for a result to complete within the timeout duration then returns it.
            Raises a DevToolsTimeoutException if it cannot find the result.

        :return: The result.
        """
        timer = _Timer(self.timeout)
        while not timer.timed_out:
            if result_id in self._results:
                return self._results.pop(result_id)

            self._check_message_producer()
            self._message_producer.poll_signal.set()
            time.sleep(0.01)
        raise DevToolsTimeoutException(
            "Reached timeout limit of {}, waiting for a response message".format(self.timeout)
        )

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
    """ A browser level websocket that multiplexes flat sessions for auto attached targets.

        New page targets can be paused before they send any requests, so they can be configured
        (e.g. blocked urls, auth, headers) and observed from their very first request.
    """

    _AUTO_ATTACH_PARAMS = {
        "autoAttach": True,
        "flatten": True
    }

    def __init__(self, ws_url, timeout):
        self.ws_url = ws_url
        self.timeout = timeout
        self._send_queue = collections.deque()
        self._sessions: Dict[str, "_FlatSessionManager"] = {}
        self._results = {}
        self._awaited_result_ids = set()
        self._command_ids = itertools.count(1)
        self._lock = RLock()
        self._capturing = False
        self._attaching_target_ids = set()
        self._paused_targets = collections.deque()
        self.producer: Optional[_WSMessageProducer] = None
        self._connect()

    def __del__(self):
        self.close()

    def _connect(self):
        self.producer = _WSMessageProducer(
            self.ws_url, self._send_queue, self._process_message, suppress_origin=True
        )
        self.producer.start()

    def reconnect(self, old_producer):
        """ Replaces the given producer, unless another caller already replaced it. """
        with self._lock:
            if self.producer is old_producer:
                old_producer.close()
                self._connect()
                if self._capturing:
                    self.send_async(
                        "Target", "setAutoAttach",
                        {**self._AUTO_ATTACH_PARAMS, "waitForDebuggerOnStart": True}
                    )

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

    def execute(self, domain, method, params=None):
        """ Executes a browser level command and waits for its result. """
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
            timer = _Timer(self.timeout)
            while not timer.timed_out:
                if command_id in self._results:
                    message = self._results.pop(command_id)
                    _WSSessionManager._raise_for_result_error(message)
                    return message.get("result")
                self.check()
                self.producer.poll_signal.set()
                time.sleep(0.01)
            raise DevToolsTimeoutException(
                f"Reached timeout limit of {self.timeout}, waiting for a response to {domain}.{method}"
            )
        finally:
            self._awaited_result_ids.discard(command_id)

    def attach_to_target(self, target_id) -> str:
        with self._lock:
            self._attaching_target_ids.add(target_id)
        try:
            return self.execute(
                "Target", "attachToTarget",
                {"targetId": target_id, "flatten": True}
            )["sessionId"]
        finally:
            with self._lock:
                self._attaching_target_ids.discard(target_id)

    def start_capturing(self):
        """ Pauses new page targets until they are taken with wait_for_paused_target() """
        with self._lock:
            self._capturing = True
        self._release_paused_targets()
        self.execute(
            "Target", "setAutoAttach",
            {**self._AUTO_ATTACH_PARAMS, "waitForDebuggerOnStart": True}
        )

    def stop_capturing(self):
        """ Stops pausing new targets and resumes any that were not taken.

            Auto attach is left enabled because disabling it would detach every auto attached session,
            new targets are instead detached as soon as they're attached.
        """
        with self._lock:
            self._capturing = False
        try:
            self.execute(
                "Target", "setAutoAttach",
                {**self._AUTO_ATTACH_PARAMS, "waitForDebuggerOnStart": False}
            )
        finally:
            self._release_paused_targets()

    def wait_for_paused_target(self, timeout) -> dict:
        """ :return: The params of the Target.attachedToTarget event for the paused target """
        timer = _Timer(timeout)
        while True:
            if self._paused_targets:
                return self._paused_targets.popleft()
            if timer.timed_out:
                raise TimeoutError("Timed out waiting for a new target")
            self.check()
            self.producer.poll_signal.set()
            time.sleep(0.01)

    def _release_paused_targets(self):
        while self._paused_targets:
            self._release(self._paused_targets.popleft())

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

    def _on_attached_to_target(self, params):
        target_info = params["targetInfo"]
        with self._lock:
            if (
                params["sessionId"] in self._sessions
                or target_info["targetId"] in self._attaching_target_ids
            ):
                return
            if params["waitingForDebugger"] and self._capturing and target_info["type"] == "page":
                self._paused_targets.append(params)
                return
        self._release(params)


class _FlatSessionManager(_WSSessionManager):
    """ A session manager for a target attached via a flat session on a _BrowserConnection.

        Domains are enabled without waiting for results, because a target paused on start
        won't respond to renderer commands until it is resumed.
    """

    def __init__(
        self, connection: _BrowserConnection, target_id, session_id, timeout, domains=None
    ):
        self._connection = connection
        self.target_id = target_id
        self.session_id = session_id
        self._closed = False
        super().__init__(connection.ws_url, timeout, domains=domains)

    def _check_message_producer(self):
        with self._message_producer_lock:
            if self._message_producer is self._connection.producer:
                try:
                    self._message_producer.health_check()
                    return
                except (websocket.WebSocketConnectionClosedException, WebSocketBlockedException):
                    self._increment_message_producer_not_ok()
                    self._connection.reconnect(self._message_producer)
            # The browser connection has been replaced, so the session must be attached again
            self._connection.unregister(self.session_id)
            self.session_id = self._connection.attach_to_target(self.target_id)
            self._setup_ws_session()

    def _setup_ws_session(self):
        self._message_producer = self._connection.producer
        self._connection.register(self.session_id, self)
        for domain, params in self._domains.items():
            if domain != "Fetch":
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
        self._connection.send_async(
            "Target", "detachFromTarget",
            {"sessionId": self.session_id}
        )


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
        domains: Optional[dict] = None
    ):
        """
        :param domains: The default domains to enable for any attached target
        """
        self._targets: dict[str, _Target] = {}
        self._domains = domains or {}
        self._host = host
        self._port = port
        self._connection_timeout = connection_timeout
        self.current_target_id = None
        self._browser_connection: Optional[_BrowserConnection] = None
        self._browser_socket = None
        self._browser_command_ids = itertools.count(1)
        self._browser_paused_requests = collections.deque()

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
        for target in self._targets.values():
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

    @property
    def browser_connection(self) -> _BrowserConnection:
        """ The browser level connection, created on first access. """
        if self._browser_connection is None:
            version = self._get_browser_version()
            self._browser_connection = _BrowserConnection(
                version["webSocketDebuggerUrl"], self._connection_timeout
            )
        return self._browser_connection

    def _close_browser_connection(self):
        if self._browser_connection is not None:
            self._browser_connection.close()
            self._browser_connection = None

    @contextlib.contextmanager
    def auto_attach_new_targets(self):
        """ Pauses page targets created within this context before they send any requests,
            so they can be taken and configured with wait_for_new_target().
            Paused targets that are not taken are resumed on exit.
        """
        self.browser_connection.start_capturing()
        try:
            yield
        finally:
            self.browser_connection.stop_capturing()

    def wait_for_new_target(self, timeout=5, configure: Optional[Callable[[_Target], None]] = None) -> _Target:
        """ Waits for a page target to be created within auto_attach_new_targets(), attaches to it,
            and resumes it once configured.

        :param timeout: Maximum time to wait for a new target, in seconds.
        :param configure: Called with the attached target before it is resumed. The target won't respond
            to page level commands until it's resumed, so configure must not wait for their results,
            use target.wsm.execute_async() instead.
        :return: The attached target, which is now one of the managed targets.
        :raises TimeoutError: If no new target is created in time.
        """
        attached = self.browser_connection.wait_for_paused_target(timeout)
        target_info = attached["targetInfo"]
        target = _FlatTarget(
            {
                "id": target_info["targetId"],
                "type": target_info["type"],
                "url": target_info["url"],
                "openerId": target_info.get("openerId"),
            },
            self._connection_timeout,
            self.browser_connection,
            attached["sessionId"],
            domains=self._domains,
        )
        try:
            target.attach()
            if configure:
                configure(target)
        except BaseException:
            self.browser_connection.send_async(
                "Runtime", "runIfWaitingForDebugger",
                session_id=attached["sessionId"]
            )
            if target.wsm:
                target.detach()
            else:
                self.browser_connection.send_async(
                    "Target", "detachFromTarget",
                    {"sessionId": attached["sessionId"]}
                )
            raise
        target.wsm.execute_async("Runtime", "runIfWaitingForDebugger")
        self._targets[target.id] = target
        return target

    def execute_on_browser(self, domain, method, params=None):
        """ Execute a synchronous command on the browser rather than a page. """
        if self._browser_socket is None:
            version = self._get_browser_version()
            self._browser_socket = websocket.create_connection(
                version["webSocketDebuggerUrl"], timeout=self._connection_timeout,
                suppress_origin=True,
            )

        command = f"{domain}.{method}"
        command_id = next(self._browser_command_ids)
        self._browser_socket.send(json.dumps({
            "id": command_id, "method": command, "params": params or {},
        }))
        while True:
            response = json.loads(self._browser_socket.recv())
            if response.get("method") == "Fetch.requestPaused":
                self._browser_paused_requests.append(response["params"])
            if response.get("id") == command_id:
                if "error" in response:
                    raise DevToolsException(f"{command}: {response['error']}")
                return response["result"]

    @contextlib.contextmanager
    def intercept_browser_documents(self):
        self._browser_paused_requests.clear()
        self.execute_on_browser("Fetch", "enable", {
            "patterns": [{"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}]
        })
        try:
            yield
        finally:
            self.execute_on_browser("Fetch", "disable")
            self._browser_paused_requests.clear()

    def wait_for_browser_document(self, target_id, timeout=5):
        """Wait for a browser-level Fetch pause on the target's main document request.

        Other paused documents are continued. The matching request remains paused;
        the caller must resolve it before leaving intercept_browser_documents().

        :param target_id: ID of the new tab, which matches its main frame ID.
        :param timeout: Maximum time to wait, in seconds.
        :return: The matching Fetch.requestPaused event parameters.
        :raises TimeoutError: If no matching document request arrives in time.
        """
        if self._browser_socket is None:
            raise DevToolsException("Browser document interception is not enabled")
        deadline = time.monotonic() + timeout
        previous_timeout = self._browser_socket.gettimeout()
        try:
            while True:
                while self._browser_paused_requests:
                    request = self._browser_paused_requests.popleft()
                    if request["frameId"] == target_id:
                        return request
                    self.execute_on_browser(
                        "Fetch", "continueRequest", {"requestId": request["requestId"]}
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for a document request from target {target_id}")
                self._browser_socket.settimeout(remaining)
                try:
                    response = json.loads(self._browser_socket.recv())
                except websocket.WebSocketTimeoutException as error:
                    raise TimeoutError(f"Timed out waiting for a document request from target {target_id}") from error
                if response.get("method") == "Fetch.requestPaused":
                    self._browser_paused_requests.append(response["params"])
        finally:
            self._browser_socket.settimeout(previous_timeout)

    def fail_browser_document(self, request_id):
        self.execute_on_browser(
            "Fetch", "failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}
        )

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
            for target in self._targets.values():
                target.detach()
        finally:
            if self._browser_socket is not None:
                self._browser_socket.close()
                self._browser_socket = None
            self._close_browser_connection()

    def detach_pages(self):
        for target in self._targets.values():
            target.detach()
        self._targets.clear()
        self.current_target_id = None

    def reset(self):
        for target in self._targets.values():
            target.reset()

    def refresh_targets(self):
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
                    target = _Target(targetInfo, self._connection_timeout, domains=self._domains)
                    try:
                        target.attach()
                    except websocket.WebSocketBadStatusException as error:
                        # A page may close between /json listing it and its WebSocket handshake.
                        targetMissing = (
                            error.status_code == 500
                            and f"No such target id: {targetInfo['id']}" in str(error.resp_body)
                            and all(info["id"] != targetInfo["id"] for info in self._get_targets())
                        )
                        if not targetMissing:
                            raise
                        expected_ids.remove(targetInfo["id"])
                        continue
                    self._targets[targetInfo["id"]] = target
                else:
                    self._targets[targetInfo["id"]].info = targetInfo

        # detach and remove any target that does not exist anymore.
        for target_id, target in list(self._targets.items()):
            if target_id not in expected_ids:
                target.detach()
                del self._targets[target_id]
        return self._targets

    @property
    def targets(self):
        return self._targets

    @_unwrap_json_response
    def _get_targets(self):
        # noinspection HttpUrlsUsage
        return requests.get(
            f"http://{self._host}:{self._port}/json", timeout=self._connection_timeout
        )

    def create_tab(self):
        target_id = self._create_tab()["id"]
        self.refresh_targets()
        return self._targets[target_id]

    @_unwrap_json_response
    def _create_tab(self):
        # noinspection HttpUrlsUsage
        return requests.put(
            f"http://{self._host}:{self._port}/json/new", timeout=self._connection_timeout
        )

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
            return ServiceWorkerTarget(targetInfo, self._connection_timeout)
        else:
            raise TargetNotFoundError(service_script_name)
