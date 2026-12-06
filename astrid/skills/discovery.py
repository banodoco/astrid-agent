"""Discover authored skills declared by each pack manifest.

A ``SkillDescriptor`` is a Claude-style frontmatter document (``name`` and
``description``) plus the directory it lives in.  The pack's singular
``documentation: {kind: skill, path: ...}`` declaration chooses the source;
supporting files beside it remain available through the existing directory-link
sync. Additional skills are discovered only from declared ``kind: skill``
resources under ``docs/<name>[/<part>...]/SKILL.md``; a nested skill is named
by its path parts joined with ``-``. Hermes-only extras live under an
optional ``metadata.hermes.*`` block in the same file; Claude/Codex ignore
unknown keys.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from astrid.core.foundation.paths import CORE_SKILLS_DIR, REPO_ROOT
from astrid.core.pack import PackValidationError, load_pack_manifest, pack_manifest_path
from astrid.core.search import short_description_or_truncated

PACKS_DIR = REPO_ROOT / "astrid" / "packs"

# ``metadata.astrid.audience`` in a SKILL.md frontmatter. ``developer`` skills
# are composed and linked only by ``astrid skills sync --developer``.
DEFAULT_AUDIENCE = "default"
DEVELOPER_AUDIENCE = "developer"

# Tokens forbidden in the shared SKILL.md (they leak Hermes-specific dynamic
# behavior into a file Claude/Codex also read).
FORBIDDEN_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\$\{HERMES_[A-Z0-9_]+\}"),
    re.compile(r"!`[^`]+`"),
)


@dataclass(frozen=True)
class SkillDescriptor:
    pack_id: str
    name: str
    description: str
    short_description: str
    skill_dir: Path
    skill_md: Path
    hermes_metadata: dict = field(default_factory=dict)
    skill: str | None = None
    audience: str = "default"
    sync_name: str | None = None

    @property
    def developer_only(self) -> bool:
        """Return whether this skill is installed only by a developer sync."""
        return self.audience == DEVELOPER_AUDIENCE

    @property
    def skill_id(self) -> str:
        """Return the stable id used for a main skill or declared extra."""
        return f"{self.pack_id}-{self.skill}" if self.skill else self.pack_id


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    # Frontmatter ends at the next standalone "---" line.
    lines = text.splitlines()
    if len(lines) < 2:
        return {}, text
    end_index = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end_index = index
            break
    if end_index is None:
        return {}, text
    frontmatter_block = "\n".join(lines[1:end_index])
    body = "\n".join(lines[end_index + 1 :])
    try:
        import yaml

        data = yaml.safe_load(frontmatter_block) or {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return data, body


def frontmatter_audience(front: dict) -> str:
    """Return the declared ``metadata.astrid.audience`` (``default`` when absent)."""
    metadata = front.get("metadata") if isinstance(front, dict) else None
    astrid_meta = metadata.get("astrid") if isinstance(metadata, dict) else None
    audience = astrid_meta.get("audience") if isinstance(astrid_meta, dict) else None
    return DEVELOPER_AUDIENCE if audience == DEVELOPER_AUDIENCE else DEFAULT_AUDIENCE


def text_audience(text: str) -> str:
    """Return the audience declared by a SKILL.md document."""
    return frontmatter_audience(_parse_frontmatter(text)[0])


def _declared_skill_path(pack_dir: Path, pack: object) -> tuple[Path, bool] | None:
    """Return the declared skill source and whether strict frontmatter applies.

    Real ``PackDefinition`` instances always expose ``documentation``.  The
    small compatibility fallback is only for older test seams that supplied a
    light-weight external-pack object before the manifest declaration became
    authoritative; real manifests without a skill declaration return ``None``.
    """
    if not hasattr(pack, "documentation"):
        return pack_dir / "skill" / "SKILL.md", False
    documentation = getattr(pack, "documentation") or {}
    if not isinstance(documentation, dict) or documentation.get("kind") != "skill":
        return None
    raw_path = documentation.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    relative = Path(raw_path)
    root = pack_dir.resolve()
    resolved = (root / relative).resolve()
    if relative.is_absolute() or not resolved.is_relative_to(root):
        return None
    schema_version = str(getattr(pack, "schema_version", ""))
    return resolved, schema_version == "3"


def _try_add_skill(
    descriptors: list[SkillDescriptor],
    skill_md: Path,
    pack_id: str,
    *,
    strict_frontmatter: bool = False,
    sync_name: str | None = None,
) -> bool:
    """Parse *skill_md* and append a SkillDescriptor if valid.

    Returns ``True`` when a descriptor was appended.
    """
    if not skill_md.is_file():
        return False
    try:
        text = skill_md.read_text(encoding="utf-8")
    except OSError:
        return False
    front, body = _parse_frontmatter(text)
    if strict_frontmatter:
        if not text.startswith("---"):
            return False
        if not isinstance(front.get("name"), str) or not front["name"].strip():
            return False
        if not isinstance(front.get("description"), str) or not front["description"].strip():
            return False
    name = str(front.get("name") or pack_id)
    description = str(front.get("description") or "")
    short = short_description_or_truncated(
        short=str(front.get("short_description") or ""),
        description=description,
    )
    hermes_meta = {}
    metadata = front.get("metadata") or {}
    if isinstance(metadata, dict) and isinstance(metadata.get("hermes"), dict):
        hermes_meta = dict(metadata["hermes"])
    descriptors.append(
        SkillDescriptor(
            pack_id=pack_id,
            name=name,
            description=description,
            short_description=short,
            skill_dir=skill_md.parent,
            skill_md=skill_md,
            hermes_metadata=hermes_meta,
            audience=frontmatter_audience(front),
            sync_name=sync_name,
        )
    )
    return True


# Problems hit by the most recent ``list_skills()`` scan.  Discovery degrades
# rather than failing, so callers surface these as warnings.
_DISCOVERY_PROBLEMS: list[str] = []


def discovery_problems() -> list[str]:
    """Return problems recorded by the most recent :func:`list_skills` call."""
    return list(_DISCOVERY_PROBLEMS)


def _scan_discovered_packs(descriptors: list[SkillDescriptor]) -> None:
    """Append skills from discovered extra-root packs via shared metadata.

    The source-tree walk above already covers source packs (including
    manifest-less ones such as ``_core`` that pack discovery does not
    enumerate), so this layer only adds the ``extra`` and ``installed``
    source kinds. It reuses :func:`discover_pack_metadata` so skills track the
    same roots and priority ordering as the executor/orchestrator/element
    registries. Source packs win on id collision (they were appended first).
    """
    from astrid.core.pack.discovery import discover_pack_metadata

    try:
        discovered_packs = list(discover_pack_metadata())
    except Exception as exc:  # noqa: BLE001 - optional discovery must not hide source skills
        _DISCOVERY_PROBLEMS.append(f"external and managed pack discovery skipped: {exc}")
        return

    seen_ids = {descriptor.pack_id for descriptor in descriptors}
    for discovered in discovered_packs:
        # The shared inventory calls environment/extra roots ``env``. Keep
        # ``installed`` as a compatibility spelling for older inventory
        # records, but never invent a second source scan here.
        if discovered.source_kind not in ("extra", "env", "managed", "installed"):
            continue
        pack = discovered.pack
        if pack.status == "deprecated" or pack.visibility == "hidden":
            continue
        declared = _declared_skill_path(discovered.pack_dir, pack)
        if declared is not None:
            pack_skill, strict_frontmatter = declared
        else:
            pack_skill = None
            strict_frontmatter = False
        if (
            pack_skill is not None
            and pack.id not in seen_ids
            and _try_add_skill(
                descriptors,
                pack_skill,
                pack.id,
                strict_frontmatter=strict_frontmatter,
                sync_name=(getattr(pack, "documentation", None) or {}).get("sync_name"),
            )
        ):
            seen_ids.add(pack.id)


def list_skills(packs_dir: Path | None = None) -> list[SkillDescriptor]:
    base = packs_dir or PACKS_DIR
    _DISCOVERY_PROBLEMS.clear()
    descriptors: list[SkillDescriptor] = []
    if packs_dir is None or base.resolve() == PACKS_DIR.resolve():
        _try_add_skill(descriptors, CORE_SKILLS_DIR / "SKILL.md", "_core", strict_frontmatter=True)
    if not base.exists():
        if packs_dir is None:
            _scan_discovered_packs(descriptors)
        return descriptors
    for pack_dir in sorted(base.iterdir()):
        if not pack_dir.is_dir():
            continue

        manifest_path = pack_manifest_path(pack_dir)
        pack = None
        if manifest_path is not None:
            try:
                pack = load_pack_manifest(manifest_path)
            except Exception:
                pack = None
        if pack is not None and (pack.status == "deprecated" or pack.visibility == "hidden"):
            continue

        if pack is not None:
            declared = _declared_skill_path(pack_dir, pack)
            if declared is None:
                continue
            skill_md, strict_frontmatter = declared
            _try_add_skill(
                descriptors,
                skill_md,
                pack.id,
                strict_frontmatter=strict_frontmatter,
                sync_name=(getattr(pack, "documentation", None) or {}).get("sync_name"),
            )
            continue

        # _core is the intentional manifestless gateway shell.  No other
        # manifestless directory can become an implicit skill.
        if pack_dir.name == "_core" and not any(d.pack_id == "_core" for d in descriptors):
            _try_add_skill(
                descriptors,
                pack_dir / "docs" / "SKILL.md",
                "_core",
                strict_frontmatter=True,
            )

    # When scanning the default source tree, layer in installed/extra packs
    # via the shared discovery metadata. An explicit *packs_dir* keeps the
    # legacy single-root scan untouched (used by parity tests).
    if packs_dir is None:
        _scan_discovered_packs(descriptors)

    return descriptors


def capability_index(descriptors: list[SkillDescriptor]) -> str:
    """Render only capabilities declared by the supplied selected pack skills.

    Reading declarations never imports an action or provisions its dependencies.
    Core ships the empty index; each composed view supplies its selected rows.
    """
    sections: dict[str, list[tuple[str, str]]] = {"Executors": [], "Orchestrators": [], "Elements": []}
    seen: set[str] = set()
    for descriptor in descriptors:
        if descriptor.pack_id == "_core" or descriptor.pack_id in seen:
            continue
        seen.add(descriptor.pack_id)
        manifest = pack_manifest_path(descriptor.skill_dir.parent)
        if manifest is None:
            continue
        pack = load_pack_manifest(manifest)
        for action_id, action in pack.actions.items():
            metadata = action.get("metadata") or {}
            section = "Orchestrators" if metadata.get("local_orchestrator") else "Executors"
            identifier = action_id if action_id.startswith(pack.id + ".") else f"{pack.id}.{action_id}"
            summary = short_description_or_truncated(action.get("short_description", ""), action.get("description", ""))
            sections[section].append((identifier, summary))
        for element_id, declaration in pack.rendering.items():
            if declaration.get("type") != "element":
                continue
            import yaml
            element = yaml.safe_load((pack.root / declaration["path"]).read_text(encoding="utf-8"))
            identifier = f"{element.get('kind', 'element')}/{element.get('id', element_id)}"
            summary = short_description_or_truncated(element.get("short_description", ""), element.get("description", ""))
            sections["Elements"].append((identifier, summary))
    lines = ["<!-- BEGIN CAPABILITY INDEX (auto-generated by scripts/gen_capability_index.py) -->", ""]
    for title, rows in sections.items():
        lines.extend([f"### {title}", "", "| id | short_description |", "| --- | --- |"])
        for identifier, summary in sorted(rows):
            cleaned = summary.replace("|", "\\|")
            lines.append(f"| `{identifier}` | {cleaned} |")
        if not rows:
            lines.append("| _(none)_ | |")
        lines.append("")
    lines.append("<!-- END CAPABILITY INDEX -->")
    return "\n".join(lines)




def list_extras(mains: list[SkillDescriptor]) -> list[SkillDescriptor]:
    """Discover manifest-declared extra skills belonging to *mains*.

    Extras are resources with ``kind: skill`` under
    ``docs/<name>/.../SKILL.md``. They use strict skill frontmatter and must remain
    within their declared directory after resolving symlinks.
    """
    extras: list[SkillDescriptor] = []
    for main in mains:
        pack_dir = main.skill_md.parent.parent
        manifest_path = pack_manifest_path(pack_dir)
        if manifest_path is None:
            continue
        try:
            pack = load_pack_manifest(manifest_path)
        except PackValidationError:
            continue
        if str(getattr(pack, "schema_version", "")) != "3":
            continue
        import yaml

        try:
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        resources = manifest.get("resources", []) if isinstance(manifest, dict) else []
        if not isinstance(resources, list):
            continue
        for resource in resources:
            if not isinstance(resource, dict) or resource.get("kind") != "skill":
                continue
            raw_path = resource.get("path")
            if not isinstance(raw_path, str):
                continue
            match = re.fullmatch(r"docs/((?:[a-z0-9][a-z0-9-]*/)*[a-z0-9][a-z0-9-]*)/SKILL\.md", raw_path)
            if not match:
                continue
            skill_path = match.group(1)
            skill_name = skill_path.replace("/", "-")
            skill_dir = pack_dir / "docs" / skill_path
            skill_md = skill_dir / "SKILL.md"
            pack_root = pack_dir.resolve()
            resolved_dir = skill_dir.resolve()
            resolved_skill = skill_md.resolve()
            if (
                (pack_dir / "docs").is_symlink()
                or any((pack_dir / "docs" / Path(*Path(skill_path).parts[:i])).is_symlink()
                       for i in range(1, len(Path(skill_path).parts) + 1))
                or skill_md.is_symlink()
                or not resolved_dir.is_relative_to(pack_root)
                or resolved_skill.parent != resolved_dir
            ):
                continue
            found: list[SkillDescriptor] = []
            if _try_add_skill(found, skill_md, main.pack_id, strict_frontmatter=True):
                extras.append(replace(found[0], skill=skill_name))
    return extras


def unit_digest(descriptor: SkillDescriptor, extras: list[SkillDescriptor]) -> str:
    """Hash the files copied for one main or extra skill, deterministically."""
    import hashlib

    if descriptor.skill is None:
        root = descriptor.skill_dir
        extra_roots = {
            extra.skill_dir.resolve()
            for extra in extras
            if extra.pack_id == descriptor.pack_id and extra.skill is not None
        }
        files = [
            path for path in root.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and "__pycache__" not in path.relative_to(root).parts
            and path.suffix != ".pyc"
            and not any(path.resolve().is_relative_to(extra_root) for extra_root in extra_roots)
        ]
    else:
        root = descriptor.skill_dir
        files = [
            path for path in root.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and "__pycache__" not in path.relative_to(root).parts
            and path.suffix != ".pyc"
        ]

    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        payload = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)
    return digest.hexdigest()


def lint_shared_skill_md(text: str) -> list[str]:
    """Return human-readable findings if `text` contains forbidden tokens."""
    findings: list[str] = []
    for pattern in FORBIDDEN_TOKEN_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(f"forbidden token in shared SKILL.md: {match.group(0)!r}")
    return findings


def get(pack_id: str, packs_dir: Path | None = None) -> SkillDescriptor:
    for descriptor in list_skills(packs_dir):
        if descriptor.pack_id == pack_id:
            return descriptor
    raise KeyError(f"no installable skill for pack {pack_id!r}")


__all__ = [
    "DEFAULT_AUDIENCE",
    "DEVELOPER_AUDIENCE",
    "FORBIDDEN_TOKEN_PATTERNS",
    "PACKS_DIR",
    "SkillDescriptor",
    "discovery_problems",
    "frontmatter_audience",
    "get",
    "lint_shared_skill_md",
    "list_extras",
    "list_skills",
    "text_audience",
    "unit_digest",
]
