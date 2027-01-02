// What designs also have, for the regression of tools/gsplit.py: registers that start with a value of their own and have no
// reset (in the top module, in a block that is flattened, in one that is not), a memory with contents, a derived clock that
// is high from the start, an output that is an input, one that nothing drives, a bus with three-state drivers in two
// blocks, and memories with very long parameters: contents of 131,072 bits, and 301 write ports, whose priorities are 90,601.
module corner (input wire clk, input wire rst, input wire [15:0] din, output wire [31:0] out, output wire [15:0] echo,
               output wire [7:0] open, output reg [15:0] bus_q, output wire [31:0] held, output wire [31:0] mem);
  reg  [15:0] lfsr = 16'hace1;
  reg  [7:0]  partly;                          // four bits with a value, four without
  reg         hold = 1'b1;
  wire [15:0] a, b;
  wire [15:0] shared;
  wire        ck2 = clk | hold;                // high from the start (which 5.032 takes for an edge)
  initial partly[7:4] = 4'd9;
  always @(posedge clk) begin
    lfsr   <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
    partly <= rst ? {partly[7:4], 4'd0} : partly + {7'd0, lfsr[0]};
    hold   <= lfsr[5:4] == 2'd0;
    bus_q  <= shared;
  end
  corner_wrap w (.clk(clk), .x(din), .a(a), .b(b));
  corner_talk t0 (.clk(clk), .on(lfsr[1:0] == 2'd0), .x(a), .y(shared));
  corner_talk t1 (.clk(clk), .on(lfsr[1:0] != 2'd0), .x(b), .y(shared));
  corner_count #(.START(16'h0777)) h0 (.clk(ck2), .x(a), .q(held[15:0]));
  corner_count #(.START(16'h5a5a)) h1 (.clk(ck2), .x(b), .q(held[31:16]));
  corner_table tb (.clk(clk), .at(a[12:0]), .q(mem[15:0]));
  corner_clear cl (.clk(clk), .rst(rst), .on(b[0]), .at(b[9:1]), .x(mem[15:0]), .q(mem[31:16]));
  assign echo = din;
  assign out  = {a ^ b, lfsr[7:0], partly};
endmodule

// Its two children go to different partitions, so its own registers and memory are placed one by one.
module corner_wrap (input wire clk, input wire [15:0] x, output wire [15:0] a, output wire [15:0] b);
  reg  [7:0] rom [0:15];
  reg  [3:0] at   = 4'd3;
  reg  [7:0] word = 8'h5a;
  integer i;
  initial for (i = 0; i < 16; i = i + 1) rom[i] = 8'd17 * i[7:0] + 8'd3;
  always @(posedge clk) begin
    at   <= at + 4'd7;
    word <= rom[at] ^ word;
  end
  corner_count #(.START(16'h1234)) c0 (.clk(clk), .x({word, x[7:0]}), .q(a));
  corner_count #(.START(16'hbeef)) c1 (.clk(clk), .x({x[15:8], word}), .q(b));
endmodule

module corner_count #(parameter START = 16'd0) (input wire clk, input wire [15:0] x, output reg [15:0] q);
  initial q = START;
  always @(posedge clk) q <= {q[14:0], q[15]} + x;
endmodule

module corner_talk (input wire clk, input wire on, input wire [15:0] x, output wire [15:0] y);
  reg [15:0] r = 16'h00ff;
  always @(posedge clk) r <= r ^ x;
  assign y = on ? r : 16'bz;
endmodule

module corner_table (input wire clk, input wire [12:0] at, output reg [15:0] q);
  reg [15:0] rom [0:8191];
  integer i;
  initial for (i = 0; i < 8192; i = i + 1) rom[i] = i[15:0] * 16'd40503 ^ {3'd0, i[12:0]};
  always @(posedge clk) q <= rom[at];
endmodule

module corner_clear (input wire clk, input wire rst, input wire on, input wire [8:0] at, input wire [15:0] x, output reg [15:0] q);
  reg [15:0] ram [0:299];
  integer i;
  always @(posedge clk) begin
    if (rst) for (i = 0; i < 300; i = i + 1) ram[i] <= i[15:0];
    else if (on && at < 9'd300) ram[at] <= x;
    q <= at < 9'd300 ? ram[at] : x;
  end
endmodule
