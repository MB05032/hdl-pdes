// Data inputs change right after their clock has fallen, after all clock events of that moment. Registers on a divided clock
// that has an edge at the same moment (its divider works on falling edges, or on another input clock) sample the values from
// before: a test for splits in which such registers, and the logic between the inputs and them, are not in the partition of
// the divider (late inputs in tools/gsplit.py).
module latein_div (
  input  wire clk,
  input  wire clkb,
  input  wire rst,
  output reg  fclk,                            // from falling edges of clk
  output reg  bclk                             // from clkb
);
  always @(negedge clk or posedge rst)
    if (rst) fclk <= 1'b0; else fclk <= ~fclk;
  always @(posedge clkb or posedge rst)
    if (rst) bclk <= 1'b0; else bclk <= ~bclk;
endmodule

// on the undivided clock: y follows the inputs and a register of another module, z the inputs and its own register
module latein_mix (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] x,
  input  wire [31:0] a,
  output reg  [31:0] r,
  output wire [31:0] y,
  output wire [31:0] z
);
  assign y = (x ^ {a[7:0], a[31:8]}) * 32'd2654435761;
  assign z = r + x;
  always @(posedge clk)
    if (rst) r <= 32'd1; else r <= {r[30:0], r[31]} ^ x ^ a;
endmodule

// on a divided clock: samples the inputs directly and through the module above
module latein_reg #(parameter integer ID = 0) (
  input  wire        ck,
  input  wire        rst,
  input  wire [31:0] x,
  input  wire [31:0] y,
  input  wire [31:0] z,
  output reg  [31:0] s,
  output reg  [31:0] p,
  output wire [31:0] f
);
  assign f = s ^ (p + x);
  always @(posedge ck or posedge rst)
    if (rst) begin s <= 32'd3 + ID; p <= 32'd5; end
    else begin s <= (s << 5) + s + x; p <= p ^ (y + {z[0], z[31:1]}); end
endmodule

module latein (
  input  wire        clk,
  input  wire        clkb,
  input  wire        rst,
  input  wire [31:0] din,
  output wire [31:0] r,
  output wire [31:0] sf,
  output wire [31:0] pf,
  output wire [31:0] sb,
  output wire [31:0] pb,
  output wire [31:0] o
);
  wire fclk, bclk;
  wire [31:0] y, z, ff, fb;
  latein_div             div  (.clk(clk), .clkb(clkb), .rst(rst), .fclk(fclk), .bclk(bclk));
  latein_mix             mix  (.clk(clk), .rst(rst), .x(din), .a(sf), .r(r), .y(y), .z(z));
  latein_reg #(.ID(1))   regf (.ck(fclk), .rst(rst), .x(din), .y(y), .z(z), .s(sf), .p(pf), .f(ff));
  latein_reg #(.ID(2))   regb (.ck(bclk), .rst(rst), .x(din), .y(y), .z(ff), .s(sb), .p(pb), .f(fb));
  assign o = ff ^ fb;
endmodule
