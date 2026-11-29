"""tuya-light: command-line front end, also the widget's backend.

Every command that touches a bulb prints the bulb's state afterwards, as
one line of JSON with --json, so a caller never needs a second round-trip.
"""

from __future__ import annotations

import argparse
import json
import math
import sys

from . import __version__, backend, config, shared
from . import scenes as scene_store
from .light import LightError, State

NAMED_COLOURS = {
    "red": 0, "orange": 30, "yellow": 55, "green": 120, "cyan": 180,
    "blue": 230, "purple": 275, "pink": 320,
}


def _number(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"not a usable number: {text!r}")
    return value


def _arg_number(text: str) -> float:
    try:
        return _number(text)
    except argparse.ArgumentTypeError as err:
        raise SystemExit(f"tuya-light: {err}") from None


def _hex_to_hsv(text: str) -> tuple[float, float, float]:
    import colorsys

    t = text.lstrip("#")
    if len(t) != 6:
        raise ValueError
    r, g, b = (int(t[i : i + 2], 16) / 255 for i in (0, 2, 4))
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    return h * 360, s * 100, v * 100


def _parse_colour(text: str) -> tuple[float, float, float]:
    if text in NAMED_COLOURS:
        return NAMED_COLOURS[text], 100, 100
    try:
        return _hex_to_hsv(text)
    except ValueError:
        raise SystemExit(f"tuya-light: not a colour: {text!r} (a name or #rrggbb)") from None


def _print_state(state: State, as_json: bool) -> None:
    if as_json:
        print(json.dumps(state.to_json()))
        return
    if not state.online:
        print(f"{state.name}: offline ({state.error})")
        return
    if not state.on:
        print(f"{state.name}: off")
    elif state.mode == "colour":
        print(f"{state.name}: on, colour hue {state.hue}° sat {state.saturation}% "
              f"value {state.value}%")
    else:
        print(f"{state.name}: on, white {state.brightness}% temperature {state.temperature}%")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tuya-light", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-d", "--device", help="device id or name (default: the first one)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--transport", choices=config.TRANSPORTS,
                   help="reach the lights over the local network or through the Tuya cloud "
                        "(default: per device, else TUYA_LIGHT_TRANSPORT, else local)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="fetch local keys from the Tuya cloud (once)")
    s.add_argument("--region", choices=sorted(config_regions()),
                   help="data center of your app account (default: TUYA_REGION, else eu)")
    s.add_argument("--device-id", help="id of any one device on the account")
    s.add_argument("--all", action="store_true", help="keep non-light devices too")
    s.add_argument("--cloud", action="store_true",
                   help="set the lights up for the cloud transport (a server away from them)")

    sub.add_parser("mcp", help="run the MCP server on stdio (for AI assistants)")

    sv = sub.add_parser("serve", help="serve the phone page from this computer (HTTP)",
                        description="Serve the phone page. Without an option, runs the server.")
    sv.add_argument("--host", default="0.0.0.0",
                    help="address to listen on (default: all; 127.0.0.1 for this computer only)")
    sv.add_argument("--port", type=int, default=8892, help="port (default 8892)")
    sv.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="also answer to this host name, e.g. pc.lan (repeatable)")
    sv.add_argument("--trust-proxy", action="store_true",
                    help="behind a reverse proxy: believe its X-Forwarded-Host/Proto/For "
                         "headers (only if nothing else can reach the port)")
    sv.add_argument("--cloud-poll", type=int, default=30, metavar="SECONDS",
                    help="how often an open page asks a cloud light for its state "
                         "(default 30, at least 10)")
    once = sv.add_mutually_exclusive_group()
    once.add_argument("--pair", action="store_true",
                      help="print the link (and QR code) that pairs a phone, then exit")
    once.add_argument("--rotate-key", action="store_true",
                      help="make a new key; every paired phone has to pair again")
    once.add_argument("--install-service", action="store_true",
                      help="run the server at login as a systemd user service")
    once.add_argument("--remove-service", action="store_true",
                      help="stop the service and remove it")
    sv.add_argument("--url", help="with --pair: the address the phone uses, "
                                  "e.g. https://pc.example.ts.net")
    dm = sub.add_parser("daemon", help="keep the bulbs' connections open so the widget answers "
                                       "at once (runs in the background)",
                        description="Run the widget helper. Without an option, runs it.")
    dm.add_argument("--port", type=int, default=0,
                    help="port on 127.0.0.1 (default: one the system picks)")
    donce = dm.add_mutually_exclusive_group()
    donce.add_argument("--install-service", action="store_true",
                       help="run it at login as a systemd user service")
    donce.add_argument("--remove-service", action="store_true",
                       help="stop the service and remove it")
    sub.add_parser("devices", help="list configured devices")
    ls = sub.add_parser("scenes", help="list scenes")
    ls.add_argument("--all", action="store_true", help="include hidden ones")
    sub.add_parser("state", help="show the current state")
    sub.add_parser("on")
    sub.add_parser("off")
    sub.add_parser("toggle")

    c = sub.add_parser("colour", aliases=["color"], help="a name, #rrggbb, or H S V")
    c.add_argument("spec", nargs="+")

    w = sub.add_parser("white", help="white light: brightness and temperature, 0-100")
    w.add_argument("brightness", type=_number)
    w.add_argument("temperature", type=_number, nargs="?", default=None,
                   help="0 warm .. 100 cool (default: keep)")

    b = sub.add_parser("brightness", help="0-100, keeps the current mode and colour")
    b.add_argument("percent", type=_number)

    t = sub.add_parser("temperature", help="0 warm .. 100 cool, switches to white")
    t.add_argument("percent", type=_number)

    sc = sub.add_parser("scene", help="apply a scene (see `scenes`)")
    sc.add_argument("name")

    ss = sub.add_parser("scene-save", help="create or overwrite a scene")
    ss.add_argument("label", help="the name people see, e.g. 'Reading nook'")
    ss.add_argument("--name", help="key to use (default: made from the label)")
    kind = ss.add_mutually_exclusive_group(required=True)
    kind.add_argument("--colour", "--color", dest="colour", metavar="SPEC",
                      help="a colour name, #rrggbb, or 'H S' (hue saturation)")
    kind.add_argument("--white", type=_number, metavar="TEMPERATURE",
                      help="white light, 0 warm .. 100 cool")
    kind.add_argument("--current", action="store_true",
                      help="whatever the light shows right now")
    ss.add_argument("--brightness", type=_number, default=None, help="0-100 (default 100)")

    for cmd, text in (("scene-remove", "delete your scene, or hide a built-in one"),
                      ("scene-hide", "hide a scene from lists and the widget"),
                      ("scene-show", "show a hidden scene again")):
        x = sub.add_parser(cmd, help=text)
        x.add_argument("name")
    sr = sub.add_parser("scene-reset", help="restore built-in scenes to their original form")
    sr.add_argument("name", nargs="?", help="one scene (default: all built-ins)")

    sub.add_parser("favourites", aliases=["favorites"], help="list the favourite colours")
    fs = sub.add_parser("favourites-set", aliases=["favorites-set"],
                        help="replace the favourite colours (none given: no favourites)")
    fs.add_argument("colours", nargs="*", metavar="COLOUR", help="a colour name or #rrggbb")
    fs.add_argument("--if-unset", action="store_true",
                    help="only if no favourites were ever chosen (used by the widget once)")

    rn = sub.add_parser("rename", help="give a device a display name (none given: its own name)")
    rn.add_argument("target", metavar="DEVICE", help="device id or current name")
    rn.add_argument("new_name", nargs="?", metavar="NAME")

    ln = sub.add_parser("link", help="share scenes, favourites and names with the install "
                                     "that runs `tuya-light serve`",
                        description="Link this install to another one that runs `tuya-light "
                                    "serve`. Give the pairing link `tuya-light serve --pair` "
                                    "prints there. Scenes, favourite colours and device names "
                                    "then stay the same on both; when both changed the same "
                                    "thing, the later edit wins.")
    ln.add_argument("url", metavar="PAIRING-LINK")
    ln.add_argument("--header", action="append", default=[], metavar="'NAME: VALUE'",
                    help="send this header too, e.g. a Cloudflare Access service token "
                         "(CF-Access-Client-Id, CF-Access-Client-Secret); kept 0600")
    ln.add_argument("--replace-local", action="store_true",
                    help="drop this install's own scenes, favourites and names, take the other's")
    sub.add_parser("unlink", help="stop syncing (keeps the current settings)")
    sy = sub.add_parser("sync", help="sync shared settings with the linked install now")
    sy.add_argument("--status", action="store_true", help="only show the link's state")
    return p


def _print_scene(scene, as_json: bool) -> None:
    print(json.dumps(scene.to_json(), ensure_ascii=False) if as_json else
          f"{scene.name}: {scene.label}")


def _edit_scenes(args: argparse.Namespace) -> int:
    if args.cmd == "scene-save":
        bright = 100 if args.brightness is None else args.brightness
        if args.colour is not None:
            parts = args.colour.split()
            if len(parts) == 2:
                hue, sat = (_arg_number(x) for x in parts)
            else:
                hue, sat, _ = _parse_colour(args.colour)
            saved = scene_store.save(args.label, "colour", name=args.name, hue=hue,
                                     saturation=sat, brightness=bright)
        else:
            saved = scene_store.save(args.label, "white", name=args.name,
                                     temperature=args.white, brightness=bright)
        _print_scene(saved, args.json)
    elif args.cmd == "scene-remove":
        what = scene_store.remove(args.name)
        print(json.dumps({"name": args.name, "result": what}) if args.json else f"{args.name}: {what}")
    elif args.cmd in ("scene-hide", "scene-show"):
        _print_scene(scene_store.set_hidden(args.name, args.cmd == "scene-hide"), args.json)
    elif args.cmd == "scene-reset":
        scene_store.reset(args.name)
        print(json.dumps({"reset": args.name or "all"}) if args.json else "reset")
    return 0


def _shared(args: argparse.Namespace) -> int:
    as_json = args.json
    if args.cmd == "link":
        try:
            result = shared.link(args.url, shared.parse_headers(args.header), args.replace_local)
        except shared.SyncError as err:
            raise config.ConfigError(f"could not link: {err}") from None
        print(json.dumps(result) if as_json else
              f"Linked to {result['server']}: sent {result['pushed']} change(s), "
              f"{result['pulled']} came back. Scenes, favourite colours and device names now "
              "stay in step; `tuya-light unlink` stops it.")
        return 0
    if args.cmd == "unlink":
        gone = shared.unlink()
        print(json.dumps({"unlinked": gone}) if as_json else
              ("Unlinked; the settings stay as they are." if gone else "Not linked."))
        return 0
    if args.cmd == "sync":
        if args.status:
            print(json.dumps(shared.status()))
            return 0
        try:
            result = shared.sync()
        except shared.SyncError as err:
            print(json.dumps({"error": str(err)}) if as_json else f"tuya-light: {err}",
                  file=sys.stdout if as_json else sys.stderr)
            return 2
        print(json.dumps(result) if as_json else
              f"Synced with {result['server']}: sent {result['pushed']}, "
              f"{result['pulled']} came back.")
        return 0
    if args.cmd in ("favourites", "favorites"):
        shared.maybe_sync(quiet=as_json)
        found = shared.favourites()
        print(json.dumps(found) if as_json else "\n".join(found or []) or "(none)")
        return 0
    if args.cmd in ("favourites-set", "favorites-set"):
        colours = []
        for spec in args.colours:
            if spec.lower() in NAMED_COLOURS:
                import colorsys

                r, g, b = colorsys.hsv_to_rgb(NAMED_COLOURS[spec.lower()] / 360, 1, 1)
                spec = "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))
            colours.append(spec)
        found = shared.set_favourites(colours, if_unset=args.if_unset)
        shared.maybe_sync(force=True, quiet=as_json)
        print(json.dumps(found) if as_json else "\n".join(found or []) or "(none)")
        return 0
    # rename
    device = config.pick(config.load(), args.target)
    shared.set_device_name(device.id, args.new_name)
    shared.maybe_sync(force=True, quiet=as_json)
    renamed = config.pick(config.load(), device.id)
    print(json.dumps({"id": renamed.id, "name": renamed.name}) if as_json else
          f"{renamed.id}: {renamed.name}")
    return 0


def config_regions():
    from .cloud import REGIONS

    return REGIONS


def run(args: argparse.Namespace) -> int:
    if args.cmd == "setup":
        from .setup import run as setup_run

        return setup_run(args.region, args.all, args.device_id, args.cloud)

    if args.cmd == "mcp":
        from .mcp_server import run as mcp_run

        return mcp_run()

    if args.cmd == "serve":
        from .web import main as web_main

        return web_main(args)

    if args.cmd == "daemon":
        from .daemon import main as daemon_main

        return daemon_main(args)

    if args.cmd in ("link", "unlink", "sync", "favourites", "favorites", "favourites-set",
                    "favorites-set", "rename"):
        return _shared(args)

    if args.cmd in ("scenes", "scene", "devices"):
        shared.maybe_sync(quiet=args.json)

    if args.cmd == "scenes":
        rows = [sc.to_json() for sc in scene_store.load(include_hidden=args.all)]
        print(json.dumps(rows, ensure_ascii=False) if args.json else
              "\n".join(f"{r['name']}\t{r['label']}{'  (hidden)' if r['hidden'] else ''}"
                        for r in rows))
        return 0

    if args.cmd in ("scene-remove", "scene-hide", "scene-show", "scene-reset") or (
        args.cmd == "scene-save" and not args.current
    ):
        code = _edit_scenes(args)
        shared.maybe_sync(force=True, quiet=args.json)  # send the change on
        return code

    devices = config.load()
    if args.cmd == "devices":
        rows = [{"id": d.id, "name": d.name, "ip": d.ip} for d in devices]
        print(json.dumps(rows) if args.json else
              "\n".join(f"{d.name}\t{d.id}\t{d.ip or '-'}" for d in devices))
        return 0

    light = backend.open_light(config.pick(devices, args.device))
    try:
        if args.cmd == "on":
            light.power(True)
        elif args.cmd == "off":
            light.power(False)
        elif args.cmd == "toggle":
            light.toggle()
        elif args.cmd in ("colour", "color"):
            if len(args.spec) == 3:
                light.colour(*(_arg_number(x) for x in args.spec))
            elif len(args.spec) == 1:
                light.colour(*_parse_colour(args.spec[0]))
            else:
                raise SystemExit("tuya-light: colour takes a name, #rrggbb, or H S V")
        elif args.cmd == "white":
            temp = args.temperature
            if temp is None:
                temp = light.state().temperature
            light.white(args.brightness, temp)
        elif args.cmd == "brightness":
            light.brightness(args.percent)
        elif args.cmd == "temperature":
            light.temperature(args.percent)
        elif args.cmd == "scene":
            light.scene(args.name)
        elif args.cmd == "scene-save":  # --current: capture the light as it is
            now = light.state()
            if not now.online:
                raise LightError(now.error or "the light did not answer")
            bright = args.brightness
            if now.mode == "colour":
                saved = scene_store.save(args.label, "colour", name=args.name, hue=now.hue,
                                         saturation=now.saturation,
                                         brightness=bright if bright is not None else now.value)
            else:
                saved = scene_store.save(args.label, "white", name=args.name,
                                         temperature=now.temperature,
                                         brightness=bright if bright is not None else now.brightness)
            _print_scene(saved, args.json)
            shared.maybe_sync(force=True, quiet=args.json)
            return 0
        state = light.state()
    except LightError as err:
        state = State(id=light.device.id, name=light.device.name, online=False, error=str(err))
    finally:
        light.close()

    _print_state(state, args.json)
    return 0 if state.online else 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    backend.override = args.transport
    try:
        return run(args)
    except config.ConfigError as err:
        if args.json:
            print(json.dumps({"online": False, "error": str(err), "config": True}))
        else:
            print(f"tuya-light: {err}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
