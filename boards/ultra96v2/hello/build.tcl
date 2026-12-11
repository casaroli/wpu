# M0 "hello PL" for the Ultra96-v2: Zynq US+ PS + axil_hello on M_AXI_HPM0_FPD.
#
# Usage (from the repo root; `make hello` does this):
#   vivado -mode batch -nojournal -nolog -source boards/ultra96v2/hello/build.tcl \
#          -tclargs <out_dir> <build_id_hex> [jobs]
#
# Produces <out_dir>/hello.bit and <out_dir>/hello.hwh (same base name, as a
# PYNQ Overlay needs), plus utilization and timing reports.

lassign $argv out_dir build_id jobs
if {$out_dir eq "" || $build_id eq ""} { error "usage: -tclargs <out_dir> <build_id_hex> \[jobs\]" }
if {$jobs eq ""} { set jobs 8 }

set root  [file normalize [file join [file dirname [info script]] ../../..]]
set out   [file normalize $out_dir]
set proj  $out/proj
set part  xczu3eg-sbva484-1-i
set board avnet-tria:ultra96v2:part0:1.3

file mkdir $out
create_project -force hello $proj -part $part
set_property board_part $board [current_project]

add_files -norecurse [list \
    $root/rtl/shell/axi/axil_hello.sv \
    $root/boards/ultra96v2/hello/hello_top.v]

# ------------------------------------------------------------ block design
create_bd_design hello
set ps [create_bd_cell -type ip -vlnv xilinx.com:ip:zynq_ultra_ps_e zynq_ps]
apply_bd_automation -rule xilinx.com:bd_rule:zynq_ultra_ps_e \
    -config {apply_board_preset 1} $ps
# HPM0_FPD at 0xA000_0000 (128-bit by default; SmartConnect converts to AXI-Lite).
set_property -dict [list \
    CONFIG.PSU__USE__M_AXI_GP0 1 \
    CONFIG.PSU__USE__M_AXI_GP1 0 \
    CONFIG.PSU__USE__M_AXI_GP2 0 \
    CONFIG.PSU__FPGA_PL0_ENABLE 1 \
    CONFIG.PSU__CRL_APB__PL0_REF_CTRL__FREQMHZ 100 \
] $ps

set hello [create_bd_cell -type module -reference hello_top hello_0]
set_property CONFIG.BUILD_ID "0x$build_id" $hello

apply_bd_automation -rule xilinx.com:bd_rule:axi4 -config [list \
    Clk_master {/zynq_ps/pl_clk0 (100 MHz)} \
    Clk_slave  {Auto} Clk_xbar {Auto} \
    Master {/zynq_ps/M_AXI_HPM0_FPD} Slave {/hello_0/s_axil} \
    ddr_seg {Auto} intc_ip {New AXI SmartConnect} master_apm {0}] \
    [get_bd_intf_pins hello_0/s_axil]
# The PS master's own clock input comes from pl_clk0 as well.
if {[llength [get_bd_nets -of_objects [get_bd_pins zynq_ps/maxihpm0_fpd_aclk]]] == 0} {
    connect_bd_net [get_bd_pins zynq_ps/pl_clk0] [get_bd_pins zynq_ps/maxihpm0_fpd_aclk]
}

assign_bd_address
set seg [get_bd_addr_segs -of_objects [get_bd_addr_spaces zynq_ps/Data] -filter {NAME =~ *hello*}]
set_property offset 0xA0000000 $seg
set_property range  4K         $seg

validate_bd_design
save_bd_design

set bd_file [get_files hello.bd]
generate_target all $bd_file
set wrapper [make_wrapper -files $bd_file -top]
add_files -norecurse $wrapper
set_property top hello_wrapper [current_fileset]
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
report_timing_summary -file $out/timing.rpt -max_paths 10
set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]
puts "WPU-BUILD: WNS = $wns ns"
if {$wns < 0} { error "timing not met (WNS = $wns ns)" }

set impl_dir [get_property DIRECTORY [get_runs impl_1]]
file copy -force [glob $impl_dir/*.bit] $out/hello.bit
set hwh [glob $proj/hello.gen/sources_1/bd/hello/hw_handoff/hello.hwh]
file copy -force $hwh $out/hello.hwh
puts "WPU-BUILD: wrote $out/hello.bit and $out/hello.hwh (BUILD_ID 0x$build_id)"
