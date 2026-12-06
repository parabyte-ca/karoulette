"""Backup server: a second Karoulette that stands by with a live copy and takes over when needed."""
from .controller import HA, HAError, failover_decision, replica_target
from .peer import HEADER as PEER_HEADER

__all__ = ["HA", "HAError", "PEER_HEADER", "failover_decision", "replica_target"]
