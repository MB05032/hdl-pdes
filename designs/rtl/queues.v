// Two units that send each other a bus. In each of them it goes through a queue, and behind that the unit reads two thirds of it.
module queues(input clk, input rst, output [7:0] y, output [7:0] z);
  wire [23:0] a, b;
  left l (clk, rst, b, a, y);
  right r (clk, rst, a, b, z);
endmodule

module queue(input clk, input rst, input [23:0] d, output [23:0] q);
  reg [7:0] lo0, mid0, hi0, lo1, mid1, hi1;
  always @(posedge clk)
    if (rst) begin lo0 <= 1; mid0 <= 2; hi0 <= 3; lo1 <= 4; mid1 <= 5; hi1 <= 6; end
    else begin lo0 <= d[7:0]; mid0 <= d[15:8]; hi0 <= d[23:16]; lo1 <= lo0; mid1 <= mid0; hi1 <= hi0; end
  assign q = {hi1, mid1, lo1};
endmodule

module left(input clk, input rst, input [23:0] d, output reg [23:0] q, output [7:0] y);
  wire [23:0] x;
  queue u (clk, rst, d, x);
  always @(posedge clk) if (rst) q <= 24'h123456; else q <= {q[20:0], q[23:21]} + {x[7:0], x[15:8], x[7:0] ^ x[15:8]};
  assign y = x[7:0];
endmodule

module right(input clk, input rst, input [23:0] d, output reg [23:0] q, output [7:0] z);
  wire [23:0] x;
  queue u (clk, rst, d, x);
  always @(posedge clk) if (rst) q <= 24'h654321; else q <= {q[11:0], q[23:12]} ^ {x[23:16], x[15:8], x[23:16] + x[15:8]};
  assign z = x[23:16];
endmodule
