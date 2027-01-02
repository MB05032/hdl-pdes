// A ring of 32 units, each with a clock of its own. 32 is the limit: a mask of clock edges has two bits for each clock.
module manyclk(input clk0, clk1, clk2, clk3, clk4, clk5, clk6, clk7, clk8, clk9, clk10, clk11, clk12, clk13, clk14, clk15, clk16, clk17, clk18, clk19,
               clk20, clk21, clk22, clk23, clk24, clk25, clk26, clk27, clk28, clk29, clk30, clk31,
               input rst, input [15:0] x, output [15:0] y, output [15:0] z);
  wire [31:0] ck = {clk31, clk30, clk29, clk28, clk27, clk26, clk25, clk24, clk23, clk22, clk21, clk20, clk19, clk18, clk17, clk16, clk15, clk14,
                    clk13, clk12, clk11, clk10, clk9, clk8, clk7, clk6, clk5, clk4, clk3, clk2, clk1, clk0};
  wire [15:0] q [0:31];
  genvar i;
  generate for (i = 0; i < 32; i = i + 1) begin : g
    station u (ck[i], rst, 5'(i), q[(i + 31) % 32], i == 0 ? x : 16'd0, q[i]);
  end endgenerate
  assign y = q[16], z = q[31];
endmodule

module station(input clk, input rst, input [4:0] no, input [15:0] d, input [15:0] x, output reg [15:0] q);
  reg [15:0] a, b;
  always @(posedge clk or posedge rst)
    if (rst) begin a <= {11'd0, no}; b <= 16'h1234; q <= 0; end
    else begin a <= a * 16'd5 + x + 1; b <= {b[14:0], b[15] ^ a[3]} + d; q <= q + (a ^ b); end
endmodule
