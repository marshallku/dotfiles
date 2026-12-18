import os
from pathlib import Path
import pty
import shutil
import subprocess
import tempfile
import time
import unittest

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

SCRIPT = Path(__file__).parents[1] / "unlock-keyring.py"
SERVICE_PATH = "/org/freedesktop/secrets"
SERVICE = "org.freedesktop.Secret.Service"
COLLECTION = "org.freedesktop.Secret.Collection"
INTERNAL = "org.gnome.keyring.InternalUnsupportedGuiltRiddenInterface"
LOGIN_PASSWORD = "login password"
DEFAULT_PASSWORD = "another password"


@unittest.skipUnless(shutil.which("gnome-keyring-daemon") and shutil.which("dbus-daemon"), "needs gnome-keyring and dbus")
class UnlockKeyringTests(unittest.TestCase):
    """Runs against a gnome-keyring of its own on a private bus, never the user's."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        address = f"unix:path={root}/bus"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(root), "XDG_DATA_HOME": str(root / "data"),
                    "XDG_RUNTIME_DIR": str(root), "DBUS_SESSION_BUS_ADDRESS": address}
        self.start("dbus-daemon", "--session", "--nofork", "--nopidfile", f"--address={address}")
        self.wait_for(lambda: (root / "bus").exists())
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        self.bus = Gio.DBusConnection.new_for_address_sync(address, flags, None, None)
        self.addCleanup(self.bus.close_sync, None)
        self.start("gnome-keyring-daemon", "--foreground", "--components=secrets")
        self.wait_for(self.has_secret_service)

        self.session = self.call(SERVICE_PATH, SERVICE, "OpenSession", "(sv)", "plain", GLib.Variant("s", ""))[1]
        self.login = self.create("login", LOGIN_PASSWORD)
        self.default = self.create("Other", DEFAULT_PASSWORD)
        self.call(SERVICE_PATH, SERVICE, "SetAlias", "(so)", "default", self.default)
        self.keep_default_password_in_login()
        self.call(SERVICE_PATH, SERVICE, "Lock", "(ao)", [self.login, self.default])
        self.assertEqual(self.locked(), (True, True))

    def start(self, *command):
        process = subprocess.Popen(command, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)

    def wait_for(self, ready):
        deadline = time.monotonic() + 10
        while not ready():
            self.assertLess(time.monotonic(), deadline, "the private keyring did not start")
            time.sleep(0.02)

    def has_secret_service(self):
        return self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                                  GLib.Variant("(s)", ("org.freedesktop.secrets",)), None, 0, 5000, None).unpack()[0]

    def call(self, path, interface, method, signature, *args):
        return self.bus.call_sync("org.freedesktop.secrets", path, interface, method, GLib.Variant(signature, args),
                                  None, 0, 5000, None).unpack()

    def secret(self, text):
        return (self.session, b"", text.encode(), "text/plain")

    def create(self, label, password):
        properties = {f"{COLLECTION}.Label": GLib.Variant("s", label)}
        return self.call(SERVICE_PATH, INTERNAL, "CreateWithMasterPassword", "(a{sv}(oayays))",
                         properties, self.secret(password))[0]

    def keep_default_password_in_login(self):
        properties = {
            "org.freedesktop.Secret.Item.Label": GLib.Variant("s", "Unlock password for: Other"),
            "org.freedesktop.Secret.Item.Attributes": GLib.Variant("a{ss}", {"keyring": "LOCAL:/keyrings/Other.keyring"}),
        }
        self.call(self.login, COLLECTION, "CreateItem", "(a{sv}(oayays)b)", properties, self.secret(DEFAULT_PASSWORD), True)

    def locked(self):
        return tuple(self.call(path, "org.freedesktop.DBus.Properties", "Get", "(ss)", COLLECTION, "Locked")[0]
                     for path in (self.login, self.default))

    def run_typing(self, password):
        terminal, child = pty.openpty()
        self.addCleanup(os.close, terminal)
        process = subprocess.Popen([str(SCRIPT), "--ask-password"], env=self.env, stdin=child, stdout=child, stderr=child,
                                   start_new_session=True)
        os.close(child)
        shown = b""
        while b"password: " not in shown:
            shown += os.read(terminal, 1024)
        os.write(terminal, password.encode() + b"\n")
        return process.wait(timeout=20)

    def test_screen_unlock_hook_leaves_a_locked_login_keyring_alone(self):
        result = subprocess.run([str(SCRIPT)], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        self.assertEqual((result.returncode, self.locked()), (1, (True, True)))

    def test_typed_password_unlocks_both_keyrings_only_when_right(self):
        self.assertEqual((self.run_typing("wrong"), self.locked()), (1, (True, True)))
        self.assertEqual((self.run_typing(LOGIN_PASSWORD), self.locked()), (0, (False, False)))

    def test_typed_password_is_asked_for_when_only_the_login_keyring_is_locked(self):
        self.run_typing(LOGIN_PASSWORD)
        self.call(SERVICE_PATH, SERVICE, "Lock", "(ao)", [self.login])
        self.assertEqual((self.run_typing(LOGIN_PASSWORD), self.locked()), (0, (False, False)))


if __name__ == "__main__":
    unittest.main()
