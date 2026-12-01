import QtQuick
import Quickshell
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model

// Bar widget for Verbatim, the local meeting recorder.
// State and CLI actions live in singleton Service.qml; this file only draws.
Panel {
  id: root

  moduleName: "contra.verbatim"
  ipcTarget: "contra.verbatim"
  manageIpc: false

  readonly property var service: bar?.shell?.serviceFor("contra.verbatim")
  readonly property var st: service && service.st ? service.st : Model.idle()
  readonly property real nowMs: service ? service.nowMs : Date.now()

  readonly property bool recording: st.state === "recording"
  readonly property bool processing: st.state === "processing"
  readonly property bool failed: st.state === "error"

  readonly property color popupFg: Commons.Color.popups.text
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property color redColor: bar ? bar.urgent : Color.urgent
  readonly property color stateColor: recording ? redColor
                                    : processing ? Commons.Color.accent
                                    : failed ? Model.AMBER
                                    : popupFg

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  function toggleRecording() { if (root.service) root.service.toggleRecording() }
  function startRecording(title) {
    if (!root.service) return
    root.service.startRecording(title)
  }
  function stopRecording() { if (root.service) root.service.stopRecording() }
  function openApp() {
    if (root.service) root.service.openApp()
    root.close()
  }

  onRecordingChanged: if (recording) titleField.text = ""

  onOpenedChanged: if (opened) {
    if (root.service) root.service.reload()
    if (!root.recording && !root.processing)
      Qt.callLater(function() { titleField.forceActiveFocus() })
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: Model.glyph(root.st)
    active: root.st.state !== "idle"
    activeColor: root.stateColor
    useActiveColor: true
    dimmed: root.st.state === "idle"
    labelText: !(root.bar && root.bar.vertical) ? Model.barLabel(root.st, root.nowMs) : ""
    slotSize: Style.bar.iconSlot
    fixedWidth: labelText !== "" ? Math.ceil(labelMetrics.advanceWidth) + Style.space(4) + slotSize : slotSize
    tooltipText: Model.tooltip(root.st, root.nowMs)
    onPressed: function(b) {
      if (b === Qt.RightButton) root.toggle()
      else if (b === Qt.MiddleButton) root.openApp()
      else root.toggleRecording()
    }
  }

  TextMetrics {
    id: labelMetrics
    font.family: root.fontFamily
    font.pixelSize: Style.bar.iconFont
    // Measure the widest form of the time so the bar does not jiggle.
    text: button.labelText.replace(/[0-9]/g, "0")
  }

  component PlainText: Text {
    textFormat: Text.PlainText
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(360))
    contentHeight: panel.fittedContentHeight(column.implicitHeight)

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      blocked: titleField.activeFocus
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Column {
        id: column
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        spacing: Style.space(10)

        Row {
          spacing: Style.space(8)
          PlainText {
            anchors.verticalCenter: parent.verticalCenter
            text: Model.glyph(root.st)
            color: root.stateColor
            font.family: root.fontFamily
            font.pixelSize: Style.font.title
          }
          PlainText {
            anchors.verticalCenter: parent.verticalCenter
            text: "Verbatim"
            color: root.popupFg
            font.family: root.fontFamily
            font.pixelSize: Style.font.title
            font.bold: true
          }
        }

        PlainText {
          width: parent.width
          text: Model.statusLine(root.st, root.nowMs)
          color: root.st.state === "idle" ? root.popupFg : root.stateColor
          wrapMode: Text.WordWrap
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
        }

        PlainText {
          width: parent.width
          visible: root.st.state !== "idle" && root.st.title !== ""
          text: root.st.title
          color: root.popupFg
          opacity: 0.7
          wrapMode: Text.WordWrap
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
        }

        PlainText {
          width: parent.width
          visible: root.failed && root.st.message !== ""
          text: root.st.message
          color: Model.AMBER
          wrapMode: Text.WordWrap
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
        }

        PlainText {
          width: parent.width
          visible: root.processing
          text: "You can start a new recording once this finishes."
          color: root.popupFg
          opacity: 0.6
          wrapMode: Text.WordWrap
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
        }

        PanelSeparator { foreground: root.popupFg }

        TextField {
          id: titleField
          width: parent.width
          visible: !root.recording && !root.processing
          foreground: root.popupFg
          placeholderText: "Meeting title (optional)"
          onAccepted: root.startRecording(text)
          Keys.onEscapePressed: root.close()
        }

        Button {
          width: parent.width
          visible: !root.processing
          text: root.recording ? "Stop recording" : "Start recording"
          iconText: root.recording ? Model.GLYPH_REC : Model.GLYPH_MIC
          bordered: true
          foreground: root.recording ? root.redColor : root.popupFg
          fontFamily: root.fontFamily
          fontSize: Style.font.title
          verticalPadding: Style.space(10)
          onClicked: root.recording ? root.stopRecording() : root.startRecording(titleField.text)
        }

        Button {
          width: parent.width
          text: "Open Verbatim"
          iconText: String.fromCodePoint(0xF03CC)
          bordered: true
          leftAlign: true
          foreground: root.popupFg
          fontFamily: root.fontFamily
          onClicked: root.openApp()
        }
      }
    }
  }
}
