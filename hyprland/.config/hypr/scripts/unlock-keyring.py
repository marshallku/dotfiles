#!/usr/bin/env python3
"""Unlock the default keyring with the password the login keyring keeps for it.

PAM unlocks only the login keyring, so this runs after a screen unlock. With --ask-password it
first unlocks a locked login keyring with a password typed in the terminal, for a machine reached
over SSH while its screen is locked. Exits 1 when the default keyring is still locked.
"""

import argparse
import getpass
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

BUS_NAME = "org.freedesktop.secrets"
SERVICE_PATH = "/org/freedesktop/secrets"
SERVICE = "org.freedesktop.Secret.Service"
COLLECTION = "org.freedesktop.Secret.Collection"
PROMPT = "org.freedesktop.Secret.Prompt"
# gnome-keyring's only call that takes a password without its graphical prompt.
MASTER_PASSWORD = "org.gnome.keyring.InternalUnsupportedGuiltRiddenInterface"
NO_OBJECT = "/"
CALL_TIMEOUT_MS = 5000
# session-control.sh holds the lock mutex while this runs, so a prompt must not outlast it.
PROMPT_TIMEOUT_S = 5


def call(bus, path, interface, method, args):
    return bus.call_sync(
        BUS_NAME, path, interface, method, args, None, Gio.DBusCallFlags.NONE, CALL_TIMEOUT_MS, None
    ).unpack()


def collection(bus, alias):
    return call(bus, SERVICE_PATH, SERVICE, "ReadAlias", GLib.Variant("(s)", (alias,)))[0]


def is_locked(bus, path):
    args = GLib.Variant("(ss)", (COLLECTION, "Locked"))
    return call(bus, path, "org.freedesktop.DBus.Properties", "Get", args)[0]


def run_prompt(bus, path):
    loop = GLib.MainLoop()
    bus.signal_subscribe(
        BUS_NAME, PROMPT, "Completed", path, None, Gio.DBusSignalFlags.NONE, lambda *_: loop.quit()
    )
    call(bus, path, PROMPT, "Prompt", GLib.Variant("(s)", ("",)))
    GLib.timeout_add_seconds(PROMPT_TIMEOUT_S, loop.quit)
    loop.run()


def unlock_with_typed_password(bus, path):
    if not sys.stdin.isatty():
        sys.exit("A password needs a terminal (over SSH: ssh -t)")
    password = getpass.getpass("Login keyring password: ").encode()
    session = call(bus, SERVICE_PATH, SERVICE, "OpenSession", GLib.Variant("(sv)", ("plain", GLib.Variant("s", ""))))[1]
    secret = (session, b"", password, "text/plain")
    call(bus, SERVICE_PATH, MASTER_PASSWORD, "UnlockWithMasterPassword", GLib.Variant("(o(oayays))", (path, secret)))


def main():
    parser = argparse.ArgumentParser(description="Unlock the default keyring through the login keyring.")
    parser.add_argument("--ask-password", action="store_true", help="ask for the login keyring's password if it is locked")
    options = parser.parse_args()

    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    login = collection(bus, "login")
    if options.ask_password and login != NO_OBJECT and is_locked(bus, login):
        unlock_with_typed_password(bus, login)

    default = collection(bus, "default")
    if default == NO_OBJECT or not is_locked(bus, default):
        return 0

    if login == NO_OBJECT or is_locked(bus, login):
        print("The login keyring is locked, so the default keyring stays locked", file=sys.stderr)
        return 1

    _, prompt = call(bus, SERVICE_PATH, SERVICE, "Unlock", GLib.Variant("(ao)", ([default],)))
    if prompt != NO_OBJECT:
        run_prompt(bus, prompt)
    if is_locked(bus, default):
        print("The login keyring has no working password for the default keyring", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GLib.Error as error:
        print(f"Secret Service call failed: {error.message}", file=sys.stderr)
        sys.exit(1)
