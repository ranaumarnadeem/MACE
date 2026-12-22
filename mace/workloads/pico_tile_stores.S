# pico_tile_stores.S: stores of each width, checked by loads, on words that
# belong to one tile. OpenPiton's sb.S, sh.S, and sw.S store to one shared
# label, so on a mesh a tile can load a value that another tile stored. A
# PicoRV32 tile has no ID register, so each tile takes a slot number from a
# shared counter with amoadd.w and stores only into its own 64-byte slot.
# No other tile's data shares that line.

#include "riscv_test.h"
#include "test_macros.h"

#define SLOTS 256

# Stores result at offset from the middle of the tile's slot and loads it
# back with load_inst.
#define TEST_ST_SLOT( testnum, load_inst, store_inst, result, offset ) \
    TEST_CASE( testnum, x3, result, \
      addi x1, s1, 32; \
      li  x2, result; \
      store_inst x2, offset(x1); \
      load_inst x3, offset(x1); \
    )

# Writes word to the middle of the slot, stores part over it with
# store_inst at byte offset, and checks the whole word: a narrow store
# changes only its own bytes.
#define TEST_ST_MERGE( testnum, store_inst, word, part, offset, result ) \
    TEST_CASE( testnum, x3, result, \
      addi x1, s1, 32; \
      li  x2, word; \
      sw  x2, 0(x1); \
      li  x2, part; \
      store_inst x2, offset(x1); \
      lw  x3, 0(x1); \
    )

RVTEST_RV32U
RVTEST_CODE_BEGIN

  # The slot number is the counter's old value.
  li TESTNUM, 2
  la t0, ticket
  li t1, 1
  amoadd.w s0, t1, (t0)
  li t1, SLOTS
  bgeu s0, t1, fail
  la s1, slots
  slli t2, s0, 6
  add s1, s1, t2

  # sw, at offsets across the slot
  TEST_ST_SLOT( 3, lw, sw, 0x00aa00aa, 0 );
  TEST_ST_SLOT( 4, lw, sw, 0xaa00aa00, 4 );
  TEST_ST_SLOT( 5, lw, sw, 0x0aa00aa0, -4 );
  TEST_ST_SLOT( 6, lw, sw, 0xa00aa00a, 28 );
  TEST_ST_SLOT( 7, lw, sw, 0x12345678, -32 );

  # sh, with sign and zero extension
  TEST_ST_SLOT( 8, lh, sh, 0x000000aa, 0 );
  TEST_ST_SLOT( 9, lh, sh, 0xffffaa00, 2 );
  TEST_ST_SLOT( 10, lhu, sh, 0x0000a00a, -2 );
  TEST_ST_SLOT( 11, lh, sh, 0xffffa00a, 6 );
  TEST_ST_SLOT( 12, lh, sh, 0x00000aa0, -6 );

  # sb, with sign and zero extension
  TEST_ST_SLOT( 13, lb, sb, 0xffffffaa, 0 );
  TEST_ST_SLOT( 14, lb, sb, 0x00000000, 1 );
  TEST_ST_SLOT( 15, lb, sb, 0xffffffa0, -1 );
  TEST_ST_SLOT( 16, lbu, sb, 0x0000000a, 3 );
  TEST_ST_SLOT( 17, lb, sb, 0x0000005a, -3 );

  # Each byte and halfword lane
  TEST_ST_MERGE( 18, sb, 0x11223344, 0xaa, 0, 0x112233aa );
  TEST_ST_MERGE( 19, sb, 0x11223344, 0xaa, 1, 0x1122aa44 );
  TEST_ST_MERGE( 20, sb, 0x11223344, 0xaa, 2, 0x11aa3344 );
  TEST_ST_MERGE( 21, sb, 0x11223344, 0xaa, 3, 0xaa223344 );
  TEST_ST_MERGE( 22, sh, 0x11223344, 0xbbcc, 0, 0x1122bbcc );
  TEST_ST_MERGE( 23, sh, 0x11223344, 0xbbcc, 2, 0xbbcc3344 );

  # The first and last words of the slot, which only cases 7 and 6 wrote,
  # still hold their values.
  TEST_CASE( 24, x3, 0x12345678, lw x3, 0(s1) );
  TEST_CASE( 25, x3, 0xa00aa00a, lw x3, 60(s1) );

  TEST_PASSFAIL

RVTEST_CODE_END

  .data
RVTEST_DATA_BEGIN

  .balign 64
ticket: .word 0
  .balign 64
slots: .fill SLOTS * 16, 4, 0

RVTEST_DATA_END
