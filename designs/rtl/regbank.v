// Register banks behind a bus that is idle most of the time. A test for change gating (tools/nbagate.py): the logic is
// address decoders with many comparisons, which Verilator turns into look-up tables, and memories, one of them written in
// every cycle, mostly with what it holds.
module regbank_host #(parameter integer ID = 0) (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  input  wire [7:0]  back,
  output reg         req,
  output reg         we,
  output reg  [11:0] addr,
  output reg  [7:0]  wdata
);
  reg [15:0] lfsr;
  reg [6:0]  cnt;
  always @(posedge clk) begin
    if (rst) begin
      lfsr <= 16'hACE1 + ID; cnt <= ID; req <= 1'b0; we <= 1'b0; addr <= 12'd0; wdata <= 8'd0;
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      cnt <= cnt + 7'd1;
      req <= cnt[6:3] == 4'd0;                 // 8 requests in 128 cycles
      if (cnt[6:3] == 4'd0) begin
        we <= lfsr[0];
        addr <= {1'b0, lfsr[11:1]};
        wdata <= back ^ seed ^ lfsr[15:8];
      end
    end
  end
endmodule

module regbank_bank #(parameter integer N = 96, parameter integer BASE = 64) (
  input  wire        clk,
  input  wire        rst,
  input  wire        req,
  input  wire        we,
  input  wire [11:0] addr,
  input  wire [7:0]  wdata,
  output reg  [7:0]  rdata,
  output wire        err
);
  reg  [7:0]   q [0:N-1];
  wire [N-1:0] hit, wen;
  reg  [7:0]   rd;
  reg  [6:0]   n;
  genvar i;
  integer j;
  generate for (i = 0; i < N; i = i + 1) begin : r
    assign hit[i] = addr == BASE + 4 * i;
    assign wen[i] = hit[i] & req & we;
    always @(posedge clk) if (rst) q[i] <= i; else if (wen[i]) q[i] <= wdata;
  end endgenerate
  always @* begin                              // read, and check that at most one register is selected
    rd = 8'd0; n = 7'd0;
    for (j = 0; j < N; j = j + 1) begin
      rd = rd | (q[j] & {8{hit[j]}});
      n = n + {6'd0, wen[j]};
    end
  end
  assign err = n > 7'd1;
  reg [7:0]  mem [0:4095];                     // written in every cycle, mostly with the same byte
  reg [7:0]  log [0:4095];                     // written by requests that hit no register
  reg [11:0] a1;
  reg [7:0]  d1;
  always @(posedge clk) begin
    a1 <= addr;
    if (rst) d1 <= 8'd0; else if (req) d1 <= wdata;
    mem[a1] <= d1;
    if (req & we & ~|hit) log[addr] <= wdata;
    rdata <= rst ? 8'd0 : rd ^ mem[addr] ^ log[a1];
  end
  integer k;
  initial for (k = 0; k < 4096; k = k + 1) begin mem[k] = 8'd0; log[k] = 8'd0; end
endmodule

module regbank (
  input  wire        clk,
  input  wire        rst,
  input  wire [7:0]  seed,
  output wire [31:0] rdata,
  output wire [3:0]  err
);
  wire [3:0] req, we;
  wire [47:0] addr;
  wire [31:0] wdata;
  genvar g;
  generate for (g = 0; g < 4; g = g + 1) begin : b
    regbank_host #(.ID(g)) host (.clk(clk), .rst(rst), .seed(seed & {8{req[(g + 3) % 4]}}), .back(rdata[8 * ((g + 1) % 4) +: 8]),
                                 .req(req[g]), .we(we[g]), .addr(addr[12 * g +: 12]), .wdata(wdata[8 * g +: 8]));
    regbank_bank bank (.clk(clk), .rst(rst), .req(req[g]), .we(we[g]), .addr(addr[12 * g +: 12]), .wdata(wdata[8 * g +: 8]),
                       .rdata(rdata[8 * g +: 8]), .err(err[g]));
  end endgenerate
endmodule
