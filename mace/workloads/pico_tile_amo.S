# pico_tile_amo.S: the nine RV32A atomic operations on words that belong to
# one tile, and a check that no two tiles drew the same slot. OpenPiton's
# amo*_w.S tests all update one shared word, so on a mesh a tile finds
# another tile's result. As in pico_tile_stores.S, each tile takes a slot
# number from a shared counter with amoadd.w and works only in its own
# 64-byte slot.

#include "riscv_test.h"
#include "test_macros.h"

#define SLOTS 256

# Writes init to the slot word at offset, applies amo_inst with operand,
# and checks the old value it returns, then the new value in memory.
#define TEST_AMO_SLOT( testnum, amo_inst, init, operand, offset, result ) \
    TEST_CASE( testnum, a4, init, \
      addi a3, s1, offset; \
      li  a0, init; \
      sw  a0, 0(a3); \
      li  a1, operand; \
      amo_inst a4, a1, (a3); \
    ) \
    lw  a5, 0(a3); \
    li  x29, result; \
    bne a5, x29, fail;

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

  # The slot's first word is its claim: a tile that drew a slot another
  # tile also drew finds 1 there.
  li TESTNUM, 3
  li t1, 1
  amoswap.w t2, t1, (s1)
  bnez t2, fail

  TEST_AMO_SLOT( 4, amoswap.w, 0x12345678, 0x0f0f0f0f, 4, 0x0f0f0f0f );
  TEST_AMO_SLOT( 5, amoadd.w, 0x12345678, 0x0f0f0f0f, 8, 0x21436587 );
  TEST_AMO_SLOT( 6, amoadd.w, 0x80000000, 0xfffff800, 12, 0x7ffff800 );
  TEST_AMO_SLOT( 7, amoxor.w, 0x12345678, 0x0f0f0f0f, 16, 0x1d3b5977 );
  TEST_AMO_SLOT( 8, amoand.w, 0x12345678, 0x0f0f0f0f, 20, 0x02040608 );
  TEST_AMO_SLOT( 9, amoor.w, 0x12345678, 0x0f0f0f0f, 24, 0x1f3f5f7f );

  # min and max: 0x00000001 and 0xffffffff order one way signed and the
  # other way unsigned
  TEST_AMO_SLOT( 10, amomin.w, 0x00000001, 0xffffffff, 28, 0xffffffff );
  TEST_AMO_SLOT( 11, amomin.w, 0x80000000, 0xfffff800, 32, 0x80000000 );
  TEST_AMO_SLOT( 12, amomax.w, 0x00000001, 0xffffffff, 36, 0x00000001 );
  TEST_AMO_SLOT( 13, amomax.w, 0x80000000, 0xfffff800, 40, 0xfffff800 );
  TEST_AMO_SLOT( 14, amominu.w, 0xffffffff, 0x00000001, 44, 0x00000001 );
  TEST_AMO_SLOT( 15, amominu.w, 0x80000000, 0xfffff800, 48, 0x80000000 );
  TEST_AMO_SLOT( 16, amomaxu.w, 0xffffffff, 0x00000001, 52, 0xffffffff );
  TEST_AMO_SLOT( 17, amomaxu.w, 0x80000000, 0xfffff800, 56, 0xfffff800 );

  # A second operation on a word finds the first one's result.
  TEST_CASE( 18, a4, 0x21436587, \
    addi a3, s1, 8; \
    li  a1, 1; \
    amoadd.w a4, a1, (a3); \
  )
  TEST_CASE( 19, a5, 0x21436588, lw a5, 0(a3) );

  # The claim still holds 1.
  TEST_CASE( 20, a5, 1, lw a5, 0(s1) );

  TEST_PASSFAIL

RVTEST_CODE_END

  .data
RVTEST_DATA_BEGIN

  .balign 64
ticket: .word 0
  .balign 64
slots: .fill SLOTS * 16, 4, 0

RVTEST_DATA_END
