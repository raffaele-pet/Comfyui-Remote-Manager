"""ComfyUI access links. Run from the repository root: python -m unittest discover tests

SSH, DNS and the clock are simulated; nothing contacts a PC Server.
"""
import http.server
import io
import queue
import socket
import sys
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import comfyui_remote_manager as crm  # noqa: E402

HOST = "100.64.0.9"
DIRECT = f"http://{HOST}:8188"
PUBLIC = "https://example-1.trycloudflare.com"


class Clock:
    """Virtual clock: waiting advances time without sleeping."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    time = monotonic

    def sleep(self, seconds):
        self.now += seconds


class ClockEvent(threading.Event):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def wait(self, timeout=None):
        if not self.is_set():
            self.clock.sleep(timeout or 0)
        return self.is_set()


class Channel:
    exited = False

    def exit_status_ready(self):
        return self.exited


class Response(io.BytesIO):
    status = 200


class LinkTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        app = self.app = crm.ComfyRemoteManager.__new__(crm.ComfyRemoteManager)
        app.ui_queue = queue.Queue()
        app.start_cancel_event = ClockEvent(self.clock)
        app.stop_in_progress_event = threading.Event()
        app.pending_cloudflare_url = ""
        app.pending_cloudflare_detected_at = 0.0
        app.cloudflared_channel = None
        app.cloudflared_exe = "cloudflared"
        app.connected_host = HOST
        app.remote_cloudflared_count = lambda: 0
        app.remote_is_comfy_running = lambda: True
        app.start_long_running_command = self.start_tunnel
        app.stop_cloudflared_only = self.kill_tunnel

        self.tunnels = []
        self.kills = 0
        self.dns_delay = 0
        self.on_tunnel = lambda channel: None
        self.direct_reachable = True

        for target, name, value in (
            (crm, "time", self.clock),
            (crm.urllib.request, "urlopen", self.urlopen),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def start_tunnel(self, *_args, **_kwargs):
        channel = Channel()
        self.tunnels.append(self.clock.now)
        self.app.cloudflared_channel = channel
        self.app.pending_cloudflare_url = f"https://example-{len(self.tunnels)}.trycloudflare.com"
        self.app.pending_cloudflare_detected_at = self.clock.now
        self.on_tunnel(channel)
        return channel

    def kill_tunnel(self):
        self.kills += 1
        self.app.cloudflared_channel = None
        return True

    def urlopen(self, request, timeout=None):
        url = getattr(request, "full_url", request)
        if url.startswith(DIRECT):
            if not self.direct_reachable:
                raise urllib.error.URLError("refused")
        elif self.clock.now - self.tunnels[-1] < self.dns_delay:
            raise urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))
        return Response(b"ok")

    def events(self):
        items = []
        while not self.app.ui_queue.empty():
            items.append(self.app.ui_queue.get_nowait())
        return items

    @staticmethod
    def values(events, kind):
        return [args[0] for name, args in events if name == kind]


class CloudflareWaitTests(LinkTestCase):
    def test_slow_dns_keeps_the_same_tunnel(self):
        self.dns_delay = 7 * 60
        self.assertTrue(self.app.start_verified_cloudflare())
        self.assertEqual((len(self.tunnels), self.kills), (1, 0))

    def test_tunnel_that_never_resolves_is_closed_once(self):
        self.dns_delay = 10 ** 9
        self.assertFalse(self.app.start_verified_cloudflare())
        self.assertEqual((len(self.tunnels), self.kills), (1, 1))

    def test_tunnel_that_exits_is_restarted(self):
        def first_one_exits(channel):
            channel.exited = len(self.tunnels) == 1

        self.on_tunnel = first_one_exits
        self.assertTrue(self.app.start_verified_cloudflare())
        self.assertEqual(len(self.tunnels), 2)

    def test_new_start_does_not_revive_a_cancelled_wait(self):
        cancelled = self.app.start_cancel_event

        def stop_then_start_again(_channel):
            cancelled.set()
            self.app.start_cancel_event = ClockEvent(self.clock)

        self.on_tunnel = stop_then_start_again
        self.assertFalse(self.app.start_verified_cloudflare(cancelled))
        self.assertEqual((len(self.tunnels), self.kills), (1, 0))


class DirectLinkTests(LinkTestCase):
    def start(self):
        before = set(threading.enumerate())
        self.app._start_thread()
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
        return self.events()

    def test_direct_link_is_kept_when_the_public_link_is_ready(self):
        events = self.start()
        self.assertEqual(self.values(events, "link"), [DIRECT])
        self.assertEqual(self.values(events, "public_link"), [PUBLIC])

    def test_public_link_is_used_when_direct_access_is_blocked(self):
        self.direct_reachable = False
        self.assertEqual(self.values(self.start(), "link"), [PUBLIC])

    def test_interface_is_released_while_cloudflare_is_pending(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.app.start_verified_cloudflare = lambda *_args: release.wait(5)
        worker = threading.Thread(target=self.app._start_thread, daemon=True)
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive(), "startup is blocked by the Cloudflare check")
        self.assertEqual(self.values(self.events(), "busy"), [False])

    def test_connecting_to_a_running_server_shows_the_direct_link(self):
        self.app._check_status_thread()
        self.assertEqual(self.values(self.events(), "link"), [DIRECT])

    def test_ipv6_host_is_bracketed(self):
        self.app.connected_host = "fd7a:115c:a1e0::9"
        self.assertEqual(self.app.direct_comfy_url(), "http://[fd7a:115c:a1e0::9]:8188")


class DirectCheckTests(unittest.TestCase):
    def test_direct_check_uses_the_comfyui_endpoint(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/system_stats" else 404)
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        app = crm.ComfyRemoteManager.__new__(crm.ComfyRemoteManager)
        app.ui_queue = queue.Queue()
        app.connected_host = "127.0.0.1"
        with mock.patch.object(crm, "COMFY_PORT", server.server_port):
            self.assertTrue(app.publish_direct_link())


class LinkPanelTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(crm, "CONNECTION_PROFILE_PATH", Path(__file__).with_name("no-profile.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = crm.Tk()
        self.addCleanup(self.close_window)
        self.root.geometry("1220x720+-3000+0")
        self.app = crm.ComfyRemoteManager(self.root)
        self.root.geometry("1220x720+-3000+0")

    def close_window(self):
        for job in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(job)
        self.root.destroy()

    def show(self, kind, value):
        self.app.enqueue(kind, value)
        self.app.process_ui_queue()
        self.root.update()

    def test_public_link_button_follows_the_public_link(self):
        button = self.app.btn_copy_public_link
        self.assertEqual(str(button["state"]), "disabled")
        self.show("link", DIRECT)
        self.show("public_link", PUBLIC)
        self.assertEqual((self.app.current_link, str(button["state"])), (DIRECT, "normal"))
        self.show("link", "")
        self.assertEqual(str(button["state"]), "disabled")

    def test_long_link_does_not_push_the_buttons_out(self):
        self.show("link", "https://" + "long-tunnel-name-" * 4 + ".trycloudflare.com")
        row_width = self.app.btn_copy_link.master.winfo_width()
        for button in (self.app.btn_open_link, self.app.btn_copy_link, self.app.btn_copy_public_link):
            self.assertTrue(button.winfo_ismapped())
            self.assertLessEqual(button.winfo_x() + button.winfo_reqwidth(), row_width)


if __name__ == "__main__":
    unittest.main()
