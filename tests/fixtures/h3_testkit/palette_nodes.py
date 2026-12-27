"""CPU node fixture. The engine provides the private input directory."""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Palette:
    data: bytes


class ToyPaletteLoader:
    RETURN_TYPES = ("PALETTE",)
    FUNCTION = "load"

    def __init__(self, input_directory: Path):
        self.input_directory = input_directory

    def load(self, file):
        assert file == Path(file).name
        return (Palette((self.input_directory / file).read_bytes()),)


class FixtureModel:
    RETURN_TYPES = ("MODEL",)
    FUNCTION = "apply"

    def apply(self, model_in, sample, amount, curve=None):
        assert isinstance(sample, Palette)
        return ({"model": model_in, "palette": sample.data, "amount": amount, "curve": curve},)


NODE_CLASS_MAPPINGS = {"ToyPaletteLoader": ToyPaletteLoader, "FixtureModel": FixtureModel}
