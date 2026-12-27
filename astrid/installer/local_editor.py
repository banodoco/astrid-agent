"""One explicit local choice on the foreground product's controlling terminal."""
from __future__ import annotations

import json
import os
import re
import select


def approve_local_editor(choices):
    """Select one of the Runtime's live rows or leave this launch unbound.

    This is a local consent prompt, never authentication. The managed Runtime
    owns authentication, checks the exact returned row and enforces revocation.
    Never read redirected stdin, command arguments, a saved answer or a web form.
    """
    if os.name != "posix" or not choices:
        return None
    import termios
    from runtime_protocol.local_reference_host import LocalEditorChoice

    if any(type(choice) is not LocalEditorChoice for choice in choices):
        return None
    first = choices[0]
    identity = (first.actor_id, first.realm_id, first.project_id)
    if any((row.actor_id, row.realm_id, row.project_id) != identity
           or row.origin != "http://127.0.0.1:5180" for row in choices):
        return None
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_CLOEXEC | os.O_NOCTTY)
    except OSError:
        return None
    try:
        if (not os.isatty(fd) or os.tcgetpgrp(fd) != os.getpgrp()
                or not termios.tcgetattr(fd)[3] & termios.ICANON
                or select.select([fd], [], [], 0)[0]):
            return None
        lines = [
            "Allow local reference edits for one timeline until this editor closes?",
            f"Local view {first.origin}",
            "Actor, realm and project " + json.dumps(identity, ensure_ascii=True),
        ]
        lines.extend(f"{number}. " + json.dumps(row.timeline_id, ensure_ascii=True)
                     for number, row in enumerate(choices, start=1))
        lines.append("Type APPROVE followed by the row number, or press Enter to decline.\n")
        prompt = "\n".join(lines).encode("ascii")
        if os.write(fd, prompt) != len(prompt):
            return None
        if not select.select([fd], [], [], 60)[0] or os.tcgetpgrp(fd) != os.getpgrp():
            return None
        answer = os.read(fd, 64)
        match = re.fullmatch(rb"APPROVE ([1-9][0-9]{0,5})\n", answer)
        if not match or os.tcgetpgrp(fd) != os.getpgrp():
            return None
        index = int(match[1]) - 1
        return choices[index] if index < len(choices) else None
    except (OSError, termios.error):
        return None
    finally:
        os.close(fd)
