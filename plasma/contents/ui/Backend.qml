/*
    SPDX-FileCopyrightText: 2026 Yakup Emre Yerli
    SPDX-License-Identifier: GPL-2.0-or-later
*/

// Runs the `tuya-light` command-line backend and keeps the last known state.
// Light commands go one at a time: while one runs, newer ones replace each
// other, so dragging a slider sends the first and the last value, not every
// step. Scene edits and lists run alongside, each with its own callback.
//
// When `tuya-light daemon` runs, commands go to it over 127.0.0.1 instead: it
// keeps the bulb's connection open, so a click is one round trip rather than
// starting Python and a new encrypted session. Its address and token are in
// $XDG_RUNTIME_DIR/tuya-light/daemon.json; without it, the command runs as before.

import QtQuick
import org.kde.plasma.plasma5support as P5Support

Item {
    id: backend

    property string command: "tuya-light"
    property string device: ""

    property var light: ({})
    property var devices: []
    property var scenes: []        // visible scenes, as `tuya-light scenes --json`
    property var allScenes: []     // including hidden ones
    // Favourite colours shared through the backend (and with linked installs);
    // null while unknown or when none were ever chosen.
    property var favourites: null
    property bool favouritesKnown: false
    property bool busy: false
    property bool loaded: false
    property bool needsSetup: false
    property bool missingBackend: false
    property string error: ""

    readonly property bool online: loaded && light.online === true
    // False while the answer in `light` is already outdated: a newer command
    // was queued behind it. Controls should not snap back to such a state.
    property bool latest: true

    property string _pending: ""
    property var _jobs: ({})
    // {url, token} of a running daemon, or null; only for the default command,
    // since a custom one may reach a bulb this computer's daemon does not.
    property var _daemon: null
    property real _daemonLooked: 0
    readonly property bool _daemonUsable: command === "tuya-light"

    function quote(s) {
        return "'" + String(s).replace(/'/g, "'\\''") + "'"
    }

    function _base() {
        let c = "--json"
        if (device.length > 0) {
            c += " -d " + quote(device)
        }
        return c
    }

    // A light command; its answer becomes the new `light`.
    function send(args) {
        const cmd = _base() + " " + args
        if (busy) {
            _pending = cmd
            return
        }
        _run(cmd, { kind: "state" })
    }

    // Look for a running daemon (cheap: one small file), at most every few seconds.
    function _findDaemon() {
        if (!_daemonUsable || Date.now() - _daemonLooked < 5000) {
            return
        }
        _daemonLooked = Date.now()
        const src = "test -n \"$XDG_RUNTIME_DIR\" && cat \"$XDG_RUNTIME_DIR/tuya-light/daemon.json\" #"
                  + Date.now() + Math.random().toString(36).slice(2, 6)
        _jobs[src] = { kind: "daemon" }
        exec.connectSource(src)
    }

    Component.onCompleted: _findDaemon()

    function refresh() {
        if (!busy) {
            send("state")
        }
    }

    function listDevices() {
        _run("--json devices", { kind: "devices" })
    }

    function listScenes() {
        _run("--json scenes --all", { kind: "scenes" })
    }

    function listFavourites() {
        _run("--json favourites", { kind: "favourites" })
    }

    // ifUnset: only when none were ever chosen (handing over the widget's own list).
    function setFavourites(colours, ifUnset) {
        const args = (ifUnset ? " --if-unset" : "") + colours.map(c => " " + quote(c)).join("")
        _run("--json favourites-set" + args, { kind: "favourites" })
    }

    // Anything else (scene edits): callback(ok, parsedJson, stderr).
    function call(args, callback) {
        _run(_base() + " " + args, { kind: "call", callback: callback })
    }

    // `args` are the command's arguments, already quoted for the shell.
    function _run(args, job) {
        if (job.kind === "state") {
            busy = true
        }
        if (_daemon && _daemonUsable) {
            _viaDaemon(args, job)
            return
        }
        if (_daemonUsable) {
            _findDaemon()
        }
        _exec(args, job)
    }

    function _exec(args, job) {
        // A unique shell comment makes every call a new source, so an
        // identical command issued twice still runs twice.
        const src = command + " " + args + " #" + Date.now() + Math.random().toString(36).slice(2, 6)
        _jobs[src] = job
        exec.connectSource(src)
    }

    // Commands that may safely run a second time when it is unclear whether
    // the daemon already ran them; a toggle is not one of them.
    function _repeatable(args) {
        return !/(^| )toggle$/.test(args)
    }

    function _viaDaemon(args, job) {
        const daemon = _daemon
        const xhr = new XMLHttpRequest()
        // No answer in time (the daemon hung): give up on it, as if it had failed.
        const deadline = Qt.createQmlObject("import QtQuick; Timer { interval: 10000; running: true }",
                                            backend, "daemonDeadline")
        let done = false
        deadline.triggered.connect(() => xhr.abort())
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE || done) {
                return
            }
            done = true
            deadline.destroy()
            let answer = null
            try {
                answer = xhr.status === 200 ? JSON.parse(xhr.responseText) : null
            } catch (e) {
                answer = null
            }
            if (!answer) {
                // Stopped, restarted (new address) or hung: run this one as a
                // command and look for the daemon again. The daemon may have
                // run it already, so a toggle only reads the state instead.
                if (backend._daemon === daemon) {
                    backend._daemon = null
                    backend._daemonLooked = 0
                }
                backend._exec(backend._repeatable(args) ? args : backend._base() + " state", job)
                return
            }
            backend._finish(job, { "exit code": answer.code, "stdout": answer.stdout,
                                   "stderr": answer.stderr })
        }
        xhr.open("POST", daemon.url + "/run")
        xhr.setRequestHeader("Authorization", "Bearer " + daemon.token)
        xhr.setRequestHeader("Content-Type", "application/json")
        xhr.send(JSON.stringify({ args: args }))
    }

    function _parse(out) {
        try {
            return out.length ? JSON.parse(out.split("\n").pop()) : null
        } catch (e) {
            return null
        }
    }

    function _finish(job, data) {
        const code = data["exit code"]
        const out = String(data["stdout"] || "").trim()
        const err = String(data["stderr"] || "").trim()
        const parsed = _parse(out)
        if (code === 127) {
            missingBackend = true
        }

        if (job.kind === "daemon") {
            const info = code === 0 && _daemonUsable ? _parse(out) : null
            _daemon = info && info.url && info.token ? { url: info.url, token: info.token } : null
            return
        }
        if (job.kind === "devices") {
            devices = Array.isArray(parsed) ? parsed : []
            return
        }
        if (job.kind === "favourites") {
            if (code === 0) {
                favourites = Array.isArray(parsed) ? parsed : null
                favouritesKnown = true
            }
            return
        }
        if (job.kind === "scenes") {
            if (Array.isArray(parsed)) {
                allScenes = parsed
                scenes = parsed.filter(s => !s.hidden)
            }
            return
        }
        if (job.kind === "call") {
            if (job.callback) {
                job.callback(code === 0, parsed, err)
            }
            return
        }

        busy = false
        if (missingBackend) {
            error = i18n("The tuya-light command was not found.")
        } else if (parsed && parsed.config) {
            needsSetup = true
            error = parsed.error || ""
        } else if (parsed) {
            needsSetup = false
            missingBackend = false
            latest = _pending.length === 0
            light = parsed
            loaded = true
            error = parsed.online ? "" : (parsed.error || i18n("The light did not answer."))
        } else {
            error = err || i18n("Unexpected answer from tuya-light.")
        }

        if (_pending.length > 0) {
            const next = _pending
            _pending = ""
            _run(next, { kind: "state" })
        }
    }

    P5Support.DataSource {
        id: exec
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            const job = backend._jobs[source] || { kind: "call" }
            delete backend._jobs[source]
            exec.disconnectSource(source)
            backend._finish(job, data)
        }
    }
}
