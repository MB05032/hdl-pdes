// Combinational logic that one pass over its functions does not settle: a test for the change gate (tools/nbagate.py).
// Four tiles in a chain; from tile to tile there are combinational paths, the ring closes over registers.

// Bits of one bus depend on other bits of the same bus, which goes back and forth between two blocks: no real loop, but one
// for a simulator that looks at whole variables.
module loops_bus #(parameter integer ID = 0) (
  input  wire        clk,
  input  wire        rst,
  input  wire [15:0] in,
  input  wire [15:0] ring,
  output wire [15:0] out,
  output reg  [15:0] q
);
  reg  [79:0] bus;
  reg  [15:0] r;
  wire [31:0] back;
  always @* begin : find                       // needs the two others
    integer i, at;                             // (`at` keeps its value if no bit is set, but then nobody looks at it)
    reg stop;
    stop = 1'b0;
    bus[15:0] = {bus[35:32], r[11:0]};
    for (i = 0; i < 16; i = i + 1)
      if (!stop) begin
        bus[i] = back[i] ^ bus[16 + i];
        if (back[16 + i] & bus[32 + i]) begin stop = 1'b1; at = i; end
      end
    if (stop) bus[3:0] = at[3:0];
  end
  always @* begin                              // needs the next one
    if (bus[48]) bus[47:16] = {bus[79:64] + ring, bus[63:48] ^ {bus[56:49], bus[64:57]}};
    else         bus[47:16] = {bus[63:48], bus[79:64] - r};
  end
  always @* begin
    if (in[0] ^ r[3]) bus[79:48] = {in, r};
    else              bus[79:48] = {r ^ 16'h5a5a, in + 16'd3};
  end
  loops_back b (.x(bus[79:16]), .sel(r[1:0]), .y(back));
  assign out = bus[15:0];
  always @(posedge clk)
    if (rst) begin r <= 16'h1234 + ID; q <= 16'd0; end
    else begin r <= {r[14:0], r[15] ^ r[4]} ^ (in[1] ? 16'd0 : back[31:16]); q <= out + r; end
endmodule

module loops_back (input wire [63:0] x, input wire [1:0] sel, output reg [31:0] y);
  always @*
    case (sel)
      2'd0: y = x[31:0];
      2'd1: y = x[63:32] ^ {x[15:0], x[31:16]};
      2'd2: y = {x[7:0], x[63:40]};
      default: y = ~x[47:16];
    endcase
endmodule

// A variable of a block takes several values in one pass, one from slow and one from fast inputs, and each is used.
module loops_seq #(parameter integer ID = 0) (
  input  wire        clk,
  input  wire        rst,
  input  wire [15:0] in,
  output reg  [15:0] a,
  output reg  [15:0] b,
  output reg  [15:0] q
);
  reg [15:0] t, slow, fast;
  reg [7:0]  n;
  always @* begin
    t = slow ^ 16'h0f0f;
    a = {t[7:0], t[15:8]} + (slow[0] ? 16'd77 : 16'd5);
    t = in + fast;
    b = t ^ {t[3:0], t[15:4]};
  end
  always @(posedge clk)
    if (rst) begin slow <= 16'd9 + ID; fast <= 16'hACE1; n <= 8'd0; q <= 16'd0; end
    else begin
      n <= n + 8'd1;
      if (n == 8'd200) slow <= slow + in;
      fast <= {fast[14:0], fast[15] ^ fast[13] ^ fast[12] ^ fast[10]};
      q <= a ^ b;
    end
endmodule

module loops (
  input  wire        clk,
  input  wire        rst,
  input  wire [15:0] x,
  output wire [63:0] q,
  output wire [63:0] p,
  output wire [15:0] y
);
  wire [79:0] c;
  assign c[15:0] = x ^ q[63:48];
  genvar g;
  generate for (g = 0; g < 4; g = g + 1) begin : t
    wire [15:0] o, a, b;
    loops_bus #(.ID(g)) bus (.clk(clk), .rst(rst), .in(c[16 * g +: 16]), .ring(p[16 * ((g + 1) % 4) +: 16]), .out(o), .q(q[16 * g +: 16]));
    loops_seq #(.ID(g)) seq (.clk(clk), .rst(rst), .in(o), .a(a), .b(b), .q(p[16 * g +: 16]));
    assign c[16 * (g + 1) +: 16] = a ^ b;
  end endgenerate
  assign y = c[79:64];
endmodule
