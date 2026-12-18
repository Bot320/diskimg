#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Ask the desktop's file chooser portal for a folder; print the result as one JSON line.

Run as the desktop USER (not root): xdg-desktop-portal refuses requests from processes it cannot
inspect ("Portal operation not allowed: Unable to open /proc/PID/root"), which includes a root
process in the user's session. DriveSanitizer's root GUI starts this script as the session user
(portal.py). On the rescue ISO the portal shows Nautilus' chooser, which lists every drive under
"Other Locations" and mounts it on a click (via gvfs / udisks as the live user).

Standalone on purpose (only GLib/Gio, no package imports): it runs as another user, outside the app.

    portal_pick.py [--check] [--title TEXT]
    -> {"path": "/run/media/live/STICK"} | {"cancelled": true} | {"error": "..."} | {"version": 4}
"""
import json
import secrets
import sys

PORTAL = "org.freedesktop.portal.Desktop"
OBJ = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.FileChooser"


def main(argv) -> dict:
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    title = "Choose a folder"
    if "--title" in argv:
        title = argv[argv.index("--title") + 1]
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    ver = bus.call_sync(PORTAL, OBJ, "org.freedesktop.DBus.Properties", "Get", GLib.Variant("(ss)", (IFACE, "version")),
                        GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 10000, None).unpack()[0]
    if "--check" in argv:
        return {"version": int(ver)}
    if int(ver) < 3:
        return {"error": f"the file chooser portal is too old (version {ver}) to pick folders"}
    token = "ds" + secrets.token_hex(6)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    handle = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    loop = GLib.MainLoop()
    result: dict = {}

    def on_response(_conn, _sender, _path, _iface, _signal, params):
        code, res = params.unpack()
        if code == 0:
            uris = res.get("uris") or []
            path = Gio.File.new_for_uri(uris[0]).get_path() if uris else None
            result.update({"path": path} if path else {"error": f"not a local folder: {uris[:1]}"})
        elif code == 1:
            result["cancelled"] = True
        else:
            result["error"] = "the file chooser failed"
        loop.quit()

    # subscribe BEFORE the request, on the predictable request path, so no answer can be missed
    bus.signal_subscribe(PORTAL, "org.freedesktop.portal.Request", "Response", handle, None,
                         Gio.DBusSignalFlags.NONE, on_response)
    opts = {"handle_token": GLib.Variant("s", token), "directory": GLib.Variant("b", True),
            "modal": GLib.Variant("b", True), "accept_label": GLib.Variant("s", "Save here")}
    bus.call_sync(PORTAL, OBJ, IFACE, "OpenFile", GLib.Variant("(ssa{sv})", ("", title, opts)),
                  GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, -1, None)
    loop.run()
    return result


if __name__ == "__main__":
    try:
        out = main(sys.argv[1:])
    except Exception as e:                  # noqa: BLE001 - no bus, no portal, refused ...
        out = {"error": str(e)}
    print(json.dumps(out), flush=True)
