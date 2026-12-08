from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class OrthoExperimentSpec:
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
    version: int = 1


@dataclass(frozen=True)
class MutexArbitrationRecord:
    mutex_group: str
    winner_exp_id: str
    preempted_exp_ids: Tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class SlotAllocationDecision:
    exp_id: str
    layer_id: str
    mutex_group: str
    slot_index: int
    arm: str
    recipe_id: str
    outcome: str
    priority: int


@dataclass(frozen=True)
class SlotAllocationVerdict:
    request_id: str
    subject_key: str
    config_hash: str
    assigned_decisions: List[SlotAllocationDecision] = field(default_factory=list)
    arbitration_records: List[MutexArbitrationRecord] = field(default_factory=list)
    primary_recipe_id: str = "WHEAT_BASELINE_12PCT"
    cache_hit: bool = False


@dataclass
class MatrixCacheState:
    config_hash: str = ""
    version: int = 0
    invalidations: int = 0
    cached_decisions: Dict[str, SlotAllocationVerdict] = field(default_factory=dict)
