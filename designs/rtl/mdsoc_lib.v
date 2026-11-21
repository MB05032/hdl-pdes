// Building blocks of the multi-die SoC benchmark (tools/gen_mdsoc.py writes the tops).
//
// A die holds C picorv32_rand cores and a mailbox. A core store to address region
// 0xF0000000 is sent off-die (round-robin among cores); the last word received from
// the neighbouring die is XORed into every core's load data. Dies run on their own
// clocks and talk through d2d_channel: an asynchronous FIFO into the link clock domain,
// a serializer driving LANE bits per link cycle through LAT pipeline stages, a
// deserializer, and an asynchronous FIFO into the receiving die's clock domain.

// Asynchronous FIFO (gray-coded pointers, two-flop synchronizers).
module afifo #(parameter W = 32, parameter A = 3) (
  input  wire         wclk, wrstn, winc,
  input  wire [W-1:0] wdata,
  output wire         wfull,
  input  wire         rclk, rrstn, rinc,
  output wire [W-1:0] rdata,
  output wire         rempty
);
  reg [W-1:0] mem [0:(1<<A)-1];
  reg [A:0] wbin, wgray, rbin, rgray;
  reg [A:0] rq1, rq2;  // read pointer synchronized into the write domain
  reg [A:0] wq1, wq2;  // write pointer synchronized into the read domain
  wire [A:0] wbin_n  = wbin + {{A{1'b0}}, winc & ~wfull};
  wire [A:0] wgray_n = (wbin_n >> 1) ^ wbin_n;
  wire [A:0] rbin_n  = rbin + {{A{1'b0}}, rinc & ~rempty};
  wire [A:0] rgray_n = (rbin_n >> 1) ^ rbin_n;
  assign wfull  = wgray == {~rq2[A:A-1], rq2[A-2:0]};
  assign rempty = rgray == wq2;
  assign rdata  = mem[rbin[A-1:0]];
  always @(posedge wclk) begin
    if (!wrstn) begin
      wbin <= 0; wgray <= 0; rq1 <= 0; rq2 <= 0;
    end else begin
      if (winc && !wfull) mem[wbin[A-1:0]] <= wdata;
      wbin <= wbin_n; wgray <= wgray_n; rq1 <= rgray; rq2 <= rq1;
    end
  end
  always @(posedge rclk) begin
    if (!rrstn) begin
      rbin <= 0; rgray <= 0; wq1 <= 0; wq2 <= 0;
    end else begin
      rbin <= rbin_n; rgray <= rgray_n; wq1 <= wgray; wq2 <= wq1;
    end
  end
endmodule

// One direction of a die-to-die link, in two halves. d2d_tx (source die side) holds the
// TX FIFO, the serializer and the LAT-stage link pipeline; d2d_rx (destination side)
// holds the deserializer and the RX FIFO. The halves meet at the pipeline's last stage
// (lane_v, lane_l, lane_d), so after any link-clock edge the TX side already knows the
// next LAT lane values the RX side will sample (pipe_state): this is the lookahead the
// partitioned runtime (tools/split_run.py) uses to run the two dies apart.
module d2d_tx #(parameter LANE = 8, parameter LAT = 4) (
  input  wire                  src_clk, link_clk, rstn,
  input  wire                  in_valid,
  input  wire [31:0]           in_data,
  output wire                  in_ready,
  output wire                  lane_v, lane_l,
  output wire [LANE-1:0]       lane_d,
  output wire [LAT*(LANE+2)-1:0] pipe_state   // {data[LAT], last[LAT], valid[LAT]}
);
  localparam BEATS = 32 / LANE;
  wire        tx_empty, tx_full;
  wire [31:0] tx_word;
  reg  [31:0] shreg;
  reg  [7:0]  beat;
  reg         busy;
  wire        take = !busy && !tx_empty;
  wire                 lv = busy;
  wire                 ll = busy && beat == BEATS - 1;
  wire [LANE-1:0]      ld = shreg[LANE-1:0];
  // link pipeline: LAT stages of {data, last, valid}, one register per stage
  wire [LANE+1:0]      stage [0:LAT];
  assign stage[0] = {ld, ll, lv};
  genvar s;
  generate for (s = 0; s < LAT; s = s + 1) begin : pipe
    reg [LANE+1:0] q;
    always @(posedge link_clk)
      if (!rstn) q <= 0; else q <= stage[s];
    assign stage[s + 1] = q;
    assign pipe_state[s] = q[0];
    assign pipe_state[LAT + s] = q[1];
    assign pipe_state[2 * LAT + s * LANE +: LANE] = q[LANE+1:2];
  end endgenerate
  assign in_ready = !tx_full;
  assign {lane_d, lane_l, lane_v} = stage[LAT];
  afifo #(.W(32), .A(3)) txq (
    .wclk(src_clk), .wrstn(rstn), .winc(in_valid), .wdata(in_data), .wfull(tx_full),
    .rclk(link_clk), .rrstn(rstn), .rinc(take), .rdata(tx_word), .rempty(tx_empty));
  always @(posedge link_clk) begin
    if (!rstn) begin
      busy <= 0; beat <= 0; shreg <= 0;
    end else begin
      if (take) begin
        busy <= 1; beat <= 0; shreg <= tx_word;
      end else if (busy) begin
        shreg <= shreg >> LANE;
        beat <= beat + 8'd1;
        if (beat == BEATS - 1) busy <= 0;
      end
    end
  end
endmodule

module d2d_rx #(parameter LANE = 8) (
  input  wire            link_clk, dst_clk, rstn,
  input  wire            lane_v, lane_l,
  input  wire [LANE-1:0] lane_d,
  output wire            out_valid,
  output wire [31:0]     out_data,
  input  wire            out_ready
);
  reg  [31:0] acc;
  reg         push;
  reg  [31:0] pushw;
  wire        rx_full, rx_empty;
  always @(posedge link_clk) begin
    if (!rstn) begin
      acc <= 0; push <= 0; pushw <= 0;
    end else begin
      push <= 0;
      if (lane_v) begin
        acc <= {lane_d, acc[31:LANE]};
        if (lane_l) begin
          push <= 1;
          pushw <= {lane_d, acc[31:LANE]};
        end
      end
    end
  end
  afifo #(.W(32), .A(3)) rxq (
    .wclk(link_clk), .wrstn(rstn), .winc(push), .wdata(pushw), .wfull(rx_full),
    .rclk(dst_clk), .rrstn(rstn), .rinc(out_ready), .rdata(out_data), .rempty(rx_empty));
  assign out_valid = !rx_empty;
endmodule

module d2d_channel #(parameter LANE = 8, parameter LAT = 4) (
  input  wire        src_clk, dst_clk, link_clk, rstn,
  input  wire        in_valid,
  input  wire [31:0] in_data,
  output wire        in_ready,
  output wire        out_valid,
  output wire [31:0] out_data,
  input  wire        out_ready
);
  wire            lv, ll;
  wire [LANE-1:0] ld;
  d2d_tx #(.LANE(LANE), .LAT(LAT)) tx (
    .src_clk(src_clk), .link_clk(link_clk), .rstn(rstn), .in_valid(in_valid),
    .in_data(in_data), .in_ready(in_ready), .lane_v(lv), .lane_l(ll), .lane_d(ld),
    .pipe_state());
  d2d_rx #(.LANE(LANE)) rx (
    .link_clk(link_clk), .dst_clk(dst_clk), .rstn(rstn), .lane_v(lv), .lane_l(ll),
    .lane_d(ld), .out_valid(out_valid), .out_data(out_data), .out_ready(out_ready));
endmodule

// A die: C cores and a mailbox. A store goes off-die when the top MB address bits
// are all ones (MB = 4: 1/16 of stores; MB = 0: every store).
module die #(parameter C = 2, parameter MB = 4) (
  input  wire          clk, rstn,
  input  wire [32*C-1:0] rnd,
  input  wire [3*C-1:0]  cls,
  input  wire [32*C-1:0] load_data,
  input  wire [C-1:0]    ready,
  output wire          tx_valid,
  output wire [31:0]   tx_data,
  input  wire          tx_ready,
  input  wire          rx_valid,
  input  wire [31:0]   rx_data,
  output wire          rx_ready,
  output wire [31:0]   sig,
  output wire [C-1:0]  valid,
  output wire [C-1:0]  trap
);
  wire [C-1:0]    hit;
  wire [32*C-1:0] addr, wdata;
  wire [4*C-1:0]  wstrb;
  reg  [31:0]     mbox;
  reg  [7:0]      rr;   // round-robin start
  genvar i;
  generate for (i = 0; i < C; i = i + 1) begin : core
    picorv32_rand cpu (
      .clk(clk), .resetn(rstn), .rnd(rnd[32*i +: 32]), .cls(cls[3*i +: 3]),
      .load_data(load_data[32*i +: 32] ^ mbox), .ready(ready[i]),
      .mem_valid(valid[i]), .mem_addr(addr[32*i +: 32]), .mem_wdata(wdata[32*i +: 32]),
      .mem_wstrb(wstrb[4*i +: 4]), .trap(trap[i]));
    if (MB == 0) begin : all
      assign hit[i] = valid[i] && ready[i] && |wstrb[4*i +: 4];
    end else begin : region
      assign hit[i] = valid[i] && ready[i] && |wstrb[4*i +: 4] && &addr[32*i + 32 - MB +: MB];
    end
  end endgenerate
  // round-robin pick of one mailbox store per cycle (dropped if the link is full)
  integer k;
  reg [7:0]  sel;
  reg        any;
  always @(*) begin
    any = 0; sel = 0;
    for (k = C - 1; k >= 0; k = k - 1)
      if (hit[(rr + k) % C]) begin any = 1; sel = (rr + k) % C; end
  end
  assign tx_valid = any;
  assign tx_data  = wdata[32*sel +: 32] ^ addr[32*sel +: 32];
  assign rx_ready = 1'b1;
  always @(posedge clk) begin
    if (!rstn) begin
      mbox <= 0; rr <= 0;
    end else begin
      if (rx_valid) mbox <= rx_data;
      if (any) rr <= (sel + 1) % C;
    end
  end
  // per-die signature: keeps every core's outputs observable
  reg [31:0] s;
  always @(*) begin
    s = mbox;
    for (k = 0; k < C; k = k + 1) s = s ^ addr[32*k +: 32] ^ {wdata[32*k +: 28], wstrb[4*k +: 4]};
  end
  assign sig = s;
endmodule

// One partition of the split SoC: a die, the TX half of its outgoing link and the RX
// half of its incoming link. Every die of an mdsoc ring is the same die_half; the
// partitioned runtime connects pipe_state of one to the lane inputs of the next.
module die_half #(parameter C = 2, parameter MB = 4, parameter LANE = 8, parameter LAT = 4) (
  input  wire                    clk, clk_link, resetn,
  input  wire [32*C-1:0]         rnd,
  input  wire [3*C-1:0]          cls,
  input  wire [32*C-1:0]         load,
  input  wire [C-1:0]            ready,
  output wire [31:0]             sig,
  output wire [C-1:0]            valid,
  output wire [C-1:0]            trap,
  input  wire                    lane_v, lane_l,
  input  wire [LANE-1:0]         lane_d,
  output wire [LAT*(LANE+2)-1:0] pipe_state
);
  wire        tx_v, tx_r, rx_v, rx_r;
  wire [31:0] tx_d, rx_d;
  die #(.C(C), .MB(MB)) d (.clk(clk), .rstn(resetn), .rnd(rnd), .cls(cls), .load_data(load),
    .ready(ready), .tx_valid(tx_v), .tx_data(tx_d), .tx_ready(tx_r), .rx_valid(rx_v),
    .rx_data(rx_d), .rx_ready(rx_r), .sig(sig), .valid(valid), .trap(trap));
  d2d_tx #(.LANE(LANE), .LAT(LAT)) tx (.src_clk(clk), .link_clk(clk_link), .rstn(resetn),
    .in_valid(tx_v), .in_data(tx_d), .in_ready(tx_r), .lane_v(), .lane_l(), .lane_d(),
    .pipe_state(pipe_state));
  d2d_rx #(.LANE(LANE)) rx (.link_clk(clk_link), .dst_clk(clk), .rstn(resetn),
    .lane_v(lane_v), .lane_l(lane_l), .lane_d(lane_d), .out_valid(rx_v), .out_data(rx_d),
    .out_ready(rx_r));
endmodule
