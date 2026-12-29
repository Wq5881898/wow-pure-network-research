"""Self-learning spawn-coordinate memory and dynamic TSP patrol planner.

Starts in bounded rectangle exploration mode, records encountered/killed mob
coordinates (clustered into distinct spawn spots), transitions to coordinate
patrol mode once `min_patrol_spots` distinct spots are recorded, plans a short
non-crossing patrol tour (Nearest-Neighbor + 2-opt), supports configurable
spot/attack radii with en-route opportunistic combat, and automatically expands
into unexplored sectors whenever all memorized spots are on respawn cooldown.
"""
import math


def _dist2d(a, b):
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))


def _in_rect(pt, rect):
    x, y = float(pt[0]), float(pt[1])
    return float(rect[0]) <= x <= float(rect[1]) and float(rect[2]) <= y <= float(rect[3])


def _heading_penalty(here, target_pos, heading, max_penalty=45.0):
    """Turn penalty in yards: 0 straight ahead, max_penalty/2 at 90 deg, max_penalty at 180 deg."""
    if heading is None or max_penalty <= 0.0:
        return 0.0
    hx, hy = float(heading[0]), float(heading[1])
    hn = math.hypot(hx, hy)
    if hn < 1e-3:
        return 0.0
    dx = float(target_pos[0]) - float(here[0])
    dy = float(target_pos[1]) - float(here[1])
    dn = math.hypot(dx, dy)
    if dn < 1e-3:
        return 0.0
    cos_sim = max(-1.0, min(1.0, (hx * dx + hy * dy) / (hn * dn)))
    return float(max_penalty) * (1.0 - cos_sim) * 0.5


def _tour_length(coords, order):
    n = len(order)
    if n < 2:
        return 0.0
    total = 0.0
    for i in range(n):
        total += _dist2d(coords[order[i]], coords[order[(i + 1) % n]])
    return total


def plan_tsp_tour(coords):
    """Compute a short closed tour (list of indices into coords) via multi-start NN + 2-opt."""
    n = len(coords)
    if n <= 2:
        return list(range(n))

    best_order = None
    best_len = math.inf
    starts = range(n) if n <= 24 else range(0, n, max(1, n // 12))
    for start in starts:
        unvisited = set(range(n))
        unvisited.remove(start)
        order = [start]
        cur = start
        while unvisited:
            nxt = min(unvisited, key=lambda j: (_dist2d(coords[cur], coords[j]), j))
            order.append(nxt)
            unvisited.remove(nxt)
            cur = nxt
        length = _tour_length(coords, order)
        if length < best_len - 1e-9:
            best_len = length
            best_order = order

    # 2-opt refinement on the closed cycle.
    order = list(best_order)
    improved = True
    passes = 0
    while improved and passes < 32:
        improved = False
        passes += 1
        for i in range(n - 1):
            a = order[i]
            b = order[(i + 1) % n]
            for j in range(i + 2, n):
                if i == 0 and j == n - 1:
                    continue
                c = order[j]
                d = order[(j + 1) % n]
                before = _dist2d(coords[a], coords[b]) + _dist2d(coords[c], coords[d])
                after = _dist2d(coords[a], coords[c]) + _dist2d(coords[b], coords[d])
                if after + 1e-6 < before:
                    order[i + 1 : j + 1] = reversed(order[i + 1 : j + 1])
                    improved = True
    return order


def generate_frontier_grid(bounds, z_hint, ground_fn=None, *,
                           spacing=40.0, margin_x=25.0, margin_y=25.0):
    """Generate interior walkable exploration anchor points covering a rectangle."""
    x0, x1, y0, y1 = [float(v) for v in bounds]
    lx0, lx1 = x0 + margin_x, x1 - margin_x
    ly0, ly1 = y0 + margin_y, y1 - margin_y
    if lx0 > lx1:
        lx0 = lx1 = (x0 + x1) / 2.0
    if ly0 > ly1:
        ly0 = ly1 = (y0 + y1) / 2.0

    def axis_points(lo, hi, step):
        span = hi - lo
        if span <= 1.0:
            return [round(lo, 2)]
        count = max(2, int(round(span / step)) + 1)
        return [round(lo + span * i / (count - 1), 2) for i in range(count)]

    xs = axis_points(lx0, lx1, spacing)
    ys = axis_points(ly0, ly1, spacing)
    raw = []
    # Serpentine order so exploration sweeps cleanly across the rectangle.
    for row_idx, y in enumerate(reversed(ys)):
        row_xs = xs if row_idx % 2 == 0 else list(reversed(xs))
        for x in row_xs:
            if ground_fn is not None:
                pt = ground_fn(x, y, z_hint)
                if pt is None:
                    continue
                if not (x0 <= pt[0] <= x1 and y0 <= pt[1] <= y1):
                    continue
                raw.append([float(pt[0]), float(pt[1]), float(pt[2])])
            else:
                raw.append([float(x), float(y), float(z_hint)])
    return raw


class SpawnPatrolMemory:
    """Tracks discovered mob coordinates and drives explore -> patrol scheduling."""

    def __init__(self, bounds, *, min_patrol_spots=5, cluster_radius=18.0,
                 spot_radius=20.0, attack_radius=30.0,
                 respawn_estimate_seconds=240.0, visit_cooldown_seconds=25.0,
                 frontier_points=None, expand_when_cooling=True,
                 active_rects=None, liquid=None, max_arrival_water_depth=0.3):
        self.bounds = [float(v) for v in bounds]
        self.active_rects = [list(self.bounds)]
        if active_rects:
            for r in active_rects:
                nr = [float(v) for v in r]
                if nr not in self.active_rects:
                    self.active_rects.append(nr)
        self.min_patrol_spots = max(1, int(min_patrol_spots))
        self.cluster_radius = float(cluster_radius)
        self.spot_radius = float(spot_radius)
        self.attack_radius = float(attack_radius)
        self.arrival_radius = max(4.0, min(self.spot_radius, self.attack_radius) * 0.75)
        self.frontier_arrival_radius = max(self.arrival_radius, min(self.attack_radius * 0.85, 24.0))
        self.respawn_estimate_seconds = float(respawn_estimate_seconds)
        self.visit_cooldown_seconds = float(visit_cooldown_seconds)
        self.expand_when_cooling = bool(expand_when_cooling)
        self.liquid = liquid
        self.max_arrival_water_depth = float(max_arrival_water_depth)

        self.spots = []
        self.tour = []
        self.mode = 'explore'
        self.mode_transitions = []
        self.frontiers = []
        self.blocked_until = {}
        self.last_spot_id = None
        self._prefer_expand_until = -math.inf
        self._recent_expand_rects = []

        if frontier_points:
            self.set_frontiers(frontier_points)

    def inside(self, pt):
        return any(_in_rect(pt, r) for r in self.active_rects)

    def _active_spots(self):
        return [s for s in self.spots if self.inside(s['nav_pos'])]

    def set_frontiers(self, points):
        self.frontiers = [
            {
                'id': idx + 1,
                'pos': [float(p[0]), float(p[1]), float(p[2])],
                'visited': False,
                'last_visited_at': None,
                'expansion': False,
            }
            for idx, p in enumerate(points)
            if self.inside(p)
        ]

    def set_active_rects(self, rects, *, extra_frontiers=None, now=None,
                         prefer_expand_seconds=45.0):
        """Update active bounding rectangles (union) and optionally append frontiers in newly unlocked space."""
        prev_rects = [list(r) for r in self.active_rects]
        normalized = [list(self.bounds)]
        for r in rects or ():
            nr = [float(v) for v in r]
            if nr not in normalized:
                normalized.append(nr)
        self.active_rects = normalized
        added_rects = [r for r in self.active_rects if r not in prev_rects]

        added_frontiers = 0
        next_fid = max((fp['id'] for fp in self.frontiers), default=0) + 1
        for p in extra_frontiers or ():
            pt = [float(p[0]), float(p[1]), float(p[2])]
            if not self.inside(pt):
                continue
            if any(_dist2d(pt, fp['pos']) < 10.0 for fp in self.frontiers):
                continue
            in_prev = any(_in_rect(pt, r) for r in prev_rects)
            self.frontiers.append({
                'id': next_fid,
                'pos': pt,
                'visited': False,
                'last_visited_at': None,
                'expansion': not in_prev,
            })
            next_fid += 1
            added_frontiers += 1

        unlocked_spots = sum(
            1 for s in self.spots
            if self.inside(s['nav_pos'])
            and not any(_in_rect(s['nav_pos'], r) for r in prev_rects)
        )
        if added_rects and (added_frontiers > 0 or unlocked_spots > 0) and now is not None:
            self._prefer_expand_until = float(now) + float(prefer_expand_seconds)
            self._recent_expand_rects = list(added_rects)
        elif not added_rects:
            self._prefer_expand_until = -math.inf
            self._recent_expand_rects = []

        self._replan_tour()
        if self.mode == 'explore' and len(self._active_spots()) >= self.min_patrol_spots:
            self.mode = 'patrol'
        return {
            'active_rects': len(self.active_rects),
            'active_spots': len(self._active_spots()),
            'added_frontiers': added_frontiers,
            'unlocked_spots': unlocked_spots,
        }

    def _replan_tour(self):
        active = self._active_spots()
        if not active:
            self.tour = []
            return
        coords = [s['nav_pos'] for s in active]
        indices = plan_tsp_tour(coords)
        self.tour = [active[i]['id'] for i in indices]

    def _spot_by_id(self, spot_id):
        for s in self.spots:
            if s['id'] == spot_id:
                return s
        return None

    def record_encounter(self, mob_pos, ground_pos=None, *, now=0.0, killed=False,
                         guid=None, entry=None, level=None):
        """Record an encountered/engaged/killed mob coordinate into spawn memory."""
        mob_xyz = [float(mob_pos[0]), float(mob_pos[1]), float(mob_pos[2])]
        nav_xyz = (
            [float(ground_pos[0]), float(ground_pos[1]), float(ground_pos[2])]
            if ground_pos is not None and self.inside(ground_pos)
            else mob_xyz
        )
        if not self.inside(nav_xyz):
            return None, False

        matched = None
        best_dist = math.inf
        for spot in self._active_spots():
            d = _dist2d(spot['pos'], mob_xyz)
            if d <= self.cluster_radius and d < best_dist:
                best_dist = d
                matched = spot

        created = False
        if matched is not None:
            matched['last_seen_at'] = float(now)
            matched['seen_count'] += 1
            matched['last_visited_at'] = float(now)
            if ground_pos is not None and self.inside(ground_pos):
                cur_nav = matched.get('nav_pos')
                if (
                    not cur_nav
                    or not self.inside(cur_nav)
                    or _dist2d(nav_xyz, matched['pos']) + 1.0 < _dist2d(cur_nav, matched['pos'])
                ):
                    matched['nav_pos'] = nav_xyz
            if entry is not None and entry not in matched['entries']:
                matched['entries'].append(entry)
            if level is not None and level not in matched['levels']:
                matched['levels'].append(level)
            if guid is not None:
                matched['last_guid'] = str(guid)
            if killed:
                matched['kills'] += 1
                matched['last_killed_at'] = float(now)
            spot = matched
        else:
            spot = {
                'id': max((s['id'] for s in self.spots), default=0) + 1,
                'pos': mob_xyz,
                'nav_pos': nav_xyz,
                'first_seen_at': float(now),
                'last_seen_at': float(now),
                'last_visited_at': float(now),
                'last_killed_at': float(now) if killed else None,
                'kills': 1 if killed else 0,
                'seen_count': 1,
                'entries': [entry] if entry is not None else [],
                'levels': [level] if level is not None else [],
                'last_guid': str(guid) if guid is not None else None,
            }
            self.spots.append(spot)
            created = True

        self.last_spot_id = spot['id']
        # Mark any frontier close to this encounter as covered.
        for fp in self.frontiers:
            if _dist2d(fp['pos'], nav_xyz) <= self.frontier_arrival_radius:
                fp['visited'] = True
                fp['last_visited_at'] = float(now)

        if created:
            self._replan_tour()
            if self.mode == 'explore' and len(self._active_spots()) >= self.min_patrol_spots:
                self.mode = 'patrol'
                self.mode_transitions.append({
                    'from': 'explore',
                    'to': 'patrol',
                    'now': float(now),
                    'spot_count': len(self._active_spots()),
                    'tour': list(self.tour),
                    'tour_yards': round(self.tour_length(), 1),
                })
        return spot, created

    def seed_spots(self, spawns, *, ground_fn=None):
        """Seed reviewed static spawn coordinates inside active_rects without mutating existing spots."""
        added = 0
        for sp in spawns or ():
            if not isinstance(sp, dict):
                continue
            pos = sp.get('pos') or sp.get('position')
            if not (isinstance(pos, (list, tuple)) and len(pos) >= 3):
                continue
            xyz_pt = [float(pos[0]), float(pos[1]), float(pos[2])]
            if not all(math.isfinite(v) for v in xyz_pt) or not self.inside(xyz_pt):
                continue
            if any(_dist2d(s['pos'], xyz_pt) <= self.cluster_radius for s in self._active_spots()):
                continue
            nav_pt = list(xyz_pt)
            if ground_fn is not None:
                try:
                    gp = ground_fn(xyz_pt[0], xyz_pt[1], xyz_pt[2])
                    if gp is not None and self.inside(gp) and _dist2d(gp, xyz_pt) <= 8.0:
                        nav_pt = [float(gp[0]), float(gp[1]), float(gp[2])]
                except Exception:
                    pass
            entry = sp.get('entry')
            self.spots.append({
                'id': max((s['id'] for s in self.spots), default=0) + 1,
                'pos': xyz_pt,
                'nav_pos': nav_pt,
                'first_seen_at': 0.0,
                'last_seen_at': 0.0,
                'last_visited_at': None,
                'last_killed_at': None,
                'kills': 0,
                'seen_count': 0,
                'entries': [entry] if entry is not None else [],
                'levels': [],
                'last_guid': None,
            })
            added += 1
        if added:
            self._replan_tour()
            if self.mode == 'explore' and len(self._active_spots()) >= self.min_patrol_spots:
                self.mode = 'patrol'
        return added

    def tour_length(self):
        if len(self.tour) < 2:
            return 0.0
        coords = [self._spot_by_id(sid)['nav_pos'] for sid in self.tour]
        return _tour_length(coords, list(range(len(coords))))

    def _water_depth_at(self, pt):
        if self.liquid is None:
            return 0.0
        sample = self.liquid.terrain_sample(float(pt[0]), float(pt[1]))
        if not sample:
            return 0.0
        return max(0.0, float(sample.get('water_depth') or 0.0))

    def _point_arrived(self, here, target, radius):
        """True when `here` is within `radius` of `target` without stranding in deeper water."""
        dist = _dist2d(here, target)
        if dist > radius:
            return False
        if self.liquid is None:
            return True
        here_depth = self._water_depth_at(here)
        if here_depth <= 0.0:
            return True
        dest_depth = self._water_depth_at(target)
        if dest_depth <= 0.0:
            return dist <= 1.5
        if here_depth > self.max_arrival_water_depth and dest_depth < here_depth:
            return dist <= 1.5
        return True

    def mark_nearby_visited(self, here, now):
        """Mark memorized spots and frontier points already swept from `here`."""
        for spot in self._active_spots():
            if (self._point_arrived(here, spot['pos'], self.arrival_radius)
                    or self._point_arrived(here, spot['nav_pos'], self.arrival_radius)):
                spot['last_visited_at'] = float(now)
                self.last_spot_id = spot['id']
        for fp in self.frontiers:
            if self.inside(fp['pos']) and self._point_arrived(here, fp['pos'], self.frontier_arrival_radius):
                fp['visited'] = True
                fp['last_visited_at'] = float(now)

    def mark_blocked(self, key, now, ttl=20.0):
        self.blocked_until[key] = float(now) + float(ttl)

    def mark_blocked_near(self, pos, now, ttl=45.0, *, radius=None):
        rad = float(self.cluster_radius if radius is None else radius)
        blocked = 0
        for spot in self._active_spots():
            if _dist2d(pos, spot['pos']) <= rad or _dist2d(pos, spot['nav_pos']) <= rad:
                self.mark_blocked(f"spot:{spot['id']}", now, ttl=ttl)
                blocked += 1
        for fp in self.frontiers:
            if self.inside(fp['pos']) and _dist2d(pos, fp['pos']) <= rad:
                self.mark_blocked(f"frontier:{fp['id']}", now, ttl=ttl)
                blocked += 1
        return blocked

    def _is_blocked(self, key, now):
        return float(now) < self.blocked_until.get(key, -math.inf)

    def _spot_due(self, spot, now):
        last_v = spot.get('last_visited_at')
        if last_v is not None and float(now) - last_v < self.visit_cooldown_seconds:
            return False
        last_k = spot.get('last_killed_at')
        if last_k is not None and float(now) - last_k < self.respawn_estimate_seconds:
            return False
        return True

    def _pick_frontier(self, here, now, *, avoid_known_radius=0.0, only_expansion=False):
        candidates = []
        active_spots = self._active_spots()
        for fp in self.frontiers:
            key = f"frontier:{fp['id']}"
            if fp['visited'] or self._is_blocked(key, now):
                continue
            if not self.inside(fp['pos']):
                continue
            if only_expansion:
                if not fp.get('expansion'):
                    continue
                if self._recent_expand_rects and not any(
                    _in_rect(fp['pos'], r) for r in self._recent_expand_rects
                ):
                    continue
            if _dist2d(here, fp['pos']) <= self.frontier_arrival_radius:
                continue
            if avoid_known_radius > 0.0 and any(
                _dist2d(fp['pos'], s['pos']) <= avoid_known_radius for s in active_spots
            ):
                continue
            candidates.append(fp)
        if not candidates:
            return None
        # Prefer nearest unvisited frontier point for smooth sweeping, gently favoring
        # points away from already-known spots during exploration.
        def score(fp):
            d_here = _dist2d(here, fp['pos'])
            near_known_penalty = 0.0
            if active_spots:
                d_known = min(_dist2d(fp['pos'], s['pos']) for s in active_spots)
                if d_known < self.cluster_radius * 1.5:
                    near_known_penalty = 60.0
            return (d_here + near_known_penalty, fp['id'])
        return min(candidates, key=score)

    def next_destination(self, here, now, *, heading=None, heading_penalty=45.0):
        """Return the next navigation target dict, or None if no valid point exists."""
        self.mark_nearby_visited(here, now)

        if getattr(self, 'sweep_ids', None):
            # Keep the same destination across combat interruptions. Only advance
            # on arrival or a real, temporary path block; never score by proximity.
            for _ in self.sweep_ids:
                sid = self.sweep_ids[self.sweep_cursor]
                spot = self._spot_by_id(sid)
                key = f'spot:{sid}'
                if (spot and self.inside(spot['nav_pos']) and not self._is_blocked(key, now)
                        and not self._point_arrived(here, spot['nav_pos'], self.arrival_radius)):
                    return dict(kind='patrol', key=key, spot_id=sid, point=list(spot['nav_pos']),
                                spot_center=list(spot['pos']), mode='patrol', arrival_radius=self.arrival_radius)
                self.sweep_cursor = (self.sweep_cursor + 1) % len(self.sweep_ids)
            return None

        # Phase 1: Explore until `min_patrol_spots` distinct coordinates are learned.
        if self.mode == 'explore':
            fp = self._pick_frontier(here, now)
            if fp is None and self.frontiers:
                # Completed a full exploration pass; reopen frontiers not blocked.
                for item in self.frontiers:
                    if self.inside(item['pos']):
                        item['visited'] = False
                fp = self._pick_frontier(here, now)
            if fp is not None:
                return {
                    'kind': 'explore',
                    'key': f"frontier:{fp['id']}",
                    'frontier_id': fp['id'],
                    'point': list(fp['pos']),
                    'mode': 'explore',
                    'arrival_radius': self.frontier_arrival_radius,
                }
            # Fallback if no frontiers configured: cycle any non-blocked active spot.
            active_spots = self._active_spots()
            if active_spots:
                spot = min(
                    active_spots,
                    key=lambda s: (s.get('last_visited_at') or -math.inf, _dist2d(here, s['nav_pos'])),
                )
                return {
                    'kind': 'patrol',
                    'key': f"spot:{spot['id']}",
                    'spot_id': spot['id'],
                    'point': list(spot['nav_pos']),
                    'spot_center': list(spot['pos']),
                    'mode': self.mode,
                    'arrival_radius': self.arrival_radius,
                }
            return None

        # Phase 2: Patrol mode over memorized spots in TSP tour order.
        if not self.tour:
            self._replan_tour()
        tour_spots = [self._spot_by_id(sid) for sid in self.tour]
        tour_spots = [s for s in tour_spots if s is not None and self.inside(s['nav_pos'])]

        # Immediately after expanding active bounds due to scarcity, prioritize newly
        # unlocked spots or unvisited expansion frontiers so we don't circle an empty core.
        if float(now) < self._prefer_expand_until and self._recent_expand_rects:
            new_due = [
                s for s in tour_spots
                if any(_in_rect(s['nav_pos'], r) for r in self._recent_expand_rects)
                and self._spot_due(s, now)
                and not self._is_blocked(f"spot:{s['id']}", now)
                and not self._point_arrived(here, s['nav_pos'], self.arrival_radius)
            ]
            if new_due:
                chosen = min(
                    new_due,
                    key=lambda s: _dist2d(here, s['nav_pos']) + _heading_penalty(
                        here, s['nav_pos'], heading, heading_penalty
                    ),
                )
                return {
                    'kind': 'patrol',
                    'key': f"spot:{chosen['id']}",
                    'spot_id': chosen['id'],
                    'point': list(chosen['nav_pos']),
                    'spot_center': list(chosen['pos']),
                    'mode': 'patrol',
                    'arrival_radius': self.arrival_radius,
                }
            fp_exp = self._pick_frontier(
                here, now, avoid_known_radius=self.cluster_radius * 1.4, only_expansion=True
            )
            if fp_exp is not None:
                return {
                    'kind': 'explore_expand',
                    'key': f"frontier:{fp_exp['id']}",
                    'frontier_id': fp_exp['id'],
                    'point': list(fp_exp['pos']),
                    'mode': 'patrol',
                    'arrival_radius': self.frontier_arrival_radius,
                }

        due_spots = [
            s for s in tour_spots
            if self._spot_due(s, now)
            and not self._is_blocked(f"spot:{s['id']}", now)
            and not self._point_arrived(here, s['nav_pos'], self.arrival_radius)
        ]
        if due_spots:
            # Follow the planned tour starting from the spot closest to `here`,
            # choosing forward vs backward direction based on the first due spot distance.
            anchor_idx = min(
                range(len(tour_spots)),
                key=lambda i: _dist2d(here, tour_spots[i]['nav_pos']),
            )
            n = len(tour_spots)
            due_ids = {s['id'] for s in due_spots}
            fwd = next((tour_spots[(anchor_idx + step) % n] for step in range(1, n + 1)
                        if tour_spots[(anchor_idx + step) % n]['id'] in due_ids), None)
            bwd = next((tour_spots[(anchor_idx - step) % n] for step in range(1, n + 1)
                        if tour_spots[(anchor_idx - step) % n]['id'] in due_ids), None)
            if fwd is not None and bwd is not None:
                fwd_cost = _dist2d(here, fwd['nav_pos']) + _heading_penalty(
                    here, fwd['nav_pos'], heading, heading_penalty
                )
                bwd_cost = _dist2d(here, bwd['nav_pos']) + _heading_penalty(
                    here, bwd['nav_pos'], heading, heading_penalty
                )
                chosen = fwd if fwd_cost <= bwd_cost else bwd
            else:
                chosen = fwd or bwd or due_spots[0]
            return {
                'kind': 'patrol',
                'key': f"spot:{chosen['id']}",
                'spot_id': chosen['id'],
                'point': list(chosen['nav_pos']),
                'spot_center': list(chosen['pos']),
                'mode': 'patrol',
                'arrival_radius': self.arrival_radius,
            }

        # All memorized spots are recently cleared / on respawn cooldown:
        # auto-expand to unexplored sectors inside the rectangle to grow supply.
        if self.expand_when_cooling:
            fp = self._pick_frontier(here, now, avoid_known_radius=self.cluster_radius * 1.4)
            if fp is not None:
                return {
                    'kind': 'explore_expand',
                    'key': f"frontier:{fp['id']}",
                    'frontier_id': fp['id'],
                    'point': list(fp['pos']),
                    'mode': 'patrol',
                    'arrival_radius': self.frontier_arrival_radius,
                }

        # Entire rectangle explored and all spots cooling: sweep the whole loop
        # oldest-visited first (respecting visit cooldown when other spots exist)
        # so a never-killed/blocked spot (last_killed_at=None) cannot hijack patrol
        # into a 2-spot ping-pong.
        fallback = [
            s for s in tour_spots
            if not self._is_blocked(f"spot:{s['id']}", now)
            and not self._point_arrived(here, s['nav_pos'], self.arrival_radius)
        ]
        if fallback:
            stale = [
                s for s in fallback
                if s.get('last_visited_at') is None
                or float(now) - float(s['last_visited_at']) >= self.visit_cooldown_seconds
            ]
            pool = stale or fallback
            chosen = min(
                pool,
                key=lambda s: (
                    s.get('last_visited_at') if s.get('last_visited_at') is not None else -math.inf,
                    s.get('last_killed_at') if s.get('last_killed_at') is not None else math.inf,
                    _dist2d(here, s['nav_pos']),
                ),
            )
            return {
                'kind': 'patrol_respawn',
                'key': f"spot:{chosen['id']}",
                'spot_id': chosen['id'],
                'point': list(chosen['nav_pos']),
                'spot_center': list(chosen['pos']),
                'mode': 'patrol',
                'arrival_radius': self.arrival_radius,
            }

        # Last resort: any unblocked active frontier even if previously visited.
        if self.frontiers:
            avail = [
                fp for fp in self.frontiers
                if self.inside(fp['pos'])
                and not self._is_blocked(f"frontier:{fp['id']}", now)
                and not self._point_arrived(here, fp['pos'], self.frontier_arrival_radius)
            ]
            if avail:
                fp = min(avail, key=lambda f: (f.get('last_visited_at') or -math.inf, _dist2d(here, f['pos'])))
                return {
                    'kind': 'explore_expand',
                    'key': f"frontier:{fp['id']}",
                    'frontier_id': fp['id'],
                    'point': list(fp['pos']),
                    'mode': self.mode,
                    'arrival_radius': self.frontier_arrival_radius,
                }
        return None

    def to_dict(self):
        return {
            'bounds': list(self.bounds),
            'active_rects': [list(r) for r in self.active_rects],
            'mode': self.mode,
            'min_patrol_spots': self.min_patrol_spots,
            'cluster_radius': self.cluster_radius,
            'spot_radius': self.spot_radius,
            'attack_radius': self.attack_radius,
            'arrival_radius': self.arrival_radius,
            'respawn_estimate_seconds': self.respawn_estimate_seconds,
            'tour': list(self.tour),
            **({'sweep_ids': list(self.sweep_ids)} if getattr(self, 'sweep_ids', None) else {}),
            'tour_yards': round(self.tour_length(), 1),
            'mode_transitions': list(self.mode_transitions),
            'spots': [dict(s) for s in self.spots],
            'active_spots': len(self._active_spots()),
            'frontiers_total': len(self.frontiers),
            'frontiers_visited': sum(1 for fp in self.frontiers if fp['visited']),
        }

    @classmethod
    def from_dict(cls, data, *, frontier_points=None, liquid=None):
        mem = cls(
            data['bounds'],
            min_patrol_spots=data.get('min_patrol_spots', 5),
            cluster_radius=data.get('cluster_radius', 18.0),
            spot_radius=data.get('spot_radius', 20.0),
            attack_radius=data.get('attack_radius', 30.0),
            respawn_estimate_seconds=data.get('respawn_estimate_seconds', 240.0),
            frontier_points=frontier_points,
            liquid=liquid,
        )
        for s in data.get('spots', []):
            # Reset run-local timestamps on reload so spots start ready for patrol.
            mem.spots.append({
                'id': int(s['id']),
                'pos': [float(v) for v in s['pos']],
                'nav_pos': [float(v) for v in s.get('nav_pos', s['pos'])],
                'first_seen_at': 0.0,
                'last_seen_at': 0.0,
                'last_visited_at': None,
                'last_killed_at': None,
                'kills': int(s.get('kills', 0)),
                'seen_count': int(s.get('seen_count', 1)),
                'entries': list(s.get('entries', [])),
                'levels': list(s.get('levels', [])),
                'last_guid': s.get('last_guid'),
            })
        if mem.spots:
            mem._replan_tour()
        if data.get('sweep_ids'):
            mem.sweep_ids = tuple(data['sweep_ids'])
            if set(mem.sweep_ids) != {s['id'] for s in mem.spots}.intersection(mem.sweep_ids) or len(set(mem.sweep_ids)) != len(mem.sweep_ids):
                raise ValueError('invalid sweep waypoint IDs')
            mem.sweep_cursor = 0
        if len(mem._active_spots()) >= mem.min_patrol_spots:
            mem.mode = 'patrol'
        return mem
