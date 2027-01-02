// A block that resets others while the design runs, with an asynchronous reset. Unless a split is built with
// HDLPDES_EXACT_RESETS=1, it takes such a reset for one that only changes while the design starts, and what follows it
// reaches other partitions one clock edge late: a test for the note that says so, and for the exact variant.
module softrst_ctl (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  output reg         srst_n,
  output reg  [31:0] c
);
  reg [15:0] lfsr;
  always @(posedge clk or posedge rst)
    if (rst) begin lfsr <= 16'h5EED; srst_n <= 1'b0; c <= 32'd0; end
    else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      srst_n <= lfsr[6:0] != {3'd1, seed[7] & seed[6] & seed[5], 3'd5};
      c <= c + 32'd1;
    end
endmodule

module softrst_core (
  input  wire        clk,
  input  wire        rst_n,
  input  wire [31:0] a,
  output reg  [31:0] q
);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) q <= 32'd1; else q <= {q[30:0], q[31]} + a;
endmodule

module softrst_mon (
  input  wire        clk,
  input  wire        rst,
  input  wire [31:0] x,
  output reg  [31:0] s
);
  always @(posedge clk)
    if (rst) s <= 32'd0; else s <= (s << 5) + s + x;
endmodule

module softrst (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  output wire [31:0] c,
  output wire [31:0] q0,
  output wire [31:0] q1,
  output wire [31:0] s
);
  wire srst_n;
  softrst_ctl  ctl  (.clk(clk), .rst(rst), .seed(seed), .srst_n(srst_n), .c(c));
  softrst_core a    (.clk(clk), .rst_n(srst_n), .a(c), .q(q0));
  softrst_core b    (.clk(clk), .rst_n(srst_n), .a(q0), .q(q1));
  softrst_mon  mon  (.clk(clk), .rst(rst), .x(q0 ^ q1), .s(s));
endmodule
