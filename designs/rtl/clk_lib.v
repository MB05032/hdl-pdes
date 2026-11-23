// Clock generation and control blocks for the derived-clock benchmark (clksoc.v): the
// kinds of internally generated clocks real SoCs have. Every clock here is derived
// digitally from the primary clocks, so its edges fall on primary clock edges.

// Latch-based clock gate (as in standard ICG cells and OpenTitan prim_clock_gating):
// the enable is latched while the clock is low, so the gated clock never glitches.
module clk_icg (input wire clk_i, input wire en_i, output wire clk_o);
  reg en_l;
  always @(*) if (!clk_i) en_l = en_i;
  assign clk_o = clk_i & en_l;
endmodule

// Divide by 2N with a counter and a toggling output flop.
module clk_div #(parameter N = 1) (input wire clk_i, input wire rst_ni, output reg clk_o);
  reg [7:0] cnt;
  always @(posedge clk_i or negedge rst_ni)
    if (!rst_ni) begin cnt <= 0; clk_o <= 0; end
    else if (cnt == N - 1) begin cnt <= 0; clk_o <= ~clk_o; end
    else cnt <= cnt + 1;
endmodule

// Dynamic frequency scaling: divide by 2 * (div + 1); a new divisor takes effect only at
// the end of a full output period, so the output clock never has a short pulse.
module clk_div_dfs (input wire clk_i, input wire rst_ni, input wire [2:0] div_i, output reg clk_o);
  reg [2:0] cnt, cur;
  always @(posedge clk_i or negedge rst_ni)
    if (!rst_ni) begin cnt <= 0; cur <= 0; clk_o <= 0; end
    else if (cnt == cur) begin
      cnt <= 0; clk_o <= ~clk_o;
      if (clk_o) cur <= div_i;
    end else cnt <= cnt + 1;
endmodule

// Plain clock multiplexer (glitches when the select changes, as an RTL mux does).
module clk_mux2 (input wire clk0_i, input wire clk1_i, input wire sel_i, output wire clk_o);
  assign clk_o = sel_i ? clk1_i : clk0_i;
endmodule

// Reset synchronizer: asynchronous assertion, synchronous release.
module rst_sync (input wire clk_i, input wire rst_ni, output wire rst_no);
  reg [1:0] s;
  always @(posedge clk_i or negedge rst_ni)
    if (!rst_ni) s <= 2'b00; else s <= {s[0], 1'b1};
  assign rst_no = s[1];
endmodule

// Clock manager: dividers (one cascaded), a DFS divider, gates and per-domain resets.
module clkmgr (
  input  wire       clk_i, clk_aon_i, rst_ni,
  input  wire [3:0] en_i,          // gate enables: main, div2, div4, dfs
  input  wire [2:0] dfs_i,         // DFS divisor select
  output wire       clk_main_o, clk_div2_o, clk_div4_o, clk_dfs_o,
  output wire       clk_div2_raw_o,
  output wire       rst_main_no, rst_div2_no, rst_div4_no, rst_dfs_no, rst_aon_no
);
  wire div2, div4, dfs;
  clk_div #(.N(1)) u_div2 (.clk_i(clk_i), .rst_ni(rst_ni), .clk_o(div2));
  clk_div #(.N(1)) u_div4 (.clk_i(div2), .rst_ni(rst_ni), .clk_o(div4));    // divider of a divider
  clk_div_dfs u_dfs (.clk_i(clk_i), .rst_ni(rst_ni), .div_i(dfs_i), .clk_o(dfs));
  clk_icg u_gmain (.clk_i(clk_i), .en_i(en_i[0]), .clk_o(clk_main_o));
  clk_icg u_gdiv2 (.clk_i(div2), .en_i(en_i[1]), .clk_o(clk_div2_o));
  clk_icg u_gdiv4 (.clk_i(div4), .en_i(en_i[2]), .clk_o(clk_div4_o));
  clk_icg u_gdfs (.clk_i(dfs), .en_i(en_i[3]), .clk_o(clk_dfs_o));
  assign clk_div2_raw_o = div2;
  rst_sync u_rmain (.clk_i(clk_i), .rst_ni(rst_ni), .rst_no(rst_main_no));
  rst_sync u_rdiv2 (.clk_i(div2), .rst_ni(rst_ni), .rst_no(rst_div2_no));
  rst_sync u_rdiv4 (.clk_i(div4), .rst_ni(rst_ni), .rst_no(rst_div4_no));
  rst_sync u_rdfs (.clk_i(dfs), .rst_ni(rst_ni), .rst_no(rst_dfs_no));
  rst_sync u_raon (.clk_i(clk_aon_i), .rst_ni(rst_ni), .rst_no(rst_aon_no));
endmodule

// Clock control registers (main clock): random rare updates from a control input stand
// in for software writing the clock manager.
module clkctl (
  input  wire        clk_i, rst_ni,
  input  wire [15:0] ctl_i,
  output reg  [3:0]  en_o,
  output reg  [2:0]  dfs_o,
  output reg         sel_o
);
  always @(posedge clk_i or negedge rst_ni)
    if (!rst_ni) begin en_o <= 4'hf; dfs_o <= 3'd1; sel_o <= 1'b0; end
    else begin
      if (ctl_i[5:0] == 6'd0) en_o <= ctl_i[9:6] | ctl_i[13:10];     // each enable on 3/4 of the time
      if (ctl_i[7:0] == 8'hff) dfs_o <= ctl_i[10:8];
      if (ctl_i[11:0] == 12'h555) sel_o <= ~sel_o;
    end
endmodule

// Samples a value from another clock domain with no synchronizer (a same-root crossing:
// the result depends on the order of events within a time step).
module xprobe (input wire clk_i, input wire [31:0] d_i, output reg [31:0] q_o);
  always @(posedge clk_i) q_o <= q_o ^ d_i;
endmodule

// Always-on timer on the slow clock, read by a block on the div4 clock.
module aon_timer (input wire clk_aon_i, rst_aon_ni, clk_i, rst_ni, output reg [15:0] q_o);
  reg [15:0] cnt;
  reg [15:0] s1, s2;
  always @(posedge clk_aon_i or negedge rst_aon_ni)
    if (!rst_aon_ni) cnt <= 0; else cnt <= cnt + 16'd1;
  always @(posedge clk_i or negedge rst_ni)
    if (!rst_ni) begin s1 <= 0; s2 <= 0; q_o <= 0; end
    else begin s1 <= cnt; s2 <= s1; q_o <= q_o + (s2 ^ s1); end
endmodule
