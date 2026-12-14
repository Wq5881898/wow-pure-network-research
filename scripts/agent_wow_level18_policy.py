"""Single active eligibility contract for the authorized 17->18 experiment."""
import math
from agent_wow_cycle_boundary import FAILED_TARGETS

LEVEL_TARGET=18
REVIEWED_ENTRIES=frozenset((3242,3248,4127,3425))


def eligible(player,entry,level,rank=0,route=True,guid=None):
    return (player<18 and route and rank==0 and entry in REVIEWED_ENTRIES
            and 14<=level<=min(17,player) and guid not in FAILED_TARGETS)


def priority(obj,player,here):
    # A16 preference is worth8yd, not an unlimited rank ahead of nearby15.
    distance=math.dist(here,obj['position'])
    return (distance-(8 if obj.get('level')==16 else 0),-obj.get('level',0))
