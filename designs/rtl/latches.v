// Latches that can be open when their data changes. An eval settles changed inputs together with the new levels of the clocks,
// so what such a latch should have taken has to be settled before the next clock edge closes it (Split._latch_inputs in
// tools/gsplit.py). The latch of a clock gate is closed when its data changes, and can wait.

// open while the clock is high, behind registers on rising edges
module latches_hi (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  reg [31:0] r, l, s;
  always @(posedge clk or posedge rst)
    if (rst) r <= 32'd7; else r <= r * 32'd1664525 + 32'd1013904223;
  always @* if (clk) l = r ^ {r[12:0], r[31:13]};
  always @(negedge clk or posedge rst)                       // samples what the latch holds from now on
    if (rst) s <= 32'd0; else s <= l;
  always @(posedge clk or posedge rst)
    if (rst) q <= 32'd0; else q <= {q[30:0], q[31]} + (s ^ a);
endmodule

// open while the clock is low, behind registers on falling edges
module latches_lo (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  reg [31:0] n, m;
  always @(negedge clk or posedge rst)
    if (rst) n <= 32'd9; else n <= n * 32'd22695477 + 32'd1;
  always @* if (!clk) m = n ^ {n[8:0], n[31:9]};
  always @(posedge clk or posedge rst)
    if (rst) q <= 32'd0; else q <= {q[28:0], q[31:29]} + (m ^ a);
endmodule

// a gated clock
module latches_gate (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  reg [31:0] r;
  reg        en;
  wire       gclk = clk & en;
  always @(posedge clk or posedge rst)
    if (rst) r <= 32'd3; else r <= r * 32'd69069 + 32'd5;
  always @* if (!clk) en = r[20] ^ r[27];
  always @(posedge gclk or posedge rst)
    if (rst) q <= 32'd0; else q <= {q[24:0], q[31:25]} ^ a ^ r;
endmodule

// data inputs change after the falling edge: open then, and closed by one
module latches_in (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] din,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  reg [31:0] n, m, h;
  always @(negedge clk or posedge rst)
    if (rst) n <= 32'd1; else n <= {n[29:0], n[31:30]} + (din ^ a);
  always @* if (!clk) m = din + {din[4:0], din[31:5]};
  always @* if (din[0]) h = q ^ n;
  always @(posedge clk or posedge rst)
    if (rst) q <= 32'd0; else q <= {q[26:0], q[31:27]} + (m ^ n) + h;
endmodule

// a register that closes a latch of another module at the edge that changes its data: the latch keeps the data from before
module latches_sel (
  input  wire        clk,
  input  wire        rst,
  output reg         en
);
  reg [31:0] s;
  always @(posedge clk or posedge rst)
    if (rst) begin s <= 32'd5; en <= 1'b0; end
    else begin s <= s * 32'd1103515245 + 32'd12345; en <= s[19] ^ s[30]; end
endmodule

module latches_tie (
  input  wire        clk,
  input  wire        rst,
  input  wire        en,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  reg [31:0] r, k;
  always @(posedge clk or posedge rst)
    if (rst) r <= 32'd8; else r <= {r[21:0], r[31:22]} + a + 32'd1;
  always @* if (en) k = r;
  always @(posedge clk or posedge rst)
    if (rst) q <= 32'd0; else q <= q ^ k;
endmodule

// a gate for a clock from another module, which clocks registers here too: the clock closes the latch in the moment in which a third
// module changes the latch's data
module latches_div (
  input  wire        clk,
  input  wire        rst,
  output reg         ck2
);
  always @(posedge clk or posedge rst)
    if (rst) ck2 <= 1'b0; else ck2 <= ~ck2;
endmodule

module latches_div_gate (
  input  wire        ck2,
  input  wire        rst,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  reg [31:0] c;
  reg        en;
  wire       gck = ck2 & en;
  always @(posedge ck2 or posedge rst)
    if (rst) c <= 32'd4; else c <= c * 32'd69069 + a;
  always @* if (!ck2) en = a[3] ^ a[17];
  always @(posedge gck or posedge rst)
    if (rst) q <= 32'd0; else q <= {q[23:0], q[31:24]} ^ c;
endmodule

module latches (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] din,
  output wire [31:0] out
);
  wire [31:0] h, l, g, i, t, d;
  wire        en, ck2;
  latches_hi   hi (.clk(clk), .rst(rst), .a(g), .q(h));
  latches_lo   lo (.clk(clk), .rst(rst), .a(h), .q(l));
  latches_gate ga (.clk(clk), .rst(rst), .a(l), .q(g));
  latches_in   di (.clk(clk), .rst(rst), .din(din), .a(t), .q(i));
  latches_sel  se (.clk(clk), .rst(rst), .en(en));
  latches_tie  ti (.clk(clk), .rst(rst), .en(en), .a(i), .q(t));
  latches_div      dv (.clk(clk), .rst(rst), .ck2(ck2));
  latches_div_gate dg (.ck2(ck2), .rst(rst), .a(h), .q(d));
  assign out = h ^ l ^ g ^ i ^ t ^ d;
endmodule
