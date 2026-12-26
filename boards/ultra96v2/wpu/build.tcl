# M4 WPU overlay for the Ultra96-v2: Zynq US+ PS + 8-context core (axil_wpu) on M_AXI_HPM0_FPD.
#
# Usage (from the repo root; `make wpu` does this):
#   vivado -mode batch -nojournal -nolog -source boards/ultra96v2/wpu/build.tcl \
#          -tclargs <out_dir> <build_id_hex> [jobs] [pl_clk_mhz] [float unit: 1 or 0] [cores: 1 or 2]
#
# Two cores (R4 step C): each has 2 contexts and 32 KiB caches, a register window of its own
# (0xA000_0000 on M_AXI_HPM0_FPD, 0xB000_0000 on M_AXI_HPM1_FPD) and a DDR port of its own
# (S_AXI_HP0_FPD, S_AXI_HP1_FPD). They share the interrupt: IRQ_PEND says which core it was.
#
# Produces <out_dir>/wpu.bit and <out_dir>/wpu.hwh (same base name, as a PYNQ
# Overlay needs), plus utilization and timing reports.

lassign $argv out_dir build_id jobs mhz fpu cores
if {$out_dir eq "" || $build_id eq ""} { error "usage: -tclargs <out_dir> <build_id_hex> \[jobs\]" }
if {$jobs eq ""} { set jobs 8 }
if {$mhz eq ""} { set mhz 100 }
if {$fpu eq ""} { set fpu 1 }
if {$cores eq ""} { set cores 1 }

set root  [file normalize [file join [file dirname [info script]] ../../..]]
set out   [file normalize $out_dir]
set proj  $out/proj
set part  xczu3eg-sbva484-1-i
set board avnet-tria:ultra96v2:part0:1.3

file mkdir $out
create_project -force wpu $proj -part $part
set_property board_part $board [current_project]

add_files -norecurse [list \
    $root/rtl/core/wpu_isa_pkg.sv \
    $root/rtl/core/wpu_ram2.sv \
    $root/rtl/core/wpu_mcache.sv \
    $root/rtl/core/wpu_icache.sv \
    $root/rtl/core/wpu_fpu.sv \
    $root/rtl/core/wpu_core.sv \
    $root/rtl/shell/axi/axil_wpu.sv \
    $root/boards/ultra96v2/wpu/wpu_top.v]

# ------------------------------------------------------------ block design
create_bd_design wpu
set ps [create_bd_cell -type ip -vlnv xilinx.com:ip:zynq_ultra_ps_e zynq_ps]
apply_bd_automation -rule xilinx.com:bd_rule:zynq_ultra_ps_e \
    -config {apply_board_preset 1} $ps
# HPM0_FPD at 0xA000_0000 (128-bit by default; SmartConnect converts to AXI-Lite).
# D-084: no DDR QoS throttle. The board preset switches it on, and it held the A53s'
# writes until a read reached the DDR controller (docs/r2.md section 4); load_bit.py sets the
# same on the board, whose boot image carries the preset.
set_property -dict [list \
    CONFIG.PSU__DDR_QOS_ENABLE 0 \
    CONFIG.PSU__USE__M_AXI_GP0 1 \
    CONFIG.PSU__USE__M_AXI_GP1 [expr {$cores > 1}] \
    CONFIG.PSU__USE__M_AXI_GP2 0 \
    CONFIG.PSU__USE__S_AXI_GP2 1 \
    CONFIG.PSU__SAXIGP2__DATA_WIDTH 128 \
    CONFIG.PSU__USE__S_AXI_GP3 [expr {$cores > 1}] \
    CONFIG.PSU__FPGA_PL0_ENABLE 1 \
    CONFIG.PSU__USE__IRQ0 1 \
    CONFIG.PSU__CRL_APB__PL0_REF_CTRL__FREQMHZ $mhz \
] $ps

if {$cores > 1} { set_property CONFIG.PSU__SAXIGP3__DATA_WIDTH 128 $ps }

for {set i 0} {$i < $cores} {incr i} {
    set wpu [create_bd_cell -type module -reference wpu_top wpu_$i]
    set_property -dict [list CONFIG.BUILD_ID "0x$build_id" CONFIG.FPU $fpu CONFIG.CORES $cores] $wpu
    if {$cores > 1} {
        set_property -dict [list CONFIG.NCTX 2 CONFIG.STACK_AW 13 CONFIG.CSTACK_AW 10 \
            CONFIG.GLOBALS_AW 9 CONFIG.TABLE_AW 11 CONFIG.CACHE_AW 9 CONFIG.IC_AW 9 \
            CONFIG.NBP 1 CONFIG.NWP 1 CONFIG.NKW 4 CONFIG.LINK 1 CONFIG.LK_ID $i] $wpu
    }
    apply_bd_automation -rule xilinx.com:bd_rule:axi4 -config [list \
        Clk_master "/zynq_ps/pl_clk0 ($mhz MHz)" \
        Clk_slave  {Auto} Clk_xbar {Auto} \
        Master "/zynq_ps/M_AXI_HPM${i}_FPD" Slave "/wpu_$i/s_axil" \
        ddr_seg {Auto} intc_ip {New AXI SmartConnect} master_apm {0}] \
        [get_bd_intf_pins wpu_$i/s_axil]
    # The memory master into DDR through S_AXI_HP<i>_FPD (non-coherent, 128-bit).
    apply_bd_automation -rule xilinx.com:bd_rule:axi4 -config [list \
        Clk_master "/zynq_ps/pl_clk0 ($mhz MHz)" \
        Clk_slave  "/zynq_ps/pl_clk0 ($mhz MHz)" Clk_xbar {Auto} \
        Master "/wpu_$i/m_axi" Slave "/zynq_ps/S_AXI_HP${i}_FPD" \
        ddr_seg {Auto} intc_ip {New AXI SmartConnect} master_apm {0}] \
        [get_bd_intf_pins zynq_ps/S_AXI_HP${i}_FPD]
    # The PS ports' own clock inputs come from pl_clk0 as well.
    foreach pin [list maxihpm${i}_fpd_aclk saxihp${i}_fpd_aclk] {
        if {[llength [get_bd_nets -of_objects [get_bd_pins zynq_ps/$pin]]] == 0} {
            connect_bd_net [get_bd_pins zynq_ps/pl_clk0] [get_bd_pins zynq_ps/$pin]
        }
    }
}

# The link between the two (D-114, docs/r4.md section 9)
if {$cores > 1} {
    connect_bd_net [get_bd_pins wpu_0/o_link] [get_bd_pins wpu_1/i_link]
    connect_bd_net [get_bd_pins wpu_1/o_link] [get_bd_pins wpu_0/i_link]
}

# The stop interrupt (D-069): PL-PS IRQ0 bit 0, GIC SPI 89 (interrupt 121). Two cores share
# it: the board's device tree gives the manager this one line.
if {$cores > 1} {
    set any [create_bd_cell -type ip -vlnv xilinx.com:ip:util_vector_logic irq_any]
    set_property -dict [list CONFIG.C_OPERATION or CONFIG.C_SIZE 1] $any
    connect_bd_net [get_bd_pins wpu_0/irq] [get_bd_pins irq_any/Op1]
    connect_bd_net [get_bd_pins wpu_1/irq] [get_bd_pins irq_any/Op2]
    connect_bd_net [get_bd_pins irq_any/Res] [get_bd_pins zynq_ps/pl_ps_irq0]
} else {
    connect_bd_net [get_bd_pins wpu_0/irq] [get_bd_pins zynq_ps/pl_ps_irq0]
}

assign_bd_address
for {set i 0} {$i < $cores} {incr i} {
    set seg [get_bd_addr_segs -of_objects [get_bd_addr_spaces zynq_ps/Data] -filter "NAME =~ *wpu_$i*"]
    set_property offset [lindex {0xA0000000 0xB0000000} $i] $seg
    set_property range  256M $seg
}

validate_bd_design
save_bd_design

set bd_file [get_files wpu.bd]
generate_target all $bd_file
set wrapper [make_wrapper -files $bd_file -top]
add_files -norecurse $wrapper
set_property top wpu_wrapper [current_fileset]
update_compile_order -fileset sources_1

# ------------------------------------------------------------------ build
launch_runs synth_1 -jobs $jobs
wait_on_run synth_1
if {[get_property PROGRESS [get_runs synth_1]] ne "100%"} { error "synthesis failed" }

launch_runs impl_1 -to_step write_bitstream -jobs $jobs
wait_on_run impl_1
if {[get_property PROGRESS [get_runs impl_1]] ne "100%"} { error "implementation failed" }

open_run impl_1
report_utilization    -file $out/utilization.rpt
report_utilization    -file $out/utilization_hier.rpt -hierarchical -hierarchical_depth 4
report_timing_summary -file $out/timing.rpt -max_paths 10
set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]
puts "WPU-BUILD: WNS = $wns ns"
if {$wns < 0} { error "timing not met (WNS = $wns ns)" }

set impl_dir [get_property DIRECTORY [get_runs impl_1]]
file copy -force [glob $impl_dir/*.bit] $out/wpu.bit
set hwh [glob $proj/wpu.gen/sources_1/bd/wpu/hw_handoff/wpu.hwh]
file copy -force $hwh $out/wpu.hwh
puts "WPU-BUILD: wrote $out/wpu.bit and $out/wpu.hwh (BUILD_ID 0x$build_id, $mhz MHz)"
