/* Last 64 KB of the 6 MB general SRAM: images below 0x805F0000 can be loaded over us. */
MEMORY { SRAM : ORIGIN = 0x805F0000, LENGTH = 64K }
REGION_ALIAS("RAM", SRAM);
_stack_size = 16K;
