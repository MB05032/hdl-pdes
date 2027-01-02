// Data inputs that reset registers. They change while the clock is low, so what they reset has its new value half a cycle before the rising edge
// that samples it. This unit also has a register on the falling edge: its partition evaluates that edge before the inputs change, and nobody waits
// for anything from it until the next one.
module pinrst_a (input wire clk, input wire rst, input wire [7:0] d, output reg [7:0] sum);
  reg [7:0] cnt, low;
  reg [7:0] m [0:15];
  wire clr = d[1] & d[4] & d[6];
  always @(posedge clk or posedge clr) if (clr) cnt <= 8'h64; else cnt <= cnt + 8'h1d;
  always @(posedge clk) m[cnt[3:0]] <= sum;
  always @(negedge clk or posedge rst) if (rst) low <= 0; else low <= low + m[low[3:0]] + 8'h3;
  always @(posedge clk or posedge rst) if (rst) sum <= 0; else sum <= {sum[6:0], sum[7]} ^ cnt ^ low;
endmodule

module pinrst_b (input wire clk, input wire rst, input wire [7:0] a, output reg [15:0] q);
  always @(posedge clk or posedge rst) if (rst) q <= 0; else q <= q * 16'd5 + {8'h0, a};
endmodule

module pinrst (input wire clk, input wire rst, input wire [7:0] d, output wire [15:0] q);
  wire [7:0] sum;
  pinrst_a a (.clk(clk), .rst(rst), .d(d), .sum(sum));
  pinrst_b b (.clk(clk), .rst(rst), .a(sum), .q(q));
endmodule
