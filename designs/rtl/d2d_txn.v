// Transaction-level die-to-die links for the multi-die SoC (tools/gen_mdsoc.py --txn).
// Transaction-level die-to-die channel: the same interface, flow control and timing as
// d2d_channel, but the link carries whole words. The TX side keeps the serializer's
// busy/beat counter (one word per BEATS link cycles, taken when idle) and puts the
// word on the link in the cycle the pin-level serializer would send its last beat; the
// word then takes the same LAT pipeline stages, and the RX side pushes it in the same
// cycle as d2d_rx would. So the dies see identical cycles, while a partition cut on the
// link carries one change per word instead of several lane changes per beat.
module d2d_tx_txn #(parameter LANE = 8, parameter LAT = 4) (
  input  wire        src_clk, link_clk, rstn,
  input  wire        in_valid,
  input  wire [31:0] in_data,
  output wire        in_ready,
  output wire        word_v,
  output wire [31:0] word_d
);
  localparam BEATS = 32 / LANE;
  wire        tx_empty, tx_full;
  wire [31:0] tx_word;
  reg  [31:0] wq;
  reg  [7:0]  beat;
  reg         busy;
  wire        take = !busy && !tx_empty;
  wire [32:0] stage [0:LAT];
  assign stage[0] = (busy && beat == BEATS - 1) ? {wq, 1'b1} : 33'd0;
  genvar s;
  generate for (s = 0; s < LAT; s = s + 1) begin : pipe
    reg [32:0] q;
    always @(posedge link_clk)
      if (!rstn) q <= 0; else q <= stage[s];
    assign stage[s + 1] = q;
  end endgenerate
  assign {word_d, word_v} = stage[LAT];
  assign in_ready = !tx_full;
  afifo #(.W(32), .A(3)) txq (
    .wclk(src_clk), .wrstn(rstn), .winc(in_valid), .wdata(in_data), .wfull(tx_full),
    .rclk(link_clk), .rrstn(rstn), .rinc(take), .rdata(tx_word), .rempty(tx_empty));
  always @(posedge link_clk) begin
    if (!rstn) begin
      busy <= 0; beat <= 0; wq <= 0;
    end else begin
      if (take) begin
        busy <= 1; beat <= 0; wq <= tx_word;
      end else if (busy) begin
        beat <= beat + 8'd1;
        if (beat == BEATS - 1) busy <= 0;
      end
    end
  end
endmodule

module d2d_rx_txn (
  input  wire        link_clk, dst_clk, rstn,
  input  wire        word_v,
  input  wire [31:0] word_d,
  output wire        out_valid,
  output wire [31:0] out_data,
  input  wire        out_ready
);
  reg         push;
  reg  [31:0] pushw;
  wire        rx_full, rx_empty;
  always @(posedge link_clk) begin
    if (!rstn) begin
      push <= 0; pushw <= 0;
    end else begin
      push <= word_v;
      if (word_v) pushw <= word_d;
    end
  end
  afifo #(.W(32), .A(3)) rxq (
    .wclk(link_clk), .wrstn(rstn), .winc(push), .wdata(pushw), .wfull(rx_full),
    .rclk(dst_clk), .rrstn(rstn), .rinc(out_ready), .rdata(out_data), .rempty(rx_empty));
  assign out_valid = !rx_empty;
endmodule

module d2d_channel_txn #(parameter LANE = 8, parameter LAT = 4) (
  input  wire        src_clk, dst_clk, link_clk, rstn,
  input  wire        in_valid,
  input  wire [31:0] in_data,
  output wire        in_ready,
  output wire        out_valid,
  output wire [31:0] out_data,
  input  wire        out_ready
);
  wire        wv;
  wire [31:0] wd;
  d2d_tx_txn #(.LANE(LANE), .LAT(LAT)) tx (
    .src_clk(src_clk), .link_clk(link_clk), .rstn(rstn), .in_valid(in_valid),
    .in_data(in_data), .in_ready(in_ready), .word_v(wv), .word_d(wd));
  d2d_rx_txn rx (
    .link_clk(link_clk), .dst_clk(dst_clk), .rstn(rstn), .word_v(wv), .word_d(wd),
    .out_valid(out_valid), .out_data(out_data), .out_ready(out_ready));
endmodule


// Pin-level die-to-die channel that also exports its TX pipeline state (for lookahead:
// the lane values of the next LAT-1 link cycles are already in the pipeline registers).
module d2d_channel_lk #(parameter LANE = 8, parameter LAT = 4) (
  input  wire        src_clk, dst_clk, link_clk, rstn,
  input  wire        in_valid,
  input  wire [31:0] in_data,
  output wire        in_ready,
  output wire        out_valid,
  output wire [31:0] out_data,
  input  wire        out_ready,
  output wire [LAT*(LANE+2)-1:0] pipe_state
);
  wire            lv, ll;
  wire [LANE-1:0] ld;
  d2d_tx #(.LANE(LANE), .LAT(LAT)) tx (
    .src_clk(src_clk), .link_clk(link_clk), .rstn(rstn), .in_valid(in_valid),
    .in_data(in_data), .in_ready(in_ready), .lane_v(lv), .lane_l(ll), .lane_d(ld),
    .pipe_state(pipe_state));
  d2d_rx #(.LANE(LANE)) rx (
    .link_clk(link_clk), .dst_clk(dst_clk), .rstn(rstn), .lane_v(lv), .lane_l(ll),
    .lane_d(ld), .out_valid(out_valid), .out_data(out_data), .out_ready(out_ready));
endmodule
