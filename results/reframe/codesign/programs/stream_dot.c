// stream_dot.c -- streaming workload for co-design searches: the harts share
// out the dot product of two 20480-element vectors, a contiguous slice each,
// and compute it PASSES times. Every hart checks each pass against a closed
// form and returns nonzero on any mismatch.
//
// The vectors are compile-time constants, 80 KB each. A hart reads its slice
// in order and does not return to a line until the next pass. On a 2x2 mesh a
// slice is 40 KB over the two vectors, more than any L1D or L1.5 of the search
// space holds, so the private caches keep nothing from one pass to the next.
// The four L2 slices together hold both vectors when each is 64 KB and not
// when each is 32 KB. matmul.c places its working set between two L1D sizes in
// the same way. No hart reads a value written at run time.
//
// With X[i] = 3i + 1 and Y[i] = 2i + 5, the sum of X[i]*Y[i] over i < n is
// 6*S2 + 17*S1 + 5n, where S1 = n(n-1)/2 and S2 = (n-1)n(2n-1)/6. A slice is
// the difference of two such sums. Sums are kept modulo 2^32.
#include <stdint.h>
#include <stdio.h>
#include "util.h"

#define N 20480
#define PASSES 2
#define X_ELEM(i) ((i) * 3 + 1)
#define Y_ELEM(i) ((i) * 2 + 5)

// Elements i .. i + 7 of a vector whose element i is M(i), and longer runs.
#define E8(M, i) M(i), M(i + 1), M(i + 2), M(i + 3), M(i + 4), M(i + 5), M(i + 6), M(i + 7)
#define E64(M, i) \
  E8(M, i), E8(M, i + 8), E8(M, i + 16), E8(M, i + 24), E8(M, i + 32), E8(M, i + 40), E8(M, i + 48), E8(M, i + 56)
#define E512(M, i) \
  E64(M, i), E64(M, i + 64), E64(M, i + 128), E64(M, i + 192), E64(M, i + 256), E64(M, i + 320), E64(M, i + 384), \
  E64(M, i + 448)
#define E4096(M, i) \
  E512(M, i), E512(M, i + 512), E512(M, i + 1024), E512(M, i + 1536), E512(M, i + 2048), E512(M, i + 2560), \
  E512(M, i + 3072), E512(M, i + 3584)
#define VECTOR(M) { E4096(M, 0), E4096(M, 4096), E4096(M, 8192), E4096(M, 12288), E4096(M, 16384) }

static const uint32_t X[N] __attribute__((aligned(64))) = VECTOR(X_ELEM);
static const uint32_t Y[N] __attribute__((aligned(64))) = VECTOR(Y_ELEM);

// The dot product of the first n elements.
static uint32_t prefix(uint64_t n) {
  uint64_t s1 = n * (n - 1) / 2;
  uint64_t s2 = (n - 1) * n * (2 * n - 1) / 6;
  return n == 0 ? 0 : (uint32_t)(6 * s2 + 17 * s1 + 5 * n);
}

int main(int argc, char** argv) {
  uint32_t hart_id = argv[0][0];
  uint32_t num_harts = argv[0][1];
  uint32_t first = hart_id * N / num_harts;
  uint32_t last = (hart_id + 1) * N / num_harts;
  uint32_t expected = prefix(last) - prefix(first);
  uint32_t wrong = 0;

  for (uint32_t pass = 0; pass < PASSES; pass++) {
    uint32_t acc = 0;
    for (uint32_t i = first; i < last; i++) {
      acc += X[i] * Y[i];
    }
    wrong += acc != expected;
  }

  if (hart_id == 0) {  // one line of output, not one per hart
    printf("stream_dot %u hart0_mismatches=%u\n", N, wrong);
  }
  return wrong != 0;
}
