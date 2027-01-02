// A clock that is switched between the main clock and half of it, by a multiplexer beside the dividers in one module (as in
// the clock managers of many SoCs), and signals that change at several levels of a time step: a register on the switched
// clock changes with the main clock's registers or, one level later, with those of the divided clock, and what follows
// registers of several clocks changes with each of them. Logic on the divided clocks samples such signals in between: a test
// for splits that cut them (early versions in tools/gsplit.py), and for clock gates on such a clock.
module clkmux_gen (
  input  wire clk,
  input  wire rst,
  input  wire slow,
  output wire cclk,                            // the main clock, or half of it
  output wire hclk,                            // half
  output wire qclk                             // a quarter, made from half
);
  reg d2, d4, sel;
  always @(posedge clk or posedge rst)
    if (rst) begin d2 <= 1'b0; sel <= 1'b0; end
    else begin d2 <= ~d2; sel <= slow; end
  always @(posedge d2 or posedge rst)
    if (rst) d4 <= 1'b0; else d4 <= ~d4;
  assign cclk = sel ? d2 : clk;
  assign hclk = d2;
  assign qclk = d4;
endmodule

// on the main clock: when to switch, and a register that follows the switched domain. y also follows a register on the clock's
// falling edge, and comes back through another module (z) before the clock rises again: whoever passes it on must have it by
// then, although its registers do not need it until later
module clkmux_main (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  input  wire [31:0] x,
  input  wire [31:0] z,
  output reg         slow,
  output reg  [31:0] m,
  output wire [31:0] y
);
  reg [15:0] lfsr;
  reg [7:0]  fall;
  always @(negedge clk)
    if (rst) fall <= 8'd0; else fall <= m[15:8] ^ seed;
  always @(posedge clk)
    if (rst) begin lfsr <= 16'hACE1; slow <= 1'b0; m <= 32'd5; end
    else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (lfsr[3:0] == 4'd0) slow <= lfsr[9] | (seed == 8'd7);
      m <= {m[30:0], m[31] ^ m[21]} + (x ^ z);
    end
  assign y = m ^ {x[15:0], x[31:16]} ^ {4{fall}};
endmodule

// on the switched clock
module clkmux_core (
  input  wire        cclk,
  input  wire        rst,
  input  wire [31:0] a,
  input  wire [31:0] b,
  output reg  [31:0] q,
  output wire [31:0] f
);
  assign f = q * 32'd2654435761 + a;
  always @(posedge cclk or posedge rst)
    if (rst) q <= 32'd1; else q <= {q[0], q[31:1]} + (a ^ b);
endmodule

// on one of the divided clocks; g follows the inputs too
module clkmux_dom #(parameter integer ID = 0) (
  input  wire        ck,
  input  wire        rst,
  input  wire [31:0] a,
  input  wire [31:0] b,
  output reg  [31:0] s,
  output wire [31:0] g
);
  assign g = s + (a ^ {b[7:0], b[31:8]});
  always @(posedge ck or posedge rst)
    if (rst) s <= 32'd3 + ID; else s <= (s << 5) + s + (a ^ (b >> 3));
endmodule

// a clock gate on the switched clock. Its latch takes data from registers on this clock, in another module and here: whatever
// level the clock's edge has, the latch has closed when they change, and it opens again if the clock is switched just then
module clkmux_gated #(parameter integer ID = 0) (
  input  wire        cclk,
  input  wire        rst,
  input  wire [31:0] a,
  output reg  [31:0] p
);
  reg [31:0] r;
  reg        en;
  wire       gck = cclk & en;
  always @* if (!cclk) en = a[5] ^ r[9 + ID];
  always @(posedge cclk or posedge rst)
    if (rst) r <= 32'd6 + ID; else r <= r * 32'd69069 + a;
  always @(posedge gck or posedge rst)
    if (rst) p <= 32'd1; else p <= {p[25:0], p[31:26]} ^ r;
endmodule

module clkmux (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  output wire [31:0] m,
  output wire [31:0] q,
  output wire [31:0] s,
  output wire [31:0] w,
  output wire [31:0] th,
  output wire [31:0] tq,
  output wire [31:0] tb,
  output wire [31:0] ga,
  output wire [31:0] gb
);
  wire slow, cclk, hclk, qclk;
  wire [31:0] y, z, f, g, h, gh, gq;
  clkmux_gen  gen  (.clk(clk), .rst(rst), .slow(slow), .cclk(cclk), .hclk(hclk), .qclk(qclk));
  clkmux_main main (.clk(clk), .rst(rst), .seed(seed), .x(q), .z(z), .slow(slow), .m(m), .y(y));
  clkmux_core core (.cclk(cclk), .rst(rst), .a(m), .b(s), .q(q), .f(f));
  // f changes at levels 0 and 1, g too, h at levels 0, 1 and 2
  clkmux_dom #(.ID(1)) half    (.ck(hclk), .rst(rst), .a(f), .b(y), .s(s), .g(g));
  clkmux_dom #(.ID(2)) quarter (.ck(qclk), .rst(rst), .a(g), .b(f), .s(w), .g(h));
  clkmux_dom #(.ID(3)) tailh   (.ck(hclk), .rst(rst), .a(h), .b(m), .s(th), .g(gh));
  clkmux_dom #(.ID(4)) tailq   (.ck(qclk), .rst(rst), .a(h), .b(gh), .s(tq), .g(gq));
  clkmux_dom #(.ID(5)) back    (.ck(hclk), .rst(rst), .a(y), .b(q), .s(tb), .g(z));
  clkmux_gated #(.ID(0)) gate0 (.cclk(cclk), .rst(rst), .a(q), .p(ga));
  clkmux_gated #(.ID(1)) gate1 (.cclk(cclk), .rst(rst), .a(ga), .p(gb));
endmodule
