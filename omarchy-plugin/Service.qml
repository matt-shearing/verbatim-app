import QtQuick
import Quickshell
import qs.Commons as Commons
import "Model.js" as Model

// Singleton owner of Verbatim state and CLI actions.
Item {
  id: root

  property var shell: null
  property var manifest: null
  property var pluginRegistry: null

  readonly property string statePath: Quickshell.env("HOME") + "/.local/share/verbatim/state.json"
  property var st: Model.idle()
  property string _lastRaw: ""
  property real nowMs: Date.now()
  // Set after a start/stop request so a double click does not undo it.
  property bool pending: false

  readonly property bool recording: st.state === "recording"
  readonly property bool processing: st.state === "processing"
  readonly property bool failed: st.state === "error"

  function _applyText(raw) {
    var text = String(raw || "")
    if (text === root._lastRaw) return
    root._lastRaw = text
    root.st = Model.parse(text)
    root.pending = false
    root.nowMs = Date.now()
  }

  function reload() {
    stateFile.reread()
    root._applyText(stateFile.text)
  }

  function run(args) {
    Quickshell.execDetached(Model.verbatimCommand(args))
  }

  function markPending() {
    root.pending = true
    pendingTimer.restart()
  }

  function toggleRecording() {
    if (root.pending) return
    if (root.processing) {
      openApp()
      return
    }
    markPending()
    run(["toggle", "--no-open"])
  }

  function startRecording(title) {
    if (root.pending || root.recording || root.processing) return
    var t = String(title || "").trim()
    markPending()
    run(t !== "" ? ["start", "--", t] : ["start"])
  }

  function stopRecording() {
    if (root.pending || !root.recording) return
    markPending()
    run(["stop", "--no-open"])
  }

  function openApp() {
    run(["app"])
  }

  Commons.WatchedFile {
    id: stateFile
    path: root.statePath
    onTextChanged: root._applyText(text)
  }

  Timer {
    interval: 1000
    running: root.recording
    repeat: true
    triggeredOnStart: true
    onTriggered: root.nowMs = Date.now()
  }

  Timer {
    id: pendingTimer
    interval: 4000
    onTriggered: root.pending = false
  }

  Component.onCompleted: root._applyText(stateFile.text)
}
