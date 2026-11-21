// 16x16 instance of the systolic array benchmark (rtl/systolic_array.v).
module systolic16 (
  input  wire              clk,
  input  wire              rst,
  input  wire [127:0]   a_in,
  input  wire [127:0]   b_in,
  output wire [383:0]  row_sig
);
  systolic_array #(.N(16)) u (.clk(clk), .rst(rst), .a_in(a_in), .b_in(b_in), .row_sig(row_sig));
endmodule
