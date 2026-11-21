// Four picorv32_rand cores coupled in a ring: each core's load data is XORed with the
// last value its ring predecessor stored. Cores are large and mostly independent, but
// every store crosses to the next core, so a core-per-LP partition still exchanges
// messages: a small multi-core SoC.
module picorv32_mc4 (
  input  wire         clk,
  input  wire         resetn,
  input  wire [127:0] rnd,
  input  wire [11:0]  cls,
  input  wire [127:0] load_data,
  input  wire [3:0]   ready,
  output wire [3:0]   mem_valid,
  output wire [127:0] mem_addr,
  output wire [127:0] mem_wdata,
  output wire [15:0]  mem_wstrb,
  output wire [3:0]   trap
);
  reg [31:0] last_store [0:3];
  genvar i;
  generate for (i = 0; i < 4; i = i + 1) begin : core
    wire [31:0] wdata = mem_wdata[32*i +: 32];
    always @(posedge clk)
      if (!resetn) last_store[i] <= 32'd0;
      else if (mem_valid[i] && ready[i] && |mem_wstrb[4*i +: 4]) last_store[i] <= wdata;
    picorv32_rand cpu (
      .clk(clk), .resetn(resetn),
      .rnd(rnd[32*i +: 32]), .cls(cls[3*i +: 3]),
      .load_data(load_data[32*i +: 32] ^ last_store[(i + 3) % 4]),
      .ready(ready[i]),
      .mem_valid(mem_valid[i]), .mem_addr(mem_addr[32*i +: 32]),
      .mem_wdata(mem_wdata[32*i +: 32]), .mem_wstrb(mem_wstrb[4*i +: 4]), .trap(trap[i])
    );
  end endgenerate
endmodule
