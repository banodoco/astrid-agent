"""Registry for generation backend adapters.

The registry keeps backend descriptors inert until a caller asks to
instantiate one.  This lets pack manifests register third-party backend
module/class pairs without importing them during discovery or listing.
"""

from __future__ import annotations

import importlib
import inspect
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from astrid.core.foundation.paths import REPO_ROOT
from astrid.core.generation.backends.base import BackendAdapter
from astrid.core.generation.engine_contracts import PlacementDescriptor
from astrid.core.model_catalog.taxonomy import (
    CLOUD_BACKEND_ID,
    CODEX_BACKEND_ID,
    LOCAL_BACKEND_ID,
    VERTEX_BACKEND_ID,
    WAVESPEED_BACKEND_ID,
)
from astrid.core.pack import PackDefinition, discover_packs
from astrid.core.pack.discovery import discover_pack_metadata

#: The submit, poll and media hosts one fal request may reach, and the same
#: for WaveSpeed. A managed operation binds exactly its own provider's set.
FAL_DESTINATIONS: tuple[str, ...] = (
    "queue.fal.run:443",
    "fal.run:443",
    "fal.media:443",
    "v3b.fal.media:443",
    "storage.fal.run:443",
)
WAVESPEED_DESTINATIONS: tuple[str, ...] = ("api.wavespeed.ai:443",)
#: The global Vertex AI REST host; a regional location adds only its own
#: ``<location>-aiplatform.googleapis.com`` host, bound per request by a script.
VERTEX_DESTINATIONS: tuple[str, ...] = ("aiplatform.googleapis.com:443",)


@dataclass(frozen=True)
class BackendOperationPolicy:
    """The one managed service a backend binds a request to.

    A managed backend runs one advertised operation on a provider-defined
    model, so a request against it needs exactly the provider's own credential
    and may reach exactly the destinations that provider submits to, polls and
    fetches media from. The policy is declared by the backend (a built-in, or a
    descriptor contributed by a pack manifest) and read by both the offline
    preview and the host policy resolution, so a request is bound to the
    selected backend and to no other one.
    """

    #: Canonical credential provider key (``fal``, ``wavespeed``, ``openai``).
    provider: str

    #: The environment name the provider's credential is read from.
    credential: str

    #: The submit, poll and media destinations this backend may reach.
    destinations: tuple[str, ...]


def _operation_policy_from_dict(raw: Any) -> BackendOperationPolicy:
    """Validate one pack-declared operation policy."""
    if not isinstance(raw, Mapping):
        raise ValueError("operations must be a mapping")
    extra = sorted(set(raw) - {"provider", "credential", "destinations"})
    if extra:
        raise ValueError(
            "unknown operations key(s): " + ", ".join(map(str, extra))
            + "; allowed: credential, destinations, provider"
        )
    destinations = raw.get("destinations", ())
    if isinstance(destinations, str) or not all(
        isinstance(item, str) and item for item in destinations
    ):
        raise ValueError("operations destinations must be a list of nonempty host[:port] strings")
    return BackendOperationPolicy(
        provider=str(raw.get("provider", "")),
        credential=str(raw.get("credential", "")),
        destinations=tuple(destinations),
    )


@dataclass(frozen=True)
class GenerationBackendDescriptor:
    """Descriptor for one generation backend adapter class."""

    backend_id: str
    module: str
    class_name: str
    label: str = ""
    init_kwargs: Mapping[str, Any] = field(default_factory=dict)
    placement: PlacementDescriptor = field(default_factory=lambda: PlacementDescriptor(
        schema="astrid.generation-placement.v1",
        supported=("local",),
        default="local",
        engine=None,
        requires_endpoint=False,
    ))
    #: The managed provider operation this backend runs, or ``None`` for a
    #: backend that runs locally (``local``, ``codex``).
    operations: BackendOperationPolicy | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.placement, PlacementDescriptor):
            raise ValueError("placement must be a PlacementDescriptor")
        if self.operations is not None:
            if not isinstance(self.operations, BackendOperationPolicy):
                raise ValueError("operations must be a BackendOperationPolicy")
            if not self.operations.provider or not self.operations.credential:
                raise ValueError(
                    f"generation backend {self.backend_id!r} operation policy needs a provider "
                    "and a credential name"
                )
            if not self.operations.destinations:
                raise ValueError(
                    f"generation backend {self.backend_id!r} operation policy needs at least "
                    "one submit, poll or media destination"
                )

    @property
    def managed(self) -> bool:
        """True when this backend runs one managed provider operation."""
        return self.operations is not None

    def to_dict(self) -> dict[str, Any]:
        """Return pack-compatible data, including explicit placement defaults."""
        return {
            "id": self.backend_id,
            "module": self.module,
            "class": self.class_name,
            "label": self.label,
            "init_kwargs": dict(self.init_kwargs),
            "placement": self.placement.to_dict(),
            **({"operations": self.operations_to_dict()} if self.operations is not None else {}),
        }

    def operations_to_dict(self) -> dict[str, Any]:
        """The declared operation policy as pack-compatible data."""
        assert self.operations is not None
        return {
            "provider": self.operations.provider,
            "credential": self.operations.credential,
            "destinations": list(self.operations.destinations),
        }

    def create(
        self,
        *,
        env_file: Path | None = None,
        init_overrides: Mapping[str, Any] | None = None,
    ) -> BackendAdapter:
        """Instantiate the described backend lazily."""
        backend_cls = self.load_class()
        kwargs = dict(self.init_kwargs)
        if init_overrides:
            kwargs.update(init_overrides)
        if env_file is not None and _accepts_keyword(backend_cls, "env_file"):
            kwargs.setdefault("env_file", env_file)
        instance = backend_cls(**kwargs)
        if not isinstance(instance, BackendAdapter):
            raise TypeError(
                f"generation backend {self.backend_id!r} must create a "
                f"BackendAdapter, got {type(instance).__name__}"
            )
        return instance

    def load_class(self) -> type[BackendAdapter]:
        """Import and return the backend adapter class."""
        module = importlib.import_module(self.module)
        backend_cls = getattr(module, self.class_name)
        if not isinstance(backend_cls, type):
            raise TypeError(
                f"generation backend {self.backend_id!r} resolved "
                f"{self.module}.{self.class_name} to a non-class object"
            )
        return backend_cls


class GenerationBackendRegistry:
    """Registry of built-in and pack-provided generation backends."""

    def __init__(
        self,
        descriptors: list[GenerationBackendDescriptor] | tuple[GenerationBackendDescriptor, ...] | None = None,
    ) -> None:
        self._descriptors: dict[str, GenerationBackendDescriptor] = {}
        self.register_many(_builtin_generation_backend_descriptors())
        self.register_many(descriptors or ())

    def register(self, descriptor: GenerationBackendDescriptor) -> None:
        existing = self._descriptors.get(descriptor.backend_id)
        if existing is not None:
            raise ValueError(
                f"duplicate generation backend id {descriptor.backend_id!r}: "
                f"{existing.module}.{existing.class_name} and "
                f"{descriptor.module}.{descriptor.class_name}"
            )
        self._descriptors[descriptor.backend_id] = descriptor

    def register_many(
        self,
        descriptors: list[GenerationBackendDescriptor] | tuple[GenerationBackendDescriptor, ...],
    ) -> None:
        for descriptor in descriptors:
            self.register(descriptor)

    def descriptors(self) -> tuple[GenerationBackendDescriptor, ...]:
        return tuple(
            self._descriptors[backend_id]
            for backend_id in sorted(self._descriptors)
        )

    def get_descriptor(self, backend_id: str) -> GenerationBackendDescriptor:
        try:
            return self._descriptors[backend_id]
        except KeyError as exc:
            available = ", ".join(sorted(self._descriptors)) or "(none)"
            raise KeyError(
                f"unknown generation backend {backend_id!r}; available: {available}"
            ) from exc

    def create(
        self,
        backend_id: str,
        *,
        env_file: Path | None = None,
        init_overrides: Mapping[str, Any] | None = None,
    ) -> BackendAdapter:
        return self.get_descriptor(backend_id).create(
            env_file=env_file,
            init_overrides=init_overrides,
        )


def descriptors_from_pack(pack: PackDefinition) -> tuple[GenerationBackendDescriptor, ...]:
    """Return inert backend descriptors declared by one pack manifest."""
    generation = pack.extensions.get("generation")
    if not isinstance(generation, dict):
        return ()
    backends = generation.get("backends")
    if not isinstance(backends, list):
        return ()

    descriptors: list[GenerationBackendDescriptor] = []
    for raw_backend in backends:
        if not isinstance(raw_backend, dict):
            continue
        descriptors.append(
            GenerationBackendDescriptor(
                backend_id=str(raw_backend["id"]),
                module=str(raw_backend["module"]),
                class_name=str(raw_backend["class"]),
                label=str(raw_backend.get("label", "")),
                init_kwargs=dict(raw_backend.get("init_kwargs", {})),
                **({"placement": PlacementDescriptor.from_dict(raw_backend["placement"])}
                   if "placement" in raw_backend else {}),
                **({"operations": _operation_policy_from_dict(raw_backend["operations"])}
                   if "operations" in raw_backend else {}),
            )
        )
    return tuple(descriptors)


def backend_operation_policy(backend_id: str) -> BackendOperationPolicy | None:
    """The managed-operation policy one registered backend declares, or ``None``.

    Discovery runs once per process: the declarations are pack manifest data
    and a request must not re-scan the packs to answer whether the backend it
    selected is a managed one.
    """
    descriptor = default_generation_backend_descriptors().get(backend_id)
    return None if descriptor is None else descriptor.operations


@lru_cache(maxsize=1)
def default_generation_backend_descriptors() -> dict[str, GenerationBackendDescriptor]:
    """Every default descriptor, keyed by backend id (built-ins plus pack manifests)."""
    return {
        descriptor.backend_id: descriptor
        for descriptor in load_default_generation_backend_registry().descriptors()
    }


def discover_generation_backend_descriptors(
    *,
    project_root: str | Path = REPO_ROOT,
    extra_pack_roots: tuple[str, ...] = (),
) -> tuple[GenerationBackendDescriptor, ...]:
    """Return pack-declared backend descriptors from discovered manifests."""
    descriptors: list[GenerationBackendDescriptor] = []
    for discovered_pack in discover_pack_metadata(
        project_root=project_root,
        extra_pack_roots=extra_pack_roots,
        discover_packs_fn=discover_packs,
    ):
        descriptors.extend(descriptors_from_pack(discovered_pack.pack))
    return tuple(descriptors)


def load_default_generation_backend_registry(
    *,
    project_root: str | Path = REPO_ROOT,
    extra_pack_roots: tuple[str, ...] = (),
) -> GenerationBackendRegistry:
    """Load a registry seeded with built-ins and discovered pack extensions."""
    return GenerationBackendRegistry(
        descriptors=discover_generation_backend_descriptors(
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
        ),
    )


def _builtin_generation_backend_descriptors() -> tuple[GenerationBackendDescriptor, ...]:
    return (
        GenerationBackendDescriptor(
            backend_id=CLOUD_BACKEND_ID,
            module="astrid.core.generation.backends.fal",
            class_name="FalBackend",
            label="Cloud (fal)",
            operations=BackendOperationPolicy(
                provider="fal",
                credential="FAL_KEY",
                destinations=FAL_DESTINATIONS,
            ),
        ),
        GenerationBackendDescriptor(
            backend_id=CODEX_BACKEND_ID,
            module="astrid.core.generation.backends.codex",
            class_name="CodexBackend",
            label="Codex image_generation",
        ),
        GenerationBackendDescriptor(
            backend_id=LOCAL_BACKEND_ID,
            module="astrid.core.generation.backends.vibecomfy",
            class_name="VibeComfyBackend",
            label="Local (vibecomfy)",
        ),
        GenerationBackendDescriptor(
            backend_id=WAVESPEED_BACKEND_ID,
            module="astrid.core.generation.backends.wavespeed",
            class_name="WavespeedBackend",
            label="Cloud (wavespeed)",
            operations=BackendOperationPolicy(
                provider="wavespeed",
                credential="WAVESPEED_API_KEY",
                destinations=WAVESPEED_DESTINATIONS,
            ),
        ),
        GenerationBackendDescriptor(
            backend_id=VERTEX_BACKEND_ID,
            module="astrid.core.generation.backends.vertex",
            class_name="VertexBackend",
            label="Cloud (vertex)",
            operations=BackendOperationPolicy(
                provider="vertex",
                credential="GOOGLE_CLOUD_ACCESS_TOKEN",
                destinations=VERTEX_DESTINATIONS,
            ),
        ),
    )


def _accepts_keyword(factory: type[Any], keyword: str) -> bool:
    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError):
        return False
    if keyword in signature.parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
