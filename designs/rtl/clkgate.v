// Four tiles, each on a gated clock of its own. The gate is a module with another one inside (a synchronizer for its
// enable), so its latch and its AND gate are flattened into the logic between the units: a test for splits that cut
// between the users of such a clock (gate_latches in tools/gsplit.py).
module clkgate_sync (input wire clk, input wire d, output reg q);
  reg m;
  always @(posedge clk) begin m <= d; q <= m; end
endmodule

module clkgate_gate (input wire clk, input wire en, output wire gclk);
  wire en_s;
  reg  lat;
  clkgate_sync sync (.clk(clk), .d(en), .q(en_s));
  always @* if (~clk) lat = en_s;
  assign gclk = clk & lat;
endmodule

// on the main clock: turns the next tile's clock on and off, and follows a register on this tile's gated clock
module clkgate_ctl #(parameter integer ID = 0) (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  input  wire [15:0] x,
  output reg         en,
  output reg  [15:0] mon
);
  reg [15:0] lfsr;
  always @(posedge clk)
    if (rst) begin lfsr <= 16'hBEEF + ID; en <= 1'b1; mon <= 16'd0; end
    else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (lfsr[2:0] == 3'd0) en <= lfsr[8] | (seed == 8'd7);
      mon <= {mon[14:0], mon[15] ^ mon[4]} ^ x;
    end
endmodule

// on the gated clock
module clkgate_core #(parameter integer ID = 0) (
  input  wire        gclk,
  input  wire        rst,
  input  wire [15:0] a,
  input  wire [15:0] b,
  output reg  [15:0] q,
  output wire [15:0] f
);
  reg [15:0] r;
  assign f = r * 16'd40503 + a;                // (a combinational path from the ring to the bank)
  always @(posedge gclk or posedge rst)
    if (rst) begin r <= 16'd1 + ID; q <= 16'd0; end
    else begin r <= {r[0], r[15:1]} + b; q <= f ^ (b << 3); end
endmodule

module clkgate_bank (
  input  wire        gclk,
  input  wire        rst,
  input  wire [15:0] d,
  output wire [15:0] o
);
  reg [15:0] m [0:15];
  reg [3:0]  p;
  integer k;
  initial for (k = 0; k < 16; k = k + 1) m[k] = 16'd0;
  assign o = m[p + 4'd1];
  always @(posedge gclk or posedge rst)
    if (rst) p <= 4'd0; else p <= p + 4'd1;
  always @(posedge gclk) m[p] <= d;
endmodule

module clkgate (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  output wire [63:0] mon,
  output wire [63:0] q
);
  wire [3:0] en;
  genvar g;
  generate for (g = 0; g < 4; g = g + 1) begin : t
    wire gclk;
    wire [15:0] f, o;
    clkgate_ctl  #(.ID(g)) ctl (.clk(clk), .rst(rst), .seed(seed), .x(q[16 * g +: 16]), .en(en[g]), .mon(mon[16 * g +: 16]));
    clkgate_gate gate (.clk(clk), .en(en[(g + 3) % 4]), .gclk(gclk));
    clkgate_core #(.ID(g)) core (.gclk(gclk), .rst(rst), .a(q[16 * ((g + 1) % 4) +: 16]), .b(o), .q(q[16 * g +: 16]), .f(f));
    clkgate_bank bank (.gclk(gclk), .rst(rst), .d(f), .o(o));
  end endgenerate
endmodule
