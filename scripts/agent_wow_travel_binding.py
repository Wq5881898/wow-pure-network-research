"""Bind every accepted RPC prefix to one complete caller-owned escape."""
import math

def commit(backend,points,reply,actual,base,remember,accepted_prefix,bind_reverse):
    # Subsequent backend chunks need not repeat the starting waypoint. Their
    # actual submitted prefix begins at the previously committed origin.
    points=[dict(zip(('x','y','z'),base['origin']))]+list(points)
    visited=accepted_prefix(points,base['origin'],[reply])
    rebound=bind_reverse(base,visited,actual)
    remember(rebound)
    backend._escape_route=rebound
    backend.travel_return_route=rebound
    return rebound
