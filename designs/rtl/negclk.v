// Falling edges: a clock that one module inverts and passes on in a bus with ordinary signals, registers that sample data
// inputs with it, in the partition of that module and in another one, and a reset that a counter on falling edges ends, as
// test benches do. What follows the reset changes at rising edges only, so when the clock falls the partitions have nothing
// to tell each other but the reset itself (see _falling and _events in tools/gsplit.py).
module negclk_gen (
  input  wire       clk,
  input  wire       rst,
  output wire [2:0] bus,                       // {inverted clock, a register, a constant}
  output wire       run                        // low during the first five cycles
);
  reg [2:0] cnt;
  reg       t;
  always @(negedge clk or posedge rst)
    if (rst) cnt <= 3'd0; else if (cnt != 3'd5) cnt <= cnt + 3'd1;
  always @(posedge clk or posedge rst)
    if (rst) t <= 1'b0; else t <= ~t;
  assign run = cnt == 3'd5;
  assign bus = {~clk, t, 1'b1};
endmodule

// samples the data input just before it changes
module negclk_in (
  input  wire [2:0]  bus,
  input  wire        rst,
  input  wire [15:0] x,
  output reg  [15:0] q
);
  always @(posedge bus[2] or posedge rst)
    if (rst) q <= 16'd0; else q <= bus[1] ? x : x ^ {16{bus[0]}};
endmodule

module negclk_reg #(parameter integer ID = 0) (
  input  wire        clk,
  input  wire        run,
  input  wire [31:0] a,
  input  wire [31:0] b,
  output reg  [31:0] q,
  output wire [31:0] y
);
  assign y = (q ^ {a[15:0], a[31:16]}) * 32'd2654435761;
  always @(posedge clk or negedge run)
    if (!run) q <= ID; else q <= {q[30:0], q[31]} + (a ^ b);
endmodule

module negclk (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] din,
  output wire [31:0] out
);
  wire [2:0]  bus;
  wire        run;
  wire [31:0] x, q1, q2, q3, y1, y2, y3;
  negclk_gen           gen (.clk(clk), .rst(rst), .bus(bus), .run(run));
  negclk_in            in0 (.bus(bus), .rst(rst), .x(din[15:0]), .q(x[15:0]));
  negclk_in            in1 (.bus(bus), .rst(rst), .x(din[31:16]), .q(x[31:16]));
  negclk_reg #(.ID(1)) r1  (.clk(clk), .run(run), .a(x),  .b(q3), .q(q1), .y(y1));
  negclk_reg #(.ID(2)) r2  (.clk(clk), .run(run), .a(q1), .b(y1), .q(q2), .y(y2));
  negclk_reg #(.ID(3)) r3  (.clk(clk), .run(run), .a(q2), .b(y2), .q(q3), .y(y3));
  assign out = y3 ^ q1;
endmodule
