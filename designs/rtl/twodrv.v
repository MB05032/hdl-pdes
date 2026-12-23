// Nets with a constant as a second driver, of the same value, as in the interrupt wiring of the XuanTie C910: a test for the
// instance flow of tools/gsplit.py. Yosys gives the constant to all readers of such a bit and refuses the instance that drives it.
module twodrv (input wire clk, input wire rst, output wire [31:0] out);
  wire [39:0] irq;
  wire [63:0] pend;
  wire [3:0]  ack;
  twodrv_dev d (.clk(clk), .rst(rst), .ack(ack), .irq(irq));
  assign pend[39:0]  = irq[39:0];
  assign pend[63:32] = 'h0;                    // bits 39:32 a second time
  twodrv_cpu c (.clk(clk), .rst(rst), .irq(pend), .ack(ack), .out(out));
endmodule

module twodrv_dev (input wire clk, input wire rst, input wire [3:0] ack, output wire [39:0] irq);
  wire [39:0] v;
  twodrv_timer t (.clk(clk), .rst(rst), .ack(ack), .irq(v));
  assign v[39:36] = 4'h0;                      // the same inside a unit
  assign irq = v;
endmodule

module twodrv_timer (input wire clk, input wire rst, input wire [3:0] ack, output wire [39:0] irq);
  reg [31:0] n;
  always @(posedge clk)
    if (rst) n <= 32'h13579bdf;
    else     n <= {n[30:0], n[31] ^ n[21] ^ n[1] ^ n[0]} ^ {28'd0, ack};
  assign irq = {8'd0, n};
endmodule

module twodrv_cpu (input wire clk, input wire rst, input wire [63:0] irq, output reg [3:0] ack, output reg [31:0] out);
  always @(posedge clk)
    if (rst) begin ack <= 4'd0; out <= 32'd0; end
    else begin
      ack <= irq[3:0] & ~ack;
      out <= {out[30:0], out[31]} ^ irq[31:0] ^ irq[63:32];
    end
endmodule
