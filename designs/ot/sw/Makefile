# Builds rom.elf; tools/gen_ot.py scrambles it into the rom_ctrl image.
CC = riscv64-unknown-elf-gcc
CFLAGS = -march=rv32imc_zicsr -mabi=ilp32 -O2 -ffreestanding -nostdlib -fno-builtin -Wall
rom.elf: crt0.S main.c link.ld
	$(CC) $(CFLAGS) -T link.ld -o $@ crt0.S main.c
	riscv64-unknown-elf-size $@
