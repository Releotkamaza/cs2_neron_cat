/* Нативный трассировщик BVH-сетки (spatial-hash grid) для neron_cat.
 *
 * Точная копия алгоритма features/bvh/bvh.py::ray_trace_bvh (3D-DDA +
 * Möller–Trumbore по float32-буферу треугольников), но:
 *   - сетка Python-dict[int -> array('i')] один раз превращается в
 *     плоскую хеш-таблицу (key -> offset,count в refs);
 *   - пакет лучей трассируется одним вызовом C без Python-объектов на луч.
 *
 * Сборка: cl.exe (MSVC BuildTools) как обычная C DLL (C ABI), загрузка
 * через cffi ABI (features/bvh/native.py). Python-заголовки не нужны.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

#define BVH_EPS 1e-8
#define BVH_API __declspec(dllexport)

typedef struct {
    int32_t key;   /* -1 = пустой слот */
    int32_t off;
    int32_t cnt;
} Slot;

typedef struct {
    const float *tris;
    int32_t n_tris;
    const int32_t *refs;
    Slot *slots;
    uint32_t mask;
    double cell;
    double inv_cell;
    double ox, oy, oz;
    int32_t gx0, gy0, gz0;
    int32_t gx1, gy1, gz1;
    int32_t nz;
    int32_t nyz;
} BvhIndex;

static inline uint32_t hash_key(int32_t k) {
    return (uint32_t)k * 2654435761u;
}

/* Поиск слота: возвращает указатель на слот или NULL. */
static inline const Slot *lookup(const BvhIndex *idx, int32_t key) {
    uint32_t h = hash_key(key) & idx->mask;
    for (;;) {
        const Slot *s = &idx->slots[h];
        if (s->key == key) return s;
        if (s->key == -1) return NULL;
        h = (h + 1u) & idx->mask;
    }
}

BVH_API void *bvh_index_create(const float *tris, int32_t n_tris,
                       const int32_t *keys, const int32_t *offs,
                       const int32_t *refs, int32_t n_cells,
                       double cell, double ox, double oy, double oz,
                       int32_t gx0, int32_t gy0, int32_t gz0,
                       int32_t gx1, int32_t gy1, int32_t gz1)
{
    if (!tris || !keys || !offs || !refs || n_cells <= 0) return NULL;
    uint32_t size = 16;
    while (size < (uint32_t)n_cells * 2u) size <<= 1;
    if (size < (uint32_t)n_cells + 1u) return NULL; /* переполнение */
    BvhIndex *idx = (BvhIndex *)malloc(sizeof(BvhIndex));
    if (!idx) return NULL;
    Slot *slots = (Slot *)malloc(sizeof(Slot) * (size_t)size);
    if (!slots) { free(idx); return NULL; }
    for (uint32_t i = 0; i < size; i++) {
        slots[i].key = -1;
        slots[i].off = 0;
        slots[i].cnt = 0;
    }
    idx->tris = tris;
    idx->n_tris = n_tris;
    idx->refs = refs;
    idx->slots = slots;
    idx->mask = size - 1u;
    idx->cell = cell;
    idx->inv_cell = 1.0 / cell;
    idx->ox = ox; idx->oy = oy; idx->oz = oz;
    idx->gx0 = gx0; idx->gy0 = gy0; idx->gz0 = gz0;
    idx->gx1 = gx1; idx->gy1 = gy1; idx->gz1 = gz1;
    idx->nz = gz1 - gz0 + 1;
    idx->nyz = (gy1 - gy0 + 1) * idx->nz;

    for (int32_t i = 0; i < n_cells; i++) {
        int32_t key = keys[i];
        int32_t off = offs[i];
        int32_t cnt = offs[i + 1] - off;
        if (cnt <= 0) continue;
        uint32_t h = hash_key(key) & idx->mask;
        for (;;) {
            Slot *s = &idx->slots[h];
            if (s->key == -1 || s->key == key) {
                s->key = key;
                s->off = off;
                s->cnt = cnt;
                break;
            }
            h = (h + 1u) & idx->mask;
        }
    }
    return (void *)idx;
}

BVH_API void bvh_index_destroy(void *handle) {
    BvhIndex *idx = (BvhIndex *)handle;
    if (!idx) return;
    free(idx->slots);
    free(idx);
}

/* Трассировка одного луча. Возвращает ближайшую дистанцию или -1.0.
 * best_ti (может быть NULL) получает индекс треугольника попадания. */
static double trace_one(const BvhIndex *idx,
                        double ox, double oy, double oz,
                        double ex, double ey, double ez,
                        int32_t *best_ti)
{
    double dx = ex - ox, dy = ey - oy, dz = ez - oz;
    double length = sqrt(dx * dx + dy * dy + dz * dz);
    if (!isfinite(length) || length < 1e-9) return -1.0;
    dx /= length; dy /= length; dz /= length;

    const double cell = idx->cell;
    const double inv_cell = idx->inv_cell;
    const double fx = (ox - idx->ox) * inv_cell;
    const double fy = (oy - idx->oy) * inv_cell;
    const double fz = (oz - idx->oz) * inv_cell;
    int64_t ix = (int64_t)floor(fx);
    int64_t iy = (int64_t)floor(fy);
    int64_t iz = (int64_t)floor(fz);

    int sx = dx > 0 ? 1 : (dx < 0 ? -1 : 0);
    int sy = dy > 0 ? 1 : (dy < 0 ? -1 : 0);
    int sz = dz > 0 ? 1 : (dz < 0 ? -1 : 0);

    const double INF = INFINITY;
    double tx, ty, tz;
    if (sx > 0)      tx = (floor(fx) + 1.0 - fx) * cell / fabs(dx);
    else if (sx < 0) tx = (fx - floor(fx)) * cell / fabs(dx);
    else             tx = INF;
    if (sy > 0)      ty = (floor(fy) + 1.0 - fy) * cell / fabs(dy);
    else if (sy < 0) ty = (fy - floor(fy)) * cell / fabs(dy);
    else             ty = INF;
    if (sz > 0)      tz = (floor(fz) + 1.0 - fz) * cell / fabs(dz);
    else if (sz < 0) tz = (fz - floor(fz)) * cell / fabs(dz);
    else             tz = INF;

    const double tdx = sx ? cell / fabs(dx) : INF;
    const double tdy = sy ? cell / fabs(dy) : INF;
    const double tdz = sz ? cell / fabs(dz) : INF;

    const float *flat = idx->tris;
    const int32_t *refs = idx->refs;
    const int64_t gx0 = idx->gx0, gy0 = idx->gy0, gz0 = idx->gz0;
    const int64_t gx1 = idx->gx1, gy1 = idx->gy1, gz1 = idx->gz1;
    const int64_t nz = idx->nz, nyz = idx->nyz;

    double closest = length;
    int32_t ti_best = -1;
    int64_t max_steps = (int64_t)((length / cell) * 3.0) + 64;
    int64_t guard = 0;
    while (guard <= max_steps) {
        guard++;
        if (gx0 <= ix && ix <= gx1 && gy0 <= iy && iy <= gy1 && gz0 <= iz && iz <= gz1) {
            int32_t key = (int32_t)((ix - gx0) * nyz + (iy - gy0) * nz + (iz - gz0));
            const Slot *s = lookup(idx, key);
            if (s) {
                const int32_t *ref = refs + s->off;
                for (int32_t j = 0; j < s->cnt; j++) {
                    int64_t k = (int64_t)ref[j] * 9;
                    double ax = flat[k], ay = flat[k + 1], az = flat[k + 2];
                    double e1x = flat[k + 3] - ax, e1y = flat[k + 4] - ay, e1z = flat[k + 5] - az;
                    double e2x = flat[k + 6] - ax, e2y = flat[k + 7] - ay, e2z = flat[k + 8] - az;
                    double px = dy * e2z - dz * e2y;
                    double py = dz * e2x - dx * e2z;
                    double pz = dx * e2y - dy * e2x;
                    double det = e1x * px + e1y * py + e1z * pz;
                    if (det > -BVH_EPS && det < BVH_EPS) continue;
                    double inv = 1.0 / det;
                    double tvx = ox - ax, tvy = oy - ay, tvz = oz - az;
                    double u = (tvx * px + tvy * py + tvz * pz) * inv;
                    if (u < 0.0 || u > 1.0) continue;
                    double qx = tvy * e1z - tvz * e1y;
                    double qy = tvz * e1x - tvx * e1z;
                    double qz = tvx * e1y - tvy * e1x;
                    double v = (dx * qx + dy * qy + dz * qz) * inv;
                    if (v < 0.0 || u + v > 1.0) continue;
                    double dist = (e2x * qx + e2y * qy + e2z * qz) * inv;
                    if (dist < 0.0 || dist >= closest) continue;
                    closest = dist;
                    ti_best = ref[j];
                }
            }
        }
        if (tx <= ty && tx <= tz) {
            if (tx >= closest) break;
            ix += sx; tx += tdx;
        } else if (ty <= tz) {
            if (ty >= closest) break;
            iy += sy; ty += tdy;
        } else {
            if (tz >= closest) break;
            iz += sz; tz += tdz;
        }
    }
    if (best_ti) *best_ti = (closest < length) ? ti_best : -1;
    return (closest < length) ? closest : -1.0;
}

/* Пакет лучей: rays = double[6*n] (ox,oy,oz,ex,ey,ez), out = double[n] (dist|-1). */
BVH_API void bvh_trace_batch(void *handle, const double *rays, int32_t n, double *out) {
    BvhIndex *idx = (BvhIndex *)handle;
    if (!idx || !rays || !out) return;
    for (int32_t i = 0; i < n; i++) {
        const double *r = rays + (int64_t)i * 6;
        out[i] = trace_one(idx, r[0], r[1], r[2], r[3], r[4], r[5], NULL);
    }
}

/* Пакет лучей с нормалью: out_norm = double[3*n] (nx,ny,nz) или нули.
 * Нормаль нормализована и развёрнута против луча (как для отскока). */
BVH_API void bvh_trace_batch_norm(void *handle, const double *rays, int32_t n,
                                  double *out_dist, double *out_norm) {
    BvhIndex *idx = (BvhIndex *)handle;
    if (!idx || !rays || !out_dist || !out_norm) return;
    for (int32_t i = 0; i < n; i++) {
        const double *r = rays + (int64_t)i * 6;
        double *nrm = out_norm + (int64_t)i * 3;
        int32_t ti = -1;
        double d = trace_one(idx, r[0], r[1], r[2], r[3], r[4], r[5], &ti);
        out_dist[i] = d;
        nrm[0] = 0.0; nrm[1] = 0.0; nrm[2] = 1.0;
        if (d < 0.0 || ti < 0) continue;
        const float *f = idx->tris + (int64_t)ti * 9;
        double ax = f[0], ay = f[1], az = f[2];
        double e1x = f[3] - ax, e1y = f[4] - ay, e1z = f[5] - az;
        double e2x = f[6] - ax, e2y = f[7] - ay, e2z = f[8] - az;
        double nx = e1y * e2z - e1z * e2y;
        double ny = e1z * e2x - e1x * e2z;
        double nz = e1x * e2y - e1y * e2x;
        double nl = sqrt(nx * nx + ny * ny + nz * nz);
        if (!(nl > 1e-12)) continue;
        nx /= nl; ny /= nl; nz /= nl;
        double dx = r[3] - r[0], dy = r[4] - r[1], dz = r[5] - r[2];
        if (nx * dx + ny * dy + nz * dz > 0.0) { nx = -nx; ny = -ny; nz = -nz; }
        nrm[0] = nx; nrm[1] = ny; nrm[2] = nz;
    }
}
