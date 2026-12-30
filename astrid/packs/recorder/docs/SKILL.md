---
name: recorder
description: Script, rehearse and record takes and pickups in the video editor's Recorder panel.
---

# Recorder

The Recorder is a sidebar panel in the video editor. It has a full screen mode like World Explorer, and it is where a script and the takes made from it live.

## The panel

The pack declares one panel, `Recorder` (`ui/recorder/extension.tsx`), which renders `ui/recorder/RecorderPanel.tsx`. Open it from the editor's panel list; the panel's own full screen control fills the editor window, and the frame's exit control returns it to its slot.

With nothing recorded yet the panel is deliberately quiet: it says so, and says where the script goes. Later Recorder cards add the script, rehearsal, pickup and placement views as folders beside the panel, each declared as a resource of this same contribution.

## Where the data lives

A script, its lines and their takes are project data, not panel state: the panel and the agent edit the same records, in either order. This pack keeps its schemas and storage beside the panel (`ui/recorder/`), so an agent can do the data work while a person keeps the panel open.
