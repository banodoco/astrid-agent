from __future__ import annotations
from dataclasses import dataclass

@dataclass
class Settings:
    amount: float = 1.0

def build(context):
    settings = Settings()
    assert settings.amount == 1.0
