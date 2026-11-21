// 8x8 instance of the systolic array benchmark (rtl/systolic_array.v).
module systolic8 (
  input  wire              clk,
  input  wire              rst,
  input  wire [63:0]   a_in,
  input  wire [63:0]   b_in,
  output wire [191:0]  row_sig
);
  systolic_array #(.N(8)) u (.clk(clk), .rst(rst), .a_in(a_in), .b_in(b_in), .row_sig(row_sig));
endmodule
