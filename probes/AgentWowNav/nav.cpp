// Read-only navmesh experiment inspired by the author's published helper.
// Does not connect to the game or move any character.
#include "DetourNavMesh.h"
#include "DetourNavMeshQuery.h"
#include "DetourAlloc.h"
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <stdexcept>
#include <vector>

struct TileHeader {
    uint32_t magic, detour, mmap, size;
    unsigned char remainder[40];
};
static_assert(sizeof(TileHeader) == 56);

static double number(const char* text) {
    char* end = nullptr;
    double value = std::strtod(text, &end);
    if (!end || *end || !std::isfinite(value)) throw std::runtime_error("invalid coordinate");
    return value;
}

// Experimental A/B only: same furthest-common-poly merge used by
// AzerothCore PathGenerator::FixupCorridor. Default production path unchanged.
static bool fixCorridor(std::vector<dtPolyRef>& path, const dtPolyRef* visited, int count) {
    int commonPath=-1, commonVisited=-1;
    for(int i=int(path.size())-1;i>=0 && commonPath<0;--i)
        for(int j=count-1;j>=0;--j)
            if(path[i]==visited[j]) { commonPath=i;commonVisited=j;break; }
    if(commonPath<0)return false;
    std::vector<dtPolyRef> merged;
    for(int j=count-1;j>=commonVisited;--j)merged.push_back(visited[j]);
    merged.insert(merged.end(),path.begin()+commonPath+1,path.end());
    if(merged.size()>4096)return false;
    path.swap(merged);
    return true;
}

// Steep walkable slopes (35-49 deg) can have Recast coarse-voxel Z float
// 1.0-2.3 yd above/below real .map terrain at the exact same XY (dxy ~= 0).
// Keep horizontal projection strictly bounded (dxy <= 0.6 yd) when permitting
// steep-slope vertical voxel offset (|dz| <= 2.5 yd), and preserve the strict
// 1.0 yd 3D gate whenever horizontal projection shifts beyond 0.6 yd.
static bool endpointProjectionOk(const float* req, const float* proj) {
    const float dxy = std::hypot(req[0] - proj[0], req[2] - proj[2]);
    const float dz = std::abs(req[1] - proj[1]);
    if (dxy <= 0.6f) return dz <= 2.5f;
    return std::hypot(dxy, dz) <= 1.f;
}

static unsigned short navIncludeFlags() {
    if (const char* v = std::getenv("AGENT_WOW_NAV_INCLUDE_FLAGS")) {
        int n = std::atoi(v);
        if (n > 0 && n <= 0xFFFF) return static_cast<unsigned short>(n);
    }
    return 1;
}

static unsigned short polyFlagsOf(const dtNavMesh* mesh, dtPolyRef ref) {
    const dtMeshTile* tile = nullptr;
    const dtPoly* poly = nullptr;
    if (ref && dtStatusSucceed(mesh->getTileAndPolyByRef(ref, &tile, &poly)) && poly)
        return poly->flags;
    return 0;
}

// Keep dry-land endpointProjectionOk strictly unchanged. For authorized
// NAV_WATER(8)/NAV_SLIME(4) polygons, AzerothCore mmaps place water polygons
// at liquid_level rather than on the riverbed; allow vertical projection up
// from a submerged position directly beneath the water surface (dxy <= 0.6 yd,
// 0 <= proj.y - req.y <= 40 yd). Never relaxes dry land, cliffs, bridges, or
// points floating above water.
static bool waterColumnProjectionOk(const float* req, const float* proj, unsigned short polyFlags) {
    if (endpointProjectionOk(req, proj)) return true;
    if ((polyFlags & (4u | 8u)) == 0) return false;
    const float dxy = std::hypot(req[0] - proj[0], req[2] - proj[2]);
    const float dzUp = proj[1] - req[1];
    return dxy <= 0.6f && dzUp >= 0.0f && dzUp <= 40.0f;
}

static bool findEndpointPoly(const dtNavMeshQuery* query, const dtNavMesh* mesh,
                             const float* pt, const dtQueryFilter* filter,
                             unsigned short includeFlags, dtPolyRef& ref, float* proj) {
    float ext[3] = {5.f, 12.f, 5.f};
    ref = 0;
    const bool ok = dtStatusSucceed(query->findNearestPoly(pt, ext, filter, &ref, proj)) && ref != 0;
    if (ok && waterColumnProjectionOk(pt, proj, polyFlagsOf(mesh, ref)))
        return true;
    const unsigned short waterMask = static_cast<unsigned short>(includeFlags & (4u | 8u));
    if (!waterMask) return ok;
    dtQueryFilter waterFilter;
    waterFilter.setIncludeFlags(waterMask);
    waterFilter.setExcludeFlags(0);
    float waterExt[3] = {0.6f, 40.f, 0.6f};
    dtPolyRef wref = 0;
    float wproj[3]{};
    if (dtStatusSucceed(query->findNearestPoly(pt, waterExt, &waterFilter, &wref, wproj))
        && wref && waterColumnProjectionOk(pt, wproj, polyFlagsOf(mesh, wref))) {
        ref = wref;
        std::copy(wproj, wproj + 3, proj);
        return true;
    }
    return ok;
}

// When findPath fails from a trapped underwater riverbed polygon (e.g. a deep
// basin floor disconnected from shore by steep underwater banks), check for an
// authorized NAV_WATER/NAV_SLIME surface polygon directly overhead (dxy <= 0.6 yd,
// strictly above current polygon) so a submerged character can swim straight up.
static bool findOverheadWaterPoly(const dtNavMeshQuery* query, const dtNavMesh* mesh,
                                  const float* pt, unsigned short includeFlags,
                                  dtPolyRef curRef, const float* curProj,
                                  dtPolyRef& outRef, float* outProj) {
    const unsigned short waterMask = static_cast<unsigned short>(includeFlags & (4u | 8u));
    if (!waterMask) return false;
    dtQueryFilter waterFilter;
    waterFilter.setIncludeFlags(waterMask);
    waterFilter.setExcludeFlags(0);
    float waterExt[3] = {0.6f, 40.f, 0.6f};
    dtPolyRef wref = 0;
    float wproj[3]{};
    if (dtStatusFailed(query->findNearestPoly(pt, waterExt, &waterFilter, &wref, wproj)) || !wref)
        return false;
    if (wref == curRef) return false;
    if ((polyFlagsOf(mesh, wref) & waterMask) == 0) return false;
    if (wproj[1] <= curProj[1] + 0.5f) return false;
    if (!waterColumnProjectionOk(pt, wproj, polyFlagsOf(mesh, wref))) return false;
    outRef = wref;
    std::copy(wproj, wproj + 3, outProj);
    return true;
}

static bool arePolysAdjacent(const dtNavMesh* mesh, dtPolyRef fromRef, dtPolyRef toRef) {
    if (fromRef == toRef) return true;
    const dtMeshTile* tile = nullptr;
    const dtPoly* poly = nullptr;
    if (dtStatusFailed(mesh->getTileAndPolyByRef(fromRef, &tile, &poly)) || !tile || !poly)
        return false;
    const dtPolyRef base = mesh->getPolyRefBase(tile);
    for (int i = 0; i < poly->vertCount; ++i) {
        const unsigned short nei = poly->neis[i];
        if (nei && !(nei & DT_EXT_LINK) && (base | static_cast<dtPolyRef>(nei - 1)) == toRef)
            return true;
    }
    for (unsigned int link = poly->firstLink; link != DT_NULL_LINK; link = tile->links[link].next) {
        if (tile->links[link].ref == toRef) return true;
    }
    return false;
}

// Recover Detour moveAlongSurface boundary misses on inter-tile / portal seams
// (where dtPointInPolygon returns false on both sides of a ~0.0002 yd tile crack,
// either yielding nv=0 or snapping back to a distant wall edge). Strictly walks
// forward along verified, filter-passing adjacent polygons in the planned corridor,
// requiring sub-centimeter horizontal agreement (<= 0.005 yd), bounded Recast
// tile-border Z quantization (<= 0.5 yd to goal, <= 2.0 yd from current), and
// every intermediate polygon staying within the local micro-step radius.
static bool recoverCorridorSeamStep(const dtNavMesh* mesh, const dtNavMeshQuery* query,
                                    const dtQueryFilter& filter,
                                    const dtPolyRef* corridor, int corridorLen, int curIdx,
                                    dtPolyRef currentRef, const float* current, const float* goal,
                                    float* reached, dtPolyRef* visited, int& nv, int maxVisited) {
    if (curIdx < 0 || curIdx >= corridorLen || corridor[curIdx] != currentRef) return false;
    const float stepDist2d = std::hypot(goal[0] - current[0], goal[2] - current[2]);
    const int maxK = std::min(corridorLen - 1, std::min(curIdx + 12, curIdx + maxVisited - 1));
    int bestK = -1;
    float bestPt[3]{};
    for (int k = curIdx; k <= maxK; ++k) {
        if (k > curIdx) {
            if (!arePolysAdjacent(mesh, corridor[k - 1], corridor[k])) break;
            const dtMeshTile* t = nullptr;
            const dtPoly* p = nullptr;
            if (dtStatusFailed(mesh->getTileAndPolyByRef(corridor[k], &t, &p))
                || !filter.passFilter(corridor[k], t, p))
                break;
        }
        float cand[3]{};
        bool over = false;
        if (dtStatusFailed(query->closestPointOnPoly(corridor[k], goal, cand, &over))) break;
        const float d2 = std::hypot(cand[0] - goal[0], cand[2] - goal[2]);
        if (d2 > stepDist2d + 0.15f) break;
        if (std::abs(cand[1] - current[1]) > 2.0f) break;
        if (d2 <= 0.005f
            && std::abs(cand[1] - goal[1]) <= 0.5f
            && std::hypot(cand[0] - current[0], cand[2] - current[2]) <= stepDist2d + 0.01f) {
            bestK = k;
            std::copy(cand, cand + 3, bestPt);
        }
    }
    if (bestK < curIdx) return false;
    nv = bestK - curIdx + 1;
    for (int m = 0; m < nv; ++m) visited[m] = corridor[curIdx + m];
    std::copy(bestPt, bestPt + 3, reached);
    return true;
}

int main(int argc, char** argv) {
    try {
        if(argc==2 && std::strcmp(argv[1],"--corridor-self-test")==0) {
            std::vector<dtPolyRef> p{1,2,3,4};dtPolyRef v[]{1,5,2};
            if(!fixCorridor(p,v,3)||p!=std::vector<dtPolyRef>({2,3,4}))
                throw std::runtime_error("common suffix merge test failed");
            std::vector<dtPolyRef> q{1,2,3};dtPolyRef outside[]{8,9};
            if(fixCorridor(q,outside,2)||q!=std::vector<dtPolyRef>({1,2,3}))
                throw std::runtime_error("disjoint layer rejection test failed");
            std::vector<dtPolyRef> large(4096);for(int i=0;i<4096;++i)large[i]=i+1;
            dtPolyRef overflow[]{1,9000,9001};auto original=large;
            if(fixCorridor(large,overflow,3)||large!=original)
                throw std::runtime_error("capacity rejection test failed");
            float z0[3]{0,0,0}, steepOk[3]{0,2.14f,0}, steepEdge[3]{0.55f,2.45f,0},
                  overhangBad[3]{0,2.6f,0}, wallShiftBad[3]{0.7f,0.8f,0}, farHorizBad[3]{1.05f,0,0},
                  waterSubOk[3]{0.2f,15.0f,0}, waterDeepOk[3]{0,39.5f,0}, waterTooDeepBad[3]{0,41.0f,0},
                  waterAboveBad[3]{0,-5.0f,0}, waterSideBad[3]{1.2f,5.0f,0};
            if(!endpointProjectionOk(z0,steepOk) || !endpointProjectionOk(z0,steepEdge)
               || endpointProjectionOk(z0,overhangBad) || endpointProjectionOk(z0,wallShiftBad)
               || endpointProjectionOk(z0,farHorizBad))
                throw std::runtime_error("endpoint projection gate self-test failed");
            if(!waterColumnProjectionOk(z0,waterSubOk,8) || !waterColumnProjectionOk(z0,waterDeepOk,8)
               || waterColumnProjectionOk(z0,waterSubOk,1) || waterColumnProjectionOk(z0,overhangBad,1)
               || waterColumnProjectionOk(z0,waterTooDeepBad,8) || waterColumnProjectionOk(z0,waterAboveBad,8)
               || waterColumnProjectionOk(z0,waterSideBad,8))
                throw std::runtime_error("water column projection gate self-test failed");
            std::puts("corridor self-test PASS: merge, disjoint refs, capacity");return 0;
        }
        if (argc != 9) throw std::runtime_error("usage: nav <mmaps-directory> <map-id> <x y z> <x y z>");
        std::filesystem::path root(argv[1]);
        int map = static_cast<int>(number(argv[2]));
        if (map < 0 || map > 999) throw std::runtime_error("map out of range");
        char name[64];
        std::snprintf(name, sizeof(name), "%03d.mmap", map);
        std::ifstream paramsFile(root / name, std::ios::binary);
        dtNavMeshParams params{};
        if (!paramsFile.read(reinterpret_cast<char*>(&params), sizeof(params))) throw std::runtime_error("missing or truncated mmap parameters");
        std::unique_ptr<dtNavMesh, decltype(&dtFreeNavMesh)> mesh(dtAllocNavMesh(), dtFreeNavMesh);
        if (!mesh || dtStatusFailed(mesh->init(&params))) throw std::runtime_error("navmesh init failed");
        // WoW (x,y,z) -> Detour (y,z,x).
        float a[3] = {float(number(argv[4])), float(number(argv[5])), float(number(argv[3]))};
        float b[3] = {float(number(argv[7])), float(number(argv[8])), float(number(argv[6]))};
        auto grid = [](float v) { return int(32 - v / 533.333333); };
        int ax = grid(a[2]), ay = grid(a[0]), bx = grid(b[2]), by = grid(b[0]);
        if (std::abs(ax-bx) > 8 || std::abs(ay-by) > 8) throw std::runtime_error("probe only supports bounded local routes");
        int loaded = 0, missing = 0;
        for (int x = std::max(0, std::min(ax,bx)-3); x <= std::min(63, std::max(ax,bx)+3); ++x) {
            for (int y = std::max(0, std::min(ay,by)-3); y <= std::min(63, std::max(ay,by)+3); ++y) {
                std::snprintf(name, sizeof(name), "%03d%02d%02d.mmtile", map, x, y);
                std::ifstream tile(root / name, std::ios::binary);
                if (!tile) { ++missing; continue; }
                TileHeader h{};
                if (!tile.read(reinterpret_cast<char*>(&h), sizeof(h)) || h.magic != 0x4d4d4150 || h.mmap != 19 || h.detour != DT_NAVMESH_VERSION || h.size < sizeof(dtMeshHeader) || h.size > (16u<<20)) throw std::runtime_error("tile header/version mismatch");
                auto data = static_cast<unsigned char*>(dtAlloc(h.size, DT_ALLOC_PERM));
                if (!data) throw std::runtime_error("allocation failed");
                if (!tile.read(reinterpret_cast<char*>(data), h.size)) { dtFree(data); throw std::runtime_error("truncated tile"); }
                if (dtStatusFailed(mesh->addTile(data, h.size, DT_TILE_FREE_DATA, 0, nullptr))) { dtFree(data); throw std::runtime_error("Detour tile rejected"); }
                ++loaded;
            }
        }
        std::unique_ptr<dtNavMeshQuery, decltype(&dtFreeNavMeshQuery)> query(dtAllocNavMeshQuery(), dtFreeNavMeshQuery);
        if (!query || dtStatusFailed(query->init(mesh.get(),65535))) throw std::runtime_error("query init failed");
        dtQueryFilter filter;
        // AzerothCore MapDefines.h: GROUND=1, MAGMA=2, SLIME=4, WATER=8.
        // Defaults to ground-only (1) unless AGENT_WOW_NAV_INCLUDE_FLAGS authorizes water/slime.
        const unsigned short includeFlags = navIncludeFlags();
        filter.setIncludeFlags(includeFlags);
        filter.setExcludeFlags(0);
        float pa[3]{}, pb[3]{};
        dtPolyRef ra=0, rb=0;
        if (!findEndpointPoly(query.get(), mesh.get(), a, &filter, includeFlags, ra, pa)
            || !findEndpointPoly(query.get(), mesh.get(), b, &filter, includeFlags, rb, pb) || !ra || !rb)
            throw std::runtime_error("no endpoint polygon");
        if(std::getenv("AGENT_WOW_NAV_CORRIDOR_AB")) {
            if(!waterColumnProjectionOk(a, pa, polyFlagsOf(mesh.get(), ra))
               || !waterColumnProjectionOk(b, pb, polyFlagsOf(mesh.get(), rb)))
                throw std::runtime_error("experimental endpoint projection exceeds 1 yard; arrival not authorized");
        }
        dtPolyRef polygons[4096]; int n=0;
        dtStatus pathStatus = query->findPath(ra,rb,pa,pb,&filter,polygons,&n,4096);
        auto pathIncomplete = [&](dtStatus st, int cnt, dtPolyRef goalRef) {
            return dtStatusFailed(st) || dtStatusDetail(st,DT_BUFFER_TOO_SMALL)
                   || dtStatusDetail(st,DT_OUT_OF_NODES) || !cnt || polygons[cnt-1]!=goalRef;
        };
        if (pathIncomplete(pathStatus, n, rb) && (includeFlags & (4u | 8u))) {
            dtPolyRef wra = ra, wrb = rb;
            float wpa[3] = {pa[0], pa[1], pa[2]}, wpb[3] = {pb[0], pb[1], pb[2]};
            bool lifted = findOverheadWaterPoly(query.get(), mesh.get(), a, includeFlags, ra, pa, wra, wpa);
            lifted = findOverheadWaterPoly(query.get(), mesh.get(), b, includeFlags, rb, pb, wrb, wpb) || lifted;
            if (lifted) {
                int wn = 0;
                dtStatus wStatus = query->findPath(wra, wrb, wpa, wpb, &filter, polygons, &wn, 4096);
                if (!pathIncomplete(wStatus, wn, wrb)) {
                    ra = wra; rb = wrb;
                    std::copy(wpa, wpa + 3, pa); std::copy(wpb, wpb + 3, pb);
                    pathStatus = wStatus; n = wn;
                }
            }
        }
        if (pathIncomplete(pathStatus, n, rb)) {
            // Diagnostic only: never turn the reachable prefix into a complete
            // route or dispatch it as arrival evidence.
            float partial[3]{};
            if (n && dtStatusSucceed(query->closestPointOnPoly(polygons[n-1],pb,partial,nullptr)))
                std::fprintf(stderr,"partial endpoint WoW %.5f %.5f %.5f; polygons=%d status=%u\n",partial[2],partial[0],partial[1],n,unsigned(pathStatus));
            throw std::runtime_error("incomplete path");
        }
        float pts[4096*3]; unsigned char flags[4096]; dtPolyRef refs[4096]; int count=0;
        dtStatus straight = query->findStraightPath(pa,pb,polygons,n,pts,flags,refs,&count,4096,DT_STRAIGHTPATH_ALL_CROSSINGS);
        if (std::getenv("AGENT_WOW_NAV_DIAGNOSTIC"))
            for(int i=0;i<count;++i)
                std::fprintf(stderr,"route vertex %d WoW %.5f %.5f %.5f\n",i,pts[3*i+2],pts[3*i],pts[3*i+1]);
        if (dtStatusFailed(straight) || dtStatusDetail(straight,DT_BUFFER_TOO_SMALL) || !count) throw std::runtime_error("straight path failed or truncated");
        // Straight-path portal vertices may carry interpolated polygon-edge
        // heights rather than the local detail-mesh surface. Snap each vertex
        // to its own nearby surface before handing it to a movement controller.
        for (int i=0;i<count;++i) {
            dtPolyRef ref=0;float projected[3]{};
            float localExt[3]={0.15f,4.f,0.15f};
            if (dtStatusFailed(query->findNearestPoly(&pts[i*3],localExt,&filter,&ref,projected)) || !ref)
                throw std::runtime_error("waypoint surface projection failed");
            if (std::abs(projected[0]-pts[i*3])>.2f || std::abs(projected[2]-pts[i*3+2])>.2f)
                throw std::runtime_error("waypoint surface projection shifted horizontally");
            pts[i*3+1]=projected[1];
        }
        // Walk small steps on connected surfaces instead of re-projecting each
        // sample globally (which can jump between overlapping height layers).
        std::vector<float> surface;
        int boundarySnaps=0;
        const bool updateCorridor = std::getenv("AGENT_WOW_NAV_CORRIDOR_AB") != nullptr;
        std::vector<dtPolyRef> workingCorridor(polygons,polygons+n);
        int corridorUpdates=0;
        float current[3]={pa[0],pa[1],pa[2]}; dtPolyRef currentRef=ra;
        surface.insert(surface.end(),current,current+3);
        for(int i=1;i<count;++i) {
            float* end=&pts[i*3];
            float dx=end[0]-current[0], dz=end[2]-current[2];
            int steps=std::max(1,int(std::ceil(std::sqrt(dx*dx+dz*dz)/0.5f)));
            float origin[3]={current[0],current[1],current[2]};
            for(int j=1;j<=steps;++j) {
                float goal[3]; for(int k=0;k<3;++k) goal[k]=origin[k]+(end[k]-origin[k])*float(j)/steps;
                float reached[3];dtPolyRef visited[64];int nv=0;
                dtStatus s=query->moveAlongSurface(currentRef,current,goal,&filter,reached,visited,&nv,64);
                if(dtStatusSucceed(s) && !dtStatusDetail(s,DT_BUFFER_TOO_SMALL)
                   && (nv==0 || std::hypot(reached[0]-goal[0],reached[2]-goal[2])>0.1f)) {
                    const dtPolyRef* corrPtr = updateCorridor ? workingCorridor.data() : polygons;
                    const int corrLen = updateCorridor ? int(workingCorridor.size()) : n;
                    int curIdx = -1;
                    if (updateCorridor) {
                        if (!workingCorridor.empty() && workingCorridor.front()==currentRef) curIdx = 0;
                    } else {
                        for (int ci=0; ci<n; ++ci) { if (polygons[ci]==currentRef) { curIdx=ci; break; } }
                    }
                    if (recoverCorridorSeamStep(mesh.get(), query.get(), filter, corrPtr, corrLen, curIdx,
                                                currentRef, current, goal, reached, visited, nv, 64)) {
                        ++boundarySnaps;
                    }
                }
                if(dtStatusFailed(s)||dtStatusDetail(s,DT_BUFFER_TOO_SMALL)||!nv)
                    throw std::runtime_error("surface walk failed");
                if(updateCorridor) {
                    if(!fixCorridor(workingCorridor,visited,nv) || workingCorridor.front()!=visited[nv-1])
                        throw std::runtime_error("experimental corridor merge failed");
                    ++corridorUpdates;
                }
                for(int v=0;!updateCorridor && v<nv;++v)
                    if(std::find(polygons,polygons+n,visited[v])==polygons+n) {
                        // Only accept an endpoint boundary tie: the entire
                        // move prefix remains in the corridor, and the last
                        // polygon projects to the SAME point/height as the
                        // current corridor polygon. Do not follow the outside
                        // polygon on the next sample.
                        float onCurrent[3]{},onOther[3]{};bool overCurrent=false,overOther=false;
                        bool adjacent=false;
                        const dtMeshTile* tile=nullptr;const dtPoly* poly=nullptr;
                        if(dtStatusSucceed(mesh->getTileAndPolyByRef(currentRef,&tile,&poly)))
                            for(unsigned int link=poly->firstLink;link!=DT_NULL_LINK;link=tile->links[link].next)
                                if(tile->links[link].ref==visited[v])adjacent=true;
                        if(j==steps && v==nv-1 && adjacent
                           && dtStatusSucceed(query->closestPointOnPoly(currentRef,goal,onCurrent,&overCurrent))
                           && dtStatusSucceed(query->closestPointOnPoly(visited[v],goal,onOther,&overOther))
                           && std::hypot(onCurrent[0]-goal[0],onCurrent[2]-goal[2])<=.001f
                           && std::hypot(onOther[0]-goal[0],onOther[2]-goal[2])<=.001f
                           && std::abs(onOther[1]-onCurrent[1])<=.01f) {
                            std::copy(onCurrent,onCurrent+3,reached);
                            visited[nv-1]=currentRef;
                            ++boundarySnaps;
                            continue;
                        }
                        std::fprintf(stderr,"surface diagnostic: waypoint=%d sample=%d visited=%llu current=%llu wow_current=[%.5f,%.5f,%.5f] wow_goal=[%.5f,%.5f,%.5f]\n",
                            i,j,(unsigned long long)visited[v],(unsigned long long)currentRef,
                             current[2],current[0],current[1],goal[2],goal[0],goal[1]);
                        float other[3];bool inside=false;
                        query->closestPointOnPoly(visited[v],goal,other,&inside);
                        std::fprintf(stderr,"off-corridor projected height=%.6f inside=%d\n",other[1],inside);
                        for(int k=0;k<n;++k) {
                            float p[3];bool over=false;
                            if(dtStatusFailed(query->closestPointOnPoly(polygons[k],goal,p,&over)))continue;
                            float d=std::hypot(p[0]-goal[0],p[2]-goal[2]);
                            if(d<.2f)std::fprintf(stderr,"corridor candidate index=%d ref=%llu horizontal=%.8f height=%.6f inside=%d\n",
                                k,(unsigned long long)polygons[k],d,p[1],over);
                        }
                        throw std::runtime_error("surface walk left planned corridor");
                    }
                if(std::hypot(reached[0]-goal[0],reached[2]-goal[2])>0.1f)
                    throw std::runtime_error("surface walk blocked before sample");
                currentRef=visited[nv-1];float height=0;
                if(dtStatusFailed(query->getPolyHeight(currentRef,reached,&height))) {
                    // Portal boundary floating-point error: constrain the fix to
                    // the SAME visited polygon, never search another floor.
                    float closest[3];bool over=false;
                    if(dtStatusFailed(query->closestPointOnPoly(currentRef,reached,closest,&over))
                       ||std::hypot(closest[0]-reached[0],closest[2]-reached[2])>0.1f)
                        throw std::runtime_error("surface height unavailable");
                    std::copy(closest,closest+3,reached);height=closest[1];
                }
                reached[1]=height;
                if(std::abs(reached[1]-current[1])>2.f)
                    throw std::runtime_error("surface sample vertical discontinuity");
                std::copy(reached,reached+3,current);
                surface.insert(surface.end(),current,current+3);
            }
        }
        if(updateCorridor && !waterColumnProjectionOk(b, current, polyFlagsOf(mesh.get(), currentRef)))
            throw std::runtime_error("experimental sampled endpoint differs from request; arrival not authorized");
        std::printf("{\"status\":\"PASS\",\"map\":%d,\"loaded_tiles\":%d,\"missing_tiles\":%d,\"path_polygons\":%d,\"waypoints\":[",map,loaded,missing,n);
        for (int i=0;i<count;++i) std::printf("%s[%.5f,%.5f,%.5f]",i?",":"",pts[3*i+2],pts[3*i],pts[3*i+1]);
        std::printf("],\"experimental_corridor_updates\":%d,\"boundary_snaps\":%d,\"surface_samples\":[",corridorUpdates,boundarySnaps);
        for(size_t i=0;i<surface.size()/3;++i)
            std::printf("%s[%.5f,%.5f,%.5f]",i?",":"",surface[i*3+2],surface[i*3],surface[i*3+1]);
        std::printf("]}\n");
        return 0;
    } catch (const std::exception& e) {
        std::fprintf(stderr,"navigation probe: %s\n",e.what());
        return 1;
    }
}
