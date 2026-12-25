# De-rope a clip (beta)

Pick this when a generated clip is roped in a burst of fast motion and you can afford a second pass over a stretched copy.

1. Run pass 1 as usual.
2. Declare pass 2 with `init: {pass: pass-1, output: decoded}`, a `budget` you accept, and the action `mainodes_derope.jerk_oracle` `after` pass-1 emitting a `hold_map`.
3. Select `mainodes_derope.time_smear`, `mainodes_derope.exact_recover` and, if the clip has sound, `mainodes_derope.audio_recover`.
4. Read the dry run: it lists each pass's frame and model-call ceiling, and which output is soft.

Recovered audio is soft. Kept source frames and samples are restored from the source after the last inverse, so they are exact whatever the passes did. No node is installed by selecting this.
