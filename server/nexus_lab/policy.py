from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LocalPolicy:
    """Workstation-owned limits. The coordinator cannot write this object."""
    max_ram_mb: int = 8192
    max_vram_mb: int = 4096
    max_parallel_tasks: int = 1
    allowed_model_names: tuple[str, ...] = ()
    model_name: str = ""

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "LocalPolicy":
        return cls(
            max_ram_mb=max(512, int(value.get("max_ram_mb", 8192))),
            max_vram_mb=max(0, int(value.get("max_vram_mb", 4096))),
            # The first worker implementation is intentionally serial. Keep the
            # public capability honest even when a config contains a larger number.
            max_parallel_tasks=1,
            allowed_model_names=tuple(str(x) for x in value.get("allowed_model_names", []) if str(x).strip()),
            model_name=str(value.get("model_name") or "").strip(),
        )

    def public_summary(self) -> dict[str, Any]:
        # Do not share endpoint URLs, filesystem paths, API keys, or tokens.
        return {
            "max_ram_mb": self.max_ram_mb,
            "max_vram_mb": self.max_vram_mb,
            "max_parallel_tasks": self.max_parallel_tasks,
            "model_name": self.model_name,
            "allowed_model_names": list(self.allowed_model_names),
        }


def check_task_compatibility(task: dict[str, Any], policy: LocalPolicy, shadi_model: str = "") -> tuple[bool, list[str]]:
    requirements = task.get("requirements") or {}
    reasons: list[str] = []
    min_ram = int(requirements.get("min_ram_mb", 0) or 0)
    min_vram = int(requirements.get("min_vram_mb", 0) or 0)
    if min_ram > policy.max_ram_mb:
        reasons.append(f"Task requires at least {min_ram} MB RAM; local ceiling is {policy.max_ram_mb} MB.")
    if min_vram > policy.max_vram_mb:
        reasons.append(f"Task requires at least {min_vram} MB VRAM; local ceiling is {policy.max_vram_mb} MB.")

    required_model = str(requirements.get("model_name") or "").strip()
    active_model = str(shadi_model or policy.model_name).strip()
    allowed = {name.casefold() for name in policy.allowed_model_names}
    if required_model and active_model.casefold() != required_model.casefold():
        reasons.append(f"Task requests model '{required_model}', but this workstation has '{active_model or 'no model selected'}'.")
    if allowed and active_model and active_model.casefold() not in allowed:
        reasons.append("The currently selected model is not in this workstation's local allow-list.")
    if required_model and allowed and required_model.casefold() not in allowed:
        reasons.append("The requested model is blocked by this workstation's local allow-list.")
    return not reasons, reasons
