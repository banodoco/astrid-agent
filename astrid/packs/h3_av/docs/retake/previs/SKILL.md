---
name: retake-previs
description: Block and review new Retake beats in the full cut.
---

# Retake previs

Use previs when the story adds beats the source never filmed. Follow the
[world authoring guide](../../../../rendering/docs/references/worlds-authoring.md)
to build a Three.js blocking world of the real room at real scale: furniture,
practical lights, people, props and their positions. Use faceless stand-ins,
readable hands and character sprite billboards embedded as data URIs. The world
settles geometry and timing; it is not the final look. Author events in world
time and one continuous camera move per beat. Fix posture rather than moving
furniture to solve a composition.

Study the source's aspect ratio, lens feel, angle family, recurring motifs,
grade, grain and lighting direction. Match its cinematography in each new shot
and record that match in its shot plan. Keep screen direction, eyelines, scale
and continuity across angles.

Derive reflections and points of view physically: put a camera at the eyes or
lens, aim it at what the person sees, and place character cut-outs where they
actually stand, facing correctly. Check who has moved, shrunk or left. For a
reflection, generate the final frame from that mock-up and character sheet,
then composite it mirrored and fitted to each lens or mirror shape, with the
appropriate offset, curvature, tone and sheen. Review it before the take.

Render previs frames, then splice the previs into the full story cut with
scratch audio: use `astrid timelines import-scene` when available, otherwise
insert a rendered clip. Review the whole film with the creator and iterate with
[story](../story/SKILL.md) until creative alignment. Record each shot name and
world-time range for [shots](../shots/SKILL.md), and hand its frame to
[materials](../materials/SKILL.md) for an anchor. See the [playbook](playbook.md)
for a practical route. Follow the parent’s [look and report rhythm](../SKILL.md#look-report-get-feedback).
