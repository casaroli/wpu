/* Start-up for the Ibex simple_system: vectors, stack, gp, bss, the cycle and
   instruction counters, main(), then stop the simulation (SIM_CTRL). */
#define SIM_CTRL_CTRL 0x20008

    .section .vectors, "ax"
    .option push
    .option norvc
    .org 0x00
    .rept 32
    jal x0, _trap
    .endr
    .org 0x80
    jal x0, _reset
    .option pop

    .section .text.reset, "ax"
    .global _reset
_reset:
    .option push
    .option norelax
    la gp, __global_pointer$
    .option pop
    la sp, _stack_top
    la t0, _bss_start
    la t1, _bss_end
1:  bgeu t0, t1, 2f
    sw zero, 0(t0)
    addi t0, t0, 4
    j 1b
2:  csrw mcountinhibit, zero
    li a0, 0
    li a1, 0
    call main
    call _exit

_trap:
    csrr a0, mcause
    csrr a1, mepc
    csrr a2, mtval
    call trap_report
    li t0, SIM_CTRL_CTRL
    li t1, 1
    sw t1, 0(t0)
3:  wfi
    j 3b
