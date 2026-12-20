from typing import Protocol


class Retranslatable(Protocol):
    """Refresh localized presentation synchronously without changing application state."""

    def retranslate(self) -> None: ...


def retranslate_all(*components: Retranslatable | None) -> None:
    """Retranslate existing components in the order supplied by their owner."""
    for component in components:
        if component is not None:
            component.retranslate()
