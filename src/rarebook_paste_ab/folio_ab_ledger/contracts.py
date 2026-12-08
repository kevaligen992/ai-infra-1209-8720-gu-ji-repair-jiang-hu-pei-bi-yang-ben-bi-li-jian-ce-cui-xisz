from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

GENESIS_CHAIN_HASH = "0" * 64


@dataclass(frozen=True)
class LedgerChainEntry:
    seq_no: int
    event_type: str
    request_id: str
    subject_key: str
    config_hash: str
    primary_recipe_id: str
    payload: Dict[str, Any]
    prev_hash: str
    entry_hash: str
    recorded_utc: str


@dataclass(frozen=True)
class ChainVerificationResult:
    valid: bool
    entry_count: int
    head_hash: str
    broken_seq_no: Optional[int] = None
    reason: str = "CHAIN_INTACT"


@dataclass(frozen=True)
class LedgerExportReceipt:
    export_path: str
    bytes_written: int
    entry_count: int
    head_hash: str
    config_hash: str
    chain_valid: bool


@dataclass
class LedgerCacheEpoch:
    config_hash: str = ""
    version: int = 0
    invalidations: int = 0
    cached_summary: Optional[Dict[str, Any]] = None
