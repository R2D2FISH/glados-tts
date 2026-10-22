/* the SM64 port's map (sm64-k210 tools/k210game/memory-k210.x): a 3.7 MB image, hart 1 on 192 KB */
MEMORY { SRAM : ORIGIN = 0x80000000, LENGTH = 6M }
REGION_ALIAS("RAM", SRAM);
_stack_size = 64K;
_stack1_size = 192K;
ASSERT(_sbss <= 0x805F0000, "boottest: the loaded image overlaps boot2 at 0x805F0000")
