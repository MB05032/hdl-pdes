// Partitions that hardly ever look at their inputs: one on a clock that is far slower than the others, and one without any
// clock, whose outputs only leave the design. Messages for them pile up, and a sender must neither wait for them for ever nor
// stop while they wait for another sender that needs it (see room() and the end of step() in the runtime, tools/gsplit.py).
module idle_src (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  always @(posedge clk or posedge rst)
    if (rst) q <= 32'd1; else q <= {q[30:0], q[31] ^ q[21] ^ q[1] ^ q[0]} + {a[7:0], a[31:8]};
endmodule

module idle_slow (
  input  wire        ck,
  input  wire [31:0] a,
  input  wire [31:0] b,
  output reg  [31:0] q
);
  initial q = 32'd0;
  always @(posedge ck) q <= (q << 3) ^ (a * 32'd2654435761) ^ b;
endmodule

module idle_out (
  input  wire [31:0] a,
  input  wire [31:0] b,
  output wire [31:0] y
);
  assign y = (a ^ {b[15:0], b[31:16]}) + 32'd77;
endmodule

module idle (
  input  wire        clk,
  input  wire        cks,
  input  wire        rst,
  output wire [31:0] out,
  output wire [31:0] y
);
  wire [31:0] q0, q1, s;
  idle_src  s0   (.clk(clk), .rst(rst), .a(q1 ^ s), .q(q0));
  idle_src  s1   (.clk(clk), .rst(rst), .a(q0), .q(q1));
  idle_slow slow (.ck(cks), .a(q1), .b(q0), .q(s));
  idle_out  o    (.a(q0), .b(q1), .y(y));
  assign out = s;
endmodule
