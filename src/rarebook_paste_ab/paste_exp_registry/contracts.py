from dataclasses import dataclass, field
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class ExperimentSnapshot:
    exp_id: str
    layer_id: str
    mutex_group: str
    priority: int
    slot_start: int
    slot_end: int
    status: str
    control_recipe: str
    treatment_recipe: str
    traffic_split: Dict[str, float]
    version: int
    config_hash: str
    updated_utc: str


@dataclass(frozen=True)
class RegistryMutationReceipt:
    exp_id: str
    action: str
    prev_version: int
    new_version: int
    status: str
    config_hash: str
    epoch_version: int
    invalidated_targets: Tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class RegistryStatusSummary:
    config_hash: str
    epoch_version: int
    experiment_count: int
    active_count: int
    tripped_count: int
    read_only_fallback: bool
    fallback_reason: str = ""
    experiments: List[ExperimentSnapshot] = field(default_factory=list)
