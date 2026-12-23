// shared_table.c -- sharing-heavy workload for co-design searches: in every
// round the harts update one shared table together, then every hart reads all
// of it. Each hart checks the table's sum against a closed form after every
// round and returns nonzero on any mismatch, so a stale copy fails the run.
//
// The table is 1536 words, 6 KB, and word i is updated by hart
// i mod num_harts, so on a 2x2 mesh all four harts write into every 16-byte
// line. An update is an atomic add, which the L2 performs. It invalidates the
// copies the other harts read in the round before, so each round's first read
// of a line is a coherence miss in every hart, whatever the size of its
// caches. The reads are plain loads: they go through the L1D, which is what
// makes the invalidations matter. Rounds are separated by an atomic counter, as
// in barrier_atomic.c.
//
// Round r adds 3i + r to word i. After round r word i holds 3ir + r(r+1)/2, so
// the table sums to 3r*S1 + WORDS*r(r+1)/2, where S1 = WORDS(WORDS-1)/2. Every
// value fits in 32 bits.
#include <stdint.h>
#include <stdio.h>
#include "util.h"

#define WORDS 1536
#define ROUNDS 4
#define POLL_BACKOFF 50  // loop iterations between polls of the counter

static volatile uint32_t table[WORDS] __attribute__((aligned(64)));
static volatile uint32_t arrived __attribute__((aligned(64))) = 0;

static uint32_t atomic_read(volatile uint32_t* mem) {
  uint32_t ret;
  ATOMIC_FETCH_OP(ret, *mem, 0, add, w);
  return ret;
}

// Wait until the harts have arrived *count* times in total.
static void wait_for(uint32_t count) {
  ATOMIC_OP(arrived, 1, add, w);
  while (atomic_read(&arrived) < count) {
    for (volatile uint32_t i = 0; i < POLL_BACKOFF; i++);
  }
}

int main(int argc, char** argv) {
  uint32_t hart_id = argv[0][0];
  uint32_t num_harts = argv[0][1];
  const uint32_t s1 = WORDS * (WORDS - 1) / 2;
  uint32_t wrong = 0;

  for (uint32_t r = 1; r <= ROUNDS; r++) {
    for (uint32_t i = hart_id; i < WORDS; i += num_harts) {
      ATOMIC_OP(table[i], 3 * i + r, add, w);
    }
    wait_for((2 * r - 1) * num_harts);  // every update of this round is done

    uint32_t sum = 0;
    for (uint32_t i = 0; i < WORDS; i++) {
      sum += table[i];
    }
    wrong += sum != 3 * r * s1 + WORDS * (r * (r + 1) / 2);
    wait_for(2 * r * num_harts);  // every hart has read the table
  }

  if (hart_id == 0) {  // one line of output, not one per hart
    printf("shared_table %u hart0_mismatches=%u\n", WORDS, wrong);
  }
  return wrong != 0;
}
