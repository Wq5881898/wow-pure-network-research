// Standalone C++17 read-only VMAP_4.8 raycaster for AzerothCore 3.3.5a.
// Supports resident JSONL batch height queries (with world-space surface normal
// and slope angle) and line-of-sight queries, with lazy tile loading and LRU
// WorldModel caching. Zero external dependencies.

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iomanip>
#include <iostream>
#include <limits>
#include <list>
#include <memory>
#include <sstream>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace vmap {

static constexpr float GRID_SIZE = 533.33333f;
static constexpr float MAP_HALF = 32.0f * GRID_SIZE;
static constexpr float PI_F = 3.14159265358979323846f;
static constexpr char VMAP_MAGIC[8] = {'V', 'M', 'A', 'P', '_', '4', '.', '8'};

static constexpr uint32_t MOD_M2 = 1u;
static constexpr uint32_t MOD_HAS_BOUND = 1u << 2;

struct Vec3 {
    float x = 0.0f, y = 0.0f, z = 0.0f;
    float operator[](int i) const { return i == 0 ? x : (i == 1 ? y : z); }
    float& operator[](int i) { return i == 0 ? x : (i == 1 ? y : z); }
    Vec3 operator+(const Vec3& o) const { return {x + o.x, y + o.y, z + o.z}; }
    Vec3 operator-(const Vec3& o) const { return {x - o.x, y - o.y, z - o.z}; }
    Vec3 operator*(float s) const { return {x * s, y * s, z * s}; }
};

inline float dot(const Vec3& a, const Vec3& b) {
    return a.x * b.x + a.y * b.y + a.z * b.z;
}

inline Vec3 cross(const Vec3& a, const Vec3& b) {
    return {a.y * b.z - a.z * b.y,
            a.z * b.x - a.x * b.z,
            a.x * b.y - a.y * b.x};
}

inline float length(const Vec3& v) {
    return std::sqrt(dot(v, v));
}

inline Vec3 normalize(const Vec3& v) {
    float l = length(v);
    if (l < 1e-8f) return {0.0f, 0.0f, 1.0f};
    return v * (1.0f / l);
}

struct Mat3 {
    float m[3][3] = {{1, 0, 0}, {0, 1, 0}, {0, 0, 1}};

    Vec3 operator*(const Vec3& v) const {
        return {
            m[0][0] * v.x + m[0][1] * v.y + m[0][2] * v.z,
            m[1][0] * v.x + m[1][1] * v.y + m[1][2] * v.z,
            m[2][0] * v.x + m[2][1] * v.y + m[2][2] * v.z,
        };
    }

    Mat3 operator*(const Mat3& o) const {
        Mat3 r;
        for (int i = 0; i < 3; ++i) {
            for (int j = 0; j < 3; ++j) {
                r.m[i][j] = m[i][0] * o.m[0][j] + m[i][1] * o.m[1][j] + m[i][2] * o.m[2][j];
            }
        }
        return r;
    }

    Mat3 transpose() const {
        Mat3 r;
        for (int i = 0; i < 3; ++i)
            for (int j = 0; j < 3; ++j)
                r.m[i][j] = m[j][i];
        return r;
    }

    // Matches G3D::Matrix3::fromEulerAnglesZYX(fYAngle, fPAngle, fRAngle)
    static Mat3 fromEulerAnglesZYX(float yAngle, float pAngle, float rAngle) {
        float cz = std::cos(yAngle), sz = std::sin(yAngle);
        Mat3 kz;
        kz.m[0][0] = cz;  kz.m[0][1] = -sz; kz.m[0][2] = 0;
        kz.m[1][0] = sz;  kz.m[1][1] = cz;  kz.m[1][2] = 0;
        kz.m[2][0] = 0;   kz.m[2][1] = 0;   kz.m[2][2] = 1;

        float cy = std::cos(pAngle), sy = std::sin(pAngle);
        Mat3 ky;
        ky.m[0][0] = cy;  ky.m[0][1] = 0;   ky.m[0][2] = sy;
        ky.m[1][0] = 0;   ky.m[1][1] = 1;   ky.m[1][2] = 0;
        ky.m[2][0] = -sy; ky.m[2][1] = 0;   ky.m[2][2] = cy;

        float cx = std::cos(rAngle), sx = std::sin(rAngle);
        Mat3 kx;
        kx.m[0][0] = 1;   kx.m[0][1] = 0;   kx.m[0][2] = 0;
        kx.m[1][0] = 0;   kx.m[1][1] = cx;  kx.m[1][2] = -sx;
        kx.m[2][0] = 0;   kx.m[2][1] = sx;  kx.m[2][2] = cx;

        return kz * (ky * kx);
    }
};

struct AABox {
    Vec3 lo;
    Vec3 hi;
};

struct Ray {
    Vec3 origin;
    Vec3 dir;
};

struct HitInfo {
    bool hit = false;
    float dist = 0.0f;
    Vec3 normal{0.0f, 0.0f, 1.0f};
    const std::string* model_name = nullptr;
};

inline uint32_t floatToBits(float f) {
    uint32_t u = 0;
    std::memcpy(&u, &f, sizeof(u));
    return u;
}

inline float bitsToFloat(uint32_t u) {
    float f = 0.0f;
    std::memcpy(&f, &u, sizeof(f));
    return f;
}

inline bool readChunk(FILE* rf, const char* expected, size_t len) {
    char buf[16];
    if (len > sizeof(buf)) return false;
    if (std::fread(buf, 1, len, rf) != len) return false;
    return std::memcmp(buf, expected, len) == 0;
}

inline bool rayIntersectsBox(const Ray& r, const AABox& box, float maxDist) {
    float tmin = 0.0f;
    float tmax = maxDist;
    for (int i = 0; i < 3; ++i) {
        if (std::fabs(r.dir[i]) < 1e-8f) {
            if (r.origin[i] < box.lo[i] || r.origin[i] > box.hi[i]) return false;
        } else {
            float inv = 1.0f / r.dir[i];
            float t1 = (box.lo[i] - r.origin[i]) * inv;
            float t2 = (box.hi[i] - r.origin[i]) * inv;
            if (t1 > t2) std::swap(t1, t2);
            if (t1 > tmin) tmin = t1;
            if (t2 < tmax) tmax = t2;
            if (tmin > tmax) return false;
        }
    }
    return tmax >= 0.0f && tmin <= maxDist;
}

class BIH {
public:
    AABox bounds;
    std::vector<uint32_t> tree;
    std::vector<uint32_t> objects;

    uint32_t primCount() const { return static_cast<uint32_t>(objects.size()); }

    bool readFromFile(FILE* rf) {
        uint32_t treeSize = 0, count = 0;
        if (std::fread(&bounds.lo, sizeof(float), 3, rf) != 3) return false;
        if (std::fread(&bounds.hi, sizeof(float), 3, rf) != 3) return false;
        if (std::fread(&treeSize, sizeof(uint32_t), 1, rf) != 1) return false;
        tree.resize(treeSize);
        if (treeSize && std::fread(tree.data(), sizeof(uint32_t), treeSize, rf) != treeSize) return false;
        if (std::fread(&count, sizeof(uint32_t), 1, rf) != 1) return false;
        objects.resize(count);
        if (count && std::fread(objects.data(), sizeof(uint32_t), count, rf) != count) return false;
        return true;
    }

    template <typename Callback>
    void intersectRay(const Ray& r, Callback& cb, float& maxDist, bool stopAtFirstHit) const {
        if (tree.empty()) return;
        float intervalMin = -1.0f;
        float intervalMax = -1.0f;
        Vec3 invDir;
        for (int i = 0; i < 3; ++i) {
            if (std::fabs(r.dir[i]) > 1e-8f) {
                invDir[i] = 1.0f / r.dir[i];
                float t1 = (bounds.lo[i] - r.origin[i]) * invDir[i];
                float t2 = (bounds.hi[i] - r.origin[i]) * invDir[i];
                if (t1 > t2) std::swap(t1, t2);
                if (t1 > intervalMin) intervalMin = t1;
                if (t2 < intervalMax || intervalMax < 0.0f) intervalMax = t2;
                if (intervalMax <= 0.0f || intervalMin >= maxDist) return;
            } else {
                invDir[i] = (r.dir[i] < 0.0f) ? -std::numeric_limits<float>::infinity()
                                              : std::numeric_limits<float>::infinity();
                if (r.origin[i] < bounds.lo[i] || r.origin[i] > bounds.hi[i]) return;
            }
        }
        if (intervalMin > intervalMax) return;
        intervalMin = std::max(intervalMin, 0.0f);
        intervalMax = std::min(intervalMax, maxDist);

        uint32_t offsetFront[3], offsetBack[3], offsetFront3[3], offsetBack3[3];
        for (int i = 0; i < 3; ++i) {
            // Inverse model rotations can produce -0.0 on a parallel axis.
            // Use the same sign predicate as safeAxisT and invDir; reading
            // the sign bit here reverses the children for -0.0 only.
            offsetFront[i] = r.dir[i] < 0.0f ? 1u : 0u;
            offsetBack[i] = offsetFront[i] ^ 1u;
            offsetFront3[i] = offsetFront[i] * 3u;
            offsetBack3[i] = offsetBack[i] * 3u;
            ++offsetFront[i];
            ++offsetBack[i];
        }

        // Avoid IEEE-754 0.0 * inf = NaN when ray direction is axis-aligned (e.g. (0,0,-1)).
        auto safeAxisT = [&](float plane, int axis) -> float {
            float diff = plane - r.origin[axis];
            if (std::fabs(r.dir[axis]) <= 1e-8f) {
                if (diff == 0.0f) return 0.0f;
                return (diff > 0.0f) ? (r.dir[axis] < 0.0f ? -std::numeric_limits<float>::infinity() : std::numeric_limits<float>::infinity())
                                     : (r.dir[axis] < 0.0f ? std::numeric_limits<float>::infinity() : -std::numeric_limits<float>::infinity());
            }
            return diff * invDir[axis];
        };

        struct StackNode { uint32_t node; float tnear; float tfar; };
        StackNode stack[64];
        int stackPos = 0;
        uint32_t node = 0;
        int iterGuard = 0;
        const int maxIters = static_cast<int>(tree.size()) * 2 + 256;

        while (true) {
            while (true) {
                if (++iterGuard > maxIters || node + 2 >= tree.size()) return;
                uint32_t tn = tree[node];
                uint32_t axis = (tn & (3u << 30)) >> 30;
                bool bvh2 = (tn & (1u << 29)) != 0;
                uint32_t offset = tn & ~(7u << 29);
                if (!bvh2) {
                    if (axis < 3) {
                        float tf = safeAxisT(bitsToFloat(tree[node + offsetFront[axis]]), static_cast<int>(axis));
                        float tb = safeAxisT(bitsToFloat(tree[node + offsetBack[axis]]), static_cast<int>(axis));
                        if (tf < intervalMin && tb > intervalMax) break;
                        uint32_t back = offset + offsetBack3[axis];
                        if (tf < intervalMin) {
                            node = back;
                            intervalMin = (tb >= intervalMin) ? tb : intervalMin;
                            continue;
                        }
                        node = offset + offsetFront3[axis];
                        if (tb > intervalMax) {
                            intervalMax = (tf <= intervalMax) ? tf : intervalMax;
                            continue;
                        }
                        if (stackPos < 64) {
                            stack[stackPos].node = back;
                            stack[stackPos].tnear = (tb >= intervalMin) ? tb : intervalMin;
                            stack[stackPos].tfar = intervalMax;
                            ++stackPos;
                        }
                        intervalMax = (tf <= intervalMax) ? tf : intervalMax;
                        continue;
                    } else {
                        uint32_t n = tree[node + 1];
                        while (n > 0) {
                            if (offset < objects.size()) {
                                bool hit = cb(r, objects[offset], maxDist, stopAtFirstHit);
                                if (stopAtFirstHit && hit) return;
                            }
                            --n;
                            ++offset;
                        }
                        break;
                    }
                } else {
                    if (axis > 2) return;
                    float tf = safeAxisT(bitsToFloat(tree[node + offsetFront[axis]]), static_cast<int>(axis));
                    float tb = safeAxisT(bitsToFloat(tree[node + offsetBack[axis]]), static_cast<int>(axis));
                    node = offset;
                    intervalMin = (tf >= intervalMin) ? tf : intervalMin;
                    intervalMax = (tb <= intervalMax) ? tb : intervalMax;
                    if (intervalMin > intervalMax) break;
                    continue;
                }
            }
            do {
                if (stackPos == 0) return;
                --stackPos;
                intervalMin = stack[stackPos].tnear;
                if (maxDist < intervalMin) continue;
                node = stack[stackPos].node;
                intervalMax = stack[stackPos].tfar;
                break;
            } while (true);
        }
    }
};

struct MeshTriangle {
    uint32_t idx0 = 0, idx1 = 0, idx2 = 0;
};

inline bool intersectTriangle(const MeshTriangle& tri,
                              const std::vector<Vec3>& verts,
                              const Ray& ray,
                              float& distance,
                              Vec3& outNormal) {
    static constexpr float EPS = 1e-5f;
    const Vec3& v0 = verts[tri.idx0];
    const Vec3 e1 = verts[tri.idx1] - v0;
    const Vec3 e2 = verts[tri.idx2] - v0;
    const Vec3 p = cross(ray.dir, e2);
    const float a = dot(e1, p);
    if (std::fabs(a) < EPS) return false;
    const float f = 1.0f / a;
    const Vec3 s = ray.origin - v0;
    const float u = f * dot(s, p);
    if (u < 0.0f || u > 1.0f) return false;
    const Vec3 q = cross(s, e1);
    const float v = f * dot(ray.dir, q);
    if (v < 0.0f || (u + v) > 1.0f) return false;
    const float t = f * dot(e2, q);
    if (t > 0.0f && t < distance) {
        distance = t;
        outNormal = normalize(cross(e1, e2));
        return true;
    }
    return false;
}

class GroupModel {
public:
    AABox bound;
    uint32_t mogpFlags = 0;
    uint32_t groupWmoId = 0;
    std::vector<Vec3> vertices;
    std::vector<MeshTriangle> triangles;
    BIH meshTree;

    bool readFromFile(FILE* rf) {
        uint32_t chunkSize = 0, count = 0;
        if (std::fread(&bound.lo, sizeof(float), 3, rf) != 3) return false;
        if (std::fread(&bound.hi, sizeof(float), 3, rf) != 3) return false;
        if (std::fread(&mogpFlags, sizeof(uint32_t), 1, rf) != 1) return false;
        if (std::fread(&groupWmoId, sizeof(uint32_t), 1, rf) != 1) return false;

        if (!readChunk(rf, "VERT", 4)) return false;
        if (std::fread(&chunkSize, sizeof(uint32_t), 1, rf) != 1) return false;
        if (std::fread(&count, sizeof(uint32_t), 1, rf) != 1) return false;
        if (count == 0) return true;
        vertices.resize(count);
        if (std::fread(vertices.data(), sizeof(Vec3), count, rf) != count) return false;

        if (!readChunk(rf, "TRIM", 4)) return false;
        if (std::fread(&chunkSize, sizeof(uint32_t), 1, rf) != 1) return false;
        if (std::fread(&count, sizeof(uint32_t), 1, rf) != 1) return false;
        triangles.resize(count);
        if (std::fread(triangles.data(), sizeof(MeshTriangle), count, rf) != count) return false;

        if (!readChunk(rf, "MBIH", 4)) return false;
        if (!meshTree.readFromFile(rf)) return false;

        if (!readChunk(rf, "LIQU", 4)) return false;
        if (std::fread(&chunkSize, sizeof(uint32_t), 1, rf) != 1) return false;
        if (chunkSize > 0) {
            if (std::fseek(rf, static_cast<long>(chunkSize), SEEK_CUR) != 0) return false;
        }
        return true;
    }

    bool intersectRay(const Ray& ray, float& distance, Vec3& outNormal, bool stopAtFirstHit) const {
        if (triangles.empty()) return false;
        struct TriCB {
            const std::vector<MeshTriangle>& tris;
            const std::vector<Vec3>& verts;
            Vec3& normal;
            bool hit = false;
            bool operator()(const Ray& r, uint32_t idx, float& dist, bool /*stop*/) {
                Vec3 n;
                if (intersectTriangle(tris[idx], verts, r, dist, n)) {
                    hit = true;
                    normal = n;
                    return true;
                }
                return false;
            }
        } cb{triangles, vertices, outNormal, false};
        meshTree.intersectRay(ray, cb, distance, stopAtFirstHit);
        return cb.hit;
    }
};

class WorldModel {
public:
    uint32_t rootWmoId = 0;
    std::vector<GroupModel> groupModels;
    BIH groupTree;

    bool readFile(const std::string& filename) {
        FILE* rf = std::fopen(filename.c_str(), "rb");
        if (!rf) return false;
        bool ok = true;
        uint32_t chunkSize = 0, count = 0;
        if (!readChunk(rf, VMAP_MAGIC, 8)) ok = false;
        if (ok && !readChunk(rf, "WMOD", 4)) ok = false;
        if (ok && std::fread(&chunkSize, sizeof(uint32_t), 1, rf) != 1) ok = false;
        if (ok && std::fread(&rootWmoId, sizeof(uint32_t), 1, rf) != 1) ok = false;
        if (ok && readChunk(rf, "GMOD", 4)) {
            if (std::fread(&count, sizeof(uint32_t), 1, rf) != 1) ok = false;
            if (ok) {
                groupModels.resize(count);
                for (uint32_t i = 0; i < count && ok; ++i) {
                    ok = groupModels[i].readFromFile(rf);
                }
            }
            if (ok && !readChunk(rf, "GBIH", 4)) ok = false;
            if (ok && !groupTree.readFromFile(rf)) ok = false;
        }
        std::fclose(rf);
        return ok;
    }

    bool intersectRay(const Ray& ray, float& distance, Vec3& outNormal, bool stopAtFirstHit) const {
        if (groupModels.empty()) return false;
        // Match AzerothCore WorldModel.cpp:554-559: single-group M2 .vmo files
        // have an empty/zero GBIH bounding box ([0,0,0]..[0,0,0]), so skip
        // groupTree and intersect groupModels[0] directly.
        if (groupModels.size() == 1) {
            return groupModels[0].intersectRay(ray, distance, outNormal, stopAtFirstHit);
        }
        struct GroupCB {
            const std::vector<GroupModel>& groups;
            Vec3& normal;
            bool hit = false;
            bool operator()(const Ray& r, uint32_t idx, float& dist, bool stop) {
                Vec3 n;
                if (groups[idx].intersectRay(r, dist, n, stop)) {
                    hit = true;
                    normal = n;
                    return true;
                }
                return false;
            }
        } cb{groupModels, outNormal, false};
        groupTree.intersectRay(ray, cb, distance, stopAtFirstHit);
        return cb.hit;
    }
};

class ModelCache {
public:
    explicit ModelCache(std::string basePath, size_t maxModels = 512)
        : basePath_(std::move(basePath)), maxModels_(maxModels) {
        if (!basePath_.empty() && basePath_.back() != '/' && basePath_.back() != '\\')
            basePath_.push_back('/');
    }

    std::shared_ptr<WorldModel> acquire(const std::string& name) {
        auto it = cache_.find(name);
        if (it != cache_.end()) {
            lru_.splice(lru_.begin(), lru_, it->second.second);
            return it->second.first;
        }
        auto model = std::make_shared<WorldModel>();
        if (!model->readFile(basePath_ + name + ".vmo") && !model->readFile(basePath_ + name)) {
            return nullptr;
        }
        lru_.push_front(name);
        cache_[name] = {model, lru_.begin()};
        if (cache_.size() > maxModels_) {
            const std::string& oldest = lru_.back();
            cache_.erase(oldest);
            lru_.pop_back();
        }
        return model;
    }

    size_t size() const { return cache_.size(); }

private:
    std::string basePath_;
    size_t maxModels_;
    std::list<std::string> lru_;
    std::unordered_map<std::string, std::pair<std::shared_ptr<WorldModel>, std::list<std::string>::iterator>> cache_;
};

struct ModelSpawn {
    uint32_t flags = 0;
    uint16_t adtId = 0;
    uint32_t id = 0;
    Vec3 pos;
    Vec3 rot;
    float scale = 1.0f;
    AABox bound;
    std::string name;

    static bool readFromFile(FILE* rf, ModelSpawn& s) {
        if (std::fread(&s.flags, sizeof(uint32_t), 1, rf) != 1) return false;
        if (std::fread(&s.adtId, sizeof(uint16_t), 1, rf) != 1) return false;
        if (std::fread(&s.id, sizeof(uint32_t), 1, rf) != 1) return false;
        if (std::fread(&s.pos, sizeof(float), 3, rf) != 3) return false;
        if (std::fread(&s.rot, sizeof(float), 3, rf) != 3) return false;
        if (std::fread(&s.scale, sizeof(float), 1, rf) != 1) return false;
        if (s.flags & MOD_HAS_BOUND) {
            if (std::fread(&s.bound.lo, sizeof(float), 3, rf) != 3) return false;
            if (std::fread(&s.bound.hi, sizeof(float), 3, rf) != 3) return false;
        }
        uint32_t nameLen = 0;
        if (std::fread(&nameLen, sizeof(uint32_t), 1, rf) != 1) return false;
        if (nameLen > 500) return false;
        s.name.resize(nameLen);
        if (nameLen && std::fread(&s.name[0], 1, nameLen, rf) != nameLen) return false;
        return true;
    }
};

struct ModelInstance {
    ModelSpawn spawn;
    Mat3 rotMat;
    Mat3 invRot;
    float invScale = 1.0f;
    std::shared_ptr<WorldModel> model;

    void init(const ModelSpawn& s, std::shared_ptr<WorldModel> m) {
        spawn = s;
        model = std::move(m);
        rotMat = Mat3::fromEulerAnglesZYX(
            PI_F * s.rot.y / 180.0f,
            PI_F * s.rot.x / 180.0f,
            PI_F * s.rot.z / 180.0f);
        invRot = rotMat.transpose();
        invScale = (s.scale != 0.0f) ? (1.0f / s.scale) : 1.0f;
    }

    bool intersectRay(const Ray& r, float& maxDist, Vec3& outWorldNormal, bool stopAtFirstHit,
                      bool ignoreM2 = false) const {
        if (!model) return false;
        if (ignoreM2 && (spawn.flags & MOD_M2)) {
            return false;
        }
        if ((spawn.flags & MOD_HAS_BOUND) && !rayIntersectsBox(r, spawn.bound, maxDist)) {
            return false;
        }
        Vec3 p = invRot * (r.origin - spawn.pos) * invScale;
        Vec3 d = invRot * r.dir;
        Ray modRay{p, d};
        float dist = maxDist * invScale;
        Vec3 modelNormal;
        if (model->intersectRay(modRay, dist, modelNormal, stopAtFirstHit)) {
            maxDist = dist * spawn.scale;
            outWorldNormal = normalize(rotMat * modelNormal);
            return true;
        }
        return false;
    }
};

class StaticMapTree {
public:
    StaticMapTree(uint32_t mapId, std::string basePath, ModelCache& cache)
        : mapId_(mapId), basePath_(std::move(basePath)), cache_(cache) {
        if (!basePath_.empty() && basePath_.back() != '/' && basePath_.back() != '\\')
            basePath_.push_back('/');
    }

    bool init() {
        std::ostringstream oss;
        oss << basePath_ << std::setw(3) << std::setfill('0') << mapId_ << ".vmtree";
        FILE* rf = std::fopen(oss.str().c_str(), "rb");
        if (!rf) return false;

        char tiled = 0;
        bool ok = readChunk(rf, VMAP_MAGIC, 8)
               && std::fread(&tiled, 1, 1, rf) == 1
               && readChunk(rf, "NODE", 4)
               && tree_.readFromFile(rf);
        if (ok) {
            values_.resize(tree_.primCount());
            ok = readChunk(rf, "GOBJ", 4);
        }
        isTiled_ = (tiled != 0);
        if (ok && !isTiled_) {
            ModelSpawn s;
            if (ModelSpawn::readFromFile(rf, s)) {
                auto m = cache_.acquire(s.name);
                if (m && !values_.empty()) {
                    values_[0].init(s, std::move(m));
                }
            }
        }
        std::fclose(rf);
        initialized_ = ok;
        return ok;
    }

    bool ensureTilesForWorldXY(float wx, float wy) {
        if (!initialized_) return false;
        if (!isTiled_) return true;
        float gx = 32.0f - wx / GRID_SIZE;
        float gy = 32.0f - wy / GRID_SIZE;
        int tx = static_cast<int>(std::floor(gx));
        int ty = static_cast<int>(std::floor(gy));
        // Load center tile plus immediate neighbors if near tile boundary (<= 64 yd).
        loadTile(tx, ty);
        float fx = gx - std::floor(gx);
        float fy = gy - std::floor(gy);
        int dx = (fx < 0.12f) ? -1 : ((fx > 0.88f) ? 1 : 0);
        int dy = (fy < 0.12f) ? -1 : ((fy > 0.88f) ? 1 : 0);
        if (dx != 0) loadTile(tx + dx, ty);
        if (dy != 0) loadTile(tx, ty + dy);
        if (dx != 0 && dy != 0) loadTile(tx + dx, ty + dy);
        return true;
    }

    // World coordinates (wx, wy, wz) -> internal (MAP_HALF - wx, MAP_HALF - wy, wz)
    HitInfo getHeight(float wx, float wy, float wz, float maxSearchDist) {
        HitInfo info;
        if (!ensureTilesForWorldXY(wx, wy)) return info;
        Vec3 pos{MAP_HALF - wx, MAP_HALF - wy, wz};
        Ray ray{pos, {0.0f, 0.0f, -1.0f}};
        float dist = maxSearchDist;

        struct MapCB {
            const std::vector<ModelInstance>& prims;
            HitInfo& out;
            bool operator()(const Ray& r, uint32_t entry, float& d, bool stop) {
                if (entry >= prims.size()) return false;
                Vec3 n;
                if (prims[entry].intersectRay(r, d, n, stop)) {
                    out.hit = true;
                    out.dist = d;
                    out.normal = n;
                    out.model_name = &prims[entry].spawn.name;
                    return true;
                }
                return false;
            }
        } cb{values_, info};

        tree_.intersectRay(ray, cb, dist, false);
        if (info.hit) {
            info.dist = dist;
            if (info.normal.z < 0.0f) {
                info.normal = info.normal * -1.0f;
            }
        }
        return info;
    }

    bool isInLineOfSight(float x1, float y1, float z1, float x2, float y2, float z2,
                         bool ignoreM2 = false) {
        if (!ensureTilesForWorldXY(x1, y1)) return true;
        ensureTilesForWorldXY(x2, y2);
        Vec3 p1{MAP_HALF - x1, MAP_HALF - y1, z1};
        Vec3 p2{MAP_HALF - x2, MAP_HALF - y2, z2};
        Vec3 delta = p2 - p1;
        float maxDist = length(delta);
        if (maxDist < 1e-4f) return true;
        Ray ray{p1, delta * (1.0f / maxDist)};

        struct LosCB {
            const std::vector<ModelInstance>& prims;
            bool ignoreM2;
            bool blocked = false;
            bool operator()(const Ray& r, uint32_t entry, float& d, bool stop) {
                if (entry >= prims.size()) return false;
                Vec3 n;
                if (prims[entry].intersectRay(r, d, n, stop, ignoreM2)) {
                    blocked = true;
                    return true;
                }
                return false;
            }
        } cb{values_, ignoreM2, false};

        tree_.intersectRay(ray, cb, maxDist, true);
        return !cb.blocked;
    }

    size_t loadedTileCount() const { return loadedTiles_.size(); }

private:
    static uint32_t packTile(int tx, int ty) {
        return (static_cast<uint32_t>(tx & 0xFFFF) << 16) | static_cast<uint32_t>(ty & 0xFFFF);
    }

    void loadTile(int tx, int ty) {
        if (tx < 0 || tx >= 64 || ty < 0 || ty >= 64) return;
        uint32_t key = packTile(tx, ty);
        if (loadedTiles_.find(key) != loadedTiles_.end()) return;

        // AzerothCore StaticMapTree::getTileFileName uses <map>_<ty>_<tx>.vmtile
        // (MapTree.cpp:83: tilefilename << setw(2) << tileY << '_' << setw(2) << tileX << ".vmtile").
        std::ostringstream oss;
        oss << basePath_ << std::setw(3) << std::setfill('0') << mapId_ << '_'
            << std::setw(2) << std::setfill('0') << ty << '_'
            << std::setw(2) << std::setfill('0') << tx << ".vmtile";
        FILE* tf = std::fopen(oss.str().c_str(), "rb");
        if (!tf) {
            loadedTiles_[key] = false;
            return;
        }
        bool ok = readChunk(tf, VMAP_MAGIC, 8);
        uint32_t numSpawns = 0;
        if (ok && std::fread(&numSpawns, sizeof(uint32_t), 1, tf) != 1) ok = false;
        for (uint32_t i = 0; i < numSpawns && ok; ++i) {
            ModelSpawn s;
            if (!ModelSpawn::readFromFile(tf, s)) { ok = false; break; }
            uint32_t refVal = 0;
            if (std::fread(&refVal, sizeof(uint32_t), 1, tf) != 1) { ok = false; break; }
            if (refVal < values_.size() && !values_[refVal].model) {
                auto m = cache_.acquire(s.name);
                if (m) values_[refVal].init(s, std::move(m));
            }
        }
        std::fclose(tf);
        loadedTiles_[key] = ok;
    }

    uint32_t mapId_;
    std::string basePath_;
    ModelCache& cache_;
    BIH tree_;
    std::vector<ModelInstance> values_;
    std::unordered_map<uint32_t, bool> loadedTiles_;
    bool isTiled_ = false;
    bool initialized_ = false;
};

class VMapManager {
public:
    explicit VMapManager(std::string basePath, size_t maxModels = 512)
        : basePath_(std::move(basePath)), cache_(basePath_, maxModels) {}

    StaticMapTree* getMap(uint32_t mapId) {
        auto it = maps_.find(mapId);
        if (it != maps_.end()) return it->second.get();
        auto tree = std::make_unique<StaticMapTree>(mapId, basePath_, cache_);
        if (!tree->init()) {
            maps_[mapId] = nullptr;
            return nullptr;
        }
        StaticMapTree* ptr = tree.get();
        maps_[mapId] = std::move(tree);
        return ptr;
    }

    size_t cachedModels() const { return cache_.size(); }

private:
    std::string basePath_;
    ModelCache cache_;
    std::unordered_map<uint32_t, std::unique_ptr<StaticMapTree>> maps_;
};

// Minimal JSON helpers for resident protocol.
static bool extractNumber(const std::string& line, const std::string& key, double& out) {
    std::string pat = "\"" + key + "\"";
    size_t p = line.find(pat);
    if (p == std::string::npos) return false;
    p = line.find(':', p + pat.size());
    if (p == std::string::npos) return false;
    ++p;
    while (p < line.size() && (line[p] == ' ' || line[p] == '\t')) ++p;
    char* endp = nullptr;
    out = std::strtod(line.c_str() + p, &endp);
    return endp != (line.c_str() + p);
}

static bool extractTriplets(const std::string& line, const std::string& key, std::vector<Vec3>& out) {
    std::string pat = "\"" + key + "\"";
    size_t p = line.find(pat);
    if (p == std::string::npos) return false;
    p = line.find('[', p + pat.size());
    if (p == std::string::npos) return false;
    ++p;
    out.clear();
    while (p < line.size()) {
        while (p < line.size() && (line[p] == ' ' || line[p] == '\t' || line[p] == ',')) ++p;
        if (p >= line.size() || line[p] == ']') break;
        if (line[p] != '[') return false;
        ++p;
        float vals[3] = {0, 0, 0};
        for (int i = 0; i < 3; ++i) {
            while (p < line.size() && (line[p] == ' ' || line[p] == '\t' || line[p] == ',')) ++p;
            char* endp = nullptr;
            vals[i] = static_cast<float>(std::strtod(line.c_str() + p, &endp));
            if (endp == line.c_str() + p) return false;
            p = static_cast<size_t>(endp - line.c_str());
        }
        while (p < line.size() && line[p] != ']') ++p;
        if (p < line.size()) ++p;
        out.push_back({vals[0], vals[1], vals[2]});
    }
    return true;
}

static bool extractSingleTriplet(const std::string& line, const std::string& key, Vec3& out) {
    std::string pat = "\"" + key + "\"";
    size_t p = line.find(pat);
    if (p == std::string::npos) return false;
    p = line.find('[', p + pat.size());
    if (p == std::string::npos) return false;
    ++p;
    float vals[3] = {0, 0, 0};
    for (int i = 0; i < 3; ++i) {
        while (p < line.size() && (line[p] == ' ' || line[p] == '\t' || line[p] == ',')) ++p;
        char* endp = nullptr;
        vals[i] = static_cast<float>(std::strtod(line.c_str() + p, &endp));
        if (endp == line.c_str() + p) return false;
        p = static_cast<size_t>(endp - line.c_str());
    }
    out = {vals[0], vals[1], vals[2]};
    return true;
}

static std::string jsonEscape(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 4);
    for (char c : s) {
        if (c == '"' || c == '\\') out.push_back('\\');
        out.push_back(c);
    }
    return out;
}

}  // namespace vmap

int main(int argc, char** argv) {
    if (argc < 2) {
        std::cerr << "Usage: vmap_query <vmaps_dir> [--height <map> <x> <y> <z> [z_offset] [max_dist]] [--resident]\n";
        return 2;
    }
    std::string vmapsDir = argv[1];
    vmap::VMapManager mgr(vmapsDir);

    if (argc >= 7 && std::string(argv[2]) == "--height") {
        uint32_t mapId = static_cast<uint32_t>(std::stoul(argv[3]));
        float x = std::stof(argv[4]);
        float y = std::stof(argv[5]);
        float z = std::stof(argv[6]);
        float zOff = (argc >= 8) ? std::stof(argv[7]) : 0.6f;
        float maxDist = (argc >= 9) ? std::stof(argv[8]) : 6.0f;
        auto* tree = mgr.getMap(mapId);
        if (!tree) {
            std::cout << "{\"ok\":false,\"error\":\"map_init_failed\"}\n";
            return 1;
        }
        auto hit = tree->getHeight(x, y, z + zOff, maxDist);
        std::cout << std::fixed << std::setprecision(6);
        if (hit.hit) {
            float hz = (z + zOff) - hit.dist;
            float nz = std::max(0.0f, std::min(1.0f, std::fabs(hit.normal.z)));
            float slope = std::acos(nz) * (180.0f / vmap::PI_F);
            std::cout << "{\"ok\":true,\"hit\":true,\"z\":" << hz
                      << ",\"normal_z\":" << nz
                      << ",\"slope_deg\":" << slope
                      << ",\"model\":\"" << vmap::jsonEscape(hit.model_name ? *hit.model_name : "") << "\"}\n";
        } else {
            std::cout << "{\"ok\":true,\"hit\":false}\n";
        }
        return 0;
    }

    // Resident JSONL mode
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    std::string line;
    std::cout << std::fixed << std::setprecision(6);
    while (std::getline(std::cin, line)) {
        if (line.empty()) continue;
        if (line.find("\"quit\"") != std::string::npos) {
            std::cout << "{\"ok\":true,\"bye\":true}\n" << std::flush;
            break;
        }
        double mapNum = 0;
        if (!vmap::extractNumber(line, "map", mapNum)) {
            std::cout << "{\"ok\":false,\"error\":\"missing_map\"}\n" << std::flush;
            continue;
        }
        uint32_t mapId = static_cast<uint32_t>(mapNum);
        auto* tree = mgr.getMap(mapId);
        if (!tree) {
            std::cout << "{\"ok\":false,\"error\":\"map_init_failed\"}\n" << std::flush;
            continue;
        }

        if (line.find("\"los\"") != std::string::npos) {
            vmap::Vec3 a, b;
            if (!vmap::extractSingleTriplet(line, "from", a) ||
                !vmap::extractSingleTriplet(line, "to", b)) {
                std::cout << "{\"ok\":false,\"error\":\"missing_from_to\"}\n" << std::flush;
                continue;
            }
            bool ignoreM2 = (line.find("\"ignore_m2\":true") != std::string::npos) ||
                            (line.find("\"ignore_m2\": true") != std::string::npos);
            bool clear = tree->isInLineOfSight(a.x, a.y, a.z, b.x, b.y, b.z, ignoreM2);
            std::cout << "{\"ok\":true,\"los\":" << (clear ? "true" : "false") << "}\n" << std::flush;
            continue;
        }

        double zOff = 0.6, maxDist = 6.0;
        vmap::extractNumber(line, "z_offset", zOff);
        vmap::extractNumber(line, "max_dist", maxDist);
        std::vector<vmap::Vec3> pts;
        if (!vmap::extractTriplets(line, "points", pts)) {
            std::cout << "{\"ok\":false,\"error\":\"missing_points\"}\n" << std::flush;
            continue;
        }

        std::cout << "{\"ok\":true,\"results\":[";
        for (size_t i = 0; i < pts.size(); ++i) {
            if (i > 0) std::cout << ',';
            auto hit = tree->getHeight(pts[i].x, pts[i].y, pts[i].z + static_cast<float>(zOff),
                                       static_cast<float>(maxDist));
            if (hit.hit) {
                float hz = (pts[i].z + static_cast<float>(zOff)) - hit.dist;
                float nz = std::max(0.0f, std::min(1.0f, std::fabs(hit.normal.z)));
                float slope = std::acos(nz) * (180.0f / vmap::PI_F);
                std::cout << "{\"hit\":true,\"z\":" << hz
                          << ",\"normal_z\":" << nz
                          << ",\"slope_deg\":" << slope
                          << ",\"model\":\"" << vmap::jsonEscape(hit.model_name ? *hit.model_name : "") << "\"}";
            } else {
                std::cout << "{\"hit\":false}";
            }
        }
        std::cout << "]}\n" << std::flush;
    }
    return 0;
}
