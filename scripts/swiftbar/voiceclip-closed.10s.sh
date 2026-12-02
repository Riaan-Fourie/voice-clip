#!/bin/bash
# <xbar.title>VoiceClip closed</xbar.title>
# <xbar.desc>Shows only while VoiceClip is closed on purpose. One click opens it again.</xbar.desc>
# <xbar.author>Jarvis #1107</xbar.author>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>true</swiftbar.hideSwiftBar>
#
# SwiftBar plugin. While VoiceClip runs, its own icon is in the menu bar and this
# prints nothing, which SwiftBar shows as no item at all. While VoiceClip is closed
# on purpose (`voiceclip status` says closed), it prints one title line. That line
# has an action and no dropdown, so in SwiftBar 2.1.1 a left click runs the action
# (`voiceclip on`) instead of opening a menu. refresh=true reruns this plugin after
# the click, so the item goes away.
#
# Installed by scripts/install-control.sh. Reads local state only, every 10s.

VC="${VOICECLIP_CMD:-$HOME/.local/bin/voiceclip}"
[ -x "$VC" ] || exit 0
[ "$("$VC" status 2>/dev/null)" = "closed" ] || exit 0
echo "off | sfimage=mic.slash tooltip=\"VoiceClip is closed. Click to open it.\" bash=\"$VC\" param1=on terminal=false refresh=true"
