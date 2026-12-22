import json
import os
import re
import subprocess
import shutil
import time
import tempfile
from abc import ABC
from typing import Union
from unittest import TestCase

from requests import ConnectionError, get

from browserdebuggertools.exceptions import (
    DevToolsException, DevToolsTimeoutException, JavascriptDialogNotFoundError,
    ResourceNotFoundError, MessagingThreadIsDeadError
)
from browserdebuggertools.models import JavascriptDialog
from tests.e2etests.testsite.start import Server as LocalTestSite, env
from browserdebuggertools.utils import get_free_port
from browserdebuggertools.chrome.interface import ChromeInterface


BROWSER_PATH = os.environ.get("DEFAULT_CHROME_BROWSER_PATH", "/opt/google/chrome/chrome")
TEMP = tempfile.gettempdir()


class ChromeInterfaceTest(ABC):

    testSite = None
    browser = None
    browser_cache_dir = TEMP + "/ChromeInterfaceTest_%s" % (time.time() * 1000)
    devtools_client = None
    headless = True
    browser_version = None

    @classmethod
    def setUpClass(cls):

        completed = subprocess.run([BROWSER_PATH, "--version"], check=True,
                                   capture_output=True, text=True)
        cls.browser_version = int(re.search(r"(\d+)\.\d+\.\d+", completed.stdout).group(1))

        cls.testSite = LocalTestSite()
        cls.testSite.start()

        devtools_port = get_free_port()

        cmd = [
            BROWSER_PATH,
            "--remote-debugging-port=%s" % devtools_port,
            "--no-default-browser-check",
            "--headless=new" if cls.headless else "",
            "--user-data-dir=%s" % cls.browser_cache_dir,
            "--no-first-run", "--disable-gpu",
            "--no-sandbox"
        ]
        cls.browser = subprocess.Popen(cmd)

        start = time.time()
        while time.time() - start < 30:

            time.sleep(3)

            try:
                cls.devtools_client = ChromeInterface(devtools_port)
                break

            except ConnectionError:
                pass

        else:
            raise Exception("Devtools client could not connect to browser")

    def _execute_async(self, *args, **kwargs):
        return self.devtools_client._targets_manager.current_target.wsm.execute_async(*args, **kwargs)

    def _assert_dom_complete(self, timeout=10):

        domComplete = False
        start = time.time()
        while (time.time() - start) < timeout:
            page_events = self.devtools_client.get_events("Page")
            for event in page_events:
                if event.get("method") == "Page.domContentEventFired":
                    domComplete = True
                    break

        self.assertTrue(domComplete)

    def _get_responses_received(self):

        responses_received = []
        for event in self.devtools_client.get_events("Network"):
            if event.get("method") == "Network.responseReceived":
                responses_received.append(event["params"]["response"]["status"])
        return responses_received

    def _click(self, id_):
        self.devtools_client.execute_javascript(f"document.getElementById({id_}).click()")

    @classmethod
    def tearDownClass(cls):
        cls.devtools_client.quit()
        cls.browser.kill()
        time.sleep(3)
        shutil.rmtree(cls.browser_cache_dir)
        cls.testSite.stop()


class ChromeInterfaceTakeScreenshot(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Page")
        self.file_path = "/tmp/screenshot%s.png" % int(time.time()*1000000)
        if os.path.exists(self.file_path):
            os.remove(self.file_path)

    def test_take_screenshot_dom_complete(self):

        self.devtools_client.navigate(url="http://localhost:%s" % self.testSite.port)
        self._assert_dom_complete()
        self.devtools_client.take_screenshot(self.file_path)
        self.assertTrue(os.path.exists(self.file_path))
        # Sanity check the screenshot is a sensible size
        self.assertTrue(os.path.getsize(self.file_path) >= 3000)

    def test_take_screenshot_incomplete_main_exchange(self):

        with self.devtools_client.set_timeout(3):
            with self.assertRaises(DevToolsTimeoutException):
                self.devtools_client.navigate(
                    url="http://localhost:%s?main_exchange_response_time=30" % self.testSite.port
                )

        with self.devtools_client.set_timeout(3):
            with self.assertRaises(DevToolsTimeoutException):
                self.devtools_client.take_screenshot(self.file_path)

    def test_take_screenshot_incomplete_head_component(self):

        self.devtools_client.navigate(
            url="http://localhost:%s?head_component_response_time=30"
                % self.testSite.port
        )

        time.sleep(3)

        with self.devtools_client.set_timeout(3):
            self.assertRaises(
                DevToolsTimeoutException,
                lambda: self.devtools_client.take_screenshot(self.file_path)
            )

    def tearDown(self):
        if os.path.exists(self.file_path):
            os.remove(self.file_path)
        self.devtools_client.disable_domain("Page")


class TestChromeInterfaceTakeScreenshotHeaded(ChromeInterfaceTakeScreenshot, TestCase):
    headless = False


class TestChromeInterfaceTakeScreenshotHeadless(ChromeInterfaceTakeScreenshot, TestCase):
    headless = True


class ChromeInterfaceGetDocumentReadystate(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Page")

    def tearDown(self):
        self.devtools_client.disable_domain("Page")

    def test_get_ready_state_dom_complete(self):

        self.devtools_client.navigate(url="http://localhost:%s" % self.testSite.port)
        self._assert_dom_complete()
        self.assertEqual("complete", self.devtools_client.get_document_readystate())

    def test_get_ready_state_incomplete_main_exchange(self):

        with self.devtools_client.set_timeout(3):
            with self.assertRaises(DevToolsTimeoutException):
                self.devtools_client.navigate(
                    url="http://localhost:%s?main_exchange_response_time=30" % self.testSite.port
                )
                self.assertEqual("loading", self.devtools_client.get_document_readystate())

    def test_get_ready_state_incomplete_head_component(self):

        with self.devtools_client.set_timeout(3):
            self.devtools_client.navigate(
                url="http://localhost:%s?head_component_response_time=30" % self.testSite.port
            )
            self.assertEqual("loading", self.devtools_client.get_document_readystate())


class TestChromeInterfaceGetDocumentReadystateHeaded(ChromeInterfaceGetDocumentReadystate, TestCase):
    headless = False


class TestChromeInterfaceGetDocumentReadystateHeadless(ChromeInterfaceGetDocumentReadystate, TestCase):
    headless = True


class ChromeInterfaceEmulateNetworkConditions(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Network")

    def tearDown(self):
        self.devtools_client.disable_domain("Network")

    def waitForEventWithMethod(self, method, timeout=30):

        start = time.time()
        while (time.time() - start) < timeout:
            for event in self.devtools_client.get_events(method.split(".")[0]):
                if event.get("method") == method:
                    return True
        return False

    def test_took_expected_time(self):

        upload = 1000000000000  # 1 terabytes / second (no limit)
        download = 100000  # 100 kilobytes / second

        self.devtools_client.emulate_network_conditions(1, download, upload)

        # Page has a default of 1 megabyte response body
        self.devtools_client.navigate(url="http://localhost:%s/big_body"
                                      % self.testSite.port)
        self.assertTrue(self.waitForEventWithMethod("Network.responseReceived"))
        # We have received the response header, now measure how long it takes to download the
        # response body. It should take approximately 10 seconds.
        start = time.time()
        self.assertTrue(self.waitForEventWithMethod("Network.loadingFinished"))
        time_taken = time.time() - start
        self.assertIn(int(round(time_taken)), [10, 11, 12])  # Headed browser is a bit slower


class TestChromeInterfaceEmulateNetworkConditionsHeaded(ChromeInterfaceEmulateNetworkConditions, TestCase):
    headless = False


class TestChromeInterfaceEmulateNetworkConditionsHeadless(ChromeInterfaceEmulateNetworkConditions, TestCase):
    headless = True


class ChromeInterfaceSetBasicAuth(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Page")
        self.devtools_client.enable_domain("Network")

    def tearDown(self):
        self.devtools_client.disable_domain("Page")
        self.devtools_client.disable_domain("Network")

    def test_standard_auth_page(self):
        # noinspection HttpUrlsUsage
        url = "http://username:password@localhost:%s/auth_challenge" % self.testSite.port
        self.devtools_client.navigate(url=url)
        self._assert_dom_complete()

        responses_received = self._get_responses_received()

        self.assertTrue(len(responses_received) >= 2)  # Headed browser creates extra requests
        self.assertIn(200, responses_received)
        self.assertNotIn(401, responses_received)  # Devtools genuinely doesn't report these


class TestChromeInterfaceSetBasicAuthHeaded(ChromeInterfaceSetBasicAuth, TestCase):
    headless = False


class TestChromeInterfaceSetBasicAuthHeadless(ChromeInterfaceSetBasicAuth, TestCase):
    headless = True


class ChromeInterfaceConnectionUnexpectedlyDead(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Page")
        self.devtools_client.enable_domain("Network")

    def test(self):

        self.devtools_client.quit()

        url = "http://localhost:%s" % self.testSite.port

        with self.assertRaises(MessagingThreadIsDeadError):
            self.devtools_client.navigate(url=url)


class TestChromeInterfaceConnectionUnexpectedlyClosedHeaded(
    ChromeInterfaceConnectionUnexpectedlyDead, TestCase
):
    headless = False


class TestChromeInterfaceConnectionUnexpectedlyClosedHeadless(
    ChromeInterfaceConnectionUnexpectedlyDead, TestCase
):
    headless = True


class ChromeInterfaceCachePage(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Page")

    def tearDown(self):
        self.devtools_client.disable_domain("Page")

    def test_with_page(self):

        base_url = "http://localhost:%s/" % self.testSite.port

        simple_page = "<html><head></head><body><h1>Simple Page</h1></body></html>"

        fake_page_load = "<script>" \
                         "function fake_page_load(){" \
                         "document.getElementById('title-text').innerHTML= 'Fake Title';" \
                         "window.history.pushState('fake_page', 'Fake Title', '/fake_page');" \
                         "}" \
                         "</script>"

        simple_page_3 = (
            '<html><head></head><body><h1 id="title-text">Simple Page 3</h1>'
            f'{fake_page_load}</body></html>'
        )
        fake_page = '<html><head></head><body><h1 id="title-text">Fake Title</h1>' \
                    '%s</body></html>' % fake_page_load

        # Test caching without page loads (low 3 calls)
        self.devtools_client.navigate(base_url + "simple_page")
        self.assertEqual(base_url + "simple_page", self.devtools_client.get_url())
        self.assertEqual(simple_page, _cleanupHTML(self.devtools_client.get_page_source()))
        self.assertEqual(base_url + "simple_page", self.devtools_client.get_url())
        self.assertEqual(simple_page, _cleanupHTML(self.devtools_client.get_page_source()))

        # Test caching with page loads (low 2 calls)
        self.devtools_client.navigate(base_url + "simple_page_2")
        self.devtools_client.navigate(base_url + "fake_load_page")
        self.assertEqual(base_url + "fake_load_page", self.devtools_client.get_url())
        self.assertEqual(simple_page_3, _cleanupHTML(self.devtools_client.get_page_source()))

        # Test caching with javascript page loads (low 1 call)
        self.devtools_client.execute_javascript("fake_page_load()")

        self.assertEqual(base_url + "fake_page", self.devtools_client.get_url())
        self.assertEqual(fake_page, _cleanupHTML(self.devtools_client.get_page_source()))


class TestChromeInterfaceCachePageHeaded(ChromeInterfaceCachePage, TestCase):
    headless = False


class TestChromeInterfaceCachePageHeadless(ChromeInterfaceCachePage, TestCase):
    headless = True


class ChromeInterfaceTestJavascriptDialogs(ChromeInterfaceTest):

    def setUp(self):
        self.load_javascript_dialog_page()
        self.devtools_client.enable_domain("Page")

    def get_dialog_if_present(self):
        try:
            self.devtools_client.get_opened_javascript_dialog()
            return True
        except JavascriptDialogNotFoundError:
            return False

    def tearDown(self):
        # beforeunload behaves differently in headless
        while self.get_dialog_if_present():
            self.devtools_client.get_opened_javascript_dialog().accept()

        self._execute_async("Runtime", "evaluate", {
            "expression": "reset()",
        })
        # Allow time for this message
        time.sleep(2)
        self.devtools_client.disable_domain("Page")

    def load_javascript_dialog_page(self):
        base_url = "http://localhost:%s/" % self.testSite.port
        self.url = base_url + "javascript_dialog_page"
        self.devtools_client.navigate(self.url)

    def open_dialog(self, dialog):
        self._execute_async("Runtime", "evaluate", {
            "expression": "open_%s()" % dialog, "userGesture": True,
        })
        # wait for the dialog to appear
        time.sleep(2)

    def test_no_dialog(self):
        with self.assertRaises(JavascriptDialogNotFoundError):
            self.devtools_client.get_opened_javascript_dialog()

    def check_dialog(self, dialogType, message=None):
        self.open_dialog(dialogType)

        dialog = self.devtools_client.get_opened_javascript_dialog()

        # Check the dialog
        self.assertTrue(dialog)
        self.assertEqual(dialog, self.devtools_client.get_opened_javascript_dialog())
        self.assertEqual(dialogType, dialog.type)
        self.assertEqual(message, dialog.message)
        self.assertFalse(dialog.is_handled)
        if dialogType != JavascriptDialog.PROMPT:
            self.assertFalse(dialog.default_prompt)
        self.assertEqual(self.url, dialog.url)

        # Test dismiss
        dialog.dismiss()

        self.open_dialog(dialogType)
        dialog2 = self.devtools_client.get_opened_javascript_dialog()

        # Test not cached
        self.assertTrue(dialog.is_handled)

        # Test accept (putting this last, so we don't refresh the page beforehand)
        dialog2.accept()

        # Test handled
        self.assertTrue(dialog2.is_handled)

        with self.assertRaises(DevToolsException):
            dialog2.dismiss()

    def test_alert(self):
        self.check_dialog(JavascriptDialog.ALERT, "Something important")

    def test_confirm(self):
        self.check_dialog(JavascriptDialog.CONFIRM, "Do you want to confirm?")

    def test_prompt(self):
        dialogType = JavascriptDialog.PROMPT
        self.check_dialog(dialogType, "Enter some text")

        # Test prompt special interactions
        self.open_dialog(dialogType)

        dialog = self.devtools_client.get_opened_javascript_dialog()
        self.assertEqual("default text", dialog.default_prompt)

        dialog.accept_prompt("new text")
        self.assertEqual("new text", self.devtools_client.execute_javascript(
            "document.getElementById('prompt_result').innerHTML"
        ))

    def test_onbeforeunload(self):
        self.check_dialog(JavascriptDialog.BEFORE_UNLOAD, "")


class TestChromeInterfaceTestJavascriptDialogsHeaded(ChromeInterfaceTestJavascriptDialogs, TestCase):
    headless = False


class TestChromeInterfaceTestJavascriptDialogsHeadless(ChromeInterfaceTestJavascriptDialogs, TestCase):
    headless = True


class ChromeInterfaceTestGetIframeSourceContent(ChromeInterfaceTest):

    def setUp(self):

        self.devtools_client.enable_domain("Page")

        self.devtools_client.navigate("http://localhost:%s/iframes" % self.testSite.port)

        self._assert_dom_complete()

    def tearDown(self):
        self.devtools_client.disable_domain("Page")

    def test_get_source_ok(self):

        expected_main_page = _cleanupHTML(env.get_template('iframes.html').render())
        actual_main_page = _cleanupHTML(self.devtools_client.get_page_source())
        self.assertEqual(expected_main_page, actual_main_page)

        expected_frame_1 = _cleanupHTML(env.get_template('simple_page.html').render())
        actual_frame_1 = _cleanupHTML(
            self.devtools_client.get_iframe_source_content(
                "//iframe[@id='simple_page_frame']"
            )
        )
        self.assertEqual(expected_frame_1, actual_frame_1)

        # Check that we don't fail using invalid backend node id cache

        self.devtools_client.navigate("http://localhost:%s/iframes" % self.testSite.port)
        self._assert_dom_complete()

        expected_frame_1 = _cleanupHTML(env.get_template('simple_page.html').render())
        actual_frame_1 = _cleanupHTML(self.devtools_client.get_iframe_source_content(
            "//iframe[@id='simple_page_frame']"
        ))
        self.assertEqual(expected_frame_1, actual_frame_1)

        expected_frame_2 = _cleanupHTML(env.get_template('simple_page_2.html').render())
        actual_frame_2 = _cleanupHTML(self.devtools_client.get_iframe_source_content(
            "//iframe[@id='simple_page_frame_2']"
        ))
        self.assertEqual(expected_frame_2, actual_frame_2)

    def test_node_not_found(self):

        with self.assertRaises(ResourceNotFoundError):
            self.devtools_client.get_iframe_source_content("//iframe[@id='unknown']")

    def test_node_found_but_its_not_an_iframe(self):

        with self.assertRaises(ResourceNotFoundError):
            self.devtools_client.get_iframe_source_content("//div")


class TestChromeInterfaceTestGetIframeSourceContentHeaded(
    ChromeInterfaceTestGetIframeSourceContent, TestCase
):
    headless = False


class TestChromeInterfaceTestGetIframeSourceContentHeadless(
    ChromeInterfaceTestGetIframeSourceContent, TestCase
):
    headless = True


class SwitchTabTest(ChromeInterfaceTest):

    def setUp(self):
        self.devtools_client.enable_domain("Page")

    def tearDown(self):
        self.devtools_client.disable_domain("Page")

    def test_existing_tab_can_navigate_before_waiting_for_new_tab(self: Union[TestCase, ChromeInterfaceTest]):
        base_url = f"http://localhost:{self.testSite.port}"
        self.devtools_client.navigate(f"{base_url}/simple_page")
        previous_target_ids = set(self.devtools_client.targets)

        with self.devtools_client.capture_new_pages():
            self.devtools_client.execute(
                "Runtime", "evaluate",
                {"expression": 'void window.open("/simple_page", "_blank")', "userGesture": True},
            )
            with self.devtools_client.set_timeout(5):
                result = self.devtools_client.execute("Page", "navigate", {"url": f"{base_url}/simple_page_2"})
            self.assertNotIn("errorText", result)
            self.assertEqual(f"{base_url}/simple_page_2", self.devtools_client.execute_javascript("location.href"))
            target = self.devtools_client.wait_for_new_target(previous_target_ids)
        self.addCleanup(self.devtools_client.execute_on_browser, "Target", "closeTarget", {"targetId": target.id})

    def test_attaches_to_intentionally_blank_tab(self: Union[TestCase, ChromeInterfaceTest]):
        previous_target_ids = set(self.devtools_client.targets)

        with self.devtools_client.capture_new_pages():
            self.devtools_client.execute(
                "Runtime", "evaluate",
                {"expression": 'void window.open("about:blank", "_blank")', "userGesture": True},
            )
            target = self.devtools_client.wait_for_new_target(previous_target_ids, wait_for_document=False)
        self.addCleanup(self.devtools_client.execute_on_browser, "Target", "closeTarget", {"targetId": target.id})

        location = target.wsm.execute("Runtime", "evaluate", {"expression": "location.href"})
        self.assertEqual("about:blank", location["result"]["value"])

    def test_existing_and_new_iframes_load_during_new_tab_capture(self: Union[TestCase, ChromeInterfaceTest]):
        base_url = f"http://localhost:{self.testSite.port}"
        self.devtools_client.navigate(f"{base_url}/simple_page")
        self._assert_dom_complete()
        self.devtools_client.execute_javascript('void document.body.append(document.createElement("iframe"))')
        previous_target_ids = set(self.devtools_client.targets)

        with self.devtools_client.capture_new_pages():
            self.devtools_client.execute_javascript('void window.open("/simple_page", "_blank")', userGesture=True)
            with self.devtools_client.set_timeout(5):
                locations = self.devtools_client.execute_javascript("""
                    Promise.all([document.querySelector("iframe"), document.createElement("iframe")].map(frame => {
                        return new Promise(resolve => {
                            frame.onload = () => resolve(frame.contentWindow.location.href);
                            frame.src = "/simple_page_2";
                            if (!frame.isConnected) document.body.append(frame);
                        });
                    }))
                """, awaitPromise=True)
            self.assertEqual([f"{base_url}/simple_page_2"] * 2, locations)
            target = self.devtools_client.wait_for_new_target(previous_target_ids)
        self.addCleanup(self.devtools_client.execute_on_browser, "Target", "closeTarget", {"targetId": target.id})

    def test_placeholder_reload_respects_new_tab_blacklist(self: Union[TestCase, ChromeInterfaceTest]):
        base_url = f"http://localhost:{self.testSite.port}"
        blocked_url = f"{base_url}/echo_request"
        count_url = f"{blocked_url}_count"
        self.devtools_client.enable_domain("Network")
        self.devtools_client.navigate(f"{base_url}/simple_page")
        self._assert_dom_complete()
        count_before = get(count_url, timeout=5)
        count_before.raise_for_status()

        def configure(target):
            target.wsm.execute("Network", "setBlockedURLs", {"urls": [blocked_url]})
            target.wsm.enable_domain("Fetch", {
                "handleAuthRequests": True,
                "patterns": [{"urlPattern": blocked_url}],
            })

        targets_manager = self.devtools_client._targets_manager
        targets_manager._configure_new_target = configure
        self.addCleanup(setattr, targets_manager, "_configure_new_target", None)
        previous_target_ids = set(self.devtools_client.targets)

        with self.devtools_client.capture_new_pages():
            self.devtools_client.execute("Runtime", "evaluate", {
                "expression": f'void window.open({json.dumps(blocked_url)}, "_blank")',
                "userGesture": True,
            })
            target = self.devtools_client.wait_for_new_target(previous_target_ids)
        self.addCleanup(self.devtools_client.execute_on_browser, "Target", "closeTarget", {"targetId": target.id})

        deadline = time.monotonic() + 5
        paused_requests = []
        while time.monotonic() < deadline and not paused_requests:
            paused_requests = [
                event["params"] for event in target.wsm.get_events("Fetch", clear=True)
                if event["method"] == "Fetch.requestPaused" and event["params"]["request"]["url"] == blocked_url
            ]
            for request in paused_requests:
                target.wsm.execute("Fetch", "failRequest", {
                    "requestId": request["requestId"],
                    "errorReason": "BlockedByClient",
                })
            if not paused_requests:
                time.sleep(0.01)

        count_after = get(count_url, timeout=5)
        count_after.raise_for_status()
        self.assertEqual(count_before.json(), count_after.json())
        self.assertEqual(1, len(paused_requests))

    def test_wait_for_new_target_preserves_new_tab_request(self: Union[TestCase, ChromeInterfaceTest]):
        opener_url = f"http://localhost:{self.testSite.port}/simple_page"
        echo_url = f"http://localhost:{self.testSite.port}/echo_request"
        count_url = f"{echo_url}_count"
        self.devtools_client.enable_domain("Network")
        self.devtools_client.navigate(opener_url)
        self._assert_dom_complete()
        count_response = get(count_url, timeout=5)
        count_response.raise_for_status()
        count_before = count_response.json()

        def configure(target):
            count_response = get(count_url, timeout=5)
            count_response.raise_for_status()
            self.assertEqual(count_before, count_response.json())
            target.wsm.execute("Network", "setExtraHTTPHeaders", {"headers": {"X-Test": "configured"}})

        targets_manager = self.devtools_client._targets_manager
        targets_manager._configure_new_target = configure
        self.addCleanup(setattr, targets_manager, "_configure_new_target", None)
        previous_target_ids = set(self.devtools_client.targets)

        with self.devtools_client.capture_new_pages():
            self.devtools_client.execute(
                "Runtime", "evaluate",
                {
                    "expression": """
                        const form = document.createElement("form");
                        form.action = "/echo_request";
                        form.target = "_blank";
                        form.method = "POST";
                        const input = document.createElement("input");
                        input.name = "value";
                        input.value = "original body";
                        form.append(input);
                        document.body.append(form);
                        form.submit();
                    """,
                    "userGesture": True
                }
            )
            new_target = self.devtools_client.wait_for_new_target(previous_target_ids)
        self.devtools_client.switch_target(new_target.id)
        self._assert_dom_complete()
        response = self.devtools_client.execute_javascript("document.body.innerText")
        network_events = self.devtools_client.get_events("Network")
        echo_requests = [
            event["params"]
            for event in network_events
            if event["method"] == "Network.requestWillBeSent" and event["params"]["request"]["url"] == echo_url
        ]

        response_data = json.loads(response)
        count_response = get(count_url, timeout=5)
        count_response.raise_for_status()
        self.assertEqual(count_before + 1, count_response.json())
        self.assertEqual(
            {"method": "POST", "value": "original body", "referer": opener_url, "header": "configured"},
            response_data,
        )
        self.assertEqual(1, len(echo_requests))
        echo_request = echo_requests[0]
        self.assertEqual("POST", echo_request["request"]["method"])
        self.assertEqual(opener_url, echo_request["request"]["headers"]["Referer"])
        self.assertIn("Network.loadingFinished", [
            event["method"] for event in network_events
            if event["params"].get("requestId") == echo_request["requestId"]
        ])


class TestSwitchTabHeaded(SwitchTabTest, TestCase):
    headless = False


class TestSwitchTabHeadless(SwitchTabTest, TestCase):
    headless = True


def _cleanupHTML(html):
    return html.replace("\n", "").replace("  ", "")
