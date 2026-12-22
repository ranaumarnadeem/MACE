// stale_lines.c -- does an L1D ever keep a line that its L1.5 has evicted?
//
// An invalidation from another core reaches an L1D through its L1.5. A line that leaves the L1.5 must therefore leave the
// L1D too, or later invalidations miss it and the core reads an old value. Each hart loads its own X lines, then loads
// lines that fall in the same L1.5 set but, when the L1D has more sets, in other L1D sets. That evicts X from the L1.5
// only. The next hart then updates X with an atomic, and the owner reads X back with a plain load.
//
// The program does not know the cache sizes, so it repeats this for every L1.5 way size from 512 bytes (4 KB, 8 ways) to
// 8 KB (32 KB, 4 ways), with 16 conflicting lines each time, twice the ways of the widest L1.5.
#include <stdint.h>
#include <stdio.h>
#include "util.h"

#define LINE 4             // 16-byte lines, in 32-bit words
#define LINES_PER_HART 2
#define MIN_WAY 128        // 512 bytes, in words
#define MAX_WAY 2048       // 8 KB
#define CONFLICTS 16
#define WORDS (2 * CONFLICTS * MAX_WAY)

static volatile uint32_t buf[WORDS] __attribute__((aligned(16384)));
static volatile uint32_t arrived __attribute__((aligned(64))) = 0;

static uint32_t atomic_read(volatile uint32_t* mem) {
  uint32_t ret;
  ATOMIC_FETCH_OP(ret, *mem, 0, add, w);
  return ret;
}

static void sync_harts(uint32_t num_harts, uint32_t* phase) {
  __asm__ __volatile__("fence rw, rw" ::: "memory");
  ATOMIC_OP(arrived, 1, add, w);
  *phase += 1;
  while (atomic_read(&arrived) < *phase * num_harts);
  __asm__ __volatile__("fence rw, rw" ::: "memory");
}

// 16 harts' X lines fill the first 512 bytes, which every L1.5 way holds; the next 16 harts use a block 16 KB on.
static volatile uint32_t* x_line(uint32_t hart, uint32_t line) {
  return &buf[(hart / 16) * 2 * MAX_WAY + ((hart % 16) * LINES_PER_HART + line) * LINE];
}

int main(int argc, char** argv) {
  uint32_t hart = argv[0][0], num_harts = argv[0][1];
  uint32_t next = (hart + 1) % num_harts;
  uint32_t phase = 0, stale = 0, lost = 0, sum = 0;
  uint32_t stale_way = 0, got = 0, wanted = 0;

  for (uint32_t way = MIN_WAY; way <= MAX_WAY; way *= 2) {
    uint32_t before[LINES_PER_HART];
    for (uint32_t i = 0; i < LINES_PER_HART; i++) before[i] = atomic_read(x_line(hart, i));
    for (uint32_t i = 0; i < LINES_PER_HART; i++) sum += *x_line(hart, i);
    // Odd multiples of the way size: the same L1.5 set as X, never the same set of an L1D with more sets.
    for (uint32_t k = 1; k < 2 * CONFLICTS; k += 2)
      for (uint32_t i = 0; i < LINES_PER_HART; i++) sum += *(x_line(hart % 16, i) + k * way);
    sync_harts(num_harts, &phase);

    for (uint32_t i = 0; i < LINES_PER_HART; i++) ATOMIC_OP(*x_line(next, i), i + 1, add, w);
    sync_harts(num_harts, &phase);

    for (uint32_t i = 0; i < LINES_PER_HART; i++) {
      uint32_t plain = *x_line(hart, i), want = before[i] + i + 1;
      if (plain != want) {
        if (!stale) { stale_way = way; got = plain; wanted = want; }
        stale++;
      }
      lost += atomic_read(x_line(hart, i)) != want;
    }
    sync_harts(num_harts, &phase);
  }

  for (uint32_t h = 0; h < num_harts; h++) {
    if (h == hart && (stale || lost))
      printf("hart %u: %u stale lines, %u lost updates; first at L1.5 way size %u: read %u, expected %u (%u)\n",
             hart, stale, lost, stale_way * 4, got, wanted, sum);
    sync_harts(num_harts, &phase);
  }
  if (hart == 0) printf("stale_lines done\n");
  return stale != 0 || lost != 0;
}
