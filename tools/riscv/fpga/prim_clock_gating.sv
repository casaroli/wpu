// Clock gating for the out-of-context area runs (tools/riscv/area.py): none, as in
// lowRISC's prim_xilinx_clock_gating with NoFpgaGate (the WPU gates no clocks either).
module prim_clock_gating #(
  parameter bit NoFpgaGate = 1'b1,
  parameter bit FpgaBufGlobal = 1'b1
) (
  input        clk_i,
  input        en_i,
  input        test_en_i,
  output logic clk_o
);
  assign clk_o = clk_i;
endmodule
